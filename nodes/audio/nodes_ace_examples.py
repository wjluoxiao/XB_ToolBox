"""XB-BOX - 🎵 ACE 官方范例（200 条，离线）

官方文档说得很直接：「200 条内置范例是最好的提示词参考，挑一条接近的改」。
数据来自官方仓库 acemusic/data/examples.json（裁剪为 id / language / family / style /
caption / lyrics，已放在 libs/ace_music_examples.json）。

用途：
  · 新手不知道怎么写 caption → 选一条范例，直接拿到 caption + 歌词；
  · 想听某个曲风的手感 → 挑对应 family 的条目改词。

CATEGORY: XB/ACE
"""

import json
import os

_DATA = None
_LABELS = None

_DATA_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
                          "libs", "ace_music_examples.json")


def _load():
    global _DATA, _LABELS
    if _DATA is not None:
        return _DATA, _LABELS
    try:
        with open(_DATA_PATH, "r", encoding="utf-8") as handle:
            _DATA = json.load(handle)
    except Exception:
        _DATA = []
    _LABELS = [f"{item['id']}｜{item['language']}｜{item['family']} · {item['style']}" for item in _DATA]
    return _DATA, _LABELS


class XB_AceExample:
    """ACE 官方范例 — 一键回填 caption + 歌词"""

    @classmethod
    def VALIDATE_INPUTS(cls, **kwargs):
        return True

    @classmethod
    def INPUT_TYPES(cls):
        data, labels = _load()
        return {
            "required": {
                "范例": (labels or ["（未找到 examples.json）"], {
                    "default": labels[0] if labels else "（未找到 examples.json）",
                    "tooltip": "官方 200 条范例（语言｜家族 · 风格）。编号与官方 examples.json 一致",
                }),
                "随机": ("BOOLEAN", {
                    "default": False,
                    "tooltip": "开启后按 seed 随机挑一条，忽略上面的下拉",
                }),
                "seed": ("INT", {
                    "default": 0, "min": 0, "max": 0x7FFFFFFF,
                    "tooltip": "随机挑选用的种子（「随机」关闭时不生效）",
                }),
            }
        }

    RETURN_TYPES = ("STRING", "STRING", "STRING")
    RETURN_NAMES = ("caption", "lyrics", "信息")
    FUNCTION = "build"
    CATEGORY = "XB/ACE"

    def build(self, 范例, 随机, seed):
        data, labels = _load()
        if not data:
            return "", "", "❌ 没有找到 libs/ace_music_examples.json，范例功能不可用（其它节点不受影响）"
        item = None
        if 随机:
            item = data[seed % len(data)]
        else:
            # 先按完整标签找；工作流里可能是旧标签（id 相同、风格名改过），退回按 id 前 3 位找
            item = next((x for x, label in zip(data, labels) if label == 范例), None)
            if item is None and isinstance(范例, str):
                prefix = 范例.split("｜")[0]
                item = next((x for x in data if x["id"] == prefix), None)
        if item is None:
            item = data[0]
        info = (f"官方范例 {item['id']}\n"
                f"语言 {item['language']} · {item['family']} · {item['style']}\n"
                f"caption {len(item['caption'])} 字符 · 歌词 {len(item['lyrics'])} 字符\n"
                f"（caption + 歌词 = {len(item['caption']) + len(item['lyrics'])} / 4096）")
        if item["language"] == "instrumental":
            info += "\n这条是官方纯音乐范例：歌词只有段落标签，属于正常写法。"
        return item["caption"], item["lyrics"], info


NODE_CLASS_MAPPINGS = {"XB_AceExample": XB_AceExample}
NODE_DISPLAY_NAME_MAPPINGS = {"XB_AceExample": "XB-BOX - 🎵 ACE 官方范例"}
