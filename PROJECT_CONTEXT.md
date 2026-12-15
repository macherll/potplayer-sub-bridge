# PotPlayer 实时翻译 & 多源字幕助手 — 完整项目说明与交接文档 (`PROJECT_CONTEXT.md`)

> 本文档面向**另一台 Windows 电脑上的用户和 AI 助手**。读完本文档即可掌握本项目的全部需求背景、代码架构、接口协议、已验证的踩坑记录、当前状态、目标机部署步骤以及日文游戏实时翻译接入方案。

---

## 1. 用户需求与设计决策

用户需要为 Windows **PotPlayer** 提供两套互补的字幕能力（并希望同一套翻译引擎还能复用于日文游戏）：

1. **方式 1：实时字幕翻译**
   - 最初规划使用 DeepLX / `ycvk/deeplx-local`，但实测公共 `api.deeplx.org` 链接超时/401，且 `deeplx-v0.2.4` 自带的 263 个旧公益节点全部失效导致程序退出。
   - **最新方案（已升级为默认开箱即用）**：默认采用 B 站开源的 **[bilibili/Index-Translate](https://github.com/bilibili/Index-Translate)** 官方公网 OpenAI 兼容接口（`https://index-translate.bilibili.com/v1`，默认模型 `Index-Translate-9B`）：**国内直连、免翻墙、免 API Key、实测英/日译中 0.36–0.73 秒**。
   - 同时保留 **智谱 `glm-4-flash` / DeepSeek / 本地 `llama.cpp` GGUF**（OpenAI 兼容）以及 **DeepLX 多节点并发竞速** 作为可随时切换的备用引擎，并内置 SQLite 本地翻译缓存。
2. **方式 2：按片名在线搜索字幕（支持修改搜索词）**
   - 聚合主流字幕源 + 用户特别指定的三个来源：**迅雷字幕库**、**subtitlecat.com**、**javzimu.com**，以及可选免费 Key 源（**伪射手 Assrt**、**SubDL**、**OpenSubtitles**）和 **SubHD**。
   - 既支持在 PotPlayer 原生在线搜索框（`Alt+D`）修改关键词搜索，也支持在桌面助手读取当前 PotPlayer 播放片名后自由修改关键词搜索并一键加载到 PotPlayer。
3. **确定的实现形态**
   - **PotPlayer 原生 `.as` 扩展插件 + 本地 Python 桌面/系统托盘服务**。

---

## 2. 目录结构与文件说明

当前项目目录：`potplayer-sub-bridge/`

```text
potplayer-sub-bridge/
├── app.py                              # 程序入口（支持 --headless 无界面服务模式与防多开检查）
├── gui.py                              # Tkinter/ttk 桌面管理界面（含 Index-Translate / 智谱 / DeepLX 一键预设）+ pystray 系统托盘
├── screen_translate.py                 # 全局热键(Alt+Q/Alt+W) + 高DPI多屏冻帧框选 + 置顶暗色截屏翻译浮窗
├── server.py                           # 本地异步 HTTP 服务（aiohttp.web，默认 127.0.0.1:18960）
├── translator.py                       # B站 Index-Translate(文本+多模态识图) / OpenAI 兼容 + DeepLX 竞速 + SQLite 缓存
├── providers.py                        # 多源字幕并发搜索、片名清洗、ZIP 自动解压、多编码转 UTF-8
├── potplayer_ctl.py                    # Win32 读取 PotPlayer 窗口标题、CLI 加载字幕、UAC 安装 .as 插件
├── config.py                           # 配置加载/合并/保存逻辑（默认 Index-Translate-9B；download_dir 为空时自动回退到当前用户 Downloads）
├── config.example.json                 # 配置模板（首次运行自动生成 config.json，切勿提交个人密钥）
├── requirements.txt                    # Python 第三方依赖（aiohttp, pillow, pystray）
├── 启动字幕助手.vbs                     # Windows 无黑框后台/托盘启动脚本（调用 pythonw.exe）
├── start.bat                           # 批处理启动脚本
├── install_plugins.ps1                 # 一键安装 .as 插件到 PotPlayer（自动处理 UAC 提权）
├── README.md                           # 简明使用说明
├── PROJECT_CONTEXT.md                  # 本文件（完整技术交接文档）
├── plugins/
    ├── SubtitleTranslate - DeepLX.as   # PotPlayer 原生实时翻译插件（UTF-8 BOM + CRLF，默认走本地助手 18960）
    └── SubtitleSearch - MultiSource.as # PotPlayer 原生在线搜字幕插件（UTF-8 BOM + CRLF）
```

> 注：首次运行翻译后会在根目录自动生成本地缓存库 `translation_cache.db`。

---

## 3. 核心架构与数据流

### 3.1 方式 1：实时字幕翻译链路

```text
PotPlayer 播放字幕
  └─> Extension\Subtitle\Translate\SubtitleTranslate - DeepLX.as（账户设置留空即可）
        └─> POST http://127.0.0.1:18960/api/translate  [本地助手 server.py]
              ├─ 命中 SQLite 缓存 (translation_cache.db) -> ~0.2 ms 直接返回
              └─ 未命中 -> 根据 config.json 中的 provider 分发：
                    ├─ (默认) openai -> POST https://index-translate.bilibili.com/v1/chat/completions
                    │                   (Model: Index-Translate-9B / 2B / 35B-A3B，免Key直连，带 enable_thinking:false & 429自动重试)
                    │                   (也可切换为智谱 glm-4-flash 或本地 llama.cpp/vLLM)
                    └─ (可选) deeplx -> 并发竞速 config.json 中的 deeplx_urls
```

- **PotPlayer 账户设置说明**：
  - 使用默认的 B 站 `Index-Translate` / 智谱等 OpenAI 兼容接口时，**PotPlayer 插件的「账户设置」保持留空即可**，插件会自动走本地助手（`127.0.0.1:18960`）并享受缓存与预设切换。
  - 若在 PotPlayer「账户设置」填写了 DeepLX URL，插件会同步给本地助手（也可在桌面助手切换回 OpenAI 引擎）。

### 3.2 方式 2：多源在线字幕搜索链路

支持**两个入口**，均支持任意修改搜索词：
1. **PotPlayer 原生入口（`Alt+D` 在线字幕搜索）**：
   - `SubtitleSearch - MultiSource.as` 读取 `MovieMetaData["title"]`（即用户在 PotPlayer 搜索框修改后的关键词），请求 `GET http://127.0.0.1:18960/api/subtitles/search?direct_only=1&q=...&filename=...`；
   - 用户双击某条结果时，`SubtitleDownload(id)` 请求 `GET http://127.0.0.1:18960/api/subtitles/download?id=...`，返回已解压并统一转为 UTF-8 的字幕文本，PotPlayer 直接加载。
2. **桌面/托盘助手入口（「在线搜字幕」页）**：
   - 点击「读取 PotPlayer 片名」：通过 Win32 `EnumWindows` 读取当前 PotPlayer 窗口标题，经 `clean_video_query()` 清洗（自动提取如 `SSIS-001`、`FC2-PPV-xxxxxxx` 或清理 `1080p/BluRay/x264-GROUP` 等噪声），填入可编辑输入框；
   - 点击「搜索字幕」并发请求所有勾选来源；
   - 双击结果或点「下载并加载到 PotPlayer」：保存到本地字幕目录并执行 `PotPlayerMini64.exe /current "<subtitle_path>"` 直接挂载到当前正在播放的视频（不重启播放）。

---

## 4. 本地 HTTP 服务 API 契约 (`http://127.0.0.1:18960`)

| 方法与路径 | 用途 | 请求/返回要点 |
|---|---|---|
| `GET /health` | 健康检查 | 返回 `{ok, configured, deeplx_urls, cache_count, cache_hits}` |
| `POST /api/translate` (别名 `/translate`) | 字幕/通用实时翻译 | 兼容 DeepLX 请求 `{text, source_lang, target_lang}`；返回 `{code: 200, data, text, cached, latency_ms, node}` |
| `POST /api/config/deeplx` | 插件账户设置同步 | 请求 `{url, token}`，更新 `config.json` 并刷新 GUI |
| `GET /api/subtitles/search` | 多源并发搜字幕 | Query: `q`, `filename`, `direct_only=0|1`, `sources=csv`；返回 `{query, items[], errors{}}` |
| `GET /api/subtitles/download` | 下载/解压/转码字幕 | Query: `id`（搜索结果中的短期内存 ID，有效期 30 分钟）；返回 `text/plain; charset=utf-8` 字幕正文 |

---

## 5. 关键技术细节与已验证的踩坑记录（重要）

1. **为什么服务端必须用 `aiohttp.web` 而不是 `http.server.ThreadingHTTPServer`？**
   - 实测在 Windows 上，标准库 `ThreadingHTTPServer` 配合 `HTTP/1.1` 返回较大字幕（如 87KB–231KB）时，服务端写完立即 close 会导致客户端读取剩余字节时卡死并触发 `TimeoutError`。
   - 改用 `aiohttp.web` + `asyncio.to_thread` 后，231KB 响应仅 **13.7 ms** 稳定完成。**不要退回标准库 `http.server`。**
2. **PotPlayer `.as` 插件编码必须是 UTF-8 with BOM + CRLF**
   - 官方内置 `.as` 插件文件头为 `\xef\xbb\xbf`（UTF-8 BOM）。中文 Windows（CP936）下缺少 BOM 会导致插件中文名乱码，修改 `.as` 后请务必保持 `utf-8-sig` + `\r\n`。
3. **B 站 `Index-Translate` 实测细节与防呆处理**
   - 公网地址：`https://index-translate.bilibili.com/v1/chat/completions`（国内直连免 Key，需带非默认 `User-Agent`，官方建议 `Index-Translate-Client/1.0`）。
   - 实测 2026-12-03 延迟：`Index-Translate-2B` **366 ms**、`Index-Translate-9B` **472–499 ms**、`Index-Translate-35B-A3B` **733 ms**。
   - `translator.py` 已自动为 `Index-Translate` 附加 `User-Agent: Index-Translate-Client/1.0`、`chat_template_kwargs: {"enable_thinking": false}`、`<think>` 标签正则清理以及 HTTP `429`/`503` 自动重试。
   - 若未来公网接口变动或需要完全离线运行，可使用 `llama.cpp` 启动量化版 GGUF（如 `llama-server -hf IndexTeam/Index-Translate-2B-GGUF:Q4_K_M --port 8000`），再将 Base URL 改为 `http://127.0.0.1:8000/v1` 即可无缝切换。
4. **为什么弃用 `deeplx-local` 作为默认方案**
   - 实测 `deeplx-v0.2.4-windows-amd64\deeplx.exe` 启动约 16 秒后打印 `available urls count: 0 / available urls is empty` 并直接退出，未开启 62155 端口（压缩包内 263 个旧公共节点已失效）。
   - 另实测公共 `api.deeplx.org` 链接分别 `401` / 超时，微软 Edge 免 Key 旧接口返回 `404`，Google 翻译国内直连超时。
5. **各字幕源的真实状态与合规边界**
   - **迅雷字幕库** (`https://api-shoulei-ssl.xunlei.com/oracle/subtitle?name=...`)：免 Key 直连，实测可用。
   - **SubtitleCat** (`https://www.subtitlecat.com/index.php?search=...`)：免 Key 直连，支持电影/剧集/番号，并发抓取详情页提取 `zh-CN`/`zh-TW`/`en`/`-orig.srt`。
   - **javzimu.com**：`/api/search` 返回 `HTTP 403 captcha_required:true`。**严禁编写绕过或自动识别验证码的代码**。当前合规交互为：一键复制关键词并在浏览器打开 -> 用户手动验证下载 -> 点击「一键载入最近下载的字幕到 PotPlayer」。
   - **SubHD**：列表抓取 + 浏览器打开下载页。
   - **伪射手 (Assrt)** / **SubDL** / **OpenSubtitles**：在桌面助手第 3 页填入免费 Key 即生效。

---

## 6. 在目标 Windows 电脑上的部署与验证步骤

### 第一步：准备运行环境
1. 确认已安装 Python 3.10+（推荐 3.12）：`python --version`
2. 在项目目录安装 3 个依赖：
   ```powershell
   pip install -r requirements.txt
   ```

### 第二步：启动字幕助手并验证翻译
1. 双击 `启动字幕助手.vbs`（无黑框，最小化到右下角系统托盘），或命令行运行 `python app.py`。
2. 首次打开自动进入「实时翻译配置」页，已默认选中 **B 站 `Index-Translate-9B`**（免 Key）。
3. 点击 **「测试翻译」**，看到 0.5 秒左右返回中文译文后，点击 **「保存配置」**。

### 第三步：安装 PotPlayer 原生插件并启用
1. 在桌面助手第 3 页「字幕源密钥 & 插件安装」确认目标电脑的 **PotPlayer 安装目录**（若为便携版请点浏览指定），点击 **「一键安装 / 更新 PotPlayer 原生插件」**（或运行 `install_plugins.ps1`），在 UAC 弹窗点“是”。
2. **完全退出并重启 PotPlayer**：
   - **开启方式 1（实时翻译）**：按 `F5` -> `扩展功能` -> `实时字幕翻译` -> 选择 **`DeepLX 实时翻译 (本地助手)`**（账户设置留空即可）。
   - **开启方式 2（在线搜字幕）**：按 `Alt+D` -> 勾选 **`MultiSource 多源聚合`**，顶部搜索框可直接修改片名/番号并重新搜索下载。
3. **无字幕生肉视频**：先用方式 2 搜外文原文字幕加载后再开方式 1；或在 PotPlayer 中 `右键 -> 字幕 -> 从音频生成字幕`（内置 Faster-Whisper），识别出的外文字幕会自动实时翻译。

---

## 7. 扩展玩法：用 `Index-Translate` 翻译日文游戏（已内置截屏翻译）

`Index-Translate` 同时具备**高速文本翻译**和**原生视觉多模态图文翻译（免外部 OCR）**能力，支持两种玩法：

### 7.1 已内置：快捷键框选截屏翻译（无需额外软件，适合菜单/RPG/漫画/偶尔翻对话）
- 助手启动后（即使最小化在右下角托盘）自动注册全局热键（可在 `config.json` 修改 `screenshot_hotkey` / `screenshot_repeat_hotkey` / `screenshot_model`）：
  - **`Alt+Q`**：全屏冻帧拖拽框选游戏区域，调用 `Index-Translate-9B` 多模态接口一步识图翻译，在选区附近弹出置顶暗色浮窗（可拖动、一键复制、ESC 隐藏）。
  - **`Alt+W`**：**一键重翻上次框选区域**（玩日文游戏时只需用 `Alt+Q` 框一次对话框，后续新对话直接按 `Alt+W` 原地刷新；若浮窗遮挡了上次区域会自动短暂隐藏截完再恢复）。
- 注意：全屏独占（Exclusive Fullscreen）游戏可能拦截系统浮窗，建议将游戏设为**无边框窗口化（Borderless Window）**或窗口模式。

### 7.2 进阶全自动：搭配开源软件 **LunaTranslator**（适合大量文字的 Galgame / 剧情 RPG）
1. **Hook / OCR 文本实时翻译（最流畅，延迟 ~0.3s）**：
   - 在 LunaTranslator「翻译设置 -> 大模型 / OpenAI 兼容接口」中填入：
     - 接口地址：`https://index-translate.bilibili.com/v1`
     - 模型名：`Index-Translate-9B`（或极限速度用 `Index-Translate-2B`）
     - API Key：随便填占位符如 `index`
   - 或在 LunaTranslator 选 **DeepLX** 翻译源，地址填本助手的 `http://127.0.0.1:18960/translate`，即可与 PotPlayer 共享本地 SQLite 翻译缓存（重复台词/菜单 0.2ms 秒出）。
2. **VLM 视觉多模态截图翻译**：
   - 在 LunaTranslator 的 VLM 截图翻译中填入 `https://index-translate.bilibili.com/v1` + `Index-Translate-9B`（或 `35B-A3B`）。

---

## 8. 推荐给目标机 AI 的后续可选增强项

1. **PyInstaller 免 Python 打包**：打包为单目录或单文件 `PotPlayer字幕助手.exe`，无需在目标机装 Python。
2. **全局快捷键呼出搜字幕窗口**：例如 `Ctrl+Alt+S` 一键呼出桌面助手并自动读取当前 PotPlayer 片名。
3. **开机自启动选项**：在桌面助手设置页提供一键写入/移除 Windows 启动项。
