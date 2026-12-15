import ctypes
import os
import re
import shutil
import subprocess
import time
from ctypes import wintypes
from pathlib import Path
from typing import Optional, Tuple

from config import APP_DIR, ConfigManager
from providers import SUBTITLE_EXTS, clean_video_query, extract_subtitle_from_bytes

PLUGINS_DIR = APP_DIR / "plugins"
VIDEO_EXTS = {
    ".mp4", ".mkv", ".avi", ".wmv", ".mov", ".ts", ".m2ts",
    ".flv", ".webm", ".m4v", ".rmvb", ".rm", ".mpg", ".mpeg", ".iso",
}


def is_real_video_filename(raw_name: str) -> bool:
    """Return True only if raw_name looks like an actual video path/filename (not a search keyword)."""
    name = (raw_name or "").strip()
    if not name or re.match(r"^https?://", name, re.IGNORECASE):
        return False
    if "\\" in name or "/" in name:
        return True
    p = Path(name)
    return p.suffix.lower() in VIDEO_EXTS


def extract_video_stem(raw_name: str) -> str:
    """Extract clean video filename stem (without extension or PotPlayer suffix)."""
    name = (raw_name or "").strip()
    if not name or re.match(r"^https?://", name, re.IGNORECASE):
        return ""
    name = re.sub(r"\s*[-–—]\s*PotPlayer.*$", "", name, flags=re.IGNORECASE).strip()
    if "\\" in name or "/" in name:
        name = Path(name).name.strip()
    if not name or name.lower() in (
        "potplayer", "potplayer64", "potplayermini", "potplayermini64",
        "下载字幕", "字幕下载", "参数选项", "播放列表", "设备设置",
    ):
        return ""
    p = Path(name)
    if p.suffix.lower() in VIDEO_EXTS:
        stem = p.stem
    else:
        stem = name
    stem = re.sub(r'[\\/:*?"<>|]+', "_", stem).strip()
    return stem


def get_potplayer_dpl_video_path(config_mgr: ConfigManager, search_query: str = "") -> str:
    """Read current playing / matching real video path from PotPlayer's .dpl playlist."""
    pot_dir = Path(config_mgr.data.get("search", {}).get("potplayer_dir", r"C:\Program Files\DAUM\PotPlayer"))
    playlist_dir = pot_dir / "Playlist"
    if not playlist_dir.exists():
        return ""

    dpl_files = sorted(
        playlist_dir.glob("*.dpl"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    if not dpl_files:
        return ""

    q = (search_query or "").strip().lower()
    playname = ""
    entries: list[str] = []

    try:
        text = dpl_files[0].read_text(encoding="utf-8-sig", errors="replace")
    except Exception:
        return ""

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.lower().startswith("playname="):
            cand = line.split("=", 1)[1].strip()
            if is_real_video_filename(cand):
                playname = cand
        elif "*file*" in line:
            cand = line.split("*file*", 1)[1].strip()
            if is_real_video_filename(cand):
                entries.append(cand)

    if q:
        if playname and q in Path(playname).name.lower():
            return playname
        matches = [e for e in entries if q in Path(e).name.lower()]
        if len(matches) == 1:
            return matches[0]
        if matches and playname in matches:
            return playname
        if matches:
            return matches[0]

    return playname


def build_video_matched_subtitle_path(
    config_mgr: ConfigManager,
    ext: str,
    fallback_name: str,
    video_filename: str = "",
    search_query: str = "",
) -> Path:
    """Build output path in download_dir named after the current playing video."""
    out_dir = config_mgr.ensure_download_dir()
    clean_ext = (ext or "srt").lstrip(".").lower() or "srt"

    # 1) Live PotPlayer main window title (works when bridge runs in user desktop session)
    win_title = get_potplayer_window_title() or ""
    win_stem = extract_video_stem(win_title)

    # 2) Real video path/filename passed by PotPlayer plugin for THIS search
    param_stem = extract_video_stem(video_filename) if is_real_video_filename(video_filename) else ""

    # 3) PotPlayer playlist (.dpl) fallback (works even across desktop sessions)
    dpl_path = get_potplayer_dpl_video_path(config_mgr, search_query=search_query)
    dpl_stem = extract_video_stem(dpl_path) if dpl_path else ""

    stem = ""
    if win_stem and param_stem:
        if param_stem.lower().startswith(win_stem.lower()) and len(param_stem) >= len(win_stem):
            stem = param_stem
        else:
            stem = win_stem
    elif win_stem:
        stem = win_stem
    elif param_stem:
        stem = param_stem
    elif dpl_stem:
        stem = dpl_stem

    if stem:
        return out_dir / f"{stem}.{clean_ext}"
    return out_dir / fallback_name


def get_potplayer_window_title() -> Optional[str]:
    """Find the active PotPlayer main playback window title using Win32 EnumWindows."""
    if os.name != "nt":
        return None

    user32 = ctypes.windll.user32
    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    GW_OWNER = 4
    candidates: list[tuple[int, str]] = []

    ignored_titles = {
        "potplayer", "potplayer64", "potplayermini", "potplayermini64",
        "下载字幕", "字幕下载", "参数选项", "播放列表", "设备设置",
        "打开", "另存为", "subtitle download", "preferences",
    }

    def callback(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return True
        cls_buf = ctypes.create_unicode_buffer(128)
        user32.GetClassNameW(hwnd, cls_buf, 128)
        cls_name = cls_buf.value
        title_buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, title_buf, length + 1)
        title = title_buf.value.strip()
        if not title or title.lower() in ignored_titles:
            return True

        is_pot_class = "PotPlayer" in cls_name
        has_pot_suffix = bool(re.search(r"\s*[-–—]\s*PotPlayer", title, re.IGNORECASE))
        if not (is_pot_class or has_pot_suffix):
            return True

        owner = user32.GetWindow(hwnd, GW_OWNER)
        stem = extract_video_stem(title)
        if not stem:
            return True

        score = 0
        if owner == 0:
            score += 4
        if cls_name in ("PotPlayer64", "PotPlayer", "PotPlayerMini64", "PotPlayerMini"):
            score += 4
        elif is_pot_class:
            score += 2
        if has_pot_suffix:
            score += 3
        stripped = re.sub(r"\s*[-–—]\s*PotPlayer.*$", "", title, flags=re.IGNORECASE).strip()
        if Path(stripped).suffix.lower() in VIDEO_EXTS:
            score += 2
        candidates.append((score, title))
        return True

    user32.EnumWindows(WNDENUMPROC(callback), 0)
    if not candidates:
        return None
    candidates.sort(key=lambda x: x[0], reverse=True)
    return candidates[0][1]


def is_potplayer_running() -> bool:
    """Fast Win32 process snapshot check for PotPlayerMini64/PotPlayer64."""
    if os.name != "nt":
        return False
    TH32CS_SNAPPROCESS = 0x00000002
    INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    kernel32 = ctypes.windll.kernel32
    snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snap == INVALID_HANDLE_VALUE or not snap:
        return False
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        if not kernel32.Process32FirstW(snap, ctypes.byref(entry)):
            return False
        targets = {"potplayermini64.exe", "potplayer64.exe", "potplayermini.exe", "potplayer.exe"}
        while True:
            if entry.szExeFile.lower() in targets:
                return True
            if not kernel32.Process32NextW(snap, ctypes.byref(entry)):
                break
        return False
    finally:
        kernel32.CloseHandle(snap)


def stop_livestream_server() -> None:
    """Stop PotPlayer-LiveStream node process cleanly when auto-exiting with PotPlayer."""
    if os.name != "nt":
        return
    try:
        ps = (
            "Get-CimInstance Win32_Process -Filter \"Name='node.exe'\" | "
            "Where-Object { $_.CommandLine -like '*PotPlayer-LiveStream*server.js*' } | "
            "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
        )
        subprocess.Popen(
            ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception:
        pass


def get_current_playing_query() -> Tuple[str, str]:
    """Return (raw_window_title, cleaned_search_query)."""
    title = get_potplayer_window_title()
    if not title:
        return "", ""
    return title, clean_video_query(title)


def load_subtitle_in_potplayer(config_mgr: ConfigManager, subtitle_path: Path) -> Tuple[bool, str]:
    """Load a local subtitle file into the running PotPlayer instance."""
    exe = Path(config_mgr.get_potplayer_exe())
    if not exe.exists():
        return False, f"未找到 PotPlayer 可执行文件：{exe}"
    if not subtitle_path.exists():
        return False, f"字幕文件不存在：{subtitle_path}"

    target_path = subtitle_path
    if subtitle_path.suffix.lower() == ".zip":
        raw = subtitle_path.read_bytes()
        text, ext = extract_subtitle_from_bytes(raw, fallback_ext="srt")
        out_dir = config_mgr.ensure_download_dir()
        target_path = out_dir / f"{subtitle_path.stem}.{ext}"
        target_path.write_text(text, encoding="utf-8-sig")

    try:
        # In PotPlayer, opening a subtitle file with /current loads it onto the active video
        subprocess.Popen(
            [str(exe), "/current", str(target_path)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True, f"已加载字幕到 PotPlayer：{target_path.name}"
    except Exception as e:
        return False, f"调用 PotPlayer 失败：{e}"


def find_latest_downloaded_subtitle(max_age_minutes: int = 120) -> Optional[Path]:
    """Find the most recently modified subtitle or zip file in user's Downloads folder."""
    downloads = Path.home() / "Downloads"
    if not downloads.exists():
        return None
    now = time.time()
    cutoff = now - max_age_minutes * 60
    candidates = []
    valid_exts = SUBTITLE_EXTS + (".zip",)
    for p in downloads.iterdir():
        if not p.is_file():
            continue
        if p.suffix.lower() in valid_exts:
            mtime = p.stat().st_mtime
            if mtime >= cutoff:
                candidates.append((mtime, p))
    if not candidates:
        # Fallback: pick latest regardless of age
        for p in downloads.iterdir():
            if p.is_file() and p.suffix.lower() in SUBTITLE_EXTS:
                candidates.append((p.stat().st_mtime, p))
    if not candidates:
        return None
    candidates.sort(key=lambda x: x[0], reverse=True)
    return candidates[0][1]


def install_potplayer_plugins(config_mgr: ConfigManager) -> Tuple[bool, str]:
    """Install .as plugins into PotPlayer's Extension\\Subtitle\\{Translate,Search} directories."""
    pot_dir = Path(config_mgr.data.get("search", {}).get("potplayer_dir", r"C:\Program Files\DAUM\PotPlayer"))
    translate_dst = pot_dir / "Extension" / "Subtitle" / "Translate"
    search_dst = pot_dir / "Extension" / "Subtitle" / "Search"

    translate_src = PLUGINS_DIR / "SubtitleTranslate - DeepLX.as"
    search_src = PLUGINS_DIR / "SubtitleSearch - MultiSource.as"

    if not translate_src.exists() or not search_src.exists():
        return False, f"插件源文件缺失：{PLUGINS_DIR}"
    if not translate_dst.exists() or not search_dst.exists():
        return False, f"未找到 PotPlayer 插件目录：{pot_dir}\\Extension\\Subtitle"

    try:
        shutil.copy2(translate_src, translate_dst / translate_src.name)
        shutil.copy2(search_src, search_dst / search_src.name)
        return True, (
            f"插件已直接安装成功！\n"
            f"- {translate_dst / translate_src.name}\n"
            f"- {search_dst / search_src.name}\n"
            f"请重启 PotPlayer 使新插件生效。"
        )
    except PermissionError:
        # Request UAC elevation cleanly via PowerShell
        ps_cmd = (
            f"Copy-Item -LiteralPath '{translate_src}' -Destination '{translate_dst}' -Force; "
            f"Copy-Item -LiteralPath '{search_src}' -Destination '{search_dst}' -Force"
        )
        try:
            res = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-Command",
                    f"Start-Process powershell -Verb RunAs -Wait -ArgumentList '-NoProfile','-Command','{ps_cmd}'",
                ],
                capture_output=True,
                text=True,
                timeout=60,
            )
            if (translate_dst / translate_src.name).exists() and (search_dst / search_src.name).exists():
                return True, (
                    "已通过管理员权限完成插件安装！\n"
                    f"- {translate_dst / translate_src.name}\n"
                    f"- {search_dst / search_src.name}\n"
                    "请重启 PotPlayer 使新插件生效。"
                )
            return False, f"管理员复制未完成（可能已取消 UAC 弹窗）：{res.stderr.strip()}"
        except Exception as e:
            return False, f"触发管理员权限安装失败：{e}"
    except Exception as e:
        return False, f"安装插件失败：{e}"
