# 归帧 · LivePair

一个运行在 Windows 本机的离线照片与视频整理工具（Python + WebView2 + SQLite + 本机 Ollama）。

换手机、多硬盘备份、微信存图攒了几年后，硬盘里通常混着相机照片、聊天截图、表情包、被拆散的实况照片和一堆重复副本。直接传云端有隐私顾虑，市面上的自动清理工具又容易误删。**归帧（LivePair）**全程本机运行、不联网上传，把精确去重、实况照片配对、照片分类和视频分类拆成 4 个独立模块，预览确认后再分批归档。

<p align="center">
  <img src="docs/screenshots/overview-dashboard.png" alt="归帧 LivePair 影像档案总览" width="100%" />
</p>
<p align="center">
  <sub>总览页：来源目录、归档目标与照片分类 / 动态照片 / 重复文件 / 视频分类四个模块的处理进度</sub>
</p>

<p align="center">
  <img src="docs/screenshots/photos-workspace.png" alt="归帧 LivePair 照片分类工作台" width="100%" />
</p>
<p align="center">
  <sub>照片分类工作台：按拍摄文件、截图、表情包等类别分组浏览与筛选</sub>
</p>

---

## 照片分类为什么「先规则，后本地模型」

把上万张图全塞给本地多模态模型既慢又容易飘，但其实大部分照片用确定规则就能判清，真正模棱两可的只占一小部分：

```text
待分类照片
  ├─ 1. 硬件信息    有相机 EXIF（品牌/型号）或微信直拍命名 ──▶ 拍摄文件
  ├─ 2. 屏幕指纹    常见截图命名或手机/平板屏幕分辨率表   ──▶ 截图（16:9 这类易与壁纸撞车的尺寸仅限 PNG 直判）
  ├─ 3. 动图特征    无相机 EXIF 的小尺寸 GIF             ──▶ 表情包
  └─ 4. 本机模型    其余交给 Ollama 视觉模型（默认 qwen3.5:4b，可换 gemma4:e4b 或兼容 Vision API）
                    ├─ 结论明确 ──▶ 拍摄文件 / 截图 / 表情包 / 网图 / 自定义分类
                    └─ 拿不准或未装模型 ──▶ 待确认（留给人工处理，不硬猜）
```

### 实况照片与视频整理
- **双形态实况照片配对**：同时兼容苹果 / vivo 的「照片 + 视频」双文件模式（匹配 EXIF / QuickTime `ContentIdentifier`、抽帧感知哈希并做跨时区时间差容错）和安卓单文件内嵌动态照片（探测 XMP / 尾部 MP4），按可信度分五档，只自动处理确信档。
- **视频分类**：自动排除已经和实况照片配对的短片，抽取三帧拼图交给本地视觉模型区分拍摄视频、录屏、短视频和其他视频。

---

## 防误删约束

个人照片删错了找不回来，文件改动相关的几条边界写死在流程里：

- **去重只看字节完全一致**：不做相似图去重，只清理大小和 SHA-256 完全一致的副本；默认移入系统回收站，如果手动切到永久删除，必须输入「删除」二次确认。
- **扫描归类与移动解耦**：扫描和分类过程不碰源目录文件；归档时只处理已确认分类的条目，「待确认」和「未分析」一律留在原地。
- **先预览，支持按批撤回**：正式移动前先展示目标目录树预览；每次归档记录批次流水，发现分错可以整批或单组撤回原位。

---

## 本地运行与测试

### 环境要求
- Windows 10 / 11 x64
- Python 3.12+
- 可选本地模型：安装 [Ollama](https://ollama.com/) 后拉取默认视觉模型 `ollama pull qwen3.5:4b`（也可在设置里切换为 `gemma4:e4b` 或其他兼容接口；不装模型时，前三层规则分类、精确去重和实况配对仍可独立使用）
- 可选媒体工具：如需更完整的 HEIC/实况元数据与视频抽帧支持，需在系统 `PATH` 中安装 `exiftool` 和 `ffprobe`
- 仅跑自动化 UI 冒烟时需要：Node.js 18+（执行 `npm install` 安装 Playwright）

### 启动与验证

```powershell
# 1. 创建虚拟环境并安装 Python 依赖
python -m venv 01_项目源码\.venv
01_项目源码\.venv\Scripts\pip install -r 05_环境与依赖\Python依赖-最小.txt

# 2. 启动桌面界面
01_项目源码\.venv\Scripts\python 01_项目源码\launcher.py
```

运行仓库自带的自动化验证（51 项核心 Python 单元测试覆盖去重/实况/撤回、11 个前端 JS 语法检查、以及在临时隔离目录启动服务和 Playwright 的 UI 冒烟，不触碰真实相册）：

```powershell
# 如需跑 UI 冒烟，先安装一次 npm 依赖
npm install
powershell -NoProfile -ExecutionPolicy Bypass -File .\verify.ps1
```

---

## 目录结构

```text
01_项目源码/
  app/
    analysis/       目录扫描、字节去重、双形态实况配对、分级照片分类、视频分类
    ai/             Ollama（默认 qwen3.5:4b）与 OpenAI 兼容视觉接口适配
    media/          ExifTool / FFprobe / 缩略图 / 回收站调用
    server/         本地 HTTP API、任务队列与归档撤回流水
    web/            桌面前端（总览、照片、实况、重复项、视频、设置）
  tests/            51 项核心后端与撤回单元测试
05_环境与依赖/      Python 依赖清单
scripts/            前端语法检查与临时隔离目录 Playwright 冒烟脚本
docs/screenshots/   隔离环境实跑截图
DESIGN.md           界面视觉规范
verify.ps1          一键验收脚本
```

采用 [MIT License](LICENSE)。
