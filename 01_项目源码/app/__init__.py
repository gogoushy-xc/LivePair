"""照片整理 LP —— 本地照片/视频整理工具。

注意：这里不再预热 onnxruntime。
CLIP 那套 ONNX 推理已经删掉，模型全部走 Ollama 的 HTTP 接口，
进程里没有任何原生推理库，也就没有「必须先于 Qt 加载」的约束。

以后如果再引入原生库（比如 ONNX 版的检测模型），
必须在这里预热，否则先建 QApplication 再 import 会 access violation。
"""

from .version import APP_NAME, APP_VERSION, ENGINE_VERSION  # noqa: F401
