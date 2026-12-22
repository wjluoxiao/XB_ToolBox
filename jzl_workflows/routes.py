"""XB_ToolBox — 「机智罗的工作流」模板数据服务
=========================================================
目录结构::

    jzl_workflows/workflows/
        index.json / index.zh.json         清单（结构照抄官方 comfyui-workflow-templates）
        <分类>/<name>.json                 工作流本体
        <分类>/<name>-1.webp               预览图

清单结构 ``[{moduleName, category, title, icon, type, templates: [...]}]``，
``title`` 同时是分类文件夹名。

前端「机智罗」侧栏面板只读这两个清单，按 ``category`` / ``title`` 分组渲染卡片，
点击卡片再取 ``<分类>/<name>.json`` 加载工作流，预览图按官方 ``<name>-1.webp`` 约定托管。

安全：只放行清单里登记过的（分类, 文件名）组合，且解析后的路径必须仍在 ``workflows`` 目录内。
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

from aiohttp import web

ROOT = Path(__file__).resolve().parent / "workflows"

# 面板静态资源（图标 / 样式）：由本模块单独托管，绕开 /extensions 的 24h 强缓存
WEB_DIR = Path(__file__).resolve().parent / "web"
WEB_ASSETS = (
    "xb_icon_dark.png",
    "xb_icon_light.png",
    "xb_workflow_gallery.css",
)

# 「提示词」页的文案来源：与「生图提示词预设」节点共用同一批 .txt
PROMPT_DIRS = {
    "zh": Path(__file__).resolve().parent.parent / "xb_skill" / "XB_ImagePromptPreset" / "ZH",
    "en": Path(__file__).resolve().parent.parent / "xb_skill" / "XB_ImagePromptPreset" / "EN",
}

# 清单文件名（英文 / 中文）
MANIFESTS = ("index.json", "index.zh.json")

# 插件版本号（从插件根目录的 pyproject.toml 读，避免另存一份写死）
PYPROJECT = Path(__file__).resolve().parent.parent / "pyproject.toml"
_VERSION_LINE = re.compile(r'^version\s*=\s*"([^"]+)"', re.MULTILINE)

# 版本更新检测：只在 ComfyUI 启动时静默问一次 GitHub，之后不再联网，结果缓存在内存里
UPDATE_API = "https://api.github.com/repos/wjluoxiao/XB_ToolBox/releases/latest"
LATEST_RELEASE_PAGE = "https://github.com/wjluoxiao/XB_ToolBox/releases/latest"
UPDATE_PAGE = LATEST_RELEASE_PAGE
UPDATE_UA = "XB_ToolBox-UpdateCheck"
UPDATE_TIMEOUT = 6
_UPDATE = {
    "checked": False,
    "latest": "",
    "url": UPDATE_PAGE,
    "error": "",
    "checkedAt": 0.0,
}
_UPDATE_LOCK = threading.Lock()

_PROMPT_PREFIX = re.compile(r"^\d+\s*[-_.]\s*")

# 提示词分组（前端「全部类型」下拉用）：按标题关键词归类，中英文通用
PROMPT_GROUP_RULES = (
    ("image_edit", ("编辑", "修复", "风格化", "换场景", "全景", "合成",
                    "edit", "restoration", "stylize", "scene", "panorama", "compose")),
    ("text2image", ("视图", "三视", "四视", "五视", "版面", "信息图", "分镜", "透明",
                    "view", "layout", "infographic", "poster", "storyboard", "transparent")),
)
PROMPT_GROUP_FALLBACK = "text2image"

# 提示词效果图：与 .txt 同名、放同一目录（也允许放在 preview/ 子目录下）
PROMPT_IMAGE_EXTS = (".webp", ".png", ".jpg", ".jpeg", ".gif")
PROMPT_IMAGE_SUBDIR = "preview"

# 放行文件名只允许 ASCII 安全字符，天然排除 "/" 与 ".."
_SAFE_NAME = re.compile(r"^[A-Za-z0-9._-]+$")
# 分类文件夹名（即清单里的 group title）：允许中文与空格，只禁路径分隔符 / 非法字符
_BAD_DIR_CHARS = set('/\\:*?"<>|')


def _safe_dir(name: str) -> bool:
    if not name or name.startswith(".") or name != name.strip():
        return False
    if any(ch in _BAD_DIR_CHARS or ord(ch) < 32 for ch in name):
        return False
    return True


def _bundle_version() -> str:
    """插件版本号：优先读 pyproject.toml，读不到就退回包元数据。"""
    try:
        match = _VERSION_LINE.search(PYPROJECT.read_text(encoding="utf-8"))
        if match:
            return match.group(1)
    except OSError:
        pass
    try:
        from importlib.metadata import PackageNotFoundError, version
        try:
            return version("XB_ToolBox")
        except PackageNotFoundError:
            return ""
    except Exception:
        return ""


def _version_tuple(text: str) -> tuple:
    """把 "0.11.23" 这类版本串换成可比较的整数元组（遇到非数字就截断）。"""
    parts = []
    for chunk in re.split(r"[.\-+]", str(text).strip().lstrip("vV")):
        if chunk.isdigit():
            parts.append(int(chunk))
        else:
            break
    return tuple(parts) or (0,)


def _fetch_latest_release() -> tuple[str, str]:
    """问一次最新版本，返回 (版本号, 发布页地址)。

    优先用 releases/latest 的 302 跳转地址取 tag —— 未认证的 GitHub API 只有 60 次/小时，
    很容易被限流；跳转地址不限流。拿不到再退回 API。
    """
    errors = []
    try:
        request = urllib.request.Request(LATEST_RELEASE_PAGE,
                                         headers={"User-Agent": UPDATE_UA})
        with urllib.request.urlopen(request, timeout=UPDATE_TIMEOUT) as response:
            final_url = response.geturl()
        match = re.search(r"/releases/tag/([^/?#]+)", final_url)
        if match:
            return urllib.parse.unquote(match.group(1)).lstrip("vV"), final_url
        errors.append("no tag in redirect url")
    except Exception as error:
        errors.append(f"redirect: {error}")

    try:
        request = urllib.request.Request(UPDATE_API, headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": UPDATE_UA,
        })
        with urllib.request.urlopen(request, timeout=UPDATE_TIMEOUT) as response:
            payload = json.loads(response.read().decode("utf-8", "replace"))
        tag = str(payload.get("tag_name") or payload.get("name") or "").strip()
        url = str(payload.get("html_url") or UPDATE_PAGE)
        if tag:
            return tag.lstrip("vV"), url
        errors.append("api: no tag")
    except Exception as error:
        errors.append(f"api: {error}")
    raise RuntimeError("; ".join(errors))


def _check_update() -> None:
    """联网检测一次；失败只记下错误，不影响面板其它功能。"""
    try:
        latest, url = _fetch_latest_release()
        with _UPDATE_LOCK:
            _UPDATE.update(latest=latest, url=url, error="", checked=True,
                           checkedAt=time.time())
    except Exception as error:  # 无网络 / 被墙 / GitHub 限流都会走到这里
        with _UPDATE_LOCK:
            _UPDATE.update(error=str(error)[:200], checked=True, checkedAt=time.time())


def _start_update_check() -> None:
    threading.Thread(target=_check_update, name="xb-update-check", daemon=True).start()


def _update_state() -> dict:
    with _UPDATE_LOCK:
        state = dict(_UPDATE)
    current = _bundle_version()
    latest = state.get("latest", "")
    state["current"] = current
    state["hasUpdate"] = bool(latest) and _version_tuple(latest) > _version_tuple(current)
    state["checkedAt"] = int(state.get("checkedAt") or 0)
    return state


def _read_manifest(name: str) -> list:
    path = ROOT / name
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return data if isinstance(data, list) else []


def _allowed_files() -> dict[str, set[str]]:
    """清单登记过的文件白名单：{分类文件夹: {文件名}}（工作流本体 + 预览图）。"""
    allowed: dict[str, set[str]] = {}
    for manifest_name in MANIFESTS:
        for group in _read_manifest(manifest_name):
            if not isinstance(group, dict):
                continue
            folder = group.get("title")
            if not isinstance(folder, str) or not _safe_dir(folder):
                continue
            bucket = allowed.setdefault(folder, set())
            templates = group.get("templates")
            if not isinstance(templates, list):
                continue
            for tpl in templates:
                if not isinstance(tpl, dict):
                    continue
                name = tpl.get("name")
                if isinstance(name, str) and _SAFE_NAME.match(name):
                    bucket.add(f"{name}.json")
                thumbnails = tpl.get("thumbnail")
                if isinstance(thumbnails, list):
                    for thumb in thumbnails:
                        if not isinstance(thumb, str):
                            continue
                        base = thumb.replace("\\", "/").rsplit("/", 1)[-1]
                        if _SAFE_NAME.match(base):
                            bucket.add(base)
    return allowed


def _prompt_image(folder: Path, stem: str) -> Path | None:
    """找提示词的效果图：同目录同名，其次 preview/ 子目录同名。"""
    for candidate_dir in (folder, folder / PROMPT_IMAGE_SUBDIR):
        if not candidate_dir.is_dir():
            continue
        for ext in PROMPT_IMAGE_EXTS:
            path = candidate_dir / f"{stem}{ext}"
            if path.is_file():
                return path
    return None


def _prompt_group(title: str) -> str:
    """按标题关键词归类，供前端「全部类型」下拉筛选。"""
    lowered = title.lower()
    for group, keywords in PROMPT_GROUP_RULES:
        if any(keyword in lowered for keyword in keywords):
            return group
    return PROMPT_GROUP_FALLBACK


def _load_prompts(locale: str) -> list[dict]:
    """读取提示词预设（.txt）为 [{name, title, text, image, group}]，标题去掉编号前缀。"""
    folder = PROMPT_DIRS.get(locale)
    if folder is None or not folder.is_dir():
        return []
    items = []
    for path in sorted(folder.glob("*.txt")):
        try:
            text = path.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if not text:
            continue
        image = _prompt_image(folder, path.stem)
        title = _PROMPT_PREFIX.sub("", path.stem).strip() or path.stem
        items.append({
            "name": path.stem,
            "title": title,
            "text": text,
            "image": image.name if image else "",
            "group": _prompt_group(title),
        })
    return items


def _prompt_image_files(locale: str) -> dict[str, Path]:
    """该语言下所有可用的效果图 {文件名: 路径}，用于路由白名单。"""
    folder = PROMPT_DIRS.get(locale)
    files: dict[str, Path] = {}
    if folder is None or not folder.is_dir():
        return files
    for stem_path in sorted(folder.glob("*.txt")):
        image = _prompt_image(folder, stem_path.stem)
        if image is not None:
            files[image.name] = image
    return files


def _save_template(folder: str, name: str, payload: dict) -> int:
    """把工作流写回 workflows/<分类>/<name>（直接覆盖，不备份）。返回写入字节数。"""
    base = (ROOT / folder).resolve()
    target = (base / name).resolve()
    if base.parent != ROOT.resolve() or target.parent != base:
        raise ValueError("path escapes workflows dir")

    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(text, encoding="utf-8", newline="\n")
    os.replace(tmp, target)
    return len(text.encode("utf-8"))


def register_routes():
    from server import PromptServer

    routes = PromptServer.instance.routes

    @routes.get("/xb_toolbox/templates/{filename}")
    async def get_template_manifest(request):
        """两个清单本身（index.json / index.zh.json）。"""
        filename = request.match_info.get("filename", "")
        if filename not in MANIFESTS:
            raise web.HTTPNotFound()

        target = (ROOT / filename).resolve()
        if target.parent != ROOT.resolve() or not target.is_file():
            raise web.HTTPNotFound()

        headers = {
            # 清单必须实时反映磁盘改动
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        }
        return web.FileResponse(target, headers=headers)

    @routes.get("/xb_toolbox/templates/{folder}/{filename}")
    async def get_template_asset(request):
        folder = request.match_info.get("folder", "")
        filename = request.match_info.get("filename", "")
        if not _SAFE_NAME.match(filename) or filename not in _allowed_files().get(folder, ()):
            raise web.HTTPNotFound()

        base = (ROOT / folder).resolve()
        target = (base / filename).resolve()
        if base.parent != ROOT.resolve() or target.parent != base or not target.is_file():
            raise web.HTTPNotFound()

        headers = {
            "Cache-Control": "no-cache",
            "X-Content-Type-Options": "nosniff",
        }
        return web.FileResponse(target, headers=headers)

    @routes.get("/xb_toolbox/version")
    async def get_version(request):
        """面板页签行显示的插件版本号。"""
        return web.json_response(
            {"version": _bundle_version()},
            headers={"Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff"},
        )

    @routes.get("/xb_toolbox/update")
    async def get_update(request):
        """启动时那次检测的结果（只读缓存，不再联网）。"""
        return web.json_response(
            _update_state(),
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
        )

    @routes.get("/xb_toolbox/assets/{name}")
    async def get_web_asset(request):
        """面板静态资源（图标 / 样式）单独托管。

        /extensions/* 由 ComfyUI 静态托管并带 ``max-age=86400``，换图换样式后浏览器会一直用旧的；
        这里用 no-cache，让浏览器每次协商，改完普通刷新即可生效。
        """
        name = request.match_info.get("name", "")
        if name not in WEB_ASSETS:
            raise web.HTTPNotFound()
        target = WEB_DIR / name
        if not target.is_file():
            raise web.HTTPNotFound()
        return web.FileResponse(
            target,
            headers={"Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff"},
        )

    @routes.get("/xb_toolbox/prompts/{locale}")
    async def get_prompts(request):
        """「提示词」页数据：直接读 xb_skill/XB_ImagePromptPreset 下的 .txt。"""
        locale = request.match_info.get("locale", "")
        if locale not in PROMPT_DIRS:
            raise web.HTTPNotFound()
        return web.json_response(
            _load_prompts(locale),
            headers={"Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff"},
        )

    @routes.get("/xb_toolbox/prompts/{locale}/{filename}")
    async def get_prompt_image(request):
        """提示词效果图：只放行与某个 .txt 同名（含 preview/ 下）的图片。"""
        locale = request.match_info.get("locale", "")
        filename = request.match_info.get("filename", "")
        if locale not in PROMPT_DIRS:
            raise web.HTTPNotFound()
        target = _prompt_image_files(locale).get(filename)
        if target is None:
            raise web.HTTPNotFound()
        return web.FileResponse(
            target,
            headers={"Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff"},
        )

    @routes.post("/xb_toolbox/dev/save/{folder}/{filename}")
    async def save_template(request):
        """开发者模式：把面板里打开的工作流覆盖回内置文件。

        只允许清单里登记过的 ``<分类>/<name>.json``；清单本身（index*.json）不可写。
        直接覆盖（不备份），写盘用临时文件 + 原子替换，避免写一半损坏。
        """
        folder = request.match_info.get("folder", "")
        filename = request.match_info.get("filename", "")
        if (
            not _SAFE_NAME.match(filename)
            or not filename.endswith(".json")
            or filename not in _allowed_files().get(folder, ())
        ):
            raise web.HTTPForbidden(text="template not writable")

        try:
            payload = await request.json()
        except (ValueError, UnicodeDecodeError):
            raise web.HTTPBadRequest(text="invalid json")
        if not isinstance(payload, dict) or not isinstance(payload.get("nodes"), list):
            raise web.HTTPBadRequest(text="not a workflow")

        try:
            size = _save_template(folder, filename, payload)
        except (OSError, ValueError) as error:
            raise web.HTTPInternalServerError(text=str(error))

        return web.json_response(
            {"ok": True, "file": f"{folder}/{filename}", "size": size},
            headers={"Cache-Control": "no-store"},
        )

    # ComfyUI 启动时就在后台问一次 GitHub，结果由 /xb_toolbox/update 读取
    _start_update_check()
