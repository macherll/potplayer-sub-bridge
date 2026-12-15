import gzip
import html
import io
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from config import ConfigManager

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

SUBTITLE_EXTS = (".srt", ".ass", ".ssa", ".vtt", ".sub")


@dataclass
class SubtitleItem:
    id: str
    source: str
    source_label: str
    title: str
    file_name: str
    lang: str
    language: str
    fmt: str
    download_url: str = ""
    page_url: str = ""
    direct_download: bool = True
    extra: Optional[Dict[str, str]] = None

    def to_api_dict(self) -> Dict[str, object]:
        d = asdict(self)
        d["fileName"] = self.file_name
        d["format"] = self.fmt
        return d


def clean_video_query(raw_name: str) -> str:
    """Turn a raw video filename or PotPlayer window title into a clean searchable query."""
    if not raw_name:
        return ""
    name = raw_name.strip()
    # Strip PotPlayer window suffix if present
    name = re.sub(r"\s*[-–—]\s*PotPlayer.*$", "", name, flags=re.IGNORECASE).strip()
    # Strip directory path if present
    if "\\" in name or "/" in name:
        name = os.path.basename(name)
    # Strip common video extension
    name = re.sub(
        r"\.(mp4|mkv|avi|wmv|mov|flv|ts|m2ts|rmvb|webm|m4v|iso|mpg|mpeg)$",
        "",
        name,
        flags=re.IGNORECASE,
    )
    # Detect JAV-style code first (e.g., SSIS-001, ABP-123, FC2-PPV-1234567)
    fc2 = re.search(r"(FC2[-_\s]?PPV[-_\s]?\d{5,8})", name, flags=re.IGNORECASE)
    if fc2:
        return re.sub(r"[-_\s]+", "-", fc2.group(1).upper())
    jav = re.search(r"\b([A-Za-z]{2,6}[-_]\d{2,5})\b", name)
    if jav and len(name) <= 45:
        return jav.group(1).upper().replace("_", "-")

    # Clean common scene release noise
    cleaned = re.sub(r"\[[^\]]*\]", " ", name)
    cleaned = re.sub(r"【[^】]*】", " ", cleaned)
    cleaned = re.sub(
        r"\b(2160p|1080p|720p|480p|4k|uhd|hdr|hdr10|dv|bluray|blu-ray|bdrip|brrip|"
        r"web-dl|webdl|webrip|hdtv|remux|x264|x265|h264|h265|hevc|av1|10bit|8bit|"
        r"aac|ac3|dts|ddp5\.1|atmos|truehd|flac|mp3|chs|cht|eng|jpn|sub|uncensored|"
        r"hhd800\.com|@[\w.-]+)\b",
        " ",
        cleaned,
        flags=re.IGNORECASE,
    )
    cleaned = cleaned.replace(".", " ").replace("_", " ")
    # Remove trailing release group tags like "-SPARKS" or "-FGT"
    cleaned = re.sub(r"\s+-[A-Za-z0-9]{2,15}$", "", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" -_")
    return cleaned or name


def decode_subtitle_bytes(raw: bytes) -> str:
    """Decode subtitle bytes from common CJK/Unicode encodings to UTF-8 string."""
    if not raw:
        return ""
    if raw[:2] == b"\x1f\x8b":
        try:
            raw = gzip.decompress(raw)
        except Exception:
            pass
    for enc in ("utf-8-sig", "utf-8", "utf-16", "gb18030", "big5", "shift_jis", "euc-kr", "latin-1"):
        try:
            text = raw.decode(enc)
            return text
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def extract_subtitle_from_bytes(raw: bytes, fallback_ext: str = "srt") -> Tuple[str, str]:
    """Return (utf8_text, ext). Automatically unpacks ZIP or GZIP archives."""
    if raw[:4] == b"PK\x03\x04":
        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as zf:
                candidates = []
                for info in zf.infolist():
                    if info.is_dir():
                        continue
                    fname = info.filename
                    low = fname.lower()
                    if any(low.endswith(ext) for ext in SUBTITLE_EXTS):
                        score = 0
                        if any(k in low for k in ("zh", "chs", "sc", "gb", "简", "中")):
                            score += 50
                        elif any(k in low for k in ("cht", "tc", "big5", "繁")):
                            score += 40
                        elif "en" in low:
                            score += 20
                        if low.endswith(".ass"):
                            score += 10
                        elif low.endswith(".srt"):
                            score += 8
                        candidates.append((score, info.file_size, info))
                if candidates:
                    candidates.sort(key=lambda x: (x[0], x[1]), reverse=True)
                    best = candidates[0][2]
                    ext = Path(best.filename).suffix.lstrip(".").lower() or fallback_ext
                    data = zf.read(best)
                    return decode_subtitle_bytes(data), ext
        except Exception:
            pass
    return decode_subtitle_bytes(raw), fallback_ext


def _http_get(url: str, headers: Optional[Dict[str, str]] = None, timeout: float = 10.0) -> bytes:
    h = {"User-Agent": USER_AGENT}
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def _http_post_json(
    url: str, payload: Dict[str, object], headers: Optional[Dict[str, str]] = None, timeout: float = 10.0
) -> bytes:
    h = {
        "User-Agent": USER_AGENT,
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    if headers:
        h.update(headers)
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=h,
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def _encode_url_path(url: str) -> str:
    parsed = urllib.parse.urlsplit(url)
    encoded_path = urllib.parse.quote(urllib.parse.unquote(parsed.path), safe="/:@!$&'()*+,;=-._~")
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, encoded_path, parsed.query, parsed.fragment))


class SubtitleAggregator:
    def __init__(self, config_mgr: ConfigManager):
        self.config_mgr = config_mgr
        self._lock = threading.Lock()
        self._item_store: Dict[str, Tuple[float, SubtitleItem]] = {}

    def _register(self, item: SubtitleItem) -> SubtitleItem:
        now = time.time()
        with self._lock:
            self._item_store[item.id] = (now, item)
            # Prune items older than 30 minutes
            if len(self._item_store) > 500:
                cutoff = now - 1800
                stale = [k for k, (ts, _) in self._item_store.items() if ts < cutoff]
                for k in stale:
                    self._item_store.pop(k, None)
        return item

    def get_item(self, item_id: str) -> Optional[SubtitleItem]:
        with self._lock:
            entry = self._item_store.get(item_id)
            return entry[1] if entry else None

    # ---- Provider 1: 迅雷字幕库 ----
    def _search_xunlei(self, query: str) -> List[SubtitleItem]:
        url = f"https://api-shoulei-ssl.xunlei.com/oracle/subtitle?name={urllib.parse.quote(query)}"
        raw = _http_get(url, timeout=8.0)
        data = json.loads(raw.decode("utf-8", errors="replace"))
        items: List[SubtitleItem] = []
        for row in (data.get("data") or [])[:25]:
            dl_url = str(row.get("url") or "").strip()
            if not dl_url:
                continue
            ext = str(row.get("ext") or "srt").lower().lstrip(".")
            name = str(row.get("name") or row.get("simple_name") or query).strip()
            langs = row.get("languages") or []
            lang_label = "/".join(str(x) for x in langs) if isinstance(langs, list) and langs else "中文"
            lang_code = "zh" if any("简" in l or "繁" in l or "中" in l for l in langs) else "zh"
            item = SubtitleItem(
                id=f"xl_{uuid.uuid4().hex[:10]}",
                source="xunlei",
                source_label="迅雷字幕库",
                title=f"[迅雷] {name}",
                file_name=name if name.lower().endswith(f".{ext}") else f"{name}.{ext}",
                lang=lang_label,
                language=lang_code,
                fmt=ext or "srt",
                download_url=dl_url,
                direct_download=True,
            )
            items.append(self._register(item))
        return items

    # ---- Provider 2: SubtitleCat ----
    def _search_subtitlecat(self, query: str) -> List[SubtitleItem]:
        search_url = f"https://www.subtitlecat.com/index.php?search={urllib.parse.quote(query)}"
        html_text = _http_get(search_url, timeout=10.0).decode("utf-8", errors="replace")
        matches = re.findall(r'href="(subs/[^"]+\.html)"[^>]*>([^<]+)<', html_text)
        seen_pages = set()
        pages: List[Tuple[str, str]] = []
        for href, title in matches:
            if href not in seen_pages:
                seen_pages.add(href)
                pages.append((href, html.unescape(title).strip()))
            if len(pages) >= 5:
                break

        items: List[SubtitleItem] = []
        preferred = ("zh-CN", "zh-TW", "en")

        def fetch_detail(href: str, title: str) -> List[SubtitleItem]:
            page_url = f"https://www.subtitlecat.com/{href.lstrip('/')}"
            detail_html = _http_get(page_url, timeout=10.0).decode("utf-8", errors="replace")
            dl_links = dict(re.findall(r'<a[^>]+id="download_([^"]+)"[^>]+href="([^"]+)"', detail_html))
            sub_items: List[SubtitleItem] = []

            for lang_code in preferred:
                if lang_code in dl_links:
                    dl_href = dl_links[lang_code]
                    full_dl = _encode_url_path(urllib.parse.urljoin("https://www.subtitlecat.com/", dl_href))
                    lang_name = {"zh-CN": "简体中文", "zh-TW": "繁体中文", "en": "English"}.get(lang_code, lang_code)
                    iso = "zh" if lang_code.startswith("zh") else "en"
                    fname = f"{title}-{lang_code}.srt"
                    sub_items.append(
                        SubtitleItem(
                            id=f"sc_{uuid.uuid4().hex[:10]}",
                            source="subtitlecat",
                            source_label="SubtitleCat",
                            title=f"[SubtitleCat] {title} ({lang_name})",
                            file_name=fname,
                            lang=lang_name,
                            language=iso,
                            fmt="srt",
                            download_url=full_dl,
                            page_url=page_url,
                            direct_download=True,
                        )
                    )

            # Also expose original subtitle (-orig.srt) so user can pair with DeepLX real-time translate
            orig_match = re.search(
                r"translate_from_server_folder\([^,]+,\s*'([^']+)',\s*'([^']+)'\)",
                detail_html,
            )
            if orig_match:
                orig_file, folder = orig_match.group(1), orig_match.group(2)
                orig_url = _encode_url_path(
                    urllib.parse.urljoin("https://www.subtitlecat.com/", f"{folder.rstrip('/')}/{orig_file}")
                )
                sub_items.append(
                    SubtitleItem(
                        id=f"sc_{uuid.uuid4().hex[:10]}",
                        source="subtitlecat",
                        source_label="SubtitleCat",
                        title=f"[SubtitleCat] {title} (原文字幕/可实时翻译)",
                        file_name=orig_file,
                        lang="原文(Orig)",
                        language="en",
                        fmt="srt",
                        download_url=orig_url,
                        page_url=page_url,
                        direct_download=True,
                    )
                )
            return sub_items

        with ThreadPoolExecutor(max_workers=5) as ex:
            futs = [ex.submit(fetch_detail, href, title) for href, title in pages]
            for f in as_completed(futs):
                try:
                    for item in f.result():
                        items.append(self._register(item))
                except Exception:
                    continue
        return items

    # ---- Provider 3: 伪射手 Assrt ----
    def _search_assrt(self, query: str) -> List[SubtitleItem]:
        token = str(self.config_mgr.data.get("search", {}).get("assrt_token", "")).strip()
        if not token:
            return []
        url = (
            f"https://api.assrt.net/v1/sub/search?token={urllib.parse.quote(token)}"
            f"&q={urllib.parse.quote(query)}&cnt=15&pos=0"
        )
        data = json.loads(_http_get(url, timeout=10.0).decode("utf-8", errors="replace"))
        subs = data.get("sub", {}).get("subs") or []
        items: List[SubtitleItem] = []
        for s in subs[:15]:
            sub_id = str(s.get("id") or "")
            if not sub_id:
                continue
            name = str(s.get("native_name") or s.get("videoname") or query).strip()
            lang_desc = ""
            lang_obj = s.get("lang")
            if isinstance(lang_obj, dict):
                lang_desc = str(lang_obj.get("desc") or "中文")
            subtype = str(s.get("subtype") or "srt").lower()
            fmt = "ass" if "ass" in subtype else "srt"
            item = SubtitleItem(
                id=f"as_{uuid.uuid4().hex[:10]}",
                source="assrt",
                source_label="伪射手(Assrt)",
                title=f"[伪射手] {name}",
                file_name=f"{name}.{fmt}",
                lang=lang_desc or "中文",
                language="zh",
                fmt=fmt,
                page_url=f"https://assrt.net/xml/sub/{sub_id[:3]}/{sub_id}.xml",
                direct_download=True,
                extra={"assrt_id": sub_id},
            )
            items.append(self._register(item))
        return items

    def _download_assrt(self, item: SubtitleItem) -> Tuple[str, str]:
        token = str(self.config_mgr.data.get("search", {}).get("assrt_token", "")).strip()
        sub_id = (item.extra or {}).get("assrt_id", "")
        detail_url = (
            f"https://api.assrt.net/v1/sub/detail?token={urllib.parse.quote(token)}&id={urllib.parse.quote(sub_id)}"
        )
        data = json.loads(_http_get(detail_url, timeout=10.0).decode("utf-8", errors="replace"))
        subs = data.get("sub", {}).get("subs") or []
        if not subs:
            raise RuntimeError("伪射手详情为空")
        detail = subs[0]
        # Prefer direct filelist entries (srt/ass) over archive
        filelist = detail.get("filelist") or []
        best_url = ""
        best_ext = item.fmt
        for f in filelist:
            f_name = str(f.get("f") or "").lower()
            f_url = str(f.get("url") or "")
            if f_url and any(f_name.endswith(e) for e in SUBTITLE_EXTS):
                best_url = f_url
                best_ext = Path(f_name).suffix.lstrip(".")
                if any(k in f_name for k in ("chs", "zh", "sc", "简")):
                    break
        if not best_url:
            best_url = str(detail.get("url") or "")
        if not best_url:
            raise RuntimeError("伪射手未返回下载地址")
        raw = _http_get(best_url, timeout=15.0)
        return extract_subtitle_from_bytes(raw, fallback_ext=best_ext)

    # ---- Provider 4: SubDL ----
    def _search_subdl(self, query: str) -> List[SubtitleItem]:
        api_key = str(self.config_mgr.data.get("search", {}).get("subdl_api_key", "")).strip()
        if not api_key:
            return []
        url = (
            f"https://api.subdl.com/api/v1/subtitles?api_key={urllib.parse.quote(api_key)}"
            f"&film_name={urllib.parse.quote(query)}&languages=ZH,ZH_BG,EN"
        )
        data = json.loads(_http_get(url, timeout=10.0).decode("utf-8", errors="replace"))
        items: List[SubtitleItem] = []
        for s in (data.get("subtitles") or [])[:15]:
            sub_url = str(s.get("url") or "").strip()
            if not sub_url:
                continue
            rel_name = str(s.get("release_name") or s.get("name") or query).strip()
            lang = str(s.get("language") or s.get("lang") or "EN")
            iso = "zh" if "zh" in lang.lower() or "chinese" in lang.lower() else "en"
            item = SubtitleItem(
                id=f"sd_{uuid.uuid4().hex[:10]}",
                source="subdl",
                source_label="SubDL",
                title=f"[SubDL] {rel_name}",
                file_name=f"{rel_name}.srt",
                lang=lang,
                language=iso,
                fmt="srt",
                download_url=f"https://dl.subdl.com{sub_url}" if sub_url.startswith("/") else sub_url,
                direct_download=True,
            )
            items.append(self._register(item))
        return items

    # ---- Provider 5: OpenSubtitles REST v1 ----
    def _search_opensubtitles(self, query: str) -> List[SubtitleItem]:
        api_key = str(self.config_mgr.data.get("search", {}).get("opensubtitles_api_key", "")).strip()
        if not api_key:
            return []
        url = (
            f"https://api.opensubtitles.com/api/v1/subtitles"
            f"?query={urllib.parse.quote(query)}&languages=zh-cn,zh-tw,en"
        )
        raw = _http_get(
            url,
            headers={"Api-Key": api_key, "Accept": "application/json"},
            timeout=10.0,
        )
        data = json.loads(raw.decode("utf-8", errors="replace"))
        items: List[SubtitleItem] = []
        for row in (data.get("data") or [])[:15]:
            attrs = row.get("attributes") or {}
            files = attrs.get("files") or []
            if not files:
                continue
            file_id = str(files[0].get("file_id") or "")
            if not file_id:
                continue
            fname = str(files[0].get("file_name") or attrs.get("release") or query)
            lang = str(attrs.get("language") or "en")
            iso = "zh" if lang.lower().startswith("zh") else "en"
            item = SubtitleItem(
                id=f"os_{uuid.uuid4().hex[:10]}",
                source="opensubtitles",
                source_label="OpenSubtitles",
                title=f"[OpenSubtitles] {fname}",
                file_name=fname if fname.lower().endswith(".srt") else f"{fname}.srt",
                lang=lang,
                language=iso,
                fmt="srt",
                direct_download=True,
                extra={"file_id": file_id},
            )
            items.append(self._register(item))
        return items

    def _download_opensubtitles(self, item: SubtitleItem) -> Tuple[str, str]:
        api_key = str(self.config_mgr.data.get("search", {}).get("opensubtitles_api_key", "")).strip()
        file_id = int((item.extra or {}).get("file_id", "0"))
        raw = _http_post_json(
            "https://api.opensubtitles.com/api/v1/download",
            {"file_id": file_id},
            headers={"Api-Key": api_key},
            timeout=10.0,
        )
        data = json.loads(raw.decode("utf-8", errors="replace"))
        link = str(data.get("link") or "")
        if not link:
            raise RuntimeError("OpenSubtitles 未返回下载链接")
        sub_bytes = _http_get(link, timeout=15.0)
        return extract_subtitle_from_bytes(sub_bytes, fallback_ext="srt")

    # ---- Provider 6: SubHD (search listing -> open in browser for download) ----
    def _search_subhd(self, query: str) -> List[SubtitleItem]:
        url = f"https://subhd.tv/search/{urllib.parse.quote(query)}"
        html_text = _http_get(url, timeout=10.0).decode("utf-8", errors="replace")
        # Extract detail links with nearby titles
        matches = re.findall(r'href="(/a/[A-Za-z0-9]+)"[^>]*title="([^"]+)"', html_text)
        if not matches:
            matches = re.findall(r'href="(/d/\d+)"[^>]*>([^<]{2,120})<', html_text)
        seen = set()
        items: List[SubtitleItem] = []
        for href, title in matches:
            clean_title = html.unescape(re.sub(r"\s+", " ", title)).strip()
            if not clean_title or href in seen:
                continue
            seen.add(href)
            item = SubtitleItem(
                id=f"sh_{uuid.uuid4().hex[:10]}",
                source="subhd",
                source_label="SubHD(网页)",
                title=f"[SubHD网页] {clean_title}",
                file_name=f"{clean_title}.srt",
                lang="中文(网页下载)",
                language="zh",
                fmt="web",
                page_url=f"https://subhd.tv{href}",
                direct_download=False,
            )
            items.append(self._register(item))
            if len(items) >= 8:
                break
        return items

    def search(
        self,
        query: str,
        sources: Optional[List[str]] = None,
        direct_only: bool = False,
    ) -> Dict[str, object]:
        q = (query or "").strip()
        if not q:
            return {"query": "", "items": [], "errors": {}, "notes": []}

        enabled = sources if sources is not None else list(
            self.config_mgr.data.get("search", {}).get(
                "enabled_sources", ["xunlei", "subtitlecat", "assrt", "subdl", "opensubtitles", "subhd"]
            )
        )

        provider_map = {
            "xunlei": self._search_xunlei,
            "subtitlecat": self._search_subtitlecat,
            "assrt": self._search_assrt,
            "subdl": self._search_subdl,
            "opensubtitles": self._search_opensubtitles,
            "subhd": self._search_subhd,
        }

        active = [s for s in enabled if s in provider_map]
        all_items: List[SubtitleItem] = []
        errors: Dict[str, str] = {}

        with ThreadPoolExecutor(max_workers=max(1, len(active))) as ex:
            fut_map = {ex.submit(provider_map[s], q): s for s in active}
            for fut in as_completed(fut_map):
                src_name = fut_map[fut]
                try:
                    found = fut.result()
                    all_items.extend(found)
                except Exception as e:
                    errors[src_name] = str(e)

        if direct_only:
            all_items = [i for i in all_items if i.direct_download]

        # Prioritize Chinese direct downloads first, then English/Orig, then web-only
        def sort_key(item: SubtitleItem) -> Tuple[int, int, int]:
            direct_rank = 0 if item.direct_download else 1
            lang_rank = 0 if ("简" in item.lang or "zh" in item.language.lower() or "中" in item.lang) else 1
            src_order = {"xunlei": 0, "assrt": 1, "subtitlecat": 2, "subdl": 3, "opensubtitles": 4, "subhd": 5}
            return (direct_rank, lang_rank, src_order.get(item.source, 9))

        all_items.sort(key=sort_key)

        return {
            "query": q,
            "items": [i.to_api_dict() for i in all_items],
            "errors": errors,
        }

    def download(self, item_id: str) -> Tuple[str, str, str]:
        """Download subtitle by registered item_id. Returns (utf8_content, ext, suggested_filename)."""
        item = self.get_item(item_id)
        if not item:
            raise KeyError("字幕条目已过期或不存在，请重新搜索。")
        if not item.direct_download:
            raise ValueError("该来源仅支持在浏览器中打开下载。")

        if item.source == "assrt":
            content, ext = self._download_assrt(item)
        elif item.source == "opensubtitles":
            content, ext = self._download_opensubtitles(item)
        else:
            raw = _http_get(item.download_url, timeout=15.0)
            content, ext = extract_subtitle_from_bytes(raw, fallback_ext=item.fmt or "srt")

        safe_name = re.sub(r'[\\/:*?"<>|]+', "_", item.file_name).strip(" ._") or f"subtitle.{ext}"
        if not safe_name.lower().endswith(f".{ext}"):
            safe_name = f"{Path(safe_name).stem}.{ext}"
        return content, ext, safe_name
