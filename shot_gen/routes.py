"""XB 分镜图生成 — 前端 HTTP 端点（独立于 JZL 插件）。

路径前缀统一 /xb_toolbox/shot/，避免与 JZL 插件的 /jzl/* 路由冲突。
"""

import os

from aiohttp import web
from server import PromptServer

from .nodes_shot_gen import (
    _read_manager_settings,
    _write_manager_settings,
    _load_preview_text,
    _resolve_asset_path,
    _safe_story_name,
)
from .sheding import skills_loader_creator as _sk


def _decode_text(raw):
    for enc in ("utf-8-sig", "gbk", "latin-1"):
        try:
            return raw.decode(enc)
        except Exception:
            continue
    return ""


def _archive_asset(path, kind):
    p = (path or "").strip()
    if not p:
        return p
    if p.startswith("jzl/") or p.startswith("jzl\\"):
        return p.replace("\\", "/")
    import folder_paths, shutil
    in_dir = os.path.abspath(folder_paths.get_input_directory())
    jzl_dir = os.path.join(in_dir, "jzl")
    if os.path.isfile(p):
        abs_p = os.path.abspath(p)
    else:
        r = _resolve_asset_path(p)
        abs_p = os.path.abspath(r) if r and os.path.isfile(r) else ""
    if not abs_p:
        return p
    if abs_p.startswith(jzl_dir + os.sep):
        return os.path.relpath(abs_p, in_dir).replace("\\", "/")
    try:
        kind_dir = os.path.join(jzl_dir, kind)
        os.makedirs(kind_dir, exist_ok=True)
        filename = os.path.basename(abs_p)
        dest = os.path.join(kind_dir, filename)
        i = 1
        split = os.path.splitext(filename)
        while os.path.exists(dest):
            filename = f"{split[0]} ({i}){split[1]}"
            dest = os.path.join(kind_dir, filename)
            i += 1
        shutil.copy2(abs_p, dest)
        return os.path.join("jzl", kind, filename).replace("\\", "/")
    except Exception:
        return p


def _parse_assets_text(text):
    assets = {"images": [], "videos": [], "audios": []}
    cur = None
    _map = {"图片": "images", "视频": "videos", "音频": "audios"}
    for raw in (text or "").lstrip("\ufeff").splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("## "):
            cur = _map.get(line[3:].strip())
            continue
        if line.startswith("#") or cur is None:
            continue
        parts = [p.strip() for p in line.split("|")]
        if len(parts) < 6:
            continue
        typ, letter, name, desc, p, enabled = parts[:6]
        assets[cur].append({
            "type": typ, "letter": letter, "name": name,
            "description": desc, "path": p, "enabled": enabled == "1",
        })
    return assets


@PromptServer.instance.routes.get("/xb_toolbox/shot/manager")
async def xb_shot_manager_get(request):
    try:
        import folder_paths
        from .llama_backend import chat_handlers as _ch
        all_llms = folder_paths.get_filename_list("LLM")
        llm_list = [f for f in all_llms if "mmproj" not in f.lower()]
        mmproj_list = ["None"] + [f for f in all_llms if "mmproj" in f.lower()]
        try:
            from .sheding.story_styles_creator import STORY_STYLES as _ss, style_labels as _mk
            story_styles = list(_ss.keys())
            story_style_labels = _mk()
        except Exception:
            story_styles, story_style_labels = ["热血战斗"], {}
        try:
            import nodes as _cnodes
            clip_types = list(_cnodes.CLIPLoader.INPUT_TYPES()["required"]["type"][0])
        except Exception:
            clip_types = ["qwen_image"]
        try:
            _te = list(folder_paths.get_filename_list("text_encoders"))
        except Exception:
            _te = []
        try:
            _cl = list(folder_paths.get_filename_list("clip"))
        except Exception:
            _cl = []
        all_clip_models = list(dict.fromkeys(_te + _cl))
    except Exception:
        llm_list, mmproj_list, _ch = [], ["None"], ["None"]
        story_styles, story_style_labels = [], {}
        clip_types, all_clip_models = ["qwen_image"], []
    return web.json_response({
        "ok": True,
        "settings": _read_manager_settings(),
        "llm_models": llm_list,
        "mmproj_models": mmproj_list,
        "chat_handlers": _ch,
        "story_styles": story_styles,
        "story_style_labels": story_style_labels,
        "clip_types": clip_types,
        "all_clip_models": all_clip_models,
        "diffusion_models": [], "clip_models": [], "vae_models": [], "lora_models": [],
        "upscaler_models": [], "selflift_upscaler_models": ["none"],
        "semantic_bridge_adapters": [],
        "prompt_skills": [], "custom_skills": [], "skill_descs": {},
        "prompt_skills_dir": _sk.skills_dir("mode", user=False),
        "prompt_skills_custom_dir": _sk.skills_dir("mode", user=True),
    })


@PromptServer.instance.routes.post("/xb_toolbox/shot/manager")
async def xb_shot_manager_post(request):
    try:
        payload = await request.json()
        settings = payload if isinstance(payload, dict) else {}
        _write_manager_settings(settings)
        return web.json_response({"ok": True, "settings": settings})
    except Exception as exc:
        return web.json_response({"ok": False, "error": str(exc)}, status=500)


@PromptServer.instance.routes.post("/xb_toolbox/shot/upload_asset")
async def xb_shot_upload_asset(request):
    try:
        post = await request.post()
        file = post.get("file")
        kind = (post.get("kind") or "image").strip()
        if kind not in {"image", "video", "audio"}:
            kind = "image"
        if not file or not getattr(file, "file", None):
            return web.json_response({"error": "未收到文件"}, status=400)
        filename = os.path.basename((file.filename or "").strip())
        if not filename:
            return web.json_response({"error": "文件名为空"}, status=400)
        ext = os.path.splitext(filename)[1].lower()
        allow = {
            "image": {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif"},
            "video": {".mp4", ".mov", ".webm", ".avi", ".mkv"},
            "audio": {".wav", ".mp3", ".flac", ".ogg", ".m4a", ".aac", ".wma", ".opus"},
        }.get(kind, set())
        if ext not in allow:
            return web.json_response({"error": f"{kind} 类型不支持扩展名 {ext}"}, status=400)
        import folder_paths
        sub = os.path.join("jzl", kind)
        out_dir = os.path.join(folder_paths.get_input_directory(), sub)
        os.makedirs(out_dir, exist_ok=True)
        dest = os.path.join(out_dir, filename)
        i = 1
        split = os.path.splitext(filename)
        while os.path.exists(dest):
            filename = f"{split[0]} ({i}){split[1]}"
            dest = os.path.join(out_dir, filename)
            i += 1
        with open(dest, "wb") as f:
            f.write(file.file.read())
        rel = os.path.join(sub, filename).replace("\\", "/")
        return web.json_response({"ok": True, "path": rel, "name": filename,
                                  "subfolder": sub, "type": "input"})
    except Exception as exc:
        return web.json_response({"error": f"上传失败：{exc}"}, status=500)


@PromptServer.instance.routes.get("/xb_toolbox/shot/asset_preview")
async def xb_shot_asset_preview(request):
    path = (request.query.get("path") or "").strip()
    if not path:
        return web.json_response({"error": "缺少 path"}, status=400)
    ext = os.path.splitext(path)[1].lower()
    if ext not in {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif"}:
        return web.json_response({"error": "仅支持图片预览"}, status=400)
    path = _resolve_asset_path(path)
    if not path:
        return web.json_response({"error": "文件不存在"}, status=404)
    try:
        from PIL import Image, ImageOps
        import io
        img = Image.open(path)
        img = ImageOps.exif_transpose(img)
        img = img.convert("RGB")
        img.thumbnail((256, 256), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=80)
        return web.Response(body=buf.getvalue(), content_type="image/jpeg")
    except Exception as exc:
        return web.json_response({"error": f"预览失败：{exc}"}, status=500)


@PromptServer.instance.routes.get("/xb_toolbox/shot/asset_full")
async def xb_shot_asset_full(request):
    path = (request.query.get("path") or "").strip()
    if not path:
        return web.json_response({"error": "缺少 path"}, status=400)
    ext = os.path.splitext(path)[1].lower()
    if ext not in {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif"}:
        return web.json_response({"error": "仅支持图片"}, status=400)
    path = _resolve_asset_path(path)
    if not path:
        return web.json_response({"error": "文件不存在"}, status=404)
    try:
        from PIL import Image, ImageOps
        import io
        img = Image.open(path)
        img = ImageOps.exif_transpose(img)
        img = img.convert("RGB")
        if max(img.size) > 4096:
            img.thumbnail((4096, 4096), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return web.Response(body=buf.getvalue(), content_type="image/png")
    except Exception as exc:
        return web.json_response({"error": f"原图加载失败：{exc}"}, status=500)


@PromptServer.instance.routes.get("/xb_toolbox/shot/skills")
async def xb_shot_skills_list(request):
    kind = (request.query.get("kind") or "").strip()
    try:
        if not kind:
            return web.json_response({"ok": True,
                                      "kinds": {k: _sk.KIND_LABELS[k] for k in _sk.KINDS}})
        if kind not in _sk.KINDS:
            return web.json_response({"ok": False, "error": f"未知 skill 类型：{kind}"}, status=400)
        return web.json_response({
            "ok": True, "kind": kind, "label": _sk.KIND_LABELS[kind],
            "items": _sk.list_skills(kind),
            "dirs": {"builtin": _sk.skills_dir(kind, user=False),
                     "user": _sk.skills_dir(kind, user=True)},
        })
    except Exception as exc:
        return web.json_response({"ok": False, "error": str(exc)}, status=500)


@PromptServer.instance.routes.get("/xb_toolbox/shot/skills/read")
async def xb_shot_skills_read(request):
    kind = (request.query.get("kind") or "").strip()
    skill_id = (request.query.get("id") or "").strip()
    try:
        if kind not in _sk.KINDS:
            return web.json_response({"ok": False, "error": f"未知 skill 类型：{kind}"}, status=400)
        text = _sk.read_skill(kind, skill_id)
        if text is None:
            return web.json_response({"ok": False, "error": "skill 不存在"}, status=404)
        return web.json_response({"ok": True, "kind": kind, "id": skill_id, "text": text})
    except Exception as exc:
        return web.json_response({"ok": False, "error": str(exc)}, status=500)


@PromptServer.instance.routes.post("/xb_toolbox/shot/skills/import")
async def xb_shot_skills_import(request):
    try:
        post = await request.post()
        kind = (post.get("kind") or "").strip()
        file = post.get("file")
        if kind not in _sk.KINDS:
            return web.json_response({"ok": False, "error": f"未知 skill 类型：{kind}"}, status=400)
        if not file or not getattr(file, "file", None):
            return web.json_response({"ok": False, "error": "未收到文件"}, status=400)
        filename = os.path.basename((file.filename or "").strip())
        if os.path.splitext(filename)[1].lower() not in (".txt", ".md", ".markdown"):
            return web.json_response({"ok": False, "error": "只支持 .txt / .md 文本文件"}, status=400)
        text = _decode_text(file.file.read(1_048_576))
        skill_id, err = _sk.import_skill(kind, filename, text)
        if err:
            return web.json_response({"ok": False, "error": err}, status=400)
        return web.json_response({"ok": True, "id": skill_id, "items": _sk.list_skills(kind)})
    except Exception as exc:
        return web.json_response({"ok": False, "error": f"导入失败：{exc}"}, status=500)


@PromptServer.instance.routes.get("/xb_toolbox/shot/creator_last_prompt")
async def xb_shot_creator_last_prompt(request):
    try:
        return web.json_response({"ok": True, "text": _load_preview_text()})
    except Exception as e:
        return web.json_response({"ok": False, "error": str(e), "text": ""})


@PromptServer.instance.routes.post("/xb_toolbox/shot/export_assets")
async def xb_shot_export_assets(request):
    try:
        import folder_paths, datetime
        payload = await request.json()
        assets = payload.get("assets") if isinstance(payload, dict) else None
        story_name = (payload.get("story_name") if isinstance(payload, dict) else "") or ""
        if not isinstance(assets, dict):
            return web.json_response({"error": "缺少素材数据"}, status=400)
        ts = datetime.datetime.now().strftime("%Y%m%d%H%M%S")
        safe_story = _safe_story_name(story_name)
        has_story = bool(str(story_name).strip())
        base_dir = os.path.join(folder_paths.get_output_directory(), "jzl")
        out_dir = os.path.join(base_dir, safe_story) if has_story else base_dir
        os.makedirs(out_dir, exist_ok=True)
        fname = f"参考素材_{safe_story}_{ts}.txt" if has_story else f"参考素材_{ts}.txt"
        path = os.path.join(out_dir, fname)

        def _cl(v):
            return (str(v) if v is not None else "").replace("|", "／").strip()

        lines = ["# XB 素材库（MiniMax 分镜生成）v1", "# 每行：类型 | 编号 | 名称 | 描述 | 路径 | 启用(1/0)", ""]
        for key, label in (("images", "图片"), ("videos", "视频"), ("audios", "音频")):
            lines.append(f"## {label}")
            for item in assets.get(key) or []:
                if not isinstance(item, dict):
                    continue
                lines.append(f"{_cl(item.get('type'))} | {_cl(item.get('letter'))} | {_cl(item.get('name'))} | "
                             f"{_cl(item.get('description'))} | {_cl(item.get('path'))} | "
                             f"{'1' if item.get('enabled', True) else '0'}")
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines))
        try:
            rel = os.path.relpath(path, folder_paths.get_output_directory()).replace("\\", "/")
        except Exception:
            rel = ""
        return web.json_response({"ok": True, "path": path, "rel": rel})
    except Exception as exc:
        return web.json_response({"error": f"导出失败：{exc}"}, status=500)


@PromptServer.instance.routes.post("/xb_toolbox/shot/import_assets")
async def xb_shot_import_assets(request):
    try:
        payload = {}
        try:
            payload = await request.json() or {}
        except Exception:
            payload = {}
        text = payload.get("text") if isinstance(payload, dict) else None
        if text is None:
            return web.json_response({"error": "缺少素材文本"}, status=400)
        assets = _parse_assets_text(text)
        _kind_map = {"images": "image", "videos": "video", "audios": "audio"}
        for _key, _kind in _kind_map.items():
            for _item in assets.get(_key) or []:
                if isinstance(_item, dict):
                    _item["path"] = _archive_asset(_item.get("path"), _kind)
        return web.json_response({"ok": True, "assets": assets})
    except Exception as exc:
        return web.json_response({"error": f"导入失败：{exc}"}, status=500)


@PromptServer.instance.routes.post("/xb_toolbox/shot/archive_assets")
async def xb_shot_archive_assets(request):
    try:
        payload = await request.json() or {}
        assets = payload.get("assets") if isinstance(payload, dict) else None
        if not isinstance(assets, dict):
            return web.json_response({"error": "缺少素材数据"}, status=400)
        _kind_map = {"images": "image", "videos": "video", "audios": "audio"}
        archived = {"images": [], "videos": [], "audios": []}
        for key, kind in _kind_map.items():
            for item in assets.get(key) or []:
                if not isinstance(item, dict):
                    continue
                item = dict(item)
                item["path"] = _archive_asset(item.get("path"), kind)
                archived[key].append(item)
        return web.json_response({"ok": True, "assets": archived})
    except Exception as exc:
        return web.json_response({"error": f"归档失败：{exc}"}, status=500)


def register_routes():
    return True
