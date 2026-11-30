#!/usr/bin/env bash
# WSL から Windows 側の uv で PyLine を起動する。
# （uv が入れる Linux 版 Python の Tk は Xft 非対応で、日本語が表示できないため）
cd "$(dirname "$0")"
WIN_PATH=$(wslpath -w "$PWD/pyline.py")
cd /mnt/c && exec powershell.exe -NoProfile -Command \
  "\$env:PYTHONIOENCODING='utf-8'; uv run '$WIN_PATH'"
