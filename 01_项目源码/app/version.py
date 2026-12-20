"""版本与识别引擎版本。

ENGINE_VERSION 变化表示「识别逻辑变了」，旧缓存会被标记为需要重算，
从而实现「识别能力更新后补查之前漏掉的项目」。
"""

APP_NAME = "归帧 LivePair"
APP_ID = "LPGallery"
APP_VERSION = "1.1.0"

# 任何影响识别结果的逻辑改动都应让这个数字 +1
ENGINE_VERSION = "2026.11.1"

# 视觉分类引擎标识（可在设置里替换为 onnx-clip 等）
DEFAULT_VISION_ENGINE = "qwen3.5:4b"
