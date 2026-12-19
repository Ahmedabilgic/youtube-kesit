@echo off
chcp 65001 >nul
setlocal EnableExtensions
cd /d "%~dp0"

echo ========================================================
echo   Kesit Studyosu - Windows Masaustu Uygulamasi
echo ========================================================
echo.

set NEED_REFRESH=0
set "PY_CMD="
python -c "import sys" >nul 2>&1 && set "PY_CMD=python"
if not defined PY_CMD py -3 -c "import sys" >nul 2>&1 && set "PY_CMD=py -3"
if not defined PY_CMD (
  echo [1/3] Python 3.12 kuruluyor...
  winget install -e --id Python.Python.3.12 --accept-package-agreements --accept-source-agreements
  set NEED_REFRESH=1
)

yt-dlp --version >nul 2>&1
if errorlevel 1 (
  echo [2/3] yt-dlp kuruluyor...
  winget install -e --id yt-dlp.yt-dlp --accept-package-agreements --accept-source-agreements
  set NEED_REFRESH=1
)

ffmpeg -version >nul 2>&1
if errorlevel 1 (
  echo [3/3] FFmpeg kuruluyor...
  winget install -e --id Gyan.FFmpeg --accept-package-agreements --accept-source-agreements
  set NEED_REFRESH=1
)

if "%NEED_REFRESH%"=="1" (
  echo.
  echo [BILGI] Kurulum tamamlandi, ortam degiskenleri yenileniyor...
  for /f "usebackq tokens=*" %%P in (`powershell -NoProfile -Command "[Environment]::GetEnvironmentVariable('Path','Machine')+';'+[Environment]::GetEnvironmentVariable('Path','User')"`) do set "PATH=%%P"
)

set "PY_CMD="
python -c "import sys" >nul 2>&1 && set "PY_CMD=python"
if not defined PY_CMD py -3 -c "import sys" >nul 2>&1 && set "PY_CMD=py -3"
if defined PY_CMD (
  %PY_CMD% KesitStudio.py
  pause
  exit /b 0
)

echo.
echo [BILGI] Python yeni kuruldugu icin bu pencereyi kapatip Baslat.bat'a bir kez daha cift tikla.
pause
exit /b 1
