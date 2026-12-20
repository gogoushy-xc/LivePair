# 技术决策存档

这份文档记录技术选型和实现约束。产品怎么做在 `product-rules.md`，这里只写「用什么做、为什么、不能怎么做」。

---

## 一、技术栈

| 层 | 选型 | 理由 |
|---|---|---|
| 语言 | Python 3.12 | 图像和视频生态最全，打包成熟 |
| 界面 | PyQt6 6.7.1 | 原生控件，列表滚动不重绘，无网页套壳的闪烁 |
| 数据库 | SQLite | 单文件，无需安装，可随程序目录走 |
| 图像 | Pillow + pillow-heif 1.8 | HEIC/HEIF 解码，支持多线程和内置缩略图 |
| 视频 | OpenCV（自带解码器） | 抽帧，支持 H.264/H.265 |
| 视频兜底 | ffmpeg.exe（打包） | 冷门编码，如 ProRes |
| 视觉推理 | Ollama + Gemma4:e4b | 本机服务，模型和显卡调度归它管；绿色目录不带模型 |

Python 3.12.10，Qt 6.7.1，均已在本机验证可导入。

---

## 二、硬件与加速

本机：RTX 4060 Ti 16GB，驱动 621.14，未装 CUDA 开发工具。

ONNX Runtime 的 CUDA 版本只需要运行库 DLL，不需要 nvcc，可以一起打包。

**但 CUDA 不是瓶颈。** 实测：HEIC 解码单张 300 毫秒量级，视觉推理只要 3 到 20 毫秒。解码占九成时间。

真正的提速手段按收益排序：

1. 优先抽 HEIC 内嵌缩略图（5 毫秒，快六十倍）
2. 没有内嵌缩略图才解码，解码多进程并行
3. 缩略图落盘缓存，二次访问直接读
4. CUDA 加速推理（锦上添花）

---

## 三、打包

绿色目录，不做安装器。一个文件夹拷走就能用。

视觉模型归本机 Ollama 管，绿色目录不再带 CLIP 模型、onnxruntime 和 CUDA 运行库。
自带 Python 运行时、PyQt6、Pillow/pillow-heif、OpenCV、ffmpeg、ExifTool。
2026-11-21 实测：`dist/照片整理LP-轻量版` 0.68 GB，验证可独立启动。

使用前提：目标机器装好 Ollama，并拉一次 `gemma4:e4b`。软件通过
`127.0.0.1:11434` 调它；服务没起时状态栏和分类页都会明确写「未连接」，
不会静默把所有图判成待确认。

数据默认在 `%LOCALAPPDATA%\LPGallery`；程序目录放 `portable.flag` 后改存
`data\`，整个文件夹拷走即可。

**启动器 exe（2026-11-21 加）。** 用户实测 `启动.vbs` 双击毫无反应，逐层排查确认是 WSH / 脚本宿主被禁，不是软件问题（`pythonw.exe`、Qt 初始化、`app.main` 都单独验过能跑）。所以绿色目录里加了一个 `照片整理LP.exe`：PyInstaller 6.22.3，`--onefile --noconsole`，8.0 MB。

它只做一件事：调同目录 `runtime\pythonw.exe -m app.main`。应用依赖一个都不重打，Qt 平台插件、pillow_heif、ONNX 的 DLL 全沿用绿色目录里现成的，正好避开上面「PyInstaller 容易漏 DLL」那个风险。exe 里自带的精简 Python 只用来跑这个启动器。源码 `launcher.py`，重建脚本 `build_exe.py`；`build_portable.py` 重建时会把缓存的 exe 带回目录。

exe 支持 `--probe`：只写 `启动器.log`，不开窗口，用来验证 exe 自身能跑、能找到 runtime。`app/main.py` 另写 `logs\启动.log`，pythonw 没有 stdout 也能留痕。VBS 和「启动（备用）.bat」保留作备用入口。

---

## 四、模型与分类（2026-11-21 晚最终方案）

**判定链，顺序固定：**

1. EXIF 有相机信息 → 拍摄文件。硬规则，不看画面。
2. 分辨率命中手机屏幕表 → 截图。零成本，`app/analysis/screens.py`，40 组尺寸带 ±2 容差和长截图识别。用户真实库里覆盖 7,305 / 11,377 张（64%）。
3. 其余交给本机视觉模型 Gemma4:e4b（走 Ollama）。单张约 1.4 秒，4,072 张约 1.6 小时。
4. 模型没把握 → 待确认，不硬塞。

**为什么是纯 Gemma，不是 CLIP 或双模型分流：**

- CLIP 已整体删除。两级架构会把第一级的错误锁死，后面的模型救不回来；CLIP 也读不了字，而截图和表情包的区别恰恰在字上。
- 实测 qwen3-vl:8b 平均 7.6 秒、截图 4/4；gemma4:e4b 平均 1.4 秒、截图 2/4。用户选纯 Gemma，时间优先，截图误差靠分辨率表和人工兜底。
- llama.cpp 只做过对比：Gemma 在 llama.cpp 1120 token 预算下截图 4/5、单张 5 秒；Qwen 在 llama.cpp 上行为漂移严重（短提示词 1/6 对），不能进产品。当前不做 llama.cpp 常驻。
- 不做 OpenCV/OCR 文本分流，不接 Xiaomi-OCR（以后做文字索引用），不做第二模型复核。

**渐进式：** 每 100 张写库一次，界面增量追加；可暂停/继续/停止；第一批出来提示「先看看这 100 张对不对」；归档与分类解耦，已确认的可以随时搬。界面会显示第几批、总数、当前数、百分比和预计时间，并提供「查看这批」入口。
模型名是配置项；换模型只重算待确认和低置信度，`source='user'` 的行永不动。

**规则优先于旧标签（2026-11-21 修）。** `app/analysis/classify.py` 的
`rule_label()` / `decide_row()` 是唯一判定链，`classify_all`、
`vision.reclassify_pending` 和设置里的「校正旧结果」都走它。
`skip_engine` 不再提前过滤：每一行都先跑 EXIF/分辨率规则，规则命中就覆盖旧模型标签；
只有纯模型结果才在同引擎时跳过。设置里的「校正旧结果」只跑规则、不调模型，几秒修完旧错标。

**内置算法引擎**（像素特征）保留作兜底，不依赖任何模型，永远可用。

**视频四分类（2026-11-21 加）。** `app/analysis/vidclass.py`：

- 只处理没配成实况的视频；实况视频跟着实况目录走。
- 强规则先判：屏幕分辨率 + 时长 ≥ 30 秒 → 录屏；横屏 ≥ 10 分钟 → 其他视频。
- 其余用 OpenCV 抽 10%/50%/90% 三帧，横向拼图，交给同一个 Ollama 模型；
  提示词问 `ui / portrait / caption / shot`，组合成四类。
- 模型没把握进其他视频，低置信度；手动改过的永不被覆盖。
- 目录：`视频\拍摄视频`、`视频\录屏`、`视频\短视频`、`视频\其他视频`，平铺不按年。
- `planner.plan_videos()` 只搬已分类的视频；未分析的不动。

**Ollama 资源：** 服务常驻、崩溃自动重启、显存调度归它管；绿色目录不再带 CUDA 库和 onnxruntime，也不需要 `os.add_dll_directory` 那套加载顺序约束。

## 四之二、元数据由谁读

**ExifTool 做主路径，自己的解析补它给不了的。**

ExifTool 13.64 放在 `tools/exiftool/`，35 MB，自带 Perl 运行时。用 `-stay_open` 常驻模式，一次启动、批量发命令。

实测数据：

| 方式 | 每文件耗时 |
|---|---|
| 每次开一个进程 | 200 ms |
| 常驻、一次一个文件 | 63 ms |
| 常驻、一次 300 个文件 | 3.7 ms |

两万个文件按 3.7 毫秒算，一分半。所以批量大小定 300。

**为什么不用自己的解析**：自己写的 Apple MakerNote 解析，在 ExifTool 写出来的标准结构上读不出编号。这说明它只对我自己造的简化结构有效，真实文件上未必可靠。ExifTool 是权威实现，以它为准。

**为什么还要保留自己的解析**：ExifTool 有三处给不了——

1. 单文件动图里内嵌视频的起始字节和时长
2. 视频的采样帧（缩略图和画面比对要用）
3. 少数视频的时长它读不出（退回 OpenCV）

所以流程是：ExifTool 批量读一遍 → 对单文件动图补算内嵌视频 → 对读不出时长的视频退回 OpenCV。

**已知限制**：ExifTool 对 Apple MakerNote 是只读的，写不进去。所以测试样本里的假 MakerNote 它读不到，这是样本问题不是实现问题。真实 iPhone 文件不存在这个问题。

---

## 五、界面性能硬约束

用户上一版软件的毛病，必须避免。

**不能弹黑框。** 黑框是启动了命令行子进程且没隐藏窗口。约束：除可选的 ffmpeg 外，全程不调子进程；ffmpeg 必须用 `CREATE_NO_WINDOW`。

**不能闪烁。** 闪烁是每次切换都重新解码原图或重建界面。约束：

- 缩略图预生成到本地缓存，切条目只读小图
- 解码在后台线程，主线程只负责绘制
- 列表用虚拟滚动，只渲染可见的十几行
- 图片渐入，不整屏重绘

**不能卡。** 长任务必须可暂停、可停止、可断点续。

**删重复副本走回收站（2026-11-21）。** 用户实测时第一反应是去回收站找文件，说明心理模型是「删除=进回收站」。改成用 `SHFileOperationW` + `FOF_ALLOWUNDO` 把副本送进 Windows 回收站，失败就报错、不动文件，不静默退回永久删除。路径超过 240 字符先试 `GetShortPathNameW`，因为 `SHFileOperationW` 不认 `\\?\` 前缀。设置里保留三种：回收站（默认）/ 暂存 / 永久删除；只有永久删除要求输确认词。测试用 `LPGALLERY_TRASH_MODE=unlink` 直接删临时文件，避免每跑一次测试就往真实回收站塞几十个文件。

**缩略图尺寸修正（2026-11-21）。** 缓存图本来就是 320px，但表格列宽写死 64px、行高 56px，而且 `DecorationRole` 的 QPixmap 不会自己按 `iconSize` 放大。现在列宽 150–200px、行高 110–150px，模型里按单元格尺寸缩放；实况页照片和视频各占一列缩略图，单文件动图的内嵌视频帧用独立缓存 key（`thumb_variant`），不会覆盖照片那张；双击任意一行用系统默认程序打开原文件，图片视频同一条路径。

---

## 六、模块划分

按依赖顺序，一个模块单独能测，最后拼起来。

```
1  app/version.py        版本与引擎版本号
2  app/paths.py          路径解析，缓存目录定位
3  app/config.py         配置读写，来源含硬盘类型
4  app/db.py             SQLite 表结构与查询
5  app/media/probe.py    读元数据：时间、设备、编号、内嵌视频
6  app/media/thumbs.py   生成缩略图，抽 HEIC 内嵌图
7  app/analysis/scanner.py  遍历文件，按硬盘模式调度，写缓存
8  app/analysis/dedupe.py   按大小分组 + 哈希分组
9  app/analysis/livepair.py 实况配对，五档置信度
10 app/analysis/classify.py 五分类
11 app/naming.py         模板渲染，降级规则
12 app/planner.py        搬动计划，冲突检测
13 app/executor.py       执行、日志、撤回
14 app/analysis/screens.py  手机屏幕分辨率表，判定截图
15 app/ai/ollama.py         Ollama HTTP 客户端
16 app/ai/vlm.py            视觉模型的提示词与判定映射
17 app/vision.py            视觉门面：Ollama 优先，连不上退内置算法
18 app/pipeline.py       编排层：决定回放 + 三步线性流程 + 暂停
19 app/cli.py            命令行入口
20 app/ui/               PyQt6 界面（模块首页 + 五模块 + 向导 + 设置）
21 build_portable.py     绿色目录构建与独立启动验证
```

命令行版本先跑通 1 到 19，界面最后接。编排层单独抽出，命令行和界面调同一条流水线，不会走偏。

`pipeline.py` 里的 `apply_decisions()` 是决定持久化的落点：按内容指纹（`sha256`）把老决定贴回重新扫描后的新行。缺哈希就补算，不退回 `size+mtime` 那种弱指纹。`set_label()` / `confirm_live()` 同时写 `labels`/`live_pairs` 和内容级 `decisions`。

---

## 七、性能预算

两万张照片、五百个视频的量级。

| 阶段 | 目标 |
|---|---|
| 遍历 + 读元数据 | 5 到 10 分钟 |
| 去重（比大小 + 算哈希） | 3 到 5 分钟 |
| 缩略图生成（后台，不阻塞） | 20 到 40 分钟，可在使用中继续 |
| 实况配对 | 1 到 3 分钟 |
| 分类 | 2 到 5 分钟 |

界面在任何一个阶段都必须可操作。

---

## 八、已知风险

> CUDA / ONNX / CLIP 相关的旧风险已随方案删除而失效，下面保留作历史记录；
> 当前风险以「最终方案」为准。

**当前风险：**

- 依赖本机 Ollama。服务没起或模型没装时，软件会明确提示，但无法离线自带模型。
- Gemma 的视觉编码器只有 150M，纯白底密集文字的聊天截图容易判错；截图主要靠分辨率表兜底，剩下的进待确认。
- 用户真实库 11,377 张照片里 0 张有相机 EXIF，所以「有设备就是拍摄文件」这条规则在当前库上 0 覆盖。
- 视频四分类已实现，但真实视频样本的准确率还没人工核对。
- 真实库尚未用 Gemma 全量跑过。

HEIC 解码已在真机上验证并修过：绿色目录不做 PyInstaller，libheif 的 DLL 随 site-packages 一起复制，没有漏。真正出问题的是两处 API 用法，见下。

CUDA 版打包后要在无 CUDA 环境的机器上验证能退回 CPU。

ffmpeg 打包后要验证路径解析正确（不能写绝对路径）。

**真实样本已验证（2026-11-21）。** 拿 284 个文件、161.8 MB 的真 iPhone 17 Pro HEIC/MOV 和 vivo 文件跑了一遍只读分析，前后全量 SHA-256 快照比对 0 差异。结论：

1. ExifTool 13.64 能读出真 HEIC 和 MOV 的 `ContentIdentifier`，照片与视频一致；vivo X200 Pro mini 的 JPG 也带同一类编号，统一存 `apple_id` 是对的。
2. 名字改成随机数字、时间被改成差 8 年，编号一致仍然直接判定。照片写本地时间 +08:00、视频写 UTC，正好差 8 小时；命名不做换算。
3. HEIC 缩略图修复前 0/8，修复后 8/8，内嵌小图 240×320，约 10–13 ms/张。两个 bug：Pillow 没注册 `pillow_heif` 插件；`info["thumbnails"]` 里是图片 ID，`get_thumbnail()` 要的是位置索引。
4. 未先去重时 1 组确信 + 6 组冲突（每组都有 `-1` 副本，一个编号对两份文件）；模拟把 52 个副本搬走后 7 组全部确信、0 冲突、0 未配对视频。线性顺序不能打乱。

复现：`.probe/real_sample_check.py`（只读全流程 + 快照）、`.probe/real_sample_recheck.py`（HEIC 复测 + 模拟去重）。报告在 `dist/真实样本验证报告.png`。

这批样本里没有安卓单文件动图（Motion Photo），单文件内嵌视频仍只在自造样本上测过。

**显卡加速未实机验证。** 本机只有显卡驱动，没有 CUDA Runtime 和 cuDNN 运行库。绿色目录里附了 `gpu_patch`（onnxruntime-gpu 1.32 的 provider DLL，178 MB），目标机器装了 CUDA 12 + cuDNN 9 后点「启用显卡版.bat」覆盖即可；代码会优先 CUDA、缺 DLL 退回 CPU。这条路径在本机只验证到「CPU 回退正确」，没验证到 GPU 真跑起来。

**真实桌面双击 exe 仍未实测。** 界面用 Qt 离屏渲染验证了六页布局和按钮接线；exe 的完整链路（exe → pythonw → 界面事件循环）已用 `QT_QPA_PLATFORM=offscreen` 验证通过，但没有在真实桌面会话里双击 exe 看过窗口。用户自己双击一次就能补上。

PyInstaller 的 onefile exe 偶尔被杀毒软件误报，换机首次运行时可能要放行一次。

---

## 九、验证方式

单元测试覆盖：哈希、命名模板、冲突检测、去重分组、配对打分。

端到端测试：造一批混合素材（各品牌实况、改名、跨目录、重复、截图、表情包、坏文件），跑完整流程，检查结果。

界面测试：Qt 离屏渲染 + 截图，人工看有没有错位。已验证可行：

```
QT_QPA_PLATFORM=offscreen 下 grab() 保存 PNG 成功
```

真实样本只读验证：跑之前和跑之后各做一次全量快照（路径 + 大小 + 纳秒 mtime + SHA-256），断言 0 差异才算「没动文件」。`.probe/real_sample_check.py` 就是这个模板，以后碰用户真实目录都要照这个来。

不能只靠眼睛，也不能只靠自动化。两边都要。


---

## 十、v11 界面层重构（2026-11-22）

用户确认用现代 Web 桌面交互替换旧版 PyQt6 主界面，后端全部保留：

- **本地服务**：`app/web_server.py`（Python 标准库 `ThreadingHTTPServer`，零新增第三方依赖），只绑定 `127.0.0.1:0` 随机端口；写接口强制校验随机 Token（`X-LP-Token` 或 `HttpOnly SameSite=Strict` Cookie）；缩略图走现有 `thumbs.ensure` 磁盘缓存 + ETag + 并发信号量限流；灯箱媒体支持 HEIC 实时转高清 JPEG 及视频 HTTP `Range` 206 拖拽播放。
- **后台任务**：`app/web_tasks.py` 统一收口主任务（互斥、可停）与渐进式 AI 任务（与搬动解耦、支持暂停/继续/停止、批号与 ETA）。
- **桌面外壳**：`app/desktop.py` 优先使用 `pywebview`（若安装），默认用系统自带 Edge/Chrome `--app=` 独立无地址栏窗口（独立 `browser_profile` + `--proxy-bypass-list=127.0.0.1;localhost` 防止被系统代理拦截），配合前端 2.5s 心跳与进程看门狗确保关窗后后台自动退出。原生文件夹选择框通过无黑框短进程调起 PyQt6 `QFileDialog`（兜底 PowerShell STA）。
- **向后兼容**：`app/ui/` 原封保留，`app/main.py` 默认走 v11 Web 桌面界面，传入 `--qt` 参数可随时切回旧版 PyQt6。
- **SQLite 多线程收口**：`Database` 新增 `close_thread()`（HTTP 工作线程 `finish()` 后立即释放）与全量 `close()`（关闭所有线程创建过的连接），避免 Windows 下退出或清理时 `.db` 文件锁残留。
