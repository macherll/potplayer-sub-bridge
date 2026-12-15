import ctypes
import ctypes.wintypes as wintypes
import io
import threading
import tkinter as tk
from typing import Callable, Dict, List, Optional, Tuple

from PIL import Image, ImageEnhance, ImageGrab, ImageTk

from translator import TranslatorService

# Win32 constants
MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
MOD_NOREPEAT = 0x4000
WM_HOTKEY = 0x0312
WM_QUIT = 0x0012

SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79


def enable_dpi_awareness() -> None:
    """Ensure Tkinter coordinates match physical pixels captured by ImageGrab on HiDPI displays."""
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # PROCESS_PER_MONITOR_DPI_AWARE
        return
    except Exception:
        pass
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


def get_virtual_screen_rect() -> Tuple[int, int, int, int]:
    """Return (left, top, width, height) of the Windows virtual desktop."""
    user32 = ctypes.windll.user32
    vx = int(user32.GetSystemMetrics(SM_XVIRTUALSCREEN))
    vy = int(user32.GetSystemMetrics(SM_YVIRTUALSCREEN))
    vw = int(user32.GetSystemMetrics(SM_CXVIRTUALSCREEN))
    vh = int(user32.GetSystemMetrics(SM_CYVIRTUALSCREEN))
    if vw <= 0 or vh <= 0:
        vw = int(user32.GetSystemMetrics(0))
        vh = int(user32.GetSystemMetrics(1))
        vx, vy = 0, 0
    return vx, vy, vw, vh


def parse_hotkey(hotkey_str: str) -> Optional[Tuple[int, int]]:
    """Parse hotkey string like 'Alt+Q', 'Ctrl+Shift+T', 'F9' into (win32_mod, win32_vk)."""
    if not hotkey_str:
        return None
    parts = [p.strip().upper() for p in hotkey_str.replace(" ", "").split("+") if p.strip()]
    if not parts:
        return None

    mod = MOD_NOREPEAT
    vk: Optional[int] = None

    for part in parts:
        if part in ("ALT", "MENU"):
            mod |= MOD_ALT
        elif part in ("CTRL", "CONTROL"):
            mod |= MOD_CONTROL
        elif part == "SHIFT":
            mod |= MOD_SHIFT
        elif part in ("WIN", "SUPER", "META"):
            mod |= MOD_WIN
        elif len(part) == 1 and ("A" <= part <= "Z" or "0" <= part <= "9"):
            vk = ord(part)
        elif part.startswith("F") and part[1:].isdigit():
            num = int(part[1:])
            if 1 <= num <= 24:
                vk = 0x70 + (num - 1)
        elif part == "SPACE":
            vk = 0x20
        elif part == "TAB":
            vk = 0x09

    if vk is None:
        return None
    return mod, vk


def encode_image_for_vlm(img: Image.Image, max_side: int = 1600, quality: int = 90) -> bytes:
    """Convert PIL Image to compact high-clarity JPEG bytes suitable for VLM translation."""
    work = img.convert("RGB")
    w, h = work.size
    longest = max(w, h)
    if longest > max_side:
        scale = max_side / float(longest)
        work = work.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    work.save(buf, format="JPEG", quality=quality, optimize=True)
    return buf.getvalue()


class GlobalHotkeyListener:
    """Lightweight Win32 RegisterHotKey listener running on a background thread (no third-party deps)."""

    def __init__(self, dispatch_fn: Callable[[Callable[[], None]], None]) -> None:
        self._dispatch = dispatch_fn
        self._registrations: Dict[int, Tuple[int, int, str, Callable[[], None]]] = {}
        self._next_id = 100
        self._thread: Optional[threading.Thread] = None
        self._thread_id: Optional[int] = None
        self._ready = threading.Event()
        self._results: Dict[str, bool] = {}

    def add(self, hotkey_str: str, callback: Callable[[], None]) -> bool:
        parsed = parse_hotkey(hotkey_str)
        if not parsed:
            self._results[hotkey_str] = False
            return False
        mod, vk = parsed
        hid = self._next_id
        self._next_id += 1
        self._registrations[hid] = (mod, vk, hotkey_str, callback)
        return True

    def start(self) -> Dict[str, bool]:
        if not self._registrations:
            return {}
        self._ready.clear()
        self._thread = threading.Thread(target=self._run, name="GlobalHotkeyThread", daemon=True)
        self._thread.start()
        self._ready.wait(timeout=2.0)
        return dict(self._results)

    def _run(self) -> None:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        self._thread_id = int(kernel32.GetCurrentThreadId())

        registered_ids: List[int] = []
        for hid, (mod, vk, label, _cb) in self._registrations.items():
            ok = bool(user32.RegisterHotKey(None, hid, mod, vk))
            self._results[label] = ok
            if ok:
                registered_ids.append(hid)

        self._ready.set()

        if not registered_ids:
            return

        msg = wintypes.MSG()
        try:
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                if msg.message == WM_HOTKEY:
                    hid = int(msg.wParam)
                    entry = self._registrations.get(hid)
                    if entry is not None:
                        cb = entry[3]
                        try:
                            self._dispatch(cb)
                        except Exception:
                            pass
        finally:
            for hid in registered_ids:
                try:
                    user32.UnregisterHotKey(None, hid)
                except Exception:
                    pass

    def stop(self) -> None:
        if self._thread_id is not None:
            try:
                ctypes.windll.user32.PostThreadMessageW(self._thread_id, WM_QUIT, 0, 0)
            except Exception:
                pass
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=1.0)
        self._thread = None
        self._thread_id = None


class TranslationPopup:
    """Draggable, always-on-top dark overlay card displaying screenshot translation results."""

    def __init__(
        self,
        root: tk.Tk,
        on_repeat: Callable[[], None],
        on_reselect: Callable[[], None],
        repeat_hotkey: str = "Alt+W",
        select_hotkey: str = "Alt+Q",
    ) -> None:
        self.root = root
        self._on_repeat = on_repeat
        self._on_reselect = on_reselect
        self._repeat_hotkey = repeat_hotkey
        self._select_hotkey = select_hotkey

        self.win: Optional[tk.Toplevel] = None
        self.text_widget: Optional[tk.Text] = None
        self.meta_var = tk.StringVar(value="")
        self._last_text = ""
        self._drag_offset = (0, 0)
        self._user_moved = False

    def _ensure_window(self) -> tk.Toplevel:
        if self.win is not None and self.win.winfo_exists():
            return self.win

        w = tk.Toplevel(self.root)
        w.overrideredirect(True)
        w.attributes("-topmost", True)
        try:
            w.attributes("-alpha", 0.95)
        except Exception:
            pass
        w.configure(bg="#2d3748")

        outer = tk.Frame(w, bg="#181c24", padx=12, pady=10)
        outer.pack(fill=tk.BOTH, expand=True, padx=1, pady=1)

        # Draggable header bar
        header = tk.Frame(outer, bg="#181c24", cursor="fleur")
        header.pack(fill=tk.X, pady=(0, 8))

        title_lbl = tk.Label(
            header,
            text="截屏翻译",
            bg="#181c24",
            fg="#38bdf8",
            font=("Microsoft YaHei UI", 10, "bold"),
            cursor="fleur",
        )
        title_lbl.pack(side=tk.LEFT)

        meta_lbl = tk.Label(
            header,
            textvariable=self.meta_var,
            bg="#181c24",
            fg="#94a3b8",
            font=("Microsoft YaHei UI", 8),
            cursor="fleur",
        )
        meta_lbl.pack(side=tk.LEFT, padx=(8, 12))

        for drag_widget in (header, title_lbl, meta_lbl):
            drag_widget.bind("<ButtonPress-1>", self._start_drag)
            drag_widget.bind("<B1-Motion>", self._on_drag)

        btn_style = {
            "bg": "#262d3d",
            "fg": "#e2e8f0",
            "activebackground": "#334155",
            "activeforeground": "#ffffff",
            "relief": tk.FLAT,
            "bd": 0,
            "padx": 8,
            "pady": 2,
            "font": ("Microsoft YaHei UI", 8),
            "cursor": "hand2",
        }

        tk.Button(header, text="×", command=self.hide, **{**btn_style, "bg": "#3b232a", "activebackground": "#7f1d1d"}).pack(
            side=tk.RIGHT, padx=(4, 0)
        )
        tk.Button(header, text="复制", command=self._copy_text, **btn_style).pack(side=tk.RIGHT, padx=(4, 0))
        tk.Button(header, text=f"框选({self._select_hotkey})", command=self._on_reselect, **btn_style).pack(
            side=tk.RIGHT, padx=(4, 0)
        )
        tk.Button(
            header,
            text=f"重翻({self._repeat_hotkey})",
            command=self._on_repeat,
            **{**btn_style, "bg": "#1e3a5f", "activebackground": "#2563eb"},
        ).pack(side=tk.RIGHT, padx=(4, 0))

        # Body text with optional scrollbar
        body = tk.Frame(outer, bg="#181c24")
        body.pack(fill=tk.BOTH, expand=True)

        txt = tk.Text(
            body,
            wrap=tk.WORD,
            bg="#181c24",
            fg="#f8fafc",
            insertbackground="#f8fafc",
            selectbackground="#2563eb",
            relief=tk.FLAT,
            bd=0,
            font=("Microsoft YaHei UI", 11),
            width=46,
            height=4,
            padx=2,
            pady=2,
        )
        sb = tk.Scrollbar(body, orient=tk.VERTICAL, command=txt.yview)
        txt.configure(yscrollcommand=sb.set)
        txt.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        sb.pack(side=tk.RIGHT, fill=tk.Y)

        w.bind("<Escape>", lambda _e: self.hide())
        self.win = w
        self.text_widget = txt
        return w

    def _start_drag(self, event: tk.Event) -> None:
        if self.win is None:
            return
        self._drag_offset = (event.x_root - self.win.winfo_x(), event.y_root - self.win.winfo_y())

    def _on_drag(self, event: tk.Event) -> None:
        if self.win is None:
            return
        self._user_moved = True
        nx = event.x_root - self._drag_offset[0]
        ny = event.y_root - self._drag_offset[1]
        self.win.geometry(f"+{nx}+{ny}")

    def _copy_text(self) -> None:
        if not self._last_text:
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(self._last_text)
        self.meta_var.set("已复制到剪贴板")

    def get_bounds(self) -> Optional[Tuple[int, int, int, int]]:
        if self.win is None or not self.win.winfo_exists() or not self.win.winfo_viewable():
            return None
        x = self.win.winfo_x()
        y = self.win.winfo_y()
        return (x, y, x + self.win.winfo_width(), y + self.win.winfo_height())

    def show(
        self,
        text: str,
        meta: str = "",
        anchor_rect: Optional[Tuple[int, int, int, int]] = None,
        reposition: bool = False,
    ) -> None:
        w = self._ensure_window()
        self._last_text = text
        self.meta_var.set(meta)

        assert self.text_widget is not None
        self.text_widget.configure(state=tk.NORMAL)
        self.text_widget.delete("1.0", tk.END)
        self.text_widget.insert("1.0", text)

        # Auto-adjust height cleanly based on line count
        lines = text.splitlines() or [""]
        est_lines = sum(max(1, (len(line) // 26) + 1) for line in lines)
        height = max(2, min(14, est_lines))
        self.text_widget.configure(height=height, state=tk.DISABLED)

        w.deiconify()
        w.update_idletasks()
        pw = max(420, w.winfo_reqwidth())
        ph = max(90, w.winfo_reqheight())

        if anchor_rect is not None and (reposition or not self._user_moved):
            vx, vy, vw, vh = get_virtual_screen_rect()
            ax1, ay1, ax2, ay2 = anchor_rect
            px = max(vx + 12, min(ax1, vx + vw - pw - 12))
            # Prefer placing below the selected region; flip above if near bottom
            if ay2 + 12 + ph <= vy + vh - 12:
                py = ay2 + 12
            elif ay1 - 12 - ph >= vy + 12:
                py = ay1 - 12 - ph
            else:
                py = max(vy + 12, min(ay1 + 12, vy + vh - ph - 12))
            w.geometry(f"{pw}x{ph}+{int(px)}+{int(py)}")
            if reposition:
                self._user_moved = False
        else:
            w.geometry(f"{pw}x{ph}")

        w.attributes("-topmost", True)
        w.lift()

    def hide(self) -> None:
        if self.win is not None and self.win.winfo_exists():
            self.win.withdraw()

    def destroy(self) -> None:
        if self.win is not None and self.win.winfo_exists():
            try:
                self.win.destroy()
            except Exception:
                pass
        self.win = None


class ScreenTranslatorController:
    """Coordinates full-screen region selection, repeat-region capture, and multimodal translation."""

    def __init__(
        self,
        root: tk.Tk,
        translator: TranslatorService,
        on_status: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.root = root
        self.translator = translator
        self._on_status = on_status or (lambda _m: None)

        tcfg = self.translator.config_mgr.data.get("translate", {})
        self.select_hotkey = str(tcfg.get("screenshot_hotkey", "Alt+Q") or "Alt+Q")
        self.repeat_hotkey = str(tcfg.get("screenshot_repeat_hotkey", "Alt+W") or "Alt+W")

        self.popup = TranslationPopup(
            root=root,
            on_repeat=self.repeat_last_region,
            on_reselect=self.start_region_select,
            repeat_hotkey=self.repeat_hotkey,
            select_hotkey=self.select_hotkey,
        )
        self._selector_win: Optional[tk.Toplevel] = None
        self._bg_photo: Optional[ImageTk.PhotoImage] = None
        self._raw_screenshot: Optional[Image.Image] = None
        self._vrect: Tuple[int, int, int, int] = (0, 0, 1920, 1080)
        self._last_region: Optional[Tuple[int, int, int, int]] = None
        self._req_seq = 0

        self._hotkeys = GlobalHotkeyListener(dispatch_fn=lambda fn: self.root.after(0, fn))

    def start_hotkeys(self, extra_hotkeys: Optional[Dict[str, Callable[[], None]]] = None) -> Dict[str, bool]:
        self._hotkeys.add(self.select_hotkey, self.start_region_select)
        self._hotkeys.add(self.repeat_hotkey, self.repeat_last_region)
        if extra_hotkeys:
            for hk, cb in extra_hotkeys.items():
                if hk and cb:
                    self._hotkeys.add(hk, cb)
        return self._hotkeys.start()

    def stop(self) -> None:
        self._hotkeys.stop()
        self._close_selector()
        self.popup.destroy()

    def _close_selector(self) -> None:
        if self._selector_win is not None and self._selector_win.winfo_exists():
            try:
                self._selector_win.destroy()
            except Exception:
                pass
        self._selector_win = None
        self._bg_photo = None

    def start_region_select(self) -> None:
        if self._selector_win is not None and self._selector_win.winfo_exists():
            return

        # Hide translation popup temporarily so it doesn't pollute the frozen screen
        self.popup.hide()
        self.root.update_idletasks()

        try:
            vx, vy, vw, vh = get_virtual_screen_rect()
            raw = ImageGrab.grab(all_screens=True)
            self._vrect = (vx, vy, vw, vh)
            self._raw_screenshot = raw
        except Exception as e:
            self._on_status(f"截屏失败：{e}")
            return

        dimmed = ImageEnhance.Brightness(raw).enhance(0.55)
        self._bg_photo = ImageTk.PhotoImage(dimmed)

        sel = tk.Toplevel(self.root)
        sel.overrideredirect(True)
        sel.attributes("-topmost", True)
        sel.geometry(f"{vw}x{vh}+{vx}+{vy}")
        sel.configure(cursor="crosshair")

        canvas = tk.Canvas(sel, width=vw, height=vh, highlightthickness=0, bd=0, cursor="crosshair")
        canvas.pack(fill=tk.BOTH, expand=True)
        canvas.create_image(0, 0, anchor=tk.NW, image=self._bg_photo)

        # Helpful instruction banner at top center
        banner_x = vw // 2
        canvas.create_rectangle(banner_x - 240, 18, banner_x + 240, 52, fill="#111827", outline="#38bdf8", width=1)
        canvas.create_text(
            banner_x,
            35,
            text=f"按住左键拖拽框选要翻译的区域（右键 / ESC 取消，上次区域可按 {self.repeat_hotkey} 重翻）",
            fill="#f8fafc",
            font=("Microsoft YaHei UI", 9, "bold"),
        )

        state: Dict[str, object] = {"start": None, "rect_id": None, "size_id": None}

        def on_press(event: tk.Event) -> None:
            state["start"] = (event.x, event.y)
            if state["rect_id"] is not None:
                canvas.delete(state["rect_id"])
            if state["size_id"] is not None:
                canvas.delete(state["size_id"])
            state["rect_id"] = canvas.create_rectangle(
                event.x, event.y, event.x, event.y, outline="#38bdf8", width=2
            )
            state["size_id"] = canvas.create_text(
                event.x + 6, event.y - 12, text="", anchor=tk.SW, fill="#38bdf8", font=("Consolas", 9, "bold")
            )

        def on_drag(event: tk.Event) -> None:
            if state["start"] is None or state["rect_id"] is None:
                return
            x0, y0 = state["start"]  # type: ignore[misc]
            canvas.coords(state["rect_id"], x0, y0, event.x, event.y)
            w_px = abs(event.x - x0)
            h_px = abs(event.y - y0)
            if state["size_id"] is not None:
                canvas.coords(state["size_id"], min(x0, event.x) + 4, max(20, min(y0, event.y) - 6))
                canvas.itemconfigure(state["size_id"], text=f"{w_px} x {h_px}")

        def on_release(event: tk.Event) -> None:
            if state["start"] is None:
                self._close_selector()
                return
            x0, y0 = state["start"]  # type: ignore[misc]
            x1, x2 = sorted((int(x0), int(event.x)))
            y1, y2 = sorted((int(y0), int(event.y)))
            self._close_selector()

            if (x2 - x1) < 12 or (y2 - y1) < 12 or self._raw_screenshot is None:
                self._on_status("框选区域过小，已取消截屏翻译。")
                return

            # Crop from frozen full-res screenshot (map canvas coords to image coords safely)
            img_w, img_h = self._raw_screenshot.size
            sx = img_w / float(max(1, vw))
            sy = img_h / float(max(1, vh))
            crop = self._raw_screenshot.crop((int(x1 * sx), int(y1 * sy), int(x2 * sx), int(y2 * sy)))
            abs_rect = (vx + x1, vy + y1, vx + x2, vy + y2)
            self._last_region = abs_rect
            self._translate_crop(crop, abs_rect, reposition=True)

        def on_cancel(_event: Optional[tk.Event] = None) -> None:
            self._close_selector()
            self._on_status("已取消截屏翻译。")

        canvas.bind("<ButtonPress-1>", on_press)
        canvas.bind("<B1-Motion>", on_drag)
        canvas.bind("<ButtonRelease-1>", on_release)
        canvas.bind("<ButtonPress-3>", on_cancel)
        sel.bind("<Escape>", on_cancel)

        self._selector_win = sel
        sel.focus_force()

    def repeat_last_region(self) -> None:
        if self._last_region is None:
            self.start_region_select()
            return

        ax1, ay1, ax2, ay2 = self._last_region
        popup_bounds = self.popup.get_bounds()
        overlaps = False
        if popup_bounds is not None:
            px1, py1, px2, py2 = popup_bounds
            overlaps = not (px2 < ax1 or px1 > ax2 or py2 < ay1 or py1 > ay2)

        if overlaps:
            self.popup.hide()
            self.root.update_idletasks()
            self.root.after(90, lambda: self._capture_and_translate_rect((ax1, ay1, ax2, ay2)))
        else:
            self._capture_and_translate_rect((ax1, ay1, ax2, ay2))

    def _capture_and_translate_rect(self, abs_rect: Tuple[int, int, int, int]) -> None:
        try:
            crop = ImageGrab.grab(bbox=abs_rect, all_screens=True)
        except Exception as e:
            self._on_status(f"重抓上次区域失败：{e}")
            return
        self._translate_crop(crop, abs_rect, reposition=False)

    def _translate_crop(
        self,
        crop: Image.Image,
        abs_rect: Tuple[int, int, int, int],
        reposition: bool,
    ) -> None:
        self._req_seq += 1
        seq = self._req_seq
        self.popup.show("正在识别图片文字并翻译，请稍候...", meta="识图翻译中", anchor_rect=abs_rect, reposition=reposition)
        self._on_status("正在调用多模态模型识别并翻译截屏区域...")

        try:
            jpg_bytes = encode_image_for_vlm(crop)
        except Exception as e:
            self.popup.show(f"图片编码失败：{e}", meta="错误", anchor_rect=abs_rect, reposition=False)
            return

        def worker() -> None:
            res = self.translator.translate_image(jpg_bytes, mime_type="image/jpeg", target_lang="zh", use_cache=True)

            def apply_result() -> None:
                if seq != self._req_seq:
                    return
                if res.get("ok"):
                    cached_tag = " [缓存]" if res.get("cached") else ""
                    meta = f"{res.get('node')} | {res.get('latency_ms')} ms{cached_tag}"
                    self.popup.show(str(res.get("text", "")), meta=meta, anchor_rect=abs_rect, reposition=False)
                    self._on_status(f"截屏翻译完成（{res.get('latency_ms')} ms）。")
                else:
                    self.popup.show(
                        f"截屏翻译失败：\n{res.get('error')}",
                        meta="失败",
                        anchor_rect=abs_rect,
                        reposition=False,
                    )
                    self._on_status(f"截屏翻译失败：{res.get('error')}")

            self.root.after(0, apply_result)

        threading.Thread(target=worker, daemon=True).start()
