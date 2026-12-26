from pathlib import Path
import os

HOST = "127.0.0.1"
PORT = 51041

PREFIX_VIDEO = "/video.abema"
PREFIX_LIVE = "/live.abema"
PREFIX_CATCHUP = "/catchup.abema"
PREFIX_PLAYLIST = "/playlist/"
FAKE_CM_PATH = "/fake-cm.ts"

SCRIPT_DIR = Path(__file__).resolve().parent
FAKE_CM_GENERATOR_SCRIPT = SCRIPT_DIR / "make_fake_ts.py"
CM_FAKE_TS_PATH = SCRIPT_DIR / "cm_fake.ts"
CM_NOTICE_PNG_PATH = SCRIPT_DIR / "cm_notice.png"

# Timetable & license key cache TTL (seconds)
TIMETABLE_CACHE_TTL = 300
LICENSE_CACHE_TTL = 600

# Optional default values (default: Japanese EPG only, translate OFF)
DEFAULT_EPG_LANG = "ja"
DEFAULT_EPG_TRANSLATE = False
SUPPORTED_EPG_LANGS = ("ja", "en", "id")
DEFAULT_MAX_RES: int | None = None
DEFAULT_MAX_BW: int | None = None
DEFAULT_PACE_KBPS: float = 0.0
DEFAULT_CM_CUT: bool = True
DEFAULT_IGNORE_DISCONT: bool = False
DEFAULT_DEBUG_CM: bool = False

PROPAGATED_STREAM_PARAMS = (
    "max_res",
    "max_bw",
    "pace_kbps",
    "cm_cut",
    "ignore_discont",
    "debug_cm",
)

CATCHUP_ONLY_PARAMS = (
    "start",
    "end",
    "duration",
    "utc",
    "lutc",
    "catchup_start",
    "catchup_end",
    "catchup_duration",
    "slot_id",
    "strict_time",
)

_env_keep_days = os.getenv("ABEMA_EPG_KEEP_DAYS", "").strip()
DEFAULT_EPG_KEEP_DAYS = (
    max(1, int(_env_keep_days)) if _env_keep_days.isdigit() else 3
)

CLIENT_DISCONNECT_ERRORS = (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)

USAGE_GUIDE = """
================================================================================
                        ABEMATV LOCAL PROXY SERVER GUIDE
================================================================================
A standalone local HTTP proxy for AbemaTV live streams, catchup/timeshift slots,
AES-128 license decryption, HLS CM-cutting, IPTV M3U playlists, and XMLTV EPG.

1. PLAYLIST & EPG ENDPOINTS
   - M3U Playlist (default Japanese EPG):
     http://{host}:{port}/playlist/abema.m3u
   - XMLTV EPG (default Japanese):
     http://{host}:{port}/playlist/abema.xml
   - Global stream options applied to ALL channels in the playlist:
     http://{host}:{port}/playlist/abema.m3u?max_res=720&pace_kbps=2000&cm_cut=1
   - Force refresh timetable cache from AbemaTV API:
     http://{host}:{port}/playlist/abema.m3u?refresh=1

   OPTIONAL EPG TRANSLATION (OFF by default; Japanese only):
   - English EPG (per-request):
     http://{host}:{port}/playlist/abema.xml?lang=en&translate=1
   - Indonesian EPG (per-request):
     http://{host}:{port}/playlist/abema.xml?lang=id&translate=1
   - Playlist linking to English/Indonesian EPG:
     http://{host}:{port}/playlist/abema.m3u?lang=en&translate=1
   - Check background translation progress (JSON):
     http://{host}:{port}/playlist/translate-status?lang=en

2. STREAM & CATCHUP PROXY ENDPOINTS
   - Live TV stream     : http://{host}:{port}/live.abema/<upstream_host>/<path>.m3u8
   - VOD / Slot stream  : http://{host}:{port}/video.abema/<upstream_host>/<path>.m3u8
   - Catchup by epoch   : http://{host}:{port}/catchup.abema/<channel_id>?start=<utc>&end=<utc>
   - Catchup by slot_id : http://{host}:{port}/catchup.abema/<channel_id>?slot_id=<slot_id>
   - Channel slot list  : http://{host}:{port}/catchup.abema/slots/<channel_id>
   - Local fake CM clip : http://{host}:{port}{fake_cm_path}

3. QUERY PARAMETERS (OPTIONAL)
   Stream Controls (propagated from M3U into HLS manifests):
   - max_res=<height>     : Cap max video height in master playlist (e.g. 720, 480)
   - max_bw=<bps>         : Cap max bandwidth in bits/sec (e.g. 2500000)
   - pace_kbps=<kbps>     : Throttle segment delivery in kbps (0 = unlimited)
   - cm_cut=0|1           : Skip/replace CM blocks with {fake_cm_path} (default: ON)
   - ignore_discont=0|1   : Strip #EXT-X-DISCONTINUITY tags from manifests
   - debug_cm=0|1         : Log detected keys, cues, and /tsad/ URIs to console

   Catchup & Playlist Controls:
   - strict_time=0|1      : Return 404 if slot not found instead of live fallback
   - refresh=0|1          : Bypass timetable cache and fetch fresh data
   - translate=0|1        : Toggle EPG translation (alias: epg_translate=0|1)
   - lang=ja|en|id        : Target EPG language when translate=1

4. FAKE CM GENERATOR ({generator_script})
   - Automatically runs on startup if {fake_ts_path} is missing:
     {python_bin} {generator_script}
   - Use a custom notice image without regenerating the default one:
     {python_bin} {generator_script} --image custom.png --no-generate-image
   - Change fake clip duration (seconds):
     {python_bin} {generator_script} --duration 3
   - Output files:
     * Notice image : {notice_png_path}
     * TS segment   : {fake_ts_path}

5. CLI STARTUP EXAMPLES
   - Default (Japanese EPG only, translate OFF):
     python server.py
   - Custom port & 5-day EPG window:
     python server.py --port 8080 --keep-days 5
   - Enable English EPG translation by default on startup:
     python server.py --enable-epg-translate --epg-lang en
   - Force disable translation and hide startup banner:
     python server.py --disable-epg-translate --quiet-banner

6. RUNTIME NOTES
   - Timetable cache TTL : {ttl} seconds
   - License key cache   : {key_ttl} seconds (with background prefetch)
   - Press Ctrl+C to stop the server cleanly.
================================================================================
"""

# ===========================================================================
# Channel Grouping & Curated Naming
# ===========================================================================
GROUP_ORDER = [
    "Anime World", "Sports & Racing", "Asian & K-Drama", "Variety & Specials",
    "Mindset, Music & Hobby", "News & Live", "Commercial / Promo", "Abema Channels",
]

CHANNEL_GROUP_RULES = [
    ("News & Live", ["abema-news", "news-plus", "news-"]),
    ("Commercial / Promo", ["commercial"]),
    ("Anime World", [
        "abema-anime", "anime-special", "jumpfesta", "isekai-anime",
        "lovecomedy-anime", "dailylife-anime", "late-night-anime", "anime-live",
        "bungosd", "bungou-stray-dogs", "bungo-stray-dogs",
        "chibimaruko", "atashinchi", "chiikawa", "pokemon-", "conan",
        "onepiece", "family-anime", "80s-anime", "90s-anime", "00s-anime",
        "special-plus-7", "anime",
    ]),
    ("Sports & Racing", [
        "boatrace", "motorsport", "motor-sport", "keirin-auto", "keirin",
        "autorace", "auto-race", "fighting-sports", "world-sports", "njpw",
        "baseball", "soccer", "golf", "tennis", "sports", "rizin",
    ]),
    ("Asian & K-Drama", [
        "asia-drama", "asia-love-comedy", "asia-loveromance", "asia-historical",
        "chinese-drama", "k-world", "korean-drama", "drama",
    ]),
    ("Variety & Specials", [
        "abema-special", "special-plus", "abema-basic", "variety", "original", "special",
    ]),
    ("Mindset, Music & Hobby", [
        "mahjong", "shogi", "hiphop", "fishing", "music", "pet", "outdoor", "travel",
    ]),
]

CURATED_CHANNEL_TITLES = {
    "abema-anime": "ABEMA Anime", "anime-live": "Anime Live Stage", "anime-special": "Anime Special",
    "isekai-anime": "Isekai Fantasy Anime", "lovecomedy-anime": "RomCom Anime", "dailylife-anime": "Slice of Life Anime",
    "late-night-anime": "Late Night Anime", "family-anime": "Family & Classic Anime", "80s-anime": "80s Retro Anime",
    "90s-anime": "90s Retro Anime", "00s-anime": "2000s Retro Anime", "anime-80s": "80s Retro Anime",
    "anime-90s": "90s Retro Anime", "anime-00s": "2000s Retro Anime", "retro-80s": "80s Retro Anime",
    "retro-90s": "90s Retro Anime", "retro-00s": "2000s Retro Anime", "special-plus-7": "Special Plus 7",
    "jumpfesta": "Jump Festa", "bungosd": "Bungou Stray Dogs", "bungou-stray-dogs": "Bungou Stray Dogs",
    "bungo-stray-dogs": "Bungou Stray Dogs", "onepiece": "ONE PIECE", "conan": "Detective Conan",
    "pokemon": "Pokemon", "chiikawa": "Chiikawa", "chibimaruko": "Chibi Maruko-chan", "atashinchi": "Atashin'chi",
    "boatrace": "BOATRACE Live", "motorsport": "Motorsport Arena", "keirin-auto": "Keirin & Auto Race",
    "keirin": "Keirin Racing", "fighting-sports": "Combat & Fighting", "world-sports": "World Sports",
    "njpw": "NJPW Pro-Wrestling", "asia-drama": "Asian Drama", "asia-love-comedy": "Asian RomCom Drama",
    "asia-loveromance": "Asian Romance Drama", "asia-historical": "Asian Historical Drama",
    "chinese-drama": "C-Drama Hub", "k-world": "K-World & K-Drama", "abema-special": "ABEMA Special",
    "special-plus": "Special Plus", "abema-news": "ABEMA News 24/7", "news-plus": "ABEMA News Plus",
    "mahjong": "M-League Mahjong", "shogi": "Shogi Championship", "hiphop": "Hip-Hop & Beats",
    "fishing": "Angling & Fishing", "commercial": "ABEMA Promo & CM",
}
