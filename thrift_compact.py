"""LINE 用の最小限の Thrift TCompact エンコーダ/デコーダ。

LINE は IDL を公開していないので、構造体はすべて {フィールドID: 値} の dict で扱う。
バイナリ型は UTF-8 として正しければ str、そうでなければ bytes で返す
（E2EE のチャンクなど本当にバイナリのものは as_bytes() で戻すこと）。
"""
import struct as _struct

# Thrift の型 ID
BOOL, BYTE, DOUBLE, I16, I32, I64, STRING, STRUCT, MAP, SET, LIST = (
    2, 3, 4, 6, 8, 10, 11, 12, 13, 14, 15)

# Thrift 型 -> TCompact の型ニブル
_CTYPE = {BOOL: 1, BYTE: 3, DOUBLE: 7, I16: 4, I32: 5, I64: 6,
          STRING: 8, STRUCT: 12, MAP: 11, SET: 10, LIST: 9}


class LineError(Exception):
    """サーバーが Thrift 例外を返したとき。"""

    def __init__(self, code, message):
        self.code = code
        self.message = str(message)
        super().__init__(f"[code={code}] {self.message}")

    @property
    def session_dead(self):
        return (self.code == 8 or "LOGGED_OUT" in self.message
                or "V3_TOKEN" in self.message)


def as_bytes(v):
    if isinstance(v, bytes):
        return v
    if isinstance(v, str):
        return v.encode("utf-8")
    raise TypeError(f"bytes ではありません: {type(v)}")


# ---------------------------------------------------------------------------
# フィールド組み立て用ヘルパー。各関数は (fid, type, value) を返す。
# ---------------------------------------------------------------------------
class T:
    @staticmethod
    def str(fid, v): return (fid, STRING, v)
    @staticmethod
    def i32(fid, v): return (fid, I32, v)
    @staticmethod
    def i64(fid, v): return (fid, I64, v)
    @staticmethod
    def bool(fid, v): return (fid, BOOL, v)
    @staticmethod
    def byte(fid, v): return (fid, BYTE, v)
    @staticmethod
    def struct(fid, fields): return (fid, STRUCT, fields)
    @staticmethod
    def str_list(fid, items): return (fid, LIST, (STRING, list(items)))
    @staticmethod
    def bin_list(fid, items): return (fid, LIST, (STRING, list(items)))
    @staticmethod
    def str_map(fid, d): return (fid, MAP, (STRING, STRING, dict(d)))


class _Writer:
    def __init__(self):
        self.b = bytearray()

    def varint(self, n):
        while True:
            if n < 0x80:
                self.b.append(n)
                return
            self.b.append((n & 0x7F) | 0x80)
            n >>= 7

    def zigzag(self, n):
        self.varint(((n << 1) ^ (n >> 63)) & 0xFFFFFFFFFFFFFFFF)

    def binary(self, v):
        v = as_bytes(v)
        self.varint(len(v))
        self.b += v

    def value(self, t, v):
        if t == BOOL:                      # コンテナ内の bool
            self.b.append(1 if v else 2)
        elif t == BYTE:
            self.b.append(v & 0xFF)
        elif t in (I16, I32, I64):
            self.zigzag(v)
        elif t == DOUBLE:
            self.b += _struct.pack("<d", v)
        elif t == STRING:
            self.binary(v)
        elif t == STRUCT:
            self.fields(v)
        elif t in (LIST, SET):
            et, items = v
            n = len(items)
            if n < 15:
                self.b.append((n << 4) | _CTYPE[et])
            else:
                self.b.append(0xF0 | _CTYPE[et])
                self.varint(n)
            for x in items:
                self.value(et, x)
        elif t == MAP:
            kt, vt, d = v
            if not d:
                self.b.append(0)
                return
            self.varint(len(d))
            self.b.append((_CTYPE[kt] << 4) | _CTYPE[vt])
            for k, x in d.items():
                self.value(kt, k)
                self.value(vt, x)
        else:
            raise ValueError(f"未対応の型 {t}")

    def fields(self, fields):
        last = 0
        for fid, t, v in sorted((f for f in fields if f[2] is not None),
                                key=lambda f: f[0]):
            ct = (1 if v else 2) if t == BOOL else _CTYPE[t]
            delta = fid - last
            if 0 < delta <= 15:
                self.b.append((delta << 4) | ct)
            else:
                self.b.append(ct)
                self.zigzag(fid)
            last = fid
            if t != BOOL:
                self.value(t, v)
        self.b.append(0)                   # STOP


def pack(method, fields, seqid=0):
    """CALL メッセージを TCompact で組み立てる。"""
    w = _Writer()
    w.b += b"\x82\x21"                     # protocol id, CALL(1) | version 1
    w.varint(seqid)
    w.binary(method)
    w.fields(fields)
    return bytes(w.b)


class _Reader:
    def __init__(self, data):
        self.d = data
        self.p = 0

    def u8(self):
        b = self.d[self.p]
        self.p += 1
        return b

    def varint(self):
        r = s = 0
        while True:
            b = self.u8()
            r |= (b & 0x7F) << s
            if not b & 0x80:
                return r
            s += 7

    def zigzag(self):
        n = self.varint()
        return (n >> 1) ^ -(n & 1)

    def binary(self):
        n = self.varint()
        raw = bytes(self.d[self.p:self.p + n])
        self.p += n
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            return raw

    def value(self, ct):
        if ct in (1, 2):                   # コンテナ内の bool は 1 バイト
            return self.u8() == 1
        if ct == 3:
            b = self.u8()
            return b - 256 if b > 127 else b
        if ct in (4, 5, 6):
            return self.zigzag()
        if ct == 7:
            v = _struct.unpack("<d", self.d[self.p:self.p + 8])[0]
            self.p += 8
            return v
        if ct == 8:
            return self.binary()
        if ct in (9, 10):
            b = self.u8()
            n, et = b >> 4, b & 0x0F
            if n == 15:
                n = self.varint()
            return [self.value(et) for _ in range(n)]
        if ct == 11:
            n = self.varint()
            if n == 0:
                return {}
            kv = self.u8()
            kt, vt = kv >> 4, kv & 0x0F
            out = {}
            for _ in range(n):
                k = self.value(kt)
                out[k] = self.value(vt)
            return out
        if ct == 12:
            return self.struct()
        raise ValueError(f"未対応の compact 型 {ct} (pos={self.p})")

    def struct(self):
        out = {}
        last = 0
        while True:
            b = self.u8()
            if b == 0:
                return out
            ct, delta = b & 0x0F, b >> 4
            fid = last + delta if delta else self.zigzag()
            last = fid
            out[fid] = (ct == 1) if ct in (1, 2) else self.value(ct)


def unpack(data):
    """REPLY を解析して戻り値（フィールド 0）を返す。例外なら LineError。"""
    r = _Reader(data)
    if r.u8() != 0x82:
        raise ValueError("TCompact ではありません: " + bytes(data[:16]).hex())
    r.u8()                                 # type | version
    r.varint()                             # seqid
    r.binary()                             # method name
    if r.p >= len(data):
        return None
    res = r.struct()
    if 0 in res:
        return res[0]
    if not res:
        return None                        # void
    exc = next(iter(res.values()))
    if isinstance(exc, dict):
        raise LineError(exc.get(1, 0), exc.get(2, exc))
    raise LineError(0, exc)


def unpack_struct(data):
    """封筒なしの素の構造体を読む。"""
    return _Reader(data).struct()
