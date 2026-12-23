# -*- coding: utf-8 -*-
"""??????? XB_ToolBox ????? LLM ???LLAMA_CPP_STORAGE / chat_handlers??

???????? LLM ??????? XB_ToolBox ? `nodes/llm/nodes_llama.py` ??
LLAMA_CPP_STORAGE ????????????????????????
  ? load_model(config, purpose="")  ?? ???? purpose ???XB ??????? config?
  ? _resolve_model_path / model_available ?? ????????????
"""

import os
import folder_paths

from ..nodes.llm.nodes_llama import LLAMA_CPP_STORAGE as _XB_STORAGE, chat_handlers


class _ShotLLAMA_CPP_STORAGE(_XB_STORAGE):
    @classmethod
    def load_model(cls, config, purpose=""):
        return super().load_model(config)

    @staticmethod
    def _resolve_model_path(model, label="?? LLM ??"):
        name = str(model or "").strip()
        if not name:
            raise FileNotFoundError(
                f"???{label}??????????? ? ?? LLM ?????????????????")
        cands = []
        if os.path.isabs(name):
            cands.append(name)
        cands.append(os.path.join(folder_paths.models_dir, "LLM", name))
        try:
            full = folder_paths.get_full_path("LLM", name)
        except Exception:
            full = None
        if full:
            cands.append(full)
        for p in cands:
            if p and os.path.isfile(p):
                return p
        try:
            avail = list(folder_paths.get_filename_list("LLM"))
        except Exception:
            avail = []
        shown = "?".join(avail[:8]) + ("?" if len(avail) > 8 else "") if avail else "models/LLM ???????"
        raise FileNotFoundError(
            f"{label}????{name}?models/LLM ????{shown}??"
            "?????????? ? ?? LLM ??????????????????????")

    @staticmethod
    def model_available(model):
        try:
            _ShotLLAMA_CPP_STORAGE._resolve_model_path(model)
            return True
        except Exception:
            return False


LLAMA_CPP_STORAGE = _ShotLLAMA_CPP_STORAGE
