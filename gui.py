import os
import threading
import tkinter as tk
import urllib.parse
import webbrowser
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Any, Dict, List, Optional

from PIL import Image, ImageDraw
from config import ConfigManager
from potplayer_ctl import (
    build_video_matched_subtitle_path,
    find_latest_downloaded_subtitle,
    get_current_playing_query,
    get_potplayer_dpl_video_path,
    install_potplayer_plugins,
    is_potplayer_running,
    load_subtitle_in_potplayer,
    stop_livestream_server,
)
from providers import SubtitleAggregator, clean_video_query
from screen_translate import ScreenTranslatorController, enable_dpi_awareness
from server import BridgeHTTPServer
from subtitle_tools import (
    find_current_video_subtitle,
    pick_best_chinese_subtitle,
    translate_local_subtitle_file,
    translate_subtitle_to_bilingual_ass,
)
from translator import TranslatorService
from video_search import QuickVideoSearchPopup

try:
    import pystray
except Exception:
    pystray = None


def _create_tray_image() -> Image.Image:
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle((4, 4, 60, 60), radius=14, fill=(37, 99, 235, 255))
    # Draw clean subtitle bars
    draw.rounded_rectangle((14, 18, 50, 26), radius=4, fill=(255, 255, 255, 255))
    draw.rounded_rectangle((14, 32, 42, 40), radius=4, fill=(191, 219, 254, 255))
    draw.rounded_rectangle((14, 45, 34, 51), radius=3, fill=(147, 197, 253, 255))
    return img


class PotPlayerSubApp:
    def __init__(self, start_hidden: bool = False) -> None:
        enable_dpi_awareness()
        self.config_mgr = ConfigManager()
        self.translator = TranslatorService(self.config_mgr)
        self.aggregator = SubtitleAggregator(self.config_mgr)
        self.server = BridgeHTTPServer(
            self.config_mgr,
            self.translator,
            self.aggregator,
            on_config_updated=self._on_external_config_update,
            on_notify=self._notify,
        )

        self.root = tk.Tk()
        if start_hidden and pystray is not None:
            self.root.withdraw()
        self.root.title("PotPlayer 实时翻译 & 多源字幕助手")
        self.root.geometry("980x680")
        self.root.minsize(880, 600)
        self._setup_style()

        self.tray_icon: Optional[Any] = None
        self._quitting = False
        self._search_results: Dict[str, Dict[str, Any]] = {}
        self._auto_searching = False
        self._pretranslating = False
        self._pretranslate_cancel: Optional[threading.Event] = None
        self._potplayer_ever_seen = is_potplayer_running()
        self.screen_translator = ScreenTranslatorController(
            root=self.root,
            translator=self.translator,
            on_status=self._set_status,
        )
        self.quick_search_hotkey = str(
            self.config_mgr.data.get("library", {}).get("quick_search_hotkey", "Ctrl+Alt+F") or "Ctrl+Alt+F"
        )
        self.video_search = QuickVideoSearchPopup(
            root=self.root,
            config_mgr=self.config_mgr,
            on_status=self._set_status,
            hotkey_label=self.quick_search_hotkey,
        )

        self._build_ui()
        self._load_config_into_ui()

        ok, info = self.server.start()
        self.auto_mount_hotkey = "Ctrl+Alt+D"
        hk_res = self.screen_translator.start_hotkeys(
            extra_hotkeys={
                self.auto_mount_hotkey: lambda: self._one_click_auto_mount(from_tray=True),
                self.quick_search_hotkey: self.video_search.toggle,
            }
        )
        hk_ok = [k for k, v in hk_res.items() if v]
        hk_hint = f" | 热键: {' / '.join(hk_ok)}" if hk_ok else " | 热键被占用，可用界面或托盘触发"

        if ok:
            self._set_status(f"本地服务已启动：{info}{hk_hint}")
        else:
            self._set_status(f"本地服务启动失败：{info}{hk_hint}")

        # First-run experience: guide user straight to translation configuration
        if not self.config_mgr.data.get("configured", False):
            self.notebook.select(self.tab_translate)
            self._set_status(f"首次使用：已默认预配 B站 Index-Translate-9B（免Key直连），点击“测试翻译”并保存即可{hk_hint}")
        else:
            self.notebook.select(self.tab_search)
            self.root.after(300, self._try_prefill_potplayer_title)

        self.root.protocol("WM_DELETE_WINDOW", self._on_close_window)
        self._start_tray()
        self.root.after(4000, self._poll_potplayer_auto_exit)

    def _setup_style(self) -> None:
        style = ttk.Style(self.root)
        try:
            style.theme_use("vista")
        except Exception:
            pass
        default_font = ("Microsoft YaHei UI", 9)
        self.root.option_add("*Font", default_font)
        style.configure("TButton", padding=(10, 5))
        style.configure("Primary.TButton", padding=(12, 6))
        style.configure("Treeview", rowheight=26)
        style.configure("Header.TLabel", font=("Microsoft YaHei UI", 11, "bold"))
        style.configure("Muted.TLabel", foreground="#555555")

    def _build_ui(self) -> None:
        top = ttk.Frame(self.root, padding=(12, 8, 12, 4))
        top.pack(fill=tk.X)
        ttk.Label(top, text="PotPlayer 实时翻译 & 多源字幕助手", style="Header.TLabel").pack(side=tk.LEFT)

        ttk.Button(
            top,
            text=f"本地片库秒搜 ({self.quick_search_hotkey})",
            command=self.video_search.show,
        ).pack(side=tk.RIGHT, padx=(8, 0))
        ttk.Button(
            top,
            text=f"截屏翻译 ({self.screen_translator.select_hotkey})",
            style="Primary.TButton",
            command=self.screen_translator.start_region_select,
        ).pack(side=tk.RIGHT, padx=(8, 0))
        ttk.Button(
            top,
            text=f"重翻上次区域 ({self.screen_translator.repeat_hotkey})",
            command=self.screen_translator.repeat_last_region,
        ).pack(side=tk.RIGHT, padx=(8, 0))

        self.srv_badge = ttk.Label(
            top,
            text=f"本地服务: {self.server.base_url}",
            style="Muted.TLabel",
        )
        self.srv_badge.pack(side=tk.RIGHT)

        self.notebook = ttk.Notebook(self.root)
        self.notebook.pack(fill=tk.BOTH, expand=True, padx=10, pady=(4, 6))

        self.tab_search = ttk.Frame(self.notebook, padding=10)
        self.tab_translate = ttk.Frame(self.notebook, padding=10)
        self.tab_settings = ttk.Frame(self.notebook, padding=10)

        self.notebook.add(self.tab_search, text="  在线搜字幕 (方式2)  ")
        self.notebook.add(self.tab_translate, text="  实时翻译配置 (方式1)  ")
        self.notebook.add(self.tab_settings, text="  字幕源密钥 & 插件安装  ")

        self._build_search_tab()
        self._build_translate_tab()
        self._build_settings_tab()

        # Bottom status bar
        bar = ttk.Frame(self.root, padding=(12, 4, 12, 8))
        bar.pack(fill=tk.X)
        self.status_var = tk.StringVar(value="就绪")
        ttk.Label(bar, textvariable=self.status_var, style="Muted.TLabel").pack(side=tk.LEFT, fill=tk.X, expand=True)
        self.progress_bar = ttk.Progressbar(bar, mode="determinate", length=180, maximum=100)
        self.progress_bar.pack(side=tk.RIGHT, padx=(8, 0))
        self.progress_bar.pack_forget()

    # ------------------------------------------------------------------
    # Tab 1: Online Subtitle Search
    # ------------------------------------------------------------------
    def _build_search_tab(self) -> None:
        row1 = ttk.Frame(self.tab_search)
        row1.pack(fill=tk.X, pady=(0, 6))

        ttk.Label(row1, text="搜索关键词（可随时修改）：").pack(side=tk.LEFT)
        self.query_var = tk.StringVar()
        self.query_entry = ttk.Entry(row1, textvariable=self.query_var)
        self.query_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(4, 6))
        self.query_entry.bind("<Return>", lambda _e: self._start_search())

        ttk.Button(row1, text="读取 PotPlayer 片名", command=self._read_potplayer_title).pack(side=tk.LEFT, padx=(0, 6))
        self.btn_search = ttk.Button(row1, text="搜索字幕", style="Primary.TButton", command=self._start_search)
        self.btn_search.pack(side=tk.LEFT, padx=(0, 6))
        self.btn_auto_mount = ttk.Button(
            row1,
            text="⚡ 一键盲搜挂载中文",
            command=lambda: self._one_click_auto_mount(from_tray=False),
        )
        self.btn_auto_mount.pack(side=tk.LEFT)

        # Source checkboxes
        row2 = ttk.Frame(self.tab_search)
        row2.pack(fill=tk.X, pady=(0, 6))
        ttk.Label(row2, text="聚合搜索源：").pack(side=tk.LEFT)
        self.source_vars: Dict[str, tk.BooleanVar] = {}
        source_defs = [
            ("xunlei", "迅雷字幕库(免Key)"),
            ("subtitlecat", "SubtitleCat(免Key)"),
            ("assrt", "伪射手(需Token)"),
            ("subdl", "SubDL(需Key)"),
            ("opensubtitles", "OpenSubtitles(需Key)"),
            ("subhd", "SubHD(网页)"),
        ]
        for key, label in source_defs:
            v = tk.BooleanVar(value=True)
            self.source_vars[key] = v
            ttk.Checkbutton(row2, text=label, variable=v).pack(side=tk.LEFT, padx=(0, 8))

        # Quick browser links & manual import (for CAPTCHA sites like javzimu.com)
        row3 = ttk.Frame(self.tab_search)
        row3.pack(fill=tk.X, pady=(0, 8))
        ttk.Label(row3, text="网页快捷直达：").pack(side=tk.LEFT)
        ttk.Button(
            row3,
            text="打开 javzimu.com（复制关键词）",
            command=self._open_javzimu,
        ).pack(side=tk.LEFT, padx=(4, 6))
        ttk.Button(
            row3,
            text="打开 SubtitleCat 网页",
            command=self._open_subtitlecat_web,
        ).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(
            row3,
            text="打开 SubHD 网页",
            command=self._open_subhd_web,
        ).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(
            row3,
            text="一键载入最近下载的字幕到 PotPlayer",
            command=self._load_latest_download,
        ).pack(side=tk.RIGHT)

        # Results table
        table_frame = ttk.Frame(self.tab_search)
        table_frame.pack(fill=tk.BOTH, expand=True)

        cols = ("source", "title", "lang", "fmt", "mode")
        self.tree = ttk.Treeview(table_frame, columns=cols, show="headings", selectmode="browse")
        self.tree.heading("source", text="来源")
        self.tree.heading("title", text="字幕名称")
        self.tree.heading("lang", text="语言")
        self.tree.heading("fmt", text="格式")
        self.tree.heading("mode", text="下载方式")

        self.tree.column("source", width=110, anchor=tk.W)
        self.tree.column("title", width=460, anchor=tk.W)
        self.tree.column("lang", width=110, anchor=tk.CENTER)
        self.tree.column("fmt", width=65, anchor=tk.CENTER)
        self.tree.column("mode", width=95, anchor=tk.CENTER)

        ysb = ttk.Scrollbar(table_frame, orient=tk.VERTICAL, command=self.tree.yview)
        self.tree.configure(yscrollcommand=ysb.set)
        self.tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        ysb.pack(side=tk.RIGHT, fill=tk.Y)
        self.tree.bind("<Double-1>", lambda _e: self._download_selected(load_to_potplayer=True))

        # Action bar
        actions = ttk.Frame(self.tab_search)
        actions.pack(fill=tk.X, pady=(8, 0))
        ttk.Button(
            actions,
            text="下载并加载到 PotPlayer",
            style="Primary.TButton",
            command=lambda: self._download_selected(load_to_potplayer=True),
        ).pack(side=tk.LEFT, padx=(0, 8))
        self.btn_pretranslate = ttk.Button(
            actions,
            text="🌐 整轨预翻译为双语 (.ass)",
            command=lambda: self._start_pretranslate_bilingual(from_tray=False),
        )
        self.btn_pretranslate.pack(side=tk.LEFT, padx=(0, 8))
        ttk.Button(
            actions,
            text="仅下载保存",
            command=lambda: self._download_selected(load_to_potplayer=False),
        ).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Button(
            actions,
            text="在浏览器打开详情页",
            command=self._open_selected_page,
        ).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Button(
            actions,
            text="打开字幕保存目录",
            command=self._open_download_dir,
        ).pack(side=tk.RIGHT)

    # ------------------------------------------------------------------
    # Tab 2: Real-Time Translation Configuration (Index-Translate / OpenAI / DeepLX)
    # ------------------------------------------------------------------
    def _build_translate_tab(self) -> None:
        tip = ttk.Label(
            self.tab_translate,
            text=(
                "默认已预配 B 站开源 Index-Translate 公网接口（国内直连、免 API Key、~0.4 秒响应），开箱即用；"
                "也支持切换智谱 GLM-4-Flash / DeepSeek / 本地 Ollama/llama.cpp 或 DeepLX 多节点并发竞速。开启缓存后回看毫秒级响应。"
            ),
            style="Muted.TLabel",
            wraplength=880,
            justify=tk.LEFT,
        )
        tip.pack(fill=tk.X, pady=(0, 8))

        # Provider selector
        prov_row = ttk.Frame(self.tab_translate)
        prov_row.pack(fill=tk.X, pady=(0, 8))
        ttk.Label(prov_row, text="翻译引擎：").pack(side=tk.LEFT)
        self.provider_var = tk.StringVar(value="openai")
        ttk.Radiobutton(
            prov_row,
            text="B站 Index-Translate / OpenAI 兼容接口（推荐，国内直连免Key）",
            variable=self.provider_var,
            value="openai",
        ).pack(side=tk.LEFT, padx=(6, 16))
        ttk.Radiobutton(
            prov_row,
            text="DeepLX / deeplx-local（多节点竞速）",
            variable=self.provider_var,
            value="deeplx",
        ).pack(side=tk.LEFT)

        # OpenAI / Index-Translate primary frame
        oai_frame = ttk.LabelFrame(
            self.tab_translate,
            text="B站 Index-Translate / OpenAI 兼容接口配置（推荐，也支持本地 llama.cpp / vLLM）",
            padding=10,
        )
        oai_frame.pack(fill=tk.X, pady=(0, 8))

        oai_preset_row = ttk.Frame(oai_frame)
        oai_preset_row.pack(fill=tk.X, pady=(0, 6))
        ttk.Label(oai_preset_row, text="一键预设：").pack(side=tk.LEFT)
        ttk.Button(
            oai_preset_row,
            text="B站 Index-9B (免Key推荐)",
            command=lambda: self._set_openai_preset("https://index-translate.bilibili.com/v1", "Index-Translate-9B", clear_key=True),
        ).pack(side=tk.LEFT, padx=(4, 6))
        ttk.Button(
            oai_preset_row,
            text="B站 Index-2B (极速)",
            command=lambda: self._set_openai_preset("https://index-translate.bilibili.com/v1", "Index-Translate-2B", clear_key=True),
        ).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(
            oai_preset_row,
            text="B站 Index-35B (高质量)",
            command=lambda: self._set_openai_preset("https://index-translate.bilibili.com/v1", "Index-Translate-35B-A3B", clear_key=True),
        ).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(
            oai_preset_row,
            text="智谱 GLM-4-Flash (免费需Key)",
            command=lambda: self._set_openai_preset("https://open.bigmodel.cn/api/paas/v4", "glm-4-flash", clear_key=False),
        ).pack(side=tk.LEFT)

        g1 = ttk.Frame(oai_frame)
        g1.pack(fill=tk.X, pady=(0, 4))
        ttk.Label(g1, text="Base URL：", width=10).pack(side=tk.LEFT)
        self.oai_url_var = tk.StringVar()
        ttk.Entry(g1, textvariable=self.oai_url_var).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 12))
        ttk.Label(g1, text="Model：").pack(side=tk.LEFT)
        self.oai_model_var = tk.StringVar()
        ttk.Entry(g1, textvariable=self.oai_model_var, width=24).pack(side=tk.LEFT)

        g2 = ttk.Frame(oai_frame)
        g2.pack(fill=tk.X)
        ttk.Label(g2, text="API Key：", width=10).pack(side=tk.LEFT)
        self.oai_key_var = tk.StringVar()
        ttk.Entry(g2, textvariable=self.oai_key_var, show="*").pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 8))
        ttk.Label(g2, text="（B站 Index-Translate 与本地服务留空即可）", style="Muted.TLabel").pack(side=tk.LEFT)

        # DeepLX frame
        dlx_frame = ttk.LabelFrame(self.tab_translate, text="DeepLX 接口配置（仅在上方选择 DeepLX 引擎时使用，可填多行竞速）", padding=10)
        dlx_frame.pack(fill=tk.X, pady=(0, 8))

        preset_row = ttk.Frame(dlx_frame)
        preset_row.pack(fill=tk.X, pady=(0, 6))
        ttk.Label(preset_row, text="快捷预设：").pack(side=tk.LEFT)
        ttk.Button(
            preset_row,
            text="填入 deeplx-local (127.0.0.1:62155)",
            command=lambda: self._set_deeplx_preset("http://127.0.0.1:62155/translate"),
        ).pack(side=tk.LEFT, padx=(4, 6))
        ttk.Button(
            preset_row,
            text="填入本地 DeepLX (127.0.0.1:1188)",
            command=lambda: self._set_deeplx_preset("http://127.0.0.1:1188/translate"),
        ).pack(side=tk.LEFT)

        self.deeplx_urls_text = tk.Text(dlx_frame, height=3, font=("Consolas", 10))
        self.deeplx_urls_text.pack(fill=tk.X, pady=(0, 6))

        opt_row = ttk.Frame(dlx_frame)
        opt_row.pack(fill=tk.X)
        ttk.Label(opt_row, text="DeepLX Token（可选）：").pack(side=tk.LEFT)
        self.deeplx_token_var = tk.StringVar()
        ttk.Entry(opt_row, textvariable=self.deeplx_token_var, width=26, show="*").pack(side=tk.LEFT, padx=(4, 16))

        ttk.Label(opt_row, text="超时(秒)：").pack(side=tk.LEFT)
        self.timeout_var = tk.StringVar(value="12.0")
        ttk.Entry(opt_row, textvariable=self.timeout_var, width=6).pack(side=tk.LEFT, padx=(4, 16))

        self.cache_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(opt_row, text="开启本地翻译缓存", variable=self.cache_var).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Button(opt_row, text="清空缓存", command=self._clear_cache).pack(side=tk.RIGHT)

        # Test & Save section
        test_frame = ttk.LabelFrame(self.tab_translate, text="连通性与速度测试", padding=10)
        test_frame.pack(fill=tk.BOTH, expand=True)

        trow = ttk.Frame(test_frame)
        trow.pack(fill=tk.X, pady=(0, 6))
        ttk.Label(trow, text="测试文本：").pack(side=tk.LEFT)
        self.test_input_var = tk.StringVar(value="Hello! Real-time subtitle translation is working great.")
        ttk.Entry(trow, textvariable=self.test_input_var).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(4, 8))
        ttk.Button(trow, text="测试翻译", command=self._test_translate).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(trow, text="保存配置", style="Primary.TButton", command=self._save_all_config).pack(side=tk.LEFT)

        self.test_result_var = tk.StringVar(value="点击“测试翻译”验证当前翻译接口延迟与返回结果。")
        ttk.Label(test_frame, textvariable=self.test_result_var, wraplength=860, justify=tk.LEFT).pack(
            fill=tk.X, pady=(4, 0)
        )

    # ------------------------------------------------------------------
    # Tab 3: Subtitle Keys & PotPlayer Plugin Management
    # ------------------------------------------------------------------
    def _build_settings_tab(self) -> None:
        keys_frame = ttk.LabelFrame(self.tab_settings, text="可选字幕源 API 密钥（迅雷 & SubtitleCat 无需任何密钥）", padding=10)
        keys_frame.pack(fill=tk.X, pady=(0, 10))

        self.assrt_token_var = tk.StringVar()
        self.subdl_key_var = tk.StringVar()
        self.os_key_var = tk.StringVar()

        rows = [
            ("伪射手 (Assrt) Token：", self.assrt_token_var, "https://assrt.net/user/register.xml"),
            ("SubDL API Key：", self.subdl_key_var, "https://subdl.com/panel/api"),
            ("OpenSubtitles API Key：", self.os_key_var, "https://www.opensubtitles.com/en/consumers"),
        ]
        for label, var, help_url in rows:
            r = ttk.Frame(keys_frame)
            r.pack(fill=tk.X, pady=3)
            ttk.Label(r, text=label, width=22).pack(side=tk.LEFT)
            ttk.Entry(r, textvariable=var).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 8))
            ttk.Button(r, text="获取免费Key", command=lambda u=help_url: webbrowser.open(u)).pack(side=tk.LEFT)

        path_frame = ttk.LabelFrame(self.tab_settings, text="PotPlayer 路径与原生插件安装", padding=10)
        path_frame.pack(fill=tk.X, pady=(0, 10))

        p1 = ttk.Frame(path_frame)
        p1.pack(fill=tk.X, pady=3)
        ttk.Label(p1, text="PotPlayer 安装目录：", width=20).pack(side=tk.LEFT)
        self.pot_dir_var = tk.StringVar()
        ttk.Entry(p1, textvariable=self.pot_dir_var).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 6))
        ttk.Button(p1, text="浏览...", command=lambda: self._browse_dir(self.pot_dir_var)).pack(side=tk.LEFT)

        p2 = ttk.Frame(path_frame)
        p2.pack(fill=tk.X, pady=3)
        ttk.Label(p2, text="字幕下载保存目录：", width=20).pack(side=tk.LEFT)
        self.dl_dir_var = tk.StringVar()
        ttk.Entry(p2, textvariable=self.dl_dir_var).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 6))
        ttk.Button(p2, text="浏览...", command=lambda: self._browse_dir(self.dl_dir_var)).pack(side=tk.LEFT)

        btn_row = ttk.Frame(path_frame)
        btn_row.pack(fill=tk.X, pady=(8, 0))
        ttk.Button(
            btn_row,
            text="一键安装 / 更新 PotPlayer 原生插件",
            style="Primary.TButton",
            command=self._install_plugins,
        ).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Button(btn_row, text="保存全部设置", command=self._save_all_config).pack(side=tk.LEFT)

        guide = ttk.LabelFrame(self.tab_settings, text="PotPlayer 内使用方法", padding=10)
        guide.pack(fill=tk.BOTH, expand=True)
        guide_text = (
            "1. 实时翻译（方式1）：\n"
            "   PotPlayer 按 F5 打开选项 -> 扩展功能 -> 实时字幕翻译 -> 选择「DeepLX 实时翻译 (本地助手)」；\n"
            "   首次点击「账户设置」可填入 DeepLX 地址（也可直接留空，自动使用本助手中配置的地址和缓存）。\n\n"
            "2. 在线搜字幕（方式2）：\n"
            "   • 在 PotPlayer 中按 Alt+D（字幕 -> 在线字幕搜索 -> 下载字幕），选择「MultiSource 多源聚合」，\n"
            "     顶部搜索框可直接修改片名/番号并重新搜索下载；\n"
            "   • 或直接在本助手「在线搜字幕」标签页点击“读取 PotPlayer 片名”、自由修改搜索词，双击即可加载到 PotPlayer；\n"
            "   • javzimu.com 因网页端有人机验证码，点击本助手“打开 javzimu.com”手动下载后，点“一键载入最近下载的字幕”即可。"
        )
        ttk.Label(guide, text=guide_text, justify=tk.LEFT, wraplength=880).pack(anchor=tk.W)

    # ------------------------------------------------------------------
    # Config sync & helpers
    # ------------------------------------------------------------------
    def _load_config_into_ui(self) -> None:
        cfg = self.config_mgr.data
        tcfg = cfg.get("translate", {})
        scfg = cfg.get("search", {})

        self.provider_var.set(str(tcfg.get("provider", "openai")))
        self.deeplx_urls_text.delete("1.0", tk.END)
        self.deeplx_urls_text.insert("1.0", "\n".join(tcfg.get("deeplx_urls", [])))
        self.deeplx_token_var.set(str(tcfg.get("deeplx_token", "")))
        self.timeout_var.set(str(tcfg.get("timeout", 12.0)))
        self.cache_var.set(bool(tcfg.get("cache_enabled", True)))

        self.oai_url_var.set(str(tcfg.get("openai_base_url", "https://index-translate.bilibili.com/v1")))
        self.oai_key_var.set(str(tcfg.get("openai_api_key", "")))
        self.oai_model_var.set(str(tcfg.get("openai_model", "Index-Translate-9B")))

        enabled = set(scfg.get("enabled_sources", []))
        for k, var in self.source_vars.items():
            var.set(k in enabled)

        self.assrt_token_var.set(str(scfg.get("assrt_token", "")))
        self.subdl_key_var.set(str(scfg.get("subdl_api_key", "")))
        self.os_key_var.set(str(scfg.get("opensubtitles_api_key", "")))
        self.pot_dir_var.set(str(scfg.get("potplayer_dir", r"C:\Program Files\DAUM\PotPlayer")))
        self.dl_dir_var.set(str(scfg.get("download_dir", "")))

    def _collect_config_from_ui(self) -> Dict[str, Any]:
        urls = [
            line.strip()
            for line in self.deeplx_urls_text.get("1.0", tk.END).splitlines()
            if line.strip()
        ]
        try:
            timeout = max(1.0, float(self.timeout_var.get().strip()))
        except ValueError:
            timeout = 8.0

        cfg = dict(self.config_mgr.data)
        cfg["configured"] = True
        old_t = cfg.get("translate", {})
        cfg["translate"] = {
            "provider": self.provider_var.get(),
            "deeplx_urls": urls,
            "deeplx_token": self.deeplx_token_var.get().strip(),
            "timeout": timeout,
            "cache_enabled": bool(self.cache_var.get()),
            "openai_base_url": self.oai_url_var.get().strip(),
            "openai_api_key": self.oai_key_var.get().strip(),
            "openai_model": self.oai_model_var.get().strip() or "Index-Translate-9B",
            "screenshot_model": str(old_t.get("screenshot_model", "Index-Translate-9B")),
            "screenshot_hotkey": str(old_t.get("screenshot_hotkey", "Alt+Q")),
            "screenshot_repeat_hotkey": str(old_t.get("screenshot_repeat_hotkey", "Alt+W")),
        }
        cfg["search"] = {
            "enabled_sources": [k for k, v in self.source_vars.items() if v.get()],
            "assrt_token": self.assrt_token_var.get().strip(),
            "subdl_api_key": self.subdl_key_var.get().strip(),
            "opensubtitles_api_key": self.os_key_var.get().strip(),
            "preferred_langs": cfg.get("search", {}).get("preferred_langs", ["zh-CN", "zh-TW", "zh", "en"]),
            "download_dir": self.dl_dir_var.get().strip() or cfg.get("search", {}).get("download_dir", ""),
            "potplayer_dir": self.pot_dir_var.get().strip() or r"C:\Program Files\DAUM\PotPlayer",
        }
        return cfg

    def _save_all_config(self) -> None:
        cfg = self._collect_config_from_ui()
        self.config_mgr.save(cfg)
        self._set_status("配置已保存并立即生效。")
        messagebox.showinfo("保存成功", "配置已保存，PotPlayer 实时翻译与搜字幕插件已实时同步。")

    def _on_external_config_update(self) -> None:
        self.root.after(0, self._load_config_into_ui)
        self.root.after(0, lambda: self._set_status("已从 PotPlayer 账户设置同步 DeepLX 配置。"))

    def _set_openai_preset(self, base_url: str, model: str, clear_key: bool = False) -> None:
        self.provider_var.set("openai")
        self.oai_url_var.set(base_url)
        self.oai_model_var.set(model)
        if clear_key:
            self.oai_key_var.set("")
        self._set_status(f"已切换并填入预设：{model} ({base_url})")

    def _set_deeplx_preset(self, url: str) -> None:
        self.provider_var.set("deeplx")
        existing = [
            line.strip()
            for line in self.deeplx_urls_text.get("1.0", tk.END).splitlines()
            if line.strip()
        ]
        if url not in existing:
            existing.insert(0, url)
        self.deeplx_urls_text.delete("1.0", tk.END)
        self.deeplx_urls_text.insert("1.0", "\n".join(existing))
        self._set_status(f"已切换到 DeepLX 并填入预设地址：{url}")

    def _clear_cache(self) -> None:
        n = self.translator.cache.clear()
        self._set_status(f"已清空 {n} 条本地翻译缓存。")

    def _browse_dir(self, var: tk.StringVar) -> None:
        chosen = filedialog.askdirectory(initialdir=var.get() or None)
        if chosen:
            var.set(chosen)

    def _set_status(self, msg: str) -> None:
        self.status_var.set(msg)

    # ------------------------------------------------------------------
    # Translation test
    # ------------------------------------------------------------------
    def _test_translate(self) -> None:
        cfg = self._collect_config_from_ui()
        self.config_mgr.save(cfg)
        provider = cfg.get("translate", {}).get("provider", "openai")
        sample = self.test_input_var.get().strip() or "Hello world"
        self.test_result_var.set("正在请求翻译接口，请稍候...")

        def worker():
            res = self.translator.translate(sample, source_lang="auto", target_lang="zh", use_cache=False)
            if res.get("ok"):
                msg = (
                    f"翻译成功（耗时 {res.get('latency_ms')} ms，节点：{res.get('node')}）：\n"
                    f"{res.get('text')}"
                )
            else:
                if provider == "openai":
                    hint = "提示：请检查 Base URL、模型名与网络连通性；使用 B站 Index-Translate 时 API Key 留空即可。"
                else:
                    hint = "提示：若使用 deeplx-local，请确认已启动且存在可用节点（否则程序会自动退出，不会监听 62155）。"
                msg = f"翻译失败：{res.get('error')}\n{hint}"
            self.root.after(0, lambda: self.test_result_var.set(msg))
            self.root.after(0, lambda: self._set_status("翻译测试完成。"))

        threading.Thread(target=worker, daemon=True).start()

    # ------------------------------------------------------------------
    # Subtitle search & PotPlayer actions
    # ------------------------------------------------------------------
    def _try_prefill_potplayer_title(self) -> None:
        raw, cleaned = get_current_playing_query()
        if cleaned and not self.query_var.get().strip():
            self.query_var.set(cleaned)
            self._set_status(f"已自动读取 PotPlayer 当前窗口：{raw}")

    def _read_potplayer_title(self) -> None:
        raw, cleaned = get_current_playing_query()
        if not raw:
            self._set_status("未检测到正在运行的 PotPlayer 窗口，请手动输入搜索关键词。")
            return
        self.query_var.set(cleaned or raw)
        self.query_entry.focus_set()
        self.query_entry.icursor(tk.END)
        self._set_status(f"已读取片名：{raw} -> 搜索词：{cleaned}（可直接修改后再搜索）")

    def _start_search(self) -> None:
        query = self.query_var.get().strip()
        if not query:
            self._read_potplayer_title()
            query = self.query_var.get().strip()
        if not query:
            messagebox.showwarning("提示", "请输入电影名、剧集名或番号再搜索。")
            return

        selected_sources = [k for k, v in self.source_vars.items() if v.get()]
        if not selected_sources:
            messagebox.showwarning("提示", "请至少勾选一个字幕源。")
            return

        self.btn_search.configure(state=tk.DISABLED)
        self._set_status(f"正在并行搜索「{query}」...")
        for row_id in self.tree.get_children():
            self.tree.delete(row_id)
        self._search_results.clear()

        def worker():
            res = self.aggregator.search(query, sources=selected_sources, direct_only=False)
            items: List[Dict[str, Any]] = res.get("items", [])
            errors: Dict[str, str] = res.get("errors", {})

            def render():
                self.btn_search.configure(state=tk.NORMAL)
                for item in items:
                    iid = str(item["id"])
                    self._search_results[iid] = item
                    mode = "一键下载" if item.get("direct_download") else "浏览器打开"
                    self.tree.insert(
                        "",
                        tk.END,
                        iid=iid,
                        values=(
                            item.get("source_label", item.get("source")),
                            item.get("title", ""),
                            item.get("lang", ""),
                            str(item.get("fmt", "")).upper(),
                            mode,
                        ),
                    )
                err_hint = f"（部分源异常：{', '.join(errors.keys())}）" if errors else ""
                self._set_status(f"搜索完成：共找到 {len(items)} 条字幕结果 {err_hint}")

            self.root.after(0, render)

        threading.Thread(target=worker, daemon=True).start()

    def _get_selected_item(self) -> Optional[Dict[str, Any]]:
        sel = self.tree.selection()
        if not sel:
            return None
        return self._search_results.get(sel[0])

    def _download_selected(self, load_to_potplayer: bool) -> None:
        item = self._get_selected_item()
        if not item:
            messagebox.showinfo("提示", "请先在列表中选中一条字幕。")
            return

        if not item.get("direct_download"):
            page_url = str(item.get("page_url") or "")
            if page_url:
                webbrowser.open(page_url)
                self._set_status("该来源需在网页下载，已为你打开浏览器；下载后可点“一键载入最近下载的字幕”。")
            return

        item_id = str(item["id"])
        self._set_status(f"正在下载字幕：{item.get('file_name')} ...")

        def worker():
            try:
                content, ext, safe_name = self.aggregator.download(item_id)
                out_path = build_video_matched_subtitle_path(self.config_mgr, ext, safe_name)
                out_path.write_text(content, encoding="utf-8-sig")

                if load_to_potplayer:
                    ok, msg = load_subtitle_in_potplayer(self.config_mgr, out_path)
                    self.root.after(0, lambda: self._set_status(f"{msg}（已保存到 {out_path}）"))
                    if not ok:
                        self.root.after(0, lambda: messagebox.showwarning("加载提示", f"{msg}\n字幕已保存至：{out_path}"))
                else:
                    self.root.after(0, lambda: self._set_status(f"字幕已保存：{out_path}"))
            except Exception as e:
                self.root.after(0, lambda: self._set_status(f"下载失败：{e}"))
                self.root.after(0, lambda: messagebox.showerror("下载失败", str(e)))

        threading.Thread(target=worker, daemon=True).start()

    def _open_selected_page(self) -> None:
        item = self._get_selected_item()
        if not item:
            return
        url = str(item.get("page_url") or item.get("download_url") or "")
        if url:
            webbrowser.open(url)

    def _open_download_dir(self) -> None:
        out_dir = self.config_mgr.ensure_download_dir()
        os.startfile(str(out_dir))

    def _open_javzimu(self) -> None:
        q = self.query_var.get().strip()
        if q:
            self.root.clipboard_clear()
            self.root.clipboard_append(q)
            self._set_status(f"已复制关键词「{q}」并打开 javzimu.com；手动下载后点右侧“一键载入最近下载的字幕”。")
        else:
            self._set_status("已打开 javzimu.com；手动下载后点右侧“一键载入最近下载的字幕”。")
        webbrowser.open("https://javzimu.com/")

    def _open_subtitlecat_web(self) -> None:
        q = self.query_var.get().strip()
        url = f"https://www.subtitlecat.com/index.php?search={urllib.parse.quote(q)}" if q else "https://www.subtitlecat.com/"
        webbrowser.open(url)

    def _open_subhd_web(self) -> None:
        q = self.query_var.get().strip()
        url = f"https://subhd.tv/search/{urllib.parse.quote(q)}" if q else "https://subhd.tv/"
        webbrowser.open(url)

    def _load_latest_download(self) -> None:
        latest = find_latest_downloaded_subtitle()
        if not latest:
            chosen = filedialog.askopenfilename(
                title="选择要加载到 PotPlayer 的字幕文件",
                filetypes=[("字幕文件", "*.srt *.ass *.ssa *.vtt *.sub *.zip"), ("所有文件", "*.*")],
            )
            if not chosen:
                return
            latest = Path(chosen)
        ok, msg = load_subtitle_in_potplayer(self.config_mgr, latest)
        self._set_status(msg)
        if not ok:
            messagebox.showwarning("加载失败", msg)

    def _install_plugins(self) -> None:
        cfg = self._collect_config_from_ui()
        self.config_mgr.save(cfg)
        ok, msg = install_potplayer_plugins(self.config_mgr)
        self._set_status("插件安装完成。" if ok else "插件安装未完成。")
        if ok:
            messagebox.showinfo("安装成功", msg)
        else:
            messagebox.showwarning("安装提示", msg)

    # ------------------------------------------------------------------
    # One-click auto search & mount best Chinese subtitle
    # ------------------------------------------------------------------
    def _notify(self, title: str, message: str) -> None:
        if self.tray_icon is not None:
            try:
                self.tray_icon.notify(message, title)
            except Exception:
                pass

    def _set_progress(self, visible: bool, value: float = 0.0) -> None:
        if visible:
            if not self.progress_bar.winfo_ismapped():
                self.progress_bar.pack(side=tk.RIGHT, padx=(8, 0))
            self.progress_bar["value"] = max(0.0, min(100.0, value))
        else:
            if self.progress_bar.winfo_ismapped():
                self.progress_bar.pack_forget()

    def _one_click_auto_mount(self, from_tray: bool = False) -> None:
        if self._auto_searching:
            self._set_status("正在执行一键盲搜，请稍候...")
            return

        raw, cleaned = get_current_playing_query()
        if not cleaned:
            dpl_path = get_potplayer_dpl_video_path(self.config_mgr)
            if dpl_path:
                raw = dpl_path
                cleaned = clean_video_query(dpl_path)
        if not cleaned:
            cleaned = self.query_var.get().strip()
            raw = cleaned

        if not cleaned:
            msg = "未检测到正在播放的视频片名，请先播放视频或在搜索框输入关键词。"
            self._set_status(msg)
            if from_tray:
                self._notify("一键盲搜字幕", msg)
            else:
                messagebox.showwarning("提示", msg)
            return

        self.query_var.set(cleaned)
        selected_sources = [k for k, v in self.source_vars.items() if v.get()]
        if not selected_sources:
            selected_sources = list(self.config_mgr.data.get("search", {}).get("enabled_sources", ["xunlei", "subtitlecat"]))

        self._auto_searching = True
        self.btn_auto_mount.configure(state=tk.DISABLED)
        self.btn_search.configure(state=tk.DISABLED)
        self._set_status(f"⚡ 正在盲搜「{cleaned}」的最佳中文字幕...")
        if from_tray:
            self._notify("一键盲搜字幕", f"正在搜索「{cleaned}」的最佳中文字幕...")

        def worker():
            try:
                res = self.aggregator.search(cleaned, sources=selected_sources, direct_only=False)
                items: List[Dict[str, Any]] = res.get("items", [])
                best = pick_best_chinese_subtitle(items, query=cleaned, raw_title=raw)

                def populate_table():
                    for row_id in self.tree.get_children():
                        self.tree.delete(row_id)
                    self._search_results.clear()
                    for item in items:
                        iid = str(item["id"])
                        self._search_results[iid] = item
                        mode = "一键下载" if item.get("direct_download") else "浏览器打开"
                        self.tree.insert(
                            "",
                            tk.END,
                            iid=iid,
                            values=(
                                item.get("source_label", item.get("source")),
                                item.get("title", ""),
                                item.get("lang", ""),
                                str(item.get("fmt", "")).upper(),
                                mode,
                            ),
                        )
                    if best and str(best["id"]) in self._search_results:
                        self.tree.selection_set(str(best["id"]))
                        self.tree.see(str(best["id"]))

                self.root.after(0, populate_table)

                if not best:
                    direct_any = [i for i in items if i.get("direct_download")]
                    if direct_any:
                        msg = f"未找到现成中文字幕（找到 {len(direct_any)} 条外语直链字幕，可选中后点「整轨预翻译为双语」）。"
                    else:
                        msg = f"未找到「{cleaned}」的可直链下载中文字幕，请尝试修改关键词或使用网页源。"

                    def on_none():
                        self._auto_searching = False
                        self.btn_auto_mount.configure(state=tk.NORMAL)
                        self.btn_search.configure(state=tk.NORMAL)
                        self._set_status(msg)
                        if from_tray:
                            self._notify("未找到中文字幕", msg)
                            self._restore_window()
                            self.notebook.select(self.tab_search)

                    self.root.after(0, on_none)
                    return

                content, ext, safe_name = self.aggregator.download(str(best["id"]))
                out_path = build_video_matched_subtitle_path(
                    self.config_mgr,
                    ext,
                    safe_name,
                    video_filename=raw,
                    search_query=cleaned,
                )
                out_path.write_text(content, encoding="utf-8-sig")
                ok, load_msg = load_subtitle_in_potplayer(self.config_mgr, out_path)
                src_label = best.get("source_label", best.get("source"))
                title_label = best.get("title", safe_name)

                def on_done():
                    self._auto_searching = False
                    self.btn_auto_mount.configure(state=tk.NORMAL)
                    self.btn_search.configure(state=tk.NORMAL)
                    if ok:
                        status_msg = f"⚡ 已自动挂载最佳中文字幕：[{src_label}] {title_label} -> {out_path.name}"
                        self._set_status(status_msg)
                        if from_tray:
                            self._notify("字幕已自动挂载", f"[{src_label}] {title_label}")
                    else:
                        self._set_status(f"字幕已保存但加载失败：{load_msg}")
                        if from_tray:
                            self._notify("加载提示", load_msg)

                self.root.after(0, on_done)
            except Exception as e:
                err_msg = f"一键盲搜挂载失败：{e}"

                def on_err():
                    self._auto_searching = False
                    self.btn_auto_mount.configure(state=tk.NORMAL)
                    self.btn_search.configure(state=tk.NORMAL)
                    self._set_status(err_msg)
                    if from_tray:
                        self._notify("一键盲搜失败", str(e))
                    else:
                        messagebox.showerror("一键盲搜失败", str(e))

                self.root.after(0, on_err)

        threading.Thread(target=worker, daemon=True).start()

    # ------------------------------------------------------------------
    # Full-track bilingual subtitle pre-translation (.ass)
    # ------------------------------------------------------------------
    def _start_pretranslate_bilingual(self, from_tray: bool = False) -> None:
        if self._pretranslating:
            if self._pretranslate_cancel is not None:
                self._pretranslate_cancel.set()
                self._set_status("正在取消整轨预翻译...")
            return

        selected_item = None if from_tray else self._get_selected_item()
        local_src_path: Optional[Path] = None

        if selected_item and selected_item.get("direct_download"):
            use_selected = True
        else:
            use_selected = False
            detected = find_current_video_subtitle(self.config_mgr)
            if detected and from_tray:
                local_src_path = detected
            else:
                init_dir = str(detected.parent if detected else self.config_mgr.ensure_download_dir())
                if detected and not from_tray:
                    ans = messagebox.askyesnocancel(
                        "整轨预翻译为双语字幕",
                        f"检测到当前视频对应字幕：\n{detected}\n\n"
                        "【是】直接将此字幕整轨预翻译为双语 .ass 并挂载\n"
                        "【否】手动选择其他本地字幕文件\n"
                        "【取消】放弃操作",
                    )
                    if ans is None:
                        return
                    if ans:
                        local_src_path = detected
                if local_src_path is None:
                    chosen = filedialog.askopenfilename(
                        title="选择要整轨预翻译为双语的字幕文件",
                        initialdir=init_dir,
                        filetypes=[("字幕文件", "*.srt *.ass *.ssa *.vtt"), ("所有文件", "*.*")],
                    )
                    if not chosen:
                        return
                    local_src_path = Path(chosen)

        self._pretranslating = True
        self._pretranslate_cancel = threading.Event()
        cancel_ev = self._pretranslate_cancel
        self.btn_pretranslate.configure(text="⏹ 取消预翻译")
        self._set_progress(True, 0.0)

        def on_progress(done: int, total: int, cached: int, failed: int) -> None:
            pct = (done / total * 100.0) if total > 0 else 100.0
            msg = f"🌐 正在整轨预翻译：{done}/{total}（缓存命中 {cached}" + (f"，失败 {failed}" if failed else "") + "）..."
            self.root.after(0, lambda: (self._set_progress(True, pct), self._set_status(msg)))

        def worker():
            try:
                if use_selected and selected_item is not None:
                    self.root.after(0, lambda: self._set_status(f"正在下载选中字幕并准备整轨预翻译：{selected_item.get('title')}..."))
                    content, ext, safe_name = self.aggregator.download(str(selected_item["id"]))
                    base_out = build_video_matched_subtitle_path(self.config_mgr, "ass", safe_name)
                    out_path = base_out.with_name(f"{base_out.stem}.bilingual.zh.ass")
                    res = translate_subtitle_to_bilingual_ass(
                        subtitle_text=content,
                        ext=f".{ext}",
                        translator=self.translator,
                        output_path=out_path,
                        title=base_out.stem,
                        max_workers=4,
                        progress_cb=on_progress,
                        cancel_event=cancel_ev,
                    )
                else:
                    assert local_src_path is not None
                    self.root.after(0, lambda: self._set_status(f"🌐 正在整轨预翻译：{local_src_path.name}..."))
                    if from_tray:
                        self._notify("开始整轨预翻译", f"正在翻译 {local_src_path.name}，完成后将自动挂载...")
                    res = translate_local_subtitle_file(
                        src_path=local_src_path,
                        translator=self.translator,
                        out_dir=None,
                        max_workers=4,
                        progress_cb=on_progress,
                        cancel_event=cancel_ev,
                    )

                if not res.get("ok"):
                    err_text = str(res.get("error") or "预翻译失败")

                    def on_fail():
                        self._pretranslating = False
                        self._pretranslate_cancel = None
                        self.btn_pretranslate.configure(text="🌐 整轨预翻译为双语 (.ass)")
                        self._set_progress(False)
                        self._set_status(err_text)
                        if from_tray:
                            self._notify("整轨预翻译提示", err_text)
                        elif not res.get("cancelled"):
                            messagebox.showwarning("预翻译提示", err_text)

                    self.root.after(0, on_fail)
                    return

                out_path = Path(res["output_path"])
                ok_load, load_msg = load_subtitle_in_potplayer(self.config_mgr, out_path)
                summary = (
                    f"双语字幕已生成（共 {res['total_cues']} 条，翻译 {res['unique_translated']}/{res['unique_total']}，"
                    f"缓存 {res['cached']}，耗时 {res['elapsed_s']}s）"
                )
                if res.get("failed", 0) > 0:
                    summary += f"，失败 {res['failed']} 条保留原文"

                def on_success():
                    self._pretranslating = False
                    self._pretranslate_cancel = None
                    self.btn_pretranslate.configure(text="🌐 整轨预翻译为双语 (.ass)")
                    self._set_progress(False)
                    if ok_load:
                        self._set_status(f"✅ {summary} -> 已加载 {out_path.name}")
                        if from_tray:
                            self._notify("双语字幕已挂载", f"{out_path.name}（耗时 {res['elapsed_s']}s）")
                    else:
                        self._set_status(f"✅ {summary}（已保存至 {out_path}，加载提示：{load_msg}）")
                        if from_tray:
                            self._notify("双语字幕已生成", str(out_path))

                self.root.after(0, on_success)
            except Exception as e:
                err_msg = f"整轨预翻译异常：{e}"

                def on_exc():
                    self._pretranslating = False
                    self._pretranslate_cancel = None
                    self.btn_pretranslate.configure(text="🌐 整轨预翻译为双语 (.ass)")
                    self._set_progress(False)
                    self._set_status(err_msg)
                    if from_tray:
                        self._notify("整轨预翻译失败", str(e))
                    else:
                        messagebox.showerror("整轨预翻译失败", str(e))

                self.root.after(0, on_exc)

        threading.Thread(target=worker, daemon=True).start()

    # ------------------------------------------------------------------
    # System Tray lifecycle
    # ------------------------------------------------------------------
    def _start_tray(self) -> None:
        if pystray is None:
            return
        menu = pystray.Menu(
            pystray.MenuItem("打开主界面", self._tray_show, default=True),
            pystray.MenuItem(f"🔍 本地片库秒搜 ({self.quick_search_hotkey})", self._tray_video_search),
            pystray.MenuItem(f"⚡ 一键盲搜并挂载中文字幕 ({self.auto_mount_hotkey})", self._tray_auto_mount),
            pystray.MenuItem("🌐 整轨字幕预翻译为双语 (.ass)", self._tray_pretranslate),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(f"截屏翻译 ({self.screen_translator.select_hotkey})", self._tray_screenshot),
            pystray.MenuItem(f"重翻上次区域 ({self.screen_translator.repeat_hotkey})", self._tray_screenshot_repeat),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("读取片名并搜字幕", self._tray_open_search),
            pystray.MenuItem("实时翻译配置", self._tray_open_translate),
            pystray.MenuItem("打开 LiveStream 控制台", self._tray_open_livestream),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(
                "随 PotPlayer 退出自动关闭",
                self._tray_toggle_auto_exit,
                checked=lambda _item: bool(self.config_mgr.data.get("auto_exit_with_potplayer", False)),
            ),
            pystray.MenuItem("退出程序", self._tray_quit),
        )
        self.tray_icon = pystray.Icon(
            "potplayer_sub_bridge",
            _create_tray_image(),
            "PotPlayer 实时翻译 & 字幕助手",
            menu,
        )
        threading.Thread(target=self.tray_icon.run, daemon=True).start()

    def _tray_show(self, *_args) -> None:
        self.root.after(0, self._restore_window)

    def _tray_video_search(self, *_args) -> None:
        self.root.after(0, self.video_search.show)

    def _tray_auto_mount(self, *_args) -> None:
        self.root.after(0, lambda: self._one_click_auto_mount(from_tray=True))

    def _tray_pretranslate(self, *_args) -> None:
        self.root.after(0, lambda: self._start_pretranslate_bilingual(from_tray=True))

    def _tray_open_livestream(self, *_args) -> None:
        webbrowser.open("http://127.0.0.1:3001/login")

    def _tray_toggle_auto_exit(self, *_args) -> None:
        cur = bool(self.config_mgr.data.get("auto_exit_with_potplayer", False))
        new_val = not cur
        self.config_mgr.data["auto_exit_with_potplayer"] = new_val
        self.config_mgr.save()
        if new_val:
            self._potplayer_ever_seen = is_potplayer_running()
        state_txt = "已开启：关闭 PotPlayer 时将自动关闭后台插件" if new_val else "已关闭：后台插件将常驻托盘"
        self.root.after(0, lambda: self._set_status(state_txt))
        self._notify("后台插件生命周期", state_txt)

    def _poll_potplayer_auto_exit(self) -> None:
        if self._quitting:
            return
        try:
            running = is_potplayer_running()
            if running:
                self._potplayer_ever_seen = True
            elif self._potplayer_ever_seen and bool(self.config_mgr.data.get("auto_exit_with_potplayer", False)):
                if not self._pretranslating and not self._auto_searching:
                    stop_livestream_server()
                    self._quitting = True
                    self._shutdown()
                    return
        except Exception:
            pass
        self.root.after(3500, self._poll_potplayer_auto_exit)

    def _tray_screenshot(self, *_args) -> None:
        self.root.after(150, self.screen_translator.start_region_select)

    def _tray_screenshot_repeat(self, *_args) -> None:
        self.root.after(100, self.screen_translator.repeat_last_region)

    def _tray_open_search(self, *_args) -> None:
        def go():
            self._restore_window()
            self.notebook.select(self.tab_search)
            self._read_potplayer_title()

        self.root.after(0, go)

    def _tray_open_translate(self, *_args) -> None:
        def go():
            self._restore_window()
            self.notebook.select(self.tab_translate)

        self.root.after(0, go)

    def _restore_window(self) -> None:
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()

    def _on_close_window(self) -> None:
        if self.tray_icon is not None and not self._quitting:
            self.root.withdraw()
            return
        self._shutdown()

    def _tray_quit(self, *_args) -> None:
        self._quitting = True
        self.root.after(0, self._shutdown)

    def _shutdown(self) -> None:
        try:
            self.screen_translator.stop()
        except Exception:
            pass
        self.server.stop()
        if self.tray_icon is not None:
            try:
                self.tray_icon.stop()
            except Exception:
                pass
        try:
            self.root.destroy()
        except Exception:
            pass

    def run(self) -> None:
        self.root.mainloop()
