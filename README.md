# PotPlayer 实时翻译 & 多源字幕助手 (`potplayer-sub-bridge`)

面向 Windows PotPlayer 的一体方案：**原生 `.as` 扩展插件 + 本地桌面/托盘服务**。

> **跨电脑交接 / AI 助手完整技术文档**：请优先阅读根目录的 [PROJECT_CONTEXT.md](./PROJECT_CONTEXT.md)，其中包含全部架构、接口契约、实测踩坑记录、目标机部署清单及日文游戏翻译接入说明。

## 核心能力

### 方式 1：实时字幕翻译（默认 B 站 `Index-Translate`，兼容 OpenAI / 智谱 / DeepLX）
- **开箱即用（免 Key、国内直连）**：默认预配 B 站开源 [bilibili/Index-Translate](https://github.com/bilibili/Index-Translate) 官方公网接口 `https://index-translate.bilibili.com/v1`（`Index-Translate-9B`，实测英/日译中约 0.4～0.5 秒），无需翻墙、无需注册、无需额外启动 `deeplx.exe`。
- **一键切换多种模型/引擎**：
  - `Index-Translate-2B`（极速 ~360ms）/ `Index-Translate-9B`（推荐均衡）/ `Index-Translate-35B-A3B`（高质量）
  - 智谱 BigModel 免费模型 `glm-4-flash`、DeepSeek、本地 `llama.cpp` / `vLLM` / Ollama
  - DeepLX / `deeplx-local` 多节点并发竞速（备用，需要可用节点）
- **本地 SQLite 缓存**：已翻译字幕自动缓存，重复/回看毫秒级响应；同时向外暴露 `http://127.0.0.1:18960/translate`，也可复用到 LunaTranslator 等第三方工具。

### 方式 2：多源在线字幕搜索（可随时修改搜索词）
- **免 Key 直连**：
  - **迅雷字幕库**（中文字幕全、直链极速下载）
  - **SubtitleCat**（支持电影/剧集/番号，支持简体/繁体/英文/原文字幕）
- **填入免费 Key 即用**：
  - **伪射手 (Assrt)**、**SubDL**、**OpenSubtitles**（支持自动解压 ZIP 并智能转码为 UTF-8，避免中文乱码）
- **网页端联动**：
  - **javzimu.com**（站点接口启用人机验证码，不绕过验证）：提供「一键复制关键词并在浏览器打开」+「一键载入最近下载的字幕到 PotPlayer」
  - **SubHD**：支持搜索结果直达网页下载
- **双入口支持修改搜索词**：
  - 在 PotPlayer 内按 `Alt+D`（在线字幕搜索）直接编辑顶部搜索框；
  - 或在桌面端点击「读取 PotPlayer 片名」，自由修改关键词后搜索，双击即可下载并加载到当前播放的 PotPlayer。

### 方式 3：全局快捷键框选截屏翻译（适合日文游戏 / 生肉漫画 / 图片文字）
- **免 OCR 一步识图翻译**：调用 B 站 `Index-Translate-9B` 多模态视觉接口，直接识别并翻译图片/游戏画面中的外语文字（保留对话与选项结构），置顶暗色浮窗显示（可拖动、可复制）。
- **双全局快捷键**（后台托盘运行时随时可用）：
  - **`Alt+Q`**：冻帧框选屏幕任意区域并翻译；
  - **`Alt+W`**：**一键重翻上次框选区域**（玩日文游戏时只需用 `Alt+Q` 框一次对话框，后续每换一句台词直接按 `Alt+W` 即可原地刷新译文，无需反复画框）。

## 快速上手

1. **安装 Python 依赖**（目标电脑首次运行前执行一次）：
   ```powershell
   pip install -r requirements.txt
   ```
2. **启动本地桌面/托盘助手**：
   - 双击 `启动字幕助手.vbs`（无黑框后台托盘运行）或 `start.bat`。
   - 首次打开自动停在「实时翻译配置」页（已默认填好 B 站 `Index-Translate-9B`），点 **「测试翻译」** 通过后点 **「保存配置」**。
3. **安装 PotPlayer 原生插件**（首次需要管理员权限写入 `C:\Program Files\DAUM\PotPlayer`）：
   - 在桌面助手「字幕源密钥 & 插件安装」页点击「一键安装 / 更新 PotPlayer 原生插件」（或运行 `install_plugins.ps1`）。
   - **重启 PotPlayer**。
4. **在 PotPlayer 中启用**：
   - **实时翻译**：按 `F5` -> 扩展功能 -> 实时字幕翻译 -> 选择 `DeepLX 实时翻译 (本地助手)`（账户设置留空即可自动走本地助手配置的 `Index-Translate` 与缓存）。
   - **在线搜字幕**：按 `Alt+D` -> 勾选 `MultiSource 多源聚合`，可随时修改顶部搜索词搜索并一键下载加载。
