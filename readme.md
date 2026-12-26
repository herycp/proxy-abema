# AbemaTV Local Proxy Server

A lightweight, standalone Python HTTP proxy for AbemaTV designed for IPTV players (such as OTT Navigator, Televizo, and iMPlayer). It handles live HLS proxying, catchup/timeshift slot resolution, AES-128 license key decryption with background prefetching, automated CM (commercial) cutting, curated M3U playlists, and XMLTV EPG generation (Japanese by default, with optional English/Indonesian translation).

![Server Banner & Console Overview](pic/banner.png)

---

## Table of Contents

* [Features](#features)
* [Architecture Overview](#architecture-overview)
* [Quick Start](#quick-start)
* [CLI Options](#cli-options)
* [HTTP Endpoints](#http-endpoints)
* [Query Parameters](#query-parameters)
* [Optional EPG Translation](#optional-epg-translation)
* [CM-Cut & Fake CM Generator](#cm-cut--fake-cm-generator)
* [Catchup / Timeshift Usage](#catchup--timeshift-usage)
* [Project Structure](#project-structure)
* [Troubleshooting & Notes](#troubleshooting--notes)

---

## Features

* **Standalone AbemaTV Auth & Decryption**: Fetches timetables, slot info, and AES-128-ECB license keys directly without requiring `yt-dlp`.
* **Live & VOD HLS Proxy**: Rewrites master and media playlists so all segments and license URIs route cleanly through the local proxy.
* **License Key Caching & Prefetching**: Parses `#EXT-X-KEY` tickets inside HLS manifests and prefetches keys in the background using a single-flight lock (`LICENSE_CACHE_TTL = 600s`).
* **Resolution & Bandwidth Capping**: Filter master playlists on the fly using `max_res` and `max_bw`, and optionally pace segment delivery with `pace_kbps`.
* **Automated CM-Cut**: Detects `#EXT-X-KEY:METHOD=NONE`, `#EXT-X-CUE-OUT` / `#EXT-X-CUE-IN`, and `/tsad/` URIs to remove commercial segments or replace them with a local `cm_fake.ts` notice clip.
* **Catchup / Timeshift Support**: Resolves `start`/`end`/`utc`/`duration` or `slot_id` to AbemaTV `chasePlayback` (currently airing) or VOD `playback` HLS streams.
* **Curated M3U & XMLTV EPG**: Automatically groups channels (`Anime World`, `Sports & Racing`, `Asian & K-Drama`, etc.), deduplicates slots, and keeps a configurable JST day window (`--keep-days`).
* **Optional EPG Translation**: Defaults strictly to original Japanese (`ja`). Translation to English (`en`) or Indonesian (`id`) only runs when explicitly enabled via CLI or query parameters.

![IPTV Player Channel Groups & EPG Preview](pic/iptv-playlist-preview.png)

---

## Architecture Overview

```text
IPTV Player
   │
   ├── GET /playlist/abema.m3u ──► handler.py ──► playlist.py (M3U + Catchup URLs)
   ├── GET /playlist/abema.xml ──► handler.py ──► playlist.py ──► [optional] translator.py
   │
   ├── GET /live.abema/...     ──► handler.py ──► hls.py (Filter, CM-Cut, Rewrite)
   ├── GET /catchup.abema/...  ──► handler.py ──► state.py (Slot Match) ──► hls.py
   └── GET /.../key/<ticket>   ──► handler.py ──► state.py (Single-Flight Key Cache)
```

---

## Quick Start

### 1. Start the server (Default: Japanese EPG only)

```bash
python server.py
```

By default, the server listens on `http://127.0.0.1:51041` with:

* `keep_days = 3` (Yesterday, Today, Tomorrow in JST)
* `epg_lang = ja`
* `epg_translate = False`

![Server Startup Console](pic/cli-startup.png)

### 2. Add to your IPTV player

Use these URLs in your IPTV player:

* **Playlist URL**: `http://127.0.0.1:51041/playlist/abema.m3u`
* **EPG URL**: `http://127.0.0.1:51041/playlist/abema.xml`

---

## CLI Options

Run `python server.py --help` to see all options.

| Option | Default | Description |
| :--- | :--- | :--- |
| `--host <ip>` | `127.0.0.1` | Address to bind the HTTP server to. Use `0.0.0.0` for LAN access. |
| `--port <port>` | `51041` | TCP port to listen on. |
| `--keep-days <n>` | `3` | Number of JST calendar days to keep in EPG, expanding backward then forward (`1={0}`, `2={-1,0}`, `3={-1,0,1}`). |
| `--epg-lang <ja\|en\|id>` | `ja` | Default EPG language for playlist/XMLTV endpoints. |
| `--enable-epg-translate` | `OFF` | Enable optional EPG translation by default on startup. |
| `--disable-epg-translate` | `OFF` | Force EPG translation OFF by default (Japanese only). |
| `--quiet-banner` | `OFF` | Hide the detailed startup usage banner. |

**Environment Variable:**

* `ABEMA_EPG_KEEP_DAYS`: Sets the default `--keep-days` value when the CLI flag is omitted.

![CLI Help Output](pic/cli-help.png)

---

## HTTP Endpoints

| Endpoint | Description |
| :--- | :--- |
| `GET /playlist/abema.m3u` | Generates the curated IPTV M3U playlist with catchup templates. |
| `GET /playlist/abema.xml` | Generates the XMLTV EPG (Japanese by default). |
| `GET /playlist/abema-en.xml` | XMLTV EPG path for English (requires `translate=1` or `--enable-epg-translate`). |
| `GET /playlist/abema-id.xml` | XMLTV EPG path for Indonesian (requires `translate=1` or `--enable-epg-translate`). |
| `GET /playlist/translate-status` | Returns JSON progress of background EPG translation jobs (`?lang=en\|id`). |
| `GET /live.abema/<host>/<path>.m3u8` | Proxies live HLS streams and rewrites segment/key URIs. |
| `GET /video.abema/<host>/<path>.m3u8` | Proxies VOD/slot HLS streams and rewrites segment/key URIs. |
| `GET /catchup.abema/<channel_id>` | Resolves and plays a catchup slot using `start`/`end`/`utc`/`duration` or `slot_id`. |
| `GET /catchup.abema/slots/<channel_id>` | Returns available timetable slots for a channel in JSON format. |
| `GET /fake-cm.ts` | Serves the local replacement MPEG-TS clip used during CM-Cut. |

---

## Query Parameters

### Stream Parameters (automatically propagated from M3U into HLS playlists)

| Parameter | Example | Description |
| :--- | :--- | :--- |
| `max_res` | `?max_res=720` | Caps maximum video height in master playlists (e.g., `480`, `720`, `1080`). |
| `max_bw` | `?max_bw=2500000` | Caps maximum stream bandwidth in bits/sec. |
| `pace_kbps` | `?pace_kbps=2000` | Throttles segment delivery rate in kbps (`0` = unlimited). |
| `cm_cut` | `?cm_cut=1` | Enables (`1`) or disables (`0`) commercial cutting (default: `1`). |
| `ignore_discont` | `?ignore_discont=1` | Removes `#EXT-X-DISCONTINUITY` tags from HLS manifests. |
| `debug_cm` | `?debug_cm=1` | Logs `#EXT-X-KEY`, cue tags, discontinuity counts, and `/tsad/` segments to `[CM-INSPECT]`. |

### Playlist, EPG & Catchup Parameters

| Parameter | Example | Description |
| :--- | :--- | :--- |
| `refresh` | `?refresh=1` | Forces a fresh fetch of the AbemaTV timetable cache. |
| `translate` / `epg_translate` | `?translate=1` | Explicitly enables (`1`) or disables (`0`) EPG translation for that request. |
| `lang` | `?lang=en` | Target EPG language (`ja`, `en`, `id`). Only translates when `translate=1` or enabled via CLI. |
| `strict_time` | `?strict_time=1` | Returns HTTP `404` on catchup miss instead of falling back to the live stream. |
| `slot_id` | `?slot_id=ABC123` | Plays a specific slot directly by its AbemaTV slot ID. |

---

## Optional EPG Translation

EPG translation is **disabled by default** so the server responds instantly with original Japanese titles and descriptions without making external translation requests.

### Enable per-request (server started normally)

```text
http://127.0.0.1:51041/playlist/abema.xml?lang=en&translate=1
http://127.0.0.1:51041/playlist/abema.xml?lang=id&translate=1
http://127.0.0.1:51041/playlist/abema.m3u?lang=en&translate=1
```

### Enable globally via CLI

```bash
python server.py --enable-epg-translate --epg-lang en
```

### Check translation progress

```text
http://127.0.0.1:51041/playlist/translate-status?lang=en
```

![EPG Translation Status JSON](pic/epg-translate-status.png)

---

## CM-Cut & Fake CM Generator

When `cm_cut=1` is active (default), the proxy strips commercial blocks marked by `#EXT-X-KEY:METHOD=NONE`, `#EXT-X-CUE-OUT`, or `/tsad/` URIs. If an entire manifest consists of CM segments, it serves `/fake-cm.ts` instead.

If `cm_fake.ts` does not exist when the server starts, `make_fake_ts.py` runs automatically. You can also run it manually:

```bash
# Generate default notice image and TS clip
python make_fake_ts.py

# Use a custom image in the same folder without overwriting the default
python make_fake_ts.py --image custom.png --no-generate-image

# Customize clip duration (seconds)
python make_fake_ts.py --duration 3
```

![Fake CM Notice Image](pic/cm-cut-notice.png)

---

## Catchup / Timeshift Usage

The M3U playlist includes `catchup="default" catchup-days="7"` templates that automatically pass `{utc}`, `{utcend}`, and `{duration}` to `/catchup.abema/<channel_id>`.

* **Exact / Edge / Nearest Matching**: The server checks exact slot containment first, then ±300s edge tolerance, and finally nearest slot within 1800s.
* **Inspect available slots**:

  ```text
  http://127.0.0.1:51041/catchup.abema/slots/abema-anime
  ```

![Catchup Playback Preview](pic/catchup-playback.png)

---

## Project Structure

```text
.
├── server.py          # Entry point, ThreadingHTTPServer, CLI argument parser
├── config.py          # Constants, defaults, USAGE_GUIDE, channel groups & titles
├── handler.py         # HTTP router (playlist, EPG, live, video, catchup, keys)
├── hls.py             # HLS manifest filtering, URI rewriting, CM-Cut logic
├── playlist.py        # M3U & XMLTV EPG builders, slot curation & keep-days filter
├── state.py           # Thread-safe cache (timetable, slot index, single-flight keys)
├── translator.py      # Optional background Google Translate queue & status tracker
├── utils.py           # Query parameter parsing & fake CM loader
├── abema_client.py    # AbemaTV API client & AES-128 license key decryption
├── make_fake_ts.py    # Generates cm_notice.png and cm_fake.ts
└── pic/               # Documentation screenshots & previews
```

---

## Troubleshooting & Notes

* **Catchup falls back to live TV**: Check the `[AbemaCatchup]` console logs. Add `&strict_time=1` to verify whether the slot is missing or the upstream manifest returned an error.
* **Verifying CM markers**: Append `&debug_cm=1` to a stream URL and inspect `[CM-INSPECT:...]` lines in the terminal.
* **Translation stays in Japanese**: Confirm that either `--enable-epg-translate` was passed at startup or `?translate=1` is present in the EPG URL alongside `lang=en` or `lang=id`.