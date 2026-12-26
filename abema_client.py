from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from requests.adapters import HTTPAdapter
from urllib.parse import unquote
from urllib3.util.retry import Retry
import base64
import hashlib
import hmac
import threading
import time
import uuid
import requests


def build_session() -> requests.Session:
    session = requests.Session()
    retry = Retry(
        total=2,
        connect=2,
        read=1,
        backoff_factor=0.25,
        status_forcelist=(502, 503, 504),
        allowed_methods=frozenset(["GET", "HEAD", "POST"]),
        raise_on_status=False,
    )
    adapter = HTTPAdapter(pool_connections=32, pool_maxsize=32, max_retries=retry)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    session.headers.update(
        {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
            )
        }
    )
    return session


def _decode_base58(
    value: str,
    alphabet: str = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz",
) -> int:
    base = len(alphabet)
    num = 0
    for ch in value:
        idx = alphabet.find(ch)
        if idx < 0:
            raise ValueError(f"Invalid base58 character: {ch!r}")
        num = num * base + idx
    return num


def _aes_ecb_decrypt(ciphertext: bytes, key: bytes) -> bytes:
    cipher = Cipher(algorithms.AES(key), modes.ECB())
    decryptor = cipher.decryptor()
    return decryptor.update(ciphertext) + decryptor.finalize()


class AbemaNativeClient:
    """Standalone AbemaTV API & HLS license key client without yt-dlp."""

    _STRTABLE = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
    _HKEY = bytes.fromhex("3AF0298C219469522A313570E8583005A642E73EDD58E3EA2FB7339D3DF1597E")
    _SECRETKEY = (
        b"v+Gjs=25Aw5erR!J8ZuvRrCx*rGswhB&qdHd_SYerEWdU&a?3DzN9BRbp5KwY4hEmcj5#fykMjJ="
        b"AuWz5GSMY-d@H7DMEh3M@9n2G552Us$$k9cD=3TxwWe86!x#Zyhe"
    )

    def __init__(self, http_session: requests.Session):
        self.session = http_session
        self.lock = threading.Lock()
        self.device_id: str | None = None
        self.user_token: str | None = None
        self.media_token: str | None = None
        self.media_token_fetched_at: float = 0.0
        self.media_token_ttl: float = 300.0

    @classmethod
    def generate_aks(cls, device_id: str) -> str:
        dev_bytes = device_id.encode("utf-8")
        now_ts = int(time.time())
        ts_1hour = int((now_ts // 3600 + 1) * 3600)
        time_struct = time.gmtime(ts_1hour)
        ts_1hour_bytes = str(ts_1hour).encode("utf-8")

        tmp = b""

        def mix_once(nonce: bytes):
            nonlocal tmp
            h = hmac.new(cls._SECRETKEY, digestmod=hashlib.sha256)
            h.update(nonce)
            tmp = h.digest()

        def mix_tmp(count: int):
            for _ in range(max(0, count)):
                mix_once(tmp)

        def mix_twist(nonce: bytes):
            encoded = base64.urlsafe_b64encode(tmp).rstrip(b"=")
            mix_once(encoded + nonce)

        mix_once(cls._SECRETKEY)
        mix_tmp(time_struct.tm_mon)
        mix_twist(dev_bytes)
        mix_tmp(time_struct.tm_mday % 5)
        mix_twist(ts_1hour_bytes)
        mix_tmp(time_struct.tm_hour % 5)

        return base64.urlsafe_b64encode(tmp).rstrip(b"=").decode("utf-8")

    def ensure_user_token(self, force_new: bool = False) -> str:
        with self.lock:
            if self.user_token and self.device_id and not force_new:
                return self.user_token

        device_id = str(uuid.uuid4())
        aks = self.generate_aks(device_id)
        resp = self.session.post(
            "https://api.abema.io/v1/users",
            json={
                "deviceId": device_id,
                "applicationKeySecret": aks,
            },
            headers={
                "Content-Type": "application/json",
                "Origin": "https://abema.tv",
                "Referer": "https://abema.tv/",
            },
            timeout=(6, 15),
        )
        resp.raise_for_status()
        payload = resp.json()
        token = payload["token"]

        with self.lock:
            self.device_id = device_id
            self.user_token = token
            self.media_token = None
            self.media_token_fetched_at = 0.0
        return token

    def get_media_token(self, invalidate: bool = False) -> str:
        now = time.monotonic()
        with self.lock:
            if (
                not invalidate
                and self.media_token
                and (now - self.media_token_fetched_at) < self.media_token_ttl
            ):
                return self.media_token

        user_token = self.ensure_user_token(force_new=invalidate)
        params = {
            "osName": "android",
            "osVersion": "6.0.1",
            "osLang": "ja_JP",
            "osTimezone": "Asia/Tokyo",
            "appId": "tv.abema",
            "appVersion": "3.27.1",
        }
        headers = {
            "Authorization": f"Bearer {user_token}",
            "Origin": "https://abema.tv",
            "Referer": "https://abema.tv/",
        }
        resp = self.session.get(
            "https://api.abema.io/v1/media/token",
            params=params,
            headers=headers,
            timeout=(6, 15),
        )
        if resp.status_code == 401 and not invalidate:
            user_token = self.ensure_user_token(force_new=True)
            headers["Authorization"] = f"Bearer {user_token}"
            resp = self.session.get(
                "https://api.abema.io/v1/media/token",
                params=params,
                headers=headers,
                timeout=(6, 15),
            )

        resp.raise_for_status()
        token = resp.json()["token"]
        with self.lock:
            self.media_token = token
            self.media_token_fetched_at = time.monotonic()
        return token

    def call_api(self, endpoint: str, query: dict | None = None) -> dict:
        clean_ep = endpoint.lstrip("/")
        user_token = self.ensure_user_token(force_new=False)
        resp = self.session.get(
            f"https://api.abema.io/{clean_ep}",
            params=query or {},
            headers={
                "Authorization": f"Bearer {user_token}",
                "Origin": "https://abema.tv",
                "Referer": "https://abema.tv/",
            },
            timeout=(6, 20),
        )
        if resp.status_code == 401:
            user_token = self.ensure_user_token(force_new=True)
            resp = self.session.get(
                f"https://api.abema.io/{clean_ep}",
                params=query or {},
                headers={
                    "Authorization": f"Bearer {user_token}",
                    "Origin": "https://abema.tv",
                    "Referer": "https://abema.tv/",
                },
                timeout=(6, 20),
            )
        resp.raise_for_status()
        return resp.json()

    def get_slot_info(self, slot_id: str) -> dict | None:
        try:
            return self.call_api(f"v1/media/slots/{slot_id}")
        except Exception as exc:
            print(f"[AbemaCatchup] Failed to fetch slot metadata {slot_id}: {exc}")
            return None

    def get_videokey_from_ticket(self, ticket: str) -> bytes:
        clean_ticket = unquote(ticket).strip()
        headers = {
            "Content-Type": "application/json",
            "Origin": "https://abema.tv",
            "Referer": "https://abema.tv/",
        }

        def _request(media_token: str):
            return self.session.post(
                "https://license.abema.io/abematv-hls",
                params={"t": media_token},
                json={"kv": "a", "lt": clean_ticket},
                headers=headers,
                timeout=(6, 15),
            )

        media_token = self.get_media_token(invalidate=False)
        resp = _request(media_token)

        if resp.status_code in (401, 403):
            media_token = self.get_media_token(invalidate=True)
            resp = _request(media_token)
            if resp.status_code in (401, 403):
                self.ensure_user_token(force_new=True)
                media_token = self.get_media_token(invalidate=True)
                resp = _request(media_token)

        if resp.status_code >= 400:
            print(
                f"[AbemaLicense] status={resp.status_code} "
                f"ticket={clean_ticket[:24]}... body={resp.text[:200]}"
            )

        resp.raise_for_status()
        lic = resp.json()

        with self.lock:
            dev_id = self.device_id or ""

        key_num = _decode_base58(lic["k"], alphabet=self._STRTABLE)
        enc_video_key = key_num.to_bytes(16, byteorder="big")

        msg = f"{lic['cid']}{dev_id}".encode("utf-8")
        enc_key = hmac.new(self._HKEY, msg, digestmod=hashlib.sha256).digest()

        return _aes_ecb_decrypt(enc_video_key, enc_key)


SESSION = build_session()
ABEMA_CLIENT = AbemaNativeClient(SESSION)
