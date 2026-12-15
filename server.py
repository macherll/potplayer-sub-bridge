import asyncio
import json
import threading
import urllib.parse
from typing import Callable, Optional, Tuple

from aiohttp import web

from config import ConfigManager
from potplayer_ctl import (
    build_video_matched_subtitle_path,
    get_potplayer_window_title,
    is_real_video_filename,
)
from providers import SubtitleAggregator, clean_video_query
from subtitle_tools import score_subtitle_candidate, translate_subtitle_to_bilingual_ass
from translator import TranslatorService


class BridgeHTTPServer:
    def __init__(
        self,
        config_mgr: ConfigManager,
        translator: TranslatorService,
        aggregator: SubtitleAggregator,
        on_config_updated: Optional[Callable[[], None]] = None,
        on_notify: Optional[Callable[[str, str], None]] = None,
    ):
        self.config_mgr = config_mgr
        self.translator = translator
        self.aggregator = aggregator
        self.on_config_updated = on_config_updated
        self.on_notify = on_notify

        self._thread: Optional[threading.Thread] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._stop_event: Optional[asyncio.Event] = None
        self._running = False
        self._item_video_names: dict[str, str] = {}
        self._item_queries: dict[str, str] = {}
        self._last_movie_filename: str = ""
        self._last_query: str = ""

    @property
    def is_running(self) -> bool:
        return self._running and self._thread is not None and self._thread.is_alive()

    @property
    def base_url(self) -> str:
        host = str(self.config_mgr.data.get("server_host", "127.0.0.1"))
        port = int(self.config_mgr.data.get("server_port", 18960))
        return f"http://{host}:{port}"

    def _build_app(self) -> web.Application:
        app = web.Application()
        bridge = self

        async def _read_payload(request: web.Request) -> dict:
            raw = (await request.read()).decode("utf-8", errors="replace").strip()
            if not raw:
                return {}
            try:
                obj = json.loads(raw)
                return obj if isinstance(obj, dict) else {}
            except Exception:
                qs = urllib.parse.parse_qs(raw)
                return {k: v[0] for k, v in qs.items() if v}

        async def handle_health(_request: web.Request) -> web.Response:
            return web.json_response(
                {
                    "ok": True,
                    "configured": bool(bridge.config_mgr.data.get("configured", False)),
                    "deeplx_urls": bridge.config_mgr.get_deeplx_urls(),
                    "cache_count": bridge.translator.cache.count(),
                    "cache_hits": bridge.translator.cache.hits,
                }
            )

        async def handle_search(request: web.Request) -> web.Response:
            raw_q = request.query.get("q", "").strip()
            filename = request.query.get("filename", "").strip()
            meta_filename = request.query.get("meta_filename", "").strip()
            direct_only = request.query.get("direct_only", "0").lower() in ("1", "true", "yes")
            sources_param = request.query.get("sources", "").strip()
            sources = [s.strip() for s in sources_param.split(",") if s.strip()] if sources_param else None

            query = raw_q if raw_q else clean_video_query(filename or meta_filename)
            real_video_fn = ""
            if is_real_video_filename(filename):
                real_video_fn = filename
            elif is_real_video_filename(meta_filename):
                real_video_fn = meta_filename

            if real_video_fn:
                bridge._last_movie_filename = real_video_fn
            bridge._last_query = query
            print(
                f"[sub-bridge] search: q={raw_q!r}, filename={filename!r}, "
                f"meta_filename={meta_filename!r}, real={real_video_fn!r}",
                flush=True,
            )
            result = await asyncio.to_thread(
                bridge.aggregator.search,
                query,
                sources,
                direct_only,
            )
            raw_items = list(result.get("items", []))
            if direct_only and raw_items:
                # Smart ranking for PotPlayer native Alt+D dialog:
                # 1) Best Chinese direct subtitles first (top #1 marked with [★最佳中文])
                # 2) Virtual [🌐整轨双语预翻译] entries for top foreign subtitles so users can
                #    click "打开字幕" directly inside Alt+D to generate & load full bilingual .ass!
                zh_scored = []
                foreign_scored = []
                for it in raw_items:
                    is_zh, sc = score_subtitle_candidate(it, query=query, raw_title=real_video_fn)
                    if is_zh:
                        zh_scored.append((sc, it))
                    else:
                        foreign_scored.append((sc, it))
                zh_scored.sort(key=lambda x: x[0], reverse=True)
                foreign_scored.sort(key=lambda x: x[0], reverse=True)

                ordered_items = []
                for idx, (_sc, it) in enumerate(zh_scored):
                    copied = dict(it)
                    if idx == 0:
                        orig_t = str(copied.get("title") or copied.get("fileName") or "")
                        if not orig_t.startswith("[★最佳中文]"):
                            copied["title"] = f"[★最佳中文] {orig_t}"
                            copied["fileName"] = copied["title"]
                    ordered_items.append(copied)

                # Inject virtual full-track bilingual pre-translation items for top foreign subtitles
                bilingual_items = []
                for _sc, fit in foreign_scored[:3]:
                    orig_id = str(fit.get("id") or "")
                    if not orig_id:
                        continue
                    orig_t = str(fit.get("title") or fit.get("fileName") or "外语字幕")
                    virt = dict(fit)
                    virt["id"] = f"bilingual::{orig_id}"
                    virt["title"] = f"[🌐整轨双语预翻译] {orig_t}"
                    virt["fileName"] = virt["title"]
                    virt["language"] = "zh-CN"
                    virt["lang"] = "双语(预翻译)"
                    virt["fmt"] = "ass"
                    virt["format"] = "ass"
                    bilingual_items.append(virt)

                # If no Chinese subtitles found, place bilingual pre-translate entries right at the very top!
                if not ordered_items:
                    ordered_items.extend(bilingual_items)
                else:
                    ordered_items.extend(bilingual_items)

                for _sc, fit in foreign_scored:
                    ordered_items.append(dict(fit))

                result["items"] = ordered_items

            for it in result.get("items", []):
                iid = str(it.get("id") or "")
                if not iid:
                    continue
                if real_video_fn:
                    bridge._item_video_names[iid] = real_video_fn
                if query:
                    bridge._item_queries[iid] = query
            if len(bridge._item_video_names) > 1000:
                bridge._item_video_names.clear()
            if len(bridge._item_queries) > 1000:
                bridge._item_queries.clear()
            return web.json_response(result)

        async def handle_download(request: web.Request) -> web.Response:
            item_id = request.query.get("id", "").strip()
            if not item_id:
                return web.Response(status=400, text="Missing id", content_type="text/plain")
            try:
                is_bilingual = item_id.startswith("bilingual::")
                real_id = item_id[len("bilingual::") :] if is_bilingual else item_id

                content, ext, safe_name = await asyncio.to_thread(bridge.aggregator.download, real_id)

                search_q = bridge._item_queries.get(item_id) or bridge._item_queries.get(real_id) or bridge._last_query
                video_fn = bridge._item_video_names.get(item_id) or bridge._item_video_names.get(real_id, "")
                if not video_fn and bridge._last_movie_filename:
                    if not search_q or search_q.lower() in bridge._last_movie_filename.lower():
                        video_fn = bridge._last_movie_filename

                if is_bilingual:
                    if bridge.on_notify:
                        try:
                            bridge.on_notify("正在整轨预翻译双语字幕", f"正在翻译 {safe_name}，完成后将自动加载到 PotPlayer...")
                        except Exception:
                            pass
                    base_path = build_video_matched_subtitle_path(
                        bridge.config_mgr,
                        "ass",
                        safe_name,
                        video_filename=video_fn,
                        search_query=search_q,
                    )
                    out_path = base_path.with_name(f"{base_path.stem}.bilingual.zh.ass")
                    tr_res = await asyncio.to_thread(
                        translate_subtitle_to_bilingual_ass,
                        content,
                        f".{ext}",
                        bridge.translator,
                        out_path,
                        base_path.stem,
                        6,
                    )
                    if not tr_res.get("ok"):
                        raise RuntimeError(str(tr_res.get("error") or "整轨预翻译失败"))
                    bilingual_text = out_path.read_text(encoding="utf-8-sig")
                    if bridge.on_notify:
                        try:
                            bridge.on_notify(
                                "双语字幕预翻译完成",
                                f"已生成并加载 {out_path.name}（共 {tr_res.get('total_cues')} 条，耗时 {tr_res.get('elapsed_s')}s）",
                            )
                        except Exception:
                            pass
                    return web.Response(
                        status=200,
                        body=bilingual_text.encode("utf-8"),
                        content_type="text/plain",
                        charset="utf-8",
                    )

                # Auto-save a video-matched copy into download_dir (configured via search.download_dir)
                try:
                    win_title = get_potplayer_window_title() or ""
                    save_path = build_video_matched_subtitle_path(
                        bridge.config_mgr,
                        ext,
                        safe_name,
                        video_filename=video_fn,
                        search_query=search_q,
                    )
                    save_path.write_text(content, encoding="utf-8-sig")
                    print(
                        f"[sub-bridge] auto-saved: {save_path} "
                        f"(win_title={win_title!r}, video_fn={video_fn!r}, q={search_q!r})",
                        flush=True,
                    )
                except Exception as save_err:
                    print(f"[sub-bridge] auto-save failed: {save_err}", flush=True)
                return web.Response(
                    status=200,
                    body=content.encode("utf-8"),
                    content_type="text/plain",
                    charset="utf-8",
                )
            except Exception as e:
                return web.Response(
                    status=500,
                    text=f"Download error: {e}",
                    content_type="text/plain",
                )

        async def handle_config_deeplx(request: web.Request) -> web.Response:
            data = await _read_payload(request)
            url_text = str(data.get("url") or "").strip()
            token = str(data.get("token") or "").strip()
            if url_text:
                bridge.config_mgr.update_deeplx_from_plugin(url_text, token)
                if bridge.on_config_updated:
                    bridge.on_config_updated()
            return web.json_response(
                {
                    "ok": True,
                    "deeplx_urls": bridge.config_mgr.get_deeplx_urls(),
                }
            )

        async def handle_translate(request: web.Request) -> web.Response:
            data = await _read_payload(request)
            text = str(data.get("text") or "")
            src = str(data.get("source_lang") or data.get("src") or "auto")
            dst = str(data.get("target_lang") or data.get("dst") or "zh")
            override_url = str(data.get("deeplx_url") or "").strip()
            override_token = data.get("deeplx_token")
            override_urls = [override_url] if override_url else None

            res = await asyncio.to_thread(
                bridge.translator.translate,
                text,
                src,
                dst,
                override_urls,
                str(override_token) if override_token is not None else None,
            )
            if res.get("ok"):
                return web.json_response(
                    {
                        "code": 200,
                        "data": res.get("text", ""),
                        "text": res.get("text", ""),
                        "cached": res.get("cached", False),
                        "latency_ms": res.get("latency_ms", 0.0),
                        "node": res.get("node", ""),
                    }
                )
            return web.json_response(
                {
                    "code": 502,
                    "error": res.get("error", "translate failed"),
                    "data": "",
                },
                status=502,
            )

        app.router.add_get("/health", handle_health)
        app.router.add_get("/api/subtitles/search", handle_search)
        app.router.add_get("/api/subtitles/download", handle_download)
        app.router.add_post("/api/config/deeplx", handle_config_deeplx)
        app.router.add_post("/api/translate", handle_translate)
        app.router.add_post("/translate", handle_translate)
        return app

    def start(self) -> Tuple[bool, str]:
        if self.is_running:
            return True, self.base_url

        host = str(self.config_mgr.data.get("server_host", "127.0.0.1"))
        port = int(self.config_mgr.data.get("server_port", 18960))
        ready = threading.Event()
        outcome: list[Tuple[bool, str]] = []

        def run_loop() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self._loop = loop
            stop_ev = asyncio.Event()
            self._stop_event = stop_ev

            async def runner_main() -> None:
                app = self._build_app()
                runner = web.AppRunner(app, access_log=None)
                await runner.setup()
                try:
                    site = web.TCPSite(runner, host, port)
                    await site.start()
                except Exception as e:
                    await runner.cleanup()
                    outcome.append((False, str(e)))
                    ready.set()
                    return

                self._running = True
                outcome.append((True, f"http://{host}:{port}"))
                ready.set()
                try:
                    await stop_ev.wait()
                finally:
                    self._running = False
                    await runner.cleanup()

            try:
                loop.run_until_complete(runner_main())
            finally:
                loop.close()

        self._thread = threading.Thread(target=run_loop, daemon=True)
        self._thread.start()
        ready.wait(timeout=5.0)
        if outcome:
            return outcome[0]
        return False, "服务启动超时"

    def stop(self) -> None:
        if self._loop is not None and self._stop_event is not None and self._running:
            try:
                self._loop.call_soon_threadsafe(self._stop_event.set)
            except Exception:
                pass
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self._running = False
