<div align="center">

# 归帧 · LivePair

**Windows 本机离线照片去重、实况配对与本地 AI 分类整理工具**

[![Release](https://img.shields.io/github/v/release/gogoushy-xc/LivePair?style=flat-square&color=111827)](https://github.com/gogoushy-xc/LivePair/releases/latest)
[![Platform](https://img.shields.io/badge/Platform-Windows%2010%2F11%20x64-0078D4?style=flat-square)](#下载与安装)
[![Stack](https://img.shields.io/badge/Built%20with-Python%20%C2%B7%20WebView2%20%C2%B7%20SQLite%20%C2%B7%20Ollama-24292F?style=flat-square)](#从源码构建)
[![License](https://img.shields.io/badge/License-MIT-16A34A?style=flat-square)](LICENSE)

[下载最新便携版](https://github.com/gogoushy-xc/LivePair/releases/latest) · [功能特性](#功能特性) · [界面预览](#界面预览) · [从源码构建](#从源码构建)

</div>

---

**归帧（LivePair）** 是一款全程在 Windows 本机运行的离线影像整理工具。面向多设备备份与长期积累的混合图库，提供**精确去重、实况照片配对、分级照片分类与视频分类**四大独立模块，所有图片与元数据均不上传云端，预览确认后再分批归档。

## 界面预览

<p align="center">
  <img src="docs/screenshots/overview-dashboard.png" alt="归帧 LivePair 影像档案总览" width="100%" />
</p>
<p align="center">
  <sub>影像档案总览：统一展示来源目录、归档目标及四个整理模块的实时进度</sub>
</p>

<p align="center">
  <img src="docs/screenshots/photos-workspace.png" alt="归帧 LivePair 照片分类工作台" width="100%" />
</p>
<p align="center">
  <sub>照片分类工作台：按拍摄文件、截图、表情包等类别分组审核，标注判定来源并支持批量调整</sub>
</p>

## 功能特性

### 分级照片分类（规则优先 + 本机视觉模型）
通过四级确定性流水线兼顾分类准确率与处理速度，未安装本地模型时前三层规则仍可独立运行：

| 层级 | 判定依据 | 归类结果 |
| :--- | :--- | :--- |
| **1. 硬件元数据** | 相机 EXIF（品牌/型号）或直拍命名规则 | 拍摄文件 |
| **2. 屏幕指纹** | 截图命名规范与常见手机/平板分辨率表 | 截图 |
| **3. 动图特征** | 无相机 EXIF 的小尺寸 GIF | 表情包 |
| **4. 本机视觉模型** | Ollama（默认 `qwen3.5:4b`，支持切换模型或兼容 Vision API） | 拍摄文件 / 截图 / 表情包 / 网图 / 自定义分类；低置信度转入「待确认」 |

### 实况照片配对与视频整理
- **双形态实况识别**：同时兼容 Apple / vivo 的「静态照片 + 短视频」双文件模式（结合 `ContentIdentifier`、抽帧感知哈希与跨时区容错）以及 Android 单文件内嵌动态照片（探测 XMP / 尾部 MP4），按可信度分级审核。
- **视频智能分类**：自动排除已配对的实况短片，通过多帧抽样结合本机视觉模型区分拍摄视频、录屏与普通短视频。

### 数据安全与防误删设计
- **严格字节去重**：仅清理文件大小与 SHA-256 哈希完全一致的副本，不做模糊相似图自动删除；清理默认移入系统回收站，永久删除需二次文本确认。
- **扫描与移动解耦**：分析与分类阶段不修改源目录文件；归档时仅处理已确认分类的条目，「待确认」与「未分析」文件保留在原位。
- **先预览、可撤回**：执行归档前生成目标目录树预览，并记录完整批次流水，支持按批次或单组一键撤回原位置。

## 下载与安装

1. 前往 [Releases 页面](https://github.com/gogoushy-xc/LivePair/releases/latest) 下载最新的 `LivePair-v*-win64-portable.zip`。
2. 解压至本地目录，双击运行入口程序即可使用（首次启动自动在本地创建独立数据库，零云端依赖）。
3. 如需启用第四层本地 AI 分类，安装 [Ollama](https://ollama.com/) 后拉取默认视觉模型：

```powershell
ollama pull qwen3.5:4b
```

> 系统要求：Windows 10 / 11 x64（自带 WebView2）。不安装 Ollama 时，精确去重、实况配对与前三层规则分类均可正常使用。

## 从源码构建

### 环境依赖
- Windows 10 / 11 x64、Python 3.12+
- 可选媒体工具：将 `exiftool` 与 `ffprobe` 加入系统 `PATH` 以获得完整的 HEIC、实况元数据与视频抽帧支持

### 本地运行与测试

```powershell
# 创建虚拟环境并安装依赖
python -m venv 01_项目源码\.venv
01_项目源码\.venv\Scripts\pip install -r 05_环境与依赖\Python依赖-最小.txt

# 启动桌面应用
01_项目源码\.venv\Scripts\python 01_项目源码\launcher.py

# 运行后端单元测试
01_项目源码\.venv\Scripts\python -m unittest discover -s 01_项目源码\tests
```

## 项目结构

```text
01_项目源码/
  app/
    analysis/         目录扫描、字节去重、双形态实况配对、分级照片与视频分类
    ai/               Ollama 与 OpenAI 兼容视觉接口适配
    media/            ExifTool / FFprobe / 缩略图与系统回收站调用
    server/           本地 HTTP API、后台任务队列与归档撤回流水
    web/              桌面端界面（总览、照片、实况、重复项、视频、设置）
  tests/              核心去重、实况配对与撤回单元测试
05_环境与依赖/        Python 最小依赖清单
docs/screenshots/     界面预览截图
```

## 开源协议

本项目基于 [MIT License](LICENSE) 开源。
