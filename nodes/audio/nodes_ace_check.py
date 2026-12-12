"""XB-BOX - 🎵 ACE 预检

站在 caption / 歌词进入官方生成节点之前，做一次纯文本体检，并把两路文本**原样透传**：

    caption ─┬─→ caption
             └─→ （检查用的副本）
    lyrics  ─┬─→ lyrics
             └─→ （检查用的副本）

节点内的显示框（web/xb_ace_check.js）会显示两段结果：
    歌词 ⚠️ 有待改进：副歌只写了一次，重复副歌要把词再写一遍
    设定 ✅ 通过验证

检查永远不阻断执行；唯一"不合规但真会改变输出"的是 caption + 歌词 > 4096
（官方核心静默截断歌词末尾），会标成必改。

CATEGORY: XB/ACE
"""

try:
    from ...libs.ace_music_plan import preflight_report
except ImportError:  # 以文件方式直接加载时的兜底
    from ace_music_plan import preflight_report


class XB_AceCheck:
    """ACE 预检 — 透传 caption / 歌词并显示体检结果"""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "optional": {
                # forceInput：只出圆点端口，不出输入框（值从上游节点接进来）
                "caption": ("STRING", {
                    "forceInput": True,
                    "tooltip": "接「ACE 风格描述」的 caption（原样透传给下游）",
                }),
                "lyrics": ("STRING", {
                    "forceInput": True,
                    "tooltip": "接「ACE 歌词」的 lyrics（原样透传给下游）",
                }),
            }
        }

    RETURN_TYPES = ("STRING", "STRING")
    RETURN_NAMES = ("caption", "lyrics")
    OUTPUT_NODE = True
    FUNCTION = "build"
    CATEGORY = "XB/ACE"

    def build(self, caption="", lyrics=""):
        report, _ok = preflight_report(caption, lyrics)
        return {"ui": {"text": [report]}, "result": (caption, lyrics)}


NODE_CLASS_MAPPINGS = {"XB_AceCheck": XB_AceCheck}
NODE_DISPLAY_NAME_MAPPINGS = {"XB_AceCheck": "XB-BOX - 🎵 ACE 预检"}
