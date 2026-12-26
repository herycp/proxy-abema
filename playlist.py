from collections import Counter, defaultdict
from urllib.parse import urlencode
import datetime
import html
import re

import config as app_config
from config import (
    CHANNEL_GROUP_RULES,
    CURATED_CHANNEL_TITLES,
    DEFAULT_EPG_KEEP_DAYS,
    DEFAULT_EPG_LANG,
    DEFAULT_EPG_TRANSLATE,
    GROUP_ORDER,
    HOST,
    PORT,
    PREFIX_CATCHUP,
    PREFIX_LIVE,
    PREFIX_PLAYLIST,
)
from translator import start_translation_job, translate_batch
from utils import append_query_params


def format_xmltv_ts(utime) -> str:
    dt = datetime.datetime.fromtimestamp(float(utime), datetime.timezone.utc)
    return dt.strftime("%Y%m%d%H%M%S +0000")


def classify_channel_group(ch_id: str) -> str:
    ch_lower = (ch_id or "").strip().lower()
    for group_name, keywords in CHANNEL_GROUP_RULES:
        for kw in keywords:
            if kw in ch_lower:
                return group_name
    return "Abema Channels"


def resolve_channel_title(ch_id: str, fallback_name: str = "") -> str:
    raw_id = (ch_id or "").strip()
    ch_lower = raw_id.lower()
    api_name = (fallback_name or "").strip()

    if ch_lower in CURATED_CHANNEL_TITLES:
        base_title = CURATED_CHANNEL_TITLES[ch_lower]
    else:
        m = re.match(r"^(.+?)-(\d+)$", ch_lower)
        if m and m.group(1) in CURATED_CHANNEL_TITLES:
            base_title = f"{CURATED_CHANNEL_TITLES[m.group(1)]} {m.group(2)}"
        else:
            base_title = " ".join(part.capitalize() for part in raw_id.split("-") if part)

    if not base_title:
        return api_name or raw_id

    if api_name and api_name.lower() != base_title.lower():
        return f"{base_title} ({api_name})"

    return base_title


def _channel_sort_key(ch: dict) -> tuple[int, str, str]:
    ch_id = str(ch.get("id", ""))
    group = classify_channel_group(ch_id)
    try:
        group_idx = GROUP_ORDER.index(group)
    except ValueError:
        group_idx = len(GROUP_ORDER)
    title = resolve_channel_title(ch_id, str(ch.get("name", "")))
    return (group_idx, title.lower(), ch_id.lower())


def _slot_schedule_sort_key(slot: dict) -> tuple[float, float, str, str]:
    return (
        float(slot.get("startAt", 0) or 0),
        float(slot.get("endAt", 0) or 0),
        str(slot.get("channelId") or ""),
        str(slot.get("id") or ""),
    )


def _epg_filename_for_lang(lang: str) -> str:
    norm = (lang or "ja").strip().lower()
    if norm in ("en", "eng"):
        return "abema-en.xml"
    if norm in ("id", "ind"):
        return "abema-id.xml"
    return "abema.xml"


def compute_keep_day_offsets(keep_days: int) -> set[int]:
    """
    Hitung offset hari relatif terhadap hari ini (0), selang-seling belakang lalu depan:
      1 -> {0}
      2 -> {-1, 0}
      3 -> {-1, 0, 1}
      4 -> {-2, -1, 0, 1}
      5 -> {-2, -1, 0, 1, 2}
    """
    n = max(1, int(keep_days))
    offsets = {0}
    step = 1
    while len(offsets) < n:
        offsets.add(-step)
        if len(offsets) < n:
            offsets.add(step)
        step += 1
    return offsets


def filter_slots_by_keep_days(
    slots: list[dict],
    keep_days: int = DEFAULT_EPG_KEEP_DAYS,
    tz: datetime.tzinfo | None = None,
) -> list[dict]:
    if not slots or keep_days <= 0:
        return list(slots or [])

    zone = tz or datetime.timezone(datetime.timedelta(hours=9))
    today = datetime.datetime.now(zone).date()
    offsets = compute_keep_day_offsets(keep_days)
    allowed_dates = {today + datetime.timedelta(days=off) for off in offsets}

    filtered: list[dict] = []
    for slot in slots:
        start_at = float(slot.get("startAt", 0) or 0)
        end_at = float(slot.get("endAt", 0) or 0)
        if start_at <= 0 and end_at <= 0:
            filtered.append(slot)
            continue

        s_date = datetime.datetime.fromtimestamp(start_at or end_at, zone).date()
        e_date = datetime.datetime.fromtimestamp(end_at or start_at, zone).date()
        if s_date in allowed_dates or e_date in allowed_dates:
            filtered.append(slot)

    return filtered


def curate_slots(slots: list[dict]) -> list[dict]:
    """
    Kurasi & deduplikasi slot identik:
    - Prioritas unik berdasarkan slot['id'] jika ada.
    - Fallback ke (channelId, startAt, endAt, title).
    - Jika duplikat, simpan entri dengan metadata paling lengkap.
    """
    curated_by_key: dict[str, dict] = {}
    order: list[str] = []

    def _completeness(s: dict) -> int:
        score = 0
        if str(s.get("content") or "").strip():
            score += 2
        if str(s.get("displayProgramId") or "").strip():
            score += 1
        if str(s.get("title") or "").strip():
            score += 1
        return score

    for slot in slots or []:
        slot_id = str(slot.get("id") or "").strip()
        if slot_id:
            key = f"id:{slot_id}"
        else:
            key = (
                f"sig:{slot.get('channelId', '')}|"
                f"{int(float(slot.get('startAt', 0) or 0))}|"
                f"{int(float(slot.get('endAt', 0) or 0))}|"
                f"{str(slot.get('title') or '').strip()}"
            )

        if key not in curated_by_key:
            curated_by_key[key] = slot
            order.append(key)
        elif _completeness(slot) > _completeness(curated_by_key[key]):
            curated_by_key[key] = slot

    return [curated_by_key[k] for k in order]


def curate_translation_queue(
    slots: list[dict],
    translate_desc: bool = False,
    min_title_count: int = 1,
    max_items: int | None = None,
) -> tuple[list[str], set[str]]:
    """
    Kurasi antrean terjemahan berdasarkan total durasi jam tayang & frekuensi:
    - Hitung total durasi (detik) dan jumlah slot per title.
    - Prioritaskan title dengan jam tayang terbesar.
    - Kembalikan (queue_texts, allowed_titles_for_translate).
    """
    title_count: Counter[str] = Counter()
    title_seconds: defaultdict[str, float] = defaultdict(float)
    desc_count: Counter[str] = Counter()

    for slot in slots or []:
        title = str(slot.get("title") or "").strip()
        content = str(slot.get("content") or "").strip()
        start_at = float(slot.get("startAt", 0) or 0)
        end_at = float(slot.get("endAt", 0) or 0)
        dur = max(0.0, end_at - start_at) if (end_at > start_at) else 0.0

        if title:
            title_count[title] += 1
            title_seconds[title] += dur
        if translate_desc and content:
            desc_count[content] += 1

    ranked_titles = sorted(
        title_count.keys(),
        key=lambda t: (-title_seconds[t], -title_count[t], t),
    )
    eligible_titles = [
        t for t in ranked_titles if title_count[t] >= max(1, int(min_title_count))
    ]
    if max_items is not None and max_items > 0:
        eligible_titles = eligible_titles[:max_items]

    allowed_titles = set(eligible_titles)
    queue: list[str] = list(eligible_titles)

    if translate_desc and desc_count:
        ranked_descs = sorted(desc_count.keys(), key=lambda d: (-desc_count[d], d))
        for d in ranked_descs:
            if max_items is not None and max_items > 0 and len(queue) >= max_items * 2:
                break
            queue.append(d)

    return queue, allowed_titles


def build_m3u_playlist(
    timetable: dict,
    host_header: str | None = None,
    propagated_params: list[tuple[str, str]] | None = None,
    epg_lang: str = DEFAULT_EPG_LANG,
    translate_epg: bool = DEFAULT_EPG_TRANSLATE,
) -> str:
    extra_pairs = propagated_params or []
    host_val = host_header or f"{HOST}:{PORT}"
    base_http = f"http://{host_val}"
    effective_lang = (epg_lang or "ja").strip().lower() if translate_epg else "ja"
    epg_file = _epg_filename_for_lang(effective_lang)
    tvg_url = f"{base_http}{PREFIX_PLAYLIST}{epg_file}"
    if translate_epg and effective_lang in ("en", "eng", "id", "ind"):
        tvg_url = f"{tvg_url}?translate=1"

    channels = sorted(timetable.get("channels", []), key=_channel_sort_key)

    lines = [f'#EXTM3U url-tvg="{tvg_url}" refresh="3600"\n']
    for ch in channels:
        ch_id = str(ch.get("id", ""))
        raw_name = str(ch.get("name", ""))
        group_title = classify_channel_group(ch_id)
        title = resolve_channel_title(ch_id, raw_name)
        logo = f"https://image.p-c2-x.abema-tv.com/image/channels/{ch_id}/logo.png"
        stream_url = (
            f"{base_http}{PREFIX_LIVE}/ds-linear-abematv.akamaized.net/"
            f"channel/{ch_id}/playlist.m3u8"
        )
        stream_url = append_query_params(stream_url, extra_pairs, overwrite=False)

        catchup_source = (
            f"{base_http}{PREFIX_CATCHUP}/{ch_id}"
            f"?start={{utc}}&end={{utcend}}&duration={{duration}}"
        )
        if extra_pairs:
            catchup_source = f"{catchup_source}&{urlencode(extra_pairs)}"

        lines.append(
            f'#EXTINF:-1 tvg-id="{ch_id}" tvg-logo="{logo}" group-title="{group_title}" '
            f'catchup="default" catchup-days="7" catchup-source="{catchup_source}", {title}'
        )
        lines.append(f"{stream_url}\n")

    return "\n".join(lines)


def build_xmltv_epg(
    timetable: dict,
    lang: str = "ja",
    async_translate: bool = True,
    translate_desc: bool = False,
    min_title_count: int = 1,
    max_translate_items: int | None = 600,
    translate_enabled: bool = DEFAULT_EPG_TRANSLATE,
) -> str:
    target_lang = (lang or "ja").strip().lower()
    if target_lang in ("eng",):
        target_lang = "en"
    elif target_lang in ("ind",):
        target_lang = "id"

    should_translate = bool(translate_enabled) and target_lang in ("en", "id")
    if not should_translate:
        target_lang = "ja"

    lines = ["<?xml version='1.0' encoding='UTF-8'?>", "<tv>"]
    channels = sorted(timetable.get("channels", []), key=_channel_sort_key)
    for ch in channels:
        ch_id_raw = str(ch.get("id", ""))
        ch_id = html.escape(ch_id_raw)
        raw_name = str(ch.get("name", ""))
        title = html.escape(resolve_channel_title(ch_id_raw, raw_name))
        logo = html.escape(
            f"https://image.p-c2-x.abema-tv.com/image/channels/{ch_id}/logo.png"
        )
        lines.append(
            f'<channel id="{ch_id}">\n'
            f'  <display-name>{title}</display-name>\n'
            f'  <icon src="{logo}" />\n'
            f"</channel>"
        )

    keep_days = max(
        1, int(getattr(app_config, "DEFAULT_EPG_KEEP_DAYS", DEFAULT_EPG_KEEP_DAYS))
    )
    filtered_slots = filter_slots_by_keep_days(
        timetable.get("slots", []), keep_days=keep_days
    )
    curated_slots = curate_slots(filtered_slots)
    scheduled_slots = sorted(curated_slots, key=_slot_schedule_sort_key)

    translations: dict[str, str] = {}
    allowed_titles: set[str] = set()
    if should_translate:
        raw_texts: list[str] = []
        for slot in scheduled_slots:
            t = str(slot.get("title") or "").strip()
            d = str(slot.get("content") or "").strip()
            if t:
                raw_texts.append(t)
            if translate_desc and d:
                raw_texts.append(d)

        raw_total = len(raw_texts)
        unique_total = len(set(raw_texts))

        to_translate, allowed_titles = curate_translation_queue(
            scheduled_slots,
            translate_desc=translate_desc,
            min_title_count=min_title_count,
            max_items=max_translate_items,
        )

        if async_translate:
            start_translation_job(
                to_translate,
                target_lang=target_lang,
                source_lang="ja",
                raw_total=raw_total,
                unique_after_dedup=unique_total,
            )
            translations = translate_batch(
                to_translate,
                target_lang=target_lang,
                source_lang="ja",
                max_workers=4,
                max_total_sec=2.0,
            )
        else:
            translations = translate_batch(
                to_translate,
                target_lang=target_lang,
                source_lang="ja",
                max_workers=6,
                max_total_sec=30.0,
            )

    for slot in scheduled_slots:
        ch_id = html.escape(str(slot.get("channelId", "")))
        slot_id = html.escape(str(slot.get("id", "")))
        start = format_xmltv_ts(slot.get("startAt", 0))
        stop = format_xmltv_ts(slot.get("endAt", 0))

        raw_title = str(slot.get("title", ""))
        raw_desc = str(slot.get("content", ""))
        if should_translate:
            t_clean = raw_title.strip()
            if t_clean in allowed_titles:
                raw_title = translations.get(t_clean, raw_title)
            if translate_desc and raw_desc.strip():
                raw_desc = translations.get(raw_desc.strip(), raw_desc)

        title = html.escape(raw_title)
        desc = html.escape(raw_desc)
        prog_id = html.escape(str(slot.get("displayProgramId", "")))
        icon = html.escape(
            f"https://image.p-c2-x.abema-tv.com/image/programs/{prog_id}/thumb001.png"
        )
        lines.append(
            f'<programme channel="{ch_id}" start="{start}" stop="{stop}" catchup-id="{slot_id}">\n'
            f"  <title>{title}</title>\n"
            f"  <desc>{desc}</desc>\n"
            f'  <icon src="{icon}" />\n'
            f"</programme>"
        )

    lines.append("</tv>")
    return "\n".join(lines)