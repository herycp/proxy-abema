from concurrent.futures import ThreadPoolExecutor
import threading
import time

from abema_client import ABEMA_CLIENT
from config import LICENSE_CACHE_TTL, TIMETABLE_CACHE_TTL

LICENSE_EXECUTOR = ThreadPoolExecutor(max_workers=4)


class ProxyState:
    def __init__(
        self,
        timetable_ttl: int = TIMETABLE_CACHE_TTL,
        license_ttl: int = LICENSE_CACHE_TTL,
    ):
        self.lock = threading.Lock()
        self.last_orig_host = None
        self.cm_status_by_channel = {}

        # Timetable cache + slot index per channel
        self.timetable_ttl = timetable_ttl
        self.timetable_data = None
        self.timetable_fetched_at = 0.0
        self.slots_by_channel: dict[str, list[dict]] = {}
        self.slots_by_id: dict[str, dict] = {}

        # License key cache: ticket -> (fetched_at_monotonic, bytes_key)
        self.license_ttl = license_ttl
        self.license_cache: dict[str, tuple[float, bytes]] = {}
        self.license_inflight: dict[str, threading.Event] = {}

    def _rebuild_slot_index(self, timetable: dict):
        by_ch: dict[str, list[dict]] = {}
        by_id: dict[str, dict] = {}
        for slot in timetable.get("slots") or []:
            ch_id = str(slot.get("channelId") or "")
            slot_id = str(slot.get("id") or "")
            if not ch_id or not slot_id:
                continue
            start_at = float(slot.get("startAt", 0) or 0)
            end_at = float(slot.get("endAt", 0) or 0)
            flags = slot.get("flags") or {}
            entry = {
                "id": slot_id,
                "channelId": ch_id,
                "startAt": start_at,
                "endAt": end_at,
                "title": slot.get("title", ""),
                "timeshiftFree": bool(flags.get("timeshiftFree", False)),
                "raw": slot,
            }
            by_ch.setdefault(ch_id, []).append(entry)
            by_id[slot_id] = entry

        for ch_id in by_ch:
            by_ch[ch_id].sort(key=lambda item: item["startAt"])

        self.slots_by_channel = by_ch
        self.slots_by_id = by_id

    def get_timetable(self, force_refresh: bool = False):
        now = time.monotonic()
        with self.lock:
            is_valid = (
                self.timetable_data is not None
                and not force_refresh
                and (now - self.timetable_fetched_at) < self.timetable_ttl
            )
            if is_valid:
                return self.timetable_data
            stale_data = self.timetable_data

        try:
            fresh_data = ABEMA_CLIENT.call_api("v1/timetable/dataSet", {"debug": "false"})
            if not isinstance(fresh_data, dict):
                raise ValueError("Invalid timetable payload")

            with self.lock:
                self.timetable_data = fresh_data
                self.timetable_fetched_at = time.monotonic()
                self._rebuild_slot_index(fresh_data)
            return fresh_data
        except Exception:
            if stale_data is not None:
                return stale_data
            raise

    def get_slots_for_channel(self, channel_id: str) -> list[dict]:
        self.get_timetable()
        with self.lock:
            return list(self.slots_by_channel.get(channel_id) or [])

    def get_slot_by_id(self, slot_id: str) -> dict | None:
        self.get_timetable()
        with self.lock:
            return self.slots_by_id.get(slot_id)

    def find_slot_for_channel(
        self,
        channel_id: str,
        start_ts: float,
        end_ts: float | None = None,
        tolerance_sec: int = 300,
        max_distance_sec: int = 1800,
    ) -> dict | None:
        slots = self.get_slots_for_channel(channel_id)
        if not slots:
            return None

        containing = [
            item for item in slots
            if item["startAt"] <= start_ts < item["endAt"]
        ]
        if containing:
            containing.sort(key=lambda item: (start_ts - item["startAt"], item["endAt"]))
            chosen = containing[0]
            print(
                f"[SlotMatch] EXACT ch={channel_id} req={int(start_ts)} "
                f"-> slot={chosen['id']} [{int(chosen['startAt'])}..{int(chosen['endAt'])}] "
                f"title={chosen['title']!r}"
            )
            return chosen["raw"]

        near_edge = []
        for item in slots:
            s_at, e_at = item["startAt"], item["endAt"]
            if (s_at - tolerance_sec) <= start_ts <= (e_at + tolerance_sec):
                edge_dist = min(abs(start_ts - s_at), abs(start_ts - e_at))
                near_edge.append((edge_dist, item))
        if near_edge:
            near_edge.sort(key=lambda x: x[0])
            edge_dist, chosen = near_edge[0]
            print(
                f"[SlotMatch] EDGE({int(edge_dist)}s) ch={channel_id} req={int(start_ts)} "
                f"-> slot={chosen['id']} [{int(chosen['startAt'])}..{int(chosen['endAt'])}] "
                f"title={chosen['title']!r}"
            )
            return chosen["raw"]

        best_item = None
        best_dist = float("inf")
        for item in slots:
            s_at, e_at = item["startAt"], item["endAt"]
            if start_ts < s_at:
                dist = s_at - start_ts
            elif start_ts > e_at:
                dist = start_ts - e_at
            else:
                dist = 0.0
            if dist < best_dist:
                best_dist = dist
                best_item = item

        if best_item is not None and best_dist <= max_distance_sec:
            print(
                f"[SlotMatch] NEAREST({int(best_dist)}s) ch={channel_id} req={int(start_ts)} "
                f"-> slot={best_item['id']} [{int(best_item['startAt'])}..{int(best_item['endAt'])}] "
                f"title={best_item['title']!r}"
            )
            return best_item["raw"]

        print(
            f"[SlotMatch] MISS ch={channel_id} req={int(start_ts)} "
            f"slots={len(slots)} range=[{int(slots[0]['startAt'])}..{int(slots[-1]['endAt'])}]"
        )
        return None

    def prefetch_license_key(self, ticket: str):
        if not ticket:
            return
        with self.lock:
            cached = self.license_cache.get(ticket)
            if cached is not None and (time.monotonic() - cached[0]) < self.license_ttl:
                return
            if ticket in self.license_inflight:
                return
        LICENSE_EXECUTOR.submit(self._safe_prefetch_worker, ticket)

    def _safe_prefetch_worker(self, ticket: str):
        try:
            self.get_license_key(ticket, timeout=8.0)
        except Exception:
            pass

    def get_license_key(self, ticket: str, timeout: float = 8.0) -> bytes:
        deadline = time.monotonic() + timeout
        while True:
            now = time.monotonic()
            with self.lock:
                cached = self.license_cache.get(ticket)
                if cached is not None:
                    fetched_at, key_bytes = cached
                    if (now - fetched_at) < self.license_ttl:
                        return key_bytes

                inflight_event = self.license_inflight.get(ticket)
                if inflight_event is None:
                    event = threading.Event()
                    self.license_inflight[ticket] = event
                    is_owner = True
                else:
                    is_owner = False

            if not is_owner:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("License key wait timed out")
                inflight_event.wait(timeout=remaining)
                continue

            try:
                key_bytes = ABEMA_CLIENT.get_videokey_from_ticket(ticket)
                with self.lock:
                    self.license_cache[ticket] = (time.monotonic(), key_bytes)
                return key_bytes
            finally:
                with self.lock:
                    ev = self.license_inflight.pop(ticket, None)
                    if ev is not None:
                        ev.set()


STATE = ProxyState(
    timetable_ttl=TIMETABLE_CACHE_TTL,
    license_ttl=LICENSE_CACHE_TTL,
)
