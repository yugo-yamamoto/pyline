# PyLine

Python + tkinter で作った最小の LINE クライアント（テキストのみ）。
[taka-4602/LINE-Windows-Android-App](https://github.com/taka-4602/LINE-Windows-Android-App) の
プロトコル調査結果（DESKTOPWIN 副端末としてログイン）を参考にしています。

**非公式クライアントです。LINE の利用規約上の扱いも含め自己責任で使ってください。**
ポーリング間隔を短くしすぎるとアカウント制限のリスクがあります（既定 5 秒）。

## 起動

```bash
./run.sh            # WSL から（Windows 側の uv で起動。日本語表示のため推奨）
uv run pyline.py    # Windows のターミナルから直接
```

WSL 内の uv で起動した Python の Tk は Xft 非対応で、日本語が `\uXXXX` と表示されてしまいます。

## できること
- QR ログイン（初回は PIN 入力、2 回目以降は証明書で PIN なし）
- 友だち・グループ一覧、直近 50 件の履歴表示
- テキスト送受信（レターシーリング = E2EE v2 / グループ E2EE 対応）
- 受信は `sync` を 5 秒ごとにポーリング
- 画面下部のイベントログ（「ログをコピー」で AI に渡せる）
- 文字サイズの変更: `Ctrl` + `+`（JIS 配列は `Ctrl` + `;` でも可）で拡大、`Ctrl` + `-` で縮小、
  `Ctrl` + `0` で元に戻す。`Ctrl` + マウスホイール、画面右上の `A−` / `A＋` でも変更でき、
  サイズは `~/.pyline/settings.json` に保存されて次回も使われる

スタンプは静止画で表示します（tkinter 標準の `PhotoImage`。動くスタンプも最初の 1 コマ）。
画像は `stickershop.line-scdn.net` から取得し、`~/.pyline/stickers/` にキャッシュします。
Flex メッセージは、代替テキスト（`ALT_TEXT`）の下に、中の文字・ボタン名・画像を出現順に縦に並べて表示します
（レイアウト・色は再現しません）。画像は https のみ、5MB まで、1 メッセージ 6 枚までで、
Pillow で PNG に変換・縮小して表示し、`~/.pyline/images/` にキャッシュします。
LINE 絵文字は、本文の `(よろしく)` のような部分を絵文字の画像（文字の高さに合わせて縮小）に差し替えて表示します。
画像が取れないときや位置が合わないときは文字のまま出します。`~/.pyline/sticons/` にキャッシュします。
リッチメッセージ（type=17）は、代替テキスト・画像・リンク一覧を表示し、リンクはクリックで既定のブラウザで開きます。
スタンプ・Flex の画像はクリックすると、原寸の画像を OS の関連付けアプリ（Windows ならフォト等）で開きます。
画像・動画などその他は `[画像]` のようなラベル表示のみです。

## ファイル
| ファイル | 内容 |
|---|---|
| `pyline.py` | tkinter GUI（エントリポイント） |
| `line_api.py` | ログイン / 送受信 / E2EE / ポーリング |
| `thrift_compact.py` | Thrift TCompact のエンコード・デコード |

セッション（アクセストークン・証明書・E2EE 秘密鍵）は `~/.pyline/session.json`
（Windows で起動した場合は `C:\Users\<ユーザー名>\.pyline\session.json`）に保存されます。
秘密鍵を含むので共有しないでください。
