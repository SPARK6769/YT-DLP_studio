# YT-DLP Studio

A small Windows desktop GUI for inspecting and downloading media with `yt-dlp`.

## First run

1. Start `YT-DLP-Studio.exe` from the extracted folder , or run `python yt_dlp_gui.py` (for source code user).
2. Click **Check / Download Tools**.
3. Allow the app to download `yt-dlp` and `ffmpeg` when prompted.

The tools are stored in the configured Tools Directory. Choose **Update yt-dlp** later to update it.

## Core features

- Paste or enter a video URL and inspect available formats.
- Select separate video and audio streams, or download the best available video.
- Download to a custom folder with 1-16 parallel connections.
- Cut a downloaded video to a `From`/`To` time range with FFmpeg.
- Download manual or automatic captions, and MHTML storyboards.
- Live download progress for streams, merging, conversion, and other processing.
- Saves download folder, tools folder, connection count, window size, and UI state in `yt_dlp_gui_config.json`.

## Run from source

Requires Python 3 and Internet access:

```powershell
python -m pip install --upgrade yt-dlp
python yt_dlp_gui.py
```

## Build a portable Windows version

Run `build_portable.bat`. It installs PyInstaller and yt-dlp, then creates:

```text
dist/YT-DLP-Studio/YT-DLP-Studio.exe
```
