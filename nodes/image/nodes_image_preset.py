"""XB-BOX - 🖼️ 图像编辑预设 / 生图提示词预设（图）—— 提示词拼装 + 姿态参考图 + 穿搭参考图
=================================================================
两个节点共用「姿态参考图 / 穿搭参考图」这两个能力：

· XB_ImagePreset            （图像编辑预设）：**去掉** latent 相关参数与「空latent」端口，
                              只输出 提示词 / 姿态图 / 穿搭图；
· XB_ImagePromptPresetRef   （生图提示词预设（图））：改名前的**老节点**原样恢复 ——
                              保留 latent类型 / 画幅比例 / 宽度 / 高度 / 生成数量 与
                              「空latent」输出端口，输出 提示词 / 空latent / 姿态图 / 穿搭图。

二者都完全**继承** nodes_image_prompt_preset.XB_ImagePromptPreset 的参数与拼词逻辑，
只额外做两件事：
    ① 多两个内部字段 pose_ref / outfit_ref（前端隐藏，由「🎬 姿态参考图选择 /
       👚 穿搭参考图选择」按钮写入，值 = JSON {"path": 库内相对路径, "name": 展示名}，
       随工作流保存）；
    ② 多两个 IMAGE 输出「姿态图 / 穿搭图」，执行时从用户自行绑定的图库读图
       （带素材清单的整套图库或普通图片文件夹都支持，见 xb_gallery.py）。
"""

from ...libs import xb_gallery
from .nodes_image_prompt_preset import (
    LANG_ZH,
    MODE_TEXT2IMG,
    OUTPUT_LANGS,
    PRESET_MODES,
    XB_ImagePromptPreset,
    _norm_combo,
    build_prompt,
    preset_text_of,
)

_REF_TOOLTIP = ("内部字段（节点表面不显示）：由「参考图选择」按钮写入的图库相对路径 JSON；"
                "随工作流保存，换机器 / 换图库后需重新选择。")

# 从父类里摘掉这几个「关于 latent」的输入（顺序保持父类剩余部分不变）
LATENT_FIELDS = ("latent_kind", "aspect_ratio", "width", "height", "batch_size")


class XB_ImagePreset(XB_ImagePromptPreset):
    """图像编辑预设：提示词拼装 + 姿态 / 穿搭参考图输出（无 latent 参数与端口）。"""

    @classmethod
    def INPUT_TYPES(cls):
        data = super().INPUT_TYPES()
        for key in LATENT_FIELDS:
            data["required"].pop(key, None)
        # 追加在 manager_settings 之后 → 不影响老工作流 widgets_values 的顺序
        data["required"]["pose_ref"] = ("STRING", {"default": "", "tooltip": _REF_TOOLTIP})
        data["required"]["outfit_ref"] = ("STRING", {"default": "", "tooltip": _REF_TOOLTIP})
        return data

    RETURN_TYPES = ("STRING", "IMAGE", "IMAGE")
    RETURN_NAMES = ("提示词", "姿态图", "穿搭图")
    FUNCTION = "generate"
    CATEGORY = "XB_ToolBox/Image_Params"
    DESCRIPTION = ("图像编辑预设：输出语言 + 8 大类元素面板拼词 + 预设句 / 预设文件，"
                   "外加「🎬 姿态参考图选择 / 👚 穿搭参考图选择」两个按钮：可绑定带素材清单的整套图库"
                   "（按体系/分类/视角/标签筛选，按姿势编号分组并带视角条）或任意普通图片文件夹（按文件名多宫格）。"
                   "参考图可单独勾选「禁用」：禁用后该输出不做任何输出（等同 mute），下游节点会被跳过。"
                   "不含 latent 参数，也不输出空 latent。输出：①提示词 ②姿态图 ③穿搭图。")

    @classmethod
    def IS_CHANGED(cls, manager_settings="", pose_ref="", outfit_ref="", **kwargs):
        keys = ("output_lang", "preset_mode", "three_view_text", "internal_prompt")
        sig = {k: kwargs.get(k) for k in keys}
        return (f"{manager_settings}|{sig}|{pose_ref}|{outfit_ref}"
                f"|{xb_gallery.fingerprint('pose', pose_ref)}"
                f"|{xb_gallery.fingerprint('costume', outfit_ref)}")

    def generate(self, output_lang, preset_mode, three_view_text,
                 internal_prompt="", manager_settings="", pose_ref="", outfit_ref=""):
        output_lang = _norm_combo(output_lang, OUTPUT_LANGS, LANG_ZH)
        preset_mode = _norm_combo(preset_mode, PRESET_MODES, MODE_TEXT2IMG)

        # 设定词：老工作流里遗留的「上一版内置默认句」自动换成当前默认（用户改过的原样保留）
        preset_text = preset_text_of(preset_mode, output_lang, three_view_text)
        prompt = build_prompt(output_lang, preset_mode, preset_text, internal_prompt)

        print(f"[XB-图像编辑预设] 模式 {preset_mode}丨语言 {output_lang}丨提示词 {len(prompt)} 字"
              f"丨姿态图 {'有' if pose_ref else '无'}丨穿搭图 {'有' if outfit_ref else '无'}")

        return (prompt,
                xb_gallery.load_reference("pose", pose_ref),
                xb_gallery.load_reference("costume", outfit_ref))


class XB_ImagePromptPresetRef(XB_ImagePromptPreset):
    """生图提示词预设（图）：生图提示词预设（带 latent 参数与空latent 输出）+ 姿态 / 穿搭参考图。

    ⚠️ 这是改名（0.11.22）之前的老节点「XB-BOX - 🖼️ 生图提示词预设（图）」的完整功能：
    改名时它被拆成了「图像编辑预设」（去掉了 latent 参数与空latent 端口 = XB_ImagePreset），
    带 latent 的（图）版本就此消失 —— 这里按老版本原样恢复成独立节点，两个节点共存。
    """

    @classmethod
    def INPUT_TYPES(cls):
        data = super().INPUT_TYPES()
        # 追加在 manager_settings 之后 → 不影响 widgets_values 的顺序（与老版本一致）
        data["required"]["pose_ref"] = ("STRING", {"default": "", "tooltip": _REF_TOOLTIP})
        data["required"]["outfit_ref"] = ("STRING", {"default": "", "tooltip": _REF_TOOLTIP})
        return data

    RETURN_TYPES = ("STRING", "LATENT", "IMAGE", "IMAGE")
    RETURN_NAMES = ("提示词", "空latent", "姿态图", "穿搭图")
    FUNCTION = "generate"
    CATEGORY = "XB_ToolBox/Image_Params"
    DESCRIPTION = ("生图提示词预设（图）：生图提示词预设（文生图提示词预设 Pro）的全部能力——latent类型 + "
                   "画幅比例/宽度/高度/生成数量 + 8 大类元素面板拼词 + 预设文件——之上，"
                   "外加「🎬 姿态参考图选择 / 👚 穿搭参考图选择」两个按钮：可绑定带素材清单的整套图库"
                   "（按体系/分类/视角/标签筛选，按姿势编号分组并带视角条）或任意普通图片文件夹（按文件名多宫格）。"
                   "参考图可单独勾选「禁用」：禁用后该输出不做任何输出（等同 mute），下游节点会被跳过。"
                   "输出：①提示词 ②空latent ③姿态图 ④穿搭图。")

    @classmethod
    def IS_CHANGED(cls, manager_settings="", pose_ref="", outfit_ref="", **kwargs):
        base = super().IS_CHANGED(manager_settings=manager_settings, **kwargs)
        return (f"{base}|{pose_ref}|{outfit_ref}"
                f"|{xb_gallery.fingerprint('pose', pose_ref)}"
                f"|{xb_gallery.fingerprint('costume', outfit_ref)}")

    def generate(self, output_lang, preset_mode, latent_kind, three_view_text, aspect_ratio,
                 width, height, batch_size, internal_prompt="", manager_settings="",
                 pose_ref="", outfit_ref=""):
        prompt, latent = super().generate(
            output_lang=output_lang, preset_mode=preset_mode, latent_kind=latent_kind,
            three_view_text=three_view_text, aspect_ratio=aspect_ratio,
            width=width, height=height, batch_size=batch_size,
            internal_prompt=internal_prompt, manager_settings=manager_settings)
        print(f"[XB-生图提示词预设（图）] 姿态图 {'有' if pose_ref else '无'}"
              f"丨穿搭图 {'有' if outfit_ref else '无'}")
        return (prompt, latent,
                xb_gallery.load_reference("pose", pose_ref),
                xb_gallery.load_reference("costume", outfit_ref))


NODE_CLASS_MAPPINGS = {
    "XB_ImagePreset": XB_ImagePreset,
    "XB_ImagePromptPresetRef": XB_ImagePromptPresetRef,
}
NODE_DISPLAY_NAME_MAPPINGS = {
    "XB_ImagePreset": "XB-BOX - 🖼️ 图像编辑预设",
    "XB_ImagePromptPresetRef": "XB-BOX - 🖼️ 生图提示词预设（图）",
}
