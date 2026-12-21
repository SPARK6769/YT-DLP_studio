import collections
import json
import os
import queue
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import tkinter as tk
import urllib.request
import zipfile
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

try:
    import yt_dlp
except ImportError:
    yt_dlp = None


APP_TITLE = "YT-DLP Format Picker"
BASE_DIR = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "yt_dlp_gui_config.json"

# Dark modern palette
BG = "#090f1a"
PANEL = "#101a2d"
CARD = "#152238"
CARD_ALT = "#1a2b46"
TEXT = "#eef4fc"
MUTED = "#94a3b8"
ACCENT = "#38bdf8"
ACCENT_HOVER = "#0ea5e9"
SUCCESS = "#22c55e"
WARN = "#f59e0b"
BORDER = "#243652"
SELECT = "#154c79"
ERR = "#f87171"
GREEN = "#34d399"
MUTED_DIM = "#6b7c93"
FIELD = "#0c1524"

UI_SCALE = 1.0  # set from the real display DPI once the window exists


def S(pixels):
    """Scale a 96-dpi pixel size to the current display (keeps the UI the same size on hi-dpi screens)."""
    return max(1, int(round(pixels * UI_SCALE)))


def enable_dpi_awareness():
    """Windows: opt in to real DPI so text is rendered sharp instead of being bitmap-stretched."""
    if sys.platform != "win32":
        return
    try:
        import ctypes

        try:
            # Per-monitor v2 (Windows 10 1703+)
            ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
            return
        except Exception:
            pass
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)  # per-monitor
            return
        except Exception:
            pass
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


def apply_dark_titlebar(root):
    """Windows 10/11: dark title bar that matches the app (silently ignored elsewhere)."""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        from ctypes import wintypes

        root.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(root.winfo_id()) or root.winfo_id()
        dwm = ctypes.windll.dwmapi

        def set_attr(attribute, value):
            data = ctypes.c_int(value)
            return dwm.DwmSetWindowAttribute(
                wintypes.HWND(hwnd), ctypes.c_uint(attribute), ctypes.byref(data), ctypes.sizeof(data)
            )

        def colorref(hex_color):
            r, g, b = (int(hex_color[i : i + 2], 16) for i in (1, 3, 5))
            return r | (g << 8) | (b << 16)

        if set_attr(20, 1) != 0:  # DWMWA_USE_IMMERSIVE_DARK_MODE
            set_attr(19, 1)  # same flag on pre-20H1 builds
        set_attr(35, colorref(BG))  # DWMWA_CAPTION_COLOR (Windows 11)
        set_attr(36, colorref(TEXT))  # DWMWA_TEXT_COLOR (Windows 11)
    except Exception:
        pass

# Re-encode used for clips (same as: --ppa "ffmpeg:-c:v libx264 -crf 18 -preset veryfast -c:a aac -b:a 192k")
CLIP_REENCODE_ARGS = ["-c:v", "libx264", "-crf", "18", "-preset", "veryfast", "-c:a", "aac", "-b:a", "192k"]
INF = float("inf")

DEFAULT_CONNECTIONS = 8
MAX_CONNECTIONS = 16

PP_LABELS = {
    "FFmpegMerger": "Merging video + audio with ffmpeg",
    "Merger": "Merging video + audio with ffmpeg",
    "MoveFiles": "Moving file into place",
    "FFmpegVideoRemuxer": "Remuxing container",
    "FFmpegVideoConvertor": "Converting video",
    "FFmpegCopyStream": "Finalizing file",
    "FFmpegFixupM3u8": "Fixing stream (m3u8)",
    "FFmpegFixupM4a": "Fixing audio container",
    "FFmpegFixupStretched": "Fixing aspect ratio",
    "FFmpegFixupTimestamp": "Fixing timestamps",
    "FFmpegFixupDuration": "Fixing duration",
}


class _SilentLogger:
    """Keeps yt-dlp from writing to stdout/stderr (there may be no console at all)."""

    def debug(self, msg):
        pass

    def info(self, msg):
        pass

    def warning(self, msg):
        pass

    def error(self, msg):
        pass


def hide_console_window():
    """Windows only: get rid of the black console window when this process opened it itself
    (double-clicking the .py / a console build). A console you opened yourself (cmd, PowerShell,
    an IDE terminal) is left alone.

    Returns True if the app was relaunched without a console (the caller should exit)."""
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.windll.kernel32
        user32 = ctypes.windll.user32
        kernel32.GetConsoleWindow.restype = wintypes.HWND
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD),
        ]
        user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]

        hwnd = kernel32.GetConsoleWindow()
        if not hwnd:
            return False  # already no console (pythonw / .pyw / --noconsole build)

        pids = (wintypes.DWORD * 16)()
        count = kernel32.GetConsoleProcessList(pids, 16)
        if count == 0 or count > 16:
            return False

        # Only act if every process on this console is ours (python / py launcher / this exe).
        allowed = {"python.exe", "pythonw.exe", "py.exe", "pyw.exe", Path(sys.executable).name.lower()}
        for pid in pids[:count]:
            if pid == os.getpid():
                continue
            handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
            if not handle:
                return False
            try:
                buf = ctypes.create_unicode_buffer(1024)
                size = wintypes.DWORD(1024)
                if not kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                    return False
                name = os.path.basename(buf.value).lower()
            finally:
                kernel32.CloseHandle(handle)
            if name not in allowed:
                return False  # started from a shell the user opened: don't hide it

        if not getattr(sys, "frozen", False):
            pythonw = Path(sys.executable).with_name("pythonw.exe")
            if pythonw.is_file():
                # Relaunch without a console (also works under Windows Terminal), then let this one exit.
                subprocess.Popen(
                    [str(pythonw), os.path.abspath(__file__), *sys.argv[1:]],
                    creationflags=0x00000008 | 0x00000200,  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
                    close_fds=True,
                )
                return True
        user32.ShowWindow(hwnd, 0)  # SW_HIDE
    except Exception:
        pass
    return False


def format_clock(seconds):
    """Seconds -> 'MM:SS' or 'H:MM:SS'."""
    try:
        seconds = int(max(0, float(seconds)))
    except (TypeError, ValueError):
        return "—"
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes:02d}:{secs:02d}"


def parse_progress_number(text):
    try:
        return float(text)
    except (TypeError, ValueError):
        return None


def stream_kind(vcodec, acodec):
    has_video = vcodec not in (None, "", "none", "NA")
    has_audio = acodec not in (None, "", "none", "NA")
    if has_video and has_audio:
        return "Video+Audio"
    if has_video:
        return "Video"
    if has_audio:
        return "Audio"
    return "File"


class ClipError(ValueError):
    """Invalid clip range. `field` is 'from' or 'to'; `short` is a compact label for the UI."""

    def __init__(self, message, field, short):
        super().__init__(message)
        self.field = field
        self.short = short


def parse_timestamp(text):
    """'SS', 'MM:SS' or 'HH:MM:SS' (seconds may have decimals) -> float seconds."""
    parts = (text or "").strip().split(":")
    if not 1 <= len(parts) <= 3:
        raise ValueError("bad timestamp")
    total = 0.0
    for index, part in enumerate(parts):
        part = part.strip()
        if not re.fullmatch(r"\d+(\.\d+)?", part):
            raise ValueError("bad timestamp")
        value = float(part)
        if index > 0 and value >= 60:
            raise ValueError("bad timestamp")
        total = total * 60 + value
    return total


def format_timestamp(seconds):
    """float seconds -> 'HH:MM:SS' (adds '.mmm' only when there is a fractional part)."""
    seconds = round(max(0.0, float(seconds)), 3)
    whole = int(seconds)
    frac = seconds - whole
    hours, rest = divmod(whole, 3600)
    minutes, secs = divmod(rest, 60)
    text = f"{hours:02d}:{minutes:02d}:{secs:02d}"
    if frac >= 0.001:
        text += f"{frac:.3f}"[1:]
    return text


def clip_tag(start, end):
    def compact(value):
        value = int(value)
        return f"{value // 3600:02d}{value % 3600 // 60:02d}{value % 60:02d}"

    return f"{compact(start)}-{'end' if end == INF else compact(end)}"


def clip_label(clip):
    start, end = clip
    return f"{format_timestamp(start)} → {'end' if end == INF else format_timestamp(end)}"


def human_size(value):
    if value in (None, ""):
        return "—"
    try:
        size = float(value)
    except (TypeError, ValueError):
        return "—"
    if size <= 0:
        return "—"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.1f} {unit}"
        size /= 1024
    return "—"


def bitrate_text(fmt):
    value = fmt.get("abr") or fmt.get("tbr")
    try:
        return f"{float(value):.0f} kbps" if value else "—"
    except (TypeError, ValueError):
        return "—"


def video_quality(fmt):
    height = fmt.get("height")
    if not height:
        resolution = fmt.get("resolution") or ""
        if "x" in str(resolution):
            try:
                height = int(str(resolution).split("x")[-1])
            except ValueError:
                height = None
    if not height:
        return "Video"
    fps = fmt.get("fps")
    if fps:
        try:
            fps_value = int(round(float(fps)))
            return f"{int(height)}p{fps_value}"
        except (TypeError, ValueError):
            pass
    return f"{int(height)}p"


def format_extension(fmt):
    return (fmt.get("ext") or "?").lower()


def short_codec(codec_str):
    if not codec_str or codec_str == "none":
        return "none"
    return str(codec_str).split(".")[0]


def fetch_json(url):
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "yt-dlp-gui/1.0", "Accept": "application/vnd.github+json"},
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def download_file(url, dest_path, progress_cb=None):
    req = urllib.request.Request(url, headers={"User-Agent": "yt-dlp-gui/1.0"})
    with urllib.request.urlopen(req, timeout=120) as resp, open(dest_path, "wb") as out:
        total = resp.headers.get("Content-Length")
        total_bytes = int(total) if total and total.isdigit() else None
        downloaded = 0
        chunk_size = 65536
        while True:
            chunk = resp.read(chunk_size)
            if not chunk:
                break
            out.write(chunk)
            downloaded += len(chunk)
            if progress_cb:
                progress_cb(downloaded, total_bytes)


def resolve_yt_dlp_binary(tools_dir):
    exe_name = "yt-dlp.exe" if sys.platform == "win32" else "yt-dlp"
    local_bin = Path(tools_dir) / exe_name
    if local_bin.is_file():
        return str(local_bin), f"Local ({local_bin})"
    path_bin = shutil.which("yt-dlp")
    if path_bin:
        return path_bin, f"PATH ({path_bin})"
    if yt_dlp is not None:
        return None, "Python module (yt_dlp)"
    return None, "Missing"


def resolve_ffmpeg_binary(tools_dir):
    exe_name = "ffmpeg.exe" if sys.platform == "win32" else "ffmpeg"
    local_bin = Path(tools_dir) / exe_name
    if local_bin.is_file():
        return str(local_bin), f"Local ({local_bin})"
    # Also check one subfolder deep (e.g. extracted ffmpeg archive folder)
    for child in Path(tools_dir).glob(f"**/{exe_name}"):
        if child.is_file():
            return str(child), f"Local ({child})"
    path_bin = shutil.which("ffmpeg")
    if path_bin:
        return path_bin, f"PATH ({path_bin})"
    return None, "Missing"


def install_yt_dlp_to_dir(tools_dir, status_cb=None, progress_cb=None):
    target_dir = Path(tools_dir)
    target_dir.mkdir(parents=True, exist_ok=True)

    if status_cb:
        status_cb("Fetching latest yt-dlp release info…")
    release = fetch_json("https://api.github.com/repos/yt-dlp/yt-dlp/releases/latest")
    assets = release.get("assets") or []

    if sys.platform == "win32":
        target_name = "yt-dlp.exe"
        asset = next((a for a in assets if a.get("name") == "yt-dlp.exe"), None)
    elif sys.platform == "darwin":
        target_name = "yt-dlp"
        asset = next((a for a in assets if a.get("name") == "yt-dlp_macos"), None)
    else:
        target_name = "yt-dlp"
        asset = next((a for a in assets if a.get("name") == "yt-dlp"), None)

    if not asset or not asset.get("browser_download_url"):
        raise RuntimeError("Could not find a compatible yt-dlp binary in the latest GitHub release.")

    dest_file = target_dir / target_name
    tmp_file = dest_file.with_suffix(dest_file.suffix + ".tmp")
    if status_cb:
        status_cb(f"Downloading {asset.get('name')}…")
    download_file(asset["browser_download_url"], tmp_file, progress_cb=progress_cb)
    os.replace(tmp_file, dest_file)

    if sys.platform != "win32":
        dest_file.chmod(dest_file.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    return str(dest_file)


def install_ffmpeg_to_dir(tools_dir, status_cb=None, progress_cb=None):
    target_dir = Path(tools_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    exe_name = "ffmpeg.exe" if sys.platform == "win32" else "ffmpeg"
    ffprobe_name = "ffprobe.exe" if sys.platform == "win32" else "ffprobe"

    if status_cb:
        status_cb("Resolving ffmpeg build URL…")

    if sys.platform == "win32":
        # BtbN static builds release on GitHub
        rel = fetch_json("https://api.github.com/repos/BtbN/FFmpeg-Builds/releases/latest")
        assets = rel.get("assets") or []
        asset = next(
            (a for a in assets if "win64-gpl-shared" not in a.get("name", "") and "win64-gpl.zip" in a.get("name", "")),
            None,
        ) or next(
            (a for a in assets if a.get("name", "").endswith("win64-gpl.zip")),
            None,
        )
        if not asset or not asset.get("browser_download_url"):
            raise RuntimeError("Could not locate a Windows ffmpeg zip build on GitHub.")
        archive_url = asset["browser_download_url"]
        archive_ext = ".zip"
    elif sys.platform == "darwin":
        # Evermeet builds for macOS
        archive_url = "https://evermeet.cx/ffmpeg/getrelease/ffmpeg/zip"
        archive_ext = ".zip"
    else:
        # John Van Sickle static builds for Linux x86_64
        archive_url = "https://johnvansickle.com/ffmpeg/releases/ffmpeg-release-amd64-static.tar.xz"
        archive_ext = ".tar.xz"

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_path = Path(tmpdir)
        archive_file = tmp_path / f"ffmpeg_pkg{archive_ext}"
        if status_cb:
            status_cb("Downloading ffmpeg archive…")
        download_file(archive_url, archive_file, progress_cb=progress_cb)

        extract_dir = tmp_path / "extracted"
        extract_dir.mkdir()
        if status_cb:
            status_cb("Extracting ffmpeg…")
        if archive_ext == ".zip":
            with zipfile.ZipFile(archive_file, "r") as zf:
                zf.extractall(extract_dir)
        else:
            with tarfile.open(archive_file, "r:xz") as tf:
                tf.extractall(extract_dir)

        found_ffmpeg = next((p for p in extract_dir.rglob(exe_name) if p.is_file()), None)
        if not found_ffmpeg:
            raise RuntimeError(f"Extracted archive did not contain {exe_name}.")

        out_ffmpeg = target_dir / exe_name
        shutil.copy2(found_ffmpeg, out_ffmpeg)
        if sys.platform != "win32":
            out_ffmpeg.chmod(out_ffmpeg.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

        found_ffprobe = next((p for p in extract_dir.rglob(ffprobe_name) if p.is_file()), None)
        if found_ffprobe:
            out_ffprobe = target_dir / ffprobe_name
            shutil.copy2(found_ffprobe, out_ffprobe)
            if sys.platform != "win32":
                out_ffprobe.chmod(out_ffprobe.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

        return str(out_ffmpeg)


class YtDlpGui:
    def __init__(self, root):
        self.root = root
        self.config = self._load_config()

        global UI_SCALE
        try:
            UI_SCALE = max(1.0, float(self.root.winfo_fpixels("1i")) / 96.0)
        except Exception:
            UI_SCALE = 1.0

        self.root.title(APP_TITLE)
        self.root.geometry(self._initial_geometry())
        screen_w, screen_h = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        self.root.minsize(min(S(1040), screen_w), min(S(620), screen_h - S(130)))
        self.root.configure(bg=BG)
        self._inspected = False
        self._empty_hints = []

        self.messages = queue.Queue()
        self.busy = False

        default_downloads = str(Path.home() / "Downloads")
        default_tools = str(BASE_DIR / "tools")

        self.output_dir = tk.StringVar(value=self.config.get("download_dir") or default_downloads)
        self.tools_dir = tk.StringVar(value=self.config.get("tools_dir") or default_tools)
        self.url = tk.StringVar()
        self.video_title = tk.StringVar(value="No video inspected")
        self.status = tk.StringVar(value="Ready.")
        self.progress_text = tk.StringVar(value="")
        self.tools_summary = tk.StringVar(value="Checking yt-dlp & ffmpeg…")
        self.progress_detail = tk.StringVar(value="")
        try:
            start_connections = int(self.config.get("connections", DEFAULT_CONNECTIONS))
        except (TypeError, ValueError):
            start_connections = DEFAULT_CONNECTIONS
        self.connections = tk.IntVar(value=max(1, min(MAX_CONNECTIONS, start_connections)))
        # Live download progress state (see _reset_dl)
        self._dl = {"active": False, "indet": False, "label": "", "t0": 0.0, "expected": 1, "done": 0,
                    "seen": set(), "conns": DEFAULT_CONNECTIONS, "kind": None}

        self.video_formats = {}
        self.audio_formats = {}
        self.extra_items = {}
        self.yt_dlp_bin = None
        self.ffmpeg_bin = None

        # Clip range picker state
        self.video_duration = None
        self.clip_active = False
        self._clip_initialized = False
        self.clip_from = tk.StringVar(value="00:00:00")
        self.clip_to = tk.StringVar(value="")
        self.clip_length_text = tk.StringVar(value="Select a stream")
        self.clip_max_text = tk.StringVar(value="")

        self.output_dir.trace_add("write", lambda *_: self._save_config())
        self.tools_dir.trace_add("write", lambda *_: self._save_config())
        self.connections.trace_add("write", lambda *_: self._save_config())
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

        self._configure_style()
        self._build_ui()
        self._refresh_tool_status()
        apply_dark_titlebar(self.root)
        self.root.after(250, lambda: apply_dark_titlebar(self.root))
        self.root.after(100, self._process_messages)
        self.root.after(200, lambda: self.ensure_tools(auto=True))

    def _initial_geometry(self):
        """Saved window geometry if it is still valid for this display, else a centred default."""
        screen_w, screen_h = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        width = min(S(1100), screen_w - S(40))
        height = min(S(780), screen_h - S(130))  # leaves room for title bar + taskbar
        saved = self.config.get("geometry")
        try:
            same_scale = abs(float(self.config.get("ui_scale", 0)) - UI_SCALE) < 0.01
        except (TypeError, ValueError):
            same_scale = False
        match = re.fullmatch(r"(\d+)x(\d+)([+-]\d+)([+-]\d+)", saved or "")
        if match and same_scale:
            w, h, x, y = (int(v) for v in match.groups())
            if S(900) <= w <= screen_w and S(600) <= h <= screen_h and -w + 120 < x < screen_w - 120 and 0 <= y < screen_h - 80:
                return saved
        x = max(0, (screen_w - width) // 2)
        y = max(0, (screen_h - height) // 3)
        return f"{width}x{height}+{x}+{y}"

    def _load_config(self):
        if CONFIG_PATH.is_file():
            try:
                with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    return data
            except Exception:
                pass
        return {}

    def _save_config(self):
        try:
            payload = {
                "download_dir": self.output_dir.get().strip(),
                "tools_dir": self.tools_dir.get().strip(),
                "connections": self._connections(),
                "geometry": self.root.winfo_geometry(),
                "ui_scale": UI_SCALE,
            }
            with open(CONFIG_PATH, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2)
        except Exception:
            pass

    def _on_close(self):
        self._save_config()
        self.root.destroy()

    def _configure_style(self):
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass

        font = "Segoe UI"
        # Base defaults: no light "3D" bevel colours anywhere (that is what caused the white outlines)
        style.configure(
            ".",
            background=BG,
            foreground=TEXT,
            bordercolor=BORDER,
            lightcolor=BORDER,
            darkcolor=BORDER,
            troughcolor=PANEL,
            focuscolor=BG,
            font=(font, 10),
        )
        style.configure("TFrame", background=BG)
        style.configure("Panel.TFrame", background=PANEL)
        style.configure("Card.TFrame", background=CARD)
        style.configure("TLabel", background=BG, foreground=TEXT, font=(font, 10))
        style.configure("Muted.TLabel", background=BG, foreground=MUTED, font=(font, 9))

        # ---- Entries / spinbox ----
        style.configure(
            "TEntry",
            fieldbackground=FIELD,
            foreground=TEXT,
            insertcolor=TEXT,
            selectbackground=SELECT,
            selectforeground="#ffffff",
            bordercolor=BORDER,
            lightcolor=BORDER,
            darkcolor=BORDER,
            borderwidth=1,
            padding=(S(10), S(7)),
        )
        focus_ring = [("focus", ACCENT)]
        style.map("TEntry", bordercolor=focus_ring, lightcolor=focus_ring, darkcolor=focus_ring)

        # Time boxes in the clip picker
        style.configure("Time.TEntry", padding=(S(6), S(5)))
        style.map(
            "Time.TEntry",
            fieldbackground=[("disabled", "#0a111d")],
            foreground=[("disabled", "#55657d")],
            bordercolor=[("disabled", "#18253b")] + focus_ring,
            lightcolor=[("disabled", "#18253b")] + focus_ring,
            darkcolor=[("disabled", "#18253b")] + focus_ring,
        )
        style.configure("TimeBad.TEntry", padding=(S(6), S(5)), foreground=ERR)

        style.configure(
            "TSpinbox",
            fieldbackground=FIELD,
            foreground=TEXT,
            background=CARD_ALT,
            arrowcolor=MUTED,
            insertcolor=TEXT,
            selectbackground=SELECT,
            selectforeground="#ffffff",
            bordercolor=BORDER,
            lightcolor=BORDER,
            darkcolor=BORDER,
            arrowsize=S(14),
            padding=(S(6), S(5)),
        )
        style.map(
            "TSpinbox",
            bordercolor=focus_ring,
            lightcolor=focus_ring,
            darkcolor=focus_ring,
            background=[("active", "#243a59")],
            arrowcolor=[("active", TEXT)],
        )

        # ---- Buttons (flat, with hover / pressed states) ----
        def button(name, bg, fg, border, hover_bg, hover_border, pressed_bg, off_bg, off_fg, padding):
            style.configure(
                name,
                background=bg,
                foreground=fg,
                bordercolor=border,
                lightcolor=bg,
                darkcolor=bg,
                focuscolor=bg,
                focusthickness=0,
                relief="raised",  # bevel colours == fill colour, so only the 1px bordercolor outline shows
                borderwidth=1,
                padding=padding,
                font=(font, 9, "bold"),
            )
            style.map(
                name,
                background=[("disabled", off_bg), ("pressed", pressed_bg), ("active", hover_bg)],
                foreground=[("disabled", off_fg)],
                bordercolor=[("disabled", off_bg), ("pressed", hover_border), ("active", hover_border)],
                lightcolor=[("disabled", off_bg), ("pressed", pressed_bg), ("active", hover_bg)],
                darkcolor=[("disabled", off_bg), ("pressed", pressed_bg), ("active", hover_bg)],
                focuscolor=[("disabled", off_bg), ("pressed", pressed_bg), ("active", hover_bg)],
            )

        button("TButton", CARD_ALT, TEXT, "#2c4468", "#223a5c", "#3f6a9b", "#1a2f4d", "#131f33", "#5b6b82",
               (S(14), S(8)))
        button("Accent.TButton", ACCENT, "#04202f", ACCENT, ACCENT_HOVER, ACCENT_HOVER, "#0284c7", "#22465c",
               "#6f8da0", (S(16), S(9)))
        button("Ghost.TButton", BG, MUTED, "#2c4468", "#131d31", "#3f6a9b", "#0f1828", BG, "#3b4a60",
               (S(14), S(8)))
        style.map(
            "Ghost.TButton",
            foreground=[("disabled", "#3b4a60"), ("active", TEXT)],
            background=[("disabled", BG), ("pressed", "#0f1828"), ("active", "#131d31")],
        )
        button("Icon.TButton", PANEL, MUTED, BORDER, "#1b2a45", "#3f6a9b", "#142038", PANEL, "#3b4a60",
               (S(8), S(5)))
        style.map(
            "Icon.TButton",
            foreground=[("disabled", "#3b4a60"), ("active", ACCENT)],
            background=[("disabled", PANEL), ("pressed", "#142038"), ("active", "#1b2a45")],
        )

        # ---- Tabs ----
        style.configure(
            "TNotebook",
            background=BG,
            borderwidth=1,
            bordercolor=BORDER,
            lightcolor=BORDER,
            darkcolor=BORDER,
            tabmargins=(0, S(4), 0, 0),
        )
        style.configure(
            "TNotebook.Tab",
            background=PANEL,
            foreground=MUTED,
            bordercolor=BORDER,
            lightcolor=PANEL,
            darkcolor=PANEL,
            focuscolor=PANEL,
            padding=(S(20), S(9)),
            borderwidth=1,
            font=(font, 9, "bold"),
        )
        style.map(
            "TNotebook.Tab",
            background=[("selected", CARD), ("active", CARD_ALT)],
            foreground=[("selected", ACCENT), ("active", TEXT)],
            lightcolor=[("selected", CARD), ("active", CARD_ALT)],
            darkcolor=[("selected", CARD), ("active", CARD_ALT)],
            focuscolor=[("selected", CARD), ("active", CARD_ALT)],
        )

        # ---- Lists ----
        style.layout("Treeview", [("Treeview.treearea", {"sticky": "nswe"})])  # drops the light outer border
        style.configure(
            "Treeview",
            background=CARD,
            fieldbackground=CARD,
            foreground=TEXT,
            bordercolor=CARD,
            lightcolor=CARD,
            darkcolor=CARD,
            borderwidth=0,
            rowheight=S(32),
            font=(font, 10),
        )
        style.configure(
            "Treeview.Heading",
            background=PANEL,
            foreground=MUTED,
            relief="flat",
            borderwidth=0,
            bordercolor=PANEL,
            lightcolor=PANEL,
            darkcolor=PANEL,
            padding=(S(12), S(8)),
            font=(font, 9, "bold"),
        )
        style.map("Treeview", background=[("selected", SELECT)], foreground=[("selected", "#ffffff")])
        style.map("Treeview.Heading", background=[("active", CARD_ALT)], foreground=[("active", TEXT)])

        # Slim dark scrollbar (no arrow buttons)
        style.layout(
            "Slim.Vertical.TScrollbar",
            [("Vertical.Scrollbar.trough", {"sticky": "ns", "children": [
                ("Vertical.Scrollbar.thumb", {"expand": "1", "sticky": "nswe"})]})],
        )
        style.configure(
            "Slim.Vertical.TScrollbar",
            troughcolor=CARD,
            background="#2c4066",
            bordercolor=CARD,
            lightcolor="#2c4066",
            darkcolor="#2c4066",
            gripcount=0,
            width=S(10),
            relief="flat",
        )
        style.map(
            "Slim.Vertical.TScrollbar",
            background=[("pressed", ACCENT), ("active", "#4a6a9a")],
            lightcolor=[("pressed", ACCENT), ("active", "#4a6a9a")],
            darkcolor=[("pressed", ACCENT), ("active", "#4a6a9a")],
        )

        style.configure(
            "Horizontal.TProgressbar",
            troughcolor=FIELD,
            background=ACCENT,
            bordercolor=BORDER,
            lightcolor=ACCENT,
            darkcolor=ACCENT,
            thickness=S(10),
        )

    def _build_ui(self):
        label_font = ("Segoe UI", 8, "bold")
        outer = tk.Frame(self.root, bg=BG)
        outer.pack(fill="both", expand=True, padx=S(20), pady=S(14))

        # ---------- Header ----------
        header = tk.Frame(outer, bg=BG)
        header.pack(fill="x", pady=(0, S(12)))

        left_head = tk.Frame(header, bg=BG)
        left_head.pack(side="left", fill="x", expand=True)
        title_row = tk.Frame(left_head, bg=BG)
        title_row.pack(anchor="w")
        tk.Label(title_row, text="YT-DLP", bg=BG, fg=ACCENT, font=("Segoe UI", 20, "bold")).pack(side="left")
        tk.Label(title_row, text="STUDIO", bg=BG, fg=TEXT, font=("Segoe UI", 20, "bold")).pack(
            side="left", padx=(S(8), 0)
        )
        tk.Label(
            left_head,
            text="Tip: pick a Video + Audio row to merge  •  Clip: type times, or ↑/↓ / scroll on From/To "
            "(Shift ±10s, Ctrl ±1m)",
            bg=BG,
            fg=MUTED,
            font=("Segoe UI", 9),
        ).pack(anchor="w", pady=(S(2), 0))

        tools_box = tk.Frame(
            header, bg=PANEL, padx=S(14), pady=S(9), highlightthickness=1, highlightbackground=BORDER
        )
        tools_box.pack(side="right")
        self.tool_chips = []
        for name in ("yt-dlp", "ffmpeg"):
            chip = tk.Frame(tools_box, bg=PANEL)
            chip.pack(side="left", padx=(0, S(14)))
            dot = tk.Label(chip, text="●", bg=PANEL, fg=MUTED_DIM, font=("Segoe UI", 9))
            dot.pack(side="left", padx=(0, S(5)))
            tk.Label(chip, text=name, bg=PANEL, fg=TEXT, font=("Segoe UI", 9)).pack(side="left")
            self.tool_chips.append(dot)
        self.setup_tools_button = ttk.Button(
            tools_box,
            text="Check / Download Tools",
            cursor="hand2",
            command=lambda: self.ensure_tools(auto=False),
        )
        self.setup_tools_button.pack(side="left")

        # ---------- URL + folders card (grid keeps every column aligned) ----------
        source = tk.Frame(
            outer, bg=PANEL, padx=S(18), pady=S(9), highlightthickness=1, highlightbackground=BORDER
        )
        source.pack(fill="x", pady=(0, S(10)))
        source.columnconfigure(1, weight=1)
        gap = S(8)
        row_pad = S(4)

        def field_label(row, text):
            tk.Label(source, text=text, bg=PANEL, fg=MUTED, font=label_font, width=12, anchor="w").grid(
                row=row, column=0, sticky="w", pady=row_pad
            )

        field_label(0, "VIDEO URL")
        self.url_entry = ttk.Entry(source, textvariable=self.url)
        self.url_entry.grid(row=0, column=1, sticky="ew", pady=row_pad)
        self.paste_inspect_button = ttk.Button(
            source, text="Paste & Inspect", cursor="hand2", command=self.paste_and_inspect
        )
        self.paste_inspect_button.grid(row=0, column=2, sticky="ew", padx=(gap, 0), pady=row_pad)
        self.inspect_button = ttk.Button(
            source, text="Inspect", style="Accent.TButton", cursor="hand2", command=self.inspect_formats
        )
        self.inspect_button.grid(row=0, column=3, sticky="ew", padx=(gap, 0), pady=row_pad)
        self.update_button = ttk.Button(source, text="Update yt-dlp", cursor="hand2", command=self.update_yt_dlp)
        self.update_button.grid(row=0, column=4, sticky="ew", padx=(gap, 0), pady=row_pad)

        field_label(1, "DOWNLOADS")
        ttk.Entry(source, textvariable=self.output_dir).grid(row=1, column=1, columnspan=3, sticky="ew", pady=row_pad)
        ttk.Button(source, text="Browse", cursor="hand2", command=self.choose_download_folder).grid(
            row=1, column=4, sticky="ew", padx=(gap, 0), pady=row_pad
        )

        field_label(2, "TOOLS DIR")
        ttk.Entry(source, textvariable=self.tools_dir).grid(row=2, column=1, columnspan=3, sticky="ew", pady=row_pad)
        ttk.Button(source, text="Browse", cursor="hand2", command=self.choose_tools_folder).grid(
            row=2, column=4, sticky="ew", padx=(gap, 0), pady=row_pad
        )

        field_label(3, "CONNECTIONS")
        conn_box = tk.Frame(source, bg=PANEL)
        conn_box.grid(row=3, column=1, columnspan=4, sticky="w", pady=row_pad)
        self.connections_spin = ttk.Spinbox(
            conn_box, from_=1, to=MAX_CONNECTIONS, width=5, justify="center", textvariable=self.connections
        )
        self.connections_spin.pack(side="left")
        self.connections_spin.bind("<FocusOut>", lambda _e: self.connections.set(self._connections()))
        tk.Label(
            conn_box,
            text="parallel connections per download — speeds up segmented HLS/DASH streams (e.g. Twitch VODs)",
            bg=PANEL,
            fg=MUTED_DIM,
            font=("Segoe UI", 8),
        ).pack(side="left", padx=(S(12), 0))

        # ---------- Title + action bar ----------
        info_row = tk.Frame(outer, bg=BG)
        info_row.pack(fill="x", pady=(0, S(6)))
        tk.Label(info_row, textvariable=self.video_title, bg=BG, fg=TEXT, font=("Segoe UI", 11, "bold")).pack(
            side="left"
        )
        tk.Label(info_row, text=f"Config: {CONFIG_PATH.name}", bg=BG, fg=MUTED_DIM, font=("Segoe UI", 8)).pack(
            side="right"
        )

        actions = tk.Frame(outer, bg=BG)
        actions.pack(fill="x", pady=(0, S(10)))
        self.download_selected_button = ttk.Button(
            actions,
            text="⬇  Download Selected",
            style="Accent.TButton",
            cursor="hand2",
            command=self.download_selected,
        )
        self.download_selected_button.pack(side="left")
        self.best_button = ttk.Button(actions, text="Download Best Video", cursor="hand2", command=self.download_best)
        self.best_button.pack(side="left", padx=(gap, 0))
        self.clear_button = ttk.Button(
            actions, text="Clear", style="Ghost.TButton", cursor="hand2", command=self.clear_formats
        )
        self.clear_button.pack(side="left", padx=(gap, 0))

        # Clip range picker (right side of the action bar)
        self.clip_box = tk.Frame(
            actions, bg=PANEL, padx=S(12), pady=S(5), highlightthickness=1, highlightbackground=BORDER
        )
        self.clip_box.pack(side="right")
        tk.Label(self.clip_box, text="✂  CLIP", bg=PANEL, fg=ACCENT, font=label_font).pack(
            side="left", padx=(0, S(12))
        )
        tk.Label(self.clip_box, text="FROM", bg=PANEL, fg=MUTED, font=label_font).pack(side="left", padx=(0, S(5)))
        self.clip_from_entry = ttk.Entry(
            self.clip_box, textvariable=self.clip_from, width=10, justify="center", style="Time.TEntry",
            font=("Consolas", 10),
        )
        self.clip_from_entry.pack(side="left")
        tk.Label(self.clip_box, text="TO", bg=PANEL, fg=MUTED, font=label_font).pack(
            side="left", padx=(S(12), S(5))
        )
        self.clip_to_entry = ttk.Entry(
            self.clip_box, textvariable=self.clip_to, width=10, justify="center", style="Time.TEntry",
            font=("Consolas", 10),
        )
        self.clip_to_entry.pack(side="left")
        self.clip_length_label = tk.Label(
            self.clip_box,
            textvariable=self.clip_length_text,
            bg=PANEL,
            fg=MUTED,
            font=("Segoe UI", 9, "bold"),
            width=15,
            anchor="w",
        )
        self.clip_length_label.pack(side="left", padx=(S(14), 0))
        tk.Label(
            self.clip_box,
            textvariable=self.clip_max_text,
            bg=PANEL,
            fg=MUTED_DIM,
            font=("Segoe UI", 9),
            width=11,
            anchor="w",
        ).pack(side="left")
        self.clip_reset_button = ttk.Button(
            self.clip_box, text="↺", width=3, style="Icon.TButton", cursor="hand2", command=self.reset_clip
        )
        self.clip_reset_button.pack(side="left", padx=(S(6), 0))

        for which, entry, var in (
            ("from", self.clip_from_entry, self.clip_from),
            ("to", self.clip_to_entry, self.clip_to),
        ):
            entry.bind("<Up>", lambda e, w=which: self._clip_key(e, w, 1))
            entry.bind("<Down>", lambda e, w=which: self._clip_key(e, w, -1))
            entry.bind("<MouseWheel>", lambda e, w=which: self._clip_wheel(e, w))
            entry.bind("<Button-4>", lambda e, w=which: self._clip_wheel(e, w))
            entry.bind("<Button-5>", lambda e, w=which: self._clip_wheel(e, w))
            entry.bind("<FocusOut>", lambda e, v=var: self._normalize_clip_entry(v))
            entry.bind("<Return>", lambda e, v=var: self._normalize_clip_entry(v))
        self.clip_from.trace_add("write", self._update_clip_length)
        self.clip_to.trace_add("write", self._update_clip_length)

        # ---------- Tabs ----------
        self.notebook = ttk.Notebook(outer)
        self.notebook.pack(fill="both", expand=True)

        self.video_tab = tk.Frame(self.notebook, bg=CARD)
        self.audio_tab = tk.Frame(self.notebook, bg=CARD)
        self.captions_tab = tk.Frame(self.notebook, bg=CARD)
        self.notebook.add(self.video_tab, text="VIDEO")
        self.notebook.add(self.audio_tab, text="AUDIO")
        self.notebook.add(self.captions_tab, text="TRANSCRIPT / MHTML")

        self.video_tree = self._make_tree(
            self.video_tab,
            ("quality", "size", "ext", "codec"),
            ("Quality", "Approx. size", "Ext", "Codec / Audio"),
            ("quality", 160),
            ("size", 130),
            ("ext", 90),
            ("codec", 180),
        )
        self.audio_tree = self._make_tree(
            self.audio_tab,
            ("quality", "size", "ext", "codec"),
            ("Bitrate", "Approx. size", "Ext", "Codec"),
            ("quality", 160),
            ("size", 130),
            ("ext", 90),
            ("codec", 180),
        )
        self.captions_tree = self._make_tree(
            self.captions_tab,
            ("type", "track", "format"),
            ("Type", "Language / Item", "Format"),
            ("type", 180),
            ("track", 280),
            ("format", 120),
            kind="captions",
        )

        # Selecting a stream row activates the clip picker
        self.video_tree.bind("<<TreeviewSelect>>", self._on_stream_select)
        self.audio_tree.bind("<<TreeviewSelect>>", self._on_stream_select)
        self._set_clip_active(False)

        # ---------- Progress + status footer (pinned to the bottom) ----------
        progress_frame = tk.Frame(
            outer, bg=PANEL, padx=S(16), pady=S(9), highlightthickness=1, highlightbackground=BORDER
        )
        progress_frame.pack(side="bottom", fill="x", pady=(S(10), 0), before=self.notebook)
        progress_line = tk.Frame(progress_frame, bg=PANEL)
        progress_line.pack(fill="x")
        tk.Label(
            progress_line, textvariable=self.status, bg=PANEL, fg=TEXT, font=("Segoe UI", 9), anchor="w"
        ).pack(side="left", fill="x", expand=True)
        tk.Label(
            progress_line, textvariable=self.progress_text, bg=PANEL, fg=ACCENT, font=("Segoe UI", 10, "bold")
        ).pack(side="right")
        self.progress = ttk.Progressbar(progress_frame, mode="determinate", maximum=100)
        self.progress.pack(fill="x", pady=(S(6), S(5)))
        tk.Label(
            progress_frame, textvariable=self.progress_detail, bg=PANEL, fg=MUTED, font=("Segoe UI", 9), anchor="w"
        ).pack(fill="x")

        self.url_entry.focus_set()
        self.url_entry.bind("<Return>", lambda _event: self.inspect_formats())

    def _make_tree(self, parent, columns, headings, *column_settings, kind="stream"):
        holder = tk.Frame(parent, bg=CARD, padx=S(6), pady=S(6))
        holder.pack(fill="both", expand=True)
        tree = ttk.Treeview(holder, columns=columns, show="headings", selectmode="extended", height=7)
        for col, heading, (setting_col, width) in zip(columns, headings, column_settings):
            tree.heading(col, text=heading, anchor="w")
            tree.column(col, width=S(width), minwidth=S(75), anchor="w", stretch=(col == setting_col))
        scrollbar = ttk.Scrollbar(holder, orient="vertical", style="Slim.Vertical.TScrollbar", command=tree.yview)

        def on_scroll(first, last):
            # only show the scrollbar when the list actually overflows
            if float(first) <= 0.0 and float(last) >= 1.0:
                if scrollbar.winfo_manager():
                    scrollbar.pack_forget()
            elif not scrollbar.winfo_manager():
                scrollbar.pack(side="right", fill="y", padx=(S(6), 0))
            scrollbar.set(first, last)

        tree.configure(yscrollcommand=on_scroll)
        tree.pack(side="left", fill="both", expand=True)
        tree.tag_configure("odd", background=CARD_ALT)

        hint = tk.Label(holder, text="", bg=CARD, fg=MUTED_DIM, font=("Segoe UI", 10))
        self._empty_hints.append((tree, hint, kind))
        return tree

    def _refresh_empty_hints(self):
        """Show a friendly placeholder over lists that have no rows."""
        for tree, hint, kind in self._empty_hints:
            if tree.get_children():
                if hint.winfo_manager():
                    hint.place_forget()
                continue
            if self._inspected:
                text = "No captions or storyboards found" if kind == "captions" else "Nothing available for this video"
            else:
                text = "Paste a link above and press Inspect"
            if hint.cget("text") != text:
                hint.configure(text=text)
            if not hint.winfo_manager():
                hint.place(relx=0.5, rely=0.6, anchor="center")
                hint.lift()

    def _refresh_tool_status(self):
        tools_path = self.tools_dir.get().strip() or str(BASE_DIR / "tools")
        yd_path, yd_src = resolve_yt_dlp_binary(tools_path)
        ff_path, ff_src = resolve_ffmpeg_binary(tools_path)
        self.yt_dlp_bin = yd_path
        self.ffmpeg_bin = ff_path

        yd_ok = bool(yd_path) or (yt_dlp is not None)
        ff_ok = bool(ff_path)
        yd_label = "yt-dlp ✓" if yd_ok else "yt-dlp ✗"
        ff_label = "ffmpeg ✓" if ff_ok else "ffmpeg ✗"
        self.tools_summary.set(f"{yd_label}   •   {ff_label}")
        for dot, ok in zip(getattr(self, "tool_chips", []), (yd_ok, ff_ok)):
            dot.configure(fg=GREEN if ok else ERR)

    def ensure_tools(self, auto=False):
        if self.busy:
            return
        tools_path = Path(self.tools_dir.get().strip() or (BASE_DIR / "tools")).expanduser()
        self.tools_dir.set(str(tools_path))
        yd_path, _ = resolve_yt_dlp_binary(tools_path)
        ff_path, _ = resolve_ffmpeg_binary(tools_path)

        has_yd = bool(yd_path) or (yt_dlp is not None)
        has_ff = bool(ff_path)

        if has_yd and has_ff:
            self._refresh_tool_status()
            if not auto:
                self.status.set(f"All tools ready (yt-dlp & ffmpeg available in PATH or {tools_path}).")
            return

        if auto and not messagebox.askyesno(
            APP_TITLE,
            f"Some required tools were not found in PATH or {tools_path}:\n"
            f"• yt-dlp: {'Ready' if has_yd else 'Missing'}\n"
            f"• ffmpeg: {'Ready' if has_ff else 'Missing'}\n\n"
            f"Download missing tools into:\n{tools_path}?"
        ):
            self._refresh_tool_status()
            return

        self._set_busy(True)
        self.progress["value"] = 0
        self.progress_text.set("0%")
        self.status.set(f"Checking & installing missing tools into {tools_path}…")
        threading.Thread(
            target=self._tools_worker, args=(str(tools_path), has_yd, has_ff), daemon=True
        ).start()

    def _tools_worker(self, tools_path, has_yd, has_ff):
        try:
            def dl_prog(downloaded, total):
                if total and total > 0:
                    pct = min(downloaded / total * 100, 100)
                    self.messages.put(("progress", pct, f"{pct:.1f}% ({human_size(downloaded)} / {human_size(total)})"))
                else:
                    self.messages.put(("progress", 35, f"{human_size(downloaded)} downloaded"))

            if not has_yd:
                install_yt_dlp_to_dir(
                    tools_path,
                    status_cb=lambda m: self.messages.put(("status", m)),
                    progress_cb=dl_prog,
                )
            if not has_ff:
                install_ffmpeg_to_dir(
                    tools_path,
                    status_cb=lambda m: self.messages.put(("status", m)),
                    progress_cb=dl_prog,
                )
            self.messages.put(("tools_done", f"Tools ready in {tools_path}"))
        except Exception as exc:
            self.messages.put(("error", f"Tool setup failed:\n{exc}"))

    def paste_and_inspect(self):
        try:
            clip = self.root.clipboard_get().strip()
        except tk.TclError:
            clip = ""
        if clip:
            self.url.set(clip)
        self.inspect_formats()

    def choose_download_folder(self):
        chosen = filedialog.askdirectory(initialdir=self.output_dir.get() or str(Path.home()))
        if chosen:
            self.output_dir.set(chosen)
            self._save_config()

    def choose_tools_folder(self):
        chosen = filedialog.askdirectory(initialdir=self.tools_dir.get() or str(BASE_DIR / "tools"))
        if chosen:
            self.tools_dir.set(chosen)
            self._save_config()
            self._refresh_tool_status()

    def _set_busy(self, value):
        self.busy = value
        state = "disabled" if value else "normal"
        for btn in (
            self.inspect_button,
            self.paste_inspect_button,
            self.update_button,
            self.setup_tools_button,
            self.best_button,
            self.download_selected_button,
            self.clear_button,
            self.connections_spin,
        ):
            btn.configure(state=state)

    def _clear_tree(self, tree):
        for item in tree.get_children():
            tree.delete(item)

    def _clear_all_results(self):
        for tree in (self.video_tree, self.audio_tree, self.captions_tree):
            self._clear_tree(tree)
        self.video_formats.clear()
        self.audio_formats.clear()
        self.extra_items.clear()
        self.video_duration = None
        self._inspected = False
        self._clip_initialized = False
        self.clip_from.set("00:00:00")
        self.clip_to.set("")
        self.clip_max_text.set("")
        self._set_clip_active(False)

    def clear_formats(self):
        if self.busy:
            return
        self._clear_all_results()
        self.video_title.set("No video inspected")
        self.status.set("Results cleared.")
        self.progress["value"] = 0
        self.progress_text.set("")

    def update_yt_dlp(self):
        if self.busy:
            return
        if not messagebox.askyesno(
            APP_TITLE,
            "Upgrade yt-dlp now?\n\n"
            "If using a local binary in Tools Dir, it will download the latest release.\n"
            "If using Python yt-dlp, it will run pip upgrade.",
        ):
            return
        self._set_busy(True)
        self.status.set("Updating yt-dlp…")
        self.progress["value"] = 0
        self.progress_text.set("Working…")
        threading.Thread(target=self._update_worker, daemon=True).start()

    def _update_worker(self):
        try:
            tools_path = Path(self.tools_dir.get().strip() or (BASE_DIR / "tools")).expanduser()
            yd_path, yd_src = resolve_yt_dlp_binary(tools_path)
            if yd_path and str(tools_path) in yd_path:
                install_yt_dlp_to_dir(
                    tools_path,
                    status_cb=lambda m: self.messages.put(("status", m)),
                    progress_cb=lambda d, t: self.messages.put(
                        ("progress", min(d / t * 100, 100) if t else 50, f"{human_size(d)} downloaded")
                    ),
                )
                self.messages.put(("update_done", f"Updated local yt-dlp in {tools_path}"))
                return

            result = subprocess.run(
                [sys.executable, "-m", "pip", "install", "--upgrade", "yt-dlp"],
                capture_output=True,
                text=True,
                timeout=600,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            output = (result.stdout or "") + "\n" + (result.stderr or "")
            if result.returncode != 0:
                raise RuntimeError(output.strip() or f"pip exited with code {result.returncode}")
            self.messages.put(("update_done", "Updated Python yt-dlp package (restart app if needed)."))
        except Exception as exc:
            self.messages.put(("error", f"Could not update yt-dlp:\n{exc}"))

    def _ydl_common_options(self):
        self._refresh_tool_status()
        opts = {
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            "logger": _SilentLogger(),
        }
        if self.ffmpeg_bin:
            opts["ffmpeg_location"] = self.ffmpeg_bin
        return opts

    def inspect_formats(self):
        if self.busy:
            return
        url = self.url.get().strip()
        if not url:
            messagebox.showwarning(APP_TITLE, "Paste a video URL first.")
            return
        if yt_dlp is None and not self.yt_dlp_bin:
            messagebox.showerror(APP_TITLE, "yt-dlp not found. Click 'Check / Download Tools' first.")
            return
        self._set_busy(True)
        self.status.set("Inspecting available streams…")
        self.progress["value"] = 0
        self.progress_text.set("")
        self._clear_all_results()
        threading.Thread(target=self._inspect_worker, args=(url,), daemon=True).start()

    def _inspect_worker(self, url):
        try:
            self._refresh_tool_status()
            if yt_dlp is not None:
                options = self._ydl_common_options()
                options["skip_download"] = True
                with yt_dlp.YoutubeDL(options) as ydl:
                    info = ydl.extract_info(url, download=False)
            else:
                cmd = [self.yt_dlp_bin, "--no-playlist", "--no-warnings", "-J", url]
                proc = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                if proc.returncode != 0:
                    raise RuntimeError(proc.stderr.strip() or "yt-dlp failed to inspect URL")
                info = json.loads(proc.stdout)

            if not info:
                raise RuntimeError("No video information was returned.")
            self.messages.put(("results", info))
        except Exception as exc:
            self.messages.put(("error", f"Could not inspect this URL:\n{exc}"))

    def _add_results(self, info):
        self._clear_all_results()
        try:
            duration = float(info.get("duration") or 0)
        except (TypeError, ValueError):
            duration = 0
        self.video_duration = duration if duration > 0 else None
        self._inspected = True
        title = info.get("title") or "Untitled video"
        self.video_title.set(title[:95])

        video_count = audio_count = caption_count = mhtml_count = 0
        for fmt in (info.get("formats") or []):
            if fmt.get("has_drm"):
                continue
            ext = format_extension(fmt)
            protocol = (fmt.get("protocol") or "").lower()
            vcodec = fmt.get("vcodec") or "none"
            acodec = fmt.get("acodec") or "none"
            size = human_size(fmt.get("filesize") or fmt.get("filesize_approx"))

            if ext == "mhtml" or "mhtml" in protocol:
                iid = f"mhtml_{len(self.extra_items)}"
                label = fmt.get("format_note") or "Storyboard preview"
                self.captions_tree.insert(
                    "",
                    "end",
                    iid=iid,
                    values=("MHTML storyboard", label, ext),
                    tags=(("odd",) if mhtml_count % 2 else ()),
                )
                self.extra_items[iid] = {"kind": "mhtml", "format": fmt}
                mhtml_count += 1
                continue

            if vcodec == "none" and acodec != "none":
                iid = f"audio_{audio_count}"
                self.audio_tree.insert(
                    "",
                    "end",
                    iid=iid,
                    values=(bitrate_text(fmt), size, ext, short_codec(acodec)),
                    tags=(("odd",) if audio_count % 2 else ()),
                )
                self.audio_formats[iid] = fmt
                audio_count += 1
            elif vcodec != "none":
                iid = f"video_{video_count}"
                codec_info = f"{short_codec(vcodec)} + {short_codec(acodec)}"
                self.video_tree.insert(
                    "",
                    "end",
                    iid=iid,
                    values=(video_quality(fmt), size, ext, codec_info),
                    tags=(("odd",) if video_count % 2 else ()),
                )
                self.video_formats[iid] = fmt
                video_count += 1

        for kind, source in (
            ("Manual captions", info.get("subtitles") or {}),
            ("Auto captions", info.get("automatic_captions") or {}),
        ):
            for language, entries in source.items():
                for entry in entries or []:
                    ext = (entry.get("ext") or "?").lower()
                    iid = f"caption_{len(self.extra_items)}"
                    self.captions_tree.insert(
                        "",
                        "end",
                        iid=iid,
                        values=(kind, language, ext),
                        tags=(("odd",) if caption_count % 2 else ()),
                    )
                    self.extra_items[iid] = {
                        "kind": "caption",
                        "caption_type": kind,
                        "language": language,
                        "ext": ext,
                    }
                    caption_count += 1

        self.status.set(
            f"Found {video_count} video, {audio_count} audio, "
            f"{caption_count} captions, {mhtml_count} storyboards."
        )

    # ---------- Clip range picker ----------
    def _init_clip_defaults(self):
        duration = self.video_duration
        self.clip_from.set("00:00:00")
        self.clip_to.set(format_timestamp(duration) if duration is not None else "")
        self.clip_max_text.set(f"of {format_timestamp(duration)}" if duration is not None else "no duration")
        self._clip_initialized = True

    def reset_clip(self):
        self._init_clip_defaults()

    def _set_clip_active(self, active):
        self.clip_active = active
        state = "normal" if active else "disabled"
        self.clip_from_entry.configure(state=state)
        self.clip_to_entry.configure(state=state)
        self.clip_reset_button.configure(state=state)
        self._update_clip_length()

    def _on_stream_select(self, _event=None):
        has_selection = bool(self.video_tree.selection() or self.audio_tree.selection())
        if has_selection and not self.clip_active:
            if not self._clip_initialized:
                self._init_clip_defaults()
            self._set_clip_active(True)
        elif not has_selection and self.clip_active:
            self._set_clip_active(False)

    def _clip_values(self):
        """Validate the From/To boxes and return (start, end) in seconds. Raises ClipError."""
        duration = self.video_duration
        from_text = self.clip_from.get().strip()
        to_text = self.clip_to.get().strip()
        try:
            start = parse_timestamp(from_text) if from_text else 0.0
        except ValueError:
            raise ClipError("'From' is not a valid time. Use HH:MM:SS, MM:SS or seconds.", "from", "Invalid From")
        try:
            end = parse_timestamp(to_text) if to_text else (duration if duration is not None else INF)
        except ValueError:
            raise ClipError("'To' is not a valid time. Use HH:MM:SS, MM:SS or seconds.", "to", "Invalid To")
        if duration is not None:
            if start >= duration:
                raise ClipError(
                    f"'From' is past the end of the video ({format_timestamp(duration)}).", "from", "From past end"
                )
            if end > duration + 0.001:
                raise ClipError(
                    f"'To' is past the end of the video ({format_timestamp(duration)}).", "to", "To past end"
                )
        if end <= start:
            raise ClipError("'To' must be later than 'From'.", "to", "To ≤ From")
        return start, end

    def _update_clip_length(self, *_):
        entries = {"from": self.clip_from_entry, "to": self.clip_to_entry}
        for entry in entries.values():
            entry.configure(style="Time.TEntry")
        if not self.clip_active:
            self.clip_length_text.set("Select a stream")
            self.clip_length_label.configure(fg=MUTED)
            return
        try:
            start, end = self._clip_values()
        except ClipError as exc:
            entries[exc.field].configure(style="TimeBad.TEntry")
            self.clip_length_text.set(exc.short)
            self.clip_length_label.configure(fg=ERR)
            return
        if end == INF:
            self.clip_length_text.set("Length to end")
        else:
            self.clip_length_text.set(f"Length {format_timestamp(end - start)}")
        self.clip_length_label.configure(fg=ACCENT)

    def _get_clip(self):
        """Return (start, end) if a partial clip is requested, else None. Raises ClipError if invalid."""
        if not self.clip_active:
            return None
        start, end = self._clip_values()
        duration = self.video_duration
        if start <= 0 and (end == INF or (duration is not None and end >= duration - 0.001)):
            return None  # full video, no need to cut
        return start, end

    def _normalize_clip_entry(self, var):
        text = var.get().strip()
        if not text:
            return
        try:
            var.set(format_timestamp(parse_timestamp(text)))
        except ValueError:
            pass

    def _nudge_clip(self, which, delta):
        if not self.clip_active:
            return
        var = self.clip_from if which == "from" else self.clip_to
        try:
            current = parse_timestamp(var.get())
        except ValueError:
            current = 0.0 if which == "from" else (self.video_duration or 0.0)
        new_value = max(0.0, current + delta)
        if self.video_duration is not None:
            new_value = min(new_value, self.video_duration)
        var.set(format_timestamp(new_value))

    @staticmethod
    def _clip_step(event):
        state = int(getattr(event, "state", 0) or 0)
        if state & 0x0004:  # Ctrl
            return 60
        if state & 0x0001:  # Shift
            return 10
        return 1

    def _clip_key(self, event, which, direction):
        self._nudge_clip(which, direction * self._clip_step(event))
        return "break"

    def _clip_wheel(self, event, which):
        delta = getattr(event, "delta", 0)
        up = getattr(event, "num", None) == 4 or (isinstance(delta, int) and delta > 0)
        self._nudge_clip(which, (1 if up else -1) * self._clip_step(event))
        return "break"

    def _audio_only_selection(self):
        return bool(self.audio_tree.selection()) and not self.video_tree.selection()

    def _selected_av_expression(self):
        selected_video = [self.video_formats[i] for i in self.video_tree.selection() if i in self.video_formats]
        selected_audio = [self.audio_formats[i] for i in self.audio_tree.selection() if i in self.audio_formats]
        if len(selected_video) > 1 or len(selected_audio) > 1:
            raise ValueError("Select at most one video format and one audio format.")
        if not selected_video and not selected_audio:
            raise ValueError("Choose a row in the Video or Audio tab first.")

        if selected_video and selected_audio:
            return f"{selected_video[0]['format_id']}+{selected_audio[0]['format_id']}"
        if selected_video:
            fmt = selected_video[0]
            fmt_id = str(fmt["format_id"])
            if (fmt.get("acodec") or "none") == "none":
                return f"{fmt_id}+bestaudio/best"
            return fmt_id
        return str(selected_audio[0]["format_id"])

    def download_selected(self):
        if self.busy:
            return
        on_extras_tab = self.notebook.index(self.notebook.select()) == 2
        selected_extra = (
            [self.extra_items[i] for i in self.captions_tree.selection() if i in self.extra_items]
            if on_extras_tab
            else []
        )
        selected_captions = [x for x in selected_extra if x.get("kind") == "caption"]
        selected_mhtml = [x for x in selected_extra if x.get("kind") == "mhtml"]

        try:
            if selected_captions and selected_mhtml:
                raise ValueError("Choose caption tracks or an MHTML storyboard, not both.")
            if selected_mhtml:
                if len(selected_mhtml) != 1:
                    raise ValueError("Select one MHTML storyboard at a time.")
                self._start_download(str(selected_mhtml[0]["format"]["format_id"]))
                return
            if selected_captions:
                self._start_caption_download(selected_captions)
                return
            expression = self._selected_av_expression()
            clip = self._get_clip()
        except (ValueError, KeyError) as exc:
            messagebox.showinfo(APP_TITLE, str(exc))
            return
        self._start_download(expression, clip=clip, reencode=not self._audio_only_selection())

    def download_best(self):
        if self.busy:
            return
        try:
            clip = self._get_clip()
        except ValueError as exc:
            messagebox.showinfo(APP_TITLE, str(exc))
            return
        self._start_download("bestvideo*+bestaudio/best", clip=clip, reencode=True)

    def _get_output_folder(self):
        folder = Path(self.output_dir.get()).expanduser()
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            messagebox.showerror(APP_TITLE, f"Cannot use that save folder:\n{exc}")
            return None
        self.output_dir.set(str(folder))
        self._save_config()
        return str(folder)

    def _start_download(self, format_expression, clip=None, reencode=False):
        url = self.url.get().strip()
        if not url:
            messagebox.showwarning(APP_TITLE, "Paste a video URL first.")
            return
        self._refresh_tool_status()
        if clip and not self.ffmpeg_bin:
            messagebox.showerror(APP_TITLE, "ffmpeg is required to cut clips. Click 'Check / Download Tools' first.")
            return
        folder = self._get_output_folder()
        if not folder:
            return
        self._set_busy(True)
        self._reset_dl(format_expression.split("/")[0].count("+") + 1)
        self._set_bar(0)
        self.progress_text.set("Starting…")
        self.progress_detail.set("")
        if clip:
            self._dl["label"] = f"Cutting {clip_label(clip)} with ffmpeg"
            self._dl["indet"] = True
            self._set_bar(None)
            self.progress_text.set("Clipping…")
            self.status.set(f"Downloading clip {clip_label(clip)} ({format_expression}) to {folder}…")
        else:
            self.status.set(f"Downloading ({format_expression}) to {folder}…")
        threading.Thread(
            target=self._download_worker, args=(url, format_expression, folder, clip, reencode), daemon=True
        ).start()

    def _start_caption_download(self, tracks):
        url = self.url.get().strip()
        if not url:
            messagebox.showwarning(APP_TITLE, "Paste a video URL first.")
            return
        folder = self._get_output_folder()
        if not folder:
            return
        languages = sorted({track["language"] for track in tracks})
        manual = any(track["caption_type"] == "Manual captions" for track in tracks)
        automatic = any(track["caption_type"] == "Auto captions" for track in tracks)
        exts = {track["ext"] for track in tracks if track.get("ext") and track["ext"] != "?"}
        if len(exts) > 1:
            messagebox.showinfo(APP_TITLE, "Select caption tracks with the same file format (for example, all VTT).")
            return
        subtitle_format = f"{next(iter(exts))}/best" if exts else "best"

        self._set_busy(True)
        self._reset_dl(1, kind="Captions")
        self._set_bar(0)
        self.progress_text.set("Starting…")
        self.progress_detail.set("")
        self.status.set(f"Downloading captions ({', '.join(languages)})…")
        threading.Thread(
            target=self._caption_worker,
            args=(url, folder, languages, manual, automatic, subtitle_format),
            daemon=True,
        ).start()

    def _download_worker(self, url, format_expression, folder, clip=None, reencode=False):
        try:
            name_tail = f" [clip {clip_tag(*clip)}]" if clip else ""
            out_template = os.path.join(folder, f"%(title).180B [%(id)s]{name_tail}.%(ext)s")
            if yt_dlp is not None:
                options = self._ydl_common_options()
                options.update(
                    {
                        "format": format_expression,
                        "outtmpl": out_template,
                        "windowsfilenames": True,
                        "progress_hooks": [self._progress_hook],
                        "postprocessor_hooks": [self._postprocessor_hook],
                    }
                )
                options["concurrent_fragment_downloads"] = self._dl["conns"]
                if clip:
                    options["download_ranges"] = yt_dlp.utils.download_range_func([], [clip])
                    options["force_keyframes_at_cuts"] = True
                    if reencode:
                        options["merge_output_format"] = "mp4"
                        options["postprocessor_args"] = {"ffmpeg": list(CLIP_REENCODE_ARGS)}
                with yt_dlp.YoutubeDL(options) as ydl:
                    ydl.download([url])
            else:
                self._refresh_tool_status()
                if not self.yt_dlp_bin:
                    raise RuntimeError("yt-dlp is not available.")
                cmd = [
                    self.yt_dlp_bin,
                    "--no-playlist",
                    "--no-warnings",
                    "--windows-filenames",
                    "-f",
                    format_expression,
                    "-o",
                    out_template,
                    "-N",
                    str(self._dl["conns"]),
                    "--newline",
                    "--progress",
                    "--progress-template",
                    "download:[dl]|%(progress.status)s|%(progress.downloaded_bytes)s|%(progress.total_bytes)s"
                    "|%(progress.total_bytes_estimate)s|%(progress.speed)s|%(progress.eta)s"
                    "|%(progress.fragment_index)s|%(progress.fragment_count)s"
                    "|%(info.vcodec)s|%(info.acodec)s|%(progress.filename)s",
                    "--progress-template",
                    "postprocess:[pp]|%(progress.status)s|%(progress.postprocessor)s",
                ]
                if self.ffmpeg_bin:
                    cmd.extend(["--ffmpeg-location", self.ffmpeg_bin])
                if clip:
                    start_text = format_timestamp(clip[0])
                    end_text = "inf" if clip[1] == INF else format_timestamp(clip[1])
                    cmd.extend(["--download-sections", f"*{start_text}-{end_text}", "--force-keyframes-at-cuts"])
                    if reencode:
                        cmd.extend(["--merge-output-format", "mp4", "--ppa", "ffmpeg:" + " ".join(CLIP_REENCODE_ARGS)])
                cmd.append(url)
                self._run_cli_download(cmd)

            self.messages.put(("done", f"Saved to {folder}"))
        except Exception as exc:
            self.messages.put(("error", f"Download failed:\n{exc}"))

    def _caption_worker(self, url, folder, languages, manual, automatic, subtitle_format):
        try:
            options = self._ydl_common_options()
            options.update(
                {
                    "skip_download": True,
                    "writesubtitles": manual,
                    "writeautomaticsub": automatic,
                    "subtitleslangs": languages,
                    "subtitlesformat": subtitle_format,
                    "outtmpl": os.path.join(folder, "%(title).180B [%(id)s].%(ext)s"),
                    "windowsfilenames": True,
                    "progress_hooks": [self._progress_hook],
                }
            )
            with yt_dlp.YoutubeDL(options) as ydl:
                ydl.download([url])
            self.messages.put(("done", f"Captions saved to {folder}"))
        except Exception as exc:
            self.messages.put(("error", f"Caption download failed:\n{exc}"))

    # ---------- Progress reporting ----------
    def _connections(self):
        try:
            value = int(self.connections.get())
        except (tk.TclError, ValueError):
            value = DEFAULT_CONNECTIONS
        return max(1, min(MAX_CONNECTIONS, value))

    def _reset_dl(self, expected, kind=None):
        self._dl = {
            "active": True,
            "indet": False,
            "label": "",
            "t0": time.monotonic(),
            "expected": max(1, expected),
            "done": 0,
            "seen": set(),
            "conns": self._connections(),
            "kind": kind,
        }

    def _stop_dl(self):
        elapsed = time.monotonic() - self._dl["t0"] if self._dl.get("active") else None
        self._dl["active"] = False
        self._dl["indet"] = False
        return elapsed

    def _tick_dl(self):
        dl = self._dl
        if dl.get("active") and dl.get("indet"):
            elapsed = format_clock(time.monotonic() - dl["t0"])
            self.progress_detail.set(f"{dl['label']}  •  Elapsed {elapsed}" if dl["label"] else f"Elapsed {elapsed}")

    def _set_bar(self, value):
        """value=None -> animated (unknown length); otherwise a 0-100 determinate value."""
        indeterminate = str(self.progress.cget("mode")) == "indeterminate"
        if value is None:
            if not indeterminate:
                self.progress.configure(mode="indeterminate")
                self.progress.start(15)
            return
        if indeterminate:
            self.progress.stop()
            self.progress.configure(mode="determinate")
        self.progress["value"] = value

    def _progress_hook(self, data):
        info = data.get("info_dict") or {}
        self._report_progress(
            data.get("status"),
            data.get("downloaded_bytes"),
            data.get("total_bytes"),
            data.get("total_bytes_estimate"),
            data.get("speed"),
            data.get("eta"),
            data.get("fragment_index"),
            data.get("fragment_count"),
            data.get("filename") or data.get("tmpfilename"),
            info.get("vcodec"),
            info.get("acodec"),
        )

    def _report_progress(self, status, downloaded, total, estimate, speed, eta, frag_index, frag_count,
                         filename, vcodec, acodec):
        """Turn raw yt-dlp progress numbers into the bar value + detail line (runs on a worker thread)."""
        dl = self._dl
        key = filename or "?"
        kind = dl.get("kind") or stream_kind(vcodec, acodec)

        if status == "finished":
            if key not in dl["seen"]:
                dl["seen"].add(key)
                dl["done"] += 1
            expected = max(dl["expected"], dl["done"])
            overall = min(dl["done"] / expected * 100, 100)
            elapsed = format_clock(time.monotonic() - dl["t0"])
            detail = f"{kind} download complete"
            if expected > 1:
                detail += f" ({dl['done']}/{expected} streams)"
            self.messages.put(("progress", overall, f"{overall:.1f}%", f"{detail}  •  Elapsed {elapsed}"))
            return
        if status != "downloading":
            return

        total_bytes = total or estimate
        fraction = None
        if total_bytes:
            fraction = min((downloaded or 0) / total_bytes, 1.0)
        elif frag_count:
            fraction = min((frag_index or 0) / frag_count, 1.0)

        expected = max(dl["expected"], dl["done"] + 1)
        overall = None if fraction is None else min((dl["done"] + fraction) / expected * 100, 100)

        parts = []
        label = f"{kind} {min(dl['done'] + 1, expected)}/{expected}" if expected > 1 else kind
        parts.append(label)
        if fraction is not None:
            parts.append(f"{fraction * 100:.1f}%")
        if total_bytes:
            approx = "~" if not total and estimate else ""
            parts.append(f"{human_size(downloaded)} / {approx}{human_size(total_bytes)}")
        else:
            parts.append(human_size(downloaded))
        parts.append(f"{human_size(speed)}/s" if speed else "— /s")
        parts.append(f"ETA {format_clock(eta)}" if eta is not None else "ETA —")
        parts.append(f"Elapsed {format_clock(time.monotonic() - dl['t0'])}")
        if frag_count and frag_count > 1:
            parts.append(f"fragment {int(frag_index or 0)}/{int(frag_count)}")
            if dl["conns"] > 1:
                parts.append(f"{min(dl['conns'], int(frag_count))} connections")
        right = f"{overall:.1f}%" if overall is not None else "…"
        self.messages.put(("progress", overall, right, "  •  ".join(parts)))

    def _announce_postprocessor(self, name):
        label = PP_LABELS.get(name, f"Processing ({name})")
        self.messages.put(("pp", label))
        self.messages.put(("status", f"{label}…"))

    def _postprocessor_hook(self, data):
        if data.get("status") == "started":
            self._announce_postprocessor(data.get("postprocessor") or "postprocessor")

    def _handle_cli_progress(self, line):
        # [dl]|status|downloaded|total|estimate|speed|eta|frag_idx|frag_count|vcodec|acodec|filename
        parts = line.split("|", 11)
        if len(parts) < 12:
            return
        num = parse_progress_number
        self._report_progress(
            parts[1], num(parts[2]), num(parts[3]), num(parts[4]), num(parts[5]), num(parts[6]),
            num(parts[7]), num(parts[8]), parts[11], parts[9], parts[10],
        )

    def _run_cli_download(self, cmd):
        tail = collections.deque(maxlen=40)
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        for raw in proc.stdout:
            line = raw.rstrip()
            if line.startswith("[dl]|"):
                self._handle_cli_progress(line)
            elif line.startswith("[pp]|"):
                parts = line.split("|", 2)
                if len(parts) == 3 and parts[1] == "started":
                    self._announce_postprocessor(parts[2])
            elif line:
                tail.append(line)
        proc.wait()
        if proc.returncode != 0:
            errors = [entry for entry in tail if "ERROR" in entry]
            raise RuntimeError("\n".join(errors[-3:] or list(tail)[-6:]) or "yt-dlp download failed")

    def _process_messages(self):
        try:
            while True:
                message = self.messages.get_nowait()
                kind = message[0]
                if kind == "results":
                    self._add_results(message[1])
                    self._set_busy(False)
                elif kind == "progress":
                    self._dl["indet"] = message[1] is None
                    self._set_bar(message[1])
                    self.progress_text.set(message[2])
                    self.progress_detail.set(message[3] if len(message) > 3 else "")
                elif kind == "pp":
                    self._dl["label"] = message[1]
                    self._dl["indet"] = True
                    self._set_bar(None)
                    self.progress_text.set("Processing…")
                elif kind == "status":
                    self.status.set(message[1])
                elif kind == "tools_done":
                    self._stop_dl()
                    self._refresh_tool_status()
                    self.status.set(message[1])
                    self._set_bar(100)
                    self.progress_text.set("Ready")
                    self.progress_detail.set("")
                    self._set_busy(False)
                elif kind == "update_done":
                    self._stop_dl()
                    self._refresh_tool_status()
                    self.status.set(message[1])
                    self._set_bar(100)
                    self.progress_text.set("Updated")
                    self.progress_detail.set("")
                    self._set_busy(False)
                    messagebox.showinfo(APP_TITLE, message[1])
                elif kind == "done":
                    elapsed = self._stop_dl()
                    self.status.set(message[1])
                    self._set_bar(100)
                    self.progress_text.set("100%")
                    self.progress_detail.set(f"Finished in {format_clock(elapsed)}" if elapsed is not None else "")
                    self._set_busy(False)
                elif kind == "error":
                    self._stop_dl()
                    self._refresh_tool_status()
                    self.status.set("Something went wrong.")
                    self._set_bar(0)
                    self.progress_text.set("")
                    self.progress_detail.set("")
                    self._set_busy(False)
                    messagebox.showerror(APP_TITLE, message[1])
        except queue.Empty:
            pass
        self._tick_dl()
        self._refresh_empty_hints()
        self.root.after(100, self._process_messages)


def main():
    if hide_console_window():
        return  # relaunched without a console window
    enable_dpi_awareness()
    root = tk.Tk()
    YtDlpGui(root)
    root.mainloop()


if __name__ == "__main__":
    main()