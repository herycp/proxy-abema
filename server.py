from http.server import ThreadingHTTPServer
import argparse
import sys

from config import (
    CLIENT_DISCONNECT_ERRORS,
    CM_FAKE_TS_PATH,
    CM_NOTICE_PNG_PATH,
    DEFAULT_EPG_KEEP_DAYS,
    DEFAULT_EPG_LANG,
    DEFAULT_EPG_TRANSLATE,
    FAKE_CM_GENERATOR_SCRIPT,
    FAKE_CM_PATH,
    HOST,
    LICENSE_CACHE_TTL,
    PORT,
    SUPPORTED_EPG_LANGS,
    TIMETABLE_CACHE_TTL,
    USAGE_GUIDE,
)
import config as app_config
from handler import AbemaProxyHandler


class QuietThreadingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def handle_error(self, request, client_address):
        _, exc_value, _ = sys.exc_info()
        if isinstance(exc_value, CLIENT_DISCONNECT_ERRORS):
            return
        super().handle_error(request, client_address)


def format_usage_guide(host: str, port: int) -> str:
    return USAGE_GUIDE.format(
        host=host,
        port=port,
        ttl=TIMETABLE_CACHE_TTL,
        key_ttl=LICENSE_CACHE_TTL,
        fake_cm_path=FAKE_CM_PATH,
        fake_ts_path=CM_FAKE_TS_PATH,
        notice_png_path=CM_NOTICE_PNG_PATH,
        generator_script=FAKE_CM_GENERATOR_SCRIPT.name,
        python_bin=sys.executable,
    )


def parse_args():
    parser = argparse.ArgumentParser(
        description="Local AbemaTV proxy server for IPTV/HLS.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=format_usage_guide(HOST, PORT),
    )
    parser.add_argument("--host", default=HOST, help=f"Bind address (default: {HOST})")
    parser.add_argument("--port", type=int, default=PORT, help=f"Server port (default: {PORT})")
    parser.add_argument(
        "--keep-days",
        type=int,
        default=DEFAULT_EPG_KEEP_DAYS,
        help=(
            "Jumlah hari EPG yang di-keep di server, dihitung dari hari ini "
            "ke belakang lalu depan (default: "
            f"{DEFAULT_EPG_KEEP_DAYS})"
        ),
    )
    parser.add_argument(
        "--epg-lang",
        choices=SUPPORTED_EPG_LANGS,
        default=DEFAULT_EPG_LANG,
        help=(
            "Bahasa default EPG/playlist (default: "
            f"{DEFAULT_EPG_LANG}; translate tetap opsional)"
        ),
    )
    translate_group = parser.add_mutually_exclusive_group()
    translate_group.add_argument(
        "--enable-epg-translate",
        action="store_true",
        help="Aktifkan fitur translate EPG secara default saat server berjalan",
    )
    translate_group.add_argument(
        "--disable-epg-translate",
        action="store_true",
        help="Paksa matikan translate EPG secara default (hanya Jepang)",
    )
    parser.add_argument(
        "--quiet-banner",
        action="store_true",
        help="Hide the detailed usage banner when the server starts",
    )
    return parser.parse_args()


def run_server(
    host: str = HOST,
    port: int = PORT,
    keep_days: int = DEFAULT_EPG_KEEP_DAYS,
    epg_lang: str = DEFAULT_EPG_LANG,
    enable_epg_translate: bool = DEFAULT_EPG_TRANSLATE,
    show_banner: bool = True,
):
    app_config.DEFAULT_EPG_KEEP_DAYS = max(1, int(keep_days))
    norm_lang = (epg_lang or "ja").strip().lower()
    if norm_lang not in SUPPORTED_EPG_LANGS:
        norm_lang = "ja"
    app_config.DEFAULT_EPG_LANG = norm_lang
    app_config.DEFAULT_EPG_TRANSLATE = bool(enable_epg_translate)

    server = QuietThreadingHTTPServer((host, port), AbemaProxyHandler)
    server.daemon_threads = True
    if show_banner:
        print(format_usage_guide(host, port))
    print(
        f"Server running at http://{host}:{port} "
        f"(keep_days={app_config.DEFAULT_EPG_KEEP_DAYS}, "
        f"epg_lang={app_config.DEFAULT_EPG_LANG}, "
        f"epg_translate={app_config.DEFAULT_EPG_TRANSLATE}, press Ctrl+C to stop)"
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping server...")
    finally:
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    args = parse_args()
    if args.disable_epg_translate:
        epg_translate_enabled = False
    elif args.enable_epg_translate:
        epg_translate_enabled = True
    else:
        epg_translate_enabled = DEFAULT_EPG_TRANSLATE

    run_server(
        host=args.host,
        port=args.port,
        keep_days=args.keep_days,
        epg_lang=args.epg_lang,
        enable_epg_translate=epg_translate_enabled,
        show_banner=not args.quiet_banner,
    )