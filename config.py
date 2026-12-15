import json
import os
from pathlib import Path
from typing import Any, Dict, List

APP_DIR = Path(__file__).resolve().parent
CONFIG_PATH = APP_DIR / "config.json"
CACHE_DB_PATH = APP_DIR / "translation_cache.db"
DEFAULT_DOWNLOAD_DIR = str(Path.home() / "Downloads" / "PotPlayerSubtitles")
DEFAULT_POTPLAYER_DIR = r"C:\Program Files\DAUM\PotPlayer"

DEFAULT_CONFIG: Dict[str, Any] = {
    "configured": False,
    "auto_exit_with_potplayer": False,
    "server_host": "127.0.0.1",
    "server_port": 18960,
    "translate": {
        "provider": "openai",
        "deeplx_urls": [
            "http://127.0.0.1:62155/translate",
        ],
        "deeplx_token": "",
        "timeout": 12.0,
        "cache_enabled": True,
        "openai_base_url": "https://index-translate.bilibili.com/v1",
        "openai_api_key": "",
        "openai_model": "Index-Translate-9B",
        "screenshot_model": "Index-Translate-9B",
        "screenshot_hotkey": "Alt+Q",
        "screenshot_repeat_hotkey": "Alt+W",
    },
    "search": {
        "enabled_sources": [
            "xunlei",
            "subtitlecat",
            "assrt",
            "subdl",
            "opensubtitles",
            "subhd",
        ],
        "assrt_token": "",
        "subdl_api_key": "",
        "opensubtitles_api_key": "",
        "preferred_langs": ["zh-CN", "zh-TW", "zh", "en"],
        "download_dir": DEFAULT_DOWNLOAD_DIR,
        "potplayer_dir": DEFAULT_POTPLAYER_DIR,
    },
    "library": {
        "video_dirs": [],
        "quick_search_hotkey": "Ctrl+Alt+F",
    },
}


def _deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    result = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(result.get(k), dict):
            result[k] = _deep_merge(result[k], v)
        else:
            result[k] = v
    return result


class ConfigManager:
    def __init__(self, path: Path = CONFIG_PATH):
        self.path = path
        self._data: Dict[str, Any] = self.load()

    def load(self) -> Dict[str, Any]:
        if self.path.exists():
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    self._data = _deep_merge(DEFAULT_CONFIG, raw)
                    return self._data
            except Exception:
                pass
        self._data = json.loads(json.dumps(DEFAULT_CONFIG))
        return self._data

    def save(self, data: Dict[str, Any] | None = None) -> None:
        if data is not None:
            self._data = _deep_merge(DEFAULT_CONFIG, data)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(
            json.dumps(self._data, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    @property
    def data(self) -> Dict[str, Any]:
        return self._data

    def get_deeplx_urls(self) -> List[str]:
        urls = self._data.get("translate", {}).get("deeplx_urls", [])
        cleaned = []
        for u in urls:
            s = str(u).strip()
            if not s:
                continue
            if not s.startswith("http://") and not s.startswith("https://"):
                s = "http://" + s
            if not s.rstrip("/").endswith("/translate") and "/v2/translate" not in s:
                # Keep custom routes if path already specified, otherwise append /translate
                from urllib.parse import urlparse

                parsed = urlparse(s)
                if parsed.path in ("", "/"):
                    s = s.rstrip("/") + "/translate"
            cleaned.append(s)
        return cleaned

    def update_deeplx_from_plugin(self, url_text: str, token: str = "") -> None:
        raw_lines = [line.strip() for line in url_text.replace(";", "\n").replace(",", "\n").splitlines() if line.strip()]
        if raw_lines:
            self._data["translate"]["deeplx_urls"] = raw_lines
        if token is not None:
            self._data["translate"]["deeplx_token"] = token.strip()
        self._data["configured"] = True
        self.save()

    def get_potplayer_exe(self) -> str:
        pot_dir = Path(self._data.get("search", {}).get("potplayer_dir", DEFAULT_POTPLAYER_DIR))
        for name in ("PotPlayerMini64.exe", "PotPlayer64.exe", "PotPlayerMini.exe", "PotPlayer.exe"):
            candidate = pot_dir / name
            if candidate.exists():
                return str(candidate)
        return str(pot_dir / "PotPlayerMini64.exe")

    def ensure_download_dir(self) -> Path:
        raw = str(self._data.get("search", {}).get("download_dir", "") or "").strip()
        d = Path(raw) if raw else Path(DEFAULT_DOWNLOAD_DIR)
        d.mkdir(parents=True, exist_ok=True)
        return d
