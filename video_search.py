import json
import os
import subprocess
import threading
import time
import tkinter as tk
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from config import APP_DIR, ConfigManager
from potplayer_ctl import VIDEO_EXTS

VIDEO_INDEX_PATH = APP_DIR / "video_index.json"
VIDEO_HISTORY_PATH = APP_DIR / "video_history.json"


def _format_size(num_bytes: int) -> str:
    size = float(max(0, num_bytes))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024.0 or unit == "TB":
            if unit in ("B", "KB"):
                return f"{int(size)}{unit}"
            return f"{size:.1f}{unit}"
        size /= 1024.0
    return f"{size:.1f}TB"


def _format_mtime(ts: float) -> str:
    try:
        return time.strftime("%Y-%m-%d", time.localtime(ts))
    except Exception:
        return ""


class VideoLibraryIndex:
    """Fast persistent in-memory index for local video folders (configured via library.video_dirs)."""

    def __init__(self, config_mgr: ConfigManager) -> None:
        self.config_mgr = config_mgr
        self._lock = threading.Lock()
        self._items: List[Dict[str, Any]] = []
        self._last_scan_ts: float = 0.0
        self._scanning: bool = False
        self._history: List[Dict[str, Any]] = []
        self._load_cached_index()
        self._load_history()

    def get_roots(self) -> List[Path]:
        raw = self.config_mgr.data.get("library", {}).get("video_dirs", [])
        roots: List[Path] = []
        for r in raw:
            s = str(r or "").strip()
            if s:
                p = Path(s)
                if p not in roots:
                    roots.append(p)
        return roots

    def _load_cached_index(self) -> None:
        if not VIDEO_INDEX_PATH.exists():
            return
        try:
            data = json.loads(VIDEO_INDEX_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("items"), list):
                with self._lock:
                    self._items = data["items"]
                    self._last_scan_ts = float(data.get("scanned_at", 0.0))
        except Exception:
            pass

    def _save_cached_index(self, items: List[Dict[str, Any]], scanned_at: float) -> None:
        try:
            payload = {"scanned_at": scanned_at, "items": items}
            VIDEO_INDEX_PATH.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass

    def _load_history(self) -> None:
        if not VIDEO_HISTORY_PATH.exists():
            return
        try:
            data = json.loads(VIDEO_HISTORY_PATH.read_text(encoding="utf-8"))
            if isinstance(data, list):
                with self._lock:
                    self._history = data[:50]
        except Exception:
            pass

    def _save_history(self) -> None:
        try:
            with self._lock:
                snapshot = list(self._history[:50])
            VIDEO_HISTORY_PATH.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

    def record_play(self, item: Dict[str, Any]) -> None:
        path_str = str(item.get("path") or "")
        if not path_str:
            return
        now = time.time()
        entry = {
            "path": path_str,
            "name": str(item.get("name") or Path(path_str).name),
            "folder": str(item.get("folder") or Path(path_str).parent.name),
            "size": int(item.get("size") or 0),
            "mtime": float(item.get("mtime") or now),
            "played_at": now,
        }
        with self._lock:
            self._history = [h for h in self._history if str(h.get("path", "")).lower() != path_str.lower()]
            self._history.insert(0, entry)
            self._history = self._history[:50]
        self._save_history()

    def count(self) -> int:
        with self._lock:
            return len(self._items)

    def is_stale(self, max_age_sec: float = 300.0) -> bool:
        with self._lock:
            return (not self._items) or (time.time() - self._last_scan_ts > max_age_sec)

    def refresh_async(self, on_done: Optional[Callable[[int, float], None]] = None) -> bool:
        with self._lock:
            if self._scanning:
                return False
            self._scanning = True

        def worker() -> None:
            t0 = time.perf_counter()
            found: List[Dict[str, Any]] = []
            roots = self.get_roots()
            try:
                for root in roots:
                    if not root.exists():
                        continue
                    self._scan_dir(root, root, found)
                found.sort(key=lambda x: x["mtime"], reverse=True)
                now = time.time()
                with self._lock:
                    self._items = found
                    self._last_scan_ts = now
                self._save_cached_index(found, now)
            finally:
                with self._lock:
                    self._scanning = False
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            if on_done:
                try:
                    on_done(len(found), elapsed_ms)
                except Exception:
                    pass

        threading.Thread(target=worker, name="VideoLibraryScanner", daemon=True).start()
        return True

    def _scan_dir(self, base_root: Path, current: Path, out: List[Dict[str, Any]]) -> None:
        try:
            with os.scandir(current) as it:
                for entry in it:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            if entry.name.lower() in ("字幕", "$recycle.bin", "system volume information"):
                                continue
                            self._scan_dir(base_root, Path(entry.path), out)
                        elif entry.is_file(follow_symlinks=False):
                            dot = entry.name.rfind(".")
                            if dot < 0:
                                continue
                            ext = entry.name[dot:].lower()
                            if ext not in VIDEO_EXTS:
                                continue
                            st = entry.stat(follow_symlinks=False)
                            rel_parent = ""
                            try:
                                rel = Path(entry.path).parent.relative_to(base_root)
                                rel_parent = "" if str(rel) == "." else str(rel)
                            except Exception:
                                rel_parent = Path(entry.path).parent.name
                            search_key = f"{rel_parent} {entry.name}".lower()
                            out.append(
                                {
                                    "path": entry.path,
                                    "name": entry.name,
                                    "folder": rel_parent or base_root.name,
                                    "size": int(st.st_size),
                                    "mtime": float(st.st_mtime),
                                    "key": search_key,
                                }
                            )
                    except Exception:
                        continue
        except Exception:
            pass

    def search(self, query: str, limit: int = 80) -> List[Dict[str, Any]]:
        q = (query or "").strip().lower()
        with self._lock:
            items = list(self._items)
            history = list(self._history)

        if not q:
            # Empty query: show recent played first (marked), followed by newest files
            seen = set()
            results: List[Dict[str, Any]] = []
            for h in history[:15]:
                p = str(h.get("path") or "")
                if p and Path(p).exists():
                    rec = dict(h)
                    rec["is_recent"] = True
                    results.append(rec)
                    seen.add(p.lower())
            for it in items:
                if len(results) >= limit:
                    break
                p = str(it.get("path") or "")
                if p.lower() not in seen:
                    results.append(it)
            return results[:limit]

        tokens = [t for t in q.split() if t]
        # Compact token version ignoring hyphens/spaces/underscores for codes like ssis001 -> SSIS-001
        compact_q = q.replace("-", "").replace("_", "").replace(" ", "")

        scored: List[Tuple[float, float, Dict[str, Any]]] = []
        recent_paths = {str(h.get("path", "")).lower() for h in history[:20]}

        for it in items:
            key = it.get("key") or f"{it.get('folder', '')} {it.get('name', '')}".lower()
            name_l = str(it.get("name", "")).lower()
            matched = all(tok in key for tok in tokens)
            if not matched and len(compact_q) >= 3:
                compact_name = name_l.replace("-", "").replace("_", "").replace(" ", "")
                if compact_q in compact_name:
                    matched = True
            if not matched:
                continue

            score = 0.0
            if name_l.startswith(q):
                score += 120.0
            elif q in name_l:
                score += 80.0
            else:
                # Token matches across folder + filename
                name_hits = sum(1 for tok in tokens if tok in name_l)
                score += 35.0 + name_hits * 18.0
            if str(it.get("path", "")).lower() in recent_paths:
                score += 12.0
            scored.append((score, float(it.get("mtime", 0.0)), it))

        scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
        return [x[2] for x in scored[:limit]]


class QuickVideoSearchPopup:
    """Spotlight-style dark floating overlay for instant local video search & PotPlayer playback."""

    def __init__(
        self,
        root: tk.Tk,
        config_mgr: ConfigManager,
        on_status: Optional[Callable[[str], None]] = None,
        hotkey_label: str = "Ctrl+Alt+F",
    ) -> None:
        self.root = root
        self.config_mgr = config_mgr
        self._on_status = on_status or (lambda _m: None)
        self.hotkey_label = hotkey_label
        self.index = VideoLibraryIndex(config_mgr)

        self.win: Optional[tk.Toplevel] = None
        self.query_var = tk.StringVar(value="")
        self.meta_var = tk.StringVar(value="")
        self.entry: Optional[tk.Entry] = None
        self.listbox: Optional[tk.Listbox] = None
        self._shown_items: List[Dict[str, Any]] = []
        self._visible = False

        # Warm index in background at startup if empty/stale
        if self.index.is_stale(max_age_sec=600.0):
            self.index.refresh_async()

    def _ensure_window(self) -> tk.Toplevel:
        if self.win is not None and self.win.winfo_exists():
            return self.win

        w = tk.Toplevel(self.root)
        w.overrideredirect(True)
        w.attributes("-topmost", True)
        try:
            w.attributes("-alpha", 0.96)
        except Exception:
            pass
        w.configure(bg="#38bdf8")

        outer = tk.Frame(w, bg="#141820", padx=14, pady=12)
        outer.pack(fill=tk.BOTH, expand=True, padx=1, pady=1)

        # Header + Search box
        hdr = tk.Frame(outer, bg="#141820")
        hdr.pack(fill=tk.X, pady=(0, 8))
        tk.Label(
            hdr,
            text="⚡ 本地片库秒搜",
            bg="#141820",
            fg="#38bdf8",
            font=("Microsoft YaHei UI", 10, "bold"),
        ).pack(side=tk.LEFT)
        tk.Label(
            hdr,
            textvariable=self.meta_var,
            bg="#141820",
            fg="#94a3b8",
            font=("Microsoft YaHei UI", 8),
        ).pack(side=tk.LEFT, padx=(10, 0))
        tk.Button(
            hdr,
            text="✕",
            command=self.hide,
            bg="#141820",
            fg="#94a3b8",
            activebackground="#ef4444",
            activeforeground="#ffffff",
            relief=tk.FLAT,
            bd=0,
            padx=6,
            cursor="hand2",
            font=("Microsoft YaHei UI", 9),
        ).pack(side=tk.RIGHT)
        tk.Button(
            hdr,
            text="↻ 刷新(F5)",
            command=self._refresh_index,
            bg="#1e293b",
            fg="#cbd5e1",
            activebackground="#334155",
            activeforeground="#ffffff",
            relief=tk.FLAT,
            bd=0,
            padx=8,
            pady=1,
            cursor="hand2",
            font=("Microsoft YaHei UI", 8),
        ).pack(side=tk.RIGHT, padx=(0, 6))

        entry_box = tk.Frame(outer, bg="#0f172a", highlightbackground="#334155", highlightthickness=1)
        entry_box.pack(fill=tk.X, pady=(0, 8))
        self.entry = tk.Entry(
            entry_box,
            textvariable=self.query_var,
            bg="#0f172a",
            fg="#f8fafc",
            insertbackground="#38bdf8",
            relief=tk.FLAT,
            font=("Microsoft YaHei UI", 12),
        )
        self.entry.pack(fill=tk.X, padx=10, pady=8)

        # Results listbox
        list_frame = tk.Frame(outer, bg="#0f172a")
        list_frame.pack(fill=tk.BOTH, expand=True)

        self.listbox = tk.Listbox(
            list_frame,
            bg="#0f172a",
            fg="#e2e8f0",
            selectbackground="#1d4ed8",
            selectforeground="#ffffff",
            activestyle="none",
            relief=tk.FLAT,
            bd=0,
            highlightthickness=0,
            font=("Microsoft YaHei UI", 10),
            height=13,
        )
        sb = tk.Scrollbar(list_frame, orient=tk.VERTICAL, command=self.listbox.yview)
        self.listbox.configure(yscrollcommand=sb.set)
        self.listbox.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(4, 0), pady=4)
        sb.pack(side=tk.RIGHT, fill=tk.Y)

        # Footer hints
        tk.Label(
            outer,
            text="Enter 立即播放  |  Ctrl+Enter 打开所在文件夹  |  ↑↓ 切换  |  支持多关键词/番号模糊搜  |  Esc 关闭",
            bg="#141820",
            fg="#64748b",
            font=("Microsoft YaHei UI", 8),
        ).pack(anchor=tk.W, pady=(8, 0))

        # Bindings
        self.query_var.trace_add("write", lambda *_a: self._update_results())
        self.entry.bind("<Down>", self._move_down)
        self.entry.bind("<Up>", self._move_up)
        self.entry.bind("<Return>", lambda _e: self._play_selected())
        self.entry.bind("<Control-Return>", lambda _e: self._reveal_selected())
        self.entry.bind("<Escape>", lambda _e: self.hide())
        self.entry.bind("<F5>", lambda _e: self._refresh_index())

        self.listbox.bind("<Double-Button-1>", lambda _e: self._play_selected())
        self.listbox.bind("<Return>", lambda _e: self._play_selected())
        self.listbox.bind("<Control-Return>", lambda _e: self._reveal_selected())
        self.listbox.bind("<Button-3>", self._on_right_click)
        self.listbox.bind("<Escape>", lambda _e: self.hide())
        w.bind("<FocusOut>", self._on_focus_out)

        self.win = w
        return w

    def toggle(self) -> None:
        if self._visible and self.win is not None and self.win.winfo_exists():
            self.hide()
        else:
            self.show()

    def show(self) -> None:
        w = self._ensure_window()
        win_w, win_h = 780, 450
        scr_w = self.root.winfo_screenwidth()
        scr_h = self.root.winfo_screenheight()
        x = max(20, (scr_w - win_w) // 2)
        y = max(40, int(scr_h * 0.16))
        w.geometry(f"{win_w}x{win_h}+{x}+{y}")
        w.deiconify()
        w.lift()
        self._visible = True

        self.query_var.set("")
        self._update_results()

        if self.entry is not None:
            self.entry.focus_force()
            self.entry.select_range(0, tk.END)

        # Auto-refresh stale index silently in background
        if self.index.is_stale(max_age_sec=300.0):
            self._refresh_index(silent=True)

    def hide(self) -> None:
        self._visible = False
        if self.win is not None and self.win.winfo_exists():
            self.win.withdraw()

    def _on_focus_out(self, _event: tk.Event) -> None:
        if not self._visible or self.win is None:
            return
        # Hide only if focus moved completely outside this popup window
        def check() -> None:
            if not self._visible or self.win is None or not self.win.winfo_exists():
                return
            focused = self.win.focus_get()
            if focused is None:
                self.hide()

        self.root.after(120, check)

    def _refresh_index(self, silent: bool = False) -> None:
        if not silent:
            self.meta_var.set("正在扫描片库索引...")

        def done(cnt: int, ms: float) -> None:
            def ui() -> None:
                self._update_results()
                self.meta_var.set(f"共索引 {cnt} 部视频（更新耗时 {ms:.0f} ms | {self.hotkey_label}）")

            self.root.after(0, ui)

        started = self.index.refresh_async(on_done=done)
        if not started and not silent:
            self.meta_var.set("索引正在后台更新中...")

    def _update_results(self) -> None:
        if self.listbox is None:
            return
        q = self.query_var.get()
        t0 = time.perf_counter()
        results = self.index.search(q, limit=80)
        ms = (time.perf_counter() - t0) * 1000.0
        self._shown_items = results

        self.listbox.delete(0, tk.END)
        for it in results:
            prefix = "🕒 " if it.get("is_recent") else "🎬 "
            folder = str(it.get("folder") or "")
            name = str(it.get("name") or "")
            sz = _format_size(int(it.get("size") or 0))
            dt = _format_mtime(float(it.get("mtime") or 0.0))
            folder_tag = f"[{folder}] " if folder else ""
            self.listbox.insert(tk.END, f" {prefix}{folder_tag}{name}   ({sz} · {dt})")

        if results:
            self.listbox.selection_set(0)
            self.listbox.activate(0)

        total = self.index.count()
        if q.strip():
            self.meta_var.set(f"匹配 {len(results)} / {total} 部（{ms:.1f} ms）")
        else:
            self.meta_var.set(f"最近播放 & 最新片库 · 共 {total} 部（{self.hotkey_label}）")

    def _move_down(self, _event: tk.Event) -> str:
        if self.listbox is None or not self._shown_items:
            return "break"
        sel = self.listbox.curselection()
        nxt = min(len(self._shown_items) - 1, (sel[0] + 1) if sel else 0)
        self.listbox.selection_clear(0, tk.END)
        self.listbox.selection_set(nxt)
        self.listbox.activate(nxt)
        self.listbox.see(nxt)
        return "break"

    def _move_up(self, _event: tk.Event) -> str:
        if self.listbox is None or not self._shown_items:
            return "break"
        sel = self.listbox.curselection()
        prv = max(0, (sel[0] - 1) if sel else 0)
        self.listbox.selection_clear(0, tk.END)
        self.listbox.selection_set(prv)
        self.listbox.activate(prv)
        self.listbox.see(prv)
        return "break"

    def _get_selected(self) -> Optional[Dict[str, Any]]:
        if self.listbox is None or not self._shown_items:
            return None
        sel = self.listbox.curselection()
        idx = sel[0] if sel else 0
        if 0 <= idx < len(self._shown_items):
            return self._shown_items[idx]
        return None

    def _play_selected(self) -> None:
        item = self._get_selected()
        if not item:
            return
        path_str = str(item.get("path") or "")
        if not path_str or not Path(path_str).exists():
            self._on_status(f"文件不存在或已移动：{path_str}")
            self._refresh_index()
            return
        exe = self.config_mgr.get_potplayer_exe()
        self.index.record_play(item)
        self.hide()
        try:
            subprocess.Popen(
                [exe, path_str],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            self._on_status(f"🎬 正在播放：{item.get('name')}")
        except Exception as e:
            self._on_status(f"启动 PotPlayer 播放失败：{e}")

    def _reveal_selected(self) -> None:
        item = self._get_selected()
        if not item:
            return
        path_str = str(item.get("path") or "")
        if not path_str:
            return
        self.hide()
        try:
            subprocess.Popen(["explorer.exe", "/select,", path_str])
        except Exception:
            pass

    def _on_right_click(self, event: tk.Event) -> None:
        if self.listbox is None:
            return
        idx = self.listbox.nearest(event.y)
        if 0 <= idx < len(self._shown_items):
            self.listbox.selection_clear(0, tk.END)
            self.listbox.selection_set(idx)
            self._reveal_selected()
