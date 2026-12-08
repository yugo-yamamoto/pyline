"""LINE（DESKTOPWIN 副端末として振る舞う）の最小クライアント。

できること: QR ログイン / 友だち・グループ一覧 / 直近メッセージ取得 /
テキスト送信（必要に応じて E2EE=レターシーリング）/ sync による受信ポーリング。

プロトコルの調査結果は taka-4602/LINE-Windows-Android-App を参考にしている。
非公式クライアントなので利用は自己責任。
"""
import base64
import hashlib
import hmac
import io
import json
import os
import re
import struct
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

import requests
from cryptography.hazmat.primitives import padding as sym_padding
from cryptography.hazmat.primitives.asymmetric.x25519 import (
    X25519PrivateKey, X25519PublicKey)
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.serialization import (
    Encoding, NoEncryption, PrivateFormat, PublicFormat)
from PIL import Image

Image.MAX_IMAGE_PIXELS = 40_000_000   # 巨大画像（展開爆弾）を拒否する

from thrift_compact import LineError, T, as_bytes, pack, unpack, unpack_struct

APP_TYPE = "DESKTOPWIN"
APP_VER = "26.6.0.4004"
SYS_VER = "10.0.26200-11NT"
X_LINE_APP = f"{APP_TYPE}\t{APP_VER}\tWINDOWS\t{SYS_VER}"
USER_AGENT = f"DESKTOP:WINDOWS:{SYS_VER}({APP_VER})"

HOST_GW = "https://legy-jp.line-apps.com"      # Talk / ポーリング
HOST_AUTH = "https://legy.line-apps.com"       # ログイン系
EP_TALK = "/S4"
EP_POLL = "/P4"
EP_SQ = "/acct/lgn/sq/v1"
EP_SQ_LP = "/acct/lp/lgn/sq/v1"
EP_REFRESH = "/ACCT/authfactor/token/refresh/v1"

ERR_INVALID_LENGTH = 6
ERR_E2EE_RETRY_ENCRYPT = 82
ERR_OLD_GROUP_KEY = 99

CTYPE_STICKER = 7
# スタンプの静止画（参考リポジトリと同じ公開 CDN。認証不要）
STICKER_URL = ("https://stickershop.line-scdn.net/stickershop/v1/sticker/"
               "{stkid}/android/sticker.png")

# LINE 絵文字（sticon）の静止画
STICON_URL = ("https://stickershop.line-scdn.net/sticonshop/v1/sticon/"
              "{pid}/android/{sid}.png")
_ID_RE = re.compile(r"[0-9A-Za-z_-]{1,64}")

CTYPE_FLEX = 22
CTYPE_RICH = 17                      # リッチメッセージ（画像＋タップ領域のリンク）
IMAGE_MAX_BYTES = 5 * 1024 * 1024    # Flex 内の画像の取得上限
FLEX_MAX_IMAGES = 6                  # 1 メッセージあたりに取得する画像の上限
IMAGE_EXT = {"JPEG": "jpg", "PNG": "png", "GIF": "gif", "WEBP": "webp", "BMP": "bmp"}

# アルバム（type=16 は「アルバムに写真を追加」などの通知）。
# アルバムはトークとは別のサービスで、Album チャネルの通行証（ChannelToken）が要る。
# 手順は nezumi0627/vyline（MIT）の調査結果を参考にしている。
CTYPE_ALBUM_NOTICE = 16
CTYPE_IMAGE = 1
CTYPE_VIDEO = 2
TALK_VIDEO_MAX_BYTES = 500 * 1024 * 1024   # トークの動画の取得上限
TALK_IMAGE_MAX_BYTES = 30 * 1024 * 1024   # トークの画像（原寸）の取得上限
EP_OBS_TALK = "/oa/r/talk"                # トークの画像の置き場（メッセージと同じサーバーの /oa 配下）
ALBUM_CHANNEL_ID = "1375220249"
ALBUM_OBS = "https://obs-jp.line-apps.com"
EP_CHANNEL = "/CH4"
ALBUM_PAGE_SIZE = 100
ALBUM_SIDS = {"a", "v"}              # 置き場: a = 写真, v = 動画
ALBUM_VIDEO_MAX_BYTES = 500 * 1024 * 1024

OP_NOTIFIED_READ_MESSAGE = 55       # 相手が既読にした（param1=チャット, param2=読んだ人, param3=メッセージID）
OP_SEND_MESSAGE = 25
OP_RECEIVE_MESSAGE = 26

CONTENT_LABELS = {1: "[画像]", 2: "[動画]", 3: "[音声]", 6: "[通話]",
                  7: "[スタンプ]", 13: "[連絡先]", 14: "[ファイル]",
                  15: "[位置情報]", 22: "[Flexメッセージ]"}

_DEFAULT = object()


class TransportError(Exception):
    pass


# ---------------------------------------------------------------------------
# 暗号ユーティリティ
# ---------------------------------------------------------------------------
def sha256(*parts):
    h = hashlib.sha256()
    for p in parts:
        h.update(p)
    return h.digest()


def xor_half(b):
    n = len(b) // 2
    return bytes(x ^ y for x, y in zip(b[:n], b[n:]))


def i32be(n):
    return struct.pack(">I", n & 0xFFFFFFFF)


def x25519_shared(priv, pub):
    return X25519PrivateKey.from_private_bytes(priv).exchange(
        X25519PublicKey.from_public_bytes(pub))


def aes_cbc_decrypt(key, iv, data):
    d = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    return d.update(data) + d.finalize()


def pkcs7_unpad(data):
    u = sym_padding.PKCS7(128).unpadder()
    return u.update(data) + u.finalize()


def parse_flex(meta):
    """Flex メッセージから代替テキストと、文字・画像を出現順に取り出す（レイアウトは無視）。

    戻り値: {"alt": str, "items": [("text", str) | ("image", url), ...]}
    """
    items = []

    def walk(node):
        if isinstance(node, list):
            for x in node:
                walk(x)
            return
        if not isinstance(node, dict):
            return
        t = node.get("type")
        if t == "bubble":
            for part in ("header", "hero", "body", "footer"):
                walk(node.get(part))
        elif t == "text":
            text = node.get("text") or "".join(
                s.get("text", "") for s in node.get("contents") or []
                if isinstance(s, dict))
            if text.strip():
                items.append(("text", text.strip()))
        elif t == "button":
            label = (node.get("action") or {}).get("label")
            if label:
                items.append(("text", f"［{label}］"))
        elif t == "image":
            if node.get("url"):
                items.append(("image", node["url"]))
        elif t == "video":
            if node.get("previewUrl"):
                items.append(("image", node["previewUrl"]))
        else:   # carousel / box など
            walk(node.get("contents"))

    try:
        walk(json.loads(meta.get("FLEX_JSON") or "{}"))
    except (ValueError, TypeError):
        pass
    # 画像は上限まで。超えた分は数だけ文字で示す
    out, n_img = [], 0
    for kind, v in items:
        if kind == "image":
            n_img += 1
            if n_img > FLEX_MAX_IMAGES:
                continue
        out.append((kind, v))
    if n_img > FLEX_MAX_IMAGES:
        out.append(("text", f"（ほか画像 {n_img - FLEX_MAX_IMAGES} 枚）"))
    return {"alt": str(meta.get("ALT_TEXT") or "").strip(), "items": out}


def _utf16_to_index(text, n):
    """UTF-16 のコード単位数 n を Python の文字位置に変換する。"""
    units = 0
    for i, ch in enumerate(text):
        if units >= n:
            return i
        units += 2 if ord(ch) > 0xFFFF else 1
    return len(text)


def parse_sticons(text, replace):
    """REPLACE.sticon.resources から、本文中の LINE 絵文字の位置を取り出す。

    戻り値: [(開始, 終了, productId, sticonId), ...]（Python の文字位置、開始順）
    S/E が文字数か UTF-16 単位かは確定していないので、その範囲が "(" で始まり
    ")" で終わる方を採用する。どちらも合わない絵文字は無視する（文字のまま表示）。
    """
    if isinstance(replace, str):
        try:
            replace = json.loads(replace)
        except ValueError:
            return []
    if not isinstance(replace, dict):
        return []
    res = ((replace.get("sticon") or {}).get("resources")) or []
    spans = []
    for r in res if isinstance(res, list) else []:
        if not isinstance(r, dict):
            continue
        pid, sid = str(r.get("productId") or ""), str(r.get("sticonId") or "")
        try:
            s, e = int(r.get("S", -1)), int(r.get("E", -1))
        except (TypeError, ValueError):
            continue
        if not pid or not sid or s < 0 or e <= s:
            continue
        for a, b in ((s, e), (_utf16_to_index(text, s), _utf16_to_index(text, e))):
            seg = text[a:b]
            if seg.startswith("(") and seg.endswith(")"):
                spans.append((a, b, pid, sid))
                break
    spans.sort()
    out, last = [], 0
    for sp in spans:               # 重なりは捨てる
        if sp[0] >= last:
            out.append(sp)
            last = sp[1]
    return out


def parse_rich(meta):
    """リッチメッセージ（contentType 17）から代替テキスト・画像 URL 候補・リンクを取り出す。

    戻り値: {"alt": str, "images": [[候補URL, ...], ...], "links": [(ラベル, URL), ...]}
    画像は DOWNLOAD_URL に幅（/1040）を付けた形で配られることが多く、
    付けないと 404 になる場合があるので、/1040 → そのまま の順で試す。
    """
    images, links = [], []
    du = str(meta.get("DOWNLOAD_URL") or "").strip()
    if du.startswith("https://"):
        images.append([du.rstrip("/") + "/1040", du])
    try:
        mk = json.loads(meta.get("MARKUP_JSON") or "{}")
    except (ValueError, TypeError):
        mk = {}
    if not isinstance(mk, dict):
        mk = {}

    def add_link(label, uri):
        if isinstance(uri, str) and uri.startswith(("https://", "http://")) \
                and uri not in (u for _, u in links):
            links.append((label or "", uri))

    for act in (mk.get("actions") or {}).values() if isinstance(mk.get("actions"), dict) else []:
        if isinstance(act, dict):
            add_link("", (act.get("params") or {}).get("linkUri"))
    for scene in (mk.get("scenes") or {}).values() if isinstance(mk.get("scenes"), dict) else []:
        video = scene.get("video") if isinstance(scene, dict) else None
        if isinstance(video, dict):
            prev = video.get("previewUri")
            if isinstance(prev, str) and prev.startswith("https://"):
                images.append([prev])
            btn = video.get("button") or {}
            add_link(btn.get("label"), btn.get("linkUri"))
    return {"alt": str(meta.get("ALT_TEXT") or "").strip(),
            "images": images[:FLEX_MAX_IMAGES], "links": links}


_ALBUM_ID_RE = re.compile(r"[0-9A-Za-z_.-]{1,128}")
_MID_RE = re.compile(r"[a-zA-Z][0-9a-f]{32}")


def parse_album_notice(meta):
    """type=16 のアルバム通知の metadata → 表示・取得に使う値。アルバム以外は None。

    {"name", "count", "video", "chat", "album_id", "cover_oid"}。読めない項目は None。
    """
    if meta.get("serviceType") != "AB":
        return None
    name = str(meta.get("albumName") or "").strip() or None
    count = str(meta.get("mediaCount") or "").strip()
    album_id = cover = None
    cover_sid = "a"
    try:
        q = parse_qs(urlparse(str(meta.get("postEndUrl") or "")).query)
        album_id = (q.get("albumId") or [None])[0]
    except ValueError:
        pass
    try:
        medias = json.loads(meta.get("previewMedias") or "[]")
        if medias and isinstance(medias[0], dict):
            cover = medias[0].get("mediaOid")
            if medias[0].get("sid") in ALBUM_SIDS:
                cover_sid = medias[0]["sid"]
    except (ValueError, TypeError):
        pass
    ok = lambda v: v if isinstance(v, str) and _ALBUM_ID_RE.fullmatch(v) else None
    chat = meta.get("chatId")
    return {"name": name,
            "count": int(count) if count.isdigit() else None,
            "video": meta.get("contentType") == "V",
            "chat": chat if isinstance(chat, str) and _MID_RE.fullmatch(chat) else None,
            "album_id": ok(album_id), "cover_oid": ok(cover), "cover_sid": cover_sid}


def hkdf_sha256(ikm, info, length):
    """HKDF-SHA256（salt は 32 バイトの 0）。"""
    prk = hmac.new(b"\x00" * 32, ikm, hashlib.sha256).digest()
    out, prev, i = b"", b"", 1
    while len(out) < length:
        prev = hmac.new(prk, prev + info + bytes([i]), hashlib.sha256).digest()
        out += prev
        i += 1
    return out[:length]


VIDEO_MAC_CHUNK = 128 * 1024   # 動画の MAC を計算するときの区切り


def decrypt_file(data, key_material):
    """暗号化されたトークの写真・動画・ファイルを復号する。

    keyMaterial から HKDF で 暗号鍵 32 / MAC 鍵 32 / nonce 12 バイトを作る。
    末尾 32 バイトは改ざん検査用の HMAC で、計算方法は 2 通りある
    （LINE Encryption Overview v2.2 / nezumi0627/vyline-api（MIT）を参考）:
      - 写真・ファイル: HMAC(MAC 鍵, 暗号文)
      - 動画: 暗号文を 128 KiB ごとに SHA-256 し、それを連結したものの HMAC
    どちらかが合えば取り除いて AES-CTR で復号する。どちらも合わなければ壊れているとみなす。
    """
    t = hkdf_sha256(key_material, b"FileEncryption", 76)
    enc_key, mac_key, nonce = t[:32], t[32:64], t[64:76]
    if len(data) <= 32:
        raise ValueError("暗号化されたデータが短すぎます")
    body, tag = data[:-32], data[-32:]
    file_mac = hmac.new(mac_key, body, hashlib.sha256).digest()
    if not hmac.compare_digest(file_mac, tag):
        hashes = b"".join(hashlib.sha256(body[i:i + VIDEO_MAC_CHUNK]).digest()
                          for i in range(0, len(body), VIDEO_MAC_CHUNK))
        if not hmac.compare_digest(hmac.new(mac_key, hashes, hashlib.sha256).digest(), tag):
            raise ValueError("改ざん検査に合いません（データが壊れている可能性があります）")
    d = Cipher(algorithms.AES(enc_key), modes.CTR(nonce + b"\x00" * 4)).decryptor()
    return d.update(body) + d.finalize()


def _to_int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def parse_talk_image(meta, msg_id, sealed):
    """トークの画像（type=1）の取得方法。取得できないもの（送信取り消しなど）は None。

    - 公式アカウントなど: metadata の DOWNLOAD_URL / PREVIEW_URL（https）
    - 暗号化されたトーク: 送信者が記録した置き場（SID/OID）。復号の鍵は本文側の keyMaterial
    - 暗号化されていないトーク: メッセージ ID の置き場
    """
    if str(meta.get("UNSENT", "")).lower() == "true":
        return None
    url = meta.get("DOWNLOAD_URL") or meta.get("PREVIEW_URL")
    if isinstance(url, str) and url.startswith("https://"):
        pv = meta.get("PREVIEW_URL")
        return {"kind": "url", "url": url,
                "preview": pv if isinstance(pv, str) and pv.startswith("https://") else None}
    oid, sid = meta.get("OID"), meta.get("SID")
    if sealed:
        if isinstance(oid, str) and isinstance(sid, str) \
                and _ALBUM_ID_RE.fullmatch(oid) and _ALBUM_ID_RE.fullmatch(sid):
            return {"kind": "sealed", "oid": oid, "sid": sid, "msg_id": msg_id}
        return None
    if isinstance(msg_id, str) and msg_id.isdigit():
        return {"kind": "plain", "msg_id": msg_id}
    return None


def album_label(album):
    """アルバム通知の 1 行表示。"""
    kind = "動画" if album.get("video") else "写真"
    name = f"アルバム「{album['name']}」" if album.get("name") else "アルバム"
    if album.get("count"):
        return f"📷 {name}に{kind}{album['count']}枚"
    return f"📷 {name}に{kind}を追加"


def b64e(b):
    return base64.b64encode(b).decode()


def b64d(s):
    return base64.b64decode(s)


# ---------------------------------------------------------------------------
class LineClient:
    def __init__(self, session_path: Path, log=print):
        self.path = Path(session_path)
        self.log = log
        self.data = {}
        if self.path.exists():
            try:
                self.data = json.loads(self.path.read_text())
            except Exception as e:  # 壊れていたら作り直す
                self.log(f"セッションファイルを読めません: {e}")
        self.mid = self.data.get("mid", "")
        self.my_name = ""
        self._tls = threading.local()
        self._lock = threading.Lock()
        self._album_lock = threading.Lock()
        self._album_token = None
        self._req_seq = 0
        self.revision = 0
        self.global_rev = 0
        self.individual_rev = 0
        self._negotiate_cache = {}
        self._peer_pub_cache = {}          # keyId -> pub
        self._group_key_cache = {}         # (groupMid, keyId|None) -> (keyId, priv)

    # -- 保存 -------------------------------------------------------------
    @property
    def token(self):
        return self.data.get("token")

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=1))
        os.chmod(tmp, 0o600)
        tmp.replace(self.path)

    def has_token(self):
        return bool(self.token)

    # -- HTTP -------------------------------------------------------------
    def _http(self):
        s = getattr(self._tls, "s", None)
        if s is None:
            s = self._tls.s = requests.Session()
        return s

    def _post(self, url, method, fields, token=_DEFAULT, extra=None, timeout=30):
        if token is _DEFAULT:
            token = self.token
        headers = {
            "Content-Type": "application/x-thrift; protocol=TCOMPACT",
            "Accept-Encoding": "gzip, deflate",
            "User-Agent": USER_AGENT,
            "X-Line-Application": X_LINE_APP,
            "x-lal": "ja_JP", "x-lap": "5", "x-lpv": "1", "x-lhm": "POST",
        }
        if token:
            headers["X-Line-Access"] = token
        if extra:
            headers.update(extra)
        r = self._http().post(url, data=pack(method, fields), headers=headers,
                              timeout=(15, timeout))
        nxt = r.headers.get("x-line-next-access")
        if nxt and token == self.token and nxt != self.token:
            self.data["token"] = nxt
            self.save()
            self.log("アクセストークンが更新されました")
        if r.status_code != 200:
            lcr = r.headers.get("x-lcr")
            raise TransportError(
                f"{method}: HTTP {r.status_code}"
                + (f" (x-lcr={lcr})" if lcr else "")
                + f" {r.content[:200]!r}")
        if not r.content:
            return None
        try:
            return unpack(r.content)
        except LineError as e:
            raise LineError(e.code, f"{e.message} (from {method})") from None

    def talk(self, method, fields=()):
        return self._post(HOST_GW + EP_TALK, method, list(fields))

    def _sq(self, path, method, fields, token=None, extra=None, timeout=30):
        """ログイン系の呼び出し。どこで時間がかかったか分かるよう、所要時間をログに出す。"""
        t0 = time.monotonic()
        try:
            return self._post(HOST_AUTH + path, method, fields, token=token,
                              extra=extra, timeout=timeout)
        finally:
            self.log(f"ログイン: {method} {time.monotonic() - t0:.1f} 秒")

    # -- ログイン -----------------------------------------------------------
    def login_qr(self, on_qr, on_pin, on_status):
        """QR ログイン。スマホでの操作が終わるまでブロックする。"""
        sqr = self._sq(EP_SQ, "createSession", [])[1]
        qr = self._sq(EP_SQ, "createQrCodeForSecure", [T.struct(1, [T.str(1, sqr)])])
        url, nonce = qr[1], qr[4]
        tmp_key = X25519PrivateKey.generate()
        pub = tmp_key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
        url += f"?secret={quote(b64e(pub), safe='')}&e2eeVersion=1"
        on_qr(url)

        # スマホが QR を読むまでロングポール
        self._sq(EP_SQ_LP, "checkQrCodeVerified", [T.struct(1, [T.str(1, sqr)])],
                 token=sqr, extra={"x-lst": "150000"}, timeout=180)
        on_status("QR を読み取りました。確認中…")

        try:
            self._sq(EP_SQ, "verifyCertificate", [T.struct(1, [
                T.str(1, sqr), T.str(2, self.data.get("certificate"))])])
        except LineError:
            pin = self._sq(EP_SQ, "createPinCode", [T.struct(1, [T.str(1, sqr)])])[1]
            on_pin(pin)
            self._sq(EP_SQ_LP, "checkPinCodeVerified",
                     [T.struct(1, [T.str(1, sqr)])],
                     token=sqr, extra={"x-lst": "150000"}, timeout=180)
            on_status("PIN が確認されました。ログイン処理中…")

        e = self._sq(EP_SQ, "qrCodeLoginV2ForSecure", [T.struct(1, [
            T.str(1, sqr), T.str(2, SYS_VER), T.str(3, APP_TYPE),
            T.bool(4, True), T.str(5, nonce)])])
        t3 = e[3]
        self.data.update(certificate=e.get(1), token=t3[1],
                         refresh_token=t3.get(2), mid=e.get(4))
        self.mid = e.get(4) or self.mid

        meta = e.get(10) or {}
        if meta.get("publicKey") and meta.get("encryptedKeyChain"):
            priv_raw = tmp_key.private_bytes(Encoding.Raw, PrivateFormat.Raw,
                                             NoEncryption())
            self._store_keychain(priv_raw, meta)
        else:
            self.log("E2EE 鍵が返されませんでした（暗号化チャットは使えません）")
        self.save()

    def _store_keychain(self, tmp_priv, meta):
        shared = x25519_shared(tmp_priv, b64d(meta["publicKey"]))
        key = sha256(shared, b"Key")
        iv = xor_half(sha256(shared, b"IV"))
        plain = aes_cbc_decrypt(key, iv, b64d(meta["encryptedKeyChain"]))
        entry = unpack_struct(plain)[1][0]
        key_id = entry.get(2) or int(meta.get("keyId") or 0)
        self.data["e2ee"] = {"keyId": key_id,
                             "priv": b64e(as_bytes(entry[5])),
                             "pub": b64e(as_bytes(entry[4]))}
        self.log(f"E2EE 鍵を保存しました (keyId={key_id})")

    def verify(self):
        p = self.talk("getProfile")
        self.mid = p[1]
        self.my_name = p.get(20) or self.mid
        if self.data.get("mid") != self.mid:
            self.data["mid"] = self.mid
            self.save()
        return self.my_name

    def refresh_access_token(self):
        rt = self.data.get("refresh_token")
        if not rt:
            return False
        for fields in ([T.struct(1, [T.str(1, rt)])], [T.str(1, rt)]):
            try:
                res = self._post(HOST_GW + EP_REFRESH, "refreshAccessToken",
                                 fields, token=None)
            except (LineError, TransportError) as e:
                self.log(f"トークン更新失敗: {e}")
                continue
            if isinstance(res, dict) and res.get(1):
                self.data["token"] = res[1]
                if res.get(5):
                    self.data["refresh_token"] = res[5]
                self.save()
                return True
        return False

    def logout_local(self):
        """トークンだけ消す（証明書と E2EE 鍵は PIN なし再ログインのため残す）。"""
        self.data.pop("token", None)
        self.data.pop("refresh_token", None)
        self.save()

    # -- 友だち・グループ ------------------------------------------------------
    def _batched(self, mids, call, size=100):
        out = {}
        while True:
            try:
                for i in range(0, len(mids), size):
                    out.update(call(mids[i:i + size]))
                return out
            except LineError as e:
                if e.code != ERR_INVALID_LENGTH or size <= 10:
                    raise
                size //= 2

    def get_contact_names(self, mids):
        mids = [m for m in dict.fromkeys(mids) if isinstance(m, str) and len(m) == 33]
        if not mids:
            return {}

        def call(batch):
            res = self.talk("getContactsV2", [T.struct(1, [T.str_list(1, batch)])])
            names = {}
            for mid, entry in ((res or {}).get(1) or {}).items():
                c = entry.get(3) or {}
                names[mid] = c.get(27) or c.get(22) or mid
            return names
        return self._batched(mids, call)

    def get_read_marks(self, chat_mids):
        """各トークで、誰がどのメッセージ ID まで読んだか {chat: {reader: int}}。

        読み取り専用の API で、相手には何も伝わらない。自分の既読は含めない。
        """
        mids = [m for m in dict.fromkeys(chat_mids) if isinstance(m, str) and len(m) == 33]
        if not mids:
            return {}

        def call(batch):
            out = {}
            for e in self.talk("getMessageReadRange", [T.str_list(2, batch)]) or []:
                if not isinstance(e, dict) or not e.get(1):
                    continue
                marks = {}
                for reader, ranges in (e.get(2) or {}).items():
                    if reader == self.mid or not isinstance(ranges, list):
                        continue
                    ends = [r.get(2) for r in ranges
                            if isinstance(r, dict) and isinstance(r.get(2), int)]
                    if ends:
                        marks[reader] = max(ends)
                out[e[1]] = marks
            return out
        return self._batched(mids, call)

    def get_friends(self):
        ids = self.talk("getAllContactIds") or []
        return self.get_contact_names(ids)

    def get_groups(self):
        res = self.talk("getAllChatMids", [T.struct(1, [T.bool(1, True), T.bool(2, False)])])
        mids = [m for m in (res or {}).get(1) or [] if isinstance(m, str) and len(m) == 33]
        if not mids:
            return {}

        def call(batch):
            r = self.talk("getChats", [T.struct(1, [T.str_list(1, batch), T.bool(2, False)])])
            return {c[2]: c.get(6) or c[2] for c in (r or {}).get(1) or []}
        return self._batched(mids, call)

    def get_message_boxes(self):
        """トークごとの {mid: (最終更新ミリ秒, 未読数)}。1 回の呼び出しで取れる。"""
        out = {}
        min_chat = None
        for _ in range(20):                # 念のためのページ上限
            r = self.talk("getMessageBoxes", [T.struct(2, [
                T.str(1, min_chat), T.i32(4, 100), T.bool(5, True),
                T.i32(6, 0), T.bool(7, False)])]) or {}
            boxes = [b for b in r.get(1) or [] if isinstance(b, dict) and b.get(1)]
            for b in boxes:
                out[b[1]] = ((b.get(4) or {}).get(1) or 0, b.get(6) or 0)
            if not r.get(2) or not boxes or boxes[-1][1] == min_chat:
                return out
            min_chat = boxes[-1][1]
        return out

    # -- メッセージ ----------------------------------------------------------
    def chat_of(self, msg):
        """メッセージが属するトーク（1:1 なら相手の MID）。"""
        if msg["to_type"] == 0:
            return msg["to"] if msg["from"] == self.mid else msg["from"]
        return msg["to"]

    def parse_message(self, m):
        msg = {
            "id": m.get(4), "from": m.get(1, ""), "to": m.get(2, ""),
            "to_type": m.get(3, 0), "time": m.get(5) or int(time.time() * 1000),
            "ctype": m.get(15, 0), "text": m.get(10),
        }
        meta = m.get(18) or {}
        if msg["ctype"] == CTYPE_STICKER and isinstance(meta, dict):
            stkid = str(meta.get("STKID") or "").strip()
            if stkid.isdigit():
                msg["sticker_id"] = stkid
        if msg["ctype"] == CTYPE_FLEX and isinstance(meta, dict):
            msg["flex"] = parse_flex(meta)
        if msg["ctype"] == CTYPE_RICH and isinstance(meta, dict):
            msg["rich"] = parse_rich(meta)
        if msg["ctype"] == CTYPE_ALBUM_NOTICE and isinstance(meta, dict):
            album = parse_album_notice(meta)
            if album:
                msg["album"] = album
        media_key = {CTYPE_IMAGE: "image", CTYPE_VIDEO: "video"}.get(msg["ctype"])
        if media_key and isinstance(meta, dict):
            media = parse_talk_image(meta, msg["id"], bool(m.get(20)))
            if media:
                if media_key == "video":
                    media["duration_ms"] = _to_int(meta.get("DURATION"))
                    media["size"] = _to_int(meta.get("FILE_SIZE"))
                msg[media_key] = media
        replace = meta.get("REPLACE") if isinstance(meta, dict) else None
        if m.get(20):
            try:
                payload = self.decrypt_payload(m)
                msg["text"] = payload.get("text")
                replace = payload.get("REPLACE", replace)
                for k in ("image", "video"):
                    if msg.get(k) and payload.get("keyMaterial"):
                        msg[k]["key"] = payload["keyMaterial"]   # 暗号化された写真・動画の鍵の素
            except Exception as e:
                self.log(f"復号失敗 id={msg['id']}: {e}")
                msg["text"] = None
                msg["decrypt_error"] = True
        if msg["ctype"] == 0 and msg.get("text") and replace:
            spans = parse_sticons(msg["text"], replace)
            if spans:
                msg["sticons"] = spans
        return msg

    def fetch_sticon(self, product_id, sticon_id, size_px):
        """LINE 絵文字の静止画を size_px 四方に縮小した PNG を返す。

        元画像は ~/.pyline/sticons にキャッシュする（動く絵文字も静止画の方を使う）。
        """
        if not (_ID_RE.fullmatch(product_id) and _ID_RE.fullmatch(sticon_id)):
            raise ValueError(f"不正な絵文字 ID: {product_id}/{sticon_id}")
        path = self.path.parent / "sticons" / f"{product_id}_{sticon_id}.png"
        if path.exists() and path.stat().st_size > 0:
            raw = path.read_bytes()
        else:
            raw = self._download(STICON_URL.format(pid=product_id, sid=sticon_id))
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(raw)
        with Image.open(io.BytesIO(raw)) as im:
            im = im.convert("RGBA")
            im.thumbnail((size_px, size_px), Image.LANCZOS)
            out = io.BytesIO()
            im.save(out, "PNG")
        return out.getvalue()

    def fetch_sticker(self, stkid):
        """スタンプの静止画 PNG を返す。~/.pyline/stickers にキャッシュする。"""
        if not str(stkid).isdigit():
            raise ValueError(f"不正なスタンプ ID: {stkid}")
        path = self.path.parent / "stickers" / f"{stkid}.png"
        if path.exists() and path.stat().st_size > 0:
            return path.read_bytes()
        r = self._http().get(STICKER_URL.format(stkid=stkid), timeout=(10, 30))
        r.raise_for_status()
        if not r.content.startswith(b"\x89PNG"):
            raise ValueError(f"PNG ではありません (stkid={stkid})")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(r.content)
        return r.content

    def _image_stem(self, url):
        return self.path.parent / "images" / hashlib.sha256(url.encode()).hexdigest()

    def image_file(self, url):
        """Flex 画像のキャッシュ済み原寸ファイル（拡張子付き）。なければ None。"""
        stem = self._image_stem(url)
        for p in sorted(stem.parent.glob(stem.name + ".*")):
            if p.stat().st_size > 0:
                return p
        return None

    def sticker_file(self, stkid):
        """スタンプのキャッシュ済み原寸ファイル。なければ None。"""
        p = self.path.parent / "stickers" / f"{stkid}.png"
        return p if p.exists() and p.stat().st_size > 0 else None

    def _download(self, url, headers=None):
        if not isinstance(url, str) or not url.startswith("https://"):
            raise ValueError("https 以外の画像 URL は取得しません")
        with self._http().get(url, headers=headers, timeout=(10, 30),
                              stream=True) as r:
            r.raise_for_status()
            buf = bytearray()
            for chunk in r.iter_content(64 * 1024):
                buf += chunk
                if len(buf) > IMAGE_MAX_BYTES:
                    raise ValueError(f"画像が大きすぎます (> {IMAGE_MAX_BYTES} bytes)")
        return bytes(buf)

    def fetch_image(self, url, max_px, fallbacks=(), download=None):
        """画像を取得し、max_px 以内に縮小した PNG バイト列を返す（Flex・リッチメッセージ用）。

        Tk 標準の PhotoImage は JPEG を読めないので、Pillow で PNG に変換する。
        url で取れなければ fallbacks を順に試す。元データは ~/.pyline/images に
        url（先頭の候補）のハッシュ名でキャッシュする。
        download を渡すと _download の代わりに使う（認証ヘッダーが要る画像用）。
        """
        download = download or self._download
        path = self.image_file(url)
        if path is not None:
            raw = path.read_bytes()
        else:
            raw, last = None, None
            for u in (url, *fallbacks):
                try:
                    raw = download(u)
                    break
                except Exception as e:
                    last = e
            if raw is None:
                raise last
            # 関連付けアプリで開けるよう、実際の形式の拡張子を付けて保存する
            with Image.open(io.BytesIO(raw)) as probe:
                ext = IMAGE_EXT.get(probe.format or "", "img")
            path = self._image_stem(url).with_suffix("." + ext)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(raw)
        with Image.open(io.BytesIO(raw)) as im:
            im.seek(0)                      # GIF/APNG などは最初の 1 コマ
            im = im.convert("RGBA")
            im.thumbnail((max_px, max_px))
            out = io.BytesIO()
            im.save(out, "PNG")
        return out.getvalue()

    # -- トークの画像 ---------------------------------------------------
    def obs_token(self, renew=False):
        """画像サーバー用の合い言葉。普段のトークンは PC 版では断られるので交換して使う。"""
        with self._album_lock:
            if renew or not getattr(self, "_obs_token", None):
                tok = self.talk("acquireEncryptedAccessToken", [T.i32(2, 2)])
                if not isinstance(tok, str) or not tok:
                    raise TransportError("画像用の合い言葉を取得できませんでした")
                self._obs_token = tok.split("\x1e")[-1]
            return self._obs_token

    @staticmethod
    def talk_meta(msg_id):
        """暗号化された画像を取ってよいことを示す X-Talk-Meta ヘッダーの値。

        base64( json {"message": base64( TBinary の構造体 {4: メッセージID, 27: 空のリスト} )} )
        """
        mid = msg_id.encode()
        inner = (b"\x0b\x00\x04" + struct.pack(">i", len(mid)) + mid     # 4: string
                 + b"\x0f\x00\x1b\x0c" + struct.pack(">i", 0)            # 27: list<struct> 空
                 + b"\x00")                                                # STOP
        js = json.dumps({"message": base64.b64encode(inner).decode()})   # 区切りは ", " / ": "
        return base64.b64encode(js.encode()).decode()

    @staticmethod
    def talk_image_url(img, preview=False):
        """キャッシュのキーにも使う、写真・動画の URL。preview=True ならサムネイル。

        暗号化されたものは送信者が記録した置き場（サムネイルは別の「OID__ud-preview」）、
        暗号化されていないものはメッセージ ID の置き場（サムネイルは「/preview」）。
        """
        if img["kind"] == "url":
            return (img.get("preview") or img["url"]) if preview else img["url"]
        if img["kind"] == "sealed":
            oid = img["oid"] + ("__ud-preview" if preview else "")
            return f"{HOST_GW}{EP_OBS_TALK}/{img['sid']}/{oid}"
        return f"{HOST_GW}{EP_OBS_TALK}/m/{img['msg_id']}" + ("/preview" if preview else "")

    def _obs_get(self, img, url, limit, what="画像"):
        """画像サーバーから取得し、暗号化されていれば復号したバイト列を返す。"""
        if img["kind"] == "url":
            return self._download(url)
        for renew in (False, True):
            h = {"User-Agent": USER_AGENT, "X-Line-Application": X_LINE_APP,
                 "X-Line-Access": self.obs_token(renew), "X-Line-Mid": self.mid,
                 "x-lal": "ja_JP", "X-LHM": "GET", "X-LPV": "1"}
            if img["kind"] == "sealed":
                h["X-Talk-Meta"] = self.talk_meta(img["msg_id"])
            with self._http().get(url, headers=h, timeout=(10, 60), stream=True) as r:
                lc = r.headers.get("x-lc")
                if r.status_code in (401, 403) or lc in ("401", "403"):
                    continue                       # 合い言葉を取り直して 1 回だけ再試行
                r.raise_for_status()
                if lc and lc != "200":
                    raise TransportError(f"{what}: x-lc={lc}")
                buf = bytearray()
                for chunk in r.iter_content(256 * 1024):
                    buf += chunk
                    if len(buf) > limit:
                        raise ValueError(f"{what}が大きすぎます")
            if not buf:
                raise TransportError(f"{what}が空でした")
            data = bytes(buf)
            if img["kind"] == "sealed":
                if not img.get("key"):
                    raise TransportError(f"{what}の鍵がありません（復号できないメッセージ）")
                data = decrypt_file(data, base64.b64decode(img["key"]))
            return data
        raise TransportError(f"{what}: 権限がありません (403)")

    def fetch_talk_image(self, img, max_px, preview=False):
        """トークの写真（preview=True なら動画などのサムネイル）を max_px 以内の PNG で返す。

        原寸（復号済み）はキャッシュに残る。
        """
        if img["kind"] == "url" and not preview:
            return self.fetch_image(img["url"], max_px)
        return self.fetch_image(
            self.talk_image_url(img, preview), max_px,
            download=lambda url: self._obs_get(img, url, TALK_IMAGE_MAX_BYTES))

    def talk_video_file(self, video):
        """トークの動画（暗号化されたものは復号して）を保存して Path を返す。取得済みならそのまま。"""
        if not (isinstance(video.get("msg_id"), str) and video["msg_id"].isdigit()):
            raise ValueError("不正なメッセージ ID")
        path = self.path.parent / "videos" / f"{video['msg_id']}.mp4"
        if path.exists() and path.stat().st_size > 0:
            return path
        data = self._obs_get(video, self.talk_image_url(video), TALK_VIDEO_MAX_BYTES, "動画")
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".part")
        tmp.write_bytes(data)
        tmp.replace(path)
        return path

    # -- アルバム -------------------------------------------------------
    def album_token(self, renew=False):
        """Album チャネルの通行証（ChannelToken）。メモリにだけ持つ。

        issueChannelToken のみ使い、チャネルの承認（approve…）はしない。
        """
        with self._album_lock:
            if renew or not self._album_token:
                res = self._post(HOST_GW + EP_CHANNEL, "issueChannelToken",
                                 [T.str(1, ALBUM_CHANNEL_ID)])
                tok = (res or {}).get(5) or (res or {}).get(1)
                if not isinstance(tok, str) or not tok:
                    raise TransportError("アルバムの通行証を取得できませんでした")
                self._album_token = tok
                self.log("アルバムの通行証を取得しました")
            return self._album_token

    def _album_request(self, method, url, headers, **kw):
        """通行証を付けて送る。401/403 なら通行証を 1 回だけ取り直して再試行。"""
        base = {"User-Agent": USER_AGENT, "X-Line-Application": X_LINE_APP,
                "x-lal": "ja_JP"}
        for renew in (False, True):
            h = {**base, **headers, "X-Line-ChannelToken": self.album_token(renew)}
            r = self._http().request(method, url, headers=h, timeout=(10, 30), **kw)
            if r.status_code not in (401, 403) and r.headers.get("x-lc") not in ("401", "403"):
                return r
        raise TransportError(f"アルバム: HTTP {r.status_code} (x-lc={r.headers.get('x-lc')})")

    def album_photos(self, chat, album_id, cursor=""):
        """アルバムの写真一覧 1 ページ → ([{oid, video, w, h}], 次の cursor か None)。"""
        url = (f"{HOST_GW}/ext/album/api/v6/albums/{quote(str(album_id), safe='')}/photos")
        params = {"cursor": cursor or "", "pageSize": ALBUM_PAGE_SIZE,
                  "orderBy": "createTimeDesc", "include": "album,countLimits",
                  "filterType": "all"}
        r = self._album_request("POST", url, {
            "x-lhm": "GET", "accept": "application/json",
            "content-type": "application/json; charset=UTF-8",
            "X-Line-Mid": self.mid, "X-Line-Chat-Id": chat}, params=params, data=b"")
        r.raise_for_status()
        j = r.json()
        if j.get("code") not in (None, 0):
            raise TransportError(f"アルバム一覧: code={j.get('code')}")
        res = j.get("result") or {}
        photos = []
        for ph in res.get("photos") or []:
            obs = ph.get("obsResourceId") or {}
            oid = obs.get("oid")
            video = str(ph.get("resourceType", "")).upper() == "VIDEO"
            sid = obs.get("sid") if obs.get("sid") in ALBUM_SIDS else ("v" if video else "a")
            if isinstance(oid, str) and _ALBUM_ID_RE.fullmatch(oid):
                photos.append({"oid": oid, "sid": sid, "video": video,
                               "w": ph.get("width"), "h": ph.get("height")})
        nxt = res.get("nextCursor") if res.get("hasMore") else None
        return photos, (nxt or None)

    @staticmethod
    def album_image_url(oid, sid="a"):
        """写真は m1200 の画像、動画は m1200 がサムネイル（JPEG）。"""
        sid = sid if sid in ALBUM_SIDS else "a"
        return f"{ALBUM_OBS}/r/album/{sid}/{quote(oid, safe='')}/m1200"

    def album_video_file(self, chat, album_id, oid):
        """アルバムの動画（mp4）をキャッシュに保存して Path を返す（取得済みならそのまま）。"""
        if not _ALBUM_ID_RE.fullmatch(oid):
            raise ValueError("不正な動画 ID")
        path = self.path.parent / "album_videos" / f"{oid}.mp4"
        if path.exists() and path.stat().st_size > 0:
            return path
        r = self._album_request("GET", f"{ALBUM_OBS}/r/album/v/{quote(oid, safe='')}",
                                {"X-Line-Mid": chat, "X-Line-Album": str(album_id)},
                                stream=True)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".part")
        size = 0
        with r, open(tmp, "wb") as f:
            r.raise_for_status()
            for chunk in r.iter_content(256 * 1024):
                size += len(chunk)
                if size > ALBUM_VIDEO_MAX_BYTES:
                    raise ValueError("動画が大きすぎます")
                f.write(chunk)
        if size == 0:
            tmp.unlink(missing_ok=True)
            raise TransportError("アルバムの動画が空でした")
        tmp.replace(path)
        return path

    def fetch_album_image(self, chat, album_id, oid, max_px, sid="a"):
        """アルバムの写真（m1200）を取得し、max_px 以内の PNG を返す。原寸はキャッシュに残る。

        動画（sid="v"）はサムネイルの画像を返す。
        """
        headers = {"X-Line-Mid": chat, "X-Line-Album": str(album_id)}

        def download(url):
            r = self._album_request("GET", url, headers, stream=True)
            with r:
                r.raise_for_status()
                buf = bytearray()
                for chunk in r.iter_content(64 * 1024):
                    buf += chunk
                    if len(buf) > IMAGE_MAX_BYTES:
                        raise ValueError("画像が大きすぎます")
            if not buf:
                raise TransportError("アルバムの画像が空でした")
            return bytes(buf)
        return self.fetch_image(self.album_image_url(oid, sid), max_px,
                                download=download)

    @staticmethod
    def display_text(msg):
        if msg.get("album"):
            return album_label(msg["album"])
        if msg["ctype"] == CTYPE_ALBUM_NOTICE and msg.get("text"):
            return f"[お知らせ] {msg['text']}"
        if msg["ctype"] in CONTENT_LABELS:
            return CONTENT_LABELS[msg["ctype"]]
        if msg.get("decrypt_error"):
            return "[暗号化メッセージ: 復号できませんでした]"
        if msg["ctype"] != 0:
            return f"[未対応のメッセージ type={msg['ctype']}]"
        return msg["text"] or ""

    def recent_messages(self, chat_mid, count=50):
        lst = self.talk("getRecentMessagesV2", [T.str(2, chat_mid), T.i32(3, count)]) or []
        msgs = [self.parse_message(m) for m in lst if isinstance(m, dict)]
        return sorted(msgs, key=lambda x: x["time"])

    def _next_seq(self):
        with self._lock:
            self._req_seq += 1
            return self._req_seq

    def send_read_receipt(self, chat_mid, last_message_id):
        """chat_mid のトークを last_message_id まで既読にする（相手に既読が付く）。"""
        if not (isinstance(chat_mid, str) and _MID_RE.fullmatch(chat_mid)):
            raise ValueError("不正なトーク ID")
        if not (isinstance(last_message_id, str) and last_message_id.isdigit()):
            raise ValueError("不正なメッセージ ID")
        self.talk("sendChatChecked", [T.i32(1, self._next_seq()), T.str(2, chat_mid),
                                      T.str(3, last_message_id)])

    def _send_fields(self, to, text, sealed):
        msg = [T.str(2, to), T.i64(5, 0), T.i64(6, 0), T.bool(14, False),
               T.i32(15, 0), T.byte(19, 0)]
        meta = {}
        if sealed is None:
            msg.append(T.str(10, text))
        else:
            chunks, spec = sealed
            meta = {"e2eeVersion": str(spec), "contentType": "0", "e2eeMark": "2"}
            msg.append(T.bin_list(20, chunks))
        msg.append(T.str_map(18, meta))
        return [T.i32(1, self._next_seq()), T.struct(2, msg)]

    def send_text(self, to, text):
        try:
            res = self.talk("sendMessage", self._send_fields(to, text, None))
        except LineError as e:
            if e.code != ERR_E2EE_RETRY_ENCRYPT:
                raise
            self.log("レターシーリング有効のトーク → E2EE で再送信します")
            try:
                res = self.talk("sendMessage",
                                self._send_fields(to, text, self.encrypt_text(to, text)))
            except LineError as e2:
                if e2.code != ERR_OLD_GROUP_KEY:
                    raise
                self.log("グループ鍵が古いので取り直して再送信します")
                res = self.talk("sendMessage", self._send_fields(
                    to, text, self.encrypt_text(to, text, refresh_group=True)))
        msg = {"id": None, "from": self.mid, "to": to,
               "to_type": 0 if to.startswith("u") else 2,
               "time": int(time.time() * 1000), "ctype": 0}
        if isinstance(res, dict):
            msg.update(id=res.get(4), time=res.get(5) or msg["time"],
                       to_type=res.get(3, msg["to_type"]))
        msg["text"] = text
        return msg

    # -- E2EE ---------------------------------------------------------------
    def _self_key(self, key_id=None):
        k = self.data.get("e2ee")
        if not k:
            raise RuntimeError("E2EE 鍵がありません。QR ログインし直してください。")
        if key_id is not None and k["keyId"] != key_id:
            raise RuntimeError(f"自分の E2EE 鍵 keyId={key_id} を持っていません"
                               f"（手元は {k['keyId']}）")
        return k["keyId"], b64d(k["priv"]), b64d(k["pub"])

    def _negotiate(self, peer):
        if peer not in self._negotiate_cache:
            self._negotiate_cache[peer] = self.talk(
                "negotiateE2EEPublicKey", [T.str(2, peer)])
        return self._negotiate_cache[peer]

    def _peer_pub(self, peer, key_id):
        if key_id in self._peer_pub_cache:
            return self._peer_pub_cache[key_id]
        pk = self._negotiate(peer).get(2) or {}
        if pk.get(2) == key_id:
            pub = as_bytes(pk[4])
        else:  # 鍵がローテーション済み → keyId 指定で取得
            res = self.talk("getE2EEPublicKey",
                            [T.str(2, peer), T.i32(3, 1), T.i32(4, key_id)])
            pub = as_bytes(res[4])
        self._peer_pub_cache[key_id] = pub
        return pub

    def _group_key(self, group, key_id=None, refresh=False):
        """グループ共有鍵 (keyId, 秘密鍵)。"""
        ck = (group, key_id)
        if not refresh and ck in self._group_key_cache:
            return self._group_key_cache[ck]
        res = None
        if key_id is not None:
            try:
                res = self.talk("getE2EEGroupSharedKey",
                                [T.i32(2, 2), T.str(3, group), T.i32(4, key_id)])
            except LineError as e:
                self.log(f"getE2EEGroupSharedKey 失敗、最新鍵で試します: {e}")
        if res is None:
            res = self.talk("getLastE2EEGroupSharedKey", [T.i32(2, 2), T.str(3, group)])
        gkid = res.get(2, 0)
        _, my_priv, _ = self._self_key(res.get(6))
        creator_pub = self._peer_pub(res[3], res.get(4, 0))
        shared = x25519_shared(my_priv, creator_pub)
        dec = aes_cbc_decrypt(sha256(shared, b"Key"),
                              xor_half(sha256(shared, b"IV")), as_bytes(res[7]))
        try:
            priv = pkcs7_unpad(dec)
        except ValueError:
            priv = dec
        entry = (gkid, priv)
        self._group_key_cache[ck] = entry
        self._group_key_cache[(group, gkid)] = entry
        if key_id is None or refresh:
            self._group_key_cache[(group, None)] = entry
        return entry

    def encrypt_text(self, to, text, refresh_group=False):
        my_kid, my_priv, my_pub = self._self_key()
        if to[:1] in ("c", "r"):
            r_kid, priv = self._group_key(to, None, refresh=refresh_group)
            r_pub, spec = my_pub, 2
        else:
            n = self._negotiate(to)
            spec = n.get(3, 2)
            if spec == -1:
                raise RuntimeError("相手が E2EE に対応していません")
            r_kid, r_pub, priv = n[2][2], as_bytes(n[2][4]), my_priv
        shared = x25519_shared(priv, r_pub)
        salt, nonce = os.urandom(16), os.urandom(16)
        aad = (to.encode() + self.mid.encode() + i32be(my_kid) + i32be(r_kid)
               + i32be(spec) + i32be(0))
        payload = json.dumps({"text": text}, ensure_ascii=False,
                             separators=(",", ":")).encode()
        enc = AESGCM(sha256(shared, salt, b"Key")).encrypt(nonce, payload, aad)
        return [salt, enc, nonce, i32be(my_kid), i32be(r_kid)], spec

    def decrypt(self, m):
        return self.decrypt_payload(m).get("text")

    def decrypt_payload(self, m):
        """E2EE メッセージを復号した JSON（{"text": …, "REPLACE": …} など）を返す。"""
        chunks = [as_bytes(c) for c in m[20]]
        salt, enc, nonce = chunks[0], chunks[1], chunks[2]
        s_kid = int.from_bytes(chunks[3], "big")
        r_kid = int.from_bytes(chunks[4], "big")
        frm, to = m.get(1, ""), m.get(2, "")
        if to[:1] in ("c", "r"):
            _, priv = self._group_key(to, r_kid)
            peer_pub = (self._self_key(s_kid)[2] if frm == self.mid
                        else self._peer_pub(frm, s_kid))
        else:
            if frm == self.mid:
                my_kid, peer_kid, peer = s_kid, r_kid, to
            else:
                my_kid, peer_kid, peer = r_kid, s_kid, frm
            priv = self._self_key(my_kid)[1]
            peer_pub = self._peer_pub(peer, peer_kid)
        meta = m.get(18) or {}
        spec = int(meta.get("e2eeVersion") or 2)
        shared = x25519_shared(priv, peer_pub)
        aad = (to.encode() + frm.encode() + i32be(s_kid) + i32be(r_kid)
               + i32be(spec) + i32be(m.get(15, 0)))
        if spec == 2:
            plain = AESGCM(sha256(shared, salt, b"Key")).decrypt(nonce, enc, aad)
        else:
            plain = pkcs7_unpad(aes_cbc_decrypt(
                sha256(shared, salt, b"Key"),
                xor_half(sha256(shared, salt, b"IV")), enc))
        payload = json.loads(plain.decode("utf-8"))
        return payload if isinstance(payload, dict) else {}

    # -- 受信ポーリング ----------------------------------------------------------
    def seed_revision(self):
        self.revision = int(self.talk("getLastOpRevision") or 0)
        self.log(f"revision {self.revision} から受信を開始")

    def sync(self, count=100):
        """1 回分の sync。新着オペレーションのリストを返す。"""
        res = self._post(HOST_GW + EP_POLL, "sync", [T.struct(1, [
            T.i64(1, self.revision), T.i32(2, count),
            T.i64(3, self.global_rev), T.i64(4, self.individual_rev)])],
            extra={"x-las": "F", "x-lam": "w"}, timeout=60)
        ops = []
        if isinstance(res, list):
            ops = res
        elif isinstance(res, dict) and isinstance(res.get(1), dict):
            ops = res[1].get(1) or []
        out = []
        for op in ops:
            if not isinstance(op, dict):
                continue
            t = op.get(3, 0)
            if t != -1 and op.get(1):
                self.revision = max(self.revision, op[1])
            if t == 0:
                for fid, attr in ((10, "individual_rev"), (11, "global_rev")):
                    p = op.get(fid)
                    if isinstance(p, str) and "\x1e" in p:
                        try:
                            setattr(self, attr, int(p.split("\x1e")[0]))
                        except ValueError:
                            pass
            out.append(op)
        return out
