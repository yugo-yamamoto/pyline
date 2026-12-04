@echo off
rem PyLine のショートカットを Windows のデスクトップに作る（Windows 専用。PyLine 本体は変更しない）
rem 使い方: このファイルをダブルクリック（\\wsl.localhost\... 上に置いたままで可）
setlocal

set "PYL_DIR=%~dp0"
set "PYL_SCRIPT=%PYL_DIR%pyline.py"
set "PYL_ICON_SRC=%PYL_DIR%pyline.ico"
if not exist "%PYL_SCRIPT%" (
  echo [エラー] pyline.py が見つかりません: %PYL_SCRIPT%
  goto :end
)
if not exist "%PYL_ICON_SRC%" (
  echo [エラー] pyline.ico が見つかりません: %PYL_ICON_SRC%
  goto :end
)

rem uvw.exe（コンソールを出さずに起動する uv）を探す
set "PYL_UVW="
for /f "delims=" %%i in ('where uvw.exe 2^>nul') do if not defined PYL_UVW set "PYL_UVW=%%i"
if not defined PYL_UVW if exist "%USERPROFILE%\.local\bin\uvw.exe" set "PYL_UVW=%USERPROFILE%\.local\bin\uvw.exe"
if not defined PYL_UVW (
  echo [エラー] uvw.exe が見つかりません。先に uv をインストールしてください:
  echo   powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
  goto :end
)

rem アイコンはローカルにコピーして使う（WSL 上のパスのアイコンはショートカットに表示されないため）
set "PYL_ICON=%LOCALAPPDATA%\PyLine\pyline.ico"
if not exist "%LOCALAPPDATA%\PyLine" mkdir "%LOCALAPPDATA%\PyLine"
copy /y "%PYL_ICON_SRC%" "%PYL_ICON%" >nul
if errorlevel 1 (
  echo [エラー] アイコンをコピーできません: %PYL_ICON%
  goto :end
)

set "PYL_DESC=PyLine (LINE クライアント)"
rem 値は環境変数で渡す（引用符の入れ子を避ける）。デスクトップの場所は OneDrive にも対応
powershell.exe -NoProfile -ExecutionPolicy Bypass -Command ^
  "$ErrorActionPreference = 'Stop';" ^
  "$lnk = Join-Path ([Environment]::GetFolderPath('Desktop')) 'PyLine.lnk';" ^
  "$s = (New-Object -ComObject WScript.Shell).CreateShortcut($lnk);" ^
  "$s.TargetPath = $env:PYL_UVW;" ^
  "$s.Arguments = 'run ' + [char]34 + $env:PYL_SCRIPT + [char]34;" ^
  "$s.WorkingDirectory = $env:USERPROFILE;" ^
  "$s.IconLocation = $env:PYL_ICON + ',0';" ^
  "$s.Description = $env:PYL_DESC;" ^
  "$s.Save();" ^
  "Write-Output $lnk"
if errorlevel 1 (
  echo [エラー] ショートカットを作れませんでした
  goto :end
)
echo 上の場所に PyLine のショートカットを作りました（既にあった場合は作り直しました）。
echo   起動: %PYL_UVW% run "%PYL_SCRIPT%"

:end
if not defined PYL_NOPAUSE pause
endlocal
