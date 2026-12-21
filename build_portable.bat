@echo off
setlocal
cd /d "%~dp0"

py -3 -m pip install --upgrade pyinstaller yt-dlp
if errorlevel 1 exit /b 1

py -3 -m PyInstaller --noconfirm --clean --onedir --windowed --name "YT-DLP-Studio" yt_dlp_gui.py
if errorlevel 1 exit /b 1

if not exist "dist\YT-DLP-Studio\tools" mkdir "dist\YT-DLP-Studio\tools"
echo Build complete: dist\YT-DLP-Studio\YT-DLP-Studio.exe
pause
