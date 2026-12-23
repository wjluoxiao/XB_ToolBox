"""XB — 📦 批量图片（解包）节点。

配套「XB-🎞️ 分镜图生成」的「批量图片」输出：
输入一条 XB_BATCH_IMAGES 图片包（ref_image_0 ~ ref_image_8，场景排第一位），
输出 9 张图片（图片1 ~ 图片9），供下游图片生成节点使用。
"""

BATCH_IMAGES_TYPE = "XB_BATCH_IMAGES"
BATCH_IMAGE_KEYS = tuple(f"ref_image_{i}" for i in range(9))


class XB_BatchImagesUnpack:
    """批量图片（解包）：1 条图片包 → 9 张图片。"""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "batch_images": (BATCH_IMAGES_TYPE, {"force_input": True}),
            },
        }

    RETURN_TYPES = tuple("IMAGE" for _ in BATCH_IMAGE_KEYS)
    RETURN_NAMES = tuple(f"图片{i + 1}" for i in range(len(BATCH_IMAGE_KEYS)))
    FUNCTION = "unpack"
    CATEGORY = "XB-BOX"

    def unpack(self, batch_images):
        bus = batch_images if isinstance(batch_images, dict) else {}
        return tuple(bus.get(key) for key in BATCH_IMAGE_KEYS)
