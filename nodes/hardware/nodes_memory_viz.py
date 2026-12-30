NODE_CLASS_MAPPINGS = {}
NODE_DISPLAY_NAME_MAPPINGS = {}

import logging
import asyncio
import json
import ctypes
import os
import platform
import subprocess
import threading
import time
import torch
import server
from aiohttp import web
import psutil
import comfy.model_management
import comfy.memory_management
import comfy.model_base


log = logging.getLogger(__name__)

# ── 节流日志 ────────────────────────────────────────────────────────────
# 采集线程跑在后台，但写日志会落到 ComfyUI 的 stdout。如果控制台/日志管道
# 的读取端卡住（云控制台、被暂停的终端、断开的 SSH 管道），write() 会一直
# 阻塞并持有 sys.stdout 锁，把 ComfyUI 主线程的日志一起堵死 —— 表现就是
# 「控制台日志不滚动，但界面数字还在跳」。所以周期性的提示必须节流，
# 并且留一份在内存里，随时可以通过 /aimdo/diag 查看。
_LOG_HISTORY = []
_LOG_LAST = {}

# 兼容旧环境变量：XB_HW_QUIET=1 时不往 stdout 写任何周期性日志
_QUIET = os.environ.get("XB_HW_QUIET", "").strip().lower() in ("1", "on", "true", "yes")


def _throttled_log(level, key, msg, *args, every=60.0, emit=False):
    """记录周期性诊断信息。默认只进内存环形缓冲（/aimdo/diag 可见），
    不写 stdout —— 这样即使控制台/日志管道卡死，我们的采集线程也不会被
    一次 write() 拖住，更不会连累 ComfyUI 主线程的日志输出。"""
    now = time.monotonic()
    last = _LOG_LAST.get(key, 0.0)
    if now - last < every:
        return
    _LOG_LAST[key] = now
    try:
        text = msg % args if args else msg
    except Exception:
        text = str(msg)
    _LOG_HISTORY.append((time.strftime("%H:%M:%S"), text))
    del _LOG_HISTORY[:-30]
    if emit and not _QUIET:
        try:
            getattr(log, level)(text)
        except Exception:
            pass


try:
    import comfy_aimdo.control
except ImportError:
    comfy_aimdo = None

# ── AMD / ROCm GPU 监控 ──
# 优先使用 LibreHardwareMonitor（跨厂商硬件监控库），
# 其次尝试 rocm-smi CLI。
# LHM 需要 pythonnet + LibreHardwareMonitorLib.dll (net8.0)
#
# ⚠️ 云机 / 虚拟机上的坑：LHM 会 Open() 一个内核驱动并走 ADL/D3D 读传感器，
# 在没有管理员权限、显卡被虚拟化（vGPU / 直通不完整）或驱动不支持时，
# 这些调用可能一卡就是几十秒甚至不返回。它跑在 Python 进程里，一旦
# pythonnet/.NET 调用不释放 GIL，整个解释器（含 asyncio 事件循环）都会僵住，
# 表现就是「ComfyUI 日志和页面一起卡死」——这也是 Crystools（只用 pynvml +
# rocm-smi CLI，不往进程里塞 CLR）在云机上没事的原因。
#
# 因此 LHM 是「可关、可自动熔断」的可选项：
#   · 环境变量 XB_HW_LHM=0 可在启动时彻底禁用（云机推荐）
#   · 运行期可通过 POST /aimdo/lhm 或设置面板关闭
#   · 单次 LHM 调用超过预算时自动停用，避免持续拖慢采集
_LHM_ENV = os.environ.get("XB_HW_LHM", "auto").strip().lower()
_LHM_SLOW_BUDGET = 1.5   # 单次 LHM 调用超过这个秒数就熔断停用
_lhm_state = {"checked": False, "available": False, "computer": None,
              "disabled_reason": None, "last_ms": 0.0}


def _disable_lhm(reason, warn=True):
    """停用 LHM：释放 .NET 对象并记住原因（可用 /aimdo/lhm 重新开启）。"""
    if _lhm_state.get("available") or not _lhm_state.get("disabled_reason"):
        _lhm_state["disabled_reason"] = reason
        if warn:
            log.warning("aimdo-viz: 已停用 LibreHardwareMonitor（%s）。"
                        "云机/虚拟机常见，可用 XB_HW_LHM=0 永久关闭", reason)
            print(f"[XB 硬件监控] [WARN] 已停用 LibreHardwareMonitor（{reason}）")
    _lhm_state["available"] = False
    computer = _lhm_state.get("computer")
    _lhm_state["computer"] = None
    if computer is not None:
        try:
            computer.Close()
        except Exception:
            pass


def _set_lhm_enabled(enabled):
    """运行期开关 LHM（设置面板调用）。返回是否真的发生了状态变化。

    前端每次刷新都会把所有设置项回填一遍（ComfyUI 的 onChange 会带着默认值触发），
    所以这里必须幂等：状态没变就什么都不做、也不打日志。
    """
    if enabled:
        # 已经可用，或者还处在 auto（尚未尝试）状态 —— 都算"已开启"
        if _lhm_state.get("available") or not _lhm_state.get("checked"):
            return False
        _lhm_state.update({"checked": False, "available": False,
                           "disabled_reason": None, "last_ms": 0.0})
        _snapshot_wake.set()
        return True
    if not _lhm_state.get("available") and _lhm_state.get("checked"):
        return False  # 已经是关闭状态
    _lhm_state["checked"] = True
    _disable_lhm("用户手动关闭", warn=False)
    return True
_amd_state = {"checked": False, "available": False, "gpu_name": None,
              "rocm_smi_path": None,
              "util_cache": None, "temp_cache": None,
              "power_cache": None, "cache_time": 0}

def _init_lhm():
    """初始化 LibreHardwareMonitor (仅 Windows)"""
    if _lhm_state["checked"]:
        return _lhm_state["available"]
    _lhm_state["checked"] = True

    # 环境变量 XB_HW_LHM=0/off 时彻底不碰 CLR（云机/虚拟机推荐）
    if _LHM_ENV in ("0", "off", "false", "no", "disable", "disabled"):
        _lhm_state["disabled_reason"] = "XB_HW_LHM=0"
        log.info("aimdo-viz: XB_HW_LHM=0，跳过 LibreHardwareMonitor")
        return False

    # LibreHardwareMonitorLib.dll 是 Windows 专有 DLL，Linux 直接跳过
    if platform.system() != "Windows":
        log.info("aimdo-viz: 非 Windows 系统，跳过 LHM")
        return False
    
    try:
        import pythonnet
    except ImportError:
        print("[XB 硬件监控] [WARN] pythonnet 未安装，AMD GPU 详细监控不可用。安装: pip install pythonnet")
        log.info("aimdo-viz: pythonnet 未安装")
        return False
    
    try:
        pythonnet.load('coreclr')
        # 取消注册 pythonnet 的退出卸载钩子，避免退出 ComfyUI 时卡死在 full_shutdown
        import atexit
        atexit.unregister(pythonnet.unload)
    except Exception as e:
        print(f"[XB 硬件监控] [WARN] .NET CoreCLR 加载失败: {e}")
        print("  请安装 .NET Windows Desktop Runtime 10.0.10:")
        print("  https://builds.dotnet.microsoft.com/dotnet/WindowsDesktop/10.0.10/windowsdesktop-runtime-10.0.10-win-x64.exe")
        log.info("aimdo-viz: coreclr 加载失败: %s", e)
        return False
    
    try:
        import clr
    except Exception as e:
        print(f"[XB 硬件监控] [WARN] clr 模块加载失败: {e}")
        return False
    
    dll_path = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), 
                            "LibreHardwareMonitorLib.dll")
    if not os.path.exists(dll_path):
        print(f"[XB 硬件监控] [WARN] LibreHardwareMonitorLib.dll 未找到: {dll_path}")
        print("  请确保 DLL 文件在 XB_ToolBox 目录中")
        log.info("aimdo-viz: LibreHardwareMonitorLib.dll 未找到")
        return False
    
    try:
        clr.AddReference(dll_path)
        from LibreHardwareMonitor.Hardware import Computer
        
        computer = Computer()
        computer.IsGpuEnabled = True
        computer.Open()
        
        _lhm_state["computer"] = computer
        _lhm_state["available"] = True
        print("[XB 硬件监控] [OK] AMD GPU 详细监控已就绪 (LibreHardwareMonitor)")
        log.info("aimdo-viz: LibreHardwareMonitor 初始化成功")
        return True
    except Exception as e:
        print(f"[XB 硬件监控] [WARN] LibreHardwareMonitor 初始化失败: {e}")
        log.info("aimdo-viz: LHM 初始化失败: %s", e)
        _lhm_state["available"] = False
        return False

def _lhm_budget_exceeded(started, what):
    """单次 LHM 调用超预算就熔断——继续用只会让采集线程一直卡住。"""
    elapsed = time.monotonic() - started
    _lhm_state["last_ms"] = elapsed * 1000
    if elapsed > _LHM_SLOW_BUDGET:
        _disable_lhm(f"{what} 耗时 {elapsed:.1f}s")
        return True
    return False


def _query_lhm():
    """通过 LibreHardwareMonitor 读取 AMD GPU 利用率/温度/功耗"""
    computer = _lhm_state.get("computer")
    if computer is None:
        return None, None, None

    started = time.monotonic()
    try:
        util = None
        temp = None
        power = None
        
        for hw in computer.Hardware:
            hw.Update()
            hw_type = str(hw.HardwareType)
            
            # 只处理 AMD 独立显卡，跳过集成显卡
            if "GpuAmd" not in hw_type:
                continue
            
            hw_name = str(hw.Name).lower()
            # 如果是集成显卡（通常包含 "graphics" 不含具体型号标记），跳过
            # RX 7900 XTX 等独显名称包含 "rx" 或 "radeon rx"
            is_dgpu = any(kw in hw_name for kw in ["rx", "7900", "7800", "7700", "7600", 
                                                      "6900", "6800", "6700", "6600",
                                                      "5700", "5600", "5500", "vega",
                                                      "radeon vii", "fury"])
            
            for sensor in hw.Sensors:
                s_type = str(sensor.SensorType)
                s_name = str(sensor.Name).lower()
                s_val = sensor.Value
                if s_val is None:
                    continue
                
                if s_type == "Load" and s_name == "gpu core" and is_dgpu:
                    util = s_val
                elif s_type == "Temperature" and s_name == "gpu core" and is_dgpu:
                    temp = s_val
                elif s_type == "Power" and s_name == "gpu package" and is_dgpu:
                    power = s_val  # 瓦特
            
            # 如果独显没找到数据，回退到任意 AMD GPU
            if util is None and not is_dgpu:
                for sensor in hw.Sensors:
                    s_type = str(sensor.SensorType)
                    s_name = str(sensor.Name).lower()
                    s_val = sensor.Value
                    if s_val is None:
                        continue
                    if s_type == "Load" and s_name == "gpu core" and util is None:
                        util = s_val
                    elif s_type == "Temperature" and s_name == "gpu core" and temp is None:
                        temp = s_val
                    elif s_type == "Power" and s_name == "gpu package" and power is None:
                        power = s_val
        
        # power 是瓦特，转换为毫瓦以匹配 NVIDIA API
        if power is not None:
            power = power * 1000

        _lhm_budget_exceeded(started, "LHM 传感器读取")
        return util, temp, power
    except Exception as e:
        log.debug("aimdo-viz: LHM 查询失败: %s", e)
        return None, None, None

def _lhm_get_shared_memory():
    """通过 LHM 读取 GPU 共享显存使用情况 (D3D Shared Memory)

    hw.Update() 会走 ADL/D3D，采样进行中可能被驱动锁拖到几十~上百毫秒，
    因此和 util/temp 一样缓存 2 秒，避免每次轮询都往驱动里钻。
    """
    now = time.time()
    if now - _amd_state.get("shared_cache_time", 0) < 2:
        return _amd_state.get("shared_cache", (None, None))

    computer = _lhm_state.get("computer")
    if computer is None:
        return None, None

    started = time.monotonic()
    result = (None, None)
    try:
        for hw in computer.Hardware:
            hw.Update()
            hw_type = str(hw.HardwareType)
            if "GpuAmd" not in hw_type:
                continue
            
            hw_name = str(hw.Name).lower()
            is_dgpu = any(kw in hw_name for kw in ["rx", "7900", "7800", "7700", "7600",
                                                      "6900", "6800", "6700", "6600",
                                                      "5700", "5600", "5500", "vega",
                                                      "radeon vii", "fury"])
            if not is_dgpu:
                continue
            
            shared_used = None
            shared_total = None
            for sensor in hw.Sensors:
                s_name = str(sensor.Name).lower()
                s_val = sensor.Value
                if s_val is None:
                    continue
                if "d3d shared memory used" == s_name:
                    shared_used = s_val
                elif "d3d shared memory total" == s_name:
                    shared_total = s_val
            
            if shared_used is not None and shared_total is not None:
                # LHM 返回的是 MB，转换为字节
                result = (shared_used * 1024 * 1024, shared_total * 1024 * 1024)
                break
            elif shared_used is not None:
                result = (shared_used * 1024 * 1024, None)
                break
    except Exception as e:
        log.debug("aimdo-viz: LHM 共享显存查询失败: %s", e)

    _lhm_budget_exceeded(started, "LHM 共享显存读取")
    _amd_state["shared_cache"] = result
    _amd_state["shared_cache_time"] = time.time()
    return result

def _detect_amd_gpu():
    """检测是否为 AMD GPU 并初始化监控后端"""
    if _amd_state["checked"]:
        return _amd_state["available"]
    _amd_state["checked"] = True
    
    if not torch.cuda.is_available():
        return False
    
    device = comfy.model_management.get_torch_device()
    gpu_name = torch.cuda.get_device_name(device)
    
    is_amd = any(kw in gpu_name.lower() for kw in 
                 ["amd", "radeon", "instinct", "mi", "rx", "vega", "navi",
                  "gfx", "radeon rx", "radeon pro", "firepro"])
    if not is_amd:
        return False
    
    log.info("aimdo-viz: 检测到 AMD GPU: %s", gpu_name)
    _amd_state["gpu_name"] = gpu_name
    
    # 方案 1: LibreHardwareMonitor (仅 Windows，支持 RDNA 3)
    if _init_lhm():
        _amd_state["available"] = True
        return True
    
    # 方案 2: rocm-smi CLI (Linux 主方案，Windows 备选)
    import shutil
    candidates = []
    if platform.system() == "Windows":
        candidates = [
            r"C:\Program Files\AMD\ROCm\7.1\bin\rocm-smi.exe",
            r"C:\Program Files\AMD\ROCm\6.2\bin\rocm-smi.exe",
            "rocm-smi.exe",
        ]
    else:
        # Linux: rocm-smi 通常通过 ROCm 包安装
        candidates = [
            "rocm-smi",
            "/opt/rocm/bin/rocm-smi",
            "/usr/bin/rocm-smi",
            "/usr/lib/rocm/bin/rocm-smi",
        ]
    
    for path in candidates:
        if shutil.which(path):
            _amd_state["rocm_smi_path"] = path
            log.info("aimdo-viz: 使用 rocm-smi: %s", path)
            _amd_state["available"] = True
            print("[XB 硬件监控] [OK] AMD GPU 监控已就绪 (rocm-smi)")
            return True
    
    # 无可用后端，打印平台相关提示
    sys_name = platform.system()
    if sys_name == "Windows":
        print("[XB 硬件监控] [WARN] AMD GPU 详细监控不可用，仅显示 VRAM")
        print("  请检查: 1) pythonnet 已安装  2) .NET Windows Desktop Runtime 10.0.10")
        print("  下载: https://builds.dotnet.microsoft.com/dotnet/WindowsDesktop/10.0.10/windowsdesktop-runtime-10.0.10-win-x64.exe")
        print("  3) LibreHardwareMonitorLib.dll 在工具箱目录中")
    elif sys_name == "Linux":
        print("[XB 硬件监控] [WARN] AMD GPU 详细监控不可用，仅显示 VRAM")
        print("  请安装 ROCm SMI: sudo apt install rocm-smi-lib rocm-smi")
        print("  或: pip install amdsmi && 确认 /opt/rocm/bin/rocm-smi 可用")
    elif sys_name == "Darwin":
        print("[XB 硬件监控] [WARN] macOS AMD GPU 详细监控不可用，仅显示 VRAM")
        print("  macOS 暂不支持 GPU 传感器读取，仅能显示 VRAM 基本信息")
    else:
        print("[XB 硬件监控] [WARN] AMD GPU 详细监控不可用，仅显示 VRAM")
    log.info("aimdo-viz: AMD GPU 监控不可用，仅显示 VRAM")
    _amd_state["available"] = True
    return True

def _query_amd_gpu():
    """查询 AMD GPU 状态，返回 (util, temp_c, power_mw)"""
    # LHM 优先
    if _lhm_state.get("available"):
        now = time.time()
        if now - _amd_state["cache_time"] < 2:
            return _amd_state["util_cache"], _amd_state["temp_cache"], _amd_state["power_cache"]
        _amd_state["cache_time"] = now
        u, t, p = _query_lhm()
        _amd_state["util_cache"] = u
        _amd_state["temp_cache"] = t
        _amd_state["power_cache"] = p
        return u, t, p
    
    # rocm-smi 回退
    if _amd_state.get("rocm_smi_path"):
        now = time.time()
        if now - _amd_state["cache_time"] < 2:
            return _amd_state["util_cache"], _amd_state["temp_cache"], _amd_state["power_cache"]
        _amd_state["cache_time"] = now
        
        path = _amd_state["rocm_smi_path"]
        import json as _json
        try:
            proc = subprocess.run(
                [path, "--showuse", "--showtemp", "--showpower", "--json"],
                capture_output=True, text=True, timeout=5
            )
            if proc.returncode == 0:
                data = _json.loads(proc.stdout)
                for card_key in data:
                    card = data[card_key]
                    # 尝试多种可能的 JSON key（不同 rocm-smi 版本格式不同）
                    util_str = (card.get("GPU use (%)") or card.get("GPU utilization (%)")
                                or card.get("GPU Utilization (%)") or "0")
                    temp_str = (card.get("Temperature (C)") or card.get("Temperature (Sensor edge) (C)")
                                or card.get("Temperature (Edge) (C)") or "0")
                    power_str = (card.get("Average Graphics Package Power (W)")
                                 or card.get("Graphics Package Power (W)")
                                 or card.get("Current Graphics Package Power (W)")
                                 or card.get("GPU Package Power (W)") or "0")
                    try:
                        _amd_state["util_cache"] = int(float(util_str))
                    except (ValueError, TypeError):
                        _amd_state["util_cache"] = None
                    try:
                        _amd_state["temp_cache"] = float(temp_str)
                    except (ValueError, TypeError):
                        _amd_state["temp_cache"] = None
                    try:
                        _amd_state["power_cache"] = float(power_str) * 1000
                    except (ValueError, TypeError):
                        _amd_state["power_cache"] = None
                    break
        except Exception as e:
            log.debug("aimdo-viz: rocm-smi 错误: %s", e)
    
    return _amd_state["util_cache"], _amd_state["temp_cache"], _amd_state["power_cache"]

# NVML handle + power-cap cache. Cap and device name are static for a given
# driver state, so we only query them once. Handle init is best-effort; failures stick.
_nvml_state = {"handle": None, "tried": False, "power_limit": None, "gpu_name": None}

def _resolve_nvml_handle(pynvml, device):
    # NVML enumerates physical GPUs and ignores CUDA_VISIBLE_DEVICES, so the torch
    # device index can point at the wrong card on multi-GPU systems. Match by UUID.
    idx = device.index if device.index is not None else torch.cuda.current_device()
    try:
        torch_uuid = "GPU-" + str(torch.cuda.get_device_properties(idx).uuid)
        for i in range(pynvml.nvmlDeviceGetCount()):
            h = pynvml.nvmlDeviceGetHandleByIndex(i)
            uuid = pynvml.nvmlDeviceGetUUID(h)
            if (uuid.decode() if isinstance(uuid, bytes) else uuid) == torch_uuid:
                return h
    except Exception as e:
        log.debug("aimdo-viz: nvml uuid match failed: %s", e)
    return pynvml.nvmlDeviceGetHandleByIndex(idx)

# NVML 安装提示只打印一次
_nvml_warned = {"printed": False}

def _is_nvidia_gpu(device):
    """判断当前 GPU 是否为 NVIDIA（AMD/ROCm 返回 False）"""
    if not torch.cuda.is_available():
        return False
    try:
        name = torch.cuda.get_device_name(device)
        return any(kw in name.lower() for kw in
                   ["nvidia", "geforce", "rtx", "gtx", "quadro", "tesla", "a100", "h100", "titan"])
    except Exception:
        return False

def _nvml_handle(device):
    if _nvml_state["tried"]:
        return _nvml_state["handle"]
    _nvml_state["tried"] = True
    try:
        import pynvml
        pynvml.nvmlInit()
        _nvml_state["handle"] = _resolve_nvml_handle(pynvml, device)
    except ImportError:
        # 仅当确实是 NVIDIA GPU 时才提示安装 nvidia-ml-py
        if _is_nvidia_gpu(device) and not _nvml_warned["printed"]:
            _nvml_warned["printed"] = True
            print("[XB 硬件监控] [HINT] 检测到 NVIDIA GPU，但缺少 NVML 依赖 (pynvml)。")
            print("  如需显示 GPU 温度/利用率/功耗，请安装: pip install nvidia-ml-py")
            print("  AMD GPU 用户无需安装此包，请忽略该提示。")
        log.debug("aimdo-viz: pynvml not installed")
    except Exception as e:
        log.debug("aimdo-viz: pynvml init failed: %s", e)
    return _nvml_state["handle"]

def _nvml_mem_info(device):
    # On Windows WDDM, cudaMemGetInfo reports per-process memory, hiding other
    # processes' VRAM. NVML is always device-wide.
    h = _nvml_handle(device)
    if h is None:
        return None
    try:
        import pynvml
        info = pynvml.nvmlDeviceGetMemoryInfo(h)
        return info.free, info.total
    except Exception as e:
        log.debug("aimdo-viz: nvmlDeviceGetMemoryInfo failed: %s", e)
        return None

def _nvml_power_limit(device):
    if _nvml_state["power_limit"] is not None:
        return _nvml_state["power_limit"]
    h = _nvml_handle(device)
    if h is None:
        return None
    try:
        import pynvml
        _nvml_state["power_limit"] = pynvml.nvmlDeviceGetPowerManagementLimit(h)
        return _nvml_state["power_limit"]
    except Exception as e:
        log.debug("aimdo-viz: nvmlDeviceGetPowerManagementLimit failed: %s", e)
        return None

def _nvml_utilization(device):
    """NVML GPU 利用率 (%)"""
    h = _nvml_handle(device)
    if h is None:
        return None
    try:
        import pynvml
        rates = pynvml.nvmlDeviceGetUtilizationRates(h)
        return rates.gpu  # 0-100
    except Exception as e:
        log.debug("aimdo-viz: nvmlDeviceGetUtilizationRates failed: %s", e)
        return None

def _nvml_temperature(device):
    """NVML GPU 温度 (°C)"""
    h = _nvml_handle(device)
    if h is None:
        return None
    try:
        import pynvml
        return pynvml.nvmlDeviceGetTemperature(h, pynvml.NVML_TEMPERATURE_GPU)
    except Exception as e:
        log.debug("aimdo-viz: nvmlDeviceGetTemperature failed: %s", e)
        return None

def _nvml_power_draw(device):
    """NVML GPU 实时功耗 (mW)"""
    h = _nvml_handle(device)
    if h is None:
        return None
    try:
        import pynvml
        return pynvml.nvmlDeviceGetPowerUsage(h)  # mW
    except Exception as e:
        log.debug("aimdo-viz: nvmlDeviceGetPowerUsage failed: %s", e)
        return None

def _get_lock():
    # Stored on comfy.model_management so the same lock survives hot reloads.
    mm = comfy.model_management
    if not hasattr(mm, '_viz_model_lock'):
        mm._viz_model_lock = asyncio.Lock()
    return mm._viz_model_lock

# cached; CPU model doesn't change at runtime.
_cpu_name_cache = {"tried": False, "name": None}

def _get_cpu_name():
    if _cpu_name_cache["tried"]:
        return _cpu_name_cache["name"]
    _cpu_name_cache["tried"] = True
    try:
        sys_name = platform.system()
        if sys_name == "Windows":
            import winreg
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as key:
                name, _ = winreg.QueryValueEx(key, "ProcessorNameString")
                _cpu_name_cache["name"] = name.strip()
        elif sys_name == "Darwin":
            _cpu_name_cache["name"] = subprocess.check_output(
                ["sysctl", "-n", "machdep.cpu.brand_string"], timeout=2
            ).decode().strip()
        elif sys_name == "Linux":
            with open("/proc/cpuinfo") as f:
                for line in f:
                    if "model name" in line:
                        _cpu_name_cache["name"] = line.split(":", 1)[1].strip()
                        break
    except Exception as e:
        log.debug("aimdo-viz: cpu name lookup failed: %s", e)
    return _cpu_name_cache["name"]

# Fixed drives + volume labels are static for the session — enumerate once and cache.
# Sleepy/external drives could make GetVolumeInformationW block, so do it lazily off
# the polling path (first time a client asks for the list).
_disks_cache = {"tried": False, "list": []}

def _get_volume_label(mountpoint):
    try:
        if platform.system() != "Windows":
            return None
        buf = ctypes.create_unicode_buffer(256)
        fs = ctypes.create_unicode_buffer(256)
        ok = ctypes.windll.kernel32.GetVolumeInformationW(
            ctypes.c_wchar_p(mountpoint), buf, 256, None, None, None, fs, 256)
        if ok:
            return buf.value or None
    except Exception as e:
        log.debug("aimdo-viz: GetVolumeInformationW failed for %s: %s", mountpoint, e)
    return None

# psutil.disk_usage 在「网络盘 / 休眠中的移动盘 / 未挂载的卷」上会一直等到
# SMB 超时（几十秒）。云机上只要有这么一个盘，采集线程就被钉住，面板跟着全停。
# 这里给出「超时 + 慢盘黑名单 + 5 秒结果缓存」，保证采集不会无限期阻塞。
_disk_usage_slow = set()
_disk_usage_cache = {}


def _bounded(fn, timeout):
    """在守护线程里跑 fn，超过 timeout 就放弃。

    卡住的线程无法强杀（Python 没有取消机制），但它最多泄漏一个 daemon 线程，
    调用方会立刻拿到 (False, None) 继续往下走——采集线程因此永远不会被钉死。
    """
    box = {}

    def _work():
        try:
            box["v"] = fn()
        except Exception as e:
            box["e"] = e

    t = threading.Thread(target=_work, daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive():
        return False, None
    if "e" in box:
        return False, box["e"]
    return True, box.get("v")


def _disk_usage_bounded(mountpoint, timeout=1.0):
    now = time.monotonic()
    cached = _disk_usage_cache.get(mountpoint)
    if cached is not None and now - cached[0] < 5:
        return cached[1], cached[2]
    if mountpoint in _disk_usage_slow:
        return None, None

    ok, value = _bounded(lambda: psutil.disk_usage(mountpoint), timeout)
    if not ok:
        _disk_usage_slow.add(mountpoint)
        if isinstance(value, Exception):
            log.debug("aimdo-viz: disk_usage(%s) failed: %s", mountpoint, value)
        else:
            log.warning("aimdo-viz: disk_usage(%s) 超过 %.1fs，已跳过该盘（网络盘/休眠盘常见）",
                        mountpoint, timeout)
        return None, None
    du = value
    _disk_usage_cache[mountpoint] = (time.monotonic(), du.total, du.free)
    return du.total, du.free


def _get_disk_partitions():
    if _disks_cache["tried"]:
        return _disks_cache["list"]
    _disks_cache["tried"] = True

    ok, parts = _bounded(lambda: psutil.disk_partitions(all=False), 2.0)
    if not ok or not parts:
        if isinstance(parts, Exception):
            log.debug("aimdo-viz: disk_partitions failed: %s", parts)
        return _disks_cache["list"]

    result = []
    for p in parts:
        # GetVolumeInformationW 在断开的网络盘上也会阻塞，同样加超时
        ok_label, label = _bounded(lambda mp=p.mountpoint: _get_volume_label(mp), 0.8)
        result.append({"mountpoint": p.mountpoint, "label": label if ok_label else None})
    _disks_cache["list"] = result
    return _disks_cache["list"]


# Windows reads true pagefile.sys usage via NtQuerySystemInformation
# falls back to psutil on non-Windows or on any failure.
_pagefile_state = {"tried": False, "query": None}

def _build_win_pagefile_query():
    from ctypes import wintypes

    class UNICODE_STRING(ctypes.Structure):
        _fields_ = [("Length", wintypes.USHORT),
                    ("MaximumLength", wintypes.USHORT),
                    ("Buffer", wintypes.LPWSTR)]

    class SYSTEM_PAGEFILE_INFORMATION(ctypes.Structure):
        _fields_ = [("NextEntryOffset", wintypes.ULONG),
                    ("TotalSize", wintypes.ULONG),
                    ("TotalInUse", wintypes.ULONG),
                    ("PeakUsage", wintypes.ULONG),
                    ("PageFileName", UNICODE_STRING)]

    class SYSTEM_INFO(ctypes.Structure):
        _fields_ = [("wProcessorArchitecture", wintypes.WORD),
                    ("wReserved", wintypes.WORD),
                    ("dwPageSize", wintypes.DWORD),
                    ("lpMinimumApplicationAddress", ctypes.c_void_p),
                    ("lpMaximumApplicationAddress", ctypes.c_void_p),
                    ("dwActiveProcessorMask", ctypes.POINTER(wintypes.DWORD)),
                    ("dwNumberOfProcessors", wintypes.DWORD),
                    ("dwProcessorType", wintypes.DWORD),
                    ("dwAllocationGranularity", wintypes.DWORD),
                    ("wProcessorLevel", wintypes.WORD),
                    ("wProcessorRevision", wintypes.WORD)]

    SystemPageFileInformation = 18
    ntdll = ctypes.WinDLL("ntdll")
    ntdll.NtQuerySystemInformation.restype = wintypes.LONG
    si = SYSTEM_INFO()
    ctypes.windll.kernel32.GetSystemInfo(ctypes.byref(si))
    page = si.dwPageSize
    buf = ctypes.create_string_buffer(8192)
    ret = wintypes.ULONG(0)

    def query():
        status = ntdll.NtQuerySystemInformation(SystemPageFileInformation, buf, len(buf), ctypes.byref(ret))
        if status < 0 or ret.value == 0:
            return 0, 0
        total = used = 0
        off = 0
        while True:
            info = SYSTEM_PAGEFILE_INFORMATION.from_buffer(buf, off)
            total += info.TotalSize
            used += info.TotalInUse
            if info.NextEntryOffset == 0:
                break
            off += info.NextEntryOffset
        return total * page, used * page

    return query

def _pagefile_usage():
    """(total_bytes, used_bytes) of system pagefiles — true on-disk usage."""
    if platform.system() == "Windows":
        st = _pagefile_state
        if not st["tried"]:
            st["tried"] = True
            try:
                st["query"] = _build_win_pagefile_query()
            except Exception as e:
                log.debug("aimdo-viz: pagefile query init failed: %s", e)
        if st["query"] is not None:
            try:
                return st["query"]()
            except Exception as e:
                log.debug("aimdo-viz: pagefile query failed: %s", e)
    try:
        sw = psutil.swap_memory()
        return sw.total, sw.used
    except Exception:
        return 0, 0


# Hard page faults — faults that hit disk, i.e. memory paged back in. A rising
# rate is the thrashing signal. Windows reads SYSTEM_PERFORMANCE_INFORMATION;
# Linux reads /proc/vmstat pgmajfault. Returns a monotonic count; the client
# differentiates it into faults/sec.
_hardfault_state = {"tried": False, "query": None}

def _build_win_hardfault_query():
    from ctypes import wintypes

    class PERF_PREFIX(ctypes.Structure):
        _fields_ = [("IdleProcessTime", ctypes.c_longlong),
                    ("IoReadTransferCount", ctypes.c_longlong),
                    ("IoWriteTransferCount", ctypes.c_longlong),
                    ("IoOtherTransferCount", ctypes.c_longlong),
                    ("IoReadOperationCount", wintypes.ULONG),
                    ("IoWriteOperationCount", wintypes.ULONG),
                    ("IoOtherOperationCount", wintypes.ULONG),
                    ("AvailablePages", wintypes.ULONG),
                    ("CommittedPages", wintypes.ULONG),
                    ("CommitLimit", wintypes.ULONG),
                    ("PeakCommitment", wintypes.ULONG),
                    ("PageFaultCount", wintypes.ULONG),
                    ("CopyOnWriteCount", wintypes.ULONG),
                    ("TransitionCount", wintypes.ULONG),
                    ("CacheTransitionCount", wintypes.ULONG),
                    ("DemandZeroCount", wintypes.ULONG),
                    ("PageReadCount", wintypes.ULONG),
                    ("PageReadIoCount", wintypes.ULONG)]

    SystemPerformanceInformation = 2
    ntdll = ctypes.WinDLL("ntdll")
    ntdll.NtQuerySystemInformation.restype = wintypes.LONG
    buf = ctypes.create_string_buffer(8192)
    ret = wintypes.ULONG(0)

    def query():
        status = ntdll.NtQuerySystemInformation(SystemPerformanceInformation, buf, len(buf), ctypes.byref(ret))
        if status < 0 or ret.value < ctypes.sizeof(PERF_PREFIX):
            return None
        return PERF_PREFIX.from_buffer(buf).PageReadIoCount

    return query

def _hard_fault_count():
    """Monotonic count of hard/major page faults, or None if unavailable."""
    sysname = platform.system()
    if sysname == "Windows":
        st = _hardfault_state
        if not st["tried"]:
            st["tried"] = True
            try:
                st["query"] = _build_win_hardfault_query()
            except Exception as e:
                log.debug("aimdo-viz: hardfault query init failed: %s", e)
        if st["query"] is not None:
            try:
                return st["query"]()
            except Exception as e:
                log.debug("aimdo-viz: hardfault query failed: %s", e)
        return None
    if sysname == "Linux":
        try:
            with open("/proc/vmstat") as f:
                for line in f:
                    if line.startswith("pgmajfault "):
                        return int(line.split()[1])
        except Exception as e:
            log.debug("aimdo-viz: /proc/vmstat read failed: %s", e)
    return None


def _vbar_residency(vbar, used_pages):
    """Per-page residency flags for the used range only. vbar.get_residency()
    builds a Python list over the whole ~10x-overallocated VBAR every poll
    (hundreds of us for large models); we run the same native fill but convert
    only the used slice. Falls back to the full read on any binding mismatch."""
    try:
        lib = comfy_aimdo.control.lib
        nr = vbar.get_nr_pages()
        buf = (ctypes.c_uint8 * nr)()
        lib.vbar_get_residency(vbar._devctx, vbar._ptr, buf, nr)
        return buf[:max(0, min(used_pages, nr))]
    except Exception as e:
        log.debug("aimdo-viz: bounded residency read failed, using full: %s", e)
        try:
            return vbar.get_residency()[:used_pages]
        except Exception:
            return []


def _detect_model_type(model_obj):
    """Classify a loaded model into a ComfyUI slot type so the UI can color it
    consistently with node connection colors. Returns None when nothing matches
    so the UI falls back to the default text color rather than mislabeling."""
    try:
        if isinstance(model_obj, comfy.model_base.BaseModel):
            return "model"
    except Exception:
        pass
    cls = model_obj.__class__
    name = cls.__name__.lower()
    module = (cls.__module__ or "").lower()
    # order matters: clip_vision before clip, style_model before model substring matches.
    if "clipvision" in name or "clip_vision" in name or "clip_vision" in module:
        return "clip_vision"
    if "controlnet" in name or "t2iadapter" in name or "controlnet" in module:
        return "controlnet"
    if "stylemodel" in name or "style_model" in name:
        return "style_model"
    if "gligen" in name:
        return "gligen"
    if "vae" in name or "autoencod" in name or module.endswith(".vae"):
        return "vae"
    if "clip" in name or "t5" in name or "textencoder" in name or "text_encoders" in module:
        return "clip"
    if "esrgan" in name or "upscal" in name or "rrdb" in name or "spandrel" in module:
        return "upscale_model"
    return None
routes = server.PromptServer.instance.routes

# /aimdo/vram 的性能护栏（参考 ComfyUI-Crystools 的固定频率采集）：
#  · 整个采集过程都是同步阻塞的（CUDA/ROCm 查询、LHM 走 ADL、psutil、ctypes），
#    绝不能在 aiohttp 事件循环里跑 —— 一旦某一次卡住（如驱动锁、慢盘、rocm-smi），
#    整个 HTTP/WebSocket 服务会一起失去响应，表现就是「ComfyUI 假死 / 日志卡住」。
#  · 更不能每个 HTTP 请求各起一个采集线程：多标签页 + 高刷新率会把 asyncio 默认
#    线程池占满，ComfyUI 其它 to_thread 任务排不上队，事件循环随之窒息。
#  · 因此改为「后台单线程按固定频率采集 + 请求只读最新快照」：HTTP 请求永远立刻
#    返回，采集负载与客户端数量、刷新率无关；没有客户端轮询时线程自动休眠。
_SNAPSHOT_MIN_AGE = 0.25      # 两次采集的最小间隔（秒），对应面板最快速率 0.25s
_SNAPSHOT_IDLE_AFTER = 30.0   # 超过这么久没有请求就停止采集，让线程休眠
_SNAPSHOT_FLAGS = ("disk", "pagefile", "faults", "list_disks")

_SNAPSHOT_WARMING = '{"enabled":true,"warming":true}'

# ── 精简模式（云机 / 远程 / 容器推荐）────────────────────────────────────
# 只保留驱动级和系统级读取（NVML 显存/利用率/温度、psutil 内存/CPU），
# 跳过 ComfyUI 模型内省（model_size/loaded_size/VBAR）与 torch 显存统计。
# 这些调用要进 CUDA/aimdo 内部状态，在云机上与正在执行的工作流争用时
# 可能长时间阻塞（Crystools 完全不碰它们，所以它在云机上一直很稳）。
_SAFE_ENV = os.environ.get("XB_HW_SAFE", "").strip().lower() in ("1", "on", "true", "yes")
_safe_state = {"enabled": _SAFE_ENV}


def _safe_mode():
    return _safe_state["enabled"]

_snapshot_lock = threading.Lock()
# 采集串行化：LHM/ROCm/NVML 的全局状态不是线程安全的。
_snapshot_build_lock = threading.Lock()
_snapshot = {"payload": None, "body": None, "time": 0.0,
             "build_ms": 0.0, "builds": 0, "slow_builds": 0,
             "last_error": None, "started": 0.0}
_snapshot_req = {"lock": threading.Lock(), "flags": {}, "last_request": 0.0}
_snapshot_wake = threading.Event()
_snapshot_worker = {"lock": threading.Lock(), "thread": None}


def _current_snapshot_query():
    with _snapshot_req["lock"]:
        return {k: "1" for k, v in _snapshot_req["flags"].items() if v}


def _snapshot_worker_loop():
    last_build = 0.0
    _slow_streak = 0
    while True:
        _snapshot_wake.wait(timeout=_SNAPSHOT_IDLE_AFTER)
        _snapshot_wake.clear()
        now = time.monotonic()
        with _snapshot_req["lock"]:
            idle_for = now - _snapshot_req["last_request"]
        if idle_for > _SNAPSHOT_IDLE_AFTER:
            continue  # 没有客户端在轮询，完全不碰硬件
        delay = _SNAPSHOT_MIN_AGE - (now - last_build)
        if delay > 0:
            time.sleep(delay)  # 限制采集频率，客户端刷得再快也不会压垮驱动
        started = time.monotonic()
        try:
            with _snapshot_build_lock:
                payload = _build_vram_payload(_current_snapshot_query())
            body = json.dumps(payload)
        except Exception as e:
            with _snapshot_lock:
                _snapshot["last_error"] = repr(e)
            _throttled_log("warning", "build", "aimdo-viz: snapshot build failed: %s", e, every=30.0)
            continue
        elapsed = time.monotonic() - started
        last_build = time.monotonic()
        with _snapshot_lock:
            _snapshot["payload"] = payload
            _snapshot["body"] = body
            _snapshot["time"] = last_build
            _snapshot["build_ms"] = elapsed * 1000
            _snapshot["timings"] = payload.get("timings_ms") if isinstance(payload, dict) else None
            _snapshot["builds"] += 1
            if elapsed > 1.0:
                _snapshot["slow_builds"] += 1
            builds = _snapshot["builds"]

        if elapsed > 1.0:
            _throttled_log("warning", "slow",
                           "aimdo-viz: 采集耗时 %.0fms（云机/虚拟机上的驱动或网络盘可能很慢）",
                           elapsed * 1000, every=60.0)

        # 自愈：连续两次采集都超过 1.3s，说明这台机器读硬件很贵（云机/容器常见）。
        # 自动降级成只读驱动级数据，避免持续与工作流抢 CUDA/驱动资源。
        # 跳过前两次（首次采集含 NVML/LHM 初始化，天然偏慢）。
        if builds > 2 and elapsed > 1.3 and not _safe_mode():
            _slow_streak += 1
            if _slow_streak >= 2:
                _safe_state["enabled"] = True
                _throttled_log("warning", "autosafe",
                               "aimdo-viz: 采集持续偏慢，已自动切换到精简模式"
                               "（跳过模型列表与 torch 统计）；可在设置面板关闭")
        else:
            _slow_streak = 0


def _start_snapshot_worker():
    with _snapshot_worker["lock"]:
        t = _snapshot_worker["thread"]
        if t is not None and t.is_alive():
            return
        t = threading.Thread(target=_snapshot_worker_loop, name="xb-hw-monitor", daemon=True)
        _snapshot_worker["thread"] = t
        t.start()
        with _snapshot_lock:
            _snapshot["started"] = time.monotonic()


@routes.get("/aimdo/vram")
async def aimdo_vram_status(request):
    # 这个 handler 里绝不能有硬件读取或线程池调用：
    # 采集全部由 xb-hw-monitor 线程负责，这里只登记参数并返回最新快照。
    # 这样即使某台机器的驱动/磁盘把采集卡死，ComfyUI 的 HTTP/WebSocket 也照常工作。
    query = {k: v for k, v in request.query.items()}
    with _snapshot_req["lock"]:
        _snapshot_req["flags"] = {k: (query.get(k) == "1") for k in _SNAPSHOT_FLAGS}
        _snapshot_req["last_request"] = time.monotonic()
    _start_snapshot_worker()

    with _snapshot_lock:
        body = _snapshot["body"]

    _snapshot_wake.set()  # 通知后台线程：参数/客户端有变化，尽快刷新一次
    return web.Response(body=body or _SNAPSHOT_WARMING, content_type="application/json")


@routes.get("/aimdo/diag")
async def aimdo_diag(request):
    """排查用：看清每个采集后端的状态和耗时（云机卡顿时先看这里）。"""
    with _snapshot_lock:
        snap = dict(_snapshot)
    computer = _lhm_state.get("computer")
    return web.json_response({
        "platform": platform.system(),
        "python": platform.python_version(),
        "snapshot": {
            "has_payload": snap["payload"] is not None,
            "age_s": round(time.monotonic() - snap["time"], 2) if snap["time"] else None,
            "build_ms": round(snap["build_ms"], 1),
            "builds": snap["builds"],
            "slow_builds": snap["slow_builds"],
            "last_error": snap["last_error"],
            "safe_mode": _safe_mode(),
            "timings_ms": snap.get("timings"),
        },
        "lhm": {
            "checked": _lhm_state["checked"],
            "available": _lhm_state["available"],
            "has_computer": computer is not None,
            "last_ms": round(_lhm_state["last_ms"], 1),
            "disabled_reason": _lhm_state["disabled_reason"],
            "env": _LHM_ENV,
        },
        "amd": {"available": _amd_state.get("available"),
                "gpu_name": _amd_state.get("gpu_name"),
                "via": "lhm" if _lhm_state.get("available") else _amd_state.get("rocm_smi_path")},
        "nvml": {"tried": _nvml_state.get("tried"), "gpu": _nvml_state.get("gpu_name")},
        "disk_slow": sorted(_disk_usage_slow),
        "logs": [{"t": t, "msg": m} for t, m in _LOG_HISTORY[-20:]],
    })


@routes.post("/aimdo/mode")
async def aimdo_mode_toggle(request):
    """精简模式开关：只保留驱动/系统级采集，跳过 ComfyUI 与 torch 内部查询。"""
    try:
        data = await request.json()
    except Exception:
        data = {}
    want = bool(data.get("safe", True))
    changed = want != _safe_state["enabled"]
    _safe_state["enabled"] = want
    if changed:
        _snapshot_wake.set()
        log.info("aimdo-viz: 精简模式 %s", "已开启" if want else "已关闭")
    return web.json_response({"status": "ok", "safe_mode": want})


@routes.post("/aimdo/lhm")
async def aimdo_lhm_toggle(request):
    """设置面板调用：运行期开启/关闭 LibreHardwareMonitor（DLL/CLR）。"""
    try:
        data = await request.json()
    except Exception:
        data = {}
    enabled = bool(data.get("enabled", True))
    if _set_lhm_enabled(enabled):
        log.info("aimdo-viz: LibreHardwareMonitor %s", "已开启" if enabled else "已关闭")
    return web.json_response({"status": "ok", "lhm_enabled": enabled})


_timings = {}


def _mark(name, t0):
    _timings[name] = round((time.monotonic() - t0) * 1000, 1)


def _build_vram_payload(query):
    _timings.clear()
    t_all = time.monotonic()
    device = comfy.model_management.get_torch_device()
    if not torch.cuda.is_available() or device.type != "cuda":
        return {"enabled": False}

    aimdo_active = getattr(comfy.memory_management, 'aimdo_enabled', False) and comfy_aimdo is not None

    models = []
    _t = time.monotonic()
    loaded_models = [] if _safe_mode() else list(comfy.model_management.current_loaded_models)
    for model_idx, lm in enumerate(loaded_models):
        patcher = lm.model
        if patcher is None:
            continue

        model_obj = patcher.model
        if model_obj is None:
            continue

        name = model_obj.__class__.__name__
        is_dynamic = patcher.is_dynamic()
        total_size = patcher.model_size()
        loaded = patcher.loaded_size()

        # RAM side: pinned host memory used for fast transfers, plus
        # non-pinned loaded host memory when the patcher exposes it.
        pinned_ram = 0
        try:
            if hasattr(patcher, 'pinned_memory_size'):
                pinned_ram = patcher.pinned_memory_size()
        except Exception as e:
            log.debug("aimdo-viz: pinned_memory_size failed: %s", e)
        loaded_ram = 0
        try:
            if hasattr(patcher, 'loaded_ram_size'):
                loaded_ram = max(0, patcher.loaded_ram_size() - pinned_ram)
        except Exception as e:
            log.debug("aimdo-viz: loaded_ram_size failed: %s", e)

        # VBAR state per device (aimdo only)
        vbars = []
        vbar_loaded_total = 0

        if aimdo_active and is_dynamic and hasattr(model_obj, "dynamic_vbars"):
            for dev, vbar in model_obj.dynamic_vbars.items():
                try:
                    loaded_bytes = vbar.loaded_size()
                    vbar_loaded_total += loaded_bytes
                    page_size = getattr(vbar, 'page_size', 32 * 1024 * 1024)
                    vbar_offset = getattr(vbar, 'offset', 0)
                    if vbar_offset > 0:
                        used_pages = (vbar_offset + page_size - 1) // page_size
                    else:
                        used_pages = (total_size + page_size - 1) // page_size
                    vbars.append({
                        "device": str(dev),
                        "loaded": loaded_bytes,
                        "watermark": vbar.get_watermark(),
                        "residency": _vbar_residency(vbar, used_pages),
                    })
                except Exception as e:
                    _throttled_log("warning", "vbar", "aimdo-viz: VBAR query failed: %s", e)

        entry = {
            "index": model_idx,
            "name": name,
            "type": _detect_model_type(model_obj),
            "total_size": total_size,
            "loaded_size": loaded,
            "vbar_loaded": vbar_loaded_total,
            "ram_size": max(0, total_size - vbar_loaded_total),
            "pinned_ram": pinned_ram,
            "loaded_ram": loaded_ram,
            "dynamic": is_dynamic,
            "vbars": vbars,
        }

        models.append(entry)

    has_dynamic = any(m.get("dynamic") for m in models)
    aimdo_usage = comfy_aimdo.control.get_total_vram_usage() if aimdo_active and has_dynamic else 0
    _mark("models", _t)

    _t = time.monotonic()
    # prefer NVML (device-wide on every driver model) and fall back to cudaMemGetInfo
    # — the latter under-reports on Windows WDDM by hiding other processes' VRAM.
    _mem = _nvml_mem_info(device)
    if _mem is not None:
        free_cuda, total_vram = _mem
    else:
        free_cuda, total_vram = torch.cuda.mem_get_info(device)

    if _safe_mode():
        # 精简模式：torch 的 CUDA 查询跳过，直接走 NVML（与 Crystools 同路）
        gpu_util = gpu_temp = gpu_power = None
    else:
        try:
            gpu_util = torch.cuda.utilization(device)
        except Exception:
            gpu_util = None

        try:
            gpu_temp = torch.cuda.temperature(device)
        except Exception:
            gpu_temp = None

        try:
            gpu_power = torch.cuda.power_draw(device)  # mW
        except Exception:
            gpu_power = None
    gpu_power_limit = _nvml_power_limit(device)  # mW

    # ── NVIDIA 回退方案 ──
    # torch.cuda.utilization/temperature/power_draw 内部依赖 pynvml，
    # 未安装 pynvml 时会返回 None，这里直接用 NVML 查询回退。
    if gpu_util is None:
        gpu_util = _nvml_utilization(device)
    if gpu_temp is None:
        gpu_temp = _nvml_temperature(device)
    if gpu_power is None:
        gpu_power = _nvml_power_draw(device)

    # ── AMD/ROCm 回退方案 ──
    # 当 NVIDIA 专有 API 返回 None 时（AMD 显卡），尝试 rocm-smi
    if _detect_amd_gpu() and (gpu_util is None or gpu_temp is None):
        amd_util, amd_temp, amd_power = _query_amd_gpu()
        if gpu_util is None and amd_util is not None:
            gpu_util = amd_util
        if gpu_temp is None and amd_temp is not None:
            gpu_temp = amd_temp
        if gpu_power is None and amd_power is not None:
            gpu_power = amd_power

    gpu_name = _nvml_state["gpu_name"]
    if gpu_name is None:
        h = _nvml_handle(device)
        if h is not None:
            try:
                import pynvml
                name = pynvml.nvmlDeviceGetName(h)
                gpu_name = _nvml_state["gpu_name"] = name.decode() if isinstance(name, bytes) else name
            except Exception as e:
                log.debug("aimdo-viz: nvmlDeviceGetName failed: %s", e)
        if gpu_name is None:
            try:
                gpu_name = _nvml_state["gpu_name"] = torch.cuda.get_device_name(device)
            except Exception:
                pass
    # AMD 回退：torch.cuda.get_device_name 在 ROCm 下可用
    if gpu_name is None and _amd_state.get("gpu_name"):
        gpu_name = _amd_state["gpu_name"]

    _mark("gpu", _t)

    # non-blocking; first call after process start returns 0, subsequent calls are real
    try:
        cpu_util = psutil.cpu_percent(interval=None)
    except Exception:
        cpu_util = None

    # pytorch internal stats
    _t = time.monotonic()
    if _safe_mode():
        torch_active = torch_reserved = 0
    else:
        stats = torch.cuda.memory_stats(device)
        torch_active = stats.get('active_bytes.all.current', 0)
        torch_reserved = stats.get('reserved_bytes.all.current', 0)
    _mark("torch_stats", _t)

    ram = psutil.virtual_memory()
    proc = psutil.Process()

    process_ram = proc.memory_info().rss
    _mark("psutil", _t)

    _t = time.monotonic()
    swap_total = swap_used = 0
    if query.get("pagefile") == "1" and not _safe_mode():
        ok_pf, pf = _bounded(_pagefile_usage, 1.5)
        if ok_pf and pf:
            swap_total, swap_used = pf
        elif not ok_pf and pf is not None and not isinstance(pf, Exception):
            log.debug("aimdo-viz: pagefile 查询超时，本轮跳过")

    hard_faults = None
    if query.get("faults") == "1" and not _safe_mode():
        ok_hf, hf = _bounded(_hard_fault_count, 1.5)
        if ok_hf:
            hard_faults = hf

    disk_read = disk_write = None
    if query.get("disk") == "1" and not _safe_mode():
        try:
            d = psutil.disk_io_counters()
            if d is not None:
                disk_read, disk_write = d.read_bytes, d.write_bytes
        except Exception:
            pass

    # client opts in by sending list_disks=1; backend skips entirely when absent.
    disks_list = None
    if query.get("list_disks") == "1" and not _safe_mode():
        disks_list = []
        for p in _get_disk_partitions():
            entry = {"mountpoint": p["mountpoint"], "label": p["label"], "total": None, "free": None}
            total, free = _disk_usage_bounded(p["mountpoint"])
            entry["total"] = total
            entry["free"] = free
            disks_list.append(entry)

    total_pinned = sum(m.get("pinned_ram", 0) for m in models)
    total_loaded_ram = sum(m.get("loaded_ram", 0) for m in models)
    _mark("flags", _t)

    # ── 共享显存（AMD LHM / NVIDIA NVML 可选） ──
    shared_mem_used = None
    shared_mem_total = None
    if _lhm_state.get("available"):
        shared_mem_used, shared_mem_total = _lhm_get_shared_memory()

    return {
        "enabled": True,
        "aimdo_active": aimdo_active,
        "total_vram": total_vram,
        "free_vram": free_cuda,
        "gpu_util": gpu_util,
        "gpu_temp": gpu_temp,
        "gpu_power": gpu_power,
        "gpu_power_limit": gpu_power_limit,
        "gpu_name": gpu_name,
        "cpu_util": cpu_util,
        "cpu_name": _get_cpu_name(),
        "aimdo_usage": aimdo_usage,
        "torch_active": torch_active,
        "torch_reserved": torch_reserved,
        "total_ram": ram.total,
        "used_ram": ram.used,
        "total_swap": swap_total,
        "used_swap": swap_used,
        "hard_faults": hard_faults,
        "disk_read": disk_read,
        "disk_write": disk_write,
        "disks": disks_list,
        "process_ram": process_ram,
        "pinned_ram": total_pinned,
        "loaded_ram": total_loaded_ram,
        "shared_mem_used": shared_mem_used,
        "shared_mem_total": shared_mem_total,
        "models": models,
        "safe_mode": _safe_mode(),
        "timings_ms": dict(_timings, total=round((time.monotonic() - t_all) * 1000, 1)),
    }

@routes.post("/aimdo/unload_all")
async def aimdo_unload_all(request):
    if _is_executing():
        return web.json_response({"error": "cannot unload during execution"}, status=409)
    async with _get_lock():
        await asyncio.get_running_loop().run_in_executor(None, comfy.model_management.unload_all_models)
    return web.json_response({"status": "ok"})


def _is_executing():
    return bool(server.PromptServer.instance.prompt_queue.currently_running)

def _get_model_idx(data):
    idx = data.get("index")
    if not isinstance(idx, int) or isinstance(idx, bool):
        return None, web.json_response({"error": "missing or invalid index"}, status=400)
    models = comfy.model_management.current_loaded_models
    if idx < 0 or idx >= len(models):
        return None, web.json_response({"error": "index out of range"}, status=400)
    return idx, None

@routes.post("/aimdo/reset_watermark")
async def aimdo_reset_watermark(request):
    idx, err = _get_model_idx(await request.json())
    if err:
        return err
    async with _get_lock():
        torch.cuda.empty_cache()
        models = comfy.model_management.current_loaded_models
        if idx >= len(models):
            return web.json_response({"error": "model no longer at index"}, status=409)
        patcher = models[idx].model
        if patcher is not None and hasattr(patcher, '_vbar_get'):
            vbar = patcher._vbar_get()
            if vbar is not None:
                vbar.prioritize()
    return web.json_response({"status": "ok"})

@routes.post("/aimdo/unload_model")
async def aimdo_unload_model(request):
    if _is_executing():
        return web.json_response({"error": "cannot unload during execution"}, status=409)
    idx, err = _get_model_idx(await request.json())
    if err:
        return err
    async with _get_lock():
        models = comfy.model_management.current_loaded_models
        if idx >= len(models):
            return web.json_response({"error": "model no longer at index"}, status=409)
        models[idx].model_unload()
        models.pop(idx)
        comfy.model_management.soft_empty_cache()
    return web.json_response({"status": "ok"})


# ============================================================
# XB_MemoryVisualization — 显存内存观察节点
# ============================================================
class XB_MemoryVisualization:
    """显存内存实时监控面板节点
    
    【重要说明】
    监控面板会在 ComfyUI 启动时自动加载到界面右下角，无需将此节点添加到工作流。
    面板提供可拖拽的硬件监控窗口，功能包括：
    - VRAM/内存使用率分段条形图
    - GPU利用率/温度/功耗实时显示
    - 磁盘I/O读写速率
    - 页面文件使用情况
    - CPU使用率
    - 已加载模型列表及显存占用详情
    - 历史VRAM使用量趋势图（面积图/柱状图/K线图/点阵图）
    - 模型卸载、缓存清理快捷按钮
    
    此节点的作用：
    - 作为工作流中的"锚点"，方便快速定位监控面板
    - 可通过右键菜单 → "字号"调节面板字体大小
    - 可通过右键菜单 → "缩放"调节面板整体缩放
    - 执行此节点不会影响工作流，仅作为标记使用
    """
    
    @classmethod
    def INPUT_TYPES(s):
        return {
            "required": {},
            "optional": {
                "any_input": ("*", {
                    "tooltip": "可选任意输入——面板启动时自动显示，此输入仅用于触发节点执行"
                }),
            }
        }
    
    RETURN_TYPES = ()
    FUNCTION = "show_panel"
    CATEGORY = "XB_ToolBox/Dashboard"
    OUTPUT_NODE = True
    DESCRIPTION = "实时显存内存监控面板——启动时自动显示在界面右下角，可拖拽/缩放/调节字号。右键面板查看更多选项。"
    
    def show_panel(self, any_input=None, **kwargs):
        import torch
        if torch.cuda.is_available():
            free, total = torch.cuda.mem_get_info()
            free_gb = free / (1024**3)
            total_gb = total / (1024**3)
            used_gb = total_gb - free_gb
            print(f"[XB 硬件监控] GPU显存: {used_gb:.1f}GB / {total_gb:.1f}GB (空闲 {free_gb:.1f}GB)")
        else:
            print("[XB 硬件监控] 未检测到CUDA GPU，面板仅显示CPU/内存信息")
        return ()


NODE_CLASS_MAPPINGS["XB_MemoryVisualization"] = XB_MemoryVisualization
NODE_DISPLAY_NAME_MAPPINGS["XB_MemoryVisualization"] = "XB 📊 硬件监控面板 (Memory Visualization)"
