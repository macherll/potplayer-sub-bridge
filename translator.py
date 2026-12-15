import base64
import hashlib
import json
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from config import CACHE_DB_PATH, ConfigManager

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
INDEX_TRANSLATE_UA = "Index-Translate-Client/1.0"

_LLM_LANG_LABELS = {
    "ZH": "简体中文",
    "ZH-HANT": "繁体中文",
    "EN": "English",
    "EN-US": "English",
    "EN-GB": "English",
    "JA": "日语",
    "KO": "韩语",
    "FR": "法语",
    "DE": "德语",
    "ES": "西班牙语",
    "RU": "俄语",
}


def normalize_deepl_lang(lang: str, is_target: bool = False) -> str:
    if not lang:
        return "ZH" if is_target else "auto"
    raw = lang.strip().lower().replace("_", "-")
    if raw in ("auto", "detect", ""):
        return "ZH" if is_target else "auto"
    mapping = {
        "zh": "ZH",
        "zh-cn": "ZH",
        "zh-hans": "ZH",
        "zh-sg": "ZH",
        "zh-tw": "ZH-HANT" if is_target else "ZH",
        "zh-hant": "ZH-HANT" if is_target else "ZH",
        "zh-hk": "ZH-HANT" if is_target else "ZH",
        "chs": "ZH",
        "cht": "ZH-HANT" if is_target else "ZH",
        "en": "EN",
        "en-us": "EN-US" if is_target else "EN",
        "en-gb": "EN-GB" if is_target else "EN",
        "ja": "JA",
        "jp": "JA",
        "ko": "KO",
        "kr": "KO",
        "fr": "FR",
        "de": "DE",
        "es": "ES",
        "ru": "RU",
        "it": "IT",
        "pt": "PT-PT" if is_target else "PT",
        "pt-br": "PT-BR" if is_target else "PT",
        "nl": "NL",
        "pl": "PL",
        "tr": "TR",
        "uk": "UK",
        "ar": "AR",
        "id": "ID",
        "vi": "VI",
        "th": "TH",
    }
    if raw in mapping:
        return mapping[raw]
    return raw.upper()


class TranslationCache:
    def __init__(self, db_path: Path = CACHE_DB_PATH):
        self.db_path = db_path
        self._lock = threading.Lock()
        self.hits = 0
        self.misses = 0
        self._init_db()

    def _init_db(self) -> None:
        with self._lock:
            conn = sqlite3.connect(self.db_path)
            try:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS translations (
                        cache_key TEXT PRIMARY KEY,
                        result TEXT NOT NULL,
                        created_at REAL NOT NULL
                    )
                    """
                )
                conn.commit()
            finally:
                conn.close()

    @staticmethod
    def _make_key(text: str, src: str, dst: str) -> str:
        raw = f"{src}|{dst}|{text}".encode("utf-8")
        return hashlib.sha256(raw).hexdigest()

    def get(self, text: str, src: str, dst: str) -> Optional[str]:
        key = self._make_key(text, src, dst)
        with self._lock:
            conn = sqlite3.connect(self.db_path)
            try:
                row = conn.execute(
                    "SELECT result FROM translations WHERE cache_key = ?", (key,)
                ).fetchone()
                if row:
                    self.hits += 1
                    return row[0]
                self.misses += 1
                return None
            finally:
                conn.close()

    def put(self, text: str, src: str, dst: str, result: str) -> None:
        key = self._make_key(text, src, dst)
        with self._lock:
            conn = sqlite3.connect(self.db_path)
            try:
                conn.execute(
                    "INSERT OR REPLACE INTO translations(cache_key, result, created_at) VALUES (?, ?, ?)",
                    (key, result, time.time()),
                )
                conn.commit()
            finally:
                conn.close()

    def clear(self) -> int:
        with self._lock:
            conn = sqlite3.connect(self.db_path)
            try:
                cur = conn.execute("DELETE FROM translations")
                conn.commit()
                self.hits = 0
                self.misses = 0
                return cur.rowcount
            finally:
                conn.close()

    def count(self) -> int:
        with self._lock:
            conn = sqlite3.connect(self.db_path)
            try:
                row = conn.execute("SELECT COUNT(*) FROM translations").fetchone()
                return int(row[0]) if row else 0
            finally:
                conn.close()


class TranslatorService:
    def __init__(self, config_mgr: ConfigManager):
        self.config_mgr = config_mgr
        self.cache = TranslationCache()
        self._node_stats_lock = threading.Lock()
        self._node_latency_ms: Dict[str, float] = {}

    def _call_single_deeplx(
        self, url: str, text: str, src: str, dst: str, token: str, timeout: float
    ) -> Tuple[bool, str, str, float]:
        t0 = time.perf_counter()
        target_url = url
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
            if "token=" not in target_url and "/translate" in target_url:
                # Some DeepLX deployments read Authorization header; others accept ?token=
                # Keep URL clean unless server rejects; Authorization header is standard.
                pass

        payload: Dict[str, str] = {
            "text": text,
            "target_lang": dst,
        }
        if src and src.lower() != "auto":
            payload["source_lang"] = src
        else:
            payload["source_lang"] = "auto"

        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(target_url, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
            elapsed = (time.perf_counter() - t0) * 1000.0
            parsed = json.loads(raw)
            translated = self._extract_deeplx_text(parsed)
            if translated:
                with self._node_stats_lock:
                    self._node_latency_ms[url] = elapsed
                return True, translated, url, elapsed
            return False, f"Empty/error response from {url}: {raw[:160]}", url, elapsed
        except urllib.error.HTTPError as e:
            elapsed = (time.perf_counter() - t0) * 1000.0
            err_body = ""
            try:
                err_body = e.read().decode("utf-8", errors="replace")[:160]
            except Exception:
                pass
            # Retry once with ?token= if 401/403 and token provided
            if token and e.code in (401, 403) and "token=" not in target_url:
                sep = "&" if "?" in target_url else "?"
                retry_url = f"{target_url}{sep}token={urllib.parse.quote(token)}"
                try:
                    req2 = urllib.request.Request(retry_url, data=body, headers=headers, method="POST")
                    with urllib.request.urlopen(req2, timeout=timeout) as resp2:
                        raw2 = resp2.read().decode("utf-8", errors="replace")
                    elapsed2 = (time.perf_counter() - t0) * 1000.0
                    translated2 = self._extract_deeplx_text(json.loads(raw2))
                    if translated2:
                        with self._node_stats_lock:
                            self._node_latency_ms[url] = elapsed2
                        return True, translated2, url, elapsed2
                except Exception:
                    pass
            return False, f"HTTP {e.code} ({url}): {err_body}", url, elapsed
        except Exception as e:
            elapsed = (time.perf_counter() - t0) * 1000.0
            return False, f"{type(e).__name__} ({url}): {e}", url, elapsed

    @staticmethod
    def _extract_deeplx_text(parsed: object) -> str:
        if not isinstance(parsed, dict):
            return ""
        # Standard DeepLX: {"code": 200, "data": "你好"}
        data = parsed.get("data")
        if isinstance(data, str) and data.strip():
            code = parsed.get("code", 200)
            if code in (200, 0, "200", None):
                return data.strip()
        # Official DeepL v2 format: {"translations": [{"text": "..."}]}
        translations = parsed.get("translations")
        if isinstance(translations, list) and translations:
            texts = [
                item.get("text", "")
                for item in translations
                if isinstance(item, dict) and isinstance(item.get("text"), str)
            ]
            joined = "\n".join(t for t in texts if t)
            if joined.strip():
                return joined.strip()
        # LibreTranslate / generic fallback
        for key in ("translatedText", "translation", "result"):
            val = parsed.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        return ""

    def _call_openai(
        self, text: str, src: str, dst: str, timeout: float
    ) -> Tuple[bool, str, str, float]:
        t0 = time.perf_counter()
        tcfg = self.config_mgr.data.get("translate", {})
        base_url = str(tcfg.get("openai_base_url", "")).strip().rstrip("/")
        api_key = str(tcfg.get("openai_api_key", "")).strip()
        model = str(tcfg.get("openai_model", "Index-Translate-9B")).strip() or "Index-Translate-9B"
        if not base_url:
            return False, "未配置 OpenAI 兼容 / Index-Translate 接口地址", "openai", 0.0

        endpoint = base_url if base_url.endswith("/chat/completions") else f"{base_url}/chat/completions"
        is_index_translate = (
            "index-translate.bilibili.com" in base_url.lower()
            or "index-translate" in model.lower()
        )
        headers = {
            "Content-Type": "application/json",
            "User-Agent": INDEX_TRANSLATE_UA if is_index_translate else USER_AGENT,
        }
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        target_label = _LLM_LANG_LABELS.get(dst, dst)
        sys_prompt = (
            f"You are a professional subtitle translator. Translate the user text into {target_label}. "
            "Output ONLY the translation without explanation, notes, or extra quotes."
        )
        payload: Dict[str, object] = {
            "model": model,
            "temperature": 0.2,
            "stream": False,
            "messages": [
                {"role": "system", "content": sys_prompt},
                {"role": "user", "content": text},
            ],
        }
        if is_index_translate:
            payload["chat_template_kwargs"] = {"enable_thinking": False}

        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        last_err = ""
        for attempt in range(2):
            req = urllib.request.Request(
                endpoint,
                data=body,
                headers=headers,
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    raw = resp.read().decode("utf-8", errors="replace")
                elapsed = (time.perf_counter() - t0) * 1000.0
                parsed = json.loads(raw)
                content = (
                    parsed.get("choices", [{}])[0]
                    .get("message", {})
                    .get("content", "")
                )
                if isinstance(content, str):
                    content = re.sub(r"<think>[\s\S]*?</think>\s*", "", content).strip()
                else:
                    content = ""
                if content:
                    return True, content, f"{model} @ {endpoint}", elapsed
                return False, f"翻译接口返回为空: {raw[:160]}", endpoint, elapsed
            except urllib.error.HTTPError as e:
                err_body = ""
                try:
                    err_body = e.read().decode("utf-8", errors="replace")[:180]
                except Exception:
                    pass
                last_err = f"HTTP {e.code} ({endpoint}): {err_body}"
                if e.code in (429, 503) and attempt == 0:
                    time.sleep(0.6)
                    continue
                elapsed = (time.perf_counter() - t0) * 1000.0
                return False, last_err, endpoint, elapsed
            except Exception as e:
                elapsed = (time.perf_counter() - t0) * 1000.0
                return False, f"{type(e).__name__} ({endpoint}): {e}", endpoint, elapsed

        elapsed = (time.perf_counter() - t0) * 1000.0
        return False, last_err or "翻译请求失败", endpoint, elapsed

    def translate(
        self,
        text: str,
        source_lang: str = "auto",
        target_lang: str = "zh",
        override_urls: Optional[List[str]] = None,
        override_token: Optional[str] = None,
        use_cache: bool = True,
    ) -> Dict[str, object]:
        cleaned = (text or "").strip()
        if not cleaned:
            return {"ok": True, "text": "", "cached": False, "latency_ms": 0.0, "node": ""}

        src = normalize_deepl_lang(source_lang, is_target=False)
        dst = normalize_deepl_lang(target_lang, is_target=True)
        tcfg = self.config_mgr.data.get("translate", {})
        cache_enabled = bool(tcfg.get("cache_enabled", True)) and use_cache

        if cache_enabled:
            cached_val = self.cache.get(cleaned, src, dst)
            if cached_val is not None:
                return {
                    "ok": True,
                    "text": cached_val,
                    "cached": True,
                    "latency_ms": 0.2,
                    "node": "cache",
                }

        provider = str(tcfg.get("provider", "deeplx")).lower()
        timeout = float(tcfg.get("timeout", 8.0))

        if provider == "openai" and not override_urls:
            ok, out, node, ms = self._call_openai(cleaned, src, dst, timeout)
            if ok:
                if cache_enabled:
                    self.cache.put(cleaned, src, dst, out)
                return {"ok": True, "text": out, "cached": False, "latency_ms": round(ms, 1), "node": node}
            return {"ok": False, "error": out, "text": "", "latency_ms": round(ms, 1), "node": node}

        urls = override_urls if override_urls else self.config_mgr.get_deeplx_urls()
        token = override_token if override_token is not None else str(tcfg.get("deeplx_token", "")).strip()

        if not urls:
            return {
                "ok": False,
                "error": "未配置 DeepLX 接口地址，请在桌面端“实时翻译配置”中填写。",
                "text": "",
                "latency_ms": 0.0,
                "node": "",
            }

        # Sort URLs by previously observed latency (fastest first), then race up to 5 concurrently
        with self._node_stats_lock:
            sorted_urls = sorted(urls, key=lambda u: self._node_latency_ms.get(u, 99999.0))

        if len(sorted_urls) == 1:
            ok, out, node, ms = self._call_single_deeplx(sorted_urls[0], cleaned, src, dst, token, timeout)
            if ok:
                if cache_enabled:
                    self.cache.put(cleaned, src, dst, out)
                return {"ok": True, "text": out, "cached": False, "latency_ms": round(ms, 1), "node": node}
            return {"ok": False, "error": out, "text": "", "latency_ms": round(ms, 1), "node": node}

        race_urls = sorted_urls[:6]
        errors: List[str] = []
        executor = ThreadPoolExecutor(max_workers=len(race_urls))
        futures = {
            executor.submit(self._call_single_deeplx, u, cleaned, src, dst, token, timeout): u
            for u in race_urls
        }
        pending = set(futures.keys())
        winner = None
        try:
            while pending:
                done, pending = wait(pending, return_when=FIRST_COMPLETED)
                for fut in done:
                    ok, out, node, ms = fut.result()
                    if ok:
                        winner = (out, node, ms)
                        break
                    else:
                        errors.append(out)
                if winner is not None:
                    break
        finally:
            executor.shutdown(wait=False, cancel_futures=True)

        if winner is not None:
            out, node, ms = winner
            if cache_enabled:
                self.cache.put(cleaned, src, dst, out)
            return {
                "ok": True,
                "text": out,
                "cached": False,
                "latency_ms": round(ms, 1),
                "node": node,
            }

        return {
            "ok": False,
            "error": " ; ".join(errors[:3]) or "所有 DeepLX 节点均不可用",
            "text": "",
            "latency_ms": 0.0,
            "node": "",
        }

    def translate_image(
        self,
        image_bytes: bytes,
        mime_type: str = "image/jpeg",
        target_lang: str = "zh",
        use_cache: bool = True,
    ) -> Dict[str, object]:
        """Translate text inside an image using a multimodal OpenAI-compatible VLM (default Bilibili Index-Translate-9B)."""
        if not image_bytes:
            return {"ok": False, "error": "截图内容为空", "text": "", "latency_ms": 0.0, "node": ""}

        dst = normalize_deepl_lang(target_lang, is_target=True)
        tcfg = self.config_mgr.data.get("translate", {})
        cache_enabled = bool(tcfg.get("cache_enabled", True)) and use_cache
        img_hash_key = f"img:{hashlib.sha256(image_bytes).hexdigest()}"

        if cache_enabled:
            cached_val = self.cache.get(img_hash_key, "img", dst)
            if cached_val is not None:
                return {
                    "ok": True,
                    "text": cached_val,
                    "cached": True,
                    "latency_ms": 0.2,
                    "node": "cache",
                }

        base_url = str(tcfg.get("openai_base_url", "")).strip().rstrip("/")
        api_key = str(tcfg.get("openai_api_key", "")).strip()
        screenshot_model = str(tcfg.get("screenshot_model", "Index-Translate-9B")).strip() or "Index-Translate-9B"
        timeout = max(15.0, float(tcfg.get("timeout", 12.0)))

        # Default to Bilibili Index-Translate multimodal endpoint unless user points to a local VLM or custom Index-Translate
        if not base_url or ("index-translate.bilibili.com" not in base_url.lower() and "127.0.0.1" not in base_url.lower() and "localhost" not in base_url.lower() and "index-translate" not in screenshot_model.lower()):
            base_url = "https://index-translate.bilibili.com/v1"
            api_key = ""
        elif "index-translate.bilibili.com" in base_url.lower():
            api_key = ""

        endpoint = base_url if base_url.endswith("/chat/completions") else f"{base_url}/chat/completions"
        is_index_translate = (
            "index-translate.bilibili.com" in base_url.lower()
            or "index-translate" in screenshot_model.lower()
        )
        headers = {
            "Content-Type": "application/json",
            "User-Agent": INDEX_TRANSLATE_UA if is_index_translate else USER_AGENT,
        }
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        target_label = _LLM_LANG_LABELS.get(dst, dst)
        prompt = (
            f"请将图片中的所有外语文字（包括对话、选项、菜单、界面文字）准确翻译为{target_label}，"
            "保留原有换行与选项结构，只输出中文译文，不要添加额外解释。"
        )
        b64 = base64.b64encode(image_bytes).decode("ascii")
        payload: Dict[str, object] = {
            "model": screenshot_model,
            "temperature": 0.2,
            "stream": False,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {"type": "image_url", "image_url": {"url": f"data:{mime_type};base64,{b64}"}},
                    ],
                }
            ],
        }
        if is_index_translate:
            payload["chat_template_kwargs"] = {"enable_thinking": False}

        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        t0 = time.perf_counter()
        last_err = ""
        for attempt in range(2):
            req = urllib.request.Request(endpoint, data=body, headers=headers, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    raw = resp.read().decode("utf-8", errors="replace")
                elapsed = (time.perf_counter() - t0) * 1000.0
                parsed = json.loads(raw)
                content = (
                    parsed.get("choices", [{}])[0]
                    .get("message", {})
                    .get("content", "")
                )
                if isinstance(content, str):
                    content = re.sub(r"<think>[\s\S]*?</think>\s*", "", content).strip()
                else:
                    content = ""
                if content:
                    if cache_enabled:
                        self.cache.put(img_hash_key, "img", dst, content)
                    return {
                        "ok": True,
                        "text": content,
                        "cached": False,
                        "latency_ms": round(elapsed, 1),
                        "node": screenshot_model,
                    }
                return {
                    "ok": False,
                    "error": f"多模态接口返回为空: {raw[:160]}",
                    "text": "",
                    "latency_ms": round(elapsed, 1),
                    "node": screenshot_model,
                }
            except urllib.error.HTTPError as e:
                err_body = ""
                try:
                    err_body = e.read().decode("utf-8", errors="replace")[:180]
                except Exception:
                    pass
                last_err = f"HTTP {e.code} ({endpoint}): {err_body}"
                if e.code in (429, 503) and attempt == 0:
                    time.sleep(0.6)
                    continue
                elapsed = (time.perf_counter() - t0) * 1000.0
                return {"ok": False, "error": last_err, "text": "", "latency_ms": round(elapsed, 1), "node": screenshot_model}
            except Exception as e:
                elapsed = (time.perf_counter() - t0) * 1000.0
                return {
                    "ok": False,
                    "error": f"{type(e).__name__} ({endpoint}): {e}",
                    "text": "",
                    "latency_ms": round(elapsed, 1),
                    "node": screenshot_model,
                }

        elapsed = (time.perf_counter() - t0) * 1000.0
        return {"ok": False, "error": last_err or "截屏翻译失败", "text": "", "latency_ms": round(elapsed, 1), "node": screenshot_model}
