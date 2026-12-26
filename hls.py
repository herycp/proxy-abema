from urllib.parse import urljoin, urlparse
import re

from config import FAKE_CM_PATH, PREFIX_LIVE, PREFIX_VIDEO
from state import STATE
from utils import append_query_params


def extract_channel_key(upstream_host: str, upstream_path: str) -> str:
    match = re.search(r"channel/([^/]+)/", upstream_path)
    if match:
        return match.group(1)
    return f"{upstream_host}:{upstream_path}"


def is_cm_segment_uri(uri: str) -> bool:
    clean = uri.strip().lower()
    return "/tsad/" in clean or clean.startswith("tsad/")


def inspect_cm_markers(channel_key: str, upstream_path: str, manifest_text: str):
    key_lines = [
        ln.strip()
        for ln in manifest_text.splitlines()
        if ln.strip().startswith("#EXT-X-KEY")
    ]
    disc_count = sum(
        1
        for ln in manifest_text.splitlines()
        if ln.strip().startswith("#EXT-X-DISCONTINUITY")
    )
    cue_lines = [ln.strip() for ln in manifest_text.splitlines() if "CUE" in ln]
    uris = [
        ln.strip()
        for ln in manifest_text.splitlines()
        if ln.strip() and not ln.strip().startswith("#")
    ]
    tsad_count = sum(1 for u in uris if is_cm_segment_uri(u))
    print(
        f"[CM-INSPECT:{channel_key}:{upstream_path}] keys={key_lines} disc={disc_count} "
        f"cues={cue_lines} tsad={tsad_count} sample_uris={uris[:3]}"
    )


def filter_master_manifest(
    manifest_text: str,
    max_height: int | None = None,
    max_bandwidth: int | None = None,
) -> str:
    if "#EXT-X-STREAM-INF" not in manifest_text:
        return manifest_text
    if max_height is None and max_bandwidth is None:
        return manifest_text

    lines = manifest_text.splitlines()
    filtered_lines = []
    skip_next_uri = False
    kept_variants = 0

    i = 0
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()

        if stripped.startswith("#EXT-X-STREAM-INF"):
            bw_match = re.search(r"BANDWIDTH=(\d+)", stripped)
            res_match = re.search(r"RESOLUTION=\d+x(\d+)", stripped)

            bw = int(bw_match.group(1)) if bw_match else None
            height = int(res_match.group(1)) if res_match else None

            too_high = False
            if max_height is not None and height is not None and height > max_height:
                too_high = True
            if max_bandwidth is not None and bw is not None and bw > max_bandwidth:
                too_high = True

            if too_high:
                skip_next_uri = True
                i += 1
                continue

            filtered_lines.append(line)
            kept_variants += 1
            skip_next_uri = False
            i += 1
            continue

        if skip_next_uri:
            if stripped and not stripped.startswith("#"):
                skip_next_uri = False
                i += 1
                continue

        filtered_lines.append(line)
        i += 1

    if kept_variants == 0:
        return manifest_text

    return "\n".join(filtered_lines) + "\n"


def rewrite_uri_value(
    prefix: str,
    upstream_host: str,
    base_url: str,
    uri_val: str,
    extra_pairs: list[tuple[str, str]],
) -> str:
    stripped = uri_val.strip()
    if not stripped:
        return uri_val

    if stripped == FAKE_CM_PATH or stripped.startswith(f"{FAKE_CM_PATH}?"):
        return stripped

    if stripped.startswith(PREFIX_LIVE) or stripped.startswith(PREFIX_VIDEO):
        return append_query_params(stripped, extra_pairs, overwrite=False)

    abs_url = urljoin(base_url, stripped)
    parsed_abs = urlparse(abs_url)
    if parsed_abs.scheme in ("http", "https") and parsed_abs.netloc:
        proxied = f"{prefix}/{parsed_abs.netloc}{parsed_abs.path}"
        if parsed_abs.query:
            proxied = f"{proxied}?{parsed_abs.query}"
        return append_query_params(proxied, extra_pairs, overwrite=False)

    proxied = f"{prefix}/{upstream_host}/{stripped.lstrip('/')}"
    return append_query_params(proxied, extra_pairs, overwrite=False)


def rewrite_relative_uris(
    prefix: str,
    upstream_host: str,
    base_url: str,
    manifest_text: str,
    propagated_params: list[tuple[str, str]] | None = None,
) -> str:
    extra_pairs = propagated_params or []
    rewritten_lines = []
    for line in manifest_text.splitlines():
        stripped = line.strip()
        if not stripped:
            rewritten_lines.append(line)
            continue

        if stripped.startswith("#"):
            if "URI=" in line and not stripped.startswith("#EXT-X-KEY"):
                def _replace_attr_uri(match: re.Match) -> str:
                    orig_uri = match.group(1)
                    new_uri = rewrite_uri_value(
                        prefix, upstream_host, base_url, orig_uri, extra_pairs
                    )
                    return f'URI="{new_uri}"'

                line = re.sub(r'URI="([^"]+)"', _replace_attr_uri, line)
            rewritten_lines.append(line)
            continue

        rewritten_lines.append(
            rewrite_uri_value(prefix, upstream_host, base_url, stripped, extra_pairs)
        )

    return "\n".join(rewritten_lines) + "\n"


def apply_cm_cut(channel_key: str, manifest_text: str) -> str:
    if "#EXT-X-STREAM-INF" in manifest_text:
        return manifest_text

    cm_key_tag = "#EXT-X-KEY:METHOD=NONE"
    active_key_tag = "#EXT-X-KEY:"
    cue_out_tag = "#EXT-X-CUE-OUT"
    cue_in_tag = "#EXT-X-CUE-IN"

    lines = manifest_text.splitlines()
    has_cm_marker = any((cm_key_tag in ln) or (cue_out_tag in ln) for ln in lines)

    with STATE.lock:
        in_cm = STATE.cm_status_by_channel.get(channel_key, False)
        if in_cm and not has_cm_marker:
            if any((active_key_tag in ln and cm_key_tag not in ln) for ln in lines):
                in_cm = False

        out_lines: list[str] = []
        pending_extinf: str | None = None

        for raw_line in lines:
            line = raw_line
            stripped = raw_line.strip()

            if not stripped:
                continue

            if cm_key_tag in stripped or cue_out_tag in stripped:
                in_cm = True
                pending_extinf = None
                continue

            if cue_in_tag in stripped:
                in_cm = False
                pending_extinf = None
                continue

            if stripped.startswith(active_key_tag) and cm_key_tag not in stripped:
                in_cm = False
                out_lines.append(line)
                continue

            if stripped.startswith("#EXTINF"):
                pending_extinf = line
                continue

            if not stripped.startswith("#"):
                if in_cm or is_cm_segment_uri(stripped):
                    pending_extinf = None
                    continue

                if pending_extinf is not None:
                    out_lines.append(pending_extinf)
                    pending_extinf = None
                out_lines.append(line)
                continue

            out_lines.append(line)

        STATE.cm_status_by_channel[channel_key] = in_cm

    cleaned = []
    remaining_segments = 0
    for idx, line in enumerate(out_lines):
        stripped = line.strip()
        if stripped.startswith("#EXTINF"):
            next_line = out_lines[idx + 1].strip() if idx + 1 < len(out_lines) else ""
            if not next_line or next_line.startswith("#"):
                continue
        if stripped and not stripped.startswith("#"):
            remaining_segments += 1
        cleaned.append(line)

    if remaining_segments == 0 and (channel_key == "commercial" or has_cm_marker):
        for _ in range(3):
            cleaned.append("#EXTINF:2.0,")
            cleaned.append(FAKE_CM_PATH)

    result = "\n".join(cleaned)
    return (result + "\n") if result else manifest_text
