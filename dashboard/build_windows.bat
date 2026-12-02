@echo off
setlocal
cd /d "%~dp0"
if not exist build-venv (
  python -m venv build-venv
)
call build-venv\Scripts\activate
python -m pip install --upgrade pip
pip install -r requirements.txt -r requirements-build.txt
if errorlevel 1 goto :fail

pyinstaller --noconfirm --clean --windowed --name AparatDownloader ^
  --add-data "static;static" ^
  --collect-all yt_dlp --collect-all playwright --collect-all webview ^
  --hidden-import app --hidden-import aparat_core ^
  launcher.py
if errorlevel 1 goto :fail

powershell -NoProfile -Command "Compress-Archive -Force -Path 'dist\AparatDownloader' -DestinationPath 'AparatDownloader-windows.zip'"
echo.
echo Done:  dist\AparatDownloader\AparatDownloader.exe
echo Zip:   AparatDownloader-windows.zip
pause
exit /b 0

:fail
echo.
echo Build failed - see the messages above.
pause
exit /b 1
