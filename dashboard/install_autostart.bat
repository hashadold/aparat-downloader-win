@echo off
cd /d "%~dp0"
if not exist "venv\Scripts\pythonw.exe" (
  echo Run start.bat once first so the virtual environment gets created.
  pause
  exit /b 1
)
set "LINK=%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\AparatDashboard.lnk"
powershell -NoProfile -Command "$s=(New-Object -ComObject WScript.Shell).CreateShortcut('%LINK%'); $s.TargetPath='%~dp0venv\Scripts\pythonw.exe'; $s.Arguments='app.py --no-browser'; $s.WorkingDirectory='%~dp0'; $s.WindowStyle=7; $s.Save()"
echo Done. The dashboard will start with Windows (no window).
echo Open it any time at http://127.0.0.1:8765  (bookmark this address).
pause
