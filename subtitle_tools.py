import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from config import ConfigManager
from potplayer_ctl import (
    extract_video_stem,
    get_potplayer_dpl_video_path,
    get_potplayer_window_title,
)
from providers import SUBTITLE_EXTS, decode_subtitle_bytes
from translator import TranslatorService


@dataclass
class SubtitleCue:
    start_ms: int
    end_ms: int
    text: str


# ----------------------------------------------------------------------
# Subtitle parsing (SRT / VTT / ASS / SSA)
# ----------------------------------------------------------------------
_SRT_TIME_RE = re.compile(
    r"(?:(\d{1,2}):)?(\d{1,2}):(\d{1,2})[,.](\d{1,3})\s*-->\s*(?:(\d{1,2}):)?(\d{1,2}):(\d{1,2})[,.](\d{1,3})"
)
_ASS_TIME_RE = re.compile(r"^(\d+):(\d{1,2}):(\d{1,2})\.(\d{1,3})$")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_ASS_TAG_RE = re.compile(r"\{[^}]*\}")


def _to_ms(h: int, m: int, s: int, ms: int) -> int:
    return ((h * 3600) + (m * 60) + s) * 1000 + ms


def _parse_ms_digits(frac: str) -> int:
    frac = frac.strip()
    if len(frac) == 1:
        return int(frac) * 100
    if len(frac) == 2:
        return int(frac) * 10
    return int(frac[:3])


def _clean_cue_text(raw: str) -> str:
    text = raw.replace("\r\n", "\n").replace("\r", "\n")
    text = text.replace("\\N", "\n").replace("\\n", "\n").replace("\\h", " ")
    text = _ASS_TAG_RE.sub("", text)
    text = _HTML_TAG_RE.sub("", text)
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in text.split("\n")]
    lines = [ln for ln in lines if ln]
    return "\n".join(lines).strip()


def _parse_srt_or_vtt(text: str) -> List[SubtitleCue]:
    cues: List[SubtitleCue] = []
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    blocks = re.split(r"\n{2,}", normalized.strip())
    for blk in blocks:
        lines = [ln.strip() for ln in blk.split("\n") if ln.strip()]
        if not lines:
            continue
        time_idx = -1
        m = None
        for idx, ln in enumerate(lines[:3]):
            m = _SRT_TIME_RE.search(ln)
            if m:
                time_idx = idx
                break
        if time_idx < 0 or m is None:
            continue
        sh = int(m.group(1) or 0)
        sm = int(m.group(2))
        ss = int(m.group(3))
        sms = _parse_ms_digits(m.group(4))
        eh = int(m.group(5) or 0)
        em = int(m.group(6))
        es = int(m.group(7))
        ems = _parse_ms_digits(m.group(8))
        start_ms = _to_ms(sh, sm, ss, sms)
        end_ms = _to_ms(eh, em, es, ems)
        if end_ms <= start_ms:
            continue
        body = _clean_cue_text("\n".join(lines[time_idx + 1 :]))
        if body:
            cues.append(SubtitleCue(start_ms=start_ms, end_ms=end_ms, text=body))
    return cues


def _parse_ass_time(raw: str) -> Optional[int]:
    m = _ASS_TIME_RE.match(raw.strip())
    if not m:
        return None
    h = int(m.group(1))
    mi = int(m.group(2))
    s = int(m.group(3))
    frac = m.group(4)
    ms = _parse_ms_digits(frac)
    return _to_ms(h, mi, s, ms)


def _parse_ass(text: str) -> List[SubtitleCue]:
    cues: List[SubtitleCue] = []
    in_events = False
    fmt_cols: List[str] = []
    start_idx, end_idx, text_idx = 1, 2, 9

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("[") and line.endswith("]"):
            in_events = line.lower() == "[events]"
            continue
        if not in_events:
            continue
        if line.lower().startswith("format:"):
            fmt_cols = [c.strip().lower() for c in line.split(":", 1)[1].split(",")]
            if "start" in fmt_cols:
                start_idx = fmt_cols.index("start")
            if "end" in fmt_cols:
                end_idx = fmt_cols.index("end")
            if "text" in fmt_cols:
                text_idx = fmt_cols.index("text")
            continue
        if line.lower().startswith("dialogue:"):
            payload = line.split(":", 1)[1].lstrip()
            parts = payload.split(",", text_idx)
            if len(parts) <= text_idx:
                continue
            start_ms = _parse_ass_time(parts[start_idx])
            end_ms = _parse_ass_time(parts[end_idx])
            if start_ms is None or end_ms is None or end_ms <= start_ms:
                continue
            body = _clean_cue_text(parts[text_idx])
            if body:
                cues.append(SubtitleCue(start_ms=start_ms, end_ms=end_ms, text=body))
    cues.sort(key=lambda c: (c.start_ms, c.end_ms))
    return cues


def parse_subtitle_cues(text: str, ext: str = ".srt") -> List[SubtitleCue]:
    clean_ext = ("." + ext.lstrip(".")).lower() if ext else ".srt"
    if clean_ext in (".ass", ".ssa") or "[events]" in text.lower():
        cues = _parse_ass(text)
        if cues:
            return cues
    return _parse_srt_or_vtt(text)


# ----------------------------------------------------------------------
# Language detection & ASS formatting
# ----------------------------------------------------------------------
def is_mostly_chinese(text: str) -> bool:
    """Return True if text is already predominantly Chinese (and NOT Japanese/Korean)."""
    cjk = 0
    kana = 0
    hangul = 0
    latin = 0
    for ch in text:
        code = ord(ch)
        if 0x4E00 <= code <= 0x9FFF or 0x3400 <= code <= 0x4DBF:
            cjk += 1
        elif 0x3040 <= code <= 0x30FF or 0x31F0 <= code <= 0x31FF:
            kana += 1
        elif 0xAC00 <= code <= 0xD7AF:
            hangul += 1
        elif ("A" <= ch <= "Z") or ("a" <= ch <= "z"):
            latin += 1
    if kana > 0 or hangul > 0:
        return False
    return cjk >= 2 and cjk >= latin


def _needs_translation(text: str) -> bool:
    # Skip pure numbers / punctuation / sound-effect symbols without letters
    if not re.search(r"[A-Za-z\u3040-\u30FF\uAC00-\uD7AF\u0400-\u04FF\u00C0-\u024F\u4E00-\u9FFF]", text):
        return False
    if is_mostly_chinese(text):
        return False
    return True


def _format_ass_time(ms: int) -> str:
    ms = max(0, int(ms))
    cs = (ms + 5) // 10
    h = cs // 360000
    cs %= 360000
    m = cs // 6000
    cs %= 6000
    s = cs // 100
    cs %= 100
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def _escape_ass_text(text: str) -> str:
    safe = text.replace("{", "（").replace("}", "）")
    safe = safe.replace("\r\n", "\n").replace("\r", "\n")
    return safe.replace("\n", "\\N")


def build_bilingual_ass(
    cues: List[SubtitleCue],
    translations: Dict[str, str],
    title: str = "Bilingual Subtitle",
) -> str:
    header = (
        "[Script Info]\n"
        f"Title: {title}\n"
        "ScriptType: v4.00+\n"
        "WrapStyle: 0\n"
        "ScaledBorderAndShadow: yes\n"
        "PlayResX: 1920\n"
        "PlayResY: 1080\n"
        "\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding\n"
        "Style: ZH,Microsoft YaHei,58,&H00FFFFFF,&H0000FFFF,&H00121212,&H80000000,-1,0,0,0,100,100,0,0,1,2.6,1.2,2,48,48,34,1\n"
        "Style: ORIG,Microsoft YaHei,38,&H00DCE6F2,&H0000FFFF,&H00121212,&H80000000,0,0,0,0,100,100,0,0,1,2.0,1.0,2,48,48,34,1\n"
        "\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )
    rows = [header]
    for cue in cues:
        start_s = _format_ass_time(cue.start_ms)
        end_s = _format_ass_time(cue.end_ms)
        orig_clean = cue.text.strip()
        zh_text = (translations.get(orig_clean) or "").strip()
        if zh_text and zh_text != orig_clean:
            text_field = f"{_escape_ass_text(zh_text)}\\N{{\\rORIG}}{_escape_ass_text(orig_clean)}"
        else:
            text_field = _escape_ass_text(orig_clean)
        rows.append(f"Dialogue: 0,{start_s},{end_s},ZH,,0,0,0,,{text_field}\n")
    return "".join(rows)


def translate_subtitle_to_bilingual_ass(
    subtitle_text: str,
    ext: str,
    translator: TranslatorService,
    output_path: Path,
    title: str = "Bilingual Subtitle",
    max_workers: int = 4,
    progress_cb: Optional[Callable[[int, int, int, int], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> Dict[str, Any]:
    """Parse subtitle text, translate all non-Chinese cues concurrently with cache, and write bilingual .ass."""
    t0 = time.perf_counter()
    cues = parse_subtitle_cues(subtitle_text, ext=ext)
    if not cues:
        return {"ok": False, "error": "未解析到有效字幕时间轴（请确认文件为标准 SRT/ASS/VTT 字幕）。"}

    unique_to_translate: List[str] = []
    seen = set()
    skipped_zh = 0
    for cue in cues:
        txt = cue.text.strip()
        if not txt:
            continue
        if not _needs_translation(txt):
            skipped_zh += 1
            continue
        if txt not in seen:
            seen.add(txt)
            unique_to_translate.append(txt)

    total = len(unique_to_translate)
    translations: Dict[str, str] = {}
    done = 0
    cached_cnt = 0
    failed_cnt = 0
    last_error = ""

    if progress_cb:
        progress_cb(0, total, 0, 0)

    if total > 0:
        workers = max(1, min(max_workers, total))
        with ThreadPoolExecutor(max_workers=workers) as ex:
            future_map = {}
            for txt in unique_to_translate:
                if cancel_event and cancel_event.is_set():
                    break
                fut = ex.submit(
                    translator.translate,
                    txt,
                    source_lang="auto",
                    target_lang="zh",
                    use_cache=True,
                )
                future_map[fut] = txt

            for fut in as_completed(future_map):
                if cancel_event and cancel_event.is_set():
                    ex.shutdown(wait=False, cancel_futures=True)
                    return {
                        "ok": False,
                        "cancelled": True,
                        "error": f"已取消整轨预翻译（已完成 {done}/{total}）。",
                    }
                orig = future_map[fut]
                done += 1
                try:
                    res = fut.result()
                    if res.get("ok") and str(res.get("text") or "").strip():
                        translations[orig] = str(res["text"]).strip()
                        if res.get("cached"):
                            cached_cnt += 1
                    else:
                        failed_cnt += 1
                        last_error = str(res.get("error") or "")
                except Exception as e:
                    failed_cnt += 1
                    last_error = str(e)

                if progress_cb:
                    progress_cb(done, total, cached_cnt, failed_cnt)

    ass_content = build_bilingual_ass(cues, translations, title=title)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(ass_content, encoding="utf-8-sig", newline="\r\n")

    elapsed_s = round(time.perf_counter() - t0, 2)
    return {
        "ok": True,
        "output_path": output_path,
        "total_cues": len(cues),
        "unique_translated": len(translations),
        "unique_total": total,
        "cached": cached_cnt,
        "skipped_zh": skipped_zh,
        "failed": failed_cnt,
        "last_error": last_error,
        "elapsed_s": elapsed_s,
    }


def translate_local_subtitle_file(
    src_path: Path,
    translator: TranslatorService,
    out_dir: Optional[Path] = None,
    max_workers: int = 4,
    progress_cb: Optional[Callable[[int, int, int, int], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> Dict[str, Any]:
    raw = src_path.read_bytes()
    text = decode_subtitle_bytes(raw)
    base_stem = re.sub(r"\.bilingual\.zh$", "", src_path.stem, flags=re.IGNORECASE)
    target_dir = out_dir if out_dir is not None else src_path.parent
    output_path = target_dir / f"{base_stem}.bilingual.zh.ass"
    return translate_subtitle_to_bilingual_ass(
        subtitle_text=text,
        ext=src_path.suffix,
        translator=translator,
        output_path=output_path,
        title=base_stem,
        max_workers=max_workers,
        progress_cb=progress_cb,
        cancel_event=cancel_event,
    )


def find_current_video_subtitle(config_mgr: ConfigManager) -> Optional[Path]:
    """Try to locate an existing external subtitle matching the currently playing PotPlayer video."""
    win_title = get_potplayer_window_title() or ""
    win_stem = extract_video_stem(win_title)
    dpl_path_str = get_potplayer_dpl_video_path(config_mgr, search_query=win_stem)
    dpl_path = Path(dpl_path_str) if dpl_path_str else None
    stem = win_stem or (extract_video_stem(dpl_path_str) if dpl_path_str else "")
    if not stem:
        return None

    stem_lower = stem.lower()
    search_dirs: List[Path] = []
    if dpl_path and dpl_path.parent.exists():
        search_dirs.append(dpl_path.parent)
    dl_dir = config_mgr.ensure_download_dir()
    if dl_dir.exists() and dl_dir not in search_dirs:
        search_dirs.append(dl_dir)

    candidates: List[Tuple[int, float, Path]] = []
    for folder in search_dirs:
        try:
            for p in folder.iterdir():
                if not p.is_file() or p.suffix.lower() not in SUBTITLE_EXTS:
                    continue
                if p.name.lower().endswith(".bilingual.zh.ass"):
                    continue
                p_stem_l = p.stem.lower()
                if p_stem_l == stem_lower:
                    score = 100
                elif p_stem_l.startswith(stem_lower) or stem_lower in p_stem_l:
                    score = 80
                else:
                    continue
                # Slightly prefer foreign subtitles when looking for a file to translate
                if any(k in p_stem_l for k in (".en", ".eng", ".ja", ".jp", ".jpn", ".orig")):
                    score += 10
                candidates.append((score, p.stat().st_mtime, p))
        except Exception:
            continue

    if not candidates:
        return None
    candidates.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return candidates[0][2]


# ----------------------------------------------------------------------
# Smart Chinese subtitle scoring for one-click auto search & mount
# ----------------------------------------------------------------------
def _tokenize_title(s: str) -> set[str]:
    return {
        tok.lower()
        for tok in re.findall(r"[A-Za-z0-9]{2,}|[\u4e00-\u9fff]{2,}", s or "")
        if tok.lower() not in {"srt", "ass", "ssa", "vtt", "sub", "zip", "chs", "cht", "eng", "zh", "cn", "tw"}
    }


def score_subtitle_candidate(
    item: Dict[str, Any],
    query: str,
    raw_title: str = "",
) -> Tuple[bool, float]:
    """Return (is_chinese, score) for ranking direct-download subtitle candidates."""
    if not item.get("direct_download"):
        return False, -1000.0

    lang_text = f"{item.get('lang', '')} {item.get('language', '')} {item.get('title', '')} {item.get('file_name', '')}".lower()
    lang_code = str(item.get("language", "")).lower()
    lang_label = str(item.get("lang", "")).lower()

    is_bilingual = any(k in lang_text for k in ("双语", "中英", "中日", "中字", "bilingual", "chs&eng", "chs_eng", "chs.eng"))
    is_chs = any(
        k in lang_label or k in lang_code or k in lang_text
        for k in ("简体", "简中", "zh-cn", "zh-hans", "zh_cn", "chs", "sc.")
    )
    is_cht = any(
        k in lang_label or k in lang_code or k in lang_text
        for k in ("繁体", "繁中", "正体", "zh-tw", "zh-hant", "zh_tw", "cht", "tc.")
    )
    is_zh_generic = ("zh" in lang_code) or ("中" in lang_label) or ("chinese" in lang_text)
    is_chinese = is_chs or is_cht or is_zh_generic or is_bilingual

    score = 0.0
    if is_chs:
        score += 110.0
    elif is_cht:
        score += 90.0
    elif is_zh_generic:
        score += 80.0
    else:
        score += 10.0

    if is_bilingual:
        score += 18.0

    # Format preference
    fmt = str(item.get("fmt") or item.get("format") or "").lower().lstrip(".")
    if fmt in ("ass", "ssa"):
        score += 14.0
    elif fmt == "srt":
        score += 10.0
    elif fmt == "vtt":
        score += 5.0

    # Source preference (prefer human-authored libraries slightly over auto-translated)
    src = str(item.get("source", "")).lower()
    src_bonus = {
        "xunlei": 16.0,
        "assrt": 15.0,
        "subdl": 13.0,
        "opensubtitles": 11.0,
        "subtitlecat": 8.0,
    }
    score += src_bonus.get(src, 4.0)

    # Token overlap with query & raw video title
    q_tokens = _tokenize_title(query) | _tokenize_title(raw_title)
    c_tokens = _tokenize_title(f"{item.get('title', '')} {item.get('file_name', '')}")
    if q_tokens and c_tokens:
        overlap = len(q_tokens & c_tokens)
        ratio = overlap / max(1, len(q_tokens))
        score += min(40.0, ratio * 35.0 + overlap * 2.5)

    # Exact episode / JAV code bonus (e.g. S01E02 or SSIS-001)
    code_match = re.search(r"\b(S\d{1,2}E\d{1,2}|[A-Za-z]{2,6}-\d{2,5})\b", f"{query} {raw_title}", re.IGNORECASE)
    if code_match:
        code = code_match.group(1).lower()
        cand_full = f"{item.get('title', '')} {item.get('file_name', '')}".lower()
        if code in cand_full:
            score += 25.0
        else:
            score -= 15.0

    return is_chinese, score


def pick_best_chinese_subtitle(
    items: List[Dict[str, Any]],
    query: str,
    raw_title: str = "",
) -> Optional[Dict[str, Any]]:
    """Pick the highest-scoring direct-download Chinese subtitle from search results."""
    ranked: List[Tuple[float, Dict[str, Any]]] = []
    for item in items:
        is_zh, sc = score_subtitle_candidate(item, query=query, raw_title=raw_title)
        if is_zh and sc > 0:
            ranked.append((sc, item))
    if not ranked:
        return None
    ranked.sort(key=lambda x: x[0], reverse=True)
    return ranked[0][1]
