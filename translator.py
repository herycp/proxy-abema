from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import quote
import json
import threading
import time

from abema_client import SESSION

_TRANSLATE_CACHE: dict[tuple[str, str], str] = {}
_CACHE_LOCK = threading.Lock()
_REQUEST_LOCK = threading.Lock()
_LAST_REQ_AT = 0.0
_MIN_INTERVAL_SEC = 0.04

_JOBS: dict[str, dict] = {}
_JOBS_LOCK = threading.Lock()


def translate_text(text: str, target_lang: str, source_lang: str = "ja") -> str:
    clean = (text or "").strip()
    target = (target_lang or "").strip().lower()
    if not clean or target in ("", "ja", "jp", "orig", "raw"):
        return text

    cache_key = (target, clean)
    with _CACHE_LOCK:
        cached = _TRANSLATE_CACHE.get(cache_key)
        if cached is not None:
            return cached

    url = (
        "https://translate.googleapis.com/translate_a/single"
        f"?client=gtx&sl={quote(source_lang)}&tl={quote(target)}&dt=t&q={quote(clean)}"
    )

    translated = clean
    try:
        with _REQUEST_LOCK:
            global _LAST_REQ_AT
            now = time.monotonic()
            wait = _MIN_INTERVAL_SEC - (now - _LAST_REQ_AT)
            if wait > 0:
                time.sleep(wait)
            resp = SESSION.get(url, timeout=(3, 6))
            _LAST_REQ_AT = time.monotonic()

        if resp.status_code == 200:
            payload = resp.json()
            if isinstance(payload, list) and payload and isinstance(payload[0], list):
                parts = [
                    seg[0]
                    for seg in payload[0]
                    if isinstance(seg, list) and seg and isinstance(seg[0], str)
                ]
                joined = "".join(parts).strip()
                if joined:
                    translated = joined
    except (json.JSONDecodeError, Exception):
        translated = clean

    with _CACHE_LOCK:
        _TRANSLATE_CACHE[cache_key] = translated

    return translated


def translate_batch(
    texts: list[str],
    target_lang: str,
    source_lang: str = "ja",
    max_workers: int = 6,
    max_total_sec: float = 25.0,
) -> dict[str, str]:
    target = (target_lang or "").strip().lower()
    unique_texts = [t.strip() for t in dict.fromkeys(texts) if (t or "").strip()]
    result: dict[str, str] = {t: t for t in unique_texts}

    if not unique_texts or target in ("", "ja", "jp", "orig", "raw"):
        return result

    pending: list[str] = []
    with _CACHE_LOCK:
        for t in unique_texts:
            cached = _TRANSLATE_CACHE.get((target, t))
            if cached is not None:
                result[t] = cached
            else:
                pending.append(t)

    if not pending:
        return result

    deadline = time.monotonic() + max_total_sec
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = {
            pool.submit(translate_text, t, target, source_lang): t
            for t in pending
        }
        for fut in as_completed(futures, timeout=max(1.0, max_total_sec)):
            orig = futures[fut]
            try:
                result[orig] = fut.result(timeout=2.0)
            except Exception:
                result[orig] = orig
            if time.monotonic() >= deadline:
                break

    return result


def get_translation_status(lang: str | None = None) -> dict:
    with _JOBS_LOCK:
        if lang:
            key = lang.strip().lower()
            return dict(
                _JOBS.get(key)
                or {
                    "lang": key,
                    "status": "idle",
                    "raw_total": 0,
                    "unique_after_dedup": 0,
                    "dedup_removed": 0,
                    "dedup_percent": 0.0,
                    "total": 0,
                    "cached_skipped": 0,
                    "queued_for_translate": 0,
                    "done": 0,
                    "percent": 0.0,
                    "updated_at": 0.0,
                }
            )
        return {k: dict(v) for k, v in _JOBS.items()}


def start_translation_job(
    texts: list[str],
    target_lang: str,
    source_lang: str = "ja",
    raw_total: int | None = None,
    unique_after_dedup: int | None = None,
) -> dict:
    target = (target_lang or "").strip().lower()
    cleaned = [t.strip() for t in (texts or []) if (t or "").strip()]
    unique_texts = list(dict.fromkeys(cleaned))

    raw_count = len(cleaned) if raw_total is None else max(0, int(raw_total))
    dedup_count = (
        len(unique_texts)
        if unique_after_dedup is None
        else max(0, int(unique_after_dedup))
    )
    removed_count = max(0, raw_count - dedup_count)
    removed_pct = round((removed_count / raw_count) * 100, 1) if raw_count > 0 else 0.0

    if not unique_texts or target in ("", "ja", "jp", "orig", "raw"):
        return get_translation_status(target)

    pending: list[str] = []
    with _CACHE_LOCK:
        for t in unique_texts:
            if (target, t) not in _TRANSLATE_CACHE:
                pending.append(t)

    cached_count = len(unique_texts) - len(pending)

    with _JOBS_LOCK:
        current = _JOBS.get(target)
        if current and current.get("status") == "running":
            current.update(
                {
                    "raw_total": raw_count,
                    "unique_after_dedup": dedup_count,
                    "dedup_removed": removed_count,
                    "dedup_percent": removed_pct,
                    "total": len(unique_texts),
                    "cached_skipped": cached_count,
                    "queued_for_translate": len(pending),
                }
            )
            return dict(current)

        job = {
            "lang": target,
            "status": "running" if pending else "done",
            "raw_total": raw_count,
            "unique_after_dedup": dedup_count,
            "dedup_removed": removed_count,
            "dedup_percent": removed_pct,
            "total": len(unique_texts),
            "cached_skipped": cached_count,
            "queued_for_translate": len(pending),
            "done": cached_count,
            "percent": (
                100.0
                if not pending
                else round((cached_count / len(unique_texts)) * 100, 1)
            ),
            "updated_at": time.time(),
        }
        _JOBS[target] = job

    if not pending:
        return dict(job)

    def _worker():
        with ThreadPoolExecutor(max_workers=6) as pool:
            futures = [pool.submit(translate_text, t, target, source_lang) for t in pending]
            for fut in as_completed(futures):
                try:
                    fut.result(timeout=6.0)
                except Exception:
                    pass
                with _JOBS_LOCK:
                    st = _JOBS.get(target)
                    if st:
                        st["done"] = min(st["total"], st["done"] + 1)
                        st["percent"] = round((st["done"] / max(1, st["total"])) * 100, 1)
                        st["updated_at"] = time.time()
        with _JOBS_LOCK:
            st = _JOBS.get(target)
            if st:
                st["status"] = "done"
                st["done"] = st["total"]
                st["percent"] = 100.0
                st["updated_at"] = time.time()

    threading.Thread(target=_worker, daemon=True).start()
    return dict(job)