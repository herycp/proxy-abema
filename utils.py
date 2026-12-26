from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
import subprocess
import sys

from config import (
    CATCHUP_ONLY_PARAMS,
    CM_FAKE_TS_PATH,
    FAKE_CM_GENERATOR_SCRIPT,
    PROPAGATED_STREAM_PARAMS,
    SCRIPT_DIR,
)


def is_valid_ts_file(ts_path: Path) -> bool:
    if not ts_path.is_file():
        return False
    try:
        data = ts_path.read_bytes()
        return len(data) >= 188 and data[0] == 0x47
    except OSError:
        return False


def load_fake_cm_ts(
    ts_path: Path = CM_FAKE_TS_PATH,
    generator_script: Path = FAKE_CM_GENERATOR_SCRIPT,
) -> bytes:
    """Read cm_fake.ts from the script folder; if missing, run the generator script."""
    if is_valid_ts_file(ts_path):
        return ts_path.read_bytes()

    if not generator_script.is_file():
        print(f"[FakeCM] Warning: {generator_script} not found.")
        return b""

    print(f"[FakeCM] {ts_path.name} not found, running {generator_script.name}...")
    proc = subprocess.run(
        [sys.executable, str(generator_script), "--output", str(ts_path)],
        cwd=str(SCRIPT_DIR),
        capture_output=True,
        text=True,
        timeout=60,
    )
    if proc.stdout:
        print(proc.stdout.strip())
    if proc.returncode != 0:
        err_msg = proc.stderr.strip() if proc.stderr else f"exit code {proc.returncode}"
        print(f"[FakeCM] Failed running {generator_script.name}: {err_msg}")
        return b""

    if is_valid_ts_file(ts_path):
        return ts_path.read_bytes()

    print(f"[FakeCM] Generated file {ts_path.name} is invalid.")
    return b""


def parse_bool_param(query: dict, key: str, default: bool) -> bool:
    if key not in query or not query[key]:
        return default
    val = query[key][0].strip().lower()
    if val in ("1", "true", "yes", "on"):
        return True
    if val in ("0", "false", "no", "off"):
        return False
    return default


def parse_optional_int(query: dict, key: str, default: int | None) -> int | None:
    if key not in query or not query[key]:
        return default
    val = query[key][0].strip()
    if val == "" or val.lower() in ("none", "off", "0"):
        return None
    return int(val) if val.isdigit() else default


def parse_pace_kbps(query: dict, default: float) -> float:
    if "pace_kbps" not in query or not query["pace_kbps"]:
        return default
    val = query["pace_kbps"][0].strip()
    try:
        parsed = float(val)
        return max(0.0, parsed)
    except ValueError:
        return default


def parse_epoch_param(query: dict, key: str) -> float | None:
    if key not in query or not query[key]:
        return None
    raw = query[key][0].strip()
    if not raw or raw.lower() in ("{timestamp}", "{end}", "{duration}", "{utc}", "{utcend}", "utc", "lutc"):
        return None
    try:
        val = float(raw)
        return val / 1000.0 if val > 1e12 else val
    except ValueError:
        return None


def extract_propagated_params(query: dict) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    for key in PROPAGATED_STREAM_PARAMS:
        if key in query and query[key]:
            raw_val = query[key][0].strip()
            if raw_val != "":
                pairs.append((key, raw_val))
    return pairs


def append_query_params(url: str, extra_pairs: list[tuple[str, str]], overwrite: bool = True) -> str:
    if not extra_pairs:
        return url
    parts = urlsplit(url)
    existing = dict(parse_qsl(parts.query, keep_blank_values=True))
    for k, v in extra_pairs:
        if overwrite or k not in existing:
            existing[k] = v
    new_query = urlencode(existing)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, new_query, parts.fragment))


def build_upstream_query_string(raw_query: str) -> str:
    if not raw_query:
        return ""
    proxy_only_keys = set(PROPAGATED_STREAM_PARAMS) | set(CATCHUP_ONLY_PARAMS) | {"refresh"}
    kept = [
        (k, v)
        for k, v in parse_qsl(raw_query, keep_blank_values=True)
        if k not in proxy_only_keys
    ]
    return urlencode(kept)
