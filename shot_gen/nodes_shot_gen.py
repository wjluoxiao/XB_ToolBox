"""JZL MiniMax — 🤖 MiniMax-H3短剧创作（独立复刻自「短剧导演台」）。

本文件是「JZL - 🤖 MiniMax-H3短剧创作」节点的**完整独立实现**：
从 nodes_asset_manager.py 复刻而来，自带该节点执行所需的全部底层辅助函数
（资产池 / 参考编码 / 采样 / 解码 / 落盘 / LLM 拆解增强 / 诊断…），
不 import nodes_asset_manager 的任何符号，资产池与配置持久化文件也与原「短剧导演台」
五节点完全隔离 —— 改这里不会影响原节点，改原节点也不会影响这里。

与「短剧导演台」的行为一致：固定段数逐段生成（每段新剧情提示词独立生成，
段间大切镜/换场，不做跨段 latent 引导），逐段即时落盘 + 读盘拼接。

共享的只有插件基础设施：ComfyUI 核心、本包 nodes/nodes_llama/sheding/vendor_* 等
非「导演台」模块，以及 __init__.py 里的 HTTP 端点（素材上传/预览/模型列表）。
"""


import os
import re
import json
import glob
import math
import time
import wave
import shutil
import subprocess
import tempfile
import logging

import torch
import torchaudio
import folder_paths
import node_helpers
import comfy.model_management
import comfy.sample
import comfy.samplers
import comfy.utils
import comfy.nested_tensor
# comfy.audio 是 ComfyUI 0.37.0（2026-09-21）才加入的核心模块：**不能**在模块顶层硬导入，
# 否则 0.29.0~0.36.x（已有 MiniMax H3 支持）的用户会 ModuleNotFoundError → 整个节点包不加载（一个节点都没有）。
# 缺失时自动回退 torchaudio（见 _encode_ref_audio），语义一致。
try:
    import comfy.audio as _comfy_audio
except Exception:
    _comfy_audio = None
from PIL import Image, ImageOps
from comfy_api.latest import io

# 复用 nodes.py 100% 复刻官方的模块级辅助（编码/画布/帧数）
from .nodes import (
    CANVAS_MULTIPLE,
    REF_IMAGE_SHORT_EDGE,
    _empty_av_latent,
    _resize,
    align_frame_count,
)

# ── 日志静音：压制 ComfyUI 模型加载/显存管理的重复 INFO 噪音 ────────
# （如「Model X prepared for dynamic VRAM loading…」「Requested to load X」「0 models unloaded」），
# 它们来自 comfy.model_patcher / comfy.model_management 的 logging，与 JZL 自己的 print 日志无关，
# 只留 WARNING/ERROR 与 [JZL-*] 日志，避免运行期刷屏。
class _QuietModelLoad(logging.Filter):
    _NOISY = ("prepared for dynamic VRAM loading", "Requested to load", "0 models unloaded")

    def filter(self, record):
        try:
            msg = record.getMessage()
        except Exception:
            return True
        return not any(n in msg for n in self._NOISY)


if not any(isinstance(f, _QuietModelLoad) for f in logging.getLogger().filters):
    logging.getLogger().addFilter(_QuietModelLoad())

# ── 全局资产池（无线传输核心）──────────────────────────────
# key = 资产名（如「图片1角色孙悟空」），value = {"kind": "image"|"audio"|"video", "data": tensor}
JZL_ASSET_POOL = {}


# ── 调度槽位映射（槽位名「角色A」→ 资产名「图片1 角色 孙悟空」）────────
JZL_SLOT_MAP = {}


# 视频抽帧：24fps，最多抽 240 帧（超出均匀采样）
VIDEO_FPS = 24
MAX_VIDEO_FRAMES = 240

# 画幅比例选项（与「海螺H3视频参数」/ 官方 ResolutionSelector 一致）
ASPECT_RATIO_OPTIONS = [
    "1:1 (Square)", "2:3 (Portrait Photo)", "3:2 (Photo)", "3:4 (Portrait Standard)",
    "4:5 (Portrait Tall)", "4:3 (Standard)", "5:4 (Landscape Tall)",
    "9:16 (Portrait Widescreen)", "16:9 (Widescreen)", "21:9 (Ultrawide)",
]
ASPECT_RATIOS = {
    "1:1 (Square)": (1, 1), "2:3 (Portrait Photo)": (2, 3), "3:2 (Photo)": (3, 2),
    "3:4 (Portrait Standard)": (3, 4), "4:5 (Portrait Tall)": (4, 5), "4:3 (Standard)": (4, 3),
    "5:4 (Landscape Tall)": (5, 4), "9:16 (Portrait Widescreen)": (9, 16),
    "16:9 (Widescreen)": (16, 9), "21:9 (Ultrawide)": (21, 9),
}


# 每段视频时长选项（导演台节点共用：Pro / Max / Mini / 无限时长 / 短剧导演台）
# 固定 4~20 秒 + 常用区间；区间时由 LLM 按剧情弧线给每段实际秒数
# ⚠️ 保留历史值「4~15秒」：老工作流存的就是这个字符串，从选项列表删掉会让它们加载失败
SEGMENT_DURATION_CHOICES = (
    "固定4秒", "固定5秒", "固定6秒", "固定7秒", "固定8秒", "固定9秒", "固定10秒",
    "固定11秒", "固定12秒", "固定13秒", "固定14秒", "固定15秒",
    "固定16秒", "固定17秒", "固定18秒", "固定19秒", "固定20秒",
    "4~9秒", "7~12秒", "10~15秒", "15~20秒", "4~15秒", "4~20秒",
)
SEGMENT_DURATION_DEFAULT = "固定5秒"
SEGMENT_DURATION_MAX_SEC = 20   # 单段时长上限（秒）：选项已到「固定20秒 / 15~20秒 / 4~20秒」

VIDEO_COUNT_DEFAULT = "剧情决定"
VIDEO_COUNT_FALLBACK = 6   # 「剧情决定」在拆解前的占位段数（拆解后按实际分段数覆盖）
SEGMENT_COUNT_MAX = 60     # 段数上限（「短剧导演台」数值输入 1~60）

# 采样分类（「🎭 采样解码设置 → 采样分类」）：常规采样（现有 K 采样器链路）/ SelfLift采样
SAMPLE_MODE_NORMAL = "常规采样"
SAMPLE_MODE_SELFLIFT = "SelfLift采样"
SELFLIFT_STEPS_DEFAULT = 8   # SelfLift 独立步数默认值（与常规采样的 steps 互不干扰）


def _parse_video_count(video_count):
    """video_count → ('auto', None)【剧情决定】或 ('fixed', N)。

    兼容三种写法：数值 0（短剧导演台的「剧情决定」）、字符串「剧情决定」、旧字符串「生成N段」。
    """
    s = str(video_count if video_count is not None else VIDEO_COUNT_DEFAULT).strip()
    if (not s) or s == "剧情决定":
        return ("auto", None)
    m = re.search(r"\d+", s)
    if m:
        n = int(m.group(0))
        if n <= 0:
            return ("auto", None)      # 0 = 剧情决定
        return ("fixed", max(1, min(SEGMENT_COUNT_MAX, n)))
    return ("auto", None)


def _vc_count(video_count, default=VIDEO_COUNT_FALLBACK):
    """拆解前可用的段数：'剧情决定' → 占位 default（拆解后会用实际分段数覆盖）。"""
    _mode, n = _parse_video_count(video_count)
    return n if n else default


def _story_style_options():
    """故事风格选项列表（供 schema combo 使用）。

    只读短剧创作专用风格目录（skills/jzl_creator/style，含外部 md 长文）——
    与导演台共享的 presets.script / skills/jzl/style 完全隔离，导演台改风格不会波及本节点。
    """
    try:
        from .sheding.story_styles_creator import STORY_STYLES
        keys = list(STORY_STYLES.keys())
        if keys:
            return keys
    except Exception:
        pass
    return ["热血战斗"]


# ── 运行模式（四模式统一 + 表情前缀显示）──────────────────────────
# 下拉显示带表情（🛠️拆解 / 📚扩写 / 📝仅提示词 / 🪄穿透），保存值 = 显示文本（含表情）；
# execute 内用 _normalize_run_mode 剥离表情前缀与旧别名，统一回纯名比较，避免每处判断改。
RUN_MODE_PLAIN = ["全自动生成", "审查后生成"]
RUN_MODE_EMOJI = ["🤖 全自动生成", "🧐 审查后生成"]
# 旧「运行模式」四值 → 新「生成模式」两值（旧工作流/旧工作流 JSON 兼容）
_RM_ALIASES = {
    "故事拆解模式": "全自动生成", "拆解故事模式": "全自动生成",
    "穿透生成模式": "全自动生成", "直通模式": "全自动生成",
    "故事扩写模式": "全自动生成", "故事扩展模式": "全自动生成",
    "仅提示词输出": "审查后生成", "纯提示词生成": "审查后生成", "仅提示词": "审查后生成",
}


def _normalize_run_mode(run_mode):
    """run_mode（现「生成模式」）归一化 → 纯模式名「全自动生成 / 审查后生成」。

    兼容旧四模式：拆解/穿透/扩写 → 全自动生成；仅提示词输出 → 审查后生成。
    """
    raw = "" if run_mode is None else str(run_mode).strip()
    rm = raw
    # 去掉变体选择符（VS15/VS16）与零宽连接符，避免表情比较不相等
    for ch in ("\ufe0e", "\ufe0f", "\u200d"):
        rm = rm.replace(ch, "")
    rm = rm.strip()
    for emoji in ("🤖", "🧐", "🛠️", "📚", "📝", "🪄"):
        if rm.startswith(emoji):
            rm = rm[len(emoji):].lstrip()
            break
    rm = _RM_ALIASES.get(rm, rm)
    if "审查" in rm or "审核" in rm:
        result = "审查后生成"
    elif ("自动" in rm) or ("拆解" in rm) or ("穿透" in rm) or ("扩写" in rm):
        result = "全自动生成"
    elif rm in RUN_MODE_PLAIN:
        result = rm
    else:
        result = "全自动生成"
        if raw:
            print(f"[JZL] ℹ️ 生成模式原始值={run_mode!r} → 归一化为「全自动生成」")
        else:
            print("[JZL] ⚠️ 生成模式为空 → 已按「全自动生成」处理")
    return result


def _asset_settings_file():
    """资产配置持久化文件路径（存 ComfyUI user 目录）。"""
    try:
        base = folder_paths.get_user_directory()
    except Exception:
        base = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base, "xb_shot_assets.json")


def _read_asset_settings():
    """读取资产配置，无配置返回默认结构。"""
    try:
        with open(_asset_settings_file(), "r", encoding="utf-8") as f:
            data = json.load(f)
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {"images": [], "videos": [], "audios": []}


def _write_asset_settings(data):
    """保存资产配置到磁盘。"""
    try:
        with open(_asset_settings_file(), "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        return True
    except Exception:
        return False


# ── 短剧管理器统一配置（模型/资产/文本增强/生成参数/采样解码） ──────
MANAGER_DEFAULTS = {
    "auto_save": True,  # 弹窗「自动保存」开关（面板改动自动保存行为，非分段视频自动保存）
    "save": {  # 视频保存设置（存 manager_settings，不占节点 schema widget → 节点表面无隐藏接口）
        "mode": "分段保存",
        "auto_save": False,   # 分段视频自动保存（ffmpeg 逐段落盘）
        "auto_merge": False,  # 分段视频自动合并
        "auto_merge_delete": False,  # 合并后删除分段视频
    },
    "models": {
        "fl2va": {
            "model": "",
            "loras": [],  # [{"name": "", "strength": 1.0}, ...]
        },
        "ref2va": {
            "model": "",
            "loras": [],
        },
        "common": {
            "clip": "",
            "video_vae": "",
            "audio_vae": "",
        },
    },
    "assets": {"images": [], "videos": [], "audios": []},
    # 生成的提示词保存位置（相对 ComfyUI/output）：写法「文件夹/文件名」——
    # 前面几段是文件夹，最后一段是文件名（会按「{名}_{N}次生成提示词_{编号}.txt」命名）
    "prompt_dir": "jzl/提示词/MiniMax短剧制作",
    # ── Skill 设定（强化层可替换；强制格式层不受影响）──
    # mode_source        : 故事拆解模式 / 仅提示词输出 用内置还是自定义拆解 skill
    # expand_source_mode : 故事扩写模式 用内置还是自定义扩写 skill
    #                      （与 enhance.expand_source = 素材/自由 不是同一个东西，故加 _mode 后缀区分）
    # style_source       : 故事风格用内置 8 风格还是自定义风格 skill
    # passthrough_mode   : strict=严格对齐（必须符合现有格式）/ free=自由模式（不校验格式）
    # *_skill 存 skill id：`builtin:<名称>` / `user:<名称>`
    "skills": {
        # 提示词来源（📝 提示词预设 → 故事风格）：主界面文本 / 内置skill / 定义skill
        "prompt_source": "内置skill",
        "mode_source": "builtin",
        "mode_skill": "",
        "expand_source_mode": "builtin",
        "expand_skill": "",
        "style_source": "builtin",
        "style_skill": "",
        "passthrough_mode": "strict",
    },
    # 「生成设定 → 语义修正」：语义桥（内部调用内置副本 vendor_semantic_bridge）
    "semantic_bridge": {
        "enabled": False,
        "adapter": "",
        "alpha": 0.10,
        "magnitude_match": "per_token",
    },
    "enhance": {
        "story_decompose": True,
        "enabled": False,
        "llm_backend": "在线API [api]",
        "force_offload": False,
        "seed": 0,
        "seed_control": "randomize",
        "llm": {
            "model": "",
            "mmproj": "None",
            "chat_handler": "None",
            # 本地CLIP（LLM后端=本地CLIP 时用）：官方 Load CLIP + Generate Text
            "clip_name": "", "clip_type": "qwen_image", "max_length": 10240,
            "repetition_penalty": 1.05, "presence_penalty": 0.0,
            "use_default_template": True, "thinking": False,
            "backend": "llama-cpp-python",
            "n_ctx": 32768,
            "vram_limit": -1,
            "image_min_tokens": 0,
            "image_max_tokens": 0,
            "max_tokens": 8192,
            "top_k": 40,
            "top_p": 0.9,
            "min_p": 0.05,
            "typical_p": 1.0,
            "temperature": 0.6,
            "repeat_penalty": 1.05,
            "frequency_penalty": 0.0,
            "present_penalty": 0.0,
            "mirostat_mode": 0,
            "mirostat_eta": 0.1,
            "mirostat_tau": 5.0,
            "gpu_device": "auto",
        },
        "api": {
            "provider": "OpenAI 兼容 (OpenAI/DeepSeek/Qwen/GLM/Kimi/Ollama/vLLM/LM Studio)",
            "model": "deepseek-flash",
            "api_key": "",
            "base_url": "https://api.deepseek.com",
            "temperature": 0.6,
            "max_tokens": 81920,
            "thinking": "disabled",
        },
        "preference": {
            "shot_size": "随机组合",
            "camera_move": "随机组合",
            "cut_rhythm": "随机",
            "transition": "随机",
            "music_style": "禁止音乐 / No Music",
            "creative_req": "无特别要求",
            "detail_length": "标准 (350-500字)",
            "custom": "",
        },
        "custom_prompt": "",
        "system_prompt": "",
        "expand_words": 500,  # 故事扩写模式的目标字数（「剧本拆解配置」可改）
        "expand_source": "素材",  # 故事扩写模式素材范围：素材=按参考素材扩写(禁杜撰)/自由=按风格自由发挥
        "inference_mode": "one by one",
        "max_frames": 24,
        "max_size": 256,
    },
    "gen_params": {
        "aspect_ratio": "16:9 (Widescreen)",
        "megapixels": 1.0,
        "multiple": 32,
        "duration": 8,
        "width": 0,
        "height": 0,
        "scale_factor": 1.0,
        "upscale_scale": 1.5,
    },
    "sample_decode": {
        "sampler": "res_multistep",
        "scheduler": "simple",
        "steps": 4,
        "cfg": 1.0,
        "seed": 0,
        "seed_mode": "randomize",
        "decode_video": "XB-BOX - VAE解码（原版优化）",
        "decode_cleanup": "卸载显存模型",
        # 采样分类（常规采样 / SelfLift采样）；SelfLift 用内置副本 vendor_selflift
        "sample_mode": SAMPLE_MODE_NORMAL,
        # 一采（常规采样）的 Sigmas 模式：scheduler=调度器+步数+降噪 / custom=直接给 sigmas 序列
        # （与「JZL - 🎭 MiniMax-H3视频编辑」一致；SelfLift 采样不使用这两项）
        "sigmas_mode": "scheduler",
        "custom_sigmas": "1.0, 0.972973, 0.923077, 0.8, 0.571429, 0.333333, 0.0",
        "selflift": {
            # SelfLift 有独立的步数（默认 8 = 低分辨率前缀 6 + 高分辨率收尾 2），与常规采样的 4 步互不干扰
            "steps": 8,
            "transition_step": 6,
            "lowres_scale": 0.5,
            "rho": 0.6,
            "w_min": 0.5,
            "w_max": 1.0,
            "upscaler_model": "none",
            "upscaler_unload": True,
            "highres_tiling": False,
        },
        "second": {
            "enabled": False,
            "upscaler_model": "minimax_h3_latent_upscaler_3d_fp32.pth",
            "device": "cuda",
            "precision": "fp32",
            "sampler": "euler",
            "scheduler": "simple",
            "steps": 3,
            "denoise": 0.3,
            "sigmas_mode": "scheduler",
            "custom_sigmas": "0.8500, 0.6316, 0.3158, 0.0000",
            # 二采空间分块（省显存）：关闭 / 自动（按显存预算选块数）/ 手动（指定块数）
            "tiling": "关闭",
            "tiling_tiles": 2,
            "tiling_overlap": 128,
        },
    },
}


def _list_models(category):
    """列出 models/<category>/MiniMax-H3 下的模型文件（相对路径，如 MiniMax-H3/xxx.safetensors）。"""
    try:
        files = folder_paths.get_filename_list(category)
        return [f for f in files if "minimax-h3" in f.lower() or "minimax_h3" in f.lower()]
    except Exception:
        return []


def _manager_settings_file():
    """短剧创作节点的配置持久化文件（存 ComfyUI user 目录；与原导演台节点互不影响）。"""
    try:
        base = folder_paths.get_user_directory()
    except Exception:
        base = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base, "xb_shot_gen.json")


def _merge_manager_settings(data):
    """节点配置与默认值合并（递归补齐缺失键），并做旧配置兼容迁移。

    必须是**递归**补齐：只按顶层键 `update` 的话，用户旧配置里的 `sample_decode.selflift`
    会整块覆盖默认值，导致后加的键（如 `selflift.steps`）永远缺失 → 面板显示 8 而后端只能回退。
    """
    def _fill(target, defaults):
        for k, dv in defaults.items():
            if k not in target or target[k] is None:
                target[k] = json.loads(json.dumps(dv, ensure_ascii=False))
            elif isinstance(dv, dict) and isinstance(target[k], dict):
                _fill(target[k], dv)
        return target

    merged = _fill(json.loads(json.dumps(data, ensure_ascii=False)) if isinstance(data, dict) else {},
                   MANAGER_DEFAULTS)
    # 旧配置兼容：enhance.llm.model 为空时，从旧 models.llm_* 字段补齐（①生成模型管理时代的结构）
    llm = merged.get("enhance", {}).get("llm") or {}
    if not (llm.get("model") or "").strip():
        legacy = merged.get("models") or {}
        if legacy.get("llm_model"):
            llm["model"] = legacy.get("llm_model")
        if legacy.get("mmproj"):
            llm["mmproj"] = legacy.get("mmproj")
        if legacy.get("chat_handler"):
            llm["chat_handler"] = legacy.get("chat_handler")
        if legacy.get("n_ctx") is not None:
            llm["n_ctx"] = int(legacy.get("n_ctx"))
        if legacy.get("vram_limit") is not None:
            llm["vram_limit"] = int(legacy.get("vram_limit"))
    # 旧配置兼容：sample_decode.decode_video → decode_cleanup（原版 VAEDecode = 不做清理）
    raw_sd = (data or {}).get("sample_decode") or {}
    if "decode_video" in raw_sd and not raw_sd.get("decode_cleanup"):
        merged["sample_decode"]["decode_cleanup"] = (
            "不做清理" if (raw_sd.get("decode_video") or "") == "VAE解码" else "卸载显存模型")
    # 「不拆解」已从面板移除：该需求由「🪄 穿透生成模式」承担（拆解模式喂已拆解提示词会直接报错）。
    # 旧工作流/手改 JSON 里若还留着 story_decompose=false，统一修正为 true，避免走进「1 段退化」路径。
    _enh = merged.get("enhance") or {}
    if _enh.get("story_decompose") is False:
        _enh["story_decompose"] = True
        print("[JZL-配置] ℹ️ 「故事拆解」已不再支持关闭（请改用穿透生成模式）→ 已自动开启")
    return merged


def _read_manager_settings():
    """读取全局短剧管理器配置（旧工作流/无节点配置时回退用）。"""
    try:
        with open(_manager_settings_file(), "r", encoding="utf-8") as f:
            return _merge_manager_settings(json.load(f))
    except Exception:
        return _merge_manager_settings({})


def _parse_node_manager_settings(raw):
    """节点独立配置：解析工作流内保存的 manager_settings JSON；空/非法回退全局配置。"""
    if raw and isinstance(raw, str) and raw.strip():
        try:
            data = json.loads(raw)
            if isinstance(data, dict) and any(k in data for k in ("assets", "enhance", "sample_decode")):
                return _merge_manager_settings(data)
        except Exception:
            pass
    return _read_manager_settings()


def _write_manager_settings(data):
    """保存短剧管理器配置到磁盘。"""
    try:
        with open(_manager_settings_file(), "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        return True
    except Exception:
        return False


# ── 重拍模式：最后一次 LLM 拆解/增强提示词 保存 / 读取 / 校验 ──────
# 拆解/增强后的完整提示词（含 [SHOT_START]~[SHOT_END] 分段）保存到 output/jzl/最近提示词.json，
# 供重拍模式「提示词选择」加载（跨刷新持久，独立于工作流内的 internal_prompt）。

def _last_script_file():
    try:
        base = os.path.abspath(folder_paths.get_output_directory())
    except Exception:
        base = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "..", "..", "..", "output")
    d = os.path.join(base, "jzl")
    try:
        os.makedirs(d, exist_ok=True)
    except Exception:
        pass
    return os.path.join(d, "最近提示词.json")


def _emit_preview_ui(text, stage=""):
    """把提示词在「送入编码的那一刻」实时推给前端「预览提示词」。

    走 PromptServer.send_sync（与「🎭 人物替换」同一个机制）：不是等整条片子跑完才显示，
    而是每段一开始编码就推一次 —— 用户能边生成边看到正在使用的提示词。
    任何异常都吞掉：推送失败绝不影响出片。
    """
    try:
        from server import PromptServer
        ps = getattr(PromptServer, "instance", None)
        if ps is None:
            return
        nid = getattr(ps, "last_node_id", None)
        payload = {"prompt": [str(text or "")]}
        if nid is not None:
            payload["node"] = [str(nid)]
        if stage:
            payload["stage"] = [str(stage)]
        ps.send_sync("jzl_creator_ui", payload)
    except Exception:
        pass


def _preview_text_file():
    """「预览提示词」最近一次内容（正常出片也要能显示，不能只靠前端 ui 回传）。"""
    try:
        base = os.path.abspath(folder_paths.get_output_directory())
    except Exception:
        base = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "..", "..", "..", "output")
    d = os.path.join(base, "jzl")
    try:
        os.makedirs(d, exist_ok=True)
    except Exception:
        pass
    return os.path.join(d, "短剧创作_最近预览提示词.txt")


def _save_preview_text(text):
    """把本次实际送入编码的提示词存一份，供前端「预览提示词」兜底读取（失败不影响出片）。"""
    try:
        with open(_preview_text_file(), "w", encoding="utf-8", newline="\n") as f:
            f.write(str(text or ""))
        return True
    except Exception as e:
        print(f"[JZL-短剧创作] ⚠️ 预览提示词落盘失败：{e}")
        return False


def _load_preview_text():
    """读最近一次的预览提示词（无记录返回空串）。"""
    try:
        p = _preview_text_file()
        if not os.path.isfile(p):
            return ""
        with open(p, "r", encoding="utf-8", errors="replace") as f:
            return f.read()
    except Exception:
        return ""


def _save_last_script(story_name, script):
    """保存最后一次 LLM 拆解/增强后的完整提示词（供重拍模式「提示词选择」加载）。"""
    try:
        data = {
            "story_name": (story_name or "").strip(),
            "script": script or "",
            "time": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        with open(_last_script_file(), "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"[JZL-管理器] 保存最近提示词失败：{e}")


def _load_last_script():
    """读取最后一次拆解/增强提示词，返回 dict（无则 None）。含 shots 段落数组。"""
    try:
        # utf-8-sig 容错：素材库/外部工具可能以带 BOM 的 UTF-8 写入（如 PowerShell 默认），
        # 与 /jzl/import_assets 的素材库解析保持一致的容错策略
        with open(_last_script_file(), "r", encoding="utf-8-sig") as f:
            d = json.load(f)
        if not d or not isinstance(d.get("script"), str) or not d["script"].strip():
            return None
        shots = [s.strip() for s in re.findall(r'\[SHOT_START\](.*?)\[SHOT_END\]', d["script"], re.DOTALL)]
        d["shots"] = shots
        d["shot_count"] = len(shots)
        return d
    except Exception:
        return None


def _shot_blocks(script):
    """提示词里的 [SHOT_START]…[SHOT_END] 分段块列表。"""
    return [s.strip() for s in re.findall(r'\[SHOT_START\](.*?)\[SHOT_END\]', script or "", re.DOTALL)]


def _pt_seg_count(script):
    """穿透生成模式的生成段数：提示词里有几段就生成几段（0 = 未识别到分段块）。

    不使用「生成视频数量」设定值：设定值与剧本实际段数不一致时，旧逻辑会直接报错终止，
    或按设定值多生成空占位段。现在一律以提示词实际分段数为准（上限 SEGMENT_COUNT_MAX）。
    """
    return min(SEGMENT_COUNT_MAX, len(_shot_blocks(script)))


def _check_decomposed_script(script, video_count, auto_count=False, tag="管理器"):
    """穿透生成模式前置校验：必须使用「拆解模式」拆解好的提示词。

    返回 (err_msg | None, 实际分段数)。err_msg 非空 → 调用方报错终止、不生成。
    ① 必须有 [SHOT_START]…[SHOT_END] 分段块；② 每段必须含 ===H3_PROMPT=== 六段正文。
    ③ 段数一律自动对齐提示词实际分段数（不再受「生成视频数量」约束）：设定值与剧本不一致时
       既不报错终止，也不会按设定值多生成空占位段，只打印一行提示。
    """
    shots = _shot_blocks(script)
    if not shots:
        return ("提示词格式不正确：未识别到 [SHOT_START]…[SHOT_END] 分段块。"
                "穿透生成模式必须使用「拆解模式」拆解好的提示词（纯文本故事 / 手写草稿不能直接生成）。", 0)
    noh3 = [i + 1 for i, s in enumerate(shots) if "===H3_PROMPT===" not in s]
    if noh3:
        return (f"提示词格式不正确：第 {', '.join(str(x) for x in noh3[:6])}{'…' if len(noh3) > 6 else ''} 段"
                f"缺少 ===H3_PROMPT=== 六段提示词正文（不是「拆解模式」的输出）。", len(shots))
    pt_n = min(SEGMENT_COUNT_MAX, len(shots))
    if len(shots) > SEGMENT_COUNT_MAX:
        print(f"[JZL-{tag}] ⚠️ 提示词有 {len(shots)} 段，超过段数上限 {SEGMENT_COUNT_MAX} 段 → "
              f"只生成前 {SEGMENT_COUNT_MAX} 段")
    if not auto_count:
        try:
            want = int(video_count)
        except Exception:
            want = 0
        if want and want != pt_n:
            print(f"[JZL-{tag}] 🔒 穿透生成：提示词实际 {pt_n} 段，已忽略「生成{want}段」设定 → "
                  f"按提示词 {pt_n} 段自动对齐（不报错、也不会多生成空占位段）")
    miss = [i + 1 for i, s in enumerate(shots) if not re.search(r"\*\*(?:时长|Duration)\*\*\s*[:：]", s)]
    if miss:
        print(f"[JZL-{tag}] 提示：第 {', '.join(str(x) for x in miss[:6])}{'…' if len(miss) > 6 else ''} 段未写 "
              f"**时长**/**Duration** 字段 → 该段按节点设定时长生成（用「拆解模式」产物才能逐段动态时长）")
    return (None, pt_n)


_SCRIPT_TAG_HINTS = (
    (r'===H3_PROMPT===', "H3 六段提示词标记（===H3_PROMPT===）"),
    (r'(?m)^\s*(?:subject_definitions|summary|retention_analysis|detailed_description|overall_soundscape|non_diegetic_music)\s*[:：]',
     "六段字段（subject_definitions / detailed_description …）"),
    (r'\[SHOT_START\]|\[SHOT_END\]', "分段块标记（[SHOT_START]…[SHOT_END]）"),
    (r'===\s*(?:SCENE|VIDEO|AUDIO)_INSTRUCTION\s*===', "调度指令（===SCENE_INSTRUCTION=== …）"),
    (r'(?m)^\s*###\s*Video_\d+', "分段标题（### Video_001）"),
    (r'\*\*(?:时长|Duration)\*\*\s*[:：]', "分段信息字段（**时长** / **Duration**）"),
)


def _check_natural_language_input(text):
    """故事拆解 / 故事扩写模式输入校验：必须是自然语言故事，不能是已拆解的提示词。

    命中任一六段式/分段标签 → 返回错误描述；自然语言（无标签）→ None。
    """
    t = str(text or "")
    if not t.strip():
        return None
    hits = [name for pat, name in _SCRIPT_TAG_HINTS if re.search(pat, t)]
    if not hits:
        return None
    return ("提示词格式不正确：故事拆解模式与故事扩写必须使用自然语言提示词，不得包含 "
            + "、".join(hits) + "。若要直接用已拆解的提示词生成视频，请改用「🪄 穿透生成模式」")


# ── 生成核心：分段 / 编码 / 采样 / 解码 ──────────────────────

def _slot_name(slot):
    """调度槽位（如「角色A」/「角色:角色A」）→ 纯名字。"""
    if isinstance(slot, str) and ":" in slot:
        return slot.split(":", 1)[-1].strip()
    return str(slot).strip()


def _parse_four_in_one(content):
    """解析分段四段格式，返回 (h3_prompt, scene, video, audio)。复刻分段处理中心。"""
    h3, scene, video, audio = "", "{}", "{}", "{}"
    for section in re.split(r'\n(?====)', content or ""):
        section = section.strip()
        if section.startswith("===H3_PROMPT==="):
            h3 = section[len("===H3_PROMPT==="):].strip()
        elif section.startswith("===SCENE_INSTRUCTION==="):
            scene = section[len("===SCENE_INSTRUCTION==="):].strip()
        elif section.startswith("===VIDEO_INSTRUCTION==="):
            video = section[len("===VIDEO_INSTRUCTION==="):].strip()
        elif section.startswith("===AUDIO_INSTRUCTION==="):
            audio = section[len("===AUDIO_INSTRUCTION==="):].strip()
    return h3, scene, video, audio


def _collect_slots_ex(raw, kind, limit):
    """按调度指令从全局资产池取 kind 类资产，返回 [(槽位名, 数据)]（≤limit）。

    与「场景/视频/音频调度」节点共用同一套规则（story_nodes 的 normalize_slots /
    _parse_slots / _get_from_pool / _match_name）：槽位名先经 JZL_SLOT_MAP 精确映射为
    资产名，再走共享池匹配（精确→模糊），保证管理器与真实调度节点行为一致。
    保留槽位名是为了打印「真实调用信息」（槽位名=image N / Audio N）。
    """
    from .story_nodes import _parse_slots, normalize_slots
    try:
        normalized = normalize_slots(raw) if isinstance(raw, str) else raw
    except Exception:
        normalized = raw
    out = []
    for slot in _parse_slots(normalized):
        if len(out) >= limit:
            break
        name = _slot_name(slot)
        asset_name = JZL_SLOT_MAP.get(name, name)
        data = _get_from_pool(asset_name, kind=kind)
        if data is not None:
            out.append((name, data))
        else:
            # LLM 引用了槽位但池里没有（素材未上传文件/文件缺失）→ 本段退化成无该参考。
            # 不提示的话用户只会看到「参考 0 图」，无从判断原因。
            _log_once(f"[JZL-素材] ⚠️ 参考槽位「{name}」未载入素材池（{asset_name}）"
                      f"→ 该参考已忽略；请检查对应素材是否已上传文件")
    return out


def _collect_refs_with_names(scene, vid, aud, mention_names):
    """按调度指令 + @引用收集参考素材，返回 (ref_images, ref_videos, ref_audios, names)。

    names = {"image"/"video"/"audio": [槽位名…]}，与三个列表同序 —— 供编码阶段回填
    「真实调用信息」。总数上限 12：超出时先丢视频、再丢图片，**音频最后才丢**
    （音色/配乐是用户明确引用的参考，不能被静默丢掉；9图+3音频=12 正常不会触发）。
    """
    img_pairs = _collect_slots_ex(scene, "image", 9)
    vid_pairs = _collect_slots_ex(vid, "video", 3)
    aud_pairs = _collect_slots_ex(aud, "audio", 3)
    ref_images = [d for _, d in img_pairs]
    ref_videos = [d for _, d in vid_pairs]
    ref_audios = [d for _, d in aud_pairs]
    names = {"image": [n for n, _ in img_pairs],
             "video": [n for n, _ in vid_pairs],
             "audio": [n for n, _ in aud_pairs]}
    for mname in (mention_names or []):
        kind, data = _get_asset_by_name(mname)
        if data is None:
            continue
        if kind == "image" and len(ref_images) < 9:
            ref_images.append(data)
            names["image"].append(mname)
        elif kind == "video" and len(ref_videos) < 3:
            ref_videos.append(data)
            names["video"].append(mname)
        elif kind == "audio" and len(ref_audios) < 3:
            ref_audios.append(data)
            names["audio"].append(mname)
    dropped = []
    while len(ref_images) + len(ref_videos) + len(ref_audios) > 12:
        if ref_videos:
            ref_videos.pop()
            dropped.append(names["video"].pop())
        elif ref_images:
            ref_images.pop()
            dropped.append(names["image"].pop())
        else:
            ref_audios.pop()
            dropped.append(names["audio"].pop())
    if dropped:
        _log_once(f"[JZL-素材] ⚠️ 参考总数超过 12 上限 → 已丢弃：{'、'.join(dropped)}"
                  f"（丢弃优先级：视频 → 图片 → 音频）")
    return ref_images, ref_videos, ref_audios, names


def _match_asset(a, b):
    """资产名模糊匹配（去空格互相包含，或分词交集）。"""
    sa, sb = (a or "").strip().lower(), (b or "").strip().lower()
    if not sa or not sb:
        return False
    if sa in sb or sb in sa:
        return True
    # 去空格后互相包含（@引用无空格 vs 资产名带空格）
    na = re.sub(r'\s+', '', sa)
    nb = re.sub(r'\s+', '', sb)
    if na and nb and (na in nb or nb in na):
        return True
    ta = {t for t in re.split(r'[-\s_（(）):：,，、/]+', sa) if t}
    tb = {t for t in re.split(r'[-\s_（(）):：,，、/]+', sb) if t}
    return bool(ta & tb)


def _extract_mentions(text):
    """从提示词里提取资产引用（「图片N…」「视频N…」「音频N…」格式），
    返回 list[str]，并把引用从文本移除（引用仅用于匹配参考素材，不进入模型文本）。

    前端富文本插入的是去空格资产名（如「图片1角色碗碗」），本函数按资产名前缀识别。
    """
    names = []
    cleaned = text or ""

    def _repl(m):
        names.append(m.group(0))
        return ""

    cleaned = re.sub(r'(?:图片|视频|音频)\d+[^\s@，。；,.、]*', _repl, cleaned)
    return names, cleaned


def _get_asset_by_name(name):
    """按名字从资产池精确/模糊取资产，返回 (kind, tensor)。"""
    if not JZL_ASSET_POOL or not name:
        return None, None
    if name in JZL_ASSET_POOL:
        item = JZL_ASSET_POOL[name]
        return item.get("kind"), item.get("data")
    for key, item in JZL_ASSET_POOL.items():
        if _match_asset(name, key):
            return item.get("kind"), item.get("data")
    return None, None


def _get_from_pool(name, kind=None):
    """从本模块独立资产池按名取 tensor（规则同 story_nodes._get_from_pool）。

    本模块自带 JZL_ASSET_POOL（与 nodes_asset_manager.JZL_ASSET_POOL 完全独立），
    因此不能复用 story_nodes 的读取函数——那会去读原「短剧导演台」模块的全局池。
    """
    if not JZL_ASSET_POOL or not name:
        return None
    if name in JZL_ASSET_POOL:
        item = JZL_ASSET_POOL[name]
        if kind is None or item.get("kind") == kind:
            return item.get("data")
    for key, item in JZL_ASSET_POOL.items():
        if kind is not None and item.get("kind") != kind:
            continue
        if _match_asset(name, key):
            return item.get("data")
    return None


def _encode_ref_audio(audio_vae, audio):
    """复刻官方 ref 音频编码：waveform → 归一化 latent。

    重采样走 `comfy.audio.resample`（与官方节点一致）：语义同 torchaudio 的带限 sinc，
    但不依赖 torchaudio —— 上游已把 torchaudio.functional.resample 换掉，本插件跟随。
    """
    waveform = audio["waveform"]  # [B, C, L]
    sr = audio["sample_rate"]
    vae_sr = getattr(audio_vae, "audio_sample_rate", 32000)
    if sr != vae_sr:
        _rs = getattr(_comfy_audio, "resample", None)
        if _rs is not None:
            waveform = _rs(waveform, sr, vae_sr)
        else:                                       # ComfyUI < 0.37.0 没有 comfy.audio → 回退 torchaudio
            waveform = torchaudio.functional.resample(waveform, sr, vae_sr)
    z = audio_vae.encode(waveform[:1].movedim(1, -1))  # [1, 32, 2, T]
    return z, z.shape[-1]


def _vae_kind(vae):
    """MiniMax H3 有两种 VAE：视觉(MiniMaxH3VideoVAE) / 音频(MiniMaxH3AudioVAE)。

    返回 'video' / 'audio' / 'unknown'（按 first_stage_model 的类名与模块判定）。
    """
    try:
        fsm = getattr(vae, "first_stage_model", None)
        if fsm is None:
            return "unknown"
        mod = f"{type(fsm).__module__ or ''}".lower()
        name = f"{type(fsm).__name__ or ''}".lower()
        if "audio" in mod or "audio" in name:
            return "audio"
        if "minimax" in mod or "minimax" in name or name.endswith("vae"):
            return "video"
        return "unknown"
    except Exception:
        return "unknown"


def _vae_type_name(vae):
    try:
        return type(getattr(vae, "first_stage_model", vae)).__name__
    except Exception:
        return "?"


def _assert_vae_roles(vae, audio_vae):
    """接线自检：视觉/音频 VAE 接错端口时给出可操作报错，而不是晦涩的 unpack 错误。

    真实案例（N 卡用户现场日志确认）：把 checkpoint 加载器的「音频VAE」接到本节点「视觉VAE」口，
    图像编码于是走到 comfy/ldm/minimax/audio_vae.py 的 encode()（它期望 [B,2,L] 波形张量），
    抛 `too many values to unpack (expected 3)`，最终表现为「本段未落盘任何视频」。
    """
    if vae is not None and _vae_kind(vae) == "audio":
        raise RuntimeError(
            f"[接线错误] 「视觉VAE」口接的是**音频 VAE**（{_vae_type_name(vae)}）：\n"
            f"  图像编码会走音频 VAE，它期望 [B,2,L] 波形张量，所以报 too many values to unpack (expected 3)。\n"
            f"  修法：把 checkpoint 加载器的「视觉 / 视频 VAE」（MiniMaxH3VideoVAE）接到本节点「视觉VAE」口，\n"
            f"        把「音频 VAE」（MiniMaxH3AudioVAE）接到「音频VAE」口 —— 两个口不能接反。\n"
            f"  当前识别：视觉VAE口={_vae_type_name(vae)}，音频VAE口={_vae_type_name(audio_vae) if audio_vae is not None else '未接'}")
    if audio_vae is not None and _vae_kind(audio_vae) == "video":
        raise RuntimeError(
            f"[接线错误] 「音频VAE」口接的是**视觉 VAE**（{_vae_type_name(audio_vae)}）：\n"
            f"  音频编解码需要音频 VAE（MiniMaxH3AudioVAE）。\n"
            f"  修法：把「音频 VAE」接到「音频VAE」口，「视觉 VAE」接到「视觉VAE」口 —— 两个口不能接反。\n"
            f"  当前识别：视觉VAE口={_vae_type_name(vae) if vae is not None else '未接'}，音频VAE口={_vae_type_name(audio_vae)}")


def _check_official_drift():
    """一次性对拍：本包内置的官方 MiniMax H3 辅助函数 vs 用户机器上官方模块的输出。

    本包（nodes.py）为兼容内置了一份官方 helpers。若用户的 ComfyUI 版本改动了这些函数
    （返回元数 / 画布规则 / 帧数对齐变了），就会出现「只有别人的电脑报错、开发者本机永远复现不了」
    的怪问题（典型症状就是 `too many values to unpack (expected N)`）。这里直接对拍并明确点名。
    """
    if getattr(_check_official_drift, "_done", False):
        return
    _check_official_drift._done = True
    try:
        from . import nodes as _ours
        import comfy_extras.nodes_minimax_h3 as _off
    except Exception:
        return
    diffs = []
    try:
        for _len in (5, 22, 39, 120, 192):
            a, b = _ours.temporal_shape(_len), _off.temporal_shape(_len)
            if tuple(a) != tuple(b):
                diffs.append(f"temporal_shape({_len}): 本包={tuple(a)} 官方={tuple(b)}")
    except Exception as e:
        diffs.append(f"temporal_shape 对拍异常：{type(e).__name__}: {e}")
    try:
        for _wh in ((832, 480), (480, 832), (1280, 720)):
            a, b = _ours.adapt_canvas(*_wh), _off.adapt_canvas(*_wh)
            if tuple(a) != tuple(b):
                diffs.append(f"adapt_canvas{_wh}: 本包={tuple(a)} 官方={tuple(b)}")
    except Exception as e:
        diffs.append(f"adapt_canvas 对拍异常：{type(e).__name__}: {e}")
    if diffs:
        print("[JZL-管理器] ⚠️ 官方 MiniMax H3 代码与「本包内置版本」不一致（ComfyUI 版本漂移）：")
        for d in diffs[:6]:
            print(f"[JZL-管理器]    - {d}")
        print("[JZL-管理器]    这很可能就是「只有别人的电脑报错」的原因，请把这几行连同完整日志回传。")


def _shrink_size(w, h, ratio):
    """(w,h) × ratio 后按 32 对齐（用于「编码设置」里的输入视频缩小 / 文本视觉缩小）。

    ratio=1.0 时原样返回（保证默认行为与不设该选项完全一致）；下限 32 像素。
    """
    try:
        k = float(ratio if ratio is not None else 1.0)
    except Exception:
        k = 1.0
    if abs(k - 1.0) < 1e-9:
        return int(w), int(h)
    nw = max(CANVAS_MULTIPLE, int(round(int(w) * k / CANVAS_MULTIPLE)) * CANVAS_MULTIPLE)
    nh = max(CANVAS_MULTIPLE, int(round(int(h) * k / CANVAS_MULTIPLE)) * CANVAS_MULTIPLE)
    return nw, nh


def _encode_ref_to_video(clip, vae, audio_vae, prompt, width, height, length,
                         ref_images=None, ref_videos=None, ref_video_audios=None,
                         ref_audios=None, ref_image_size="match", ref_scale=1.0,
                         slot_names=None, probe=None, defer=None, ref_video_fps=24.0,
                         video_shrink=1.0, vision_shrink=1.0):
    """复刻官方 MiniMaxH3ReferenceToVideo 编码（va2va / ref2va）。

    slot_names/probe：可选，用于回填「真实调用信息」——probe 会被写入
    {"images": [(槽位名, 0基图序号)], "videos": [(槽位名, <Video N> 的 N)], "audios": [(槽位名, <Audio N> 的 N)]}，
    记录的是**实际进入编码的项**（被跳过的项不会出现），供调用方打印真实调用结果。

    video_shrink / vision_shrink：**编码设置**用的比例（相对「生成分辨率」，1.0 = 同尺寸）。
    · video_shrink 只影响**送进 VAE 的参考视频编码画布**（= 生成画布 × 该比例，32 对齐）：
      参考块自带 latent_h/latent_w，所以缩小完全合法，DiT 只是拿到更小的参考块；
      编码/采样开销 ∝ 短边²，×0.5 ≈ 快 4 倍。
    · vision_shrink 只影响**送进文本编码器(Qwen)的参考帧**（= 编码尺寸 × 该比例）：
      视觉 token 随面积下降，文本编码这一步（多窗口时能占几分钟）会明显变快；DiT 参考 latent 不受影响。
    · MiniMax-H3 的 VAE **本身已经内置空间分块 + 17 帧时间分块**（`first_stage_model.tiling=True`），
      官方「VAE Encode (Tiled)」的 tile 参数对它不生效（`encode_tiled()` 直接 return self.encode(x)）。
      所以想给高分辨率源片提速，只能从"喂进去的画面分辨率"入手 —— 就是上面这两个比例（+ 参考图放大）。

    defer：传一个 list 时**只做 VAE 部分**，把 (clip, prompt, ref_items, ref_blocks) 追加进去并
    返回 (None, latent)。调用方之后再统一调用 `_cond_from_parts` 完成文本编码 ——
    这样长视频多窗口时，VAE 和文本编码器各自只加载一次（否则会被反复换出换入，
    表现就是「第一段正常、第二段卡死」）。
    """
    _check_official_drift()
    _assert_vae_roles(vae, audio_vae)
    latent, frame_count = _empty_av_latent(width, height, length)

    names = slot_names or {}
    _in_names = list(names.get("image") or [])
    _vd_names = list(names.get("video") or [])
    _au_names = list(names.get("audio") or [])
    if probe is not None:
        probe.setdefault("images", [])
        probe.setdefault("videos", [])
        probe.setdefault("audios", [])

    def _nm(lst, pos):
        return lst[pos] if 0 <= pos < len(lst) else f"#{pos}"

    ref_items = []   # tokenizer 呈现顺序
    ref_blocks = []  # DiT payload 顺序
    # <Audio N> 编号必须与 tokenizer 的 counters["audio"] 完全一致：视频自带音轨也占一个编号，
    # 且排在独立音频之前（否则「有视频音轨」分段里独立音频的 N 会偏小，日志与提示词对不上）。
    _audio_n = 0

    for pos, img in enumerate(ref_images or []):
        if img is None:
            continue
        h, w = img.shape[1], img.shape[2]
        if ref_image_size == "match":
            # 「参考图片放大」= 相对生成分辨率的**线性倍率**：
            # 图片等比缩放到「面积 = 画布面积 × ref_scale²」（同宽高比时正好是各边 × ref_scale）。
            # 只受绝对上限约束（短边 ≤ REF_IMAGE_SHORT_EDGE）；不能写成 min(1.0, ...)，否则放大无效。
            scale = float(ref_scale) * math.sqrt((width * height) / float(w * h))
            scale = min(scale, max(1.0, REF_IMAGE_SHORT_EDGE / float(min(w, h))))
        else:
            scale = min(1.0, REF_IMAGE_SHORT_EDGE / min(w, h))
        tw = max(CANVAS_MULTIPLE, round(w * scale / CANVAS_MULTIPLE) * CANVAS_MULTIPLE)
        th = max(CANVAS_MULTIPLE, round(h * scale / CANVAS_MULTIPLE) * CANVAS_MULTIPLE)
        resized = _resize(img[:1], tw, th, "disabled")
        z = vae.encode(resized)
        # 文本编码用的视觉图：按 vision_shrink 相对「编码尺寸」缩小（不影响 DiT 的 latent）
        vw_, vh_ = _shrink_size(tw, th, vision_shrink)
        vis = resized if (vw_, vh_) == (tw, th) else _resize(resized, vw_, vh_, "disabled")
        ref_items.append({"type": "image", "data": vis})
        ref_blocks.append({"kind": "image", "latent_h": th // 16, "latent_w": tw // 16, "latent": z})
        if probe is not None:
            probe["images"].append((_nm(_in_names, pos), len(probe["images"])))

    # 视频未被引用时，视频音轨端口必须彻底关闭：否则音频会被当成「视频音轨」送进音轨通道，
    # 结果既丢了独立音频参考（ref_audios），又让音轨与并不存在的视频配对。
    ref_video_audios = (ref_video_audios or []) if (ref_videos and len(ref_videos) > 0) else []
    for pos, video_frames in enumerate(ref_videos or []):
        if video_frames is None:
            continue
        soundtrack = ref_video_audios[pos] if pos < len(ref_video_audios) else None
        # 「输入视频缩小」= 参考视频的编码画布 = 生成画布 × video_shrink（32 对齐）。
        # 生成画布本身由调用方决定（本节点传进来的参考帧已按画布切好）。
        cw, ch = _shrink_size(width, height, video_shrink)
        frames = _resize(video_frames, cw, ch, "disabled")
        if frames.shape[0] > frame_count:
            frames = frames[:frame_count]
        n = frames.shape[0]
        if n < 5:
            continue  # 官方要求 ≥5 帧，不足则跳过该参考
        while n % 17 != 5:
            n -= 1
        frames = frames[:n]
        z = vae.encode(frames)
        audio_latent, ref_audio_t = (None, 0)
        if soundtrack is not None:
            audio_latent, ref_audio_t = _encode_ref_audio(audio_vae, soundtrack)
            ref_items.append({"type": "audio"})
            _audio_n += 1          # 音轨占用一个 <Audio N> 编号
        # 视觉 token 固定「原始 24fps 下每 12 帧取 1 张」（= 每 0.5 秒一张）：
        # 参考视频抽过帧后帧数变少，这里仍然每 12 帧取一张 → 视觉 token 同比减少（文本编码更快），
        # 时间戳按抽帧后的真实帧率算 → 覆盖的时长不变。
        # 注意：DiT 看到的参考视频仍是**全部帧**（ref_blocks 里的 latent），这里只影响文本编码的视觉通路。
        _fps = float(ref_video_fps or 24.0)
        _stride = max(1, int(round(24.0 / 2.0)))
        if frames.shape[0] >= 4:      # 兜底：至少留 4 张，别让短窗口只剩 1~2 张
            _stride = min(_stride, max(1, int(frames.shape[0]) // 4))
        sample_idx = list(range(0, frames.shape[0], _stride))
        qwen_frames = frames[sample_idx]
        _vw, _vh = _shrink_size(cw, ch, vision_shrink)   # 文本视觉缩小（DiT 参考 latent 不受影响）
        if (_vw, _vh) != (cw, ch):
            qwen_frames = _resize(qwen_frames, _vw, _vh, "disabled")
        ref_items.append({"type": "video", "data": qwen_frames,
                          "timestamps": [i * _stride / _fps for i in range(len(sample_idx))]})
        ref_blocks.append({"kind": "video_audio" if ref_audio_t else "video",
                           "latent_t": z.shape[2], "latent_h": ch // 16, "latent_w": cw // 16,
                           "ref_audio_t": ref_audio_t, "latent": z, "audio_latent": audio_latent})
        if probe is not None:
            probe["videos"].append((_nm(_vd_names, pos), len(probe["videos"]) + 1))

    for pos, audio in enumerate(ref_audios or []):
        if audio is None:
            continue
        audio_latent, ref_audio_t = _encode_ref_audio(audio_vae, audio)
        ref_items.append({"type": "audio"})
        ref_blocks.append({"kind": "audio", "ref_audio_t": ref_audio_t, "audio_latent": audio_latent})
        _audio_n += 1
        if probe is not None:
            probe["audios"].append((_nm(_au_names, pos), _audio_n, _audio_src_desc(audio, ref_audio_t)))

    if defer is not None:
        defer.append({"clip": clip, "prompt": prompt,
                      "ref_items": ref_items, "ref_blocks": ref_blocks})
        return None, latent
    tokens = clip.tokenize(prompt, minimax_ref_items=ref_items)
    cond = clip.encode_from_tokens_scheduled(tokens)
    if ref_blocks:
        cond = node_helpers.conditioning_set_values(cond, {"minimax_refs": ref_blocks})
    return cond, latent


def _cond_from_parts(clip, prompt, ref_items, ref_blocks):
    """把「VAE 已经算好的参考块」编码成 conditioning（文本编码器只在这一步用到）。"""
    tokens = clip.tokenize(prompt, minimax_ref_items=ref_items)
    cond = clip.encode_from_tokens_scheduled(tokens)
    if ref_blocks:
        cond = node_helpers.conditioning_set_values(cond, {"minimax_refs": ref_blocks})
    return cond


def _audio_src_desc(audio, ref_audio_t):
    """音频来源描述：源时长 → 编码出的 latent token 数（证明「确实用了这个文件」）。"""
    try:
        sr = int(audio.get("sample_rate") or 0)
        wf = audio.get("waveform")
        n = int(wf.shape[-1]) if wf is not None else 0
        if sr > 0 and n > 0:
            return f"源 {n / float(sr):.2f}s → {int(ref_audio_t)} token"
    except Exception:
        pass
    return f"{int(ref_audio_t or 0)} token"


def _fmt_call_info(probe):
    """把编码阶段回填的**真实**调用记录格式化为一行：槽位名=image N / Video N / Audio N。

    image N 是 0 基图序号（对应提示词里 <Picture N+1>）；Video/Audio N 即提示词里的
    <Video N>/<Audio N> 编号。记录来自实际进入编码的项，被跳过/未载入的参考不会出现。
    """
    if not probe:
        return ""
    parts = []

    def _emit(items, kind):
        for it in (items or []):
            it = tuple(it)
            nm, ix = it[0], it[1]
            extra = it[2] if len(it) > 2 else None
            parts.append(f"{nm}={kind} {ix}" + (f"（{extra}）" if extra else ""))

    _emit(probe.get("images"), "image")
    _emit(probe.get("videos"), "Video")
    _emit(probe.get("audios"), "Audio")
    return " 丨 ".join(parts)


def _encode_refs(tag, seg_label, clip, vae, audio_vae, prompt, width, height, length,
                 ref_images, ref_videos, ref_audios, ref_names, ref_scale=1.0, model=None):
    """ref2va 编码统一入口：编码后打印**真实**调用信息（槽位名=image N / Video N / Audio N）。

    生成路径固定 ref2va（多参考）——不存在 fl2va 首尾帧路径。视频未被引用时，
    视频与视频音轨端口由 _encode_ref_to_video 强制关闭，音频只会走独立音频端口。
    """
    probe = {}
    cond, latent = _encode_ref_to_video(
        clip, vae, audio_vae, prompt, width, height, length,
        ref_images=ref_images, ref_videos=ref_videos,
        ref_video_audios=[],       # 管理器不产出「视频音轨」；无视频时编码函数会硬关该端口
        ref_audios=ref_audios,     # 音频素材（音色/配乐）都是独立参考音频
        ref_scale=ref_scale, slot_names=ref_names, probe=probe)
    info = _fmt_call_info(probe)
    print(f"[JZL-{tag}] {seg_label}调用信息：{info if info else '（纯文本，无参考素材）'}")
    if model is not None:
        _warn_audio_ref_variant(model, bool(ref_audios), tag)
    return cond, latent


def _model_ckpt_name(model):
    """反查当前加载的 checkpoint 文件名（用于判断 t2va / fl2va / ref2va 变体）。

    ComfyUI 的 load_torch_file 会给每个权重的 storage 打上来源路径
    （comfy.storage.annotate_state_dict → untyped_storage()._comfy_source_path），
    这里顺着权重读回来；读不到就返回 None（此时不做变体断言，只给通用提示）。
    """
    try:
        real = getattr(model, "model", model)
        for i, p in enumerate(real.parameters()):
            if i > 800:
                break
            st = getattr(p, "untyped_storage", None)
            if st is None:
                continue
            path = getattr(st(), "_comfy_source_path", None)
            if path:
                return os.path.basename(str(path))
    except Exception:
        pass
    return None


def _warn_audio_ref_variant(model, has_audio_refs, tag):
    """音色参考只有 ref2va 一条通路，这里把「模型变体不匹配」这个静默失败点说出来。

    H3 的 t2va / fl2va / ref2va 是**同一套架构的三个任务变体**（ComfyUI 源码
    comfy/ldm/minimax/model.py 顶部注明：t2va/fl2va = [text | cond rows | audio | video]，
    ref2va = [text | reference blocks | audio | video]）。参考**图片**能通过 tokenizer 的
    视觉嵌入进入文本流，所以在任何变体上都"看起来生效"；而参考**音频**在 tokenizer 里
    只有一个 `<Audio N>: ` 文本标签、没有任何嵌入，完全依赖 ref2va 的 reference blocks
    → 加载 fl2va/t2va 变体时音色必然完全无效（且不报错）。故此处点名提示。
    """
    if not has_audio_refs:
        return
    name = _model_ckpt_name(model) or ""
    low = name.lower()
    if low and "ref2va" not in low and ("fl2va" in low or "t2va" in low):
        try:
            alts = [n for n in folder_paths.get_filename_list("diffusion_models")
                    if "ref2va" in n.lower()]
        except Exception:
            alts = []
        hint = ("；磁盘上可用的 ref2va 模型：" + "、".join(alts[:4])) if alts else ""
        _log_once(f"[JZL-{tag}] ⚠️ 当前加载的模型是「{name}」（fl2va/t2va 变体）→ **不支持参考素材**。"
                  f"参考音频只有 ref2va 的 reference blocks 一条通路，所以音色会完全无效"
                  f"（参考图片还能走视觉嵌入，所以看起来正常）。请改用 ref2va 变体模型{hint}")
    else:
        _log_once(f"[JZL-{tag}] ℹ️ 音色参考只通过 ref2va 的 reference blocks 生效"
                  f"（<Audio N> 在文本里只是个标签、没有嵌入）。若音色未生效，"
                  f"请确认当前加载的是 ref2va 变体模型——fl2va/t2va 会静默忽略参考音频")


def _sample_av(model, positive, latent, sample_decode, seed):
    """MiniMax H3 采样：NestedTensor(视频+音频) → 去噪 latent。"""
    _ensure_safe_attention(model)   # 50 系 + xformers：cutlass attention 不可用 → 自动回退 PyTorch SDPA
    steps = int(sample_decode.get("steps", 4) or 4)
    cfg = float(sample_decode.get("cfg", 1.0) or 1.0)
    denoise = float(sample_decode.get("denoise", 1.0) or 1.0)
    sampler_name = sample_decode.get("sampler", "res_multistep") or "res_multistep"
    scheduler = sample_decode.get("scheduler", "simple") or "simple"

    latent_image = latent["samples"]
    # 遮罩前缀（人物替换的段间衔接）会带一个 noise_mask：保护区不参与去噪。
    # 导演台从不设这个键，所以这里对它是零影响。
    noise_mask = latent.get("noise_mask") if isinstance(latent, dict) else None
    negative = []  # 空 negative（cfg=1 时不参与；[] 可安全通过 convert_cond）
    noise = comfy.sample.prepare_noise(latent_image, seed, None)
    disable_pbar = not comfy.utils.PROGRESS_BAR_ENABLED
    samples = comfy.sample.sample(
        model, noise, steps, cfg, sampler_name, scheduler,
        positive, negative, latent_image,
        denoise=denoise, disable_pbar=disable_pbar, seed=seed, noise_mask=noise_mask,
    )
    return samples


def _sample_av_custom_sigmas(model, positive, latent, sigmas_text, sampler_name, seed, cfg=1.0):
    """自定义 Sigmas 采样（一采 / 二采共用）：按 1190 工作流 ManualSigmas → SamplerCustomAdvanced 方式采样。

    直接把 sigmas 序列（如 "0.8500, 0.6316, 0.3158, 0.0000"）喂给采样器，不走调度器；
    sampler 用二采「K采样器」，cfg 沿用一采，种子与一采共享。
    """
    import re as _re
    latent_image = latent["samples"]
    noise_mask = latent.get("noise_mask") if isinstance(latent, dict) else None
    negative = []  # 空 negative（cfg=1 时不参与）
    values = [float(x) for x in _re.findall(r"[-+]?(?:\d*\.*\d+)", sigmas_text or "")]
    if len(values) < 2:
        raise RuntimeError("自定义 Sigmas 无效：请填写形如 0.8500, 0.6316, 0.3158, 0.0000（至少 2 个，末位通常为 0）")
    sigmas = torch.FloatTensor(values)
    noise = comfy.sample.prepare_noise(latent_image, seed, None)
    sampler = comfy.samplers.sampler_object(sampler_name or "euler")
    disable_pbar = not comfy.utils.PROGRESS_BAR_ENABLED
    samples = comfy.sample.sample_custom(
        model, noise, float(cfg), sampler, sigmas, positive, negative, latent_image,
        disable_pbar=disable_pbar, seed=seed, noise_mask=noise_mask,
    )
    return samples


_JZL_UP_MODEL_INFO = {}
# 每段都会重算/重复触发的日志 → 同一句只打印一次
_JZL_LOG_ONCE_SEEN = set()


class _JzlQuietSelfLift(logging.Filter):
    """精简内置 SelfLift 副本的 INFO 日志：只去掉逐行刷屏，保留采样进度与耗时。

    上游一次运行会打十几行 INFO。这里仅屏蔽「每步一行 / 起止重复行 / 毫秒级子项」，
    保留 `[SelfLift plan]`、`[SelfLift upscaler]`、各阶段 `*_total` 与 `paired_lifts` ——
    仍能看出本次跑到哪一步、慢在哪个阶段。需要完整日志时设环境变量 SELFLIFT_VERBOSE=1。
    """

    _MUTE = (
        "] low_resolution step ",            # 低分辨率每步一行（tqdm 进度条已给出进度）
        "] high_resolution step ",           # 高分辨率每步一行
        "] low_resolution start",            # 与 low_resolution total 重复
        "] high_resolution start",           # 与 high_resolution total 重复
        "] transition start",                # 与 transition total 重复
        "] transition prepare_endpoint:",    # 毫秒级子项（已含在 transition total）
        "] transition correction_and_debug:",
        "] transition renoise:",
    )

    def filter(self, record):
        if record.levelno >= logging.WARNING:
            return True
        if os.environ.get("SELFLIFT_VERBOSE", "0") == "1":
            return True
        try:
            msg = record.getMessage()
        except Exception:
            return True
        if not msg.startswith("[SelfLift "):
            return True
        return not any(s in msg for s in self._MUTE)


_JZL_FILTER_INSTANCE = _JzlQuietSelfLift()
_JZL_FILTERED_HANDLERS = set()


def _install_log_filters():
    """把 SelfLift 静音过滤器挂到 root logger 及其 handlers（幂等；每次调用都补挂新出现的 handler）。"""
    try:
        root = logging.getLogger()
        if _JZL_FILTER_INSTANCE not in root.filters:
            root.addFilter(_JZL_FILTER_INSTANCE)
        for h in list(root.handlers):
            if id(h) not in _JZL_FILTERED_HANDLERS:
                h.addFilter(_JZL_FILTER_INSTANCE)
                _JZL_FILTERED_HANDLERS.add(id(h))
    except Exception:
        pass


# ═══════════════════════════════════════════════════════════════
#  SelfLift 采样（内置副本 vendor_selflift，不依赖用户另装 comfyui-SelfLift）
# ═══════════════════════════════════════════════════════════════

def _sample_av_selflift(model, positive, latent, sample_decode, seed, vae, tag="管理器"):
    """SelfLift 渐进分辨率采样：低分辨率跑 transition_step 步 → 提升到全分辨率 → 收尾。

    与「SelfLift Progressive Sampler (MiniMax H3)」节点同一份实现（内置副本 vendor_selflift）：
      · sampler 必须是标准 Euler（SelfLift 复用过渡步的预测，NFE 数不变）
      · sigmas 由「调度器 + 采样步数」生成（等同 BasicScheduler）
      · latent_image = 目标分辨率的 H3 AV latent（定义尺寸与时长）
      · vae = H3 视频 VAE（过渡处像素锚点用；rho=0 时跳过 VAE 往返）
    """
    _install_log_filters()   # 屏蔽上游每个阶段/每步的 INFO 刷屏（要完整日志设 SELFLIFT_VERBOSE=1）
    try:
        from .vendor_selflift.nodes import SelfLiftH3Sampler
    except Exception as _e:
        raise RuntimeError(
            f"SelfLift 采样不可用：内置副本 vendor_selflift 加载失败（{type(_e).__name__}: {_e}）"
        ) from _e

    sl = dict((sample_decode or {}).get("selflift") or {})
    # SelfLift 步数是独立配置（默认 8），与常规采样的 steps 互不干扰
    steps = int(sl.get("steps") or SELFLIFT_STEPS_DEFAULT)
    scheduler = (sample_decode or {}).get("scheduler", "simple") or "simple"
    cfg = float((sample_decode or {}).get("cfg", 1.0) or 1.0)
    denoise = float((sample_decode or {}).get("denoise", 1.0) or 1.0)

    if steps < 2:
        raise RuntimeError("SelfLift 采样至少需要 2 步（低分辨率前缀 + 高分辨率收尾）")

    # transition_step 合法区间：[1, 步数-1]（末步必须是高分辨率收尾）
    ts_raw = int(sl.get("transition_step", 6) or 6)
    ts = max(1, min(ts_raw, steps - 1))
    if ts != ts_raw:
        _log_once(f"[JZL-{tag}] ⚠️ SelfLift 过渡步数 {ts_raw} 超出「采样步数 {steps}」允许范围（1~{steps - 1}）→ 已钳制为 {ts}")
    if denoise != 1.0:
        _log_once(f"[JZL-{tag}] ⚠️ SelfLift 采样忽略「降噪系数 {denoise}」（调度由 采样步数+调度器 决定）")

    latent_image = dict(latent or {})
    sigmas = comfy.samplers.calculate_sigmas(
        model.get_model_object("model_sampling"), scheduler, steps)
    sampler = comfy.samplers.sampler_object("euler")   # SelfLift 只接受标准 Euler

    up_raw = str(sl.get("upscaler_model") or "none").strip()
    if up_raw and up_raw.lower() != "none":
        # 二级子目录嗅探：用户/旧配置可能只存了文件名或旧路径 → 统一解析成磁盘上真实存在的相对路径
        _resolved = _resolve_upscaler_entry(up_raw)
        if _resolved is None:
            _avail = [e for e in _selflift_upscaler_options() if e != "none"]
            if _avail:
                up = _avail[0]
                _log_once(f"[JZL-{tag}] ⚠️ SelfLift 放大模型「{up_raw}」在磁盘上找不到 → 已自动改用：{up}")
            else:
                up = "none"
                _log_once(f"[JZL-{tag}] ⚠️ SelfLift 放大模型「{up_raw}」找不到，且 models/latent_upscale_models 下没有 H3 放大模型"
                          f"（含二级子目录）→ 改用 none（nearest 直接提升）")
        else:
            _ok, _p, _sz, _why, _fmt = _upscaler_file_check(_resolved)
            if _ok and _upscaler_arch(_p) == "2d":
                # SelfLift（vendor_selflift/h3_upscaler.py）内置的是 3D 网络：2D 权重读不了 →
                # 换 3D / none，别让整条工作流崩（「二采」已支持 2D，见 _run_upscaler）
                _avail = [e for e in _selflift_upscaler_options() if e != "none"]
                up = _avail[0] if _avail else "none"
                _log_once(f"[JZL-{tag}] ⚠️ SelfLift 放大模型「{_resolved}」是 2D 架构（SelfLift 内置的是 3D 网络）"
                          f" → 已自动改用：{up}")
            elif not _ok:
                raise RuntimeError(
                    f"SelfLift 放大模型不可用：{_resolved}\n  路径：{_p or '（解析失败）'}\n"
                    f"  大小：{_sz} 字节（{_sz / 1048576:.2f} MB）\n  原因：{_why}\n"
                    f"  可用选项：{_selflift_upscaler_options()}")
            else:
                up = _resolved
                _JZL_UP_MODEL_INFO.clear()
                _JZL_UP_MODEL_INFO.update({"name": up, "path": _p, "size": _sz, "bad": False, "why": ""})
    else:
        up = "none"
    rho = float(sl.get("rho", 0.6))
    # 修正强度上下限：默认值对齐上游 SelfLift 节点（w_min=0.5 / w_max=1.0）
    w_min, w_max = float(sl.get("w_min", 0.5)), float(sl.get("w_max", 1.0))
    if rho <= 0.0 and up == "none":
        raise RuntimeError(
            "SelfLift 采样参数无效：rho=0 且 放大模型=none 会同时关闭「SelfLift 修正」与「外部 latent 提升」，"
            "请把 rho 调到 >0（推荐 0.6）或选择一个外部 H3 放大模型")
    _routes = ("外部 latent 提升" if up != "none" else "nearest 直接提升") + \
              (" + 像素锚点修正" if (rho > 0.0 and w_max > 0.0) else "")
    # 「二次采样」在 SelfLift 下无意义（SelfLift 自身即渐进分辨率采样）→ 并进本行说明，不再另占一行
    _skip2 = "（已跳过二次采样）" if (sample_decode or {}).get("second", {}).get("enabled") else ""
    # 「高分辨率分块」+ 衔接 keyframe + 参考素材：上游 h3_tiling 会在 _embed_and_pack 行数不匹配处崩。
    # 内置副本已打补丁（JZL_LOCAL_PATCH_TILE_KEYFRAME）；若补丁因覆盖升级消失则本次自动关闭分块。
    highres_tiling = bool(sl.get("highres_tiling", False))
    if highres_tiling and _selflift_seam_needs_tiling_patch(positive) and not _selflift_tiling_keyframe_patched():
        highres_tiling = False
        _log_once(f"[JZL-{tag}] ⚠️ 本次自动关闭 SelfLift「高分辨率分块」：vendor_selflift/h3_tiling.py 缺少"
                  f"「分块时同步裁窄衔接 keyframe」补丁（多为用上游文件覆盖过该目录所致）；"
                  f"开着会因 cond 行数不匹配直接崩。请按该文件顶部说明重新套用补丁后重启 ComfyUI。"
                  f"本次改用整画布高分辨率（显存占用更高）")
    print(f"[JZL-{tag}] SelfLift 采样：步数 {steps}（低分辨率 {ts} 步 + 高分辨率 {steps - ts} 步）｜"
          f"低分辨率缩放 {sl.get('lowres_scale', 0.5)}｜rho {rho}｜权重 {w_min}/{w_max}｜"
          f"放大模型 {up}｜路径 {_routes}{_skip2}")

    out = SelfLiftH3Sampler().sample(
        model=model, positive=positive, negative=[], vae=vae, latent_image=latent_image,
        sampler=sampler, sigmas=sigmas, seed=int(seed), cfg=cfg,
        transition_step=ts,
        lowres_scale=float(sl.get("lowres_scale", 0.5)),
        rho=rho, w_min=w_min, w_max=w_max,
        upscaler_model=up,
        highres_tiling=highres_tiling,
        upscaler_unload=bool(sl.get("upscaler_unload", True)),
    )[0]
    # SelfLift 节点声明 RETURN_TYPES=("LATENT",)，其 progressive_sample 返回的是
    # LATENT dict（{"samples": NestedTensor}）；本插件内部统一用 NestedTensor（与 _sample_av 一致），
    # 否则下游 _decode_av 会把 dict 当张量传给 vae.decode → AttributeError: 'dict' object has no attribute 'shape'
    if isinstance(out, dict):
        out = out.get("samples", out)
    return out


def _selflift_mode(sample_decode):
    """「采样分类」是否为 SelfLift采样。"""
    return str((sample_decode or {}).get("sample_mode") or SAMPLE_MODE_NORMAL) == SAMPLE_MODE_SELFLIFT


# 内置 vendor_selflift 的「分块时同步裁窄 keyframe cond」补丁标记（见 h3_tiling.py 顶部「本地补丁」）
_JZL_SL_TILING_PATCH_MARK = "JZL_LOCAL_PATCH_TILE_KEYFRAME"
_JZL_SL_TILING_PATCHED = {"checked": False, "value": True}


def _selflift_tiling_keyframe_patched():
    """内置 SelfLift 副本的 _tile_payload 是否带该补丁。

    用户若按 vendor_selflift/h3_tiling.py 顶部说明「用上游新版覆盖本目录」→ 补丁消失。
    检测失败一律按「已修」处理（不误伤正常路径）。
    """
    if not _JZL_SL_TILING_PATCHED["checked"]:
        ok = True
        try:
            import inspect as _inspect
            from .vendor_selflift import h3_tiling as _h3t
            ok = _JZL_SL_TILING_PATCH_MARK in _inspect.getsource(_h3t._tile_payload)
        except Exception:
            ok = True
        _JZL_SL_TILING_PATCHED.update({"checked": True, "value": ok})
    return _JZL_SL_TILING_PATCHED["value"]


def _selflift_seam_needs_tiling_patch(positive):
    """本次采样是否会踩到该缺陷：positive 同时带衔接 keyframe 与参考素材（缺一则行数仍一致）。"""
    try:
        meta = (positive or [])[0][1] or {}
        return bool(meta.get("minimax_keyframes")) and bool(meta.get("minimax_refs"))
    except Exception:
        return False


def _sample_first_pass(model, positive, latent, sample_decode, seed, vae, tag="管理器"):
    """一采入口：按「采样分类」分派 常规采样 / SelfLift采样。

    🎭 人物替换节点不用这里：它固定常规采样（联合窗口采样与渐进分辨率不兼容）。

    常规采样的 Sigmas 模式与「🎭 视频编辑」一致：
      · scheduler = 调度器 + 采样步数 + 降噪系数（原有链路）
      · custom    = 直接用「自定义Sigmas」序列（忽略调度器/步数/降噪，步数 = 序列长度 - 1）
    """
    _sd = sample_decode or {}
    if str(_sd.get("sample_mode") or SAMPLE_MODE_NORMAL) == SAMPLE_MODE_SELFLIFT:
        return _sample_av_selflift(model, positive, latent, _sd, seed, vae, tag=tag)
    if str(_sd.get("sigmas_mode") or "scheduler") == "custom":
        return _sample_av_custom_sigmas(
            model, positive, latent, _sd.get("custom_sigmas"),
            _sd.get("sampler") or "res_multistep", seed,
            float(_sd.get("cfg", 1.0) or 1.0))
    return _sample_av(model, positive, latent, _sd, seed)


def _apply_semantic_bridge(positive, manager, tag="管理器"):
    """语义修正（语义桥）：用内置副本 vendor_semantic_bridge 修正 H3 文本条件 [B,T,5120]。

    与「MiniMax H3 Image to Video + Semantic Bridge」节点同一份实现：
    hybrid = h + alpha * (student(rms_norm(h)) - h)，按 per_token / global 做幅度匹配。
    适配器放在 ComfyUI/models/semantic_bridge/（推荐 MiniMaxH3_SemanticBridge_v1.safetensors，alpha=0.10）。
    """
    cfg = (manager or {}).get("semantic_bridge") or {}
    if not cfg.get("enabled"):
        return positive
    try:
        from .vendor_semantic_bridge.nodes import _apply_distilled_bridge, _list_safetensors
    except Exception as _e:
        raise RuntimeError(
            f"语义修正不可用：内置副本 vendor_semantic_bridge 加载失败（{type(_e).__name__}: {_e}）"
        ) from _e

    adapter = str(cfg.get("adapter") or "").strip()
    if not adapter:
        _avail = [a for a in _list_safetensors() if not a.startswith("NO_DISTILLED_ADAPTER_FOUND")]
        adapter = _avail[0] if _avail else ""
    if not adapter:
        raise RuntimeError(
            "语义修正已开启，但未找到适配器。请把 MiniMaxH3_SemanticBridge_v1.safetensors 放入 "
            "ComfyUI/models/semantic_bridge/ 后重启，或在「运行参数设置 → 语义修正」里指定适配器文件名")
    alpha = float(cfg.get("alpha", 0.10))
    mm = str(cfg.get("magnitude_match") or "per_token")
    # 内置副本首次加载适配器时会 print("[MiniMax H3 Semantic Bridge] Loaded adapter: …")，
    # 与下面本插件的日志重复 → 首次调用时把它的 stdout 吃掉（只影响这一次加载，不碰 vendor 源码）
    if not getattr(_apply_semantic_bridge, "_logged", False):
        import contextlib as _ctx
        import io as _io
        with _ctx.redirect_stdout(_io.StringIO()):
            out = _apply_distilled_bridge(positive, adapter, alpha, mm)
        _apply_semantic_bridge._logged = True
        print(f"[JZL-{tag}] 语义修正（语义桥）：适配器 {adapter}｜alpha {alpha}｜幅度匹配 {mm}")
    else:
        out = _apply_distilled_bridge(positive, adapter, alpha, mm)
    return out


def _detect_weight_format(p):
    """探测权重文件真实格式：'zip'（PyTorch .pth）/ 'safetensors' / ''（未知或损坏）。"""
    try:
        _sz = os.path.getsize(p)
        with open(p, "rb") as f:
            _head = f.read(16)
    except Exception:
        return ""
    if _head[:2] == b"PK":
        return "zip"
    try:
        if len(_head) >= 9:
            _n = int.from_bytes(_head[:8], "little")
            if 0 < _n < _sz and _head[8:9] == b"{":
                return "safetensors"
    except Exception:
        pass
    return ""


_UP_ARCH_CACHE = {}


def _upscaler_arch(path):
    """放大权重架构：'3d'（纯 Conv3d）/ '2d'（resizer.* + 独立 temporal_blocks）/ ''（无法判断）。

    只读 safetensors 头部键名（不加载权重），按「路径+大小+mtime」缓存。
    .pth 需要 torch.load 才能看键 → 改用文件名判断（*_2d_conv_* / *_3d_conv_*）。
    """
    path = str(path or "")
    try:
        st = os.stat(path)
        key = (path, st.st_size, int(st.st_mtime))
    except Exception:
        return ""
    if key in _UP_ARCH_CACHE:
        return _UP_ARCH_CACHE[key]
    arch = ""
    low = path.lower()
    if low.endswith(".safetensors"):
        try:
            from safetensors import safe_open
            with safe_open(path, framework="pt", device="cpu") as f:
                keys = list(f.keys())
            if any(k.startswith("resizer.") or ".temporal_blocks." in k for k in keys):
                arch = "2d"
            elif any(k.endswith("conv_in.weight") for k in keys):
                arch = "3d"
        except Exception:
            arch = ""
    if not arch:
        base = os.path.basename(low)
        if "2d_conv" in base:
            arch = "2d"
        elif "3d_conv" in base:
            arch = "3d"
    _UP_ARCH_CACHE[key] = arch
    return arch


def _list_upscaler_entries():
    """latent_upscale_models 下全部权重（**含二级/更深子目录**），返回相对路径列表。

    主路径走 folder_paths.get_filename_list（ComfyUI 自身就是递归的）；万一该版本不递归，
    这里再按 os.walk 兜底扫盘一次——保证「模型放在 MiniMax-H3\\ 这类二级文件夹里」也能被看到。
    """
    _KEY = "latent_upscale_models"
    _EXT = (".pth", ".safetensors")
    out = []
    try:
        out = [n for n in folder_paths.get_filename_list(_KEY)
               if os.path.splitext(n)[1].lower() in _EXT]
    except Exception:
        out = []
    if not out:
        try:
            bases = folder_paths.get_folder_paths(_KEY)
        except Exception:
            bases = [os.path.join(folder_paths.models_dir, _KEY)]
        seen = set()
        for _b in bases:
            for _root, _dirs, _files in os.walk(_b):
                for _f in _files:
                    if os.path.splitext(_f)[1].lower() in _EXT:
                        _rel = os.path.relpath(os.path.join(_root, _f), _b)
                        if _rel not in seen:
                            seen.add(_rel)
                            out.append(_rel)
        out = sorted(out)
    return out


def _semantic_bridge_adapters():
    """语义桥可用适配器（models/semantic_bridge/ 下的 .safetensors，含二级子目录）。

    沿用内置副本 vendor_semantic_bridge 的列表口径（与上游节点下拉完全一致），
    并过滤掉它用于占位的 NO_DISTILLED_ADAPTER_FOUND。
    """
    try:
        from .vendor_semantic_bridge.nodes import _list_safetensors
        items = list(_list_safetensors())
    except Exception:
        items = []
    return [n for n in items if not str(n).startswith("NO_DISTILLED_ADAPTER_FOUND")]


def _resolve_upscaler_entry(name):
    """把放大模型名解析成「相对路径」——支持只填文件名（自动在子目录里嗅探）。

    依次尝试：① 完整相对路径（含子目录，正/反斜杠都认）→ ② basename 嗅探（同名多个时优先 h3）
    → ③ basename 部分匹配。返回 None 表示磁盘上确实没有。
    """
    name = str(name or "").strip()
    if not name:
        return None
    norm = name.replace("/", os.sep).replace("\\\\", os.sep)
    entries = _list_upscaler_entries()
    # ① 完整相对路径
    for e in entries:
        if e.replace("/", os.sep) == norm:
            return e
    # ② 只给了文件名 → 在子目录里按 basename 嗅探
    base = os.path.basename(norm).lower()
    hits = [e for e in entries if os.path.basename(e).lower() == base]
    if hits:
        h3 = [e for e in hits if "h3" in e.lower()]
        return (h3 or hits)[0]
    # ③ 去掉扩展名后的部分匹配（容忍用户漏写 / 写错扩展名的情况留给后续校验报错）
    stem = os.path.splitext(base)[0]
    if stem:
        part = [e for e in entries if stem in os.path.basename(e).lower()]
        if part:
            h3 = [e for e in part if "h3" in e.lower()]
            return (h3 or part)[0]
    return None


def _upscaler_model_options():
    """二采「latent放大模型」下拉：latent_upscale_models 的实时列表。

    2D（`*_2d_conv_*`，resizer.* + 独立 temporal_blocks）与 3D（`*_3d_conv_*`，纯 Conv3d）
    两套权重都支持 —— 运行时由 `_run_upscaler()` 按权重键名自动分派到对应网络。
    """
    return _list_upscaler_entries()


def _selflift_upscaler_options():
    """SelfLift「放大模型」下拉选项：["none"] + 磁盘上可用的 **H3 3D 架构** 放大模型（含二级子目录）。

    与上游 SelfLift 节点 _upscaler_input() 同一口径：只列名字含 h3 的，避免把 Ltx 等
    其它架构的放大模型混进来（选中后会在内部报架构不符）。
    `*_2d_conv_*` 那套是 2D 架构（resizer.* + 独立 temporal_blocks），内置的
    LatentResizer3D 加载不了 → 直接从下拉里剔除，免得用户选中后跑一半才报 state_dict 不符。
    """
    out = []
    for e in _list_upscaler_entries():
        if "h3" not in os.path.basename(e).lower():
            continue
        try:
            p = folder_paths.get_full_path("latent_upscale_models",
                                           _resolve_upscaler_entry(e) or e)
        except Exception:
            p = None
        if p and _upscaler_arch(p) == "2d":
            continue
        out.append(e)
    return ["none"] + out


def _upscaler_file_check(name):
    """校验 latent 放大模型文件能否被官方加载器读取：返回 (ok, abspath, size, reason, fmt)。

    官方 `_load_raw_sd`：`.safetensors` 走 safetensors.torch.load_file，**其它扩展名一律 torch.load**
    → 真实格式与扩展名不符（例如 safetensors 内容却叫 .pth）、或文件损坏/半包，都会报
    PytorchStreamReader failed reading zip archive: failed finding central directory（2026-09-23 云机报障）。

    典型坏文件：Git LFS 指针（几十~几百字节）、下载中断的 .pth（zip 结构不完整）
    → torch.load 会报 `PytorchStreamReader failed reading zip archive: failed finding central directory`。
    """
    # 只填了文件名时先在二级子目录里嗅探出相对路径（否则 get_full_path 会解析不到）
    _resolved = _resolve_upscaler_entry(name)
    if _resolved:
        name = _resolved
    try:
        p = folder_paths.get_full_path("latent_upscale_models", name)
    except Exception:
        p = None
    if not p or not os.path.isfile(p):
        return (False, str(p or ""), 0, "文件不存在", "")
    try:
        size = os.path.getsize(p)
    except Exception:
        size = 0
    if size < 1024 * 1024:
        return (False, p, size, f"文件过小（{size} 字节，疑似下载未完成 / Git LFS 指针文件）", "")
    low = p.lower()
    _fmt = _detect_weight_format(p)
    _want = "safetensors" if low.endswith(".safetensors") else "zip"
    if _fmt == "":
        return (False, p, size, "无法识别的权重格式（文件损坏、下载未完成，或不是模型权重）", "")
    if _fmt == _want:
        return (True, p, size, "", _fmt)
    _ext = os.path.splitext(p)[1]
    if _fmt == "safetensors":
        return (False, p, size,
                f"内容是 safetensors 格式，但扩展名是 {_ext}——官方加载器按扩展名判断，会用 torch.load 读它并报 "
                f"PytorchStreamReader failed；把它改名为 .safetensors 即可直接使用", _fmt)
    return (False, p, size,
            f"内容是 PyTorch zip（.pth）格式，但扩展名是 {_ext}——官方加载器会用 safetensors 读它；"
            f"把它改名为 .pth 即可直接使用", _fmt)


def _log_once(msg):
    """同一条日志只打印一次（二采放大模型解析、解码前清理等每段都会重复触发）。"""
    if msg in _JZL_LOG_ONCE_SEEN:
        return
    _JZL_LOG_ONCE_SEEN.add(msg)
    print(msg)


def _report_save_failure(tag, out_root, out_dir, saved, errors, ctx_lines=()):
    """落盘 0 个视频时的自检：打印「第一原因 + 报告路径」，并写完整环境报告供用户回传。

    用户报「本段未落盘任何视频」时，控制台这两行 + output/jzl/_诊断/ 下的报告，
    就能直接看出是「没接 model/CLIP/VAE」还是「没装 ffmpeg / 目录不可写 / 磁盘满」。
    """
    first = ""
    for e in (errors or []):
        s = str(e).strip()
        if s:
            first = s.splitlines()[0][:200]
            break
    ctx = [f"节点={tag}", f"落盘目录={out_dir}", f"成功落盘视频数={len(saved)}",
           f"ffmpeg={_resolve_ffmpeg() or '❌ 未找到'}（{_ffmpeg_reason()}）",
           f"回退编码器={_pyav_reason()}"]
    ctx += [str(x) for x in (ctx_lines or [])]
    if errors:
        ctx.append(f"本次错误（{len(errors)} 条）：")
        ctx += [f"  - {str(e)[:400]}" for e in errors[:12]]
    if _JZL_SEG_TRACEBACKS:
        ctx.append("分段失败调用栈（最外层失败点在每段最后一行）：")
        ctx += list(_JZL_SEG_TRACEBACKS)
        _JZL_SEG_TRACEBACKS.clear()
    try:
        from .jzl_env_check import build_report
        _text, fp = build_report(ctx, out_dir=out_root)
    except Exception as e:
        fp = f"（自检报告生成失败：{type(e).__name__}: {e}）"
    if first:
        print(f"[JZL-{tag}] ❗落盘失败原因：{first}")
    print(f"[JZL-{tag}] ❗环境自检报告（请把该文件发回，或运行 jzl_diagnose.py）：{fp}")
    return fp


def _resolve_upscaler_model(precision="fp32", explicit_model=""):
    """按精度解析 MiniMax H3 latent 放大模型文件名（官方 fp32/fp16/bf16 是同一权重的三套精度格式）。

    背景：官方把放大模型按精度拆成三个文件（fp32.pth / fp16.safetensors / bf16.safetensors），
    很多用户只下载其中一套（例如只装了 fp16）→ 若代码锁死加载 fp32.pth 必然 "Model file not found"。
    规则：
    - 用户显式指定了模型（含 2D / 3D 架构、或其它自定义放大模型）→ 尊重用户选择
      （2D / 3D 的加载由 `_run_upscaler()` 按权重键名分派，这里不做架构过滤）；
    - 候选顺序：显式指定 → 所选精度 → 其它精度（同权重不同精度，配合 precision 参数运行等价）；
    - ⭐ 每个候选都做**文件可用性校验**（存在性/大小/zip 或 safetensors 结构），跳过损坏或未下载完整的
      文件（云机常见：Git LFS 指针、下载中断）→ 避免 torch.load 报看不懂的 zip 错误；
    - 全部候选都不可用：打印每个候选的具体问题，并返回首选名（让官方节点报错，同时我们已打印原因）。
    """
    prec = str(precision or "fp32").strip().lower()
    if prec not in ("fp32", "fp16", "bf16"):
        prec = "fp32"
    exp = (explicit_model or "").strip()
    _key = {"fp32": "_fp32", "fp16": "_fp16", "bf16": "_bf16"}[prec]

    try:
        _names = folder_paths.get_filename_list("latent_upscale_models")
    except Exception:
        _names = []
    _std = []
    for _n in _names:
        _base = os.path.basename(_n).lower()
        if (_base.startswith("minimax_h3_latent_upscaler_")      # 2d_conv / 3d_conv 两套都算标准权重
                and _base.endswith((".pth", ".safetensors"))):
            _std.append(_n)

    # 自定义非 MiniMax 模型：尊重用户（但也校验，并给出提示）
    if exp and "minimax_h3_latent_upscaler_" not in exp:
        _ok, _p, _sz, _why, _fmt = _upscaler_file_check(exp)
        if _ok:
            _log_once(f"[JZL-管理器] 二采放大模型：{exp}（自定义，{_sz / 1048576:.1f} MB）")
        else:
            _log_once(f"[JZL-管理器] ⚠️ 二采放大模型（自定义）{exp} 校验未通过：{_why}")
        _JZL_UP_MODEL_INFO.clear()
        _JZL_UP_MODEL_INFO.update({"name": exp, "path": _p, "size": _sz, "bad": not _ok, "why": _why})
        return exp

    cands = []
    if exp:
        cands.append(exp)
    # 没指定模型时：同精度优先，且 3D 权重排在 2D 前面（老工作流行为不变）
    cands += [n for n in _std if _key in os.path.basename(n) and "2d" not in os.path.basename(n).lower()]
    cands += [n for n in _std if _key in os.path.basename(n)]
    cands += [n for n in _std if _key not in os.path.basename(n)]
    _seen = set()
    cands = [c for c in cands if not (c in _seen or _seen.add(c))]

    _bad = []
    _fmt_mismatch = []       # 内容正确但扩展名不符 → 提示改名，并作为兵底候选
    for c in cands:
        _ok, _p, _sz, _why, _fmt = _upscaler_file_check(c)
        if _ok:
            _log_once(f"[JZL-管理器] 二采放大模型：{c}（{_sz / 1048576:.1f} MB）")
            if exp and c != exp:
                _log_once(f"[JZL-管理器] 指定的放大模型 {exp} 不可用，已自动改用：{c}")
            elif (not exp) and (_key not in os.path.basename(c)):
                _log_once(f"[JZL-管理器] 未找到 minimax_h3_latent_upscaler_{prec} 权重，自动改用磁盘现有模型：{c}")
            _JZL_UP_MODEL_INFO.clear()
            _JZL_UP_MODEL_INFO.update({"name": c, "path": _p, "size": _sz, "bad": False, "why": ""})
            return c
        if _fmt:
            _fmt_mismatch.append((c, _p, _sz, _why))
        _bad.append((c, _p, _sz, _why))
        _log_once(f"[JZL-管理器] 跳过不可用的放大模型候选：{c} → {_p or '路径解析失败'}"
                f"（{_sz} 字节）: {_why}")

    if _fmt_mismatch:
        _c, _p2, _sz2, _why2 = _fmt_mismatch[0]
        _log_once(f"[JZL-管理器] ⚠️ 放大权重扩展名与内容不符：{_c} → {_p2}（{_sz2} 字节）")
        _log_once(f"[JZL-管理器]    {_why2}")
        _JZL_UP_MODEL_INFO.clear()
        _JZL_UP_MODEL_INFO.update({"name": _c, "path": _p2, "size": _sz2, "bad": True, "why": _why2})
        return _c

    if _bad:
        _log_once(f"[JZL-管理器] ⚠️ 放大模型候选全部不可用（共 {len(_bad)} 个）：")
        for c, p, sz, why in _bad[:6]:
            _log_once(f"[JZL-管理器]    - {c} → {p or '路径解析失败'}（{sz} 字节）: {why}")
        _log_once("[JZL-管理器]    请重新下载权重放入 ComfyUI/models/latent_upscale_models/"
                "（官方三套精度：fp32.pth / fp16.safetensors / bf16.safetensors）")
        _JZL_UP_MODEL_INFO.clear()
        _JZL_UP_MODEL_INFO.update({"name": _bad[0][0], "path": _bad[0][1], "size": _bad[0][2],
                                   "bad": True, "why": _bad[0][3]})
        return _bad[0][0]

    _ext = ".pth" if prec == "fp32" else ".safetensors"
    _log_once(f"[JZL-管理器] 警告: latent_upscale_models 目录没有 minimax_h3_latent_upscaler_3d 模型, "
            f"请先下载 {prec} 精度权重放入 ComfyUI/models/latent_upscale_models/")
    return f"minimax_h3_latent_upscaler_3d_{prec}{_ext}"


def _import_upscaler_3d():
    """获取 MinimaxH3LatentUpscaler3D 类（二采 latent 放大用）。

    查找顺序（越靠前越确定）：
      ① 本插件**内置副本**（`jzl_h3_latent_upscaler_3d.py`）——用户无需另装该节点包，
         行为不受用户环境影响，也彻底避免「多份同名副本」问题；
      ② ComfyUI 全局注册表（用户自装的该节点，若已成功加载）——兜底，尊重用户装的那份；
      ③ 扫 custom_nodes 下**所有**同名副本逐个尝试（包路径 / 裸模块名 / 按文件加载）。
         旧版找到第一个就 break：一旦那份额外副本无法独立加载（例如内部用相对导入，
         只有作为自己插件包的一员才成立），就会跳过后面能用的副本、误报「没安装」；
      ④ 全部失败时，把「每份副本为何失败」汇总进报错，避免误导排查方向。

    内置副本仅用于内部调用，**不导出**它的 NODE_CLASS_MAPPINGS（不会与用户自装的同名节点重复注册）。
    来源与协议见 THIRD_PARTY_NOTICES.md（MIT, Copyright (c) 2026 LBH-123-AI）。
    """
    import importlib.util
    import sys as _sys

    # 1) 内置副本（首选）
    try:
        from .jzl_h3_latent_upscaler_3d import MinimaxH3LatentUpscaler3D as _VENDORED
        return _VENDORED
    except Exception as _ev:
        _vendor_err = f"{type(_ev).__name__}: {_ev}"
        try:
            _vf = os.path.join(os.path.dirname(os.path.abspath(__file__)), "jzl_h3_latent_upscaler_3d.py")
            _vspec = importlib.util.spec_from_file_location("_jzl_vendored_up3d", _vf)
            _vmod = importlib.util.module_from_spec(_vspec)
            _vspec.loader.exec_module(_vmod)
            return _vmod.MinimaxH3LatentUpscaler3D
        except Exception as _ev2:
            _vendor_err += f"；按文件加载 → {type(_ev2).__name__}: {_ev2}"

    # 2) ComfyUI 全局注册表（用户自装的那份）
    try:
        from nodes import NODE_CLASS_MAPPINGS as _GLOBAL_MAP
        _cls = _GLOBAL_MAP.get("MinimaxH3LatentUpscaler3D")
        if _cls is not None:
            return _cls
    except Exception as _e:
        _global_err = f"{type(_e).__name__}: {_e}"
    else:
        _global_err = "未注册（该插件可能加载失败）"

    # 3) 收集 custom_nodes 下所有同名副本
    _cands = []
    _cn = ""
    try:
        _base = os.path.abspath(getattr(
            folder_paths, "base_path", os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
        _cn = os.path.join(_base, "custom_nodes")
        if os.path.isdir(_cn):
            for _root, _dirs, _files in os.walk(_cn):
                if "minimax_h3_latent_upscaler_3d.py" in _files:
                    _cands.append(os.path.join(_root, "minimax_h3_latent_upscaler_3d.py"))
    except Exception:
        _cands, _cn = [], ""

    _fails = []
    for _f in _cands:
        _why = []
        _mod = None

        # 3a) 包路径导入（把 custom_nodes 当包根；连字符目录名会被跳过）
        _parts = os.path.relpath(_f, _cn).replace(os.sep, "/").split("/")
        _parts[-1] = _parts[-1][:-3] if _parts[-1].endswith(".py") else _parts[-1]
        if all(_p.isidentifier() for _p in _parts):
            _ins = _cn not in _sys.path
            if _ins:
                _sys.path.insert(0, _cn)
            try:
                _mod = importlib.import_module(".".join(_parts))
            except Exception as _e:
                _why.append(f"包路径 {'.'.join(_parts)} → {type(_e).__name__}: {_e}")
            finally:
                if _ins:
                    try:
                        _sys.path.remove(_cn)
                    except ValueError:
                        pass
        else:
            _why.append(f"目录名不可作包名（{_parts[0]}），跳过包路径导入")

        # 3b) 裸模块名 / 按文件加载（不复用别的副本已缓存的同名模块）
        if _mod is None or not hasattr(_mod, "MinimaxH3LatentUpscaler3D"):
            _cached = _sys.modules.get("minimax_h3_latent_upscaler_3d")
            if _cached is not None and os.path.abspath(getattr(_cached, "__file__", "") or "") != os.path.abspath(_f):
                _sys.modules.pop("minimax_h3_latent_upscaler_3d", None)
            _pdir = os.path.dirname(_f)
            _ins = _pdir not in _sys.path
            if _ins:
                _sys.path.insert(0, _pdir)
            try:
                _mod = importlib.import_module("minimax_h3_latent_upscaler_3d")
            except Exception as _e:
                _why.append(f"裸模块名 → {type(_e).__name__}: {_e}")
                try:
                    _spec = importlib.util.spec_from_file_location("_jzl_upscaler_3d", _f)
                    _m2 = importlib.util.module_from_spec(_spec)
                    _spec.loader.exec_module(_m2)
                    _mod = _m2
                except Exception as _e2:
                    _why.append(f"按文件加载 → {type(_e2).__name__}: {_e2}")
                    _mod = None
            finally:
                if _ins:
                    try:
                        _sys.path.remove(_pdir)
                    except ValueError:
                        pass

        if _mod is not None and hasattr(_mod, "MinimaxH3LatentUpscaler3D"):
            return getattr(_mod, "MinimaxH3LatentUpscaler3D")
        _fails.append((_f, "；".join(_why) or "模块内没有 MinimaxH3LatentUpscaler3D 类"))

    # 4) 全部失败：给出可诊断的报错（不再让用户猜「到底装没装」）
    _msg = ("缺少「Minimax H3 Latent Upscaler (3D)」自定义节点"
            "（Comfyui_Minimax_h3_latent_Upscaler），请先在 custom_nodes 安装")
    _msg += f"\n  [JZL诊断] 插件内置副本：{_vendor_err}"
    _msg += f"\n  [JZL诊断] 全局注册表：{_global_err}"
    if _fails:
        _msg += f"\n  [JZL诊断] 磁盘上找到 {len(_fails)} 份同名副本，但都无法加载："
        for _p, _r in _fails[:5]:
            _msg += f"\n    - {_p}\n        {_r}"
        _msg += ("\n    说明节点其实已安装，只是这份副本无法被独立加载（常见于多装了一份第三方副本）。"
                 "建议删除多余的同名副本、只保留官方 Comfyui_Minimax_h3_latent_Upscaler 后重启 ComfyUI。")
    elif not _cands:
        _msg += "\n  [JZL诊断] custom_nodes 下没有找到 minimax_h3_latent_upscaler_3d.py。"
    raise RuntimeError(_msg)


def _split_av_latent(samples):
    """NestedTensor / LATENT dict → (video_latent dict, audio_latent dict)。

    等价于官方「Separate AV Latent」节点：它的两个输出都是 LATENT dict（不是裸张量），
    所以要切片时必须先取 `["samples"]`，切片后再放回 dict 交给「Concat AV Latent」。
    """
    from comfy_extras.nodes_lt import LTXVSeparateAVLatent

    if isinstance(samples, dict):        # 兼容 LATENT dict（SelfLift 等节点返回的就是这种）
        samples = samples.get("samples", samples)
    sep = LTXVSeparateAVLatent.execute({"samples": samples})
    return sep.args[0], sep.args[1]


def _import_upscaler_2d():
    """获取 MinimaxH3LatentUpscalerNode2D 类（2D 架构权重的 latent 放大用）。

    查找顺序与 `_import_upscaler_3d()` 一致：内置副本 → 按文件加载 → ComfyUI 全局注册表。
    内置副本仅用于内部调用，不导出它的 NODE_CLASS_MAPPINGS。
    """
    import importlib.util as _ilu

    try:
        from .jzl_h3_latent_upscaler_2d import MinimaxH3LatentUpscalerNode2D as _VENDORED
        return _VENDORED
    except Exception as _ev:
        try:
            _vf = os.path.join(os.path.dirname(os.path.abspath(__file__)), "jzl_h3_latent_upscaler_2d.py")
            _spec = _ilu.spec_from_file_location("_jzl_vendored_up2d", _vf)
            _vmod = _ilu.module_from_spec(_spec)
            _spec.loader.exec_module(_vmod)
            return _vmod.MinimaxH3LatentUpscalerNode2D
        except Exception as _ev2:
            try:
                from nodes import NODE_CLASS_MAPPINGS as _GLOBAL_MAP
                _cls = _GLOBAL_MAP.get("MinimaxH3LatentUpscalerNode2D")
                if _cls is not None:
                    return _cls
            except Exception:
                pass
            raise RuntimeError(
                "2D 架构放大模型需要「Minimax H3 Latent Upscaler (2D)」节点："
                f"内置副本加载失败（{type(_ev).__name__}: {_ev}；按文件加载 {type(_ev2).__name__}: {_ev2}），"
                "且 ComfyUI 里也没装该节点。请检查 jzl_h3_latent_upscaler_2d.py 是否完整。")


def _upscaler_arch_of_model(model_name):
    """已解析的放大模型文件名 → '2d' / '3d' / ''（判断不了）。"""
    try:
        p = folder_paths.get_full_path("latent_upscale_models", model_name)
    except Exception:
        p = None
    return _upscaler_arch(p) if p else ""


def _run_upscaler(latent, second, mode_val, tag="管理器", align=32):
    """二采 latent 放大：按模型架构自动选 2D / 3D 网络。

    - 模型名由 `second`（latent放大模型 + 精度）解析成磁盘真实路径；
    - 架构看权重键名（`resizer.*` = 2D，`conv_in.weight` = 3D）→ 调对应的节点类；
    - 参数按节点实际签名挑（3D 用 enable_temporal_chunking，2D 用 temporal_chunking 字典，
      兼容用户自装的其它版本）。

    返回 (放大后的 LATENT dict, 实际使用的模型文件名)。
    """
    model_name = _resolve_upscaler_model(second.get("precision") or "fp32",
                                        second.get("upscaler_model") or "")
    arch = _upscaler_arch_of_model(model_name)
    up_cls = _import_upscaler_2d() if arch == "2d" else _import_upscaler_3d()
    tag_name = "2D" if arch == "2d" else "3D"

    try:
        import inspect as _inspect
        params = set(_inspect.signature(up_cls.execute).parameters.keys())
    except Exception:
        params = set()

    chunk = bool(second.get("enable_chunking", True))
    kwargs = {
        "latent": latent,
        "model_name": model_name,
        "mode": mode_val,
        "align": int(align),
        "device": second.get("device") or "cuda",
        "precision": second.get("precision") or "fp32",
    }
    if "enable_chunking" in params:
        kwargs["enable_chunking"] = chunk
    if "enable_temporal_chunking" in params:
        kwargs["enable_temporal_chunking"] = chunk
    if "temporal_chunking" in params:      # 2D 版：{"temporal_chunking": "chunked"|"single pass", "chunk_frames": N}
        kwargs["temporal_chunking"] = {"temporal_chunking": "chunked" if chunk else "single pass"}
    if "force_unload" in params:
        kwargs["force_unload"] = True
    _log_once(f"[JZL-{tag}] 二采放大网络：{tag_name}（{os.path.basename(model_name)}）")
    return up_cls.execute(**kwargs).args[0], model_name


def _run_second_sampling(model, positive, samples, sample_decode, second, upscale_scale, seed, tag="管理器"):
    """复刻 1180 二采链路：一采 latent → LTXV分离音视频 → 视频latent放大(MinimaxH3LatentUpscaler3D)
    → LTXVConcatAVLatent 合并 → 按二采参数再次采样。

    ref2va 的一采/二采共用同一个 positive：参考素材是身份参考，不受输出分辨率绑定；
    只有 fl2va（首/尾帧 keyframe 按输出分辨率嵌入）才需要在放大分辨率重新编码 positive，
    管理器始终 ref2va，直接复用一采的 positive。种子与一采共享，cfg 沿用一采。
    """
    try:
        from comfy_extras.nodes_lt import LTXVConcatAVLatent
    except Exception as e:
        raise RuntimeError(f"缺少官方节点 LTXVSeparateAVLatent/LTXVConcatAVLatent（comfy-core 自带，请升级 ComfyUI）：{e}")

    # 1) 分离音视频潜空间
    video_latent, audio_latent = _split_av_latent(samples)

    # 2) 视频 latent 放大（scale by multiplier，倍数=二采放大；对齐 32）
    #    2D / 3D 架构由 _run_upscaler 按权重键名自动分派（2D 用 *2d_conv* 权重，3D 用 *3d_conv*）。
    try:
        up_latent, _up_model = _run_upscaler(
            video_latent, second,
            {"mode": "scale by multiplier", "scale": float(upscale_scale or 1.0)},
            tag=tag, align=32)
    except Exception as _ue:
        _umsg = str(_ue)
        if ("PytorchStreamReader" in _umsg) or ("central directory" in _umsg) or ("zip archive" in _umsg):
            _info = dict(_JZL_UP_MODEL_INFO or {})
            _p = _info.get("path") or ""
            _sz = int(_info.get("size") or 0)
            _why = str(_info.get("why") or "")
            raise RuntimeError(
                f"{_umsg}\n"
                f"  [JZL提示] 这是**放大模型权重文件本身有问题**（torch.load 读不出 zip 结构），不是本节点的 bug：\n"
                f"    实际加载：{_info.get('name') or second.get('upscaler_model') or '（按精度自动选择）'}\n"
                f"    绝对路径：{_p or '（未能解析）'}\n"
                f"    文件大小：{_sz} 字节（{_sz / 1048576:.2f} MB）\n"
                f"    {('节点校验结论：' + _why) if _why else '若该文件明显偏小（几百 KB）→ 是 Git LFS 指针 / 下载未完成，请重新下载'}\n"
                f"    也可在「采样与解码设置」把二采「精度」切到已下载完整的那一套（fp32.pth / fp16.safetensors / bf16.safetensors），"
                f"或直接指定放大模型文件。") from _ue
        raise

    # 2.5) ♾️ 无限时长衔接：二采画布被放大，而 positive 里的 keyframe 引导 latent 取自「一采画布」
    #      → PackedLayout 按二采画布算 cond 行数、引导 latent 按自己 h/w 排行 → 行数不匹配必崩。
    #      此处把引导 latent 对齐到二采画布（尺寸一致时是空操作，纯 ref2va 无 keyframe 时也是空操作）。
    positive = _seam_fit_guides_to_canvas(positive, up_latent, tag=tag)

    # 3) 合并音视频潜空间
    merged = LTXVConcatAVLatent.execute(up_latent, audio_latent).args[0]

    # 4) 二次采样：与一采共用 positive（ref2va 参考不受输出分辨率绑定；种子与一采共享，cfg 沿用一采）
    #    Sigmas 模式：scheduler=调度器+步数+降噪；custom=直接用自定义 sigmas 序列（对齐 1190 ManualSigmas→sample_custom）
    cfg = float(sample_decode.get("cfg", 1.0) or 1.0)
    _model2 = _maybe_wrap_tiling(model, second, up_latent, audio_latent, tag=tag)
    if (second.get("sigmas_mode") or "scheduler") == "custom":
        return _sample_av_custom_sigmas(
            _model2, positive, merged,
            second.get("custom_sigmas") or "0.8500, 0.6316, 0.3158, 0.0000",
            second.get("sampler") or "euler", seed, cfg)
    second_sd = dict(sample_decode or {})
    second_sd["sampler"] = second.get("sampler") or "euler"
    second_sd["scheduler"] = second.get("scheduler") or "simple"
    second_sd["steps"] = int(second.get("steps", 3) or 3)
    second_sd["denoise"] = float(second.get("denoise", 0.3) or 0.3)
    return _sample_av(_model2, positive, merged, second_sd, seed)


def _maybe_wrap_tiling(model, second, up_latent, audio_latent, tag="管理器"):
    """二采空间分块：按配置给 model 包一层「前向内切块 + 升余弦融合」（省显存）。

    只在二采生效（一采保持整画布）；放大环节不变 —— 分块解决的是「放大后画布太大采不动」。
    返回可能被包装过的 model；任何异常都退回原 model（宁可慢也不要跑不起来）。
    """
    mode = str((second or {}).get("tiling") or "关闭")
    if mode == "关闭":
        return model
    try:
        from . import jzl_tiling as _tiling
    except Exception as e:
        print(f"[JZL-{tag}] ⚠️ 空间分块模块加载失败，本次按整画布二采：{type(e).__name__}: {e}")
        return model
    try:
        v = up_latent["samples"] if isinstance(up_latent, dict) else up_latent
        a = audio_latent["samples"] if isinstance(audio_latent, dict) else audio_latent
        if v is None or a is None:
            return model
        overlap_px = int((second or {}).get("tiling_overlap", 128) or 0)
        tiles = int((second or {}).get("tiling_tiles", 2) or 2) if mode == "手动" else 0
        return _tiling.wrap_model(model, (tuple(int(x) for x in v.shape), tuple(int(x) for x in a.shape)),
                                  tiles=tiles, overlap_px=overlap_px, tag=tag)
    except Exception as e:
        print(f"[JZL-{tag}] ⚠️ 空间分块初始化失败，本次按整画布二采：{type(e).__name__}: {e}")
        return model


def _clean_cache():
    """轻量碎片清理：gc.collect（RAM）+ soft_empty_cache + empty_cache（不卸载模型）。

    管理器在分段循环里每段解码/释放后调用——若卸载模型会导致下一段重新加载（慢 + 重复刷屏
    「prepared for dynamic VRAM loading」）；轻量清理既腾出缓存碎片（gc 回收 Python/RAM、
    empty_cache 并拢空闲显存块，配合 PYTORCH_CUDA_ALLOC_CONF=expandable_segments 抑制碎片）
    又不打断模型驻留。云机多段跑长图时每段调用可避免内存/显存碎片累积崩溃。
    """
    try:
        import gc
        gc.collect()
        import comfy.model_management as mm
        mm.soft_empty_cache()
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
    except Exception as e:
        print(f"[JZL-管理器] 显存清理失败：{e}")


def _cleanup_vram(level="卸载显存模型", tag="管理器", label="显存清理完成（卸载显存模型）"):
    """全量显存清理（对齐 XB-BOX「VAE解码（原版优化）」的 L2：unload_all_models 把模型退回内存）。

    label：日志文案——解码前用「解码前卸载显存模型…」，生成结束用默认文案。
    """
    if level != "卸载显存模型":
        return
    try:
        import comfy.model_management as mm
        mm.soft_empty_cache()
        mm.unload_all_models()
        mm.soft_empty_cache()
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
        import gc
        gc.collect()
        print(f"[JZL-{tag}] {label}")
    except Exception as e:
        print(f"[JZL-{tag}] 显存清理失败：{e}")


def _gpu_diag_hint():
    """遇到 CUDA/ROCm 内核不匹配（no kernel image）时，附上 torch/CUDA/显卡诊断信息。"""
    try:
        import torch as _t
        parts = [f"torch={_t.__version__} cuda={getattr(_t.version, 'cuda', None)}"]
        try:
            if _t.cuda.is_available():
                parts.append(f"gpu={_t.cuda.get_device_name(0)} cap={_t.cuda.get_device_capability(0)}")
            else:
                parts.append("gpu=cuda不可用")
        except Exception:
            pass
        return " | ".join(parts)
    except Exception:
        return ""


def _attention_diag_hint(err_text=""):
    """attention 后端（xformers）与显卡不兼容时的专项提示；不命中返回空串。"""
    t = str(err_text or "")
    low = t.lower()
    if ("memory_efficient_attention" not in low) and ("xformers" not in low) and ("capability <= (9, 0)" not in t):
        return ""
    return ("\n  [JZL提示] attention 后端与显卡不兼容：xformers 的 cutlass attention 只编译到 sm90 及以下，"
            "而你的 GPU 是 50 系（sm120）→ 该算子在 xformers 里不存在。三种解法（任一）：\n"
            "    ① 工作流里若用了「Model Attention Backend」节点，把 backend 选为 \"pytorch attention\"（推荐）；\n"
            "    ② 启动 ComfyUI 时加参数 --use-pytorch-cross-attention；\n"
            "    ③ 卸载 xformers（pip uninstall xformers）。")


def _oom_diag_hint(err_text="", sample_decode=None, width=0, height=0, length=0):
    """显存不足（OOM）时的专项提示；不命中返回空串。

    关键事实（本插件的日志实测）：一次前向的 MLP 激活 ≈ token 数 × ffn_hidden(14336) × 4B。
    H3 高分辨率阶段的 token 数 ≈ (帧数/17)*... 见 _packed_token_estimate：
    1664×928 × 294 帧 → 视频 131196 行 + 参考/衔接 ≈ 1.5 万行 → 单个激活缓冲就 8 GiB。
    所以「采样步数」几乎不影响占用，**画布面积 × 时长** 才是决定项；SelfLift 的
    「高分辨率分块」正是按空间切块来压低这个 token 数。
    """
    t = str(err_text or "")
    if ("out of memory" not in t.lower()) and ("OutOfMemoryError" not in t) and ("would exceed allowed memory" not in t):
        return ""
    tips = [f"\n  [JZL提示] 显存不足（OOM）：本次画布约 {int(width)}x{int(height)}、{int(length)} 帧"
            f"，参考/衔接条件 token 会额外叠加。"]
    items = []
    if sample_decode and _selflift_mode(sample_decode):
        sl = (sample_decode or {}).get("selflift") or {}
        if not sl.get("highres_tiling", False):
            items.append("【最有效】勾选「🎭 采样解码设置 → SelfLift 采样 → 高分辨率分块」："
                         "它把高分辨率阶段按空间切块，token 数与单块面积成正比，能直接把峰值降下来"
                         "（日志会打印 `[SelfLift tiling plan] tiles=N`）。")
        else:
            items.append("「高分辨率分块」已开启 → 可把「采样步数」里的**低分辨率步数**调小"
                         "（低分辨率阶段同样占显存），或再降画布/时长。")
        items.append(f"降低「每段视频时长」或「百万像素」：占用 ≈ 画布面积 × 时长，"
                     f"当前 {int(length)} 帧偏长（124 帧只有它的 42%）。")
        if sl.get("transition_step"):
            items.append("段间衔接的引导 keyframe 也会占用条件 token → 把「无限时长衔接⚠实验性功能 → 窗口」"
                         "调小（如 22 → 5）可省一部分。")
    else:
        items.append("降低「每段视频时长」或「百万像素」（占用 ≈ 画布面积 × 时长）。")
        items.append("若开了二次采样，勾选「二次采样 → 空间分块 = 自动」，让二采按块采样。")
    items.append("加环境变量 PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True 可显著减少碎片导致的 OOM"
                 "（你的日志里出现过「已分配 6.25 GiB 但仅剩 0.43 GiB 空闲」，是典型碎片特征）。")
    _marks = "①②③④⑤⑥⑦⑧⑨"
    for k, it in enumerate(items):
        tips.append(f"\n    {_marks[k] if k < len(_marks) else str(k + 1)} {it}")
    return "".join(tips)


def _ensure_safe_attention(model=None, tag="管理器"):
    """Blackwell（sm100+）上 xformers 的 cutlass attention 不可用（只 <= sm90）→ 采样前自动回退 PyTorch SDPA。

    只在检测到风险时生效；同进程内只打印一次（幂等）。返回 True 表示已回退。
    """
    try:
        import torch as _t
        if not _t.cuda.is_available():
            return False
        _major, _minor = _t.cuda.get_device_capability(0)
    except Exception:
        return False
    if _major < 10:
        return False
    reverted = False
    try:
        from comfy.ldm.modules import attention as _attn
        # 只在 attention 实际绑定为 xformers 时才回退（sage/flash 不受影响）
        if getattr(getattr(_attn, "optimized_attention", None), "__name__", "") == "attention_xformers":
            _attn.optimized_attention = _attn.attention_pytorch
            _attn.optimized_attention_masked = _attn.attention_pytorch
            reverted = True
    except Exception:
        pass
    if reverted:
        try:
            import comfy.model_management as _mm
            _mm.XFORMERS_IS_AVAILABLE = False
        except Exception:
            pass
    if reverted and not getattr(_ensure_safe_attention, "_done", False):
        _ensure_safe_attention._done = True
        print(f"[JZL-{tag}] ⚠️ 检测到 xformers 在你的 GPU（sm{_major}{_minor}）上不受支持"
              f"（xformers cutlass attention 仅支持 ≤ sm90）→ 采样已自动改用 PyTorch SDPA attention"
              f"（本进程内生效，无需卸载 xformers）。")
        print(f"[JZL-{tag}]    如仍有 attention 报错：① 把工作流「Model Attention Backend」节点改为 \"pytorch attention\"；"
              f"② 或用 --use-pytorch-cross-attention 启动；③ 或卸载 xformers。")
    # 模型级 override（Model Attention Backend 节点）会盖过上述回退 → 单独提醒
    try:
        if model is not None:
            _ov = ((getattr(model, "model_options", None) or {}).get("transformer_options") or {}).get("optimized_attention_override")
            _nm = (getattr(_ov, "__name__", "") or "").lower()
            if _ov is not None and ("kitchen" in _nm or "xformers" in _nm) and not getattr(_ensure_safe_attention, "_ov_warned", False):
                _ensure_safe_attention._ov_warned = True
                print(f"[JZL-{tag}] ⚠️ 检测到模型被「Model Attention Backend」节点强制指定了 attention 后端（{_nm or 'custom'}）："
                      f"它会覆盖本节点的自动回退 → 请把该节点 backend 改为 \"pytorch attention\"。")
    except Exception:
        pass
    return reverted


_JZL_SEG_ERR_SEEN = {}
_JZL_SEG_TRACEBACKS = []   # 本次运行的分段失败调用栈（写入自检报告，便于远程定位具体失败行）

def _log_seg_error(tag, idx, err, tb=None):
    """分段失败日志：同一原因只详列一次（避免多段重复刷屏）；首次附带调用栈。

    ⚠️ 必须带调用栈：像 `too many values to unpack (expected 3)` 这种错误，
    只有 traceback 才能指出是哪一行（本包 / ComfyUI / 第三方节点）——否则只能靠猜。
    """
    try:
        key = f"{tag}|{str(err)[:180]}"
        prev = _JZL_SEG_ERR_SEEN.get(key)
        if prev is not None:
            print(f"[JZL-{tag}] 第{idx}段生成失败（与第 {prev} 段相同原因，不再重复打印）：{str(err).splitlines()[0][:200]}")
        else:
            _JZL_SEG_ERR_SEEN[key] = idx
            print(f"[JZL-{tag}] 第{idx}段生成失败：{err}")
            if tb:
                print(f"[JZL-{tag}] 第{idx}段调用栈（最外层失败点在最后一行，请把这几行一起发回）：")
                for _ln in str(tb).rstrip().splitlines()[-14:]:
                    print(f"[JZL-{tag}]   {_ln}")
    except Exception:
        print(f"[JZL-{tag}] 第{idx}段生成失败：{err}")


def _seg_fail_context(idx, tb):
    """记录分段失败的完整调用栈（自检报告用；每次运行最多留 6 条）。"""
    try:
        txt = f"── 第{idx}段 ──\n{str(tb).rstrip()}"
        if len(_JZL_SEG_TRACEBACKS) < 6:
            _JZL_SEG_TRACEBACKS.append(txt)
        return txt
    except Exception:
        return ""


def _decode_av(vae, audio_vae, samples, sample_decode=None, tag="管理器", skip_audio=False):
    """NestedTensor latent → (IMAGE [T,H,W,C], AUDIO dict|None)。

    「解码前清理=卸载显存模型」时完全对齐 XB-BOX「VAE解码（原版优化）」：解码前先
    unload_all_models 把采样模型退回内存（制造显存真空区），再解码，显存峰值最低；
    代价是下一段采样需要把模型搬回显存（分段越多越慢，日志会显示重载）。
    未开启时不做卸载（分段间另有 _clean_cache 轻量清理）。
    """
    if (sample_decode or {}).get("decode_cleanup") == "卸载显存模型":
        _cleanup_vram("卸载显存模型", tag=tag,
                      label="解码前卸载显存模型")
    _assert_vae_roles(vae, audio_vae)
    if isinstance(samples, dict):        # 兼容 LATENT dict（SelfLift 等节点返回的就是这种）
        samples = samples.get("samples", samples)
    if getattr(samples, "is_nested", False):
        tensors = samples.tensors
        video_z = tensors[0]
        audio_z = tensors[1] if len(tensors) > 1 else None
    else:
        video_z = samples
        audio_z = None

    image = vae.decode(video_z)  # [B, T, H, W, C]
    if image.ndim == 5:
        image = image[0]  # [T, H, W, C]

    audio = None
    if audio_z is not None and not skip_audio:
        if audio_vae is None:
            # 采样结果含音频潜空间但没接「音频VAE」→ 只解码视频，别在这里崩掉整段
            _log_once(f"[JZL-{tag}] ⚠️ 本段含音频潜空间但未连接「音频VAE」→ 只解码视频（该段无声）")
        else:
            waveform = audio_vae.first_stage_model.decode(audio_z)  # [B, 2, L]
            audio = {"waveform": waveform, "sample_rate": getattr(audio_vae, "audio_sample_rate", 32000)}
    return image, audio


# ── ♾️ 无限时长：段间衔接（上段一采 latent 尾部 → 下段 keyframe 引导）────────


def _seam_video_tensor(obj):
    """从 latent 容器里取出视频张量（兼容三种形态，用于读取画布 h/w）。

    · ComfyUI latent dict：`{"samples": NestedTensor|Tensor}`（官方 LTXV 分离/放大/合并节点都用这种）
    · NestedTensor：取其 `tensors[0]`（视频流）
    · 纯 tensor：直接返回
    ⚠️ 坑：`MinimaxH3LatentUpscaler3D.execute()` 返回的是 `io.NodeOutput({"samples": out})`，
    所以
    `up.args[0]` 是 **dict** 而不是张量——直接访问 `.shape` 会抛 `'dict' object has no attribute 'shape'`
    （曾因此让引导画布对齐静默失效 → 二采 + 衔接第 2 段起采样报布局行数不匹配）。
    """
    if obj is None:
        return None
    if isinstance(obj, dict):
        obj = obj.get("samples")
    if obj is None:
        return None
    if getattr(obj, "is_nested", False):
        tensors = getattr(obj, "tensors", None) or []
        return tensors[0] if tensors else None
    return obj


def _seam_fit_guides_to_canvas(positive, target_video, tag="无限时长"):
    """把 positive 里 keyframe 引导 latent 的空间尺寸对齐到「本次采样目标画布」。

    为什么必须做（官方源码事实）：PackedLayout 组装序列时，keyframe 的视频 cond 行**按目标画布**
    计算行数（`n = vt * frame_rows`，frame_rows 来自目标 latent 的 latent_h/latent_w，见
    `_frame_grid(latent_h, latent_w)`），而 `_cond_video_rows` 是按引导 latent **自己的** h/w
    patchify 出行的（`patchify_video(z)` → vt*(h//2)*(w//2) 行）。两者不一致时
    `all_video_rows[~img_update] = cond_video_rows` 会直接形状不匹配报错。
    （refs 不受影响：它们在 PackedLayout 里按自己声明的 latent_h/latent_w 单独排行。）

    什么时候不一致：**二采（latent 空间放大）开启且 upscale_scale > 1** —— 二采画布被放大，
    而引导 latent 取自「一采画布」（上一段一采 latent 尾部）→ 第 2 段起二采必然崩。
    这里把引导 latent 空间插值到目标画布（时间轴不变；引导帧最终会被裁掉，只作条件使用）。
    尺寸一致时是零开销的空操作。target_video 可为 latent dict / NestedTensor / 纯 tensor。
    """
    try:
        if positive is None or target_video is None:
            return positive
        _tv = _seam_video_tensor(target_video)
        if _tv is None or not hasattr(_tv, "shape"):
            return positive
        th, tw = int(_tv.shape[-2]), int(_tv.shape[-1])
        meta = positive[0][1] or {}
        kfs = list(meta.get("minimax_keyframes") or [])
        if not kfs:
            return positive
        out_kfs, changed = [], False
        for kf in kfs:
            z = kf.get("latent")
            if z is None or (int(z.shape[-2]) == th and int(z.shape[-1]) == tw):
                out_kfs.append(kf)
                continue
            zf = torch.nn.functional.interpolate(
                z.to(torch.float32), size=(int(z.shape[2]), th, tw),
                mode="trilinear", align_corners=False).to(z.dtype)
            nk = dict(kf)
            nk["latent"] = zf
            out_kfs.append(nk)
            changed = True
            print(f"[JZL-{tag}] 引导 latent 画布对齐：{int(z.shape[-2])}x{int(z.shape[-1])} → {th}x{tw}"
                  f"（{int(z.shape[2])} token，时间轴不变）")
        if not changed:
            return positive
        return node_helpers.conditioning_set_values(positive, {"minimax_keyframes": out_kfs})
    except Exception as e:
        print(f"[JZL-{tag}] ⚠️ 引导 latent 画布对齐失败（按原样继续）：{e}")
        return positive


_FFMPEG_CACHE = {"probed": False, "path": None, "reason": ""}


def _find_ffmpeg_executable():
    """ffmpeg 可执行文件候选：imageio-ffmpeg 自带 → PATH → 常见安装目录。返回 (路径|None, 说明)。"""
    tried = []
    try:
        import imageio_ffmpeg
        p = imageio_ffmpeg.get_ffmpeg_exe()
        if p and os.path.isfile(p):
            return p, f"imageio-ffmpeg 自带（{p}）"
        tried.append(f"imageio-ffmpeg 返回的路径不存在（{p}）")
    except Exception as e:
        tried.append(f"未安装 imageio-ffmpeg（{type(e).__name__}）")

    p = shutil.which("ffmpeg")
    if p:
        return p, f"PATH 中的 ffmpeg（{p}）"
    tried.append("PATH 中没有 ffmpeg")

    for c in (r"C:\ffmpeg\bin\ffmpeg.exe", r"C:\Program Files\ffmpeg\bin\ffmpeg.exe",
              r"C:\Program Files (x86)\ffmpeg\bin\ffmpeg.exe",
              os.path.expanduser(r"~\scoop\apps\ffmpeg\current\bin\ffmpeg.exe"),
              "/usr/bin/ffmpeg", "/usr/local/bin/ffmpeg", "/opt/homebrew/bin/ffmpeg"):
        if os.path.isfile(c):
            return c, f"常见安装目录（{c}）"
    tried.append("常见安装目录也没有 ffmpeg.exe")
    return None, "；".join(tried)


def _resolve_ffmpeg():
    """解析可用的 ffmpeg 可执行文件（进程内缓存一次）。

    ⚠️ 用户机常见故障：ComfyUI 官方依赖只装 PyAV(av)、不装 imageio-ffmpeg，
    而 ffmpeg 又不在 PATH → 旧代码回退成字符串 "ffmpeg" 交给子进程，直接
    「[WinError 2] 系统找不到指定的文件」，逐段落盘全失败（表现为「本段未落盘任何视频」）。
    因此这里找不到就明确返回 None，由调用方改用 PyAV 落盘。
    """
    if _FFMPEG_CACHE["probed"]:
        return _FFMPEG_CACHE["path"]
    _FFMPEG_CACHE["probed"] = True
    path, reason = _find_ffmpeg_executable()
    _FFMPEG_CACHE["path"] = path
    _FFMPEG_CACHE["reason"] = reason
    return path


def _ffmpeg_reason():
    """ffmpeg 解析结论（诊断/报错文案用）。"""
    _resolve_ffmpeg()
    return _FFMPEG_CACHE["reason"]


def _ffmpeg_short_desc():
    """落盘编码器的简短来源描述（运行横幅用，一行说清用的是什么）。"""
    _resolve_ffmpeg()
    if _FFMPEG_CACHE["path"]:
        r = _FFMPEG_CACHE["reason"] or ""
        if r.startswith("imageio-ffmpeg"):
            src = "imageio-ffmpeg 自带"
        elif r.startswith("PATH"):
            src = "系统 PATH"
        else:
            src = "常见安装目录"
        return f"ffmpeg（{src}）"
    av = _pyav_module()
    if av is not None:
        return f"PyAV {getattr(av, '__version__', '?')}（未找到 ffmpeg 可执行文件，已回退）"
    return "无（ffmpeg 与 PyAV 都不可用）"


def _is_ffmpeg_missing_error(msg):
    """判断异常文本是否为「ffmpeg 可执行文件不存在」（Windows 中文报错也要认）。"""
    s = (msg or "").lower()
    return any(k in s for k in (
        "winerror 2", "winerror 3", "系统找不到指定", "系统找不到文件",
        "no such file", "not found", "errno 2", "cannot find",
        "不是内部或外部命令", "is not recognized",
    ))


def _pyav_module():
    try:
        import av
        return av
    except Exception:
        return None


def _pyav_reason():
    """PyAV 可用性说明（诊断/报错文案用）。"""
    av = _pyav_module()
    if av is None:
        return "PyAV(av) 未安装"
    return f"PyAV(av) {getattr(av, '__version__', '?')} 可用"


def _save_segment_mp4_pyav(img, wf_fit, wf_sr, path, fps=VIDEO_FPS, keep_wav=None):
    """PyAV(av) 落盘回退：ffmpeg 可执行文件缺失/不可用时用官方依赖 av 直接编码 mp4（H.264+AAC）。

    img: uint8 numpy [T,H,W,3]；wf_fit: 已对齐画面的 float tensor [C,L] 或 None。
    ComfyUI 官方 requirements 必装 av，且自带 libx264/aac，因此这是「没装 ffmpeg」用户的可靠兜底。
    """
    av = _pyav_module()
    if av is None:
        raise RuntimeError(
            "落盘失败：既没有 ffmpeg 可执行文件，PyAV(av) 也不可用。"
            "请在本环境执行 pip install imageio-ffmpeg（或安装 ffmpeg 并加入 PATH）")
    import numpy as np

    T, H, W = int(img.shape[0]), int(img.shape[1]), int(img.shape[2])
    fps = int(fps or VIDEO_FPS)
    if wf_fit is not None and keep_wav:
        try:
            _write_wav(wf_fit, wf_sr, keep_wav)
        except Exception as e:
            print(f"[JZL-管理器] ⚠️ 无损 WAV 写盘失败（不影响 mp4 落盘）：{e}")
    try:
        with av.open(path, mode="w", format="mp4") as container:
            vstream = container.add_stream("libx264", rate=fps)
            vstream.width, vstream.height = W, H
            vstream.pix_fmt = "yuv420p"
            vstream.options = {"crf": "18", "preset": "medium"}
            astream = container.add_stream("aac", rate=int(wf_sr)) if wf_fit is not None else None

            for i in range(T):
                frame = av.VideoFrame.from_ndarray(np.ascontiguousarray(img[i]), format="rgb24")
                frame.pts = i
                for packet in vstream.encode(frame):
                    container.mux(packet)
            for packet in vstream.encode(None):
                container.mux(packet)

            if astream is not None:
                arr = wf_fit.detach().cpu().float().numpy()
                if arr.ndim == 3:      # [B, C, L] → [C, L]（PyAV 音频帧只接受 2 维）
                    arr = arr[0]
                if arr.ndim == 1:      # [L] → [1, L]
                    arr = arr[None, :]
                layout = "stereo" if int(arr.shape[0]) >= 2 else "mono"
                aframe = av.AudioFrame.from_ndarray(np.ascontiguousarray(arr), format="fltp", layout=layout)
                aframe.sample_rate = int(wf_sr)
                aframe.pts = 0
                for packet in astream.encode(aframe):
                    container.mux(packet)
                for packet in astream.encode(None):
                    container.mux(packet)
    except Exception as e:
        raise RuntimeError(f"PyAV 落盘失败（{_pyav_reason()}）：{type(e).__name__}: {e}")
    return path


def _write_wav(waveform, sample_rate, path):
    """torch 音频 [B,C,L] → 16bit PCM wav 文件（作为 ffmpeg 音频输入）。"""
    w = waveform.detach().cpu()
    if w.ndim == 3:
        w = w[0]  # [C,L]
    if w.ndim != 2:
        raise ValueError(f"不支持的音频维度：{tuple(w.shape)}")
    data = (w.float().clamp(-1.0, 1.0) * 32767.0).to(torch.int16)
    frames = data.transpose(0, 1).contiguous().numpy()  # [L,C] 交错
    with wave.open(path, "wb") as f:
        f.setnchannels(int(data.shape[0]))
        f.setsampwidth(2)
        f.setframerate(int(sample_rate))
        f.writeframes(frames.tobytes())


DEFAULT_SAVE_DIR = "视频/MiniMax短剧"
DEFAULT_PROMPT_DIR = "jzl/提示词/MiniMax短剧制作"   # 提示词保存位置（相对 output）：文件夹/文件名


def _creator_save_dir(raw):
    """「视频保存目录」→ (绝对目录, 视频名称)。

    写法与「🎭 人物替换」的「分段输出」一致：`文件夹/视频名称`
    （例：视频/MiniMax短剧 → output/视频/MiniMax短剧/，文件名以 MiniMax短剧 开头）。
    只写一个词 → 直接落在 output 根目录；为空 → 用默认值。
    """
    raw = str(raw or "").strip() or DEFAULT_SAVE_DIR
    parts = []
    for p in raw.replace("\\", "/").split("/"):
        p = p.strip()
        if not p or p in (".", "..") or p.endswith(":"):
            continue
        parts.append(_safe_story_name(p))
    if not parts:
        parts = ["视频", "MiniMax短剧"]
    try:
        root = os.path.abspath(folder_paths.get_output_directory())
    except Exception:
        root = os.path.abspath("output")
    name = parts[-1]
    d = os.path.join(root, *parts[:-1]) if len(parts) > 1 else root
    return d, name


def _safe_story_name(name):
    """故事名 → 安全文件名片段（去除路径非法字符，空则用 story）。"""
    s = re.sub(r'[\\/:*?"<>|]', "_", str(name or "")).strip()
    return s or "story"


def _next_counter(folder, prefix, ext=".mp4"):
    """扫描 folder 下 prefix 开头、指定扩展名的文件，返回下一个 5 位编号（max+1，至少 1）。"""
    if not os.path.isdir(folder):
        return 1
    mx = 0
    try:
        for fn in os.listdir(folder):
            if fn.startswith(prefix) and fn.endswith(ext):
                m = re.search(rf"_(\d{{5}}){re.escape(ext)}$", fn)
                if m:
                    mx = max(mx, int(m.group(1)))
    except Exception:
        pass
    return mx + 1


def _next_batch(folder, story):
    """扫描 folder 下已存在的「{故事名}_{N}次生成分段/分段合并」文件名，返回本次生成次数 N
    （已有最大 N + 1，至少 1）。同一故事每次完整生成批次号 +1，用于文件名区分多次结果。"""
    if not os.path.isdir(folder):
        return 1
    mx = 0
    pat = re.compile(rf"^{re.escape(str(story))}_(\d+)次生成")
    try:
        for fn in os.listdir(folder):
            m = pat.match(fn)
            if m:
                mx = max(mx, int(m.group(1)))
    except Exception:
        pass
    return mx + 1


def _fit_audio_to_frames(waveform, sample_rate, frames, fps=VIDEO_FPS):
    """把音频波形对齐到「正好 frames 帧」的长度（长了裁掉尾巴，短了补静音）。

    ⚠️ 为什么必须在落盘前做（实测踩坑）：mp4 容器时长 = max(视频时长, 音频时长)。
    只要音频比画面长（例如把「音频同步裁剪」关掉、或音频 latent 的 40Hz 网格取整误差），
    容器就会比画面长 → 播放/拼接时**最后一帧被冻结**（每段结尾"卡一下"，拼接后每个接缝都多出这段冻结时间）。
    实测案例：4 段 5 秒视频，画面 124/102/102/102 帧（17.9s），音频 5.18s×4 = 20.7s，
    合并成片容器 20.7s 而实际只有 430 帧 → 成片里凭空多出约 1.87s 的冻结画面。
    这里统一按画面帧数对齐 → 从根上消除该现象。返回 (waveform, 调整秒数)。
    """
    if waveform is None:
        return waveform, 0.0
    sr = int(sample_rate or 32000)
    fps = float(fps or VIDEO_FPS)
    want = int(round(max(0, int(frames)) / fps * sr))
    if want <= 0:
        return waveform, 0.0
    have = int(waveform.shape[-1])
    if have == want:
        return waveform, 0.0
    if have > want:
        out = waveform[..., :want].contiguous()
    else:
        pad = torch.zeros(waveform.shape[:-1] + (want - have,), dtype=waveform.dtype, device=waveform.device)
        out = torch.cat([waveform, pad], dim=-1)
    return out, (have - want) / float(sr)


def _save_segment_mp4(image, audio, out_dir, index, story_name="story", counter=1, fps=VIDEO_FPS, batch=None,
                      keep_wav=None, label=None, filename=None):
    """把单段 (IMAGE [T,H,W,C] float 0-1, AUDIO dict|None) 用 ffmpeg 落盘 mp4（临时 raw 文件方案）。

    文件名规则：{故事名}_{N}次生成分段{序号}_{5位编号}.mp4（batch=N 时）；batch=None 保持旧名
    {故事名}_分段{序号}_{5位编号}.mp4（兼容 Pro 等旧调用）。编号按目录已有文件递增。
    label 不为空时用 label 代替「{N}次生成分段」这段文字（如「成片」「重跑第2段」）。
    filename 不为空时直接用它作为文件名（重拍：在原文件名后加 -01/-02 后缀）。
    返回保存的文件绝对路径；失败抛异常（由调用方捕获并记录日志）。
    - 帧数据先整体写入临时 rawvideo 文件，再让 ffmpeg 读取——不经过 stdin 管道，
      彻底规避 ffmpeg 提前退出导致的「flush of closed file」竞态（Linux 下 stdin 行为与 Windows 不同）；
    - libx264 不可用（精简版 ffmpeg）时自动回退 mpeg4；
    - ffmpeg 出错时给出 stderr 真实原因。
    - keep_wav：把本段音频的无损 WAV 写到该路径并**不删除**（供拼接时“音频统一编码一次”，
      避免每段独立 AAC 编码 + -c copy 拼接带来的段边界 encoder delay/priming 误差）。
    """
    if image is None:
        raise ValueError("图像为空，无法落盘")
    img = image.detach().cpu().float().clamp(0.0, 1.0).mul(255.0).to(torch.uint8).numpy()
    T, H, W, C = img.shape
    if C >= 4:
        img = img[:, :, :, :3]  # 只取 RGB（ffmpeg rgb24 需 3 通道）
    os.makedirs(out_dir, exist_ok=True)
    _seg = str(label) if label else (f"{int(batch)}次生成分段" if batch else "分段")
    path = os.path.join(out_dir, filename) if filename else os.path.join(
        out_dir, f"{story_name}_{_seg}{int(index)}_{int(counter):05d}.mp4")
    ff = _resolve_ffmpeg()

    # ★ 音频强制对齐画面帧数（容器时长 = max(视频,音频)：音频偏长 → 段尾画面被冻结，拼接后表现为“结尾卡顿”）
    wf_fit, wf_sr = None, 32000
    if audio is not None:
        _w = audio.get("waveform")
        if _w is not None:
            wf_sr = int(audio.get("sample_rate", 32000))
            wf_fit, _adj = _fit_audio_to_frames(_w, wf_sr, T, fps)
            if abs(_adj) >= (1.0 / float(fps or VIDEO_FPS)):
                print(f"[JZL-管理器] 分段 {int(index)}：音频比画面{'长' if _adj > 0 else '短'} "
                      f"{abs(_adj):.3f}s → 已按 {int(T)} 帧（{int(T) / float(fps or VIDEO_FPS):.3f}s）对齐"
                      f"（否则容器被音频拉长 → 段尾画面冻结，拼接后每段结尾“卡一下”）")

    # 没有 ffmpeg 可执行文件 → 直接用 PyAV（ComfyUI 官方依赖 av）落盘，不依赖外部 ffmpeg
    if ff is None:
        _log_once(f"[JZL-管理器] 未找到 ffmpeg 可执行文件（{_ffmpeg_reason()}）→ 自动改用 {_pyav_reason()} 落盘")
        return _save_segment_mp4_pyav(img, wf_fit, wf_sr, path, fps, keep_wav=keep_wav)

    # 临时 rawvideo 文件（视频帧整体写入，避免 stdin 管道竞态）
    raw_path = os.path.join(out_dir, f"._jzl_raw_{int(index)}_{os.getpid()}.raw")
    try:
        with open(raw_path, "wb") as _rf:
            _rf.write(img.tobytes())

        def _run(vcodec, quality_args):
            cmd = [ff, "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgb24",
                   "-s", f"{W}x{H}", "-r", str(fps), "-i", raw_path]
            tmp_wav = None
            try:
                if wf_fit is not None:
                    tmp_wav = (keep_wav if keep_wav
                               else os.path.join(tempfile.gettempdir(), f"_jzl_seg{int(index)}_{os.getpid()}.wav"))
                    _write_wav(wf_fit, wf_sr, tmp_wav)
                    cmd += ["-i", tmp_wav, "-c:a", "aac", "-b:a", "192k"]
                cmd += ["-c:v", vcodec, "-pix_fmt", "yuv420p"] + quality_args + ["-movflags", "+faststart"]
                # 注意：不要加 -shortest —— 实测它会因为音频输入先 EOF 而**切掉最后一帧视频**
                # （124 帧段变成 123 帧）；音频已由 _fit_audio_to_frames 对齐到画面帧数，
                # 残余的 AAC 尾部填充仅 ~13ms（<1 帧），远小于画面冻结的观感阈值。
                cmd += [path]
                try:
                    _p = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=600)
                except subprocess.TimeoutExpired:
                    raise RuntimeError(f"ffmpeg 落盘超时（{vcodec}）：{path}")
                if _p.returncode != 0:
                    _err = (_p.stderr or b"").decode("utf-8", "ignore")[-600:]
                    raise RuntimeError(f"ffmpeg 落盘失败（{vcodec}）：{_err.strip() or '未知错误'}")
                return path
            finally:
                # keep_wav 交给调用方（拼接后统一编码）负责清理
                if tmp_wav and not keep_wav and os.path.exists(tmp_wav):
                    try:
                        os.remove(tmp_wav)
                    except Exception:
                        pass

        try:
            return _run("libx264", ["-crf", "18"])
        except Exception as e:
            msg = str(e)
            # libx264 编码器缺失/不支持 → 回退 mpeg4（兼容性最广，mp4 容器仍可带 aac 音频）
            if "libx264" in msg or "encoder" in msg.lower():
                print(f"[JZL-管理器] libx264 不可用，回退 mpeg4 编码落盘：{msg}")
                try:
                    return _run("mpeg4", ["-q:v", "5"])
                except Exception as e2:
                    print(f"[JZL-管理器] ⚠️ ffmpeg 两种编码器都失败，改用 {_pyav_reason()} 落盘：{e2}")
                    return _save_segment_mp4_pyav(img, wf_fit, wf_sr, path, fps, keep_wav=keep_wav)
            # ffmpeg 可执行文件不存在（Windows 中文报错是「系统找不到指定的文件」/WinError 2）
            if _is_ffmpeg_missing_error(msg):
                print(f"[JZL-管理器] ⚠️ ffmpeg 不可用（{msg.splitlines()[0][:140] if msg else '未知原因'}）"
                      f"，改用 {_pyav_reason()} 落盘")
                return _save_segment_mp4_pyav(img, wf_fit, wf_sr, path, fps, keep_wav=keep_wav)
            raise
    finally:
        try:
            if os.path.exists(raw_path):
                os.remove(raw_path)
        except Exception:
            pass


def _concat_escape(p):
    """ffmpeg concat demuxer 的 Windows 路径写法：反斜杠→正斜杠（盘符冒号不转义，ffmpeg 对单字母盘符有特殊处理）。"""
    return p.replace("\\", "/")


def _concat_wavs(wav_paths, out_wav):
    """把多段无损 WAV（同采样率/声道/位深）按顺序拼成一个 WAV（PCM 直接续写，不重采样）。

    用途：拼接保存时「音频统一编码一次」——避免每段独立 AAC 编码 + concat -c copy 带来的
    段边界 encoder delay/priming 误差（约 20–30ms/接缝，长链会听出轻微音频不连续）。
    """
    valid = [p for p in (wav_paths or []) if p and os.path.exists(p)]
    if not valid:
        return None
    with wave.open(valid[0], "rb") as f0:
        nch, sw, sr = f0.getnchannels(), f0.getsampwidth(), f0.getframerate()
    with wave.open(out_wav, "wb") as out:
        out.setnchannels(nch)
        out.setsampwidth(sw)
        out.setframerate(sr)
        for p in valid:
            with wave.open(p, "rb") as f:
                out.writeframes(f.readframes(f.getnframes()))
    return out_wav


def _merge_mp4_concat(paths, out_path, audio_wavs=None):
    """把多个 mp4 按顺序用 concat demuxer 拼接，返回输出路径。

    audio_wavs 给出「各段无损 WAV」时走**音频统一编码**路径：视频仍 `-c copy` 无损拼，
    音频由这些 WAV 拼成整条音轨后**只编码一次 AAC** 再复用到合并文件 → 段边界不再有
    AAC encoder delay/priming 误差（各分段自己的 mp4 仍带独立 AAC，分段保存照旧可播）。
    段数不齐或任何异常都自动回退原来的「视频+音频都 -c copy」路径。
    """
    if not paths:
        raise ValueError("没有可合并的分段文件")
    ff = _resolve_ffmpeg()
    if ff is None:
        raise RuntimeError(
            f"未找到 ffmpeg 可执行文件，无法合并分段（{_ffmpeg_reason()}）。"
            f"各分段视频已保留、可直接使用；要启用自动合并请在本环境执行 pip install imageio-ffmpeg")
    out_path = os.path.abspath(out_path)
    out_dir = os.path.dirname(out_path)
    os.makedirs(out_dir, exist_ok=True)
    _tag = f"{os.getpid()}_{int(time.time())}"
    list_path = os.path.join(out_dir, f"_jzl_concat_{_tag}.txt")
    wav_all = os.path.join(out_dir, f"_jzl_concat_audio_{_tag}.wav")
    try:
        with open(list_path, "w", encoding="utf-8") as f:
            for p in paths:
                f.write(f"file '{_concat_escape(os.path.abspath(p))}'\n")

        if audio_wavs:
            _have = [p for p in audio_wavs if p and os.path.exists(p)]
            if len(_have) != len(paths):
                print(f"[JZL-管理器] ⚠️ 分段音频不齐（{len(_have)}/{len(paths)}）"
                      f"→ 回退逐段拼接（音轨可能有段边界误差）")
            else:
                try:
                    if _concat_wavs(_have, wav_all):
                        cmd = [ff, "-y", "-f", "concat", "-safe", "0", "-i", list_path,
                               "-i", wav_all, "-map", "0:v:0", "-map", "1:a:0",
                               "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
                               "-movflags", "+faststart", out_path]
                        proc = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
                        if proc.returncode == 0:
                            print("[JZL-管理器] 拼接：视频 -c copy 无损 + 音频统一编码一次"
                                  "（段边界无 AAC 误差）")
                            return out_path
                        raise RuntimeError(proc.stderr.decode("utf-8", "ignore")[-400:])
                except Exception as _ae:
                    print(f"[JZL-管理器] ⚠️ 音频统一编码拼接失败，回退逐段拼接：{_ae}")

        cmd = [ff, "-y", "-f", "concat", "-safe", "0", "-i", list_path,
               "-c", "copy", "-movflags", "+faststart", out_path]
        proc = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        if proc.returncode != 0:
            raise RuntimeError(f"ffmpeg 合并失败：{proc.stderr.decode('utf-8', 'ignore')[-500:]}")
        return out_path
    finally:
        for _f in (list_path, wav_all):
            try:
                if os.path.exists(_f):
                    os.remove(_f)
            except Exception:
                pass


def _resolve_gen_size(aspect_ratio, megapixels):
    """生成分辨率：官方 ResolutionSelector 公式（画幅×MP → sqrt → 对齐倍数固定 32）。"""
    ratio = ASPECT_RATIOS.get(aspect_ratio, (16, 9))
    mp = float(megapixels or 1.0)
    multiple = 32  # 对齐倍数底层锁定 32
    total = mp * 1024 * 1024
    scale = math.sqrt(total / (ratio[0] * ratio[1]))
    return (
        max(32, round(ratio[0] * scale / multiple) * multiple),
        max(32, round(ratio[1] * scale / multiple) * multiple),
    )


def _seg_len_for(raw, duration):
    """本段视频帧长：优先读分段块里「**时长**: N」（英文块为「**Duration**: N」）元数据（秒）→ 17k+5 对齐帧数；
    无该元数据（直通/纯文本单段）回退统一 duration。区间化后各段时长各异，靠它逐段生效。"""
    m = re.search(r"\*\*(?:时长|Duration)\*\*\s*[:：]\s*([0-9]+(?:\.[0-9]+)?)", raw or "")
    sec = float(m.group(1)) if m else float(duration or 8)
    sec = max(4.0, min(SEGMENT_DURATION_MAX_SEC, sec))
    return _resolve_length(sec)


def _parse_duration_spec(duration):
    """时长解析：支持新选项「固定N秒」/「A~B秒」，并兼容旧值（8 / '5' / '5-5' / '4-10' / '4~10'）→ (lo, hi, desc)。
    lo==hi 为固定秒数；lo<hi 为区间（拆解时每段按剧情弧线在区间内取实际秒数）。"""
    _t = str(duration if duration is not None else SEGMENT_DURATION_DEFAULT).strip()
    lo = hi = None
    _fx = re.search(r'固定\s*(\d+(?:\.\d+)?)\s*秒', _t)
    if _fx:
        lo = hi = float(_fx.group(1))
    if lo is None:
        _rg = re.search(r'(\d+(?:\.\d+)?)\s*[~\-—–－]\s*(\d+(?:\.\d+)?)', _t)
        if _rg:
            lo = float(_rg.group(1)); hi = float(_rg.group(2))
    if lo is None:
        try:
            _x = float(_t); lo = _x; hi = _x
        except Exception:
            lo = 8.0; hi = 8.0
    lo = max(4.0, min(SEGMENT_DURATION_MAX_SEC, lo)); hi = max(lo, min(SEGMENT_DURATION_MAX_SEC, hi))
    if lo > hi:
        lo, hi = hi, lo
    if lo == hi:
        return (lo, hi, f'统一 {int(lo)} 秒')
    return (lo, hi, f'{int(lo)}~{int(hi)} 秒区间（每段按剧情弧线给实际秒数，写进各段 **时长**）')


def _resolve_length(duration):
    """时长（秒）→ 24fps 帧数 → 对齐 17k+5。"""
    duration = float(duration or 8)
    return align_frame_count(max(5, round(duration * 24)))


def _resolve_seed(seed_mode, base_seed, index):
    if seed_mode == "fixed":
        return base_seed
    if seed_mode == "increment":
        return base_seed + index
    if seed_mode == "decrement":
        return base_seed - index
    # 0xffffffffffffffff(2^64-1) 超出 C int64 上界会溢出；用 int64 最大值 2^63-1
    return torch.randint(0, 0x7fffffffffffffff, (1,)).item()


# ── ③提示词：资产介绍 / 启用判断 / 偏好 / LLM 调用 ─────────────

_IMAGE_SLOT_TYPES = ("角色", "场景", "道具", "分镜", "其他")

# 音频子分类 → 槽位名前缀（各自独立编号空间）。
# 三个子分类必须用不同前缀，否则会撞出多个「音频A」，LLM 调度素材时无法区分。
_AUDIO_SLOT_PREFIX = {
    "音色": "音色", "配乐": "配乐",
    # 旧数据归并：历史工作流里的其它音频类型统统并到这两个前缀
    "角色音色": "音色", "念白": "音色",
    "背景配乐": "配乐", "音效": "配乐", "音乐": "配乐", "其他": "配乐",
}

# ref_intro 输出排序：类型顺序（角色→场景→道具→分镜→其他；视频/音频）→ 字母顺序
_SLOT_TYPE_ORDER = {
    "角色": 0, "场景": 1, "道具": 2, "分镜": 3, "其他": 4,
    "视频": 0,
    "音色": 0, "配乐": 1, "念白": 2, "音频": 3,
}


def _asset_type_for_slot(kind, typ):
    """资产类型 → 调度槽位类型（build_shot_prompt 对照表识别的类型）。

    「自定义」→「其他」：官方 material_table/slot_map 只识别 角色/场景/道具/分镜/视频/音频/音效/音乐/其他。
    音频只有两个子分类（音色 / 配乐），各自带独立前缀。
    """
    if kind == "image":
        if typ == "自定义":
            return "其他"
        return typ if typ in _IMAGE_SLOT_TYPES else "其他"
    if kind == "video":
        return "视频"
    if kind == "audio":
        return _AUDIO_SLOT_PREFIX.get(typ, "音频")
    return None


def _audio_voice_label(item):
    """「音色」条目的展示名：指定了角色 →「{角色名}音色」，否则回退条目名。

    角色改名由前端联动（下拉选项来自图片里的角色列表），这里只做展示与资产池命名。
    """
    ch = (item.get("character") or "").strip()
    if ch:
        return f"{ch}音色"
    return (item.get("name") or "").strip()


def _asset_display_name(kind, item):
    """条目在「素材描述 / 资产池」里使用的名称。

    「音频 → 音色」没有独立名称字段（名称由所绑定的角色决定）→ 用 {角色名}音色；
    其余类型一律用用户填写的名称。**资产池 key 与槽位描述必须共用本函数，否则槽位映射取不到数据。**
    """
    typ = (item.get("type") or "").strip()
    if kind == "audio" and typ in ("音色", "角色音色"):
        return _audio_voice_label(item)
    return (item.get("name") or "").strip()


def _asset_name(kind, index, item, name_override=None):
    """生成资产名：图片1 角色 孙悟空 / 视频1 主体 跳舞的美女 / 音频1 音色 孙悟空音色。"""
    prefix = {"image": "图片", "video": "视频", "audio": "音频"}.get(kind, "资产")
    typ = (item.get("type") or "").strip()
    name = _asset_display_name(kind, item) if name_override is None else (name_override or "").strip()
    return " ".join(x for x in (f"{prefix}{index + 1}", typ, name) if x)


def _build_slot_meta(assets_cfg):
    """勾选素材 → {槽位名: 元信息}。槽位名 = 类型 + 字母（角色A / 场景B / 音色C…）。

    元信息：slot / type / kind / name（素材名）/ asset（资产池 key）/ desc（描述）。
    @引用编译层只认这张表，因此**槽位名与资产池 key 必须在这里一次定死**。
    """
    meta = {}
    counters = {}
    # 参考元素只有「图片」「音频」两类（参考视频输入已彻底移除，历史配置里的 videos 一律忽略）
    for kind, key in (("image", "images"), ("audio", "audios")):
        for i, item in enumerate(assets_cfg.get(key) or []):
            if not item.get("enabled", True):
                continue
            typ = (item.get("type") or "").strip()
            name = _asset_display_name(kind, item)   # 「音色」的名称来自绑定角色
            if not name:
                continue
            slot_type = _asset_type_for_slot(kind, typ)
            if not slot_type:
                continue
            # 编号：用户手选 26 字母（A-Z）；缺失/非法时按类型自动兜底编号（旧资产兼容）
            letter = (item.get("letter") or "").strip().upper()
            if not re.match(r'^[A-Z]$', letter):
                letter = chr(ord("A") + counters.get(slot_type, 0))
            slot = f"{slot_type}{letter}"
            # 同类同字母冲突兜底：已被占用则顺延下一个可用字母（旧配置/手动重复）
            while slot in meta and letter < "Z":
                letter = chr(ord(letter) + 1)
                slot = f"{slot_type}{letter}"
            counters[slot_type] = counters.get(slot_type, 0) + 1
            meta[slot] = {
                "slot": slot, "type": slot_type, "kind": kind, "name": name,
                "asset": _asset_name(kind, i, item),
                "desc": (item.get("description") or "").strip(),
            }
    return meta


def _build_asset_intro(assets_cfg):
    """从勾选素材生成三路 ref_intro（槽位格式）+ 槽位→资产名映射。

    返回 (ref_image_intro, ref_video_intro, ref_audio_intro, slot_to_asset)。
    每行格式：`角色A = 孙悟空（橙色武道服）` —— 类型（角色/场景/道具/视频/音色…）已经由槽位名前缀表达，
    不在描述里重复。
    """
    meta = _build_slot_meta(assets_cfg)
    slot_to_asset = {k: v["asset"] for k, v in meta.items()}
    entries = {"image": [], "video": [], "audio": []}
    for slot, m in meta.items():
        letter = slot[len(m["type"]):] or "A"
        text = f"{slot} = {m['name']}（{m['desc']}）" if m["desc"] else f"{slot} = {m['name']}"
        entries[m["kind"]].append((_SLOT_TYPE_ORDER.get(m["type"], 9), letter, text))
    out = {}
    for kind in ("image", "video", "audio"):
        entries[kind].sort(key=lambda e: (e[0], e[1]))
        out[kind] = [e[2] for e in entries[kind]]
    return (
        "\n".join(out["image"]),
        "\n".join(out["video"]),
        "\n".join(out["audio"]),
        slot_to_asset,
    )


def _compile_script_refs(script_text, slot_meta, tag="短剧创作", story=""):
    """把剧本里的 `@槽位名` 编译成官方 `<Picture N>` / `<Video N>` / `<Audio N>`，
    并生成三个 `===*_INSTRUCTION===` 调度指令块。

    这是「编号唯一真相」：LLM 只负责选素材，排序/配额/编号全部由这里确定性完成，
    所以正文标签与 slots 物理上不可能错位。超限直接抛错（不进编码、不浪费显存）。
    剧本里没有任何 @引用 → 视为已编译剧本，原样返回（兼容老剧本/手工编辑）。
    story 非空时：剔除「故事原文根本没写到」的素材（所见即所得，防止 LLM 无中生有）。
    """
    from .sheding import ref_compile as _rc
    if not slot_meta or not script_text:
        return script_text
    out, reports, errs = _rc.compile_script(script_text, slot_meta, tag=tag, story=story)
    if errs:
        raise ValueError(_rc.format_errors(errs, slot_meta))
    if reports:
        print(f"[JZL-{tag}] 参考素材调度（@引用 → 官方标签）：")
        for line in _rc.format_report(reports, tag):
            print(line)
        for rep in reports:
            _drop = rep.get("dropped") or []
            if _drop:
                print(f"[JZL-{tag}]   ⚠️ {rep.get('label', '')}引用了素材库里没有的 "
                      f"{'、'.join('@' + d for d in _drop)} → 已忽略（不影响出片）")
            _irr = rep.get("irrelevant") or []
            if _irr:
                print(f"[JZL-{tag}]   ⚠️ {rep.get('label', '')}引用了故事里没写到的素材 "
                      f"{'、'.join(_irr)} → 已忽略（素材库是可用清单，不是必用清单）")
    _dup = _rc.find_repeated_dialogue(out)
    if _dup:
        _lines = "；".join(f"「{t}」×{c}" for t, c in _dup.items())
        print(f"[JZL-{tag}]   ⚠️ 台词重复（原文每句只该出现一次）：{_lines}")
    return out


def _collect_refs_by_slots(scene, vid, aud, slot_meta, slot_to_asset):
    """按**编译后**的 slots 精确取素材：槽位名 → 元信息 → 资产池。

    与旧实现的区别：不再按素材名模糊匹配（`_match_asset`），只用编译层定死的槽位名，
    因此不可能出现「本来要角色A，模糊匹配到角色B」。
    """
    from .story_nodes import _parse_slots, normalize_slots
    refs = {"image": [], "video": [], "audio": []}
    names = {"image": [], "video": [], "audio": []}
    for raw, kind in ((scene, "image"), (vid, "video"), (aud, "audio")):
        cap = {"image": 9, "video": 3, "audio": 3}[kind]
        try:
            normalized = normalize_slots(raw) if isinstance(raw, str) else raw
        except Exception:
            normalized = raw
        for slot_str in _parse_slots(normalized):
            if len(refs[kind]) >= cap:
                break
            slot = _slot_name(slot_str)
            m = (slot_meta or {}).get(slot) or {}
            asset = m.get("asset") or (slot_to_asset or {}).get(slot, "")
            item = JZL_ASSET_POOL.get(asset) if asset else None
            data = item.get("data") if isinstance(item, dict) else None
            if data is None:
                _log_once(f"[JZL-素材] ⚠️ 槽位「{slot}」没有可用素材"
                          f"（{asset or '未在素材库中'}）→ 该参考已忽略；请检查是否已上传文件")
                continue
            refs[kind].append(data)
            names[kind].append(slot)
    return refs["image"], refs["video"], refs["audio"], names


def _detect_enables(story, assets_cfg):
    """四个调度开关：库里**有已勾选的该类素材**就启用，否则关闭。

    以前还要「按提示词里有没有 @引用」去猜（那段正则既不可靠又和编译层重复），
    现在调度完全由编译层按 @引用 决定，这里只看素材库即可 —— 判断标准唯一。
    """
    enable_scene = enable_props = enable_video = enable_audio = False
    for item in (assets_cfg.get("images") or []):
        if item.get("enabled", True):
            t = (item.get("type") or "").strip()
            if t == "场景":
                enable_scene = True
            elif t == "道具":
                enable_props = True
    enable_video = False          # 参考视频输入已移除 → 视频调度恒关闭
    for item in (assets_cfg.get("audios") or []):
        if item.get("enabled", True):
            enable_audio = True
    return enable_scene, enable_props, enable_video, enable_audio


def _seg_label(auto_count, count):
    """日志用分段数标签：「剧情决定」或「N段」。"""
    return "剧情决定" if auto_count else f"{count}段"


def _llm_backend_kind(enhance):
    """LLM 后端种类：api（在线）/ clip（本地CLIP）/ llm（本地LLM）。兼容旧值。"""
    v = str((enhance or {}).get("llm_backend") or "").lower()
    if "api" in v or "在线" in v:
        return "api"
    if "clip" in v:
        return "clip"
    return "llm"


def _llm_backend_label(enhance):
    """日志用后端标签：在线API / 本地CLIP / 本地LLM。"""
    return {"api": "在线API", "clip": "本地CLIP", "llm": "本地LLM"}[_llm_backend_kind(enhance)]


def _auto_pick_local_clip():
    """本机兜底挑一个文本编码器（优先 qwen 系），没有则返回空串。"""
    try:
        import folder_paths as _fp
        names = []
        for cat in ("text_encoders", "clip"):
            try:
                names.extend(list(_fp.get_filename_list(cat)))
            except Exception:
                pass
        names = list(dict.fromkeys(names))
    except Exception:
        return ""
    for n in names:
        if "qwen" in n.lower():
            return n
    return names[0] if names else ""


def _llm_clip_generate(enhance, system_prompt, user_msg, tag="短剧创作"):
    """本地CLIP 文本生成：官方「Load CLIP」+「Generate Text」同一条链路。"""
    llm = enhance.get("llm") or {}
    clip_name = str(llm.get("clip_name") or "").strip()
    if not clip_name:
        clip_name = _auto_pick_local_clip()
        if clip_name:
            print(f"[JZL-{tag}] 未指定本地 CLIP 模型 → 自动使用本机「{clip_name}」")
    if not clip_name:
        return "[错误] 未选择本地 CLIP 模型，本机也没有可用的文本编码器"
    import comfy.sd
    import folder_paths as _fp
    from comfy_extras.nodes_textgen import TextGenerateV2
    clip_path = _fp.get_full_path("text_encoders", clip_name) or _fp.get_full_path("clip", clip_name)
    if not clip_path:
        return f"[错误] 找不到 CLIP 模型「{clip_name}」（models/text_encoders / models/clip 里都没有）"
    try:
        from server import PromptServer as _PS
        _ps = _PS.instance
        if getattr(_ps, "last_prompt_id", None) is None:
            _ps.last_prompt_id = ""
        if not hasattr(_ps, "last_node_id"):
            _ps.last_node_id = None
    except Exception:
        pass
    _type_name = str(llm.get("clip_type") or "qwen_image")
    clip_obj = comfy.sd.load_clip(
        ckpt_paths=[clip_path],
        embedding_directory=_fp.get_folder_paths("embeddings"),
        clip_type=getattr(comfy.sd.CLIPType, _type_name.upper(), comfy.sd.CLIPType.STABLE_DIFFUSION))
    try:
        out = TextGenerateV2.execute(
            clip=clip_obj,
            prompt=user_msg,
            max_length=int(llm.get("max_length") or 10240),
            sampling_mode={
                "sampling_mode": "on",
                "temperature": float(llm.get("temperature") or 0.6),
                "top_k": int(llm.get("top_k") or 40),
                "top_p": float(llm.get("top_p") or 0.9),
                "min_p": float(llm.get("min_p") or 0.05),
                "repetition_penalty": float(llm.get("repetition_penalty") or 1.05),
                "presence_penalty": float(llm.get("presence_penalty") or 0.0),
                "seed": int(llm.get("seed") or 0),
            },
            thinking=bool(llm.get("thinking")),
            use_default_template=bool(llm.get("use_default_template", True)),
            system_prompt=system_prompt,
        )
        return out.args[0] if hasattr(out, "args") else out[0]
    finally:
        # 生成完立刻把文本编码器退回，给后面的视频模型腾显存
        try:
            import comfy.model_management as _mm
            _mm.unload_all_models()
            _mm.soft_empty_cache()
            if torch.cuda.is_available():
                torch.cuda.empty_cache()
        except Exception:
            pass


def _prompt_save_dir(manager, story_name):
    """「📝 提示词预设 → 文本输出 → 提示词保存位置」→ (绝对目录, 文件名称)。

    与「视频保存目录」同一套写法：`文件夹/文件名` —— 前面几段是 output 下的文件夹，
    **最后一段是文件名**（实际落盘为「{名称}_{N}次生成提示词_{5位编号}.txt」）。
    段内写「故事名」（或 {故事名}）会替换成本次故事名；为空/非法回落默认；越界一律夹回 output 内。
    """
    raw = str(((manager or {}).get("prompt_dir") or "")).strip() or DEFAULT_PROMPT_DIR
    _name = _safe_story_name(story_name) or "短剧"
    raw = raw.replace("{故事名}", _name).replace("{故事}", _name)
    parts = []
    for p in raw.replace("\\", "/").split("/"):
        p = p.strip()
        if not p or p in (".", "..") or p.endswith(":"):
            continue
        if p in ("故事名", "故事"):
            p = _name
        parts.append(_safe_story_name(p))
    if not parts:
        parts = ["jzl", "提示词", "MiniMax短剧制作"]
    try:
        root = os.path.abspath(folder_paths.get_output_directory())
    except Exception:
        root = os.path.abspath("output")
    name = parts[-1]
    d = os.path.join(root, *parts[:-1]) if len(parts) > 1 else root
    return d, name


def _save_generated_prompt(text, manager, story_name):
    """把本次生成的提示词存到「提示词保存位置」，返回 (文件绝对路径, 相对 output 的路径)。

    命名与分段视频同一套逻辑：{名称}_{N}次生成提示词_{5位编号}.txt（N=批次号，编号按目录递增）。
    失败只打印警告，不影响出片。
    """
    try:
        _dir, _name = _prompt_save_dir(manager, story_name)
        os.makedirs(_dir, exist_ok=True)
        _batch = _next_batch(_dir, _name)
        _counter = _next_counter(_dir, f"{_name}_{_batch}次生成提示词", ext=".txt")
        _fn = f"{_name}_{_batch}次生成提示词_{_counter:05d}.txt"
        _p = os.path.join(_dir, _fn)
        with open(_p, "w", encoding="utf-8", newline="\n") as f:
            f.write(str(text or ""))
        try:
            _rel = os.path.relpath(_p, os.path.abspath(folder_paths.get_output_directory()))
        except Exception:
            _rel = _fn
        _rel = _rel.replace("\\", "/")
        print(f"[JZL-短剧创作] 提示词已保存：output/{_rel}")
        return _p, _rel
    except Exception as e:
        print(f"[JZL-短剧创作] ⚠️ 提示词保存失败：{e}（目标目录：{_dir if '_dir' in dir() else '?'}）")
        return None, ""


def _run_banner(tag, run_mode, seg_label, story_style, story_name, enhance, extra=""):
    """运行横幅（精简单行）：运行模式 / 分段 / 后端 / 提示词来源。"""
    print(f"[JZL-{tag}] 运行模式={run_mode} | 分段={seg_label} | 后端={_llm_backend_label(enhance)}{extra}")


def _build_preference(enhance, lang="zh"):
    """偏好设置（镜头语言）+ 自定义提示词 → preference 字符串（lang="en" 输出英文版）。"""
    pref_cfg = enhance.get("preference") or {}
    parts = []
    try:
        from .nodes_llama import JZL_MiniMaxH3Preference
        parts.append(JZL_MiniMaxH3Preference().build(
            pref_cfg.get("shot_size", "随机组合"),
            pref_cfg.get("camera_move", "随机组合"),
            pref_cfg.get("cut_rhythm", "随机"),
            pref_cfg.get("transition", "随机"),
            pref_cfg.get("music_style", "禁止音乐 / No Music"),
            pref_cfg.get("creative_req", "无特别要求"),
            pref_cfg.get("detail_length", "标准 (350-500字)"),
            pref_cfg.get("custom", ""),
            视角机位=pref_cfg.get("angle_view", "根据剧情"),
            lang=lang,
        )[0])
    except Exception as _e:
        print(f"[JZL-偏好] 构建偏好失败：{_e}")
    custom = (enhance.get("custom_prompt") or "").strip()
    if custom:
        parts.append(custom)
    return "\n".join(parts)


def _llm_local_config(enhance):
    """本地 LLM 模型配置（custom_config）+ 推理参数（parameters）。"""
    c = enhance.get("llm") or {}
    custom_config = {
        "model": (c.get("model") or "").strip(),
        "mmproj": c.get("mmproj") or "None",
        "chat_handler": c.get("chat_handler") or "None",
        "n_ctx": int(c.get("n_ctx", 32768)),
        "vram_limit": int(c.get("vram_limit", -1)),
        "image_min_tokens": int(c.get("image_min_tokens", 0)),
        "image_max_tokens": int(c.get("image_max_tokens", 0)),
        "backend": c.get("backend") or "llama-cpp-python",
        "gpu_device": c.get("gpu_device") or "auto",
    }
    parameters = {
        "max_tokens": int(c.get("max_tokens", 8192)),
        "top_k": int(c.get("top_k", 40)),
        "top_p": float(c.get("top_p", 0.9)),
        "min_p": float(c.get("min_p", 0.05)),
        "typical_p": float(c.get("typical_p", 1.0)),
        "temperature": float(c.get("temperature", 0.6)),
        "repeat_penalty": float(c.get("repeat_penalty", 1.05)),
        "frequency_penalty": float(c.get("frequency_penalty", 0.0)),
        "present_penalty": float(c.get("present_penalty", 0.0)),
        "mirostat_mode": int(c.get("mirostat_mode", 0)),
        "mirostat_eta": float(c.get("mirostat_eta", 0.1)),
        "mirostat_tau": float(c.get("mirostat_tau", 5.0)),
        "state_uid": -1,
    }
    return custom_config, parameters


def _llm_chat(enhance, system_prompt, user_msg, seed):
    """按 enhance 配置调用 LLM（在线API / 本地CLIP / 本地LLM），返回生成文本。"""
    from .nodes_llama import JZL_MiniMax_ScriptProcessor

    _kind = _llm_backend_kind(enhance)
    if _kind == "api":
        api_cfg = enhance.get("api") or {}
        return JZL_MiniMax_ScriptProcessor._call_api(
            json.dumps(api_cfg, ensure_ascii=False), system_prompt, user_msg)
    if _kind == "clip":
        return _llm_clip_generate(enhance, system_prompt, user_msg)

    from .llama_backend import LLAMA_CPP_STORAGE
    custom_config, parameters = _llm_local_config(enhance)
    if not custom_config["model"]:
        return "[错误] 未选择本地 LLM 模型（请在「文本增强设置」里配置）"
    try:
        LLAMA_CPP_STORAGE._resolve_model_path(custom_config["model"])
    except Exception as _me:
        return f"[错误] {_me}"
    if not LLAMA_CPP_STORAGE.llm or LLAMA_CPP_STORAGE.current_config != custom_config:
        LLAMA_CPP_STORAGE.load_model(custom_config, "故事扩写")
    try:
        _params = parameters.copy()
        _params.pop("present_penalty", None)
        _params.pop("state_uid", None)
        output = LLAMA_CPP_STORAGE.llm.create_chat_completion(
            messages=[{"role": "system", "content": system_prompt},
                      {"role": "user", "content": user_msg}],
            seed=seed, **_params)
        return output["choices"][0]["message"]["content"]
    except Exception as e:
        return f"[LLM 错误] {e}"


def _llm_finish(enhance):
    """最后一个 LLM 步骤后：按 force_offload 决定是否卸载本地模型（CLIP 在调用内已卸载）。"""
    if _llm_backend_kind(enhance) != "llm":
        return
    try:
        from .llama_backend import LLAMA_CPP_STORAGE
        if LLAMA_CPP_STORAGE.llm is None:
            return  # 本轮未加载本地模型，无需清理（避免无谓 soft_empty_cache）
        if enhance.get("force_offload", False):
            LLAMA_CPP_STORAGE.clean()
        else:
            LLAMA_CPP_STORAGE.clean_state()
    except Exception:
        pass


def _persist_seed_control(manager, enhance, seed_control, current_seed, used_seed):
    """control_after_generate：更新 seed 并写回全局（旧工作流回退），返回新 seed（None=不变）。"""
    if seed_control == "randomize":
        new_seed = int(used_seed)
    elif seed_control == "increment":
        new_seed = current_seed + 1
    elif seed_control == "decrement":
        new_seed = current_seed - 1
    else:
        return None
    if int(enhance.get("seed", 0) or 0) == new_seed:
        return None
    enhance["seed"] = new_seed
    manager["enhance"] = enhance
    try:
        _write_manager_settings(manager)
    except Exception:
        pass
    return new_seed


def _build_seed_ui(manager, enhance, seed_control, current_seed, used_seed):
    """构造 control_after_generate 的 ui 回传（前端据此更新本节点 manager_settings 里的 seed）。

    注意：ui 的每个值都必须用 list 包一层——ComfyUI execution.get_output_from_returns 会对每个
    value 再展开一次（`ui = {k: [y for x in uis for y in x[k]] ...}`）：传裸 dict 会被迭代成
    key 列表（["seed", "seed_control"]），传裸 str 会被拆成单字符，前端永远收到错数据。
    同理 manager_error 也必须写成 ["..."]，否则错误提示只显示第一个字。
    """
    ret = _persist_seed_control(manager, enhance, seed_control, current_seed, used_seed)
    if ret is None:
        return None
    return {"seed_update": [{"seed": str(int(ret)), "seed_control": seed_control}]}


def _enhance_bus(enhance):
    """构造给「提示词增强」节点复用的 BUS dict（本地/API 双后端）。"""
    is_api = "api" in str(enhance.get("llm_backend", ""))
    custom_config, parameters = _llm_local_config(enhance)
    return {
        "use_api": is_api,
        "save_states": False,
        "api_config": json.dumps(enhance.get("api") or {}, ensure_ascii=False) if is_api else None,
        "llama_model": custom_config if not is_api else None,
        "parameters": parameters if not is_api else None,
    }


# ── Skill 解析（强化层可替换；强制格式层不受影响）───────────────
def _skill_cfg(manager):
    """取出规范化后的 skills 配置（缺键用默认值兜底）。"""
    cfg = (manager or {}).get("skills") or {}
    # 兼容：旧配置里扩写 skill 来源存在 skills.expand_source（已改名 expand_source_mode）
    _expand_src = cfg.get("expand_source_mode")
    if _expand_src in (None, ""):
        _expand_src = cfg.get("expand_source")
    _ps_raw = str(cfg.get("prompt_source") or "").strip()
    if "主界面" in _ps_raw:
        _prompt_source = "主界面文本"
    elif "定义" in _ps_raw or "自定义" in _ps_raw:
        _prompt_source = "定义skill"
    else:
        _prompt_source = "内置skill"
    return {
        "prompt_source": _prompt_source,
        "mode_source": "user" if str(cfg.get("mode_source") or "builtin").lower() == "user" else "builtin",
        "mode_skill": str(cfg.get("mode_skill") or "").strip(),
        "expand_source_mode": "user" if str(_expand_src or "builtin").lower() == "user" else "builtin",
        "expand_skill": str(cfg.get("expand_skill") or "").strip(),
        "style_source": "user" if str(cfg.get("style_source") or "builtin").lower() == "user" else "builtin",
        "style_skill": str(cfg.get("style_skill") or "").strip(),
        "passthrough_mode": "free" if str(cfg.get("passthrough_mode") or "strict").lower() == "free" else "strict",
    }


def _skill_text(kind, skill_id, tag="管理器", lang=None):
    """读取指定 skill 全文；失败返回空串并打印提示。

    lang 非空时按语言取段：双语文件取对应语言，单语文件（纯中文/纯英文）原样使用。
    """
    try:
        from .sheding.skills_loader_creator import read_skill
        text = read_skill(kind, skill_id, lang=lang) if skill_id else None
    except Exception as exc:
        print(f"[JZL-{tag}] ⚠️ 读取 skill 失败（{skill_id}）：{exc} → 已回退内置设定")
        return ""
    if not text:
        print(f"[JZL-{tag}] ⚠️ 自定义 skill「{skill_id}」不存在或为空 → 已回退内置设定")
        return ""
    return text


def _resolve_mode_skill(manager, tag="管理器", lang="zh"):
    """拆解用 (task, rules)——**只从「短剧创作」专属 skill 目录取**，永不回落共享目录。

    📝 提示词预设 → 提示词来源：
      · 内置skill 生成：mode_source=builtin + mode_skill=builtin:<文件名> → 用该内置 md 当设定词
      · 定义skill 生成：mode_source=user + mode_skill=user:<文件名>   → 用自定义 md 当设定词
      · 未选具体文件（mode_skill 为空，面板默认状态）→ 用本节点自带的默认 skill
        （skills/jzl_creator/mode/，与下拉框默认显示的文件一致）
    返回 ("","") 仅当专属目录里一个 skill 都读不到（此时才由系统兜底）。
    """
    cfg = _skill_cfg(manager)
    text = ""
    mode_label = ""
    effective_sid = ""
    if cfg["mode_skill"]:
        text = _skill_text("mode", cfg["mode_skill"], tag, lang=lang)
        if text:
            mode_label = f"{'自定义' if cfg['mode_source'] == 'user' else '内置'}skill：{cfg['mode_skill']}"
            effective_sid = cfg["mode_skill"]
    if not text:
        # 面板默认（未手动选文件）：用专属默认 skill，绝不走共享 skills/jzl、sheding/skills
        try:
            from .sheding.skills_loader_creator import default_skill_id, read_skill
            _sid = default_skill_id("mode")
            text = read_skill("mode", _sid, lang=lang) or ""
            if text:
                mode_label = f"内置skill：{_sid}"
                effective_sid = _sid
        except Exception as _e:
            print(f"[JZL-{tag}] ⚠️ 读取专属默认拆解 skill 失败：{_e}")
            text = ""
    if not text:
        return ("", "")
    try:
        from .sheding.skills_loader_creator import parse_mode_skill
        task, rules = parse_mode_skill(text)
    except Exception:
        task, rules = "", text
    if not task:
        task = ("按「C. 执行与审查流程 → 执行时遵守」中的 skill 设定完成本次任务："
                "把 A 的用户故事按情节拆解，并写成 MiniMax H3 可用的分段提示词（格式见 D）。")
    try:
        from .sheding.skills_loader_creator import split_skill_id
        from .sheding.story_styles_creator import STORY_STYLES
        manager["_jzl_skill_label"] = mode_label
        manager.pop("_jzl_skill_style", None)     # 每轮先清空，避免上一轮残留
        # 一体化 skill（02-提示词生成-热血战斗 …）：名字去掉编号与「提示词生成-」后
        # 正好等于某个内置风格名 → 风格已写进强化层，运行时不再注入风格层
        # （否则同一份风格进两次提示词，白烧一倍 token）。
        # 注意必须用 skill id 的 name 段判断：mode_label 带「内置skill：builtin:」前缀，正则匹配不到。
        _name = split_skill_id(effective_sid)[1] if effective_sid else ""
        _stem = re.sub(r"^\d+[-_]\s*", "", _name).strip()
        _stem = re.sub(r"^提示词生成[-_]\s*", "", _stem).strip()
        if _stem and _stem in STORY_STYLES:
            manager["_jzl_skill_style"] = _stem
    except Exception:
        pass
    return (task, rules)


def _resolve_expand_skill(manager, tag="管理器", lang="zh"):
    """扩写模式的自定义 skill 全文；空串表示用内置。"""
    cfg = _skill_cfg(manager)
    if cfg["expand_source_mode"] != "user" or not cfg["expand_skill"]:
        return ""
    text = _skill_text("expand", cfg["expand_skill"], tag, lang=lang)
    if text:
        print(f"[JZL-{tag}] 🎯 使用自定义扩写 skill：{cfg['expand_skill']}")
    return text


def _resolve_style_text(manager, story_style, tag="管理器", lang="zh"):
    """故事风格全文：自定义风格 skill 优先，否则走内置 8 风格的名称解析（含英文译文）。"""
    cfg = _skill_cfg(manager)
    if cfg["style_source"] == "user" and cfg["style_skill"]:
        text = _skill_text("style", cfg["style_skill"], tag, lang=lang)
        if text:
            print(f"[JZL-{tag}] 🎯 使用自定义故事风格：{cfg['style_skill']}")
            return text
    try:
        from .sheding.story_styles_creator import resolve_style as _rs
        return _rs(story_style, lang)
    except Exception:
        return story_style or ""


def _passthrough_free(manager):
    """穿透生成模式是否「自由模式」（不校验提示词格式）。"""
    return _skill_cfg(manager)["passthrough_mode"] == "free"


def _check_passthrough(script, video_count, manager, auto_count=False, tag="管理器"):
    """穿透生成模式校验入口：严格对齐走原逻辑；自由模式跳过校验。"""
    if not _passthrough_free(manager):
        return _check_decomposed_script(script, video_count, auto_count=auto_count, tag=tag)
    shots = _shot_blocks(script)
    n = max(1, min(SEGMENT_COUNT_MAX, len(shots))) if shots else 1
    print(f"[JZL-{tag}] 🪄 自由模式：跳过提示词格式校验 → "
          f"{('按提示词实际 %d 段生成' % n) if shots else '未识别到 [SHOT_START]，整段提示词按 1 段生成'}")
    return (None, n)


def _preview_generate_prompt(manager, story_text, story_style="", duration="5-5", prompt_lang="中文 [ZH]"):
    """📝 提示词预设 →「提示词生成」：按「提示词来源」跑一次生成，返回 (text, err, source_label)。

    与真正出片用的链路同源：主界面文本 = 原样返回（不调 LLM）；
    内置skill / 定义skill = 用该 skill 当设定词 + 故事风格，交给所选 LLM 后端写一次分段提示词。
    不落盘、不进采样队列（纯预览）。
    """
    cfg = _skill_cfg(manager)
    source = cfg["prompt_source"]
    text = (story_text or "").strip()
    if source == "主界面文本":
        return text, None, "主界面文本"
    _lang = "zh" if "ZH" in str(prompt_lang or "") else "en"
    task, rules = _resolve_mode_skill(manager, tag="提示词生成", lang=_lang)
    if not (task or rules):
        try:
            from .sheding.skills_loader_creator import default_skill_id, read_skill, parse_mode_skill
            _t = read_skill("mode", default_skill_id("mode"), lang=_lang) or ""
            task, rules = parse_mode_skill(_t) if _t else ("", "")
        except Exception:
            task, rules = "", ""
    if not (task or rules):
        return "", "[错误] 没有可用的 skill 设定词（请检查 skills/jzl_creator/mode）", source
    style_text = _resolve_style_text(manager, story_style or "", lang=_lang)
    system_prompt = "\n\n".join(x for x in (
        rules or task, (f"【故事风格】\n{style_text}" if style_text else ""),
    ) if x)
    _dlo, _dhi, _ = _parse_duration_spec(duration)
    _dur_clause = (f"每段视频固定 {int(_dlo)} 秒" if _dlo == _dhi
                   else f"每段视频时长 {int(_dlo)}~{int(_dhi)} 秒（写进该段 **时长** 字段）")
    user_msg = (f"请按剧情时间线长度自动决定分段数（最少 1 段，最多 60 段），{_dur_clause}，"
                f"输出 [SHOT_START]...[SHOT_END] 完整块（分段信息 + 六段提示词 + 调度指令）。")
    if text:
        user_msg += f"\n\n【故事正文】\n{text}"
    out = _llm_chat(manager.get("enhance") or {}, system_prompt, user_msg, 0)
    if not out or out.startswith(("[错误]", "[API 错误]", "[API 配置错误]", "[LLM 错误]")):
        return "", (out or "[错误] 提示词生成失败"), source
    try:
        from .nodes_llama import _repair_segment_timestamps
        out, _ = _repair_segment_timestamps(out)
    except Exception:
        pass
    return str(out).strip(), None, source


def _segment_prompt_txt_path(mp4_path):
    """分段 mp4 → 同名 .txt 的路径（重拍时改提示词用）。"""
    return os.path.splitext(str(mp4_path))[0] + ".txt"


def _write_segment_prompt_txt(mp4_path, body):
    """把该段提示词写进 mp4 的同名 .txt（重拍/重新生成本段时读取）。

    统一包一层 [SHOT_START]/[SHOT_END]，让重拍链路按标准分段块解析；
    内容为空时写空文件（等同该段没有可复用的提示词）。
    """
    try:
        txt = _segment_prompt_txt_path(mp4_path)
        text = str(body or "").strip()
        payload = (f"[SHOT_START]\n{text}\n[SHOT_END]\n" if text else "")
        with open(txt, "w", encoding="utf-8", newline="\n") as f:
            f.write(payload)
        return txt
    except Exception as e:
        print(f"[JZL-短剧创作] ⚠️ 分段提示词写盘失败：{e}")
        return None


def _read_segment_prompt_txt(mp4_path):
    """读该段同名 .txt 的提示词（已含 [SHOT_START]/[SHOT_END] 就原样返回）。"""
    try:
        txt = _segment_prompt_txt_path(mp4_path)
        if not os.path.isfile(txt):
            return ""
        with open(txt, "r", encoding="utf-8", errors="replace") as f:
            raw = f.read()
        return raw.strip()
    except Exception:
        return ""


def _next_retake_filename(dir_path, stem):
    """同名 + -01/-02 的可用文件名（重拍多次不覆盖旧视频）。"""
    try:
        names = os.listdir(dir_path)
    except Exception:
        names = []
    pat = re.compile(rf"^{re.escape(stem)}-(\d{{2,}})\.mp4$", re.IGNORECASE)
    used = [int(m.group(1)) for m in (pat.match(n) for n in names) if m]
    return f"{stem}-{max(used) + 1 if used else 1:02d}.mp4"


def _clip_script_processor(story, manager, video_count, story_style, story_name, duration, prompt_lang,
                           seed, gen_dir=None, segment_count_label="剧情决定",
                           ref_image_intro="", ref_video_intro="", ref_audio_intro="",
                           enable_scene=True, enable_props=True, enable_video=True, enable_audio=True,
                           mode="拆解模式 (Decompose)", seam_runway=0.0):
    """本地CLIP 拆解：**与 llama/API 完全同一套系统提示词**（强制层骨架 + 拆解 skill），只是把「谁来写」换成 CLIP。

    之前这里只把 skill 当系统提示词、完全没带强制层 → 六段 Ref2VA 字段格式、[SHOT_START] 分段块、
    调度指令 slots、时间戳、视觉锚点表/状态账本、参考素材对照表全部缺失，CLIP 只能自由发挥 → 格式全错。
    现在统一走 presets.script_creator.build_shot_prompt（短剧创作专属骨架，与导演台共享的
    presets.script 完全隔离 —— 改导演台不会影响本节点，反之亦然）。
    """
    from .nodes_llama import _repair_segment_timestamps, _next_generation_dir
    from .presets.script_creator import build_shot_prompt

    enhance = manager.get("enhance") or {}
    _lang = "zh" if "ZH" in str(prompt_lang or "") else "en"
    task, rules = _resolve_mode_skill(manager, lang=_lang)
    if not (task or rules):
        try:
            from .sheding.skills_loader_creator import default_skill_id, read_skill, parse_mode_skill
            _text = read_skill("mode", default_skill_id("mode"), lang=_lang) or ""
            task, rules = parse_mode_skill(_text) if _text else ("", "")
        except Exception:
            task, rules = "", ""
    if not (task or rules):
        return story, "[错误] 本地CLIP：没找到内置拆解 skill（skills/jzl_creator/mode）"

    # 与 llama/API 链路同一份骨架（强制层 + 强化层），少一样 CLIP 就会写出格式错的东西
    try:
        system_prompt = build_shot_prompt(
            user_story=(story or "").strip(), mode=mode, story_style=story_style,
            segment_count_label=segment_count_label, lang=_lang, segment_duration=duration,
            ref_image_intro=ref_image_intro, ref_video_intro=ref_video_intro, ref_audio_intro=ref_audio_intro,
            enable_scene=enable_scene, enable_props=enable_props,
            enable_video=enable_video, enable_audio=enable_audio,
            preference=_build_preference(enhance, _lang),
            custom_rules=(enhance.get("system_prompt") or "").strip(),
            seam_runway=float(seam_runway or 0.0),
            skill_task=task, skill_rules=rules)
    except Exception as _e:
        return story, f"[错误] 本地CLIP 组装系统提示词失败：{_e}"

    _vc_auto = bool(manager.get("_jzl_auto_count"))
    _vc_mode, _vc_n = _parse_video_count(video_count)
    if _vc_mode == "auto":
        _vc_auto = True
    # ⚠️ max_length 必须放大：拆解要一次写出 N 段 ×（分段信息 + 六段提示词 + 调度指令），
    #    面板默认 2048 tokens 只够 1~2 段，会被硬截断 → 输出格式看起来"完全不对"。
    #    这里按段数给下限（每段约 1200 tokens + 余量），只放大不缩小，上限 16384。
    _need_seg = 6 if _vc_auto else max(1, _vc_n or VIDEO_COUNT_FALLBACK)
    _llm_cfg = dict(enhance.get("llm") or {})
    _want_max = min(16384, 1200 * int(_need_seg) + 800)
    _old_max = int(_llm_cfg.get("max_length") or 10240)
    _llm_cfg["max_length"] = max(_old_max, _want_max)
    if _llm_cfg["max_length"] != _old_max:
        print(f"[JZL-短剧创作] 本地CLIP：max_length {_old_max} → {_llm_cfg['max_length']}"
              f"（按 {_need_seg} 段估算，避免六段提示词被截断）")
    enhance = {**enhance, "llm": _llm_cfg}

    _dlo, _dhi, _ = _parse_duration_spec(duration)
    _seg_clause = ("请按剧情发展的时间线长度自动决定分段数（最少 1 段，最多 56 段；剧情很短时宁可用 1 段长镜）"
                   if _vc_auto else f"请生成恰好 {_vc_n or VIDEO_COUNT_FALLBACK} 个分段")
    _dur_clause = (f"每段视频固定 {int(_dlo)} 秒" if _dlo == _dhi
                   else f"每段视频时长在 {int(_dlo)}~{int(_dhi)} 秒区间内，由你按剧情弧线给每段分配实际秒数（写进该段 **时长** 字段）")
    user_msg = (f"{_seg_clause}，{_dur_clause}，"
                f"严格按系统规范输出 [SHOT_START]...[SHOT_END] 完整块（分段信息 + 六段 Ref2VA 提示词 + 调度指令）。")

    out = _llm_chat(enhance, system_prompt, user_msg, seed)
    if not out or out.startswith(("[错误]", "[API 错误]", "[API 配置错误]", "[LLM 错误]")):
        return story, (out or "[错误] 本地CLIP 生成失败")
    # 去掉模型偶尔加的 markdown 代码围栏，再检查分段块是否完整（截断/跑偏时给明确诊断，而不是让下游默默失败）
    _txt = str(out).strip()
    if _txt.startswith("```"):
        _lines = _txt.splitlines()
        if _lines and _lines[0].startswith("```"):
            _lines = _lines[1:]
        if _lines and _lines[-1].strip().startswith("```"):
            _lines = _lines[:-1]
        _txt = "\n".join(_lines).strip()
    if "[SHOT_START]" not in _txt or "[SHOT_END]" not in _txt:
        print("[JZL-短剧创作] ⚠️ 本地CLIP 输出里没有完整的 [SHOT_START]…[SHOT_END] 分段块："
              "常见原因是 max_length 被截断或 CLIP 模型偏小 → 已尽量修复；"
              "仍不合规时可把「max_length」调大、减少段数，或改用本地LLM/在线API")
    out = _txt + ("\n" if not _txt.endswith("\n") else "")
    out, _ = _repair_segment_timestamps(out)
    if gen_dir is None:
        gen_dir = _next_generation_dir(story_name)
    try:
        from .nodes_llama import _safe_path
        _dir = os.path.join(gen_dir, "故事拆解")
        os.makedirs(_dir, exist_ok=True)
        _p = _safe_path(_dir, "生成故事拆解")
        with open(_p, "w", encoding="utf-8") as f:
            f.write(out)
        print(f"[JZL-短剧创作] 本地CLIP 剧本已保存：{_p}")
    except Exception as _se:
        print(f"[JZL-短剧创作] 本地CLIP 剧本保存失败：{_se}")
    return out, None


def _run_script_processor(story, manager, video_count, story_style, story_name, duration, prompt_lang, seed,
                          ref_image_intro="", ref_video_intro="", ref_audio_intro="",
                          enable_scene=True, enable_props=True, enable_video=True, enable_audio=True,
                          mode="生成模式 (Generate)", gen_dir=None, seam_runway=0.0):
    """剧本与镜头处理器：直接严格调用 JZL_MiniMax_ScriptProcessor.execute（100% 复刻官方逻辑/格式）。

    返回 (script_output, err)。script_output = 统计表 + [SHOT_START] 分段块（生成模式含「【故事】」正文块），
    与「JZL - 🎬 剧本与镜头处理器」节点「剧本输出」端口内容完全一致。
    seam_runway：「无限时长」衔接跑道（秒）→ 第 2 段起的生成时长 = 设定时长 + 跑道（成片裁掉跑道 ⇒ 落盘 = 设定）。
    """
    from .nodes_llama import JZL_MiniMax_ScriptProcessor

    enhance = manager.get("enhance") or {}
    _lang = "zh" if "ZH" in str(prompt_lang or "") else "en"
    _vc_auto0 = bool(manager.get("_jzl_auto_count"))
    _vc_mode0, _vc_n0 = _parse_video_count(video_count)
    _seg_label0 = "剧情决定" if (_vc_auto0 or _vc_mode0 == "auto") else str(_vc_n0 or VIDEO_COUNT_FALLBACK)
    # 本地CLIP 后端：用**同一套系统提示词骨架**（强制层 + 拆解 skill）走 CLIP 文本生成（不经过 llama-cpp）
    if _llm_backend_kind(enhance) == "clip":
        return _clip_script_processor(
            story, manager, video_count, story_style, story_name, duration, prompt_lang, seed,
            gen_dir=gen_dir, segment_count_label=_seg_label0,
            ref_image_intro=ref_image_intro, ref_video_intro=ref_video_intro, ref_audio_intro=ref_audio_intro,
            enable_scene=enable_scene, enable_props=enable_props,
            enable_video=enable_video, enable_audio=enable_audio,
            mode=mode, seam_runway=seam_runway)
    from .llama_backend import LLAMA_CPP_STORAGE
    # 提示词骨架用本包自己的（@引用制）——不依赖导演台共享的 presets/script.py
    from .presets.script_creator import build_shot_prompt as _build_shot_prompt
    _skill_task, _skill_rules = _resolve_mode_skill(manager, lang=_lang)
    is_api = "api" in str(enhance.get("llm_backend", ""))
    custom_config, parameters = _llm_local_config(enhance)
    _vc_auto = bool(manager.get("_jzl_auto_count"))
    _vc_mode, _vc_n = _parse_video_count(video_count)
    count = _vc_n if _vc_n else VIDEO_COUNT_FALLBACK
    if _vc_mode == "auto":
        _vc_auto = True

    # 本地后端未选模型：直接给出友好错误（官方 ScriptProcessor 内部不校验空模型，会尝试加载而崩）
    if not is_api and not (custom_config.get("model") or "").strip():
        return story, "[错误] 未选择本地 LLM 模型（请在「文本增强设置」里配置）"
    # 本地后端选的模型文件已不存在（被删除/改名）：执行前拦下并给出「现有可用模型」清单，
    # 避免 llama_cpp 抛出生僻的 ValueError 把整个工作流中断。
    if not is_api:
        try:
            LLAMA_CPP_STORAGE._resolve_model_path(custom_config.get("model"))
        except Exception as _me:
            return story, f"[错误] {_me}"

    # video_count → 精确分段数（数字字符串）；「剧情决定」→ 传特殊标签，由 LLM 按剧情时间线长度自动定段数
    seg_label = "剧情决定" if _vc_auto else str(count)

    # 自定义规则：管理器「系统提示词」直接喂给官方 ScriptProcessor 的 custom_rule_path（支持纯文本）
    custom_rule_text = (enhance.get("system_prompt") or "").strip()
    # 强制卸载与「开启增强」联动：增强开启时拆解后不强制卸载（保留模型给增强用，等增强完再卸，省重复加载）
    enhance_enabled = bool(enhance.get("enabled", False))
    script_force_offload = bool(enhance.get("force_offload", False)) and not enhance_enabled

    script_output, _bus = JZL_MiniMax_ScriptProcessor().execute(
        mode=mode,
        story_name=(story_name or "").strip(),
        story_input=(story or "").strip(),
        story_style=_resolve_style_text(manager, story_style, lang=_lang),
        use_custom_rule=bool(custom_rule_text),
        segment_count=seg_label,
        segment_duration=duration,
        prompt_lang=prompt_lang or "中文 [ZH]",
        ref_image_intro=ref_image_intro,
        ref_video_intro=ref_video_intro,
        ref_audio_intro=ref_audio_intro,
        enable_scene=enable_scene, enable_props=enable_props,
        enable_video=enable_video, enable_audio=enable_audio,
        seed=seed,
        force_offload=script_force_offload,
        save_states=False,
        # ⚠️ 共享 ScriptProcessor 只认 "local" / "api" 关键字，而本节点存的是「本地LLM [llm]」
        # → 必须归一化后再传，否则会走到它的「请连接 llama_model」兜底分支（选本地LLM 时报错）。
        llm_backend=("在线API [api]" if is_api else "本地模型 [local]"),
        llama_model=custom_config if not is_api else None,
        parameters=parameters if not is_api else None,
        api_config=json.dumps(enhance.get("api") or {}, ensure_ascii=False) if is_api else None,
        preference=_build_preference(enhance, _lang),
        custom_rule_path=custom_rule_text or None,
        gen_dir=gen_dir,
        seam_runway=seam_runway,
        skill_task=_skill_task,
        skill_rules=_skill_rules,
        # 增强开启时这次加载会一直服务到增强结束 → 日志按「增强提示词」命名（与增强共用同一个本地模型）
        llm_purpose=("增强提示词" if enhance_enabled else "拆解剧本"),
        # 提示词骨架用本包自己的（@引用制）；不传则 ScriptProcessor 回退导演台共享的 presets/script.py
        prompt_builder=_build_shot_prompt,
        # 一体化 skill（02-提示词生成-热血战斗）已内置风格 → 不再重复注入风格层
        skip_style=bool(manager.get("_jzl_skill_style")),
    )
    if script_output.startswith(("[错误]", "[API 错误]", "[API 配置错误]", "[LLM 错误]")):
        return story, script_output
    return script_output, None


def _run_prompt_enhancer(segmented_text, manager, duration, story_style, prompt_lang, seed, story_name="", gen_dir=None,
                         seam_runway=0.0):
    """提示词增强：对拆解剧本二次润色（润色每个分段的 detailed_description）。

    直接复用官方 JZL_MiniMaxPromptEnhancer 节点逻辑（sheding/prompt_enhancer_rules 的规范）。
    与第一次 LLM 拆解共享 seed/生成后控制；强制卸载由外部 _llm_finish 统一在增强后处理。
    偏好设置(preference)在此注入 → 增强器按偏好逐条落实（二次润色）。
    增强成功后把结果保存到 gen_dir/已增强剧本/（无 gen_dir 时自动新建批次）。
    """
    from .nodes_prompt_enhancer import JZL_MiniMaxPromptEnhancer

    enhance = manager.get("enhance") or {}
    lang = "zh" if "ZH" in str(prompt_lang or "") else "en"
    _dlo, _dhi, _ddesc = _parse_duration_spec(duration)
    duration = int(_dlo)

    # 注入完整故事风格文本（视觉风格/色调光线/摄影语言/核心导演语法），增强器按风格逐条落实
    style_name = (story_style or "").strip()
    style_text = _resolve_style_text(manager, style_name, tag="增强", lang=lang)

    bus = _enhance_bus(enhance)
    bus.update({
        "lang": lang,
        "story_style": style_text,
        "segment_duration": duration,
        "seam_runway": float(seam_runway or 0.0),
        "preference": _build_preference(enhance, lang),
        "custom_rules": (enhance.get("system_prompt") or "").strip(),
    })
    _orig_run_llm = JZL_MiniMaxPromptEnhancer._run_llm
    if _llm_backend_kind(enhance) == "clip":
        # 本地CLIP：增强器内部每一步都改走 CLIP 文本生成
        JZL_MiniMaxPromptEnhancer._run_llm = staticmethod(
            lambda _bus, system_prompt, user_msg, force_offload=False, seed=0:
                _llm_chat(enhance, system_prompt, user_msg, seed))
    try:
        from .sheding import prompt_enhancer_rules_creator as _enh_rules
        result = JZL_MiniMaxPromptEnhancer().enhance(segmented_text, bus, False, seed,
                                                     rules_mod=_enh_rules)[0]
    except Exception as e:
        return segmented_text, f"提示词增强失败：{e}"
    finally:
        JZL_MiniMaxPromptEnhancer._run_llm = _orig_run_llm
    if result.startswith("[错误]"):
        return segmented_text, result
    # 保存增强后的剧本 → output/jzl/{故事名}/第NNNNN次生成/已增强剧本/增强后剧本_{时间戳}.txt
    if gen_dir is None:
        from .nodes_llama import _next_generation_dir
        gen_dir = _next_generation_dir(story_name)
    try:
        from .nodes_llama import _safe_path
        _dir = os.path.join(gen_dir, "已增强剧本")
        os.makedirs(_dir, exist_ok=True)
        _p = _safe_path(_dir, "增强后剧本")
        with open(_p, "w", encoding="utf-8") as f:
            f.write(result)
        print(f"[JZL-增强] 已保存增强后剧本：{_p}")
    except Exception as _se:
        print(f"[JZL-增强] 保存增强后剧本失败：{_se}")
    return result, None


def _resolve_asset_path(path):
    """资产路径 → 服务器绝对路径：绝对路径直接用；相对路径按 input/output 目录解析
    （兼容官方 LoadImage 式相对路径 jzl/image/xxx.png，以及旧 jzl_assets/ 与历史绝对路径）。"""
    p = (path or "").strip()
    if not p:
        return ""
    if os.path.isfile(p):
        return p
    try:
        in_dir = folder_paths.get_input_directory()
        out_dir = folder_paths.get_output_directory()
        candidates = (
            os.path.join(in_dir, p),
            os.path.join(out_dir, p),
            os.path.join(in_dir, "jzl", p),
            os.path.join(in_dir, "jzl_assets", p),
        )
        for c in candidates:
            if os.path.isfile(c):
                return c
    except Exception:
        pass
    return ""


def _load_assets_into_pool(assets):
    """把配置的资产加载进 JZL_ASSET_POOL，返回 (manifest, errors)。"""
    manifest, errors = [], []

    for i, item in enumerate(assets.get("images", []) or []):
        if not item.get("enabled", True):
            continue
        path = _resolve_asset_path(item.get("path"))
        if not path:
            continue
        try:
            data = _load_image(path)
            name = _asset_name("image", i, item)
            JZL_ASSET_POOL[name] = {"kind": "image", "data": data}
            manifest.append({"name": name, "kind": "image", "type": item.get("type", "")})
        except Exception as e:
            errors.append(f"图片{i + 1}加载失败：{e}")

    for i, item in enumerate(assets.get("videos", []) or []):
        if not item.get("enabled", True):
            continue
        path = _resolve_asset_path(item.get("path"))
        if not path:
            continue
        data, err = _load_video(path)
        name = _asset_name("video", i, item)
        if data is None:
            errors.append(f"视频{i + 1}加载失败：{err}")
            continue
        JZL_ASSET_POOL[name] = {"kind": "video", "data": data}
        manifest.append({"name": name, "kind": "video", "type": item.get("type", "")})

    for i, item in enumerate(assets.get("audios", []) or []):
        if not item.get("enabled", True):
            continue
        path = _resolve_asset_path(item.get("path"))
        if not path:
            continue
        try:
            data = _load_audio(path)
            name = _asset_name("audio", i, item)
            JZL_ASSET_POOL[name] = {"kind": "audio", "data": data}
            manifest.append({"name": name, "kind": "audio", "type": item.get("type", "")})
        except Exception as e:
            errors.append(f"音频{i + 1}加载失败：{e}")

    return manifest, errors


def _report_asset_pool(manifest, errors, assets_cfg):
    """打印素材池装载摘要。

    只在「有素材没进池」时输出（正常运行不刷屏）。**未上传文件/文件丢失的素材会被静默跳过**，
    但给 LLM 的素材描述仍会列出该槽位 → LLM 引用后取不到 → 本段退化成纯文本生成，
    而用户从日志上完全看不出来。这里把原因显式打出来。
    """
    try:
        total = sum(len(assets_cfg.get(k) or []) for k in ("images", "videos", "audios"))
        if not errors and len(manifest) >= total:
            return
        kinds = {}
        for m in manifest:
            kinds[m.get("kind")] = kinds.get(m.get("kind"), 0) + 1
        parts = [f"{lbl}{kinds.get(k, 0)}个" for k, lbl in (("image", "图片"), ("video", "视频"), ("audio", "音频"))]
        print(f"[JZL-素材] 载入：{'/'.join(parts)}（配置共 {total} 个）")
        missing = []
        for _kind, _key, _lbl in (("image", "images", "图片"), ("video", "videos", "视频"), ("audio", "audios", "音频")):
            for _it in (assets_cfg.get(_key) or []):
                if not _it.get("enabled", True):
                    continue
                _nm = _asset_display_name(_kind, _it)
                if not _nm:
                    continue
                if _it.get("path") and _resolve_asset_path(_it.get("path")):
                    continue
                missing.append(f"{_lbl}{(_it.get('type') or '').strip()}{_nm}")
        if missing:
            print(f"[JZL-素材] ⚠️ 未上传文件/文件缺失（不会作为参考，但仍写进了给 LLM 的素材描述）："
                  f"{'、'.join(missing[:8])}" + ("…" if len(missing) > 8 else ""))
        for _e in errors[:6]:
            print(f"[JZL-素材] ⚠️ {_e}")
    except Exception:
        pass


def _find_ffmpeg():
    """查找 ffmpeg 可执行文件：系统 PATH → imageio_ffmpeg。"""
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


def _load_image(path):
    """加载图片 → IMAGE tensor [1, H, W, C]（RGB, 0-1）。"""
    img = Image.open(path)
    img = ImageOps.exif_transpose(img)  # 处理 EXIF 旋转
    img = img.convert("RGB")
    import numpy as np
    arr = np.asarray(img, dtype=np.float32) / 255.0
    return torch.from_numpy(arr)[None]  # [1, H, W, C]


def _load_audio(path):
    """加载音频 → AUDIO dict {"waveform": [1, C, L], "sample_rate": int}。

    优先 soundfile（与官方 LoadAudio 一致，扩展名大小写不敏感、兼容性最好），
    torchaudio 兜底（修复 .WAV 大写扩展名触发 _AudioDecoder() takes no arguments）。
    """
    import numpy as np
    # 1) soundfile（官方 LoadAudio 同款）
    try:
        import soundfile as sf
        data, sample_rate = sf.read(path, dtype="float32")  # [L, C] 或 [L]
        if data.ndim == 1:
            data = data[None, ...]
        else:
            data = data.T
        return {"waveform": torch.from_numpy(np.ascontiguousarray(data))[None], "sample_rate": int(sample_rate)}
    except Exception:
        pass
    # 2) torchaudio 兜底
    waveform, sample_rate = torchaudio.load(path)  # [C, L]
    return {"waveform": waveform.unsqueeze(0), "sample_rate": sample_rate}


def _load_video(path):
    """加载视频 → IMAGE 序列 [T, H, W, C]（ffmpeg 抽帧，24fps，最多 240 帧）。"""
    ffmpeg = _find_ffmpeg()
    if not ffmpeg:
        return None, "未找到 ffmpeg（请安装 imageio-ffmpeg）"

    tmp = tempfile.mkdtemp(prefix="jzl_video_")
    try:
        out_pattern = os.path.join(tmp, "f_%05d.png")
        # fps=24 抽帧，短边缩放到 768 控制内存（scale 表达式内逗号用反斜杠转义，
        # 否则 ffmpeg 会把它当作 filter 分隔符导致抽帧失败——修复视频参考素材加载失败）
        cmd = [
            ffmpeg, "-loglevel", "error", "-i", path,
            "-vf", "fps=%d,scale=min(768\\,iw):-2" % VIDEO_FPS,
            "-frames:v", str(MAX_VIDEO_FRAMES),
            out_pattern,
        ]
        subprocess.run(cmd, check=True, timeout=600)
        frames = sorted(glob.glob(os.path.join(tmp, "f_*.png")))
        if not frames:
            return None, "视频抽帧失败（无帧）"
        if len(frames) > MAX_VIDEO_FRAMES:
            # 均匀采样
            idx = torch.linspace(0, len(frames) - 1, MAX_VIDEO_FRAMES).long()
            frames = [frames[i] for i in idx.tolist()]
        tensors = [_load_image(f)[0] for f in frames]  # 每个 [H, W, C]
        return torch.stack(tensors), None  # [T, H, W, C]
    except Exception as e:
        return None, f"视频加载失败：{e}"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ══════════════════════════════════════════════════════════════════════
#  XB-🎞️ 分镜图生成（独立节点，复制自「JZL - 🤖 MiniMax-H3短剧创作」）
# ══════════════════════════════════════════════════════════════════════

BATCH_IMAGES_TYPE = "XB_BATCH_IMAGES"
BATCH_IMAGE_KEYS = tuple(f"ref_image_{i}" for i in range(9))
SHOT_GEN_MODES = ["全自动处理分镜", "手写分镜提示词"]
SHOT_GEN_MODE_AUTO = "全自动处理分镜"
SHOT_GEN_MODE_MANUAL = "手写分镜提示词"
SHOT_GRID_COUNT = 9


def _bus_from_images(images):
    bus = {k: None for k in BATCH_IMAGE_KEYS}
    for i, img in enumerate((images or [])[:9]):
        if img is not None:
            bus[BATCH_IMAGE_KEYS[i]] = img
    return bus


def _slot_pairs_from_scene_instruction(scene_instr, slot_meta):
    """===SCENE_INSTRUCTION===（编译后的 slots）→ [(槽位名, tensor)]。"""
    try:
        from .story_nodes import _parse_slots, normalize_slots
        normalized = normalize_slots(scene_instr) if isinstance(scene_instr, str) else scene_instr
        slots = _parse_slots(normalized)
    except Exception:
        slots = []
    out = []
    for slot_str in slots:
        slot = _slot_name(slot_str)
        m = slot_meta.get(slot) or {}
        if m.get("kind") != "image":
            continue
        item = JZL_ASSET_POOL.get(m.get("asset") or "")
        data = item.get("data") if isinstance(item, dict) else None
        if data is None:
            continue
        out.append((slot, data))
        if len(out) >= 9:
            break
    return out


def _mention_pairs_from_text(text, slot_meta):
    """手写卡片文本里的 @槽位名 / 素材名 → [(槽位名, tensor)]。"""
    text = str(text or "")
    out, seen = [], set()
    for slot, m in (slot_meta or {}).items():
        if m.get("kind") != "image":
            continue
        name = str(m.get("name") or "")
        if not name:
            continue
        if (f"@{slot}" in text) or (slot and slot in text) or (name in text):
            item = JZL_ASSET_POOL.get(m.get("asset") or "")
            data = item.get("data") if isinstance(item, dict) else None
            if data is not None and slot not in seen:
                out.append((slot, data))
                seen.add(slot)
    return out


def _order_shot_images(pairs, slot_meta):
    """场景始终排第一位（只取一个场景），再角色，再道具/其他；上限 9。"""
    scenes, chars, others = [], [], []
    for slot, data in pairs:
        typ = (slot_meta.get(slot) or {}).get("type") or ""
        if typ == "场景":
            scenes.append((slot, data))
        elif typ == "角色":
            chars.append((slot, data))
        else:
            others.append((slot, data))
    seen, res = set(), []
    for slot, data in (scenes[:1] + chars + others):
        if slot in seen:
            continue
        seen.add(slot)
        res.append((slot, data))
        if len(res) >= 9:
            break
    return res


def _shot_images_for(text, shot_block, slot_meta):
    """为单个分镜确定配图：优先按编译后的调度指令，其次按文本 @引用/素材名，最后兜底首个场景。"""
    _h3, scene_instr, _vid, _aud = _parse_four_in_one(shot_block or text or "")
    pairs = _slot_pairs_from_scene_instruction(scene_instr, slot_meta)
    if not pairs:
        pairs = _mention_pairs_from_text(text or shot_block or "", slot_meta)
    ordered = _order_shot_images(pairs, slot_meta)
    has_scene = bool(ordered) and (slot_meta.get(ordered[0][0]) or {}).get("type") == "场景"
    if not has_scene:
        for slot, m in (slot_meta or {}).items():
            if m.get("type") == "场景" and m.get("kind") == "image":
                item = JZL_ASSET_POOL.get(m.get("asset") or "")
                data = item.get("data") if isinstance(item, dict) else None
                if data is not None:
                    ordered = [(slot, data)] + ordered
                    break
    return [d for _, d in ordered[:9]]


def _extract_shot_prompt_text(shot_block):
    """从一段分镜块里提取给下游的提示词文本：优先 detailed_description，其次 H3_PROMPT 正文，最后整段原文。"""
    block = str(shot_block or "").strip()
    h3, _scene, _vid, _aud = _parse_four_in_one(block)
    body = h3 or block
    m = re.search(r'(?m)^detailed_description\s*:\s*', body)
    if m:
        tail = body[m.end():]
        nxt = re.search(r'(?m)^[a-z_]+\s*:\s*', tail)
        end = nxt.start() if nxt else len(tail)
        desc = tail[:end].strip()
        if desc:
            return desc
    return body.strip()


def _split_shot_blocks(text):
    blocks = re.findall(r'\[SHOT_START\](.*?)\[SHOT_END\]', text or "", re.DOTALL)
    blocks = [b.strip() for b in blocks if b.strip()]
    if blocks:
        return blocks
    t = str(text or "").strip()
    return [t] if t else []


def _read_shot_cards(shot_prompts):
    """shot_prompts(JSON) → 9 个卡片文本（不足补空）。"""
    raw = shot_prompts
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:
            raw = []
    if isinstance(raw, dict):
        raw = raw.get("cards") or raw.get("shots") or []
    cards = []
    if isinstance(raw, list):
        cards = [str(x if x is not None else "") for x in raw]
    if not cards:
        cards = [""] * SHOT_GRID_COUNT
    while len(cards) % 3 != 0:
        cards.append("")
    if len(cards) < 3:
        cards += [""] * (3 - len(cards))
    return cards



# ══════════════════════════════════════════════════════════════════════
#  静态分镜图 LLM 链路（直接使用「分镜图生成」skill 作为系统设定词）
# ══════════════════════════════════════════════════════════════════════

def _load_mode_skill_text(manager, lang="zh"):
    """读取当前提示词来源（内置skill / 定义skill）对应的完整 skill 文本 + 名称（静默读取）。"""
    cfg = _skill_cfg(manager)
    text, sid = "", ""
    try:
        from .sheding.skills_loader_creator import default_skill_id, read_skill
        if cfg["mode_skill"]:
            text = read_skill("mode", cfg["mode_skill"], lang=lang) or ""
            if text:
                sid = cfg["mode_skill"]
        if not text:
            sid = default_skill_id("mode")
            text = read_skill("mode", sid, lang=lang) or ""
    except Exception:
        text, sid = "", ""
    name = sid.split(":", 1)[-1] if ":" in str(sid) else str(sid)
    return text, name


def _build_storyboard_system(skill_text, ref_image_intro, manager, story_style, name=""):
    parts = [str(skill_text or "").strip()]
    if "通用底座" in str(name or ""):
        try:
            style_txt = _resolve_style_text(manager, story_style, tag="分镜图生成", lang="zh")
        except Exception:
            style_txt = ""
        if style_txt:
            parts.append("## 风格补充（故事风格）\n" + style_txt)
    parts.append(
        "## 输出格式（必须严格遵守）\n"
        "- 每条分镜独占一行，格式：`分镜图_NN：<该镜头的静态分镜图提示词>`（NN 为两位数字：01、02、…）。\n"
        "- 每条提示词按 5 段式组织：景别与机位 / 参考图锚定 / 定格动作与微表情 / 光影与融合证据 / 画面质感。\n"
        "- 正文用 `@槽位名` 引用本镜头用到的素材；每条分镜只调用 1 个场景（场景排第一位），其后是角色/道具。\n"
        "- 只引用下列素材清单里存在的槽位，不得编造；不要输出 `<Picture N>` 这类数字编号。\n"
        "- 只输出分镜行，不要解释、不要 markdown 代码块。\n"
        "\n## 可用参考素材清单（@槽位名 = 素材名）\n"
        + (str(ref_image_intro or "").strip() or "（无）")
    )
    return "\n\n".join(parts)


def _parse_storyboard_shots(text):
    """把 LLM 输出的分镜文本解析为多条静态分镜提示词（去掉「分镜图_NN：」前缀）。"""
    t = str(text or "").strip()
    if t.startswith("```"):
        lines = t.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        t = "\n".join(lines).strip()
    prefix_re = re.compile(r'^\s*(分镜图|分镜|Scene|Shot)[_\s\-]*\d+[：:、.\)\]]?\s*', re.I)
    out, buf, started = [], "", False
    for raw in t.splitlines():
        line = raw.strip()
        if not line:
            continue
        if re.match(r'^\[(?:XB-|JZL|llama|错误|API)', line):
            continue
        if prefix_re.match(line):
            if buf:
                out.append(buf.strip())
            buf = prefix_re.sub("", line, count=1).strip()
            started = True
        elif started:
            buf = (buf + " " + line).strip() if buf else line
    if buf:
        out.append(buf.strip())
    if not out:
        out = [t] if t else []
    return [x for x in out if x]


def _run_storyboard_llm(manager, enhance, skill_text, skill_name, story, ref_image_intro,
                        story_style, seed, count_hint="", single=False):
    system_prompt = _build_storyboard_system(skill_text, ref_image_intro, manager, story_style, name=skill_name)
    if single:
        user_msg = ("请把下面这段分镜草稿改写成一条静态分镜图提示词（只输出 1 条分镜行，不要拆分）：\n\n"
                    + str(story or ""))
    else:
        user_msg = ("【故事 / 剧本】\n" + str(story or "") + "\n\n【分镜数量】\n"
                    + (count_hint or "请按剧情自行决定分镜数量（至少 1 条，建议 4~9 条）。"))
    import contextlib as _ctx
    import io as _io_mod
    _buf = _io_mod.StringIO()
    try:
        with _ctx.redirect_stdout(_buf):
            out = _llm_chat(enhance, system_prompt, user_msg, seed)
    except Exception as _e:
        out = f"[LLM 错误] {_e}"
    if not out or str(out).startswith(("[错误]", "[API 错误]", "[API 配置错误]", "[LLM 错误]")):
        return [], (out or "[错误] LLM 生成失败")
    return _parse_storyboard_shots(out), None



# ══════════════════════════════════════════════════════════════════════
#  两阶段静态分镜图链路：
#    ① 选参考图（只给槽位/类型/素材名，不给描述）→ 得到每段的图片调度顺序
#    ② 只用「被引用素材的描述」按 skill 写最终生图提示词（正文用 图1/图2… 指代）
# ══════════════════════════════════════════════════════════════════════

_PLAN_PREFIX_RE = re.compile(r'^\s*(?:分镜图|分镜|Scene|Shot)[_\s\-]*\d+[：:、.\)\]]?\s*', re.I)


def _slot_manifest_text(slot_meta):
    lines = []
    for slot, m in (slot_meta or {}).items():
        if m.get("kind") != "image":
            continue
        lines.append(f"- {slot} ｜ {m.get('type')} ｜ {m.get('name')}")
    return "\n".join(lines) or "（无可用素材）"


def _order_slots_for_bus(slots, slot_meta):
    """场景第一（只取一个），再角色，再道具/其他；去重；上限 9。"""
    seen, scenes, chars, others = set(), [], [], []
    for slot in (slots or []):
        if slot in seen:
            continue
        m = (slot_meta or {}).get(slot) or {}
        if m.get("kind") != "image":
            continue
        seen.add(slot)
        typ = m.get("type") or ""
        if typ == "场景":
            scenes.append(slot)
        elif typ == "角色":
            chars.append(slot)
        else:
            others.append(slot)
    ordered = scenes[:1] + chars + others
    if not scenes:
        for slot, m in (slot_meta or {}).items():
            if m.get("kind") == "image" and m.get("type") == "场景":
                ordered = [slot] + ordered
                break
    return ordered[:9]


def _norm_plan_line(line):
    l = str(line or "").strip()
    l = re.sub(r'^[-*•>]+\s*', '', l)
    l = re.sub(r'^\d+\s*[\.\)、:：]\s*', '', l)
    l = l.replace("**", "").replace("`", "").strip()
    return l


def _slots_mentioned_in_text(text, slot_meta):
    """按「槽位名 / 素材名」从文本里确定性提取引用的图片槽位（用于兜底与合并）。"""
    t = str(text or "")
    if not t:
        return []
    hits = []
    for slot, m in (slot_meta or {}).items():
        if m.get("kind") != "image":
            continue
        name = str(m.get("name") or "").strip()
        if (slot and slot in t) or (name and len(name) >= 2 and name in t):
            hits.append(slot)
    return hits


def _filter_available_slots(slots, slot_meta):
    """只保留素材池里确实有图片数据的槽位（避免提示词列出了图却没有图）。"""
    out = []
    for slot in (slots or []):
        m = (slot_meta or {}).get(slot) or {}
        item = JZL_ASSET_POOL.get(m.get("asset") or "")
        if isinstance(item, dict) and item.get("data") is not None:
            out.append(slot)
    return out


def _parse_plan_slots(text, slot_meta, expect=0, source_texts=None):
    """解析「分镜-参考图」规划输出 → [(有序槽位列表, 画面概要)]。"""
    t = str(text or "").strip()
    if t.startswith("```"):
        ls = t.splitlines()
        if ls and ls[0].startswith("```"):
            ls = ls[1:]
        if ls and ls[-1].strip().startswith("```"):
            ls = ls[:-1]
        t = "\n".join(ls).strip()
    result = []
    for raw in t.splitlines():
        line = _norm_plan_line(raw)
        if not line or re.match(r'^\[(?:XB-|JZL|llama|错误|API)', line):
            continue
        if not _PLAN_PREFIX_RE.match(line):
            continue
        rest = _PLAN_PREFIX_RE.sub("", line, count=1)
        slots, summary = [], ""
        for part in re.split(r'[|｜]', rest):
            part = part.strip()
            if not part:
                continue
            msum = re.match(r'^(?:概要|画面|内容|描述|镜头)[：:]\s*(.*)$', part)
            if msum:
                summary = msum.group(1).strip()
                continue
        slots = _slots_mentioned_in_text(line, slot_meta)
        result.append((_order_slots_for_bus(slots, slot_meta), summary))
    # 条数不足：用源文本兜底
    if source_texts:
        for i in range(len(result), len(source_texts)):
            fb = _slots_mentioned_in_text(source_texts[i], slot_meta)
            result.append((_order_slots_for_bus(fb, slot_meta), ""))
    if expect:
        while len(result) < expect:
            result.append(([], ""))
        result = result[:expect]
    return result


def _bus_from_slots(slots, slot_meta):
    imgs = []
    for slot in _filter_available_slots(slots, slot_meta)[:9]:
        m = (slot_meta or {}).get(slot) or {}
        item = JZL_ASSET_POOL.get(m.get("asset") or "")
        imgs.append(item.get("data"))
    return _bus_from_images(imgs)


def _refs_block(slots, slot_meta):
    """给 LLM 的参考图说明：特征仅供理解，严禁复述进提示词。"""
    lines = []
    for i, slot in enumerate((slots or [])[:9], 1):
        m = (slot_meta or {}).get(slot) or {}
        name = str(m.get("name") or "").strip()
        desc = str(m.get("desc") or "").strip()
        typ = str(m.get("type") or "").strip()
        line = f"图{i} = {typ}{name}"
        if desc:
            line += f"\n    特征（仅供理解，严禁复述或增删到提示词）：{desc}"
        lines.append(line)
    return "\n".join(lines)


def _refs_header_line(slots, slot_meta):
    """最终批量文本的参考图对应表（带素材描述，供下游生图模型对齐图号）。"""
    parts = []
    for i, slot in enumerate((slots or [])[:9], 1):
        m = (slot_meta or {}).get(slot) or {}
        name = str(m.get("name") or "").strip()
        typ = str(m.get("type") or "").strip()
        desc = str(m.get("desc") or "").strip()
        parts.append(f"图{i} = {typ}{name}" + (f"（{desc}）" if desc else ""))
    return ("【参考图】" + "；".join(parts)) if parts else ""


def _clean_slot_names(text, slots, slot_meta):
    """把正文里残留的槽位名/@引用 替换为 图N，避免调度名泄漏给生图模型。"""
    t = str(text or "")
    for i, slot in enumerate((slots or [])[:9], 1):
        t = t.replace("@" + slot, f"图{i}").replace(slot, f"图{i}")
    t = re.sub(r'@(?=[\u4e00-\u9fffA-Za-z])', '', t)
    return t


def _plan_refs_llm(manager, enhance, slot_meta, seed, story="", drafts=None):
    """第一阶段：只给槽位清单（不含描述），让 LLM 为每条分镜选参考图。返回 (text, err)。"""
    manifest = _slot_manifest_text(slot_meta)
    system = (
        "你是分镜参考图调度器，只负责为每条分镜选择要调用的参考图，不写生图提示词。\n"
        "规则：\n"
        "1. 每条分镜只能选 1 个「场景」且排第一，然后按需选该镜头出现的「角色」与「道具」。\n"
        "2. 只能从下面清单里选择槽位名，严禁编造不存在的槽位。\n"
        "3. 输出格式（每段独占一行）：`分镜图_NN：场景槽位 | 角色槽位 | 道具槽位 | 概要：一句话画面内容`"
        "（没有的角色/道具可省略，多个用 | 分隔）。\n"
        "4. 只输出分镜行，不要解释、不要 markdown 代码块。\n\n"
        "## 可用槽位清单（槽位名 ｜ 类型 ｜ 素材名）\n" + manifest
    )
    if drafts is not None:
        user = "\n".join(f"分镜图_{i:02d}：{c}" for i, c in enumerate(drafts, 1))
        user += ("\n\n以上每条草稿对应一条分镜（不要合并/拆分）；草稿里明确的 @槽位名/素材名必须沿用，"
                 "其余按剧情补充；概要写该草稿的画面内容。")
    else:
        user = ("【故事】\n" + str(story or "") + "\n\n【分镜数量】\n"
                "请按剧情自行决定分镜数量（建议 4~9 条，每条一个独立静态画面），并为每条选好参考图。")
    import contextlib as _ctx
    import io as _io_mod
    buf = _io_mod.StringIO()
    try:
        with _ctx.redirect_stdout(buf):
            out = _llm_chat(enhance, system, user, seed)
    except Exception as e:
        return "", f"[LLM 错误] {e}"
    if not out or str(out).startswith(("[错误]", "[API 错误]", "[API 配置错误]", "[LLM 错误]")):
        return "", (out or "[错误] 规划参考图失败")
    return str(out), None



# ── 视觉特征幻觉审计：禁止出现素材描述/用户原文里没有的外观细节 ──
_FEATURE_WORDS = (
    "耳朵", "尾巴", "翅膀", "犄角", "鬃毛", "鳞片", "绒毛", "毛发", "发型", "发色", "刘海",
    "胡须", "瞳色", "肤色", "围巾", "围脖", "帽子", "眼镜", "项链", "戒指", "手套", "靴子",
    "马甲", "外套", "裙子", "裤子", "衣服", "服装", "獠牙", "爪子", "面具", "披风", "铠甲",
    "盔甲", "斗笠", "草帽", "头巾", "发饰", "耳环",
)


_EFFECT_WORDS = (
    "阵纹", "法阵", "符文", "太极", "八卦", "屏障", "护盾", "防护罩", "能量罩", "光晕", "光环",
    "光效", "粒子", "闪电", "火焰", "烟雾", "尘烟", "星芒", "射线", "波纹", "残影", "拖尾",
)


_AUDIT_STOP = set("的和与及将把向在是着贴等有从被让到对很极并又也还就都而但则其为之所于是")


_AUDIT_STOP = set("的和与及将把向在是着贴等有从被让到对很极并又也还就都而但则其为之所于是了身穿戴披")


def _prefix_before(text, idx, maxn=2):
    out = ""
    j = idx - 1
    while j >= 0 and len(out) < maxn:
        ch = text[j]
        if ch in _AUDIT_STOP or not ("\u4e00" <= ch <= "\u9fff"):
            break
        out = ch + out
        j -= 1
    return out


def _audit_feature_hallucination(text, allowed, allowed_map=None):
    """返回输出里出现、但在 allowed（素材描述+用户原文+故事）里查不到修饰语的外观特征短语。

    allowed_map: {图号: 该参考图的「类型名称（描述）」}；命中时优先按就近的「图N」做实体级对照，
    避免 A 角色有的特征（如兔子长耳朵）被误判成 B 角色也有（土拨鼠只有短圆耳朵）。
    """
    t = str(text or "")
    a = str(allowed or "")
    if not t:
        return []

    def _mods_of(src, w):
        mods = set()
        k = 0
        while True:
            j = src.find(w, k)
            if j < 0:
                break
            k = j + len(w)
            mods.add(_prefix_before(src, j))
        return mods

    def _entity_allowed(idx):
        if not allowed_map:
            return a
        seg = t[max(0, idx - 30):idx]
        ms = list(re.finditer(r'图\s*(\d+)', seg))
        if ms:
            key = ms[-1].group(1)
            if key in allowed_map:
                return allowed_map[key]
        return a

    bad = []
    for w in _FEATURE_WORDS:
        if w not in t:
            continue
        start = 0
        while True:
            i = t.find(w, start)
            if i < 0:
                break
            start = i + len(w)
            scope = _entity_allowed(i)
            pre = _prefix_before(t, i)
            phrase = pre + w
            if phrase in scope:
                continue
            if w not in scope:
                if phrase not in bad:
                    bad.append(phrase)
                continue
            if not pre:
                continue
            mods = _mods_of(scope, w)
            if any(m and (pre == m or pre.endswith(m) or m.endswith(pre)) for m in mods):
                continue
            if phrase not in bad:
                bad.append(phrase)
    for w in _EFFECT_WORDS:
        if w in t and w not in a:
            if w not in bad:
                bad.append(w)
    return bad

def _run_storyboard_final(manager, enhance, skill_text, skill_name, blocks, seed, story=""):
    """第二阶段：每条分镜只带「被引用素材的描述」，按 skill 生成最终静态分镜图提示词。"""
    system = "\n\n".join([
        str(skill_text or "").strip(),
        (
            "## 输出格式（P0，必须严格遵守）\n"
            "- 每条分镜独占一行：`分镜图_NN：<该镜头的静态分镜图提示词>`（NN 两位数字：01、02、…），编号与下面给出的分镜编号一致。\n"
            "- 用「图1 / 图2 / 图3 …」指代参考图（图1=场景，其后依次是角色、道具）；严禁出现「角色A/场景A/道具A」等槽位名，"
            "严禁出现 `@` 引用或 `<Picture N>`。\n"
            "- **外观不重述**：下文给出的「特征」只用于让你理解角色/道具/场景，严禁把长相、服装、材质、地形、陈设等复述进提示词；"
            "只有用户原文/草稿里明确写出的外观与场景细节才可保留（并专业化表达，不得增改）。\n"
            "- **不臆造**：严禁新增原文/草稿没有的动作、物件、特效、光效、路人、环境细节；不得凭空想象用户未提及的新场景、新陈设、新道具。\n"
            "- **禁止编造视觉特征（P0）**：只能用素材描述与用户原文里出现过的视觉特征；严禁描写未出现过的身体部位与外观细节（耳朵/尾巴/角/翅膀/毛发/发型/发色/瞳色/肤色/服装/配饰/颜色/材质/纹理等），也不要写“长耳朵”“圆耳朵”这类未被描述的部件形态。可写的只有通用姿态与通用表情（仰头/转身/抬手/皱眉/张嘴/瞪眼/瞳孔收缩/视线落点）。\n"
            "- **空间与比例**：图1 是场景全貌；角色/道具必须落在场景中真实位置（门前/床边/桌旁等）并写出遮挡关系、透视与接触阴影；人物大小符合场景尺度与景别（远景小、近景大），绝不能人比房屋/门窗/家具还大或明显失调；保持人物参考图样式（不改外貌/服装/体型），只调整位置、姿态、表情与光线融合。\n"
            "- **一帧确定**：严禁「或/可能/似乎/大概/约/仿佛」式二选一或模糊表述；同一部位只写一个确定状态；不要凑字数写无意义细节（耳朵朝向、发丝方向等）。\n"
            "- **画风以参考图为准**：不要指定渲染风格/画风/色调/材质品质词（如“3D 渲染/写实 CG/电影剧照质感/暖黄色调”）。\n"
            "- 提示词按顺序写清：镜头与构图 → 画面关系（各图位置/占比/朝向/前后层次）→ 定格动作与表情 → 光影与融合（受光面/投影/接触阴影/环境反光）→ 氛围与景深；建议 120~300 字。\n"
            "- 不要重复列出「参考图清单」（节点会自动加）；只输出分镜行，不要解释、不要 markdown 代码块。"
        ),
    ])
    u = []
    if story:
        u.append("【故事 / 剧本】\n" + str(story))
    for i, b in enumerate(blocks, 1):
        seg = [f"【分镜 {i:02d}】", "参考图（只列本镜头引用的；特征仅供理解，禁止复述进提示词）：\n" + (b.get("refs") or "（无）")]
        draft = str(b.get("draft") or "").strip()
        if draft:
            label = ("画面概要（按此展开，不得改变镜头内容）" if b.get("from_plan")
                     else "用户草稿（如写明镜头/视角/构图必须沿用，可专业化优化但不可违背）")
            seg.append(label + "：\n" + draft)
        u.append("\n".join(seg))
    user = "\n\n".join(u) + f"\n\n请严格按分镜编号 01~{len(blocks):02d} 输出对应数量的分镜行。"
    import contextlib as _ctx
    import io as _io_mod
    buf = _io_mod.StringIO()
    try:
        with _ctx.redirect_stdout(buf):
            out = _llm_chat(enhance, system, user, seed)
    except Exception as e:
        return [], f"[LLM 错误] {e}"
    if not out or str(out).startswith(("[错误]", "[API 错误]", "[API 配置错误]", "[LLM 错误]")):
        return [], (out or "[错误] LLM 生成失败")

    prompts = _parse_storyboard_shots(out)
    # 审计：输出里出现素材描述/用户原文没有的外观特征 → 让 LLM 修正一次（删掉臆造特征）
    bad_all = []
    for k, b in enumerate(blocks):
        refs_s = str(b.get("refs") or "")
        allowed = "\n".join([refs_s, str(b.get("draft") or ""), str(story or "")])
        allowed_map = {}
        for ln in refs_s.splitlines():
            m = re.match(r'^\s*图\s*(\d+)\s*=\s*(.+)$', ln)
            if m:
                allowed_map[m.group(1)] = m.group(2)
        txt = prompts[k] if k < len(prompts) else ""
        bad = _audit_feature_hallucination(txt, allowed, allowed_map)
        if bad:
            bad_all.append((k + 1, bad))
    if bad_all:
        fix_lines = ["【修正要求】以下分镜的提示词里出现了素材描述/用户原文中**不存在**的外观特征（属臆造），必须删除或改写为通用姿态/表情表达："]
        for k, bad in bad_all:
            fix_lines.append(f"- 分镜 {k:02d}：{'、'.join(bad)}")
        fix_lines.append("修正后仍按原格式重新输出**全部分镜行**（编号不变），不要解释。")
        user2 = user + "\n\n" + "\n".join(fix_lines)
        buf2 = _io_mod.StringIO()
        try:
            with _ctx.redirect_stdout(buf2):
                out2 = _llm_chat(enhance, system, user2, seed)
            p2 = _parse_storyboard_shots(out2) if out2 and not str(out2).startswith(("[错误]", "[API 错误]", "[API 配置错误]", "[LLM 错误]")) else []
            if len(p2) == len(prompts):
                prompts = p2
        except Exception:
            pass
    return prompts, None


class XB_ShotGen(io.ComfyNode):
    """XB-🎞️ 分镜图生成。

    独立复制自「JZL - 🤖 MiniMax-H3短剧创作」，去掉视频生成/采样解码/参考视频音频链路，
    只保留 LLM 分镜提示词生成与「按提示词智能调度参考图片」两大能力：
      · 全自动处理分镜：单一提示词输入框，LLM 按剧情判定分镜段数及每段调用的素材；
      · 手写分镜提示词：9 宫格卡片，每张卡片一个分镜，LLM 按 skill 增强但不拆分；
      · 输出「批量文本」（每段分镜提示词）与「批量图片」（每段配套图片包，场景排第一位），
        两者按索引一一对应，提示词变则图片同步调度变化。
    """

    @classmethod
    def define_schema(cls):
        story_styles = _story_style_options()
        return io.Schema(
            node_id="XB_ShotGen",
            display_name="XB-🎞️ 分镜图生成",
            category="XB-BOX",
            description=("分镜生成：全自动处理分镜（单提示词，LLM 判定段数与素材）/ 手写分镜提示词"
                         "（9 宫格卡片，逐卡按 skill 增强）。输出批量文本 + 批量图片（场景第一，"
                         "按提示词智能调度，一一对应）。"),
            inputs=[
                io.Combo.Input("gen_mode", options=SHOT_GEN_MODES, default=SHOT_GEN_MODES[0],
                    socketless=True, display_name="生成模式",
                    tooltip="全自动处理分镜：单一提示词输入框，LLM 判定每段分镜调用哪些图片与分镜总数。\n"
                            "手写分镜提示词：9 宫格卡片，每张卡片一个分镜（按 skill 增强，不拆分）。"),
                io.String.Input("internal_prompt", display_name="节点内提示词", multiline=True,
                    socketless=True, default="",
                    tooltip="全自动处理分镜模式下的提示词（故事/剧本）"),
                io.String.Input("shot_prompts", display_name="分镜卡片", multiline=True,
                    socketless=True, default="[]",
                    tooltip="手写分镜提示词模式下的 9 宫格卡片内容（JSON 数组，随工作流保存）"),
                io.Combo.Input("story_style", options=story_styles, default=story_styles[0],
                    socketless=True, display_name="故事风格",
                    tooltip="故事风格（LLM 拆解与润色按此风格）"),
                io.String.Input("story_name", display_name="名称", default="",
                    socketless=True, tooltip="可选的名称（LLM 中间文件目录用）"),
                io.String.Input("manager_settings", display_name="节点配置", multiline=True,
                    socketless=True, default="",
                    tooltip="本节点独立保存的完整配置 JSON（资产/LLM/提示词预设），随工作流保存"),
            ],
            outputs=[
                io.Custom(BATCH_IMAGES_TYPE).Output("batch_images", display_name="批量图片",
                    is_output_list=True,
                    tooltip="每个分镜一份图片包（ref_image_0~8：场景排第一位，其后角色/道具），"
                            "与「批量文本」按索引一一对应；下游用「XB-📦 批量图片（解包）」拆成 9 张图"),
                io.String.Output("batch_text", display_name="批量文本",
                    is_output_list=True,
                    tooltip="每个分镜的提示词列表（与「批量图片」一一对应）"),
            ],
            is_output_node=False,
        )

    @classmethod
    def execute(cls, gen_mode=SHOT_GEN_MODES[0], internal_prompt="", shot_prompts="[]",
                story_style="热血战斗", story_name="", manager_settings=""):
        manager = _parse_node_manager_settings(manager_settings)
        assets_cfg = manager.get("assets") or {}
        enhance = manager.get("enhance") or {}
        prompt_lang = (enhance.get("prompt_lang") or "中文 [ZH]").strip() or "中文 [ZH]"
        prompt_source = _skill_cfg(manager)["prompt_source"]
        passthrough = prompt_source == "主界面文本"

        JZL_ASSET_POOL.clear()
        JZL_SLOT_MAP.clear()
        _manifest, _errors = _load_assets_into_pool(assets_cfg)
        ref_image_intro, ref_video_intro, ref_audio_intro, slot_to_asset = _build_asset_intro(assets_cfg)
        slot_meta = _build_slot_meta(assets_cfg)
        JZL_SLOT_MAP.update(slot_to_asset)

        cards = _read_shot_cards(shot_prompts)
        _story_probe = (internal_prompt or "") + "\n" + "\n".join(cards)
        enable_scene, enable_props, _enable_video, _enable_audio = _detect_enables(_story_probe, assets_cfg)

        duration = SEGMENT_DURATION_DEFAULT
        seed_control = (enhance.get("seed_control") or "randomize").strip() or "randomize"
        current_seed = int(enhance.get("seed", 0) or 0)
        if seed_control == "randomize":
            llm_seed = int(torch.randint(0, 0x7fffffffffffffff, (1,)).item())
        else:
            llm_seed = current_seed

        shots = []   # [(最终提示词文本, 图片总线)]

        _mode_skill_text, _mode_skill_name = "", ""
        if not passthrough:
            _mode_skill_text, _mode_skill_name = _load_mode_skill_text(manager, lang="zh")
            if not _mode_skill_text:
                print("[XB-分镜图生成] ⚠️ 未找到内置/自定义 skill → 退回旧的分段处理器链路")
        _use_static = (not passthrough) and bool(_mode_skill_text)

        def _finish_static(plan_entries, prompts):
            out = []
            for k, (slots, _summary) in enumerate(plan_entries):
                slots = _filter_available_slots(slots, slot_meta)
                body = prompts[k] if k < len(prompts) else ""
                body = _clean_slot_names(body, slots, slot_meta)
                header = _refs_header_line(slots, slot_meta)
                final = (header + "\n" + body).strip() if header else body.strip()
                if final:
                    out.append((final, _bus_from_slots(slots, slot_meta)))
            return out

        if gen_mode == SHOT_GEN_MODE_MANUAL:
            drafts = [(idx, (c or "").strip()) for idx, c in enumerate(cards) if (c or "").strip()]
            if passthrough:
                shots = [(card, _bus_from_images(_shot_images_for(card, card, slot_meta))) for _, card in drafts]
            elif _use_static:
                plan_out, err = _plan_refs_llm(manager, enhance, slot_meta, llm_seed, drafts=[c for _, c in drafts])
                if err:
                    return io.NodeOutput([], [], block_execution=f"⚠️ 参考图规划失败：{err}")
                plan_entries = _parse_plan_slots(plan_out, slot_meta, expect=len(drafts),
                                                 source_texts=[c for _, c in drafts])
                # 草稿里明确提到的素材（槽位名/素材名）一律并入该镜头参考图（防止 LLM 漏选）
                plan_entries = [
                    (_order_slots_for_bus(_filter_available_slots(slots, slot_meta)
                                          + _slots_mentioned_in_text(c, slot_meta), slot_meta), summ)
                    for (_, c), (slots, summ) in zip(drafts, plan_entries)
                ]
                blocks = [{"draft": c, "refs": _refs_block(slots, slot_meta), "from_plan": False}
                          for (_, c), (slots, _sum) in zip(drafts, plan_entries)]
                prompts, err = _run_storyboard_final(manager, enhance, _mode_skill_text, _mode_skill_name, blocks, llm_seed)
                if err:
                    return io.NodeOutput([], [], block_execution=f"⚠️ LLM/API 出错，已终止：{err}")
                shots = _finish_static(plan_entries, prompts)
            else:
                for idx, card in drafts:
                    manager["_jzl_auto_count"] = False
                    out, err = _run_script_processor(
                        card, manager, "1", story_style, story_name, duration, prompt_lang, llm_seed,
                        ref_image_intro=ref_image_intro, ref_video_intro="", ref_audio_intro="",
                        enable_scene=enable_scene, enable_props=enable_props,
                        enable_video=False, enable_audio=False,
                        mode="生成模式 (Generate)", gen_dir=None)
                    if err:
                        return io.NodeOutput([], [], block_execution=f"⚠️ 第{idx + 1}张卡片 LLM 出错：{err}")
                    try:
                        out = _compile_script_refs(out, slot_meta, tag="分镜生成", story=card)
                    except ValueError as ce:
                        return io.NodeOutput([], [], block_execution=f"❌ 第{idx + 1}张卡片：{ce}")
                    block = (_split_shot_blocks(out) or [out])[0]
                    txt = _extract_shot_prompt_text(block)
                    if txt:
                        shots.append((txt, _bus_from_images(_shot_images_for(block, block + "\n" + card, slot_meta))))
        else:
            prompt_input = (internal_prompt or "").strip()
            if not prompt_input:
                return io.NodeOutput([], [], block_execution="❌ 请先在节点内输入提示词")
            if passthrough:
                shots = [(b, _bus_from_images(_shot_images_for(b, b, slot_meta))) for b in _split_shot_blocks(prompt_input)]
            elif _use_static:
                plan_out, err = _plan_refs_llm(manager, enhance, slot_meta, llm_seed, story=prompt_input)
                if err:
                    return io.NodeOutput([], [], block_execution=f"⚠️ 参考图规划失败：{err}")
                plan_entries = _parse_plan_slots(plan_out, slot_meta, expect=0)
                if not plan_entries:
                    plan_entries = [([], "")]
                plan_entries = [
                    (_filter_available_slots(slots if slots else _order_slots_for_bus(
                        _slots_mentioned_in_text(summary, slot_meta), slot_meta), slot_meta), summary)
                    for slots, summary in plan_entries
                ]
                blocks = [{"draft": (s or ""), "refs": _refs_block(slots, slot_meta), "from_plan": True}
                          for slots, s in plan_entries]
                prompts, err = _run_storyboard_final(manager, enhance, _mode_skill_text, _mode_skill_name,
                                                     blocks, llm_seed, story=prompt_input)
                if err:
                    return io.NodeOutput([], [], block_execution=f"⚠️ LLM/API 出错，已终止：{err}")
                shots = _finish_static(plan_entries, prompts)
            else:
                _nl_err = _check_natural_language_input(prompt_input)
                if _nl_err:
                    return io.NodeOutput([], [], block_execution=f"❌ {_nl_err}")
                has_shots = bool(re.search(r'\[SHOT_START\]', prompt_input))
                manager["_jzl_auto_count"] = True
                if enhance.get("story_decompose", True) and not has_shots:
                    out, err = _run_script_processor(
                        prompt_input, manager, "剧情决定", story_style, story_name, duration,
                        prompt_lang, llm_seed, ref_image_intro=ref_image_intro,
                        ref_video_intro="", ref_audio_intro="",
                        enable_scene=enable_scene, enable_props=enable_props,
                        enable_video=False, enable_audio=False,
                        mode="生成模式 (Generate)", gen_dir=None)
                    if err:
                        return io.NodeOutput([], [], block_execution=f"⚠️ LLM/API 出错，已终止：{err}")
                    prompt_input = out
                if enhance.get("enabled", False):
                    out, err = _run_prompt_enhancer(prompt_input, manager, duration, story_style,
                                                    prompt_lang, llm_seed, story_name=story_name)
                    if err:
                        return io.NodeOutput([], [], block_execution=f"⚠️ LLM/API 出错，已终止：{err}")
                    prompt_input = out
                try:
                    prompt_input = _compile_script_refs(prompt_input, slot_meta, tag="分镜生成",
                                                        story=prompt_input)
                except ValueError as ce:
                    return io.NodeOutput([], [], block_execution=f"❌ {ce}")
                shots = [(_extract_shot_prompt_text(b), _bus_from_images(_shot_images_for(b, b, slot_meta)))
                         for b in _split_shot_blocks(prompt_input)]

        _llm_finish(enhance)

        texts = [t for t, _ in shots if t]
        buses = [b for t, b in shots if t]
        if not texts:
            return io.NodeOutput([], [], block_execution="⚠️ 没有生成任何分镜提示词")

        _src_label = "主界面文本" if passthrough else f"skill={_mode_skill_name or '未知'}"
        print(f"[XB-分镜图生成] 完成：{len(texts)} 段（{gen_mode}｜{_src_label}）")
        return io.NodeOutput(buses, texts, ui={"shot_gen_count": [str(len(texts))]})
