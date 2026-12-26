from http.server import BaseHTTPRequestHandler
from urllib.parse import parse_qs, urlparse
import json
import re
import time

from abema_client import ABEMA_CLIENT, SESSION
import config as app_config
from config import (
    CLIENT_DISCONNECT_ERRORS,
    DEFAULT_CM_CUT,
    DEFAULT_DEBUG_CM,
    DEFAULT_EPG_LANG,
    DEFAULT_EPG_TRANSLATE,
    DEFAULT_IGNORE_DISCONT,
    DEFAULT_MAX_BW,
    DEFAULT_MAX_RES,
    DEFAULT_PACE_KBPS,
    FAKE_CM_PATH,
    HOST,
    LICENSE_CACHE_TTL,
    PORT,
    PREFIX_CATCHUP,
    PREFIX_LIVE,
    PREFIX_PLAYLIST,
    PREFIX_VIDEO,
)
from hls import (
    apply_cm_cut,
    extract_channel_key,
    filter_master_manifest,
    inspect_cm_markers,
    is_cm_segment_uri,
    rewrite_relative_uris,
)
from playlist import build_m3u_playlist, build_xmltv_epg
from state import STATE
from translator import get_translation_status
from utils import (
    build_upstream_query_string,
    extract_propagated_params,
    load_fake_cm_ts,
    parse_bool_param,
    parse_epoch_param,
    parse_optional_int,
    parse_pace_kbps,
)

CM_FAKE_TS = load_fake_cm_ts()


class AbemaProxyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        self._handle_request(send_body=True)

    def do_HEAD(self):
        self._handle_request(send_body=False)

    def _safe_write(self, data: bytes) -> bool:
        try:
            self.wfile.write(data)
            return True
        except CLIENT_DISCONNECT_ERRORS:
            return False

    def _safe_send_error(self, code: int, message: str):
        try:
            if not self.wfile.closed:
                self.send_error(code, message)
        except CLIENT_DISCONNECT_ERRORS:
            pass
        except Exception:
            pass

    def _serve_cm_fake_ts(self, send_body: bool):
        if not CM_FAKE_TS:
            self._safe_send_error(404, "Fake CM TS not available")
            return
        self.send_response(200)
        self.send_header("Content-Type", "video/mp2t")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(CM_FAKE_TS)))
        self.end_headers()
        if send_body:
            self._safe_write(CM_FAKE_TS)

    def _serve_slot_list_json(self, channel_id: str, send_body: bool):
        if not channel_id:
            self._safe_send_error(400, "Missing channel_id")
            return
        slots = STATE.get_slots_for_channel(channel_id)
        payload = [
            {
                "id": s["id"],
                "channelId": s["channelId"],
                "startAt": int(s["startAt"]),
                "endAt": int(s["endAt"]),
                "title": s["title"],
                "timeshiftFree": s["timeshiftFree"],
            }
            for s in slots
        ]
        body = json.dumps(
            {"channelId": channel_id, "count": len(payload), "slots": payload},
            ensure_ascii=False,
            indent=2,
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if send_body:
            self._safe_write(body)

    def _serve_translate_status_json(self, lang: str | None, send_body: bool):
        payload = get_translation_status(lang)
        payload["translate_enabled"] = bool(
            getattr(app_config, "DEFAULT_EPG_TRANSLATE", DEFAULT_EPG_TRANSLATE)
        )
        body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if send_body:
            self._safe_write(body)

    def _handle_request(self, send_body: bool):
        try:
            parsed = urlparse(self.path)
            path = parsed.path
            query = parse_qs(parsed.query)

            if path == FAKE_CM_PATH:
                self._serve_cm_fake_ts(send_body=send_body)
                return

            if path == "/playlist/translate-status":
                q_lang = (query.get("lang") or [None])[0]
                self._serve_translate_status_json(q_lang, send_body=send_body)
                return

            ignore_discont = parse_bool_param(query, "ignore_discont", DEFAULT_IGNORE_DISCONT)
            cm_cut_enabled = parse_bool_param(query, "cm_cut", DEFAULT_CM_CUT)
            debug_cm = parse_bool_param(query, "debug_cm", DEFAULT_DEBUG_CM)
            force_refresh = parse_bool_param(query, "refresh", False)
            max_height = parse_optional_int(query, "max_res", DEFAULT_MAX_RES)
            max_bandwidth = parse_optional_int(query, "max_bw", DEFAULT_MAX_BW)
            pace_kbps = parse_pace_kbps(query, DEFAULT_PACE_KBPS)
            propagated_params = extract_propagated_params(query)

            default_translate = bool(
                getattr(app_config, "DEFAULT_EPG_TRANSLATE", DEFAULT_EPG_TRANSLATE)
            )
            translate_epg = (
                parse_bool_param(query, "translate", default_translate)
                if "translate" in query
                else (
                    parse_bool_param(query, "epg_translate", default_translate)
                    if "epg_translate" in query
                    else default_translate
                )
            )

            if path.startswith(PREFIX_PLAYLIST):
                if not send_body:
                    self.send_response(200)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                q_lang = (query.get("lang") or [None])[0]
                self._serve_playlist_or_epg(
                    path[len(PREFIX_PLAYLIST):],
                    force_refresh=force_refresh,
                    propagated_params=propagated_params,
                    epg_lang=q_lang,
                    translate_epg=translate_epg,
                )
                return

            if path.startswith(PREFIX_CATCHUP):
                rest = path[len(PREFIX_CATCHUP):].strip("/")
                if rest.startswith("slots/"):
                    self._serve_slot_list_json(
                        channel_id=rest[len("slots/"):].strip("/"),
                        send_body=send_body,
                    )
                    return
                self._serve_catchup_slot(
                    channel_id=rest,
                    query=query,
                    raw_query=parsed.query,
                    ignore_discont=ignore_discont,
                    cm_cut_enabled=cm_cut_enabled,
                    debug_cm=debug_cm,
                    max_height=max_height,
                    max_bandwidth=max_bandwidth,
                    pace_kbps=pace_kbps,
                    propagated_params=propagated_params,
                    send_body=send_body,
                )
                return

            if path.startswith(PREFIX_LIVE):
                self._proxy_abema_stream(
                    prefix=PREFIX_LIVE,
                    rest_path=path[len(PREFIX_LIVE):],
                    raw_query=parsed.query,
                    ignore_discont=ignore_discont,
                    cm_cut_enabled=cm_cut_enabled,
                    debug_cm=debug_cm,
                    max_height=max_height,
                    max_bandwidth=max_bandwidth,
                    pace_kbps=pace_kbps,
                    propagated_params=propagated_params,
                    send_body=send_body,
                )
                return

            if path.startswith(PREFIX_VIDEO):
                self._proxy_abema_stream(
                    prefix=PREFIX_VIDEO,
                    rest_path=path[len(PREFIX_VIDEO):],
                    raw_query=parsed.query,
                    ignore_discont=ignore_discont,
                    cm_cut_enabled=cm_cut_enabled,
                    debug_cm=debug_cm,
                    max_height=max_height,
                    max_bandwidth=max_bandwidth,
                    pace_kbps=pace_kbps,
                    propagated_params=propagated_params,
                    send_body=send_body,
                )
                return

            with STATE.lock:
                orig = STATE.last_orig_host

            if orig:
                target_url = f"https://{orig}{self.path}"
                self.send_response(301)
                self.send_header("Location", target_url)
                self.send_header("Content-Length", "0")
                self.end_headers()
            else:
                self._safe_send_error(404, "Not Found")

        except CLIENT_DISCONNECT_ERRORS:
            return
        except Exception as exc:
            self._safe_send_error(500, f"Handler error: {exc}")

    def _fallback_to_live(
        self,
        channel_id: str,
        raw_query: str,
        ignore_discont: bool,
        cm_cut_enabled: bool,
        debug_cm: bool,
        max_height: int | None,
        max_bandwidth: int | None,
        pace_kbps: float,
        propagated_params: list[tuple[str, str]],
        send_body: bool,
        reason: str,
    ):
        live_path = f"ds-linear-abematv.akamaized.net/channel/{channel_id}/playlist.m3u8"
        print(f"[AbemaCatchup] fallback to live channel={channel_id} reason={reason}")
        self._proxy_abema_stream(
            prefix=PREFIX_LIVE,
            rest_path=live_path,
            raw_query=raw_query,
            ignore_discont=ignore_discont,
            cm_cut_enabled=cm_cut_enabled,
            debug_cm=debug_cm,
            max_height=max_height,
            max_bandwidth=max_bandwidth,
            pace_kbps=pace_kbps,
            propagated_params=propagated_params,
            send_body=send_body,
        )

    def _serve_catchup_slot(
        self,
        channel_id: str,
        query: dict,
        raw_query: str,
        ignore_discont: bool,
        cm_cut_enabled: bool,
        debug_cm: bool,
        max_height: int | None,
        max_bandwidth: int | None,
        pace_kbps: float,
        propagated_params: list[tuple[str, str]],
        send_body: bool,
    ):
        if not channel_id:
            self._safe_send_error(400, "Missing channel_id")
            return

        now_ts = time.time()
        strict_time = parse_bool_param(query, "strict_time", False)
        explicit_slot_id = (query.get("slot_id") or [""])[0].strip()

        if explicit_slot_id:
            slot_entry = STATE.get_slot_by_id(explicit_slot_id)
            slot = (slot_entry or {}).get("raw") or {"id": explicit_slot_id, "channelId": channel_id}
            lookup_ts = now_ts
        else:
            raw_start = (
                query.get("start")
                or query.get("catchup_start")
                or query.get("utc")
                or query.get("lutc")
                or [""]
            )[0].strip()
            parsed_start = (
                parse_epoch_param(query, "start")
                or parse_epoch_param(query, "catchup_start")
                or parse_epoch_param(query, "utc")
                or parse_epoch_param(query, "lutc")
            )
            end_ts = parse_epoch_param(query, "end") or parse_epoch_param(query, "catchup_end")
            duration = parse_epoch_param(query, "duration") or parse_epoch_param(query, "catchup_duration")

            if parsed_start is None:
                print(
                    f"[AbemaCatchup] channel={channel_id} unexpanded/missing start={raw_start!r}"
                )
                if strict_time:
                    self._safe_send_error(400, "Missing or unexpanded start timestamp")
                    return
                self._fallback_to_live(
                    channel_id=channel_id,
                    raw_query=raw_query,
                    ignore_discont=ignore_discont,
                    cm_cut_enabled=cm_cut_enabled,
                    debug_cm=debug_cm,
                    max_height=max_height,
                    max_bandwidth=max_bandwidth,
                    pace_kbps=pace_kbps,
                    propagated_params=propagated_params,
                    send_body=send_body,
                    reason="missing_start",
                )
                return

            lookup_ts = parsed_start
            if end_ts is None and duration is not None:
                end_ts = lookup_ts + duration
            if end_ts is not None and end_ts > now_ts:
                end_ts = now_ts

            slot = STATE.find_slot_for_channel(channel_id, start_ts=lookup_ts, end_ts=end_ts)

        slot_id = (slot or {}).get("id")
        if not slot_id:
            if strict_time:
                self._safe_send_error(404, f"No slot found for channel {channel_id}")
                return
            self._fallback_to_live(
                channel_id=channel_id,
                raw_query=raw_query,
                ignore_discont=ignore_discont,
                cm_cut_enabled=cm_cut_enabled,
                debug_cm=debug_cm,
                max_height=max_height,
                max_bandwidth=max_bandwidth,
                pace_kbps=pace_kbps,
                propagated_params=propagated_params,
                send_body=send_body,
                reason="slot_not_found",
            )
            return

        slot_meta = ABEMA_CLIENT.get_slot_info(slot_id)
        slot_obj = (slot_meta or {}).get("slot") or slot or {}
        flags = slot_obj.get("flags") or {}
        timeshift_free = bool(flags.get("timeshiftFree", False))

        start_at = float(slot_obj.get("startAt", 0) or 0)
        end_at = float(slot_obj.get("endAt", 0) or 0)
        is_chasing = (start_at <= now_ts <= end_at) if (start_at and end_at) else False

        playback_hls = ((slot_obj.get("playback") or {}).get("hls") or "").strip()
        chase_hls = ((slot_obj.get("chasePlayback") or {}).get("hls") or "").strip()

        if is_chasing:
            candidate_urls = [
                u for u in (
                    chase_hls,
                    f"https://ds-vod-abematv.akamaized.net/chase/slot/{slot_id}/playlist.m3u8",
                    playback_hls,
                ) if u
            ]
        else:
            candidate_urls = [
                u for u in (
                    playback_hls,
                    f"https://ds-vod-abematv.akamaized.net/slot/{slot_id}/playlist.m3u8",
                    f"https://vod-abematv.akamaized.net/slot/{slot_id}/playlist.m3u8",
                    chase_hls,
                ) if u
            ]

        print(
            f"[AbemaCatchup] channel={channel_id} slot={slot_id} start={int(lookup_ts)} "
            f"timeshiftFree={timeshift_free} chasing={is_chasing}"
        )

        chosen_url = None
        for cand in candidate_urls:
            try:
                probe = SESSION.head(cand, timeout=(4, 8), allow_redirects=True)
                if probe.status_code == 405:
                    probe = SESSION.get(cand, timeout=(4, 8), stream=True)
                    probe.close()
                if probe.status_code < 400:
                    chosen_url = cand
                    break
            except Exception:
                continue

        if chosen_url is None:
            if strict_time:
                self._safe_send_error(404, f"Slot stream unavailable for {slot_id}")
                return
            self._fallback_to_live(
                channel_id=channel_id,
                raw_query=raw_query,
                ignore_discont=ignore_discont,
                cm_cut_enabled=cm_cut_enabled,
                debug_cm=debug_cm,
                max_height=max_height,
                max_bandwidth=max_bandwidth,
                pace_kbps=pace_kbps,
                propagated_params=propagated_params,
                send_body=send_body,
                reason=f"slot_stream_unavailable:{slot_id}",
            )
            return

        parsed_chosen = urlparse(chosen_url)
        slot_path = f"{parsed_chosen.netloc}{parsed_chosen.path}"

        self._proxy_abema_stream(
            prefix=PREFIX_VIDEO,
            rest_path=slot_path,
            raw_query=raw_query,
            ignore_discont=ignore_discont,
            cm_cut_enabled=cm_cut_enabled,
            debug_cm=debug_cm,
            max_height=max_height,
            max_bandwidth=max_bandwidth,
            pace_kbps=pace_kbps,
            propagated_params=propagated_params,
            send_body=send_body,
        )

    def _proxy_abema_stream(
        self,
        prefix: str,
        rest_path: str,
        raw_query: str,
        ignore_discont: bool,
        cm_cut_enabled: bool,
        debug_cm: bool,
        max_height: int | None,
        max_bandwidth: int | None,
        pace_kbps: float,
        propagated_params: list[tuple[str, str]],
        send_body: bool,
    ):
        key_prefix = "/key/"
        if rest_path.startswith(key_prefix):
            ticket = rest_path[len(key_prefix):]
            self._serve_license_key(ticket, send_body=send_body)
            return

        trimmed = rest_path.lstrip("/")
        if "/" not in trimmed:
            self._safe_send_error(400, "Invalid upstream path")
            return

        upstream_host, upstream_path = trimmed.split("/", 1)
        is_likely_m3u8 = upstream_path.lower().endswith(".m3u8")

        if cm_cut_enabled and not is_likely_m3u8 and is_cm_segment_uri(upstream_path):
            self._serve_cm_fake_ts(send_body=send_body)
            return

        upstream_query = build_upstream_query_string(raw_query)
        upstream_url = f"https://{upstream_host}/{upstream_path}"
        if upstream_query:
            upstream_url = f"{upstream_url}?{upstream_query}"

        with STATE.lock:
            STATE.last_orig_host = upstream_host

        try:
            timeout_cfg = (6, 15) if is_likely_m3u8 else (6, 30)
            resp = SESSION.get(upstream_url, timeout=timeout_cfg, stream=not is_likely_m3u8)

            try:
                content_type = resp.headers.get("Content-Type", "application/octet-stream")
                is_m3u8 = is_likely_m3u8 or ("mpegurl" in content_type.lower())

                if is_m3u8:
                    raw_bytes = resp.content
                    if resp.status_code == 200:
                        text = raw_bytes.decode("utf-8", errors="replace")
                        channel_key = extract_channel_key(upstream_host, upstream_path)

                        if debug_cm:
                            inspect_cm_markers(channel_key, upstream_path, text)

                        tickets = re.findall(
                            r'URI="[^"]*?://[^"]*/([^"/\?]+)(?:\?[^"]*)?"', text
                        )
                        for t in set(tickets):
                            STATE.prefetch_license_key(t)
                        text = re.sub(r'URI="[^"]*?://', f'URI="{prefix}/key/', text)

                        text = filter_master_manifest(
                            text, max_height=max_height, max_bandwidth=max_bandwidth
                        )

                        if cm_cut_enabled:
                            text = apply_cm_cut(channel_key, text)

                        if ignore_discont:
                            text = re.sub(
                                r"^#EXT-X-DISCONTINUITY.*$", "", text, flags=re.MULTILINE
                            )

                        text = rewrite_relative_uris(
                            prefix,
                            upstream_host,
                            upstream_url,
                            text,
                            propagated_params=propagated_params,
                        )
                        raw_bytes = text.encode("utf-8")

                    self.send_response(resp.status_code)
                    self.send_header("Content-Type", content_type)
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Content-Length", str(len(raw_bytes)))
                    self.end_headers()
                    if send_body:
                        self._safe_write(raw_bytes)
                else:
                    self.send_response(resp.status_code)
                    self.send_header("Content-Type", content_type)
                    content_length = resp.headers.get("Content-Length")
                    if content_length:
                        self.send_header("Content-Length", content_length)
                    self.end_headers()

                    if send_body:
                        bytes_per_sec = (pace_kbps * 1024.0 / 8.0) if pace_kbps > 0 else 0.0
                        chunk_size = 65536
                        for chunk in resp.iter_content(chunk_size=chunk_size):
                            if not chunk:
                                continue
                            t_start = time.monotonic()
                            if not self._safe_write(chunk):
                                break
                            if bytes_per_sec > 0:
                                expected_dt = len(chunk) / bytes_per_sec
                                elapsed = time.monotonic() - t_start
                                if expected_dt > elapsed:
                                    time.sleep(expected_dt - elapsed)
            finally:
                resp.close()

        except CLIENT_DISCONNECT_ERRORS:
            return
        except Exception as exc:
            self._safe_send_error(502, f"Proxy fetch error: {exc}")

    def _serve_license_key(self, ticket: str, send_body: bool):
        try:
            key_data = STATE.get_license_key(ticket)
            self.send_response(200)
            self.send_header("Content-Type", "binary/octet-stream")
            self.send_header("Cache-Control", f"public, max-age={LICENSE_CACHE_TTL}")
            self.send_header("Content-Length", str(len(key_data)))
            self.end_headers()
            if send_body:
                self._safe_write(key_data)
        except CLIENT_DISCONNECT_ERRORS:
            return
        except Exception as exc:
            self._safe_send_error(500, f"License error: {exc}")

    def _serve_playlist_or_epg(
        self,
        sub_path: str,
        force_refresh: bool = False,
        propagated_params: list[tuple[str, str]] | None = None,
        epg_lang: str | None = None,
        translate_epg: bool = DEFAULT_EPG_TRANSLATE,
    ):
        try:
            timetable = STATE.get_timetable(force_refresh=force_refresh)
            host_header = self.headers.get("Host", f"{HOST}:{PORT}")
            clean_sub = sub_path.split("?", 1)[0].strip().lower()
            default_lang = (
                getattr(app_config, "DEFAULT_EPG_LANG", DEFAULT_EPG_LANG) or "ja"
            ).strip().lower()

            if ".m3u" in clean_sub:
                chosen_lang = (epg_lang or default_lang).strip().lower()
                if not translate_epg:
                    chosen_lang = "ja"
                body = build_m3u_playlist(
                    timetable,
                    host_header=host_header,
                    propagated_params=propagated_params or [],
                    epg_lang=chosen_lang,
                    translate_epg=translate_epg,
                ).encode("utf-8")
                content_type = "application/x-mpegurl; charset=utf-8"
            else:
                if epg_lang:
                    requested_lang = epg_lang.strip().lower()
                elif "en" in clean_sub:
                    requested_lang = "en"
                elif "id" in clean_sub:
                    requested_lang = "id"
                else:
                    requested_lang = default_lang

                if not translate_epg:
                    target_lang = "ja"
                elif requested_lang in ("en", "eng"):
                    target_lang = "en"
                elif requested_lang in ("id", "ind"):
                    target_lang = "id"
                else:
                    target_lang = "ja"

                body = build_xmltv_epg(
                    timetable,
                    lang=target_lang,
                    translate_enabled=translate_epg,
                ).encode("utf-8")
                content_type = "application/xml; charset=utf-8"

            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self._safe_write(body)
        except CLIENT_DISCONNECT_ERRORS:
            return
        except Exception as exc:
            self._safe_send_error(500, f"Timetable error: {exc}")

    def log_message(self, fmt, *args):
        print(f"[AbemaProxy] {fmt % args}")