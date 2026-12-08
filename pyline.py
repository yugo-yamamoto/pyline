# /// script
# requires-python = ">=3.10"
# dependencies = [
#   "requests",
#   "cryptography",
#   "qrcode",
#   "pillow",
# ]
# ///
"""PyLine — Python + tkinter の最小 LINE クライアント（テキストのみ）。

実行:  uv run pyline.py
セッション（トークン・証明書・E2EE 鍵）は ~/.pyline/session.json に保存される。
"""
import json
import os
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
import traceback
import webbrowser
from datetime import datetime
from pathlib import Path
from tkinter import font as tkfont
from tkinter import messagebox, ttk

import qrcode

sys.path.insert(0, str(Path(__file__).resolve().parent))
from line_api import (LineClient, OP_NOTIFIED_READ_MESSAGE,  # noqa: E402
                      OP_RECEIVE_MESSAGE, OP_SEND_MESSAGE, TransportError,
                      album_label)
from thrift_compact import LineError  # noqa: E402

SESSION_PATH = Path.home() / ".pyline" / "session.json"
SETTINGS_PATH = Path.home() / ".pyline" / "settings.json"
FONT_SIZE_DEFAULT, FONT_SIZE_MIN, FONT_SIZE_MAX = 10, 6, 32
# 役割ごとの基準サイズ（本文 10pt のとき）。本文サイズに比例して拡縮する。
FONT_ROLES = {"body": (10, "normal"), "small": (8, "normal"), "log": (9, "normal"),
              "title": (12, "bold"), "heading": (13, "normal"), "pin": (28, "bold")}
POLL_INTERVAL = 5          # 秒。短くしすぎるとアカウント制限のリスクがある
STICKER_MAX_PX = 140       # スタンプの最大表示サイズ（100% 基準）
QR_EXPIRE_MS = 120_000     # QR コードの有効時間（LINE の画面の「約2分」）
FLEX_IMAGE_MAX_PX = 240    # Flex 内の画像の最大表示サイズ（100% 基準）
INPUT_LINES_DEFAULT = 3    # 入力欄の高さ（行数）。境目のドラッグか Ctrl+Shift+↑↓ で変えられる
INPUT_LINES_MIN, INPUT_LINES_MAX = 1, 20
MSG_MIN_LINES = 4          # 入力欄を大きくしても、トーク表示欄はこの行数分は残す
ALBUM_THUMB_PX = 160       # アルバム一覧のサムネイルの大きさ（100% 基準）
ALBUM_WORKERS = 4          # アルバム一覧でサムネイルを同時に取得する数
# フォーカスのある欄を示す枠（Text/Listbox は highlight*、ttk 部品は枠 Frame の背景色で表す）
FOCUS_COLOR = "#1a73e8"
UNFOCUS_COLOR = "#c8c8c8"
FOCUS_PX = 3               # 枠の太さ（100% 基準）
JP_FONTS = ["Yu Gothic UI", "游ゴシック", "Yu Gothic", "Meiryo", "メイリオ",
            "BIZ UDGothic", "Noto Sans CJK JP", "Noto Sans JP", "IPAexGothic",
            "TakaoPGothic"]


class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        root.title("PyLine")
        # ウィンドウ左上・タスクバーのアイコン（Windows は .ico をそのまま使える）
        ico = Path(__file__).resolve().parent / "pyline.ico"
        if sys.platform == "win32" and ico.exists():
            try:
                root.iconbitmap(default=str(ico))
            except tk.TclError:
                pass
        dpi = system_dpi(root)
        root.tk.call("tk", "scaling", dpi / 72)   # ポイント指定のフォントを DPI に合わせる
        self.scale = dpi / 96                     # 100% = 96dpi に対する倍率
        root.geometry(f"{self.px(900)}x{self.px(680)}")
        root.minsize(self.px(640), self.px(480))
        self._setup_font()

        self.q = queue.Queue()
        self.client = LineClient(SESSION_PATH, log=self.log)
        self.names = {}            # mid -> 表示名
        self.chats = []            # [(mid, name, kind)] 表示順
        self.visible = []          # Listbox の行に対応する mid
        self.messages = {}         # chat mid -> {msg id: msg}
        self.loaded = set()        # 履歴取得済みのトーク
        self.unread = set()
        self.last_time = {}        # chat mid -> 最終更新ミリ秒
        self.read_sent = {}        # chat mid -> こちらが既読を送った位置のメッセージ ID（int）
        self.read_marks = {}       # chat mid -> {読んだ人の mid: 既読位置のメッセージ ID}
        self.current = None
        self.polling = False
        self.name_lookup_pending = set()
        self.images = {}           # "stk:ID" / "url:URL" -> PhotoImage（参照を持たないと消える）
        self.image_pending = set()
        self.album_windows = {}     # (chat, album_id) -> AlbumWindow
        self.image_failed = {}     # キー -> 再試行してよい時刻（inf なら諦める）

        self._build_log_area()
        self.login_frame = self._build_login()
        self.main_frame = self._build_main()
        self._bind_zoom_keys()
        # Tab の順番: 画面の左上から右下へ（上の列 → 左の列 → 右の列 → 下のログ欄）
        self.focus_order = [
            self.reload_btn, self.zoom_out_btn, self.zoom_in_btn, self.logout_btn,
            self.filter_entry, self.chat_list,
            self.read_btn, self.msg_text, self.input, self.send_btn,
            self.log_toggle_btn, self.copy_btn, self.clear_btn, self.log_text,
        ]
        self._bind_tab_traversal(self.input, self.msg_text, self.log_text)
        # フォーカスが移るたびに、文字を打つ欄なら IME を有効に（＋変換中の文字の大きさ）、それ以外は止める
        root.bind_all("<FocusIn>", self._on_focus_ime, add="+")
        for seq, d in (("<Tab>", +1), ("<Shift-Tab>", -1), ("<ISO_Left_Tab>", -1)):
            try:
                root.bind_all(seq, lambda e, d=d: self._focus_step(e.widget, d))
            except tk.TclError:
                pass                              # Windows には ISO_Left_Tab が無い
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        root.after(100, self._drain)
        if self.font_warning:
            self.log(self.font_warning)
        self.start()

    # ------------------------------------------------------------------ 共通
    def _focus_hl(self):
        """tk.Text / tk.Listbox 用: フォーカス時は太い青枠、それ以外は薄い灰色の枠。"""
        return {"highlightthickness": self.px(FOCUS_PX), "highlightcolor": FOCUS_COLOR,
                "highlightbackground": UNFOCUS_COLOR}

    def _focus_ring(self, parent, make):
        """ttk 部品を枠用の Frame で包み、フォーカス中だけ枠を青くする。

        Windows 標準の vista テーマは ttk 部品のフォーカス表示（点線）の色も太さも
        変えられないため、外側の Frame の背景色で枠を描く。返り値の Frame を pack し、
        中の部品は .inner で参照する。
        """
        ring = tk.Frame(parent, takefocus=0)
        normal = ring.cget("bg")
        w = make(ring)
        w.pack(fill="both", expand=True, padx=self.px(FOCUS_PX), pady=self.px(FOCUS_PX))
        w.bind("<FocusIn>", lambda e: ring.configure(bg=FOCUS_COLOR), add="+")
        w.bind("<FocusOut>", lambda e: ring.configure(bg=normal), add="+")
        if isinstance(w, ttk.Button):
            # IME がオンのままだとスペースキーが全角スペース（U+3000）として届くので、それでも押せるように
            w.bind("<KeyPress>", lambda e: (w.invoke(), "break")[1] if e.char == "\u3000" else None,
                   add="+")
        ring.inner = w
        return ring

    def px(self, n):
        """100% 基準のピクセル値を現在の拡大率に合わせる。"""
        return int(round(n * self.scale))

    def _setup_font(self):
        fams = set(tkfont.families(self.root))
        fam = next((f for f in JP_FONTS if f in fams), None)
        self.font_family = fam or "TkDefaultFont"
        self.font_warning = None
        if fams <= {"fixed"}:
            self.font_warning = ("この Tk は日本語フォントを使えません（Xft 非対応）。"
                                 "WSL では ./run.sh で Windows 側から起動してください")
        # ボタン・ラベル等の既定フォント（Tk の名前付きフォント）
        self.tk_fonts = []
        for name in ("TkDefaultFont", "TkTextFont", "TkFixedFont", "TkMenuFont",
                     "TkHeadingFont"):
            try:
                f = tkfont.nametofont(name)
                if fam:
                    f.configure(family=fam)
                self.tk_fonts.append(f)
            except tk.TclError:
                pass
        # 画面内で使うフォント。Font オブジェクトなのでサイズ変更が即座に全体へ反映される
        self.fonts = {role: tkfont.Font(self.root, family=self.font_family,
                                        weight=weight)
                      for role, (_, weight) in FONT_ROLES.items()}
        self.font_size = self._load_font_size()
        self.apply_font_size()

    # ------------------------------------------------------------------ 文字サイズ
    def _load_font_size(self):
        try:
            v = int(json.loads(SETTINGS_PATH.read_text()).get("font_size"))
            return max(FONT_SIZE_MIN, min(FONT_SIZE_MAX, v))
        except Exception:
            return FONT_SIZE_DEFAULT

    def _save_settings(self):
        try:
            SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
            SETTINGS_PATH.write_text(json.dumps({
                "font_size": self.font_size,
                "log_open": getattr(self, "log_open", True),
                "input_lines": getattr(self, "input_lines", INPUT_LINES_DEFAULT)}))
        except Exception as e:
            self.log(f"設定を保存できません: {e}")

    def apply_font_size(self):
        ratio = self.font_size / FONT_SIZE_DEFAULT
        for role, (base, _) in FONT_ROLES.items():
            self.fonts[role].configure(size=max(1, round(base * ratio)))
        for f in self.tk_fonts:
            f.configure(size=self.font_size)
        if hasattr(self, "size_label"):
            self.size_label.configure(text=f"{self.font_size}pt")
        if hasattr(self, "msg_text"):
            self.render_messages()     # LINE 絵文字を新しい文字サイズで作り直す
        if hasattr(self, "input"):
            self.sync_ime_font()       # 入力中の欄なら IME の変換中の文字も合わせる

    def _ime_font_of(self, w):
        """IME のフォントを合わせる欄なら、その欄のフォントを返す。"""
        if w is getattr(self, "input", None):
            return self.fonts["body"]
        if w is getattr(self, "filter_entry", None):
            return tkfont.nametofont("TkTextFont")
        return None

    @staticmethod
    def _accepts_text(w):
        """文字を打てる欄か（Entry、または編集できる Text）。"""
        if isinstance(w, (tk.Entry, ttk.Entry)):
            return str(w.cget("state")) != "disabled"
        if isinstance(w, tk.Text):
            return str(w.cget("state")) == "normal"
        return False

    def _on_focus_ime(self, e):
        w = e.widget
        if not isinstance(w, tk.Misc) or sys.platform != "win32":
            return
        typing = self._accepts_text(w)
        try:
            set_ime_enabled(w, typing)
        except Exception as ex:
            if not getattr(self, "_ime_warned", False):
                self._ime_warned = True
                self.log(f"IME を切り替えられませんでした: {ex}")
        if typing:
            self.sync_ime_font(w)

    def sync_ime_font(self, w=None):
        """フォーカスのある入力欄の文字サイズを IME の変換中の文字にも反映する。"""
        w = w or self.root.focus_get()
        font = self._ime_font_of(w)
        if font is None:
            return
        try:
            ok = set_ime_font(w, font)
        except Exception as e:
            ok, err = False, e
        else:
            err = None
        if not ok and sys.platform == "win32" and not getattr(self, "_ime_warned", False):
            self._ime_warned = True
            self.log(f"IME の文字サイズを設定できませんでした{f': {err}' if err else ''}")

    def zoom(self, delta):
        """delta=+1/-1 で拡大縮小、0 で既定サイズに戻す。"""
        new = FONT_SIZE_DEFAULT if delta == 0 else self.font_size + delta
        new = max(FONT_SIZE_MIN, min(FONT_SIZE_MAX, new))
        if new == self.font_size:
            return "break"
        self.font_size = new
        self.apply_font_size()
        self._save_settings()
        self.log(f"文字サイズ: {new}pt")
        return "break"

    def _bind_zoom_keys(self):
        r = self.root
        # Ctrl + : US 配列は "=" キー、JIS 配列は ";" キーが "+" を兼ねる
        for seq in ("<Control-plus>", "<Control-equal>", "<Control-semicolon>",
                    "<Control-KP_Add>"):
            r.bind_all(seq, lambda e: self.zoom(+1))
        for seq in ("<Control-minus>", "<Control-KP_Subtract>"):
            r.bind_all(seq, lambda e: self.zoom(-1))
        for seq in ("<Control-0>", "<Control-KP_0>"):
            r.bind_all(seq, lambda e: self.zoom(0))
        # ブラウザのリロードと同じく Ctrl+R / F5 で一覧を更新、既読は Ctrl+M（Mark）
        for seq in ("<Control-r>", "<Control-R>", "<F5>"):
            r.bind_all(seq, lambda e: (self._reload_shortcut(), "break")[1])
        for seq in ("<Control-m>", "<Control-M>"):
            r.bind_all(seq, lambda e: (self.mark_read(), "break")[1])
        r.bind_all("<Control-MouseWheel>",
                   lambda e: self.zoom(+1 if e.delta > 0 else -1))
        r.bind_all("<Control-Button-4>", lambda e: self.zoom(+1))   # X11 のホイール
        r.bind_all("<Control-Button-5>", lambda e: self.zoom(-1))

    def ui(self, fn, *a):
        """ワーカースレッドから UI スレッドへ処理を渡す。"""
        self.q.put((fn, a))

    def _drain(self):
        try:
            while True:
                fn, a = self.q.get_nowait()
                try:
                    fn(*a)
                except Exception:
                    self._append_log(traceback.format_exc())
        except queue.Empty:
            pass
        self.root.after(100, self._drain)

    def bg(self, fn, on_ok=None, on_err=None):
        def run():
            try:
                r = fn()
            except Exception as e:
                self.log(f"エラー: {type(e).__name__}: {e}")
                if on_err:
                    self.ui(on_err, e)
                return
            if on_ok:
                self.ui(on_ok, r)
        threading.Thread(target=run, daemon=True).start()

    def log(self, msg):
        line = f"{datetime.now():%H:%M:%S} {msg}"
        print(line, file=sys.stderr)
        self.ui(self._append_log, line)

    # ------------------------------------------------------------------ ログ欄
    def _build_log_area(self):
        f = ttk.LabelFrame(self.root, text="イベントログ")
        f.pack(side="bottom", fill="x", padx=6, pady=(0, 6))
        bar = ttk.Frame(f)
        bar.pack(fill="x")
        # 開閉ボタン（畳んでもコピーはできる）。状態は settings.json に保存する
        ring = self._focus_ring(bar, lambda p: ttk.Button(p, width=10,
                                                          command=self.toggle_log))
        ring.pack(side="left", padx=2, pady=2)
        self.log_toggle_btn = ring.inner
        ring = self._focus_ring(bar, lambda p: ttk.Button(p, text="ログをコピー",
                                                          command=self.copy_log))
        ring.pack(side="left", padx=2, pady=2)
        self.copy_btn = ring.inner
        ring = self._focus_ring(bar, lambda p: ttk.Button(p, text="クリア",
                                                          command=lambda: self._log_set("")))
        ring.pack(side="left", padx=2)
        self.clear_btn = ring.inner
        self.log_text = tk.Text(f, height=6, wrap="word", state="disabled",
                                font=self.fonts["log"], bg="#f6f6f6", **self._focus_hl())
        try:
            self.log_open = bool(json.loads(SETTINGS_PATH.read_text()).get("log_open", True))
        except Exception:
            self.log_open = True
        self._apply_log_open()

    def toggle_log(self):
        self.log_open = not self.log_open
        self._apply_log_open()
        self._save_settings()

    def _apply_log_open(self):
        if self.log_open:
            self.log_text.pack(fill="x", padx=2, pady=2)
            self.log_toggle_btn.configure(text="▼ 畳む")
        else:
            if self.root.focus_get() is self.log_text:
                self.log_toggle_btn.focus_set()     # 隠す欄にフォーカスを残さない
            self.log_text.pack_forget()
            self.log_toggle_btn.configure(text="▶ 開く")

    def _append_log(self, line):
        self.log_text.configure(state="normal")
        self.log_text.insert("end", line.rstrip() + "\n")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _log_set(self, s):
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.insert("end", s)
        self.log_text.configure(state="disabled")

    def copy_log(self):
        self.root.clipboard_clear()
        self.root.clipboard_append(self.log_text.get("1.0", "end"))
        self.log("ログをクリップボードにコピーしました")

    # ------------------------------------------------------------------ ログイン画面
    def _build_login(self):
        f = ttk.Frame(self.root, padding=16)
        ttk.Label(f, text="スマホの LINE で QR コードを読み取ってください",
                  font=self.fonts["heading"]).pack(pady=(0, 8))
        self.qr_canvas = tk.Canvas(f, width=self.px(300), height=self.px(300), bg="white",
                                   highlightthickness=1, highlightbackground="#ccc")
        self.qr_canvas.pack()
        self.pin_label = ttk.Label(f, text="", font=self.fonts["pin"],
                                   foreground="#06c755")   # PIN が出たときだけ置く（空でも高さを取るため）
        self.login_status = ttk.Label(f, text="", wraplength=self.px(500))
        self.login_status.pack()
        self.retry_ring = self._focus_ring(
            f, lambda p: ttk.Button(p, text="QR を作り直す", command=self.start_qr_login))
        self.retry_btn = self.retry_ring.inner
        return f

    def show_login(self):
        self.main_frame.pack_forget()
        self.login_frame.pack(fill="both", expand=True)

    def draw_qr(self, url):
        qr = qrcode.QRCode(border=2)
        qr.add_data(url)
        qr.make(fit=True)
        mat = qr.get_matrix()
        c = self.qr_canvas
        c.delete("all")
        size = self.px(300)
        cell = size // len(mat)
        off = (size - cell * len(mat)) // 2
        for y, row in enumerate(mat):
            for x, v in enumerate(row):
                if v:
                    c.create_rectangle(off + x * cell, off + y * cell,
                                       off + (x + 1) * cell, off + (y + 1) * cell,
                                       fill="black", outline="")

    def start_qr_login(self):
        """QR ログインを始める。表示中に「QR を作り直す」を押すと、新しい QR で始め直す。

        前の QR の待ち（ロングポール）は止められないので、世代番号で古い結果を無視する。
        """
        self.qr_gen = gen = getattr(self, "qr_gen", 0) + 1
        live = lambda: gen == self.qr_gen
        self.show_login()
        self.retry_ring.pack_forget()
        self.pin_label.configure(text="")
        self.pin_label.pack_forget()
        self.qr_canvas.delete("all")
        self.login_status.configure(text="QR コードを準備中…")

        def shown(url):
            if not live():
                return
            self.draw_qr(url)
            self.login_status.configure(
                text="LINE アプリ → ホーム → 右上の QR リーダーで読み取り（約2分で失効）")
            self.retry_ring.pack(pady=8)          # 作り直しはいつでもできる
            self.root.after(QR_EXPIRE_MS, expired)

        def expired():
            if live() and not self.pin_label.cget("text") \
                    and self.login_frame.winfo_ismapped():
                self.log("QR コードの期限が切れました")
                self.login_status.configure(
                    text="QR コードの期限が切れました。「QR を作り直す」を押してください")

        def on_qr(url):
            if live():
                self.log("QR コードを表示しました。スマホで読み取ってください")
                self.ui(shown, url)

        def show_pin(pin):
            if live():
                self.pin_label.configure(text=f"PIN: {pin}")
                self.pin_label.pack(pady=8, before=self.login_status)

        def on_pin(pin):
            if live():
                self.ui(show_pin, pin)
                self.ui(self.login_status.configure,
                        {"text": "スマホに表示された入力欄にこの PIN を入力してください"})

        def on_status(s):
            if live():
                self.ui(self.login_status.configure, {"text": s})

        def work():
            try:
                self.client.login_qr(on_qr, on_pin, on_status)
            except Exception:
                if not live():
                    return None              # 作り直した後の古い QR の失敗は無視する
                raise
            return self.client.verify() if live() else None

        def ok(name):
            if live() and name is not None:
                self.on_logged_in(name)

        def err(e):
            if not live():
                return
            self.login_status.configure(text=f"ログインできませんでした: {e}")
            self.retry_ring.pack(pady=8)

        self.bg(work, ok, err)

    # ------------------------------------------------------------------ 起動
    def start(self):
        if not self.client.has_token():
            self.start_qr_login()
            return
        self.log("保存済みトークンでログインを試みます")

        def work():
            try:
                return self.client.verify()
            except LineError as e:
                if not e.session_dead:
                    raise
                self.log("セッション切れ → トークン更新を試みます")
                if self.client.refresh_access_token():
                    return self.client.verify()
                raise

        def err(e):
            if isinstance(e, LineError):
                self.log("保存済みセッションは使えません。QR ログインします")
                self.client.logout_local()
                self.start_qr_login()
            else:   # 通信エラー等ではトークンを消さない
                self.show_login()
                self.login_status.configure(text=f"接続できませんでした: {e}")
                self.retry_btn.configure(text="再試行", command=self.retry_start)
                self.retry_ring.pack(pady=8)

        self.bg(work, self.on_logged_in, err)

    def retry_start(self):
        self.retry_btn.configure(text="QR を作り直す", command=self.start_qr_login)
        self.retry_ring.pack_forget()
        self.start()

    def on_logged_in(self, name):
        self.log(f"ログインしました: {name}")
        self.login_frame.pack_forget()
        self.main_frame.pack(fill="both", expand=True)
        self.chat_list.focus_set()          # 開いたときはトーク一覧から操作できるように
        self.me_label.configure(text=f"ログイン中: {name}")
        self.reload_chats()
        self.start_polling()

    # ------------------------------------------------------------------ メイン画面
    def _build_main(self):
        f = ttk.Frame(self.root)
        top = ttk.Frame(f, padding=(6, 4))
        top.pack(fill="x")
        self.me_label = ttk.Label(top, text="")
        self.me_label.pack(side="left")
        ring = self._focus_ring(top, lambda p: ttk.Button(p, text="ログアウト",
                                                          command=self.logout))
        ring.pack(side="right")
        self.logout_btn = ring.inner
        zf = ttk.Frame(top)
        zf.pack(side="right", padx=self.px(8))
        ring = self._focus_ring(zf, lambda p: ttk.Button(p, text="A−", width=3,
                                                         command=lambda: self.zoom(-1)))
        ring.pack(side="left")
        self.zoom_out_btn = ring.inner
        self.size_label = ttk.Label(zf, text=f"{self.font_size}pt", width=5, anchor="center")
        self.size_label.pack(side="left")
        ring = self._focus_ring(zf, lambda p: ttk.Button(p, text="A＋", width=3,
                                                         command=lambda: self.zoom(+1)))
        ring.pack(side="left")
        self.zoom_in_btn = ring.inner
        ring = self._focus_ring(top, lambda p: ttk.Button(p, text="一覧を更新",
                                                          command=self.reload_chats))
        ring.inner.configure(text="一覧を更新 (Ctrl+R)")
        ring.pack(side="right", padx=4)
        self.reload_btn = ring.inner
        self.poll_label = ttk.Label(top, text="", foreground="#888")
        self.poll_label.pack(side="right", padx=8)

        pane = ttk.PanedWindow(f, orient="horizontal")
        pane.pack(fill="both", expand=True, padx=6, pady=4)

        left = ttk.Frame(pane)
        self.filter_var = tk.StringVar()
        self.filter_var.trace_add("write", lambda *_: self.render_chat_list())
        ring = self._focus_ring(left, lambda p: ttk.Entry(p, textvariable=self.filter_var))
        ring.pack(fill="x", pady=(0, 4))
        self.filter_entry = ring.inner
        lf = ttk.Frame(left)
        lf.pack(fill="both", expand=True)
        self.chat_list = tk.Listbox(lf, activestyle="none", exportselection=False,
                                    font=self.fonts["body"], **self._focus_hl())
        sb = ttk.Scrollbar(lf, command=self.chat_list.yview)
        self.chat_list.configure(yscrollcommand=sb.set)
        self.chat_list.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.chat_list.bind("<<ListboxSelect>>", self.on_select_chat)
        # vi 風: j で下、k で上（一覧にフォーカスがあるときだけ。入力欄では普通に文字が打てる）
        self.chat_list.bind("<Down>", lambda e: self._move_chat(+1))
        self.chat_list.bind("<Up>", lambda e: self._move_chat(-1))
        self.chat_list.bind("<KeyPress-j>", lambda e: self._move_chat(+1))
        self.chat_list.bind("<KeyPress-k>", lambda e: self._move_chat(-1))
        pane.add(left, weight=1)

        right = ttk.Frame(pane)
        head = ttk.Frame(right)
        head.pack(fill="x", pady=(0, 4))
        self.chat_title = ttk.Label(head, text="トークを選択してください",
                                    font=self.fonts["title"])
        self.chat_title.pack(side="left", fill="x", expand=True)
        # 既読はこのボタン（か Ctrl+M）を押したときだけ送る。開いただけでは送らない
        read_ring = self._focus_ring(
            head, lambda p: ttk.Button(p, text="既読にする (Ctrl+M)", command=self.mark_read))
        read_ring.pack(side="right")
        self.read_btn = read_ring.inner
        self.read_btn.configure(state="disabled")
        for seq in ("<Return>", "<KP_Enter>"):
            self.read_btn.bind(seq, lambda e: (self.read_btn.invoke(), "break")[1])
        self.read_state = ttk.Label(head, text="", foreground="#888",
                                    font=self.fonts["small"])
        self.read_state.pack(side="right", padx=(0, self.px(6)))
        mf = ttk.Frame(right)   # pack は入力欄の後（入力欄を優先して確保するため）
        self.msg_text = tk.Text(mf, wrap="word", state="disabled",
                                font=self.fonts["body"], padx=self.px(8), pady=self.px(6),
                                bg="#8cabd8", **self._focus_hl())
        msb = ttk.Scrollbar(mf, command=self.msg_text.yview)
        self.msg_text.configure(yscrollcommand=msb.set)
        self.msg_text.pack(side="left", fill="both", expand=True)
        msb.pack(side="right", fill="y")
        t = self.msg_text
        t.tag_configure("meta", foreground="#2b3a55", font=self.fonts["small"])
        t.tag_configure("me_meta", foreground="#2b3a55", font=self.fonts["small"])
        t.tag_configure("other", background="white", lmargin1=self.px(4), lmargin2=self.px(4),
                        rmargin=self.px(120), spacing3=self.px(8))
        # 自分のメッセージも左揃え（相手と同じ余白）。色（緑）と「自分」の表示で区別する
        t.tag_configure("me", background="#a5e87a", lmargin1=self.px(4), lmargin2=self.px(4),
                        rmargin=self.px(120), spacing3=self.px(8))
        t.tag_configure("sticker_other", lmargin1=self.px(4), spacing3=self.px(8))
        t.tag_configure("sticker_me", lmargin1=self.px(4), spacing3=self.px(8))
        t.tag_configure("link", foreground="#0645ad", underline=True)
        # 選択範囲を吹き出しの背景色より優先する（しないと白地に白文字になって消える）。
        # フォーカスが外れても選択が見えるよう、非アクティブ時の色も付ける
        t.tag_raise("sel")
        t.configure(inactiveselectbackground="#9cc3f5")

        # 下端から先に確保する。tkinter は後から pack した部品から縮めるので、
        # 入力欄を先に置けば、狭いときはメッセージ表示の方が縮む。
        ttk.Label(right, text="Enter で改行 ／ Tab で送信ボタンへ → Enter か Space で送信",
                  foreground="#888").pack(side="bottom", anchor="e")
        inp = ttk.Frame(right)
        inp.pack(side="bottom", fill="x", pady=(self.px(2), 0))
        # 入力欄の上の境目。上下にドラッグすると入力欄の高さ（行数）が変わる
        grip = tk.Frame(right, height=self.px(8), cursor="sb_v_double_arrow", bg="#c8c8c8",
                        takefocus=0)
        grip.pack(side="bottom", fill="x", pady=(self.px(4), 0))
        grip.bind("<ButtonPress-1>", self._grip_press)
        grip.bind("<B1-Motion>", self._grip_drag)
        grip.bind("<ButtonRelease-1>", lambda e: self._save_settings())
        try:
            n = int(json.loads(SETTINGS_PATH.read_text()).get("input_lines", INPUT_LINES_DEFAULT))
        except Exception:
            n = INPUT_LINES_DEFAULT
        self.input_lines = max(INPUT_LINES_MIN, min(INPUT_LINES_MAX, n))
        # Enter は Text 標準のまま改行（送信はしない）
        self.input = tk.Text(inp, height=self.input_lines, width=20, wrap="word",
                             font=self.fonts["body"], **self._focus_hl())
        for seq, d in (("<Control-Shift-Up>", +1), ("<Control-Shift-Down>", -1)):
            self.input.bind(seq, lambda e, d=d: (self.set_input_lines(self.input_lines + d,
                                                                       save=True), "break")[1])
        send_ring = self._focus_ring(inp, lambda p: ttk.Button(p, text="送信", command=self.send))
        # 送信ボタンを先に置く（入力欄が幅を取りすぎてボタンが隠れないように）
        send_ring.pack(side="right", fill="y", padx=(self.px(4), 0))
        self.input.pack(side="left", fill="x", expand=True)
        self.send_btn = send_ring.inner
        # ttk.Button は標準では Space でしか押せないので Enter でも押せるようにする
        for seq in ("<Return>", "<KP_Enter>"):
            self.send_btn.bind(seq, lambda e: (self.send_btn.invoke(), "break")[1])
        mf.pack(fill="both", expand=True)
        pane.add(right, weight=3)
        return f

    # ------------------------------------------------------------------ 入力欄の高さ
    def set_input_lines(self, n, save=False):
        n = max(INPUT_LINES_MIN, min(INPUT_LINES_MAX, n))
        if n > self.input_lines and self.msg_text.winfo_ismapped():
            # トーク表示欄が最低 MSG_MIN_LINES 行は残るように、増やせる行数を抑える
            self.root.update_idletasks()
            line = max(1, self.fonts["body"].metrics("linespace"))
            room = (self.msg_text.winfo_height() - MSG_MIN_LINES * line) // line
            n = max(self.input_lines, min(n, self.input_lines + max(0, room)))
        if n != self.input_lines:
            self.input_lines = n
            self.input.configure(height=n)
        if save:
            self._save_settings()

    def _grip_press(self, e):
        self._grip_start = (e.y_root, self.input_lines)

    def _grip_drag(self, e):
        y0, n0 = getattr(self, "_grip_start", (e.y_root, self.input_lines))
        line = max(1, self.fonts["body"].metrics("linespace"))
        # 上へドラッグすると大きく（境目は入力欄の上にあるため）
        self.set_input_lines(n0 + round((y0 - e.y_root) / line))

    def _reload_shortcut(self):
        """Ctrl+R / F5: ログイン後のメイン画面でだけ一覧を更新する。"""
        if self.main_frame.winfo_ismapped():
            self.reload_chats()

    def reload_chats(self):
        self.log("友だち・グループ一覧を取得中…")

        def work():
            groups = self.client.get_groups()
            friends = self.client.get_friends()
            try:
                boxes = self.client.get_message_boxes()
            except Exception as e:
                self.log(f"トークの更新日時を取得できません: {e}")
                boxes = {}
            unknown = [m for m in boxes if m not in groups and m not in friends
                       and m[:1] == "u"]
            others = self.client.get_contact_names(unknown) if unknown else {}
            return groups, friends, boxes, others

        def ok(r):
            groups, friends, boxes, others = r
            self.names.update(groups)
            self.names.update(friends)
            self.names.update(others)
            for mid, (t, unread) in boxes.items():
                self.last_time[mid] = max(self.last_time.get(mid, 0), t)
                if unread and mid != self.current:
                    self.unread.add(mid)
            # 更新日時の新しい順 → 履歴のないトークは名前順（グループ → 友だち）
            all_mids = list(dict.fromkeys(
                list(boxes) + sorted(groups, key=lambda m: groups[m])
                + sorted(friends, key=lambda m: friends[m])))
            all_mids.sort(key=lambda m: -self.last_time.get(m, 0))  # 安定ソート
            self.chats = []
            for mid in all_mids:
                kind = "group" if mid[:1] in ("c", "r") else "friend"
                self.chats.append((mid, self.names.get(mid, mid), kind))
            self.log(f"グループ {len(groups)} 件 / 友だち {len(friends)} 件 / "
                     f"更新日時あり {len(boxes)} 件")
            self.render_chat_list()
        self.bg(work, ok)

    def _chat_row_text(self, mid, name, kind):
        mark = "● " if mid in self.unread else "   "
        prefix = "[G] " if kind == "group" else ""
        return f"{mark}{prefix}{name}"

    def render_chat_list(self):
        """一覧を作り直す。スクロール位置と選択・キーボードの現在位置は保つ。"""
        lb = self.chat_list
        flt = self.filter_var.get().strip().lower()
        top = lb.yview()[0]
        lb.delete(0, "end")
        self.visible = []
        cur = None
        for mid, name, kind in self.chats:
            if flt and flt not in name.lower():
                continue
            lb.insert("end", self._chat_row_text(mid, name, kind))
            self.visible.append(mid)
            if mid == self.current:
                cur = len(self.visible) - 1
        lb.yview_moveto(top)
        if cur is not None:
            lb.selection_set(cur)
            lb.activate(cur)   # ↑↓キーの起点。作り直すと 0 に戻るので明示する

    def _refresh_chat_row(self, mid):
        """1 行だけ書き換える（未読マークの更新用）。一覧全体は作り直さない。"""
        if mid not in self.visible:
            return
        i = self.visible.index(mid)
        entry = next((c for c in self.chats if c[0] == mid), None)
        if entry is None:
            return
        lb = self.chat_list
        selected = i in lb.curselection()
        lb.delete(i)
        lb.insert(i, self._chat_row_text(*entry))
        if selected:
            lb.selection_set(i)
        lb.activate(i)

    def bump_chat(self, mid):
        """新着のあったトークを一覧の先頭へ。"""
        entry = next((c for c in self.chats if c[0] == mid), None)
        if entry is None:
            kind = "group" if mid[:1] in ("c", "r") else "friend"
            entry = (mid, self.names.get(mid, mid), kind)
        else:
            self.chats.remove(entry)
        self.chats.insert(0, entry)
        self.render_chat_list()

    def _move_chat(self, delta):
        """一覧の選択を delta 行動かす（↑↓キーと同じ動き）。"""
        lb = self.chat_list
        n = lb.size()
        if n == 0:
            return "break"
        sel = lb.curselection()
        cur = sel[0] if sel else lb.index("active")
        # 何も選んでいないとき（起動直後など）は、まず今の位置（先頭）を選ぶ
        new = max(0, min(n - 1, cur + delta if sel else cur))
        if new != cur or not sel:
            lb.selection_clear(0, "end")
            lb.selection_set(new)
            lb.activate(new)
            lb.see(new)
            self.on_select_chat()
        return "break"

    def on_select_chat(self, _evt=None):
        sel = self.chat_list.curselection()
        if not sel:
            return
        mid = self.visible[sel[0]]
        self.current = mid
        self.unread.discard(mid)
        self.chat_title.configure(text=self.names.get(mid, mid))
        self.render_messages()
        self._refresh_chat_row(mid)   # 作り直すと↑↓の位置が先頭に戻るので 1 行だけ更新
        if mid not in self.loaded:
            self.load_history(mid)
        self.load_read_marks(mid)

    # ------------------------------------------------------------------ 相手の既読
    def load_read_marks(self, mid):
        """開いたトークで、相手がどこまで読んだかを取得する（読み取りのみ）。"""
        self.bg(lambda: self.client.get_read_marks([mid]),
                lambda r: [self.merge_read_marks(c, m) for c, m in r.items()])

    def merge_read_marks(self, chat, marks):
        """既読位置を取り込む。後戻りはさせない（大きい方を残す）。"""
        cur = self.read_marks.setdefault(chat, {})
        changed = False
        for reader, mark in marks.items():
            if reader == self.client.mid or not isinstance(mark, int):
                continue
            if mark > cur.get(reader, -1):
                cur[reader] = mark
                changed = True
        if changed and chat == self.current:
            self.render_messages()

    def on_read_op(self, op):
        """受信中に届いた「相手が既読にした」通知（op type 55）。"""
        reader, chat = op.get(11), op.get(10)
        if not isinstance(reader, str) or reader == self.client.mid:
            return
        if not isinstance(chat, str) or chat == self.client.mid:
            chat = reader                 # 1:1 では自分宛てで届くので、読んだ人がトーク
        p3 = op.get(12)
        if isinstance(p3, str) and p3.isdigit():
            mark = int(p3)
        else:                             # 位置が無いときは手元の最新メッセージまで
            ids = [int(m["id"]) for m in self.messages.get(chat, {}).values()
                   if str(m.get("id") or "").isdigit()]
            if not ids:
                return
            mark = max(ids)
        self.merge_read_marks(chat, {reader: mark})

    def read_label(self, m):
        """自分のメッセージの既読表示（1:1 は「既読」、グループは「既読 N」）。"""
        mid = str(m.get("id") or "")
        if not mid.isdigit():
            return ""
        n = sum(1 for v in self.read_marks.get(self.client.chat_of(m), {}).values()
                if v >= int(mid))
        if n == 0:
            return ""
        return "既読" if m.get("to_type") == 0 else f"既読 {n}"

    def load_history(self, mid):
        self.log(f"履歴取得: {self.names.get(mid, mid)}")

        def ok(msgs):
            self.loaded.add(mid)
            for m in msgs:
                self.add_message(m, render=False)
            if mid == self.current:
                self.render_messages()
        self.bg(lambda: self.client.recent_messages(mid, 50), ok)

    def add_message(self, msg, render=True):
        chat = self.client.chat_of(msg)
        box = self.messages.setdefault(chat, {})
        key = msg["id"] or f"local-{time.time_ns()}"
        if msg["id"] and msg["id"] in box:
            return chat, False
        box[key] = msg
        self.last_time[chat] = max(self.last_time.get(chat, 0), msg["time"])
        if render and chat == self.current:
            self.render_messages()
        return chat, True

    def render_messages(self):
        t = self.msg_text
        t.configure(state="normal")
        t.delete("1.0", "end")
        # 前回の描画で作った画像クリック用タグ（とバインド）を捨てる
        old = [tag for tag in t.tag_names() if tag.startswith(("img", "lnk"))]
        if old:
            t.tag_delete(*old)
        msgs = sorted(self.messages.get(self.current, {}).values(),
                      key=lambda m: m["time"])
        unknown = set()
        for m in msgs:
            mine = m["from"] == self.client.mid
            ts = datetime.fromtimestamp(m["time"] / 1000).strftime("%m/%d %H:%M")
            if mine:
                read = self.read_label(m)
                t.insert("end", f"自分  {ts}{'  ' + read if read else ''}\n", "me_meta")
            else:
                name = self.names.get(m["from"])
                if name is None:
                    unknown.add(m["from"])
                    name = m["from"][:8] + "…"
                t.insert("end", f"{name}  {ts}\n", "meta")
            if m.get("flex"):
                self._render_flex(t, m["flex"], mine)
                continue
            if m.get("rich"):
                self._render_rich(t, m["rich"], mine)
                continue
            if m.get("album"):
                self._render_album(t, m["album"], mine)
                continue
            if m.get("image"):
                img = self.talk_image(m["image"])
                if img is not None:
                    url = LineClient.talk_image_url(m["image"])
                    self._insert_image(t, img, mine,
                                       lambda u=url: self.client.image_file(u))
                    continue                 # 取得中・取得失敗は下で「[画像]」と出す
            if m.get("video"):
                self._render_video(t, m["video"], mine)
                continue
            img = self.sticker_image(m.get("sticker_id"))
            if img is not None:
                sid = m["sticker_id"]
                self._insert_image(t, img, mine,
                                   lambda sid=sid: self.client.sticker_file(sid))
            elif m.get("sticons") and not m.get("decrypt_error"):
                self._insert_text_with_sticons(t, m["text"], m["sticons"],
                                               "me" if mine else "other")
            else:
                t.insert("end", f" {LineClient.display_text(m)} \n",
                         "me" if mine else "other")
        t.configure(state="disabled")
        t.see("end")
        self.lookup_names(unknown)
        self._update_read_button()

    # ------------------------------------------------------------------ 既読を送る
    def latest_incoming_id(self, chat):
        """chat で相手から来たメッセージのうち、ID が最大のもの（int）。無ければ None。

        時刻順の最後ではなく ID の最大を使う。ほぼ同時に届いた複数のメッセージ（文字＋Flex など）は
        ID の大小が届いた順と逆になることがあり、サーバーは ID で未読を数えるため。
        """
        ids = [int(m["id"]) for m in self.messages.get(chat, {}).values()
               if m["from"] != self.client.mid and isinstance(m.get("id"), str)
               and m["id"].isdigit()]
        return max(ids, default=None)

    def _update_read_button(self):
        chat = self.current
        latest = self.latest_incoming_id(chat) if chat else None
        if latest is None:
            self.read_btn.configure(state="disabled")
            self.read_state.configure(text="")
        elif self.read_sent.get(chat, -1) >= latest:
            self.read_btn.configure(state="disabled")
            self.read_state.configure(text="既読送信済み")
        else:
            self.read_btn.configure(state="normal")
            self.read_state.configure(text="既読は未送信")

    def mark_read(self):
        """表示中のトークを、相手から来た最新のメッセージまで既読にする（相手に既読が付く）。"""
        chat = self.current
        latest = self.latest_incoming_id(chat) if chat else None
        if latest is None or self.read_sent.get(chat, -1) >= latest:
            return
        self.read_btn.configure(state="disabled")
        name = self.names.get(chat, chat[:8])

        def ok(_r):
            self.read_sent[chat] = max(self.read_sent.get(chat, -1), latest)
            self.log(f"既読を送りました: {name}")
            self._update_read_button()

        def err(_e):
            self._update_read_button()
        self.bg(lambda: self.client.send_read_receipt(chat, str(latest)), ok, err)

    def _render_flex(self, t, flex, mine):
        """Flex メッセージ: 代替テキスト → 文字と画像を出現順に縦に並べる。"""
        bubble = "me" if mine else "other"
        texts =[f"【{flex['alt']}】"] if flex.get("alt") else []

        def flush():
            if texts:
                t.insert("end", " " + "\n ".join(texts) + " \n", bubble)
                texts.clear()

        for kind, value in flex.get("items", []):
            if kind == "text":
                texts.append(value)
                continue
            img = self.flex_image(value)
            if img is None:
                texts.append("[画像]")        # 取得中・取得失敗
                continue
            flush()
            self._insert_image(t, img, mine,
                               lambda url=value: self.client.image_file(url))
        if not texts and not flex.get("items"):
            texts.append("[Flexメッセージ]")
        flush()

    def _render_rich(self, t, rich, mine):
        """リッチメッセージ: 代替テキスト → 画像 → リンク一覧（クリックでブラウザ）。"""
        bubble = "me" if mine else "other"
        alt = f"【{rich['alt']}】" if rich.get("alt") else "[リッチメッセージ]"
        t.insert("end", f" {alt} \n", bubble)
        for cands in rich.get("images", []):
            primary, fallbacks = cands[0], tuple(cands[1:])
            img = self.flex_image(primary, fallbacks)
            if img is None:
                t.insert("end", " [画像] \n", bubble)   # 取得中・取得失敗
            else:
                self._insert_image(t, img, mine,
                                   lambda u=primary: self.client.image_file(u))
        links = rich.get("links", [])
        for i, (label, url) in enumerate(links, 1):
            self._insert_link(t, label or f"リンク{i if len(links) > 1 else ''}",
                              url, bubble)

    def _insert_link(self, t, label, url, bubble, action=None, icon="🔗"):
        """クリックで既定ブラウザを開くリンク行（ラベル＋ホスト名）。

        action を渡すとブラウザの代わりにそれを呼ぶ（ラベルだけ表示）。
        """
        self._img_seq = getattr(self, "_img_seq", 0) + 1
        click_tag = f"lnk{self._img_seq}"
        if action is None:
            host = url.split("/")[2] if "://" in url else url
            label = f"{label}（{host}）"
            action = lambda: self.open_url(url)
        t.insert("end", f" {icon} ", bubble)
        t.insert("end", label, (bubble, "link", click_tag))
        t.insert("end", " \n", bubble)
        t.tag_bind(click_tag, "<Button-1>", lambda e: action())
        t.tag_bind(click_tag, "<Enter>", lambda e: t.configure(cursor="hand2"))
        t.tag_bind(click_tag, "<Leave>", lambda e: t.configure(cursor=""))

    def _render_album(self, t, album, mine):
        """アルバム通知: 「📷 アルバム「…」に写真N枚」→ 表紙 → 「アルバムを見る」。"""
        bubble = "me" if mine else "other"
        t.insert("end", f" {album_label(album)} \n", bubble)
        if not (album.get("chat") and album.get("album_id")):
            return                    # 取得に必要な値が無いものは文字だけ
        oid = album.get("cover_oid")
        if oid:
            sid = album.get("cover_sid", "a")
            img = self.album_image(album, oid, sid, self.px(FLEX_IMAGE_MAX_PX))
            if img is None:
                t.insert("end", " [画像] \n", bubble)       # 取得中・取得失敗
            else:
                url = LineClient.album_image_url(oid, sid)
                self._insert_image(t, img, mine,
                                   lambda u=url: self.client.image_file(u))
        self._insert_link(t, "アルバムを見る", None, bubble, icon="🖼",
                          action=lambda: self.open_album(album))

    def album_image(self, album, oid, sid, size):
        return self.remote_image(
            f"alb:{oid}:{size}",
            lambda: self.client.fetch_album_image(album["chat"], album["album_id"],
                                                  oid, size, sid))

    def open_album(self, album):
        key = (album["chat"], album["album_id"])
        win = self.album_windows.get(key)
        if win is not None and win.alive:
            win.top.deiconify()
            win.top.lift()
            win.top.focus_force()
            return
        self.album_windows[key] = AlbumWindow(self, album)

    def open_url(self, url):
        if not url.startswith(("https://", "http://")):
            self.log(f"開けない URL です: {url[:60]}")
            return
        webbrowser.open(url)
        self.log(f"ブラウザで開きました: {url.split('/')[2]}")

    def _insert_image(self, t, img, mine, file_fn, action=None):
        """画像を 1 行に置く（吹き出しの背景なし・左右寄せのみ）。

        クリックで原寸画像を関連付けアプリで開く。file_fn は原寸ファイルの
        Path（なければ None）を返す関数。
        """
        self._img_seq = getattr(self, "_img_seq", 0) + 1
        click_tag = f"img{self._img_seq}"
        start = t.index("end-1c")
        t.image_create("end", image=img)
        t.tag_add(click_tag, start, "end-1c")
        t.insert("end", "\n")
        t.tag_add("sticker_me" if mine else "sticker_other", start, "end-1c")
        t.tag_bind(click_tag, "<Button-1>",
                   lambda e: action() if action else self.open_image(file_fn()))
        t.tag_bind(click_tag, "<Enter>", lambda e: t.configure(cursor="hand2"))
        t.tag_bind(click_tag, "<Leave>", lambda e: t.configure(cursor=""))

    def open_image(self, path):
        """原寸画像を OS の関連付けアプリ（Windows ならフォト等）で開く。"""
        if path is None or not Path(path).exists():
            self.log("原寸画像のファイルが見つかりません")
            return
        try:
            if sys.platform == "win32":
                os.startfile(str(path))          # noqa: S606  関連付けアプリで開く
            else:
                subprocess.Popen(["xdg-open", str(path)])
            self.log(f"開きました: {Path(path).name}")
        except Exception as e:
            self.log(f"画像を開けません: {e}")

    # ------------------------------------------------------------------ 画像（スタンプ・Flex）
    def _insert_text_with_sticons(self, t, text, spans, bubble):
        """本文の "(よろしく)" 部分を LINE 絵文字の画像に差し替えて吹き出しに入れる。

        画像が未取得・取得失敗の絵文字は元の文字のまま表示する。
        """
        t.insert("end", " ", bubble)
        pos = 0
        for start, end, pid, sid in spans:
            if start > pos:
                t.insert("end", text[pos:start], bubble)
            img = self.sticon_image(pid, sid)
            if img is None:
                t.insert("end", text[start:end], bubble)
            else:
                idx = t.index("end-1c")
                t.image_create("end", image=img, align="center")
                t.tag_add(bubble, idx, "end-1c")   # 吹き出しの背景・寄せを画像にも
            pos = end
        t.insert("end", text[pos:] + " \n", bubble)

    def sticon_image(self, pid, sid):
        # 文字の行の高さに合わせる。文字サイズを変えると別のキーになり作り直される
        size = max(8, self.fonts["body"].metrics("linespace"))
        return self.remote_image(
            f"sti:{pid}:{sid}:{size}",
            lambda: self.client.fetch_sticon(pid, sid, size))

    def sticker_image(self, stkid):
        if not stkid:
            return None
        return self.remote_image(f"stk:{stkid}",
                                 lambda: self.client.fetch_sticker(stkid),
                                 subsample_to=self.px(STICKER_MAX_PX))

    def talk_image(self, image):
        """トークに送られた画像（暗号化されたものは復号して）を表示サイズに縮めて返す。"""
        size = self.px(FLEX_IMAGE_MAX_PX)
        return self.remote_image(
            f"timg:{LineClient.talk_image_url(image)}:{size}",
            lambda: self.client.fetch_talk_image(image, size))

    def _render_video(self, t, video, mine):
        """トークの動画: サムネイル（▶ 付き）と「動画を再生」。クリックで保存して OS の再生アプリで開く。"""
        bubble = "me" if mine else "other"
        play = lambda: self.play_talk_video(video)
        size = self.px(FLEX_IMAGE_MAX_PX)
        thumb = self.remote_image(
            f"tvid:{LineClient.talk_image_url(video, preview=True)}:{size}",
            lambda: _mark_video(self.client.fetch_talk_image(video, size, preview=True)))
        if thumb is not None:
            self._insert_image(t, thumb, mine, None, action=play)
        dur = video.get("duration_ms")
        label = "動画を再生" + (f"（{dur // 60000}:{dur // 1000 % 60:02d}）" if dur else "")
        self._insert_link(t, label, None, bubble, icon="🎬", action=play)

    def play_talk_video(self, video):
        mb = video.get("size")
        self.log("動画を取得中…" + (f"（{mb / 1048576:.1f} MB）" if mb else ""))
        self.bg(lambda: self.client.talk_video_file(video), self.open_image)

    def flex_image(self, url, fallbacks=()):
        limit = self.px(FLEX_IMAGE_MAX_PX)
        return self.remote_image(
            f"url:{url}", lambda: self.client.fetch_image(url, limit, fallbacks))

    def remote_image(self, key, fetch, subsample_to=None):
        """読み込み済みなら PhotoImage を返す。未取得なら裏で取得を始めて None。

        fetch はワーカースレッドで PNG/GIF のバイト列を返す関数。
        取得できたら再描画する。subsample_to を指定すると、標準 PhotoImage の
        整数分の 1 縮小でそのサイズ以内に収める。
        """
        img = self.images.get(key)
        if img is not None:
            return img
        if time.time() < self.image_failed.get(key, 0):
            return None            # 失敗直後は再試行しない（次の再描画で再挑戦）
        if key not in self.image_pending:
            self.image_pending.add(key)

            def ok(data):
                self.image_pending.discard(key)
                try:
                    img = tk.PhotoImage(data=data)   # Tk 8.6 は PNG を標準で読める
                except tk.TclError as e:
                    self.log(f"画像を読めません {key[:60]}: {e}")
                    self.image_failed[key] = float("inf")   # 画像が壊れている
                    return
                if subsample_to:
                    factor = max(1, -(-max(img.width(), img.height()) // subsample_to))
                    if factor > 1:
                        img = img.subsample(factor)
                self.images[key] = img
                self.render_messages()

            def err(_e):
                self.image_pending.discard(key)
                self.image_failed[key] = time.time() + 30   # 通信エラーは 30 秒後に再試行
            self.bg(fetch, ok, err)
        return None

    def lookup_names(self, mids):
        mids = {m for m in mids if m} - self.name_lookup_pending
        if not mids:
            return
        self.name_lookup_pending |= mids

        def ok(names):
            self.names.update(names)
            if names:
                self.render_messages()
        self.bg(lambda: self.client.get_contact_names(list(mids)), ok)

    # ------------------------------------------------------------------ 送信
    def _bind_tab_traversal(self, *widgets):
        """Text は標準で Tab をタブ文字として取り込むので、フォーカス移動に変える。"""
        def nxt(e):
            return self._focus_step(e.widget, +1) or "break"

        def prv(e):
            return self._focus_step(e.widget, -1) or "break"
        for w in widgets:
            w.bind("<Tab>", nxt)
            w.bind("<Shift-Tab>", prv)
            try:
                w.bind("<ISO_Left_Tab>", prv)     # X11 での Shift+Tab（Windows には無い）
            except tk.TclError:
                pass

    def _focus_step(self, w, d):
        """メイン画面では focus_order の順に Tab で移る（押せない・見えない部品は飛ばす）。

        それ以外（ログイン画面・アルバムのウィンドウ）は Tk 標準の順番に任せる。
        """
        if not isinstance(w, tk.Misc) or w.winfo_toplevel() is not self.root \
                or not self.main_frame.winfo_ismapped():
            if isinstance(w, tk.Text):        # Text は標準だとタブ文字を入れてしまう
                (w.tk_focusNext() if d > 0 else w.tk_focusPrev()).focus_set()
                return "break"
            return None                        # 標準の Tab 処理へ

        def usable(x):
            if not x.winfo_viewable():
                return False
            try:
                return not x.instate(["disabled"])       # ttk 部品
            except AttributeError:
                return True                              # tk 部品（Text は読み取り専用でも可）
        order = self.focus_order
        i = order.index(w) if w in order else -1 if d > 0 else len(order)
        for k in range(1, len(order) + 1):
            cand = order[(i + d * k) % len(order)]
            if usable(cand):
                cand.focus_set()
                break
        return "break"

    def send(self):
        if not self.current:
            return
        text = self.input.get("1.0", "end").rstrip("\n")
        if not text.strip():
            return
        to = self.current
        self.send_btn.configure(state="disabled")

        def ok(msg):
            self.send_btn.configure(state="normal")
            self.input.delete("1.0", "end")
            self.input.focus_set()        # 続けて入力できるよう入力欄へ戻す
            self.add_message(msg)
            self.bump_chat(to)
            self.log(f"送信しました → {self.names.get(to, to)}")

        def err(e):
            self.send_btn.configure(state="normal")
            messagebox.showerror("送信失敗", str(e))
        self.bg(lambda: self.client.send_text(to, text), ok, err)

    # ------------------------------------------------------------------ 受信
    def start_polling(self):
        if self.polling:
            return
        self.polling = True
        self.poll_gen = getattr(self, "poll_gen", 0) + 1
        threading.Thread(target=self._poll_loop, args=(self.poll_gen,),
                         daemon=True).start()

    def _poll_loop(self, gen):
        c = self.client
        alive = lambda: self.polling and self.poll_gen == gen  # noqa: E731
        while alive():
            try:
                c.seed_revision()
                break
            except Exception as e:
                self.log(f"revision 取得失敗: {e}")
                time.sleep(15)
        fails = 0
        while alive():
            try:
                ops = c.sync()
                fails = 0
                self.ui(self.poll_label.configure,
                        {"text": f"受信確認 {datetime.now():%H:%M:%S}"})
                for op in ops:
                    if op.get(3) in (OP_SEND_MESSAGE, OP_RECEIVE_MESSAGE) \
                            and isinstance(op.get(20), dict):
                        msg = c.parse_message(op[20])
                        self.ui(self.on_incoming, msg)
                    elif op.get(3) == OP_NOTIFIED_READ_MESSAGE:
                        self.ui(self.on_read_op, op)
            except LineError as e:
                if e.session_dead and not c.refresh_access_token():
                    self.log("セッションが切れました。再ログインしてください")
                    self.polling = False
                    self.ui(self.start_qr_login)
                    return
                fails += 1
                self.log(f"受信エラー: {e}")
            except (TransportError, Exception) as e:
                fails += 1
                self.log(f"受信エラー: {type(e).__name__}: {e}")
            time.sleep(POLL_INTERVAL if fails == 0 else min(60, POLL_INTERVAL * 2 ** fails))

    def on_incoming(self, msg):
        chat, new = self.add_message(msg)
        if not new:
            return
        if msg["from"] != self.client.mid:
            sender = self.names.get(msg["from"], msg["from"][:8])
            self.log(f"受信: {self.names.get(chat, chat[:8])} / {sender}: "
                     f"{LineClient.display_text(msg)[:40]}")
            if chat != self.current:
                self.unread.add(chat)
            if msg["from"] not in self.names:
                self.lookup_names({msg["from"]})
        if chat not in self.names:
            self.lookup_names({chat})
        self.bump_chat(chat)

    # ------------------------------------------------------------------ 終了
    def logout(self):
        if not messagebox.askyesno("ログアウト", "このPCのトークンを削除してログイン画面に戻りますか？"):
            return
        self.polling = False
        self.client.logout_local()
        self.log("ログアウトしました（このPCのトークンを削除）")
        self.messages.clear()
        self.loaded.clear()
        self.current = None
        self.start_qr_login()

    def on_close(self):
        self.polling = False
        self.root.destroy()


def enable_dpi_awareness():
    """Windows で高 DPI に対応させる（しないと OS が拡大して文字が滲む）。

    Tk 8.6 はモニター間の DPI 変化を扱えないので、システム DPI 対応 (1) にする。
    """
    if sys.platform != "win32":
        return
    import ctypes
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)   # Windows 8.1+
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()     # Vista+
        except Exception:
            pass


def system_dpi(root):
    if sys.platform == "win32":
        import ctypes
        try:
            return ctypes.windll.user32.GetDpiForSystem()  # Windows 10+
        except Exception:
            pass
    return root.winfo_fpixels("1i")


_IME = None


def set_ime_font(widget, font):
    """IME の変換中の文字のフォントを font に合わせる（Windows のみ）。

    Tk 8.6 は変換中のフォントを設定しないため、文字を大きくしても変換中だけ
    OS 既定の小さい文字になる。Windows でフォーカスを持つウィンドウの IME に直接指定する。
    成功したら True。
    """
    if sys.platform != "win32":
        return False
    import ctypes
    imm, user32, LOGFONTW = _ime_api()
    hwnd = _ime_hwnd(widget)
    if not hwnd:
        return False
    himc = imm.ImmGetContext(hwnd)
    if not himc:
        return False                              # IME が無効にされている部品
    try:
        a = font.actual()
        size = a["size"]
        px = abs(size) if size < 0 else round(widget.winfo_fpixels(f"{size}p"))
        lf = LOGFONTW()
        lf.lfHeight = -max(1, px)                 # 負の値 = 文字の高さ（ピクセル）
        lf.lfWeight = 700 if a.get("weight") == "bold" else 400
        lf.lfCharSet = 128                        # SHIFTJIS_CHARSET
        lf.lfFaceName = str(a["family"])[:31]
        return bool(imm.ImmSetCompositionFontW(himc, ctypes.byref(lf)))
    finally:
        imm.ImmReleaseContext(hwnd, himc)


def set_ime_enabled(widget, on):
    """文字を打たない部品にフォーカスがあるときは IME を止める（Windows のみ。ブラウザと同じ動き）。

    Tk はウィンドウ全体で 1 つの IME を使うので、ボタンにフォーカスがあっても IME がオンのままになり、
    スペースキーが全角スペースの入力として IME に取られてボタンが押せない。
    止めるときは IME の割り当てを外すだけで、オン/オフの状態は既定のコンテキストに残る。
    """
    if sys.platform != "win32":
        return False
    imm, _user32, _ = _ime_api()
    hwnd = _ime_hwnd(widget)
    if not hwnd:
        return False
    IACE_DEFAULT = 0x10
    return bool(imm.ImmAssociateContextEx(hwnd, None, IACE_DEFAULT if on else 0))


def _ime_hwnd(widget):
    """IME の対象になる、Windows 上でフォーカスを持つウィンドウ。"""
    _imm, user32, _ = _ime_api()
    hwnd = user32.GetFocus()
    if not hwnd:                                  # まだ OS のフォーカスが来ていないとき
        try:
            hwnd = int(widget.winfo_toplevel().wm_frame(), 16)
        except (tk.TclError, ValueError):
            return None
    return hwnd


def _ime_api():
    global _IME
    import ctypes
    from ctypes import wintypes
    if _IME is None:
        class LOGFONTW(ctypes.Structure):
            _fields_ = [("lfHeight", wintypes.LONG), ("lfWidth", wintypes.LONG),
                        ("lfEscapement", wintypes.LONG), ("lfOrientation", wintypes.LONG),
                        ("lfWeight", wintypes.LONG), ("lfItalic", wintypes.BYTE),
                        ("lfUnderline", wintypes.BYTE), ("lfStrikeOut", wintypes.BYTE),
                        ("lfCharSet", wintypes.BYTE), ("lfOutPrecision", wintypes.BYTE),
                        ("lfClipPrecision", wintypes.BYTE), ("lfQuality", wintypes.BYTE),
                        ("lfPitchAndFamily", wintypes.BYTE), ("lfFaceName", wintypes.WCHAR * 32)]
        imm, user32 = ctypes.windll.imm32, ctypes.windll.user32
        user32.GetFocus.restype = wintypes.HWND
        imm.ImmGetContext.argtypes = [wintypes.HWND]
        imm.ImmGetContext.restype = wintypes.HANDLE
        imm.ImmSetCompositionFontW.argtypes = [wintypes.HANDLE, ctypes.POINTER(LOGFONTW)]
        imm.ImmSetCompositionFontW.restype = wintypes.BOOL
        imm.ImmReleaseContext.argtypes = [wintypes.HWND, wintypes.HANDLE]
        imm.ImmAssociateContextEx.argtypes = [wintypes.HWND, wintypes.HANDLE, wintypes.DWORD]
        imm.ImmAssociateContextEx.restype = wintypes.BOOL
        _IME = (imm, user32, LOGFONTW)
    return _IME


class AlbumWindow:
    """アルバムの写真をサムネイルで並べる別ウィンドウ。

    一覧は 1 ページ（100 件）ずつ取得し、サムネイルは ALBUM_WORKERS 本のスレッドで
    順に取得する。サムネイルのクリックで原寸（m1200）を関連付けアプリで開く。
    """

    def __init__(self, app, album):
        self.app, self.album = app, album
        self.alive = True
        self.cursor = ""
        self.count = 0
        self.failed = 0
        self.imgs = []              # PhotoImage の参照（持たないと消える）
        self.size = app.px(ALBUM_THUMB_PX)
        self.q = queue.Queue()
        for _ in range(ALBUM_WORKERS):
            threading.Thread(target=self._worker, daemon=True).start()

        top = self.top = tk.Toplevel(app.root)
        top.title(album_label(album).replace("📷 ", ""))
        top.geometry(f"{app.px(820)}x{app.px(640)}")
        self.status = ttk.Label(top, text="読み込み中…", font=app.fonts["small"])
        self.status.pack(side="top", anchor="w", padx=app.px(8), pady=(app.px(6), 0))
        bar = ttk.Frame(top)
        bar.pack(side="bottom", fill="x", padx=app.px(8), pady=app.px(6))
        self.more_btn = tk.Button(bar, text="さらに読み込む", font=app.fonts["body"],
                                  command=self.load_more, state="disabled",
                                  **app._focus_hl())
        self.more_btn.pack(side="left")
        tk.Button(bar, text="閉じる (Esc)", font=app.fonts["body"], command=self.close,
                  **app._focus_hl()).pack(side="right")
        body = ttk.Frame(top)
        body.pack(side="top", fill="both", expand=True, padx=app.px(8), pady=app.px(6))
        self.text = tk.Text(body, wrap="char", state="disabled", cursor="arrow",
                            bg="#ffffff", takefocus=0, borderwidth=0)
        sb = ttk.Scrollbar(body, command=self.text.yview)
        self.text.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        self.text.pack(side="left", fill="both", expand=True)
        top.bind("<Escape>", lambda e: self.close())
        top.protocol("WM_DELETE_WINDOW", self.close)
        top.focus_force()
        self.load_more()

    # -- 一覧 --------------------------------------------------------------
    def load_more(self):
        if self.cursor is None:
            return
        self.more_btn.configure(state="disabled")
        a, cursor = self.album, self.cursor
        self.app.bg(lambda: self.app.client.album_photos(a["chat"], a["album_id"], cursor),
                    self._on_page, self._on_page_err)

    def _on_page(self, result):
        if not self.alive:
            return
        photos, self.cursor = result
        for ph in photos:
            self._add_placeholder(ph)
        self.count += len(photos)
        more = self.cursor is not None
        self._update_status()
        self.more_btn.configure(state="normal" if more else "disabled")
        self.app.log(f"アルバム: {len(photos)} 枚の一覧を取得（計 {self.count} 枚"
                     f"{'、続きあり' if more else ''}）")

    def _on_page_err(self, _e):
        if not self.alive:
            return
        self.status.configure(text="一覧を取得できませんでした（イベントログを参照）")
        self.more_btn.configure(state="normal")

    def _update_status(self):
        more = "（「さらに読み込む」で続きを表示）" if self.cursor is not None else ""
        fail = f"・取得失敗 {self.failed} 枚" if self.failed else ""
        self.status.configure(text=f"{self.count} 枚{fail}{more}  "
                                   "クリックで原寸を開きます（動画は再生）")

    # -- サムネイル --------------------------------------------------------
    def _add_placeholder(self, ph):
        t, app = self.text, self.app
        blank = tk.PhotoImage(width=self.size, height=self.size)
        blank.put("#e4e4e4", to=(0, 0, self.size, self.size))
        self.imgs.append(blank)
        t.configure(state="normal")
        name = t.image_create("end", image=blank, padx=app.px(3), pady=app.px(3))
        t.configure(state="disabled")
        tag = f"ph_{name}"
        t.tag_add(tag, name)
        if ph["video"]:
            t.tag_bind(tag, "<Button-1>", lambda e, p=ph: self.open_video(p))
        else:
            url = LineClient.album_image_url(ph["oid"], ph["sid"])
            t.tag_bind(tag, "<Button-1>",
                       lambda e, u=url: app.open_image(app.client.image_file(u)))
        t.tag_bind(tag, "<Enter>", lambda e: t.configure(cursor="hand2"))
        t.tag_bind(tag, "<Leave>", lambda e: t.configure(cursor="arrow"))
        self.q.put((name, ph))

    def _worker(self):
        a = self.album
        while True:
            item = self.q.get()
            if item is None or not self.alive:
                return
            name, ph = item
            try:
                data = self.app.client.fetch_album_image(a["chat"], a["album_id"],
                                                         ph["oid"], self.size, ph["sid"])
                if ph.get("video"):
                    data = _mark_video(data)
            except Exception as e:
                self.app.log(f"アルバムの画像を取得できません: {type(e).__name__}")
                self.app.ui(self._on_thumb_err)
                continue
            self.app.ui(self._set_thumb, name, data)

    def open_video(self, ph):
        """動画は mp4 を取ってきて関連付けアプリで再生する（初回は取得に時間がかかる）。"""
        a, app = self.album, self.app
        app.log("アルバムの動画を取得しています…")
        app.bg(lambda: app.client.album_video_file(a["chat"], a["album_id"], ph["oid"]),
               app.open_image)

    def _set_thumb(self, name, data):
        if not self.alive:
            return
        try:
            img = tk.PhotoImage(data=data)
            self.text.image_configure(name, image=img)
            self.imgs.append(img)
        except tk.TclError as e:
            self.app.log(f"アルバムの画像を表示できません: {e}")

    def _on_thumb_err(self):
        if self.alive:
            self.failed += 1
            self._update_status()

    def close(self):
        if not self.alive:
            return
        self.alive = False
        for _ in range(ALBUM_WORKERS):
            self.q.put(None)
        self.app.album_windows.pop((self.album["chat"], self.album["album_id"]), None)
        self.top.destroy()


def _mark_video(png):
    """動画のサムネイルに ▶ を描き足す。"""
    import io
    from PIL import Image, ImageDraw
    with Image.open(io.BytesIO(png)) as im:
        im = im.convert("RGBA")
        w, h = im.size
        r = max(8, min(w, h) // 6)
        cx, cy = w // 2, h // 2
        d = ImageDraw.Draw(im)
        d.ellipse((cx - r, cy - r, cx + r, cy + r), fill=(0, 0, 0, 140))
        d.polygon([(cx - r // 3, cy - r // 2), (cx - r // 3, cy + r // 2),
                   (cx + r // 2, cy)], fill=(255, 255, 255, 230))
        out = io.BytesIO()
        im.save(out, "PNG")
    return out.getvalue()


def main():
    enable_dpi_awareness()
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
