import collections
import ctypes
import ctypes.wintypes
import io
import math
import os
import queue
import re
import sys
import threading
import time
import wave
from pathlib import Path

import groq
import numpy as np
import pyperclip
import pystray
import sounddevice as sd
from dotenv import load_dotenv
from PIL import Image, ImageDraw

try:
    import tkinter as tk
    from tkinter import messagebox
    _HAS_TK = True
except ImportError:
    _HAS_TK = False

try:
    import winreg
    _HAS_WINREG = True
except ImportError:
    _HAS_WINREG = False

# Re-entrant so a caller can hold it across _refresh_audio() + a device query
# (or a check of the mic picker's open level-meter streams) as one atomic step.
_AUDIO_LOCK = threading.RLock()


def _refresh_audio() -> None:
    """Terminate and reinitialize PortAudio so newly connected devices are visible.

    Uses a lock so concurrent calls from the device-monitor thread and the
    tkinter thread cannot interleave sd._terminate() / sd._initialize() calls.

    Note: some WASAPI devices (e.g. iPhone earphone mics reporting non-standard
    sample rates) can trigger a C-level PortAudio crash during Pa_Initialize().
    This cannot be caught by Python's try/except; callers should ensure no
    recording or processing is active before calling this function.
    """
    with _AUDIO_LOCK:
        try:
            sd._terminate()
            sd._initialize()
        except Exception as e:
            _log(f"PortAudio refresh error: {e}")
            # Attempt recovery — if _terminate left PortAudio uninitialized,
            # _initialize here restores it so subsequent calls work.
            try:
                sd._initialize()
            except Exception:
                pass


def _wasapi_hostapi_index() -> "int | None":
    """Return the PortAudio host-API index for WASAPI, or None if unavailable."""
    try:
        hostapis = sd.query_hostapis()
    except Exception:
        return None
    return next((i for i, h in enumerate(hostapis) if "WASAPI" in h["name"]), None)


def _resolve_input_device(name: "str | None") -> "int | None":
    """Resolve a saved microphone *name* to its current PortAudio index.

    PortAudio re-numbers devices on every hot-plug and on every _refresh_audio()
    (sd._terminate/_initialize), so a stored integer index drifts to point at a
    different — possibly non-input — device. Storing the name and resolving it
    fresh at stream-open time is stable across renumbering, and auto-recovers
    when a device is unplugged and replugged.

    Returns None for "system default" (name falsy) or when the named device is
    not currently present, in which case the caller should fall back to the
    default input device.
    """
    if not name:
        return None
    try:
        devs = sd.query_devices()
    except Exception:
        return None
    wasapi_idx = _wasapi_hostapi_index()
    # Prefer an exact WASAPI match (WASAPI lists each physical device once).
    for i, d in enumerate(devs):
        if (d["max_input_channels"] > 0 and d["name"] == name
                and (wasapi_idx is None or d["hostapi"] == wasapi_idx)):
            return i
    # Fall back to an exact name match under any host API.
    for i, d in enumerate(devs):
        if d["max_input_channels"] > 0 and d["name"] == name:
            return i
    return None


def _list_input_devices() -> "list[tuple[int, str]]":
    """Current input devices as (PortAudio index, name), one entry per mic.

    WASAPI lists each Windows recording device exactly once under its full
    name; MME truncates names to 31 chars and MME/DirectSound duplicate every
    device, so other host APIs are used only when WASAPI is unavailable.
    """
    devs = sd.query_devices()
    wasapi_idx = _wasapi_hostapi_index()
    return [(i, d["name"]) for i, d in enumerate(devs)
            if d["max_input_channels"] > 0
            and (wasapi_idx is None or d["hostapi"] == wasapi_idx)]


def _default_input_name() -> "str | None":
    """Name of Windows' default recording device, as _list_input_devices names it."""
    try:
        wasapi_idx = _wasapi_hostapi_index()
        if wasapi_idx is not None:
            idx = sd.query_hostapis(wasapi_idx)["default_input_device"]
        else:
            idx = sd.default.device[0]
        if idx is None or idx < 0:
            return None
        return sd.query_devices(idx)["name"]
    except Exception:
        return None


# Windows names a mic after the audio chip or driver, not after what is plugged
# in: wired iPhone EarPods in the 3.5 mm jack show up as "マイク (Realtek(R)
# Audio)", and the laptop's own mic as "マイク配列 (…インテル® スマート・サウンド…)".
# These rules turn the usual naming patterns into what the user sees on the
# desk. First match wins, so the more specific patterns come first (e.g. a
# "Microphone Array (Realtek)" is the built-in mic, not the jack).
_MIC_KINDS: "tuple[tuple[tuple[str, ...], str], ...]" = (
    (("ステレオ ミキサー", "stereo mix"),                         "PCの再生音（マイクではありません）"),
    (("hands-free", "handsfree", "ハンズフリー", "bluetooth"),    "Bluetoothイヤホン・ヘッドセット"),
    (("webcam", "web camera", "camera", "カメラ"),                "Webカメラのマイク"),
    (("マイク配列", "microphone array", "mic array",
      "内蔵", "internal", "built-in"),                            "PC内蔵マイク"),
    (("usb",),                                                    "USBマイク"),
    (("realtek", "high definition audio", "conexant", "smartaudio"),
                                                                  "イヤホン端子のマイク（有線イヤホンなど）"),
)


def _mic_label(name: str) -> "str | None":
    """Plain-language kind of mic for a device name, or None if unrecognised."""
    low = name.lower()
    for keys, label in _MIC_KINDS:
        if any(k in low for k in keys):
            return label
    return None


class _LevelMeter:
    """Live input level of several mics at once, for the mic picker.

    Opens one mono stream per device at its native rate. WASAPI shared mode
    allows several streams on one device, so this coexists with a recording.
    Audio callbacks only record the peak; the tk thread polls take() and draws.
    Open/close under _AUDIO_LOCK: re-initialising PortAudio (_refresh_audio)
    underneath open streams crashes in C.
    """

    def __init__(self) -> None:
        self._streams: "list[sd.InputStream]" = []
        self._peaks: "dict[int, float]" = {}

    def open(self, indices: "list[int]") -> "dict[int, str]":
        """Start a stream per device index; return {index: error} for failures."""
        errors: "dict[int, str]" = {}
        _ensure_com()
        for idx in indices:
            try:
                stream = sd.InputStream(
                    device=idx, channels=1, dtype="float32",
                    samplerate=_device_samplerate(idx),
                    callback=self._make_callback(idx),
                )
                stream.start()
                self._streams.append(stream)
            except Exception as e:
                errors[idx] = f"{type(e).__name__}: {e}"
        return errors

    def _make_callback(self, idx: int):
        def callback(indata, frames, time_info, status):
            peak = float(np.abs(indata).max())
            if peak > self._peaks.get(idx, 0.0):
                self._peaks[idx] = peak
        return callback

    def take(self, idx: int) -> float:
        """Peak since the last call, scaled 0..1 over -60..0 dBFS."""
        peak = self._peaks.pop(idx, 0.0)
        if peak <= 0.001:  # -60 dBFS
            return 0.0
        return min(1.0, 1.0 + 20 * math.log10(peak) / 60)

    def close(self) -> None:
        for stream in self._streams:
            try:
                stream.stop()
                stream.close()
            except Exception:
                pass
        self._streams.clear()


def _device_samplerate(index: "int | None") -> int:
    """Native sample rate of an input device (or the default input device).

    WASAPI shared-mode streams must use the device mixer rate; this returns it
    so AudioRecorder opens the stream at a rate the device actually accepts.
    """
    try:
        info = sd.query_devices(index, kind="input")
        rate = int(round(info["default_samplerate"]))
        if rate > 0:
            return rate
    except Exception as e:
        _log(f"_device_samplerate({index!r}): {type(e).__name__}: {e}")
    return SAMPLE_RATE


def _ensure_com() -> None:
    """Initialise COM on the calling thread (idempotent) before opening a stream.

    WASAPI streams are COM objects, but PortAudio only initialises COM on the
    thread that ran Pa_Initialize. A WASAPI stream opened on any other thread —
    e.g. the short-lived thread _start_recording runs on — fails at start with
    paUnanticipatedHostError, and the host error text attached to it is a
    stale, unrelated WDM-KS message ("WdmSyncIoctl ... GLE = 0x00000490").
    MTA, so the stream does not depend on the opening thread staying alive.
    On an STA thread (the tk thread) this returns RPC_E_CHANGED_MODE, which is
    fine: COM is initialised either way. Never uninitialised — the stream
    outlives the call.
    """
    try:
        ctypes.windll.ole32.CoInitializeEx(None, 0)  # COINIT_MULTITHREADED
    except Exception:
        pass


# Fallback sample rate only. We record at the device's *native* rate (queried
# at stream-open time) because WASAPI shared mode rejects any rate that differs
# from the device mixer format (typically 48000) with PaErrorCode -9997. Groq
# Whisper accepts any sample rate, so there is no need to force 16 kHz here.
SAMPLE_RATE = 16000
CHANNELS = 1
DTYPE = "int16"
WHISPER_MODEL_DEFAULT = "whisper-large-v3-turbo"
# Groq chat model used to refine/format the transcription with a custom prompt.
REFINE_MODEL_DEFAULT = "llama-3.3-70b-versatile"

# ---- Logging ----

LOG_FILE = Path(__file__).parent / "voiceinput.log"
_LOG_MAX = 512 * 1024  # 512 KB before rotation
_LOG_LOCK = threading.Lock()


def _log(msg: str) -> None:
    """Append timestamped message to voiceinput.log and stderr.

    Using pythonw hides stderr, so the log file is the only way to see errors.
    """
    t = time.strftime("%Y-%m-%d %H:%M:%S") + f".{int(time.time() * 1000) % 1000:03d}"
    line = f"[{t}] {msg}\n"
    print(line, end="", file=sys.stderr, flush=True)
    with _LOG_LOCK:
        try:
            if LOG_FILE.exists() and LOG_FILE.stat().st_size > _LOG_MAX:
                bak = LOG_FILE.parent / "voiceinput.log.bak"
                LOG_FILE.replace(bak)
            with open(LOG_FILE, "a", encoding="utf-8") as fh:
                fh.write(line)
        except Exception:
            pass


WHISPER_PROMPT = "こんにちは。今日は、とても良い天気ですね。これから、音声入力を開始します。"
MIN_RECORDING_SECONDS = 0.5
PASTE_DELAY = 0.3
BLOCKSIZE = 4096

TRAY_COLORS = {
    "idle":       "#808080",
    "recording":  "#FF3333",
    "processing": "#FFB800",
    "error":      "#FF6600",
}

ENV_PATH = Path(__file__).parent / ".env"
STARTUP_REG_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
STARTUP_REG_NAME = "VoiceInput"

# Refinement prompt is stored in its own file (not .env) because it may contain
# newlines, which the line-based .env format cannot represent.
REFINE_PROMPT_FILE = Path(__file__).parent / "refine_prompt.txt"
REFINE_PROMPT_DEFAULT = (
    "あなたは日本語の音声入力を整える校正者です。次のテキストを、意味を変えずに"
    "自然な日本語へ整えてください。フィラー（えー・あの・えっと等）や言い淀み・"
    "不要な繰り返しを取り除き、適切な句読点を補ってください。説明や前置きは一切付けず、"
    "整えた本文だけを出力してください。"
)


# ---- .env helpers ----

def _update_env(key: str, value: str) -> None:
    content = ENV_PATH.read_text("utf-8") if ENV_PATH.exists() else ""
    pattern = rf"^{re.escape(key)}=.*"
    if re.search(pattern, content, re.MULTILINE):
        content = re.sub(pattern, f"{key}={value}", content, flags=re.MULTILINE)
    else:
        content = content.rstrip("\n") + f"\n{key}={value}\n"
    ENV_PATH.write_text(content, "utf-8")


# ---- Startup (Windows registry) helpers ----

def _startup_cmd() -> str:
    pythonw = Path(sys.executable).parent / "pythonw.exe"
    exe = str(pythonw) if pythonw.exists() else sys.executable
    return f'"{exe}" "{Path(__file__).resolve()}"'


def _is_startup_registered() -> bool:
    if not _HAS_WINREG:
        return False
    try:
        k = winreg.OpenKey(winreg.HKEY_CURRENT_USER, STARTUP_REG_KEY, 0, winreg.KEY_READ)
        winreg.QueryValueEx(k, STARTUP_REG_NAME)
        winreg.CloseKey(k)
        return True
    except OSError:
        return False


def _register_startup() -> None:
    if not _HAS_WINREG:
        return
    k = winreg.OpenKey(winreg.HKEY_CURRENT_USER, STARTUP_REG_KEY, 0, winreg.KEY_SET_VALUE)
    winreg.SetValueEx(k, STARTUP_REG_NAME, 0, winreg.REG_SZ, _startup_cmd())
    winreg.CloseKey(k)


def _unregister_startup() -> None:
    if not _HAS_WINREG:
        return
    try:
        k = winreg.OpenKey(winreg.HKEY_CURRENT_USER, STARTUP_REG_KEY, 0, winreg.KEY_SET_VALUE)
        winreg.DeleteValue(k, STARTUP_REG_NAME)
        winreg.CloseKey(k)
    except OSError:
        pass


# ---- Recording-failure diagnosis (shown to the user as a toast) ----
#
# When Windows' microphone privacy switches are off, EVERY capture device fails
# to open with an opaque host error (MME error 1 / DirectSound E_FAIL / WASAPI
# -9996), and the user only sees the tray icon turn orange. Reading the consent
# store lets us name the real cause and point at the right settings page.

MIC_CONSENT_KEY = r"Software\Microsoft\Windows\CurrentVersion\CapabilityAccessManager\ConsentStore\microphone"


def _mic_access_denied() -> bool:
    """True if a Windows privacy switch is blocking microphone access for this app."""
    if not _HAS_WINREG:
        return False
    for root, key in (
        (winreg.HKEY_LOCAL_MACHINE, MIC_CONSENT_KEY),                    # device-wide
        (winreg.HKEY_CURRENT_USER,  MIC_CONSENT_KEY),                    # this user's apps
        (winreg.HKEY_CURRENT_USER,  MIC_CONSENT_KEY + r"\NonPackaged"),  # desktop apps
    ):
        try:
            with winreg.OpenKey(root, key) as k:
                if winreg.QueryValueEx(k, "Value")[0] == "Deny":
                    return True
        except OSError:
            pass
    return False


def _describe_mic_failure(exc: Exception) -> "tuple[str, str, str | None]":
    """Map a recording-start exception to (headline, advice, settings URI or None)."""
    if _mic_access_denied():
        return (
            "マイクへのアクセスが Windows で拒否されています",
            "設定 → プライバシーとセキュリティ → マイク で、\n"
            "マイクへのアクセスに関するスイッチをすべてオンにしてください。",
            "ms-settings:privacy-microphone",
        )
    try:
        sd.query_devices(kind="input")
    except Exception:
        return (
            "マイクが見つかりません",
            "マイクが接続・有効になっているか確認してください。",
            "ms-settings:sound",
        )
    return (
        "マイクを開けませんでした",
        f"{type(exc).__name__}: {exc}\n\n"
        "他のアプリがマイクを使用中でないか確認するか、\n"
        "トレイ → Microphone... で別のマイクを選んでください。",
        None,
    )


# ---- SendInput for Ctrl+V paste (bypasses keyboard library entirely) ----
#
# keyboard.send("ctrl+v") routes synthetic events through our own
# WH_KEYBOARD_LL hook and corrupts the suppress-state-machine, silently
# disabling all subsequent hotkey detection.  SendInput is a lower-level
# Win32 API that injects directly into the input stream without touching
# any Python hook — completely safe.

_VK_CONTROL        = 0x11
_VK_V              = 0x56
_KEYEVENTF_KEYDOWN = 0x0000
_KEYEVENTF_KEYUP   = 0x0002
_INPUT_KEYBOARD    = 1


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk",         ctypes.c_ushort),
        ("wScan",       ctypes.c_ushort),
        ("dwFlags",     ctypes.c_ulong),
        ("time",        ctypes.c_ulong),
        ("dwExtraInfo", ctypes.c_size_t),   # ULONG_PTR — pointer-sized
    ]


class _MOUSEINPUT(ctypes.Structure):
    # Included so the union is sized correctly (MOUSEINPUT is larger than
    # KEYBDINPUT on 64-bit; the union must be max(sizeof(mi), sizeof(ki))).
    _fields_ = [
        ("dx",          ctypes.c_long),
        ("dy",          ctypes.c_long),
        ("mouseData",   ctypes.c_ulong),
        ("dwFlags",     ctypes.c_ulong),
        ("time",        ctypes.c_ulong),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [
        ("mi", _MOUSEINPUT),
        ("ki", _KEYBDINPUT),
    ]


class _INPUT(ctypes.Structure):
    _fields_ = [
        ("type",  ctypes.c_ulong),
        ("_data", _INPUT_UNION),
    ]


def _send_ctrl_v() -> None:
    """Inject Ctrl+V via Win32 SendInput; no Python keyboard hook involved."""
    inputs = (_INPUT * 4)()

    def _make(vk: int, flags: int) -> _INPUT:
        inp = _INPUT()
        inp.type = _INPUT_KEYBOARD
        inp._data.ki.wVk = vk
        inp._data.ki.dwFlags = flags
        return inp

    inputs[0] = _make(_VK_CONTROL, _KEYEVENTF_KEYDOWN)
    inputs[1] = _make(_VK_V,       _KEYEVENTF_KEYDOWN)
    inputs[2] = _make(_VK_V,       _KEYEVENTF_KEYUP)
    inputs[3] = _make(_VK_CONTROL, _KEYEVENTF_KEYUP)

    sent = ctypes.windll.user32.SendInput(4, inputs, ctypes.sizeof(_INPUT))
    if sent != 4:
        err = ctypes.windll.kernel32.GetLastError()
        _log(f"_send_ctrl_v: SendInput sent {sent}/4 events (GetLastError={err})")


# ---- Win32 RegisterHotKey listener ----

class HotkeyListener:
    """System-wide hotkey via Win32 RegisterHotKey + WM_HOTKEY message loop.

    Unlike WH_KEYBOARD_LL hooks (used by the `keyboard` library):
    - Events are delivered via the thread's message queue, not a hook callback
    - Never subject to LowLevelHooksTimeout removal by Windows
    - Not affected by IME or other apps installing their own hooks after us
    - No suppress-state-machine that can be corrupted by synthetic key events

    Usage:
        listener = HotkeyListener("ctrl+space", callback)
        listener.start()   # blocks briefly until RegisterHotKey completes
        # ... later ...
        listener.stop()    # posts WM_QUIT to the message loop thread
    """

    MOD_ALT      = 0x0001
    MOD_CONTROL  = 0x0002
    MOD_SHIFT    = 0x0004
    MOD_WIN      = 0x0008
    MOD_NOREPEAT = 0x4000  # Suppress auto-repeat while the key is held down

    WM_HOTKEY = 0x0312
    WM_QUIT   = 0x0012
    HOTKEY_ID = 1          # Arbitrary ID; unique per thread, not per process

    # Map hotkey string tokens → Windows virtual-key codes
    _VK: dict[str, int] = {
        "space":     0x20,
        "enter":     0x0D,
        "tab":       0x09,
        "escape":    0x1B,
        "esc":       0x1B,
        "backspace": 0x08,
        "delete":    0x2E,
        "del":       0x2E,
        "insert":    0x2D,
        "ins":       0x2D,
        "home":      0x24,
        "end":       0x23,
        "pageup":    0x21,
        "pgup":      0x21,
        "pagedown":  0x22,
        "pgdn":      0x22,
        "left":      0x25,
        "up":        0x26,
        "right":     0x27,
        "down":      0x28,
        **{f"f{i}": 0x6F + i for i in range(1, 13)},   # F1=0x70 … F12=0x7B
        **{c: ord(c.upper()) for c in "abcdefghijklmnopqrstuvwxyz"},
        **{str(i): 0x30 + i for i in range(10)},
    }

    # Map modifier tokens → Windows MOD_* flags
    _MOD_MAP: dict[str, int] = {
        "ctrl":    MOD_CONTROL,
        "control": MOD_CONTROL,
        "alt":     MOD_ALT,
        "shift":   MOD_SHIFT,
        "win":     MOD_WIN,
        "windows": MOD_WIN,
    }

    def __init__(self, hotkey_str: str, callback) -> None:
        self._hotkey_str = hotkey_str
        self._callback = callback
        self._mods, self._vk = self._parse(hotkey_str)
        self._thread: threading.Thread | None = None
        self._tid: int = 0          # Win32 thread ID of the message-loop thread
        self.registered: bool = False

    @classmethod
    def _parse(cls, hotkey_str: str) -> tuple[int, int]:
        """Parse 'ctrl+shift+f2' into (mods_flags, vk_code)."""
        parts = [p.strip().lower() for p in hotkey_str.split("+")]
        mods = 0
        vk = 0
        for part in parts:
            if part in cls._MOD_MAP:
                mods |= cls._MOD_MAP[part]
            elif part in cls._VK:
                if vk:
                    raise ValueError(
                        f"Multiple non-modifier keys in hotkey {hotkey_str!r}"
                    )
                vk = cls._VK[part]
            else:
                raise ValueError(
                    f"Unknown key token {part!r} in hotkey {hotkey_str!r}"
                )
        if not vk:
            raise ValueError(
                f"No non-modifier key found in hotkey {hotkey_str!r}"
            )
        mods |= cls.MOD_NOREPEAT
        return mods, vk

    def start(self) -> None:
        """Launch the message-loop thread; wait up to 2 s for registration."""
        ready = threading.Event()
        self._thread = threading.Thread(
            target=self._run, args=(ready,), daemon=True, name="HotkeyListener"
        )
        self._thread.start()
        ready.wait(timeout=2.0)

    def stop(self) -> None:
        """Ask the message loop to exit cleanly (posts WM_QUIT)."""
        if self._tid:
            ctypes.windll.user32.PostThreadMessageW(self._tid, self.WM_QUIT, 0, 0)

    def is_alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def _run(self, ready: threading.Event) -> None:
        user32   = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        self._tid = kernel32.GetCurrentThreadId()

        ok = user32.RegisterHotKey(None, self.HOTKEY_ID, self._mods, self._vk)
        if not ok:
            err = kernel32.GetLastError()
            _log(
                f"HotkeyListener: RegisterHotKey FAILED "
                f"(mods=0x{self._mods:04X} vk=0x{self._vk:02X} error={err}) "
                f"— hotkey may already be claimed by another app"
            )
            ready.set()
            return

        self.registered = True
        _log(
            f"HotkeyListener: registered OK "
            f"(mods=0x{self._mods:04X} vk=0x{self._vk:02X})"
        )
        ready.set()

        msg = ctypes.wintypes.MSG()
        while True:
            ret = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
            if ret == 0 or ret == -1:
                # 0 = WM_QUIT received; -1 = GetMessageW error
                break
            if msg.message == self.WM_HOTKEY and msg.wParam == self.HOTKEY_ID:
                try:
                    self._callback()
                except Exception as e:
                    _log(f"HotkeyListener: callback raised {type(e).__name__}: {e}")

        user32.UnregisterHotKey(None, self.HOTKEY_ID)
        self.registered = False
        self._tid = 0
        _log("HotkeyListener: message loop stopped")


# ---- Core classes ----

class AppState:
    def __init__(self):
        self.is_recording = False
        self.is_processing = False
        self.pending_record = False
        self.lock = threading.Lock()


class AudioRecorder:
    def __init__(self, device: "str | None" = None):
        # _device is a device NAME (str) or None for the system default — never
        # a raw PortAudio index, which is unstable across hot-plug events.
        self._device = device
        self._chunks: collections.deque = collections.deque()
        self._stream: sd.InputStream | None = None
        self._samplerate: int = SAMPLE_RATE   # actual rate of the open stream

    def start(self):
        # Close any orphaned stream left over from an aborted recording
        if self._stream is not None:
            try:
                self._stream.stop()
                self._stream.close()
            except Exception:
                pass
            self._stream = None
        self._chunks.clear()

        # Resolve the saved name → current index, then open at the device's
        # native rate. Falling back to None (system default) keeps recording
        # working even if the chosen mic is currently unplugged.
        index = _resolve_input_device(self._device)
        if self._device and index is None:
            _log(f"AudioRecorder: mic {self._device!r} not found — using system default")
        rate = _device_samplerate(index)

        _ensure_com()  # start() runs on a fresh worker thread
        self._stream = sd.InputStream(
            samplerate=rate,
            channels=CHANNELS,
            dtype=DTYPE,
            callback=self._callback,
            blocksize=BLOCKSIZE,
            device=index,
        )
        self._stream.start()
        # Record the rate PortAudio actually granted for the WAV header / duration.
        self._samplerate = int(round(self._stream.samplerate))

    def _callback(self, indata, frames, time_info, status):
        if status:
            print(f"[Audio] {status}", file=sys.stderr)
        self._chunks.append(indata.copy())

    def stop(self) -> bytes:
        if self._stream:
            self._stream.stop()
            self._stream.close()
            self._stream = None
        chunks = list(self._chunks)
        audio_data = np.concatenate(chunks, axis=0) if chunks else np.zeros((0, CHANNELS), dtype=np.int16)
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(CHANNELS)
            wf.setsampwidth(2)
            wf.setframerate(self._samplerate)
            wf.writeframes(audio_data.tobytes())
        return buf.getvalue()

    def estimate_duration(self) -> float:
        return len(self._chunks) * BLOCKSIZE / self._samplerate


class GroqTranscriber:
    def __init__(self, api_key: str, model: str = WHISPER_MODEL_DEFAULT):
        self._client = groq.Groq(api_key=api_key, timeout=30.0)
        self._model = model

    def transcribe(self, wav_bytes: bytes) -> str:
        response = self._client.audio.transcriptions.create(
            model=self._model,
            file=("recording.wav", wav_bytes, "audio/wav"),
            language="ja",
            prompt=WHISPER_PROMPT,
            response_format="text",
        )
        return response.strip() if isinstance(response, str) else response.text.strip()


class GroqRefiner:
    """Post-process a transcription through a Groq chat model with a user prompt.

    The user's prompt is sent as the system message (the instruction) and the
    raw transcription as the user message. Output is the cleaned-up text only.
    """

    def __init__(self, api_key: str, model: str = REFINE_MODEL_DEFAULT):
        self._client = groq.Groq(api_key=api_key, timeout=30.0)
        self._model = model

    def refine(self, text: str, prompt: str) -> str:
        response = self._client.chat.completions.create(
            model=self._model,
            messages=[
                {"role": "system", "content": prompt},
                {"role": "user", "content": text},
            ],
            temperature=0.3,
        )
        return (response.choices[0].message.content or "").strip()


def _set_foreground(hwnd: int) -> None:
    """Bring hwnd to foreground reliably using AttachThreadInput workaround.

    Plain SetForegroundWindow() is silently ignored on Windows 10/11 when called
    from a background thread that doesn't currently own the foreground lock.
    Attaching to the foreground thread's input queue first grants that right.
    """
    user32   = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    fg_hwnd  = user32.GetForegroundWindow()
    fg_tid   = user32.GetWindowThreadProcessId(fg_hwnd, None)
    cur_tid  = kernel32.GetCurrentThreadId()
    attached = fg_tid and fg_tid != cur_tid
    if attached:
        user32.AttachThreadInput(fg_tid, cur_tid, True)
    user32.BringWindowToTop(hwnd)
    user32.SetForegroundWindow(hwnd)
    if attached:
        user32.AttachThreadInput(fg_tid, cur_tid, False)


def _focus_tk_window(win: "tk.Toplevel") -> None:
    """Give a tk dialog real OS keyboard focus.

    The tk root lives in a background thread, so Windows silently ignores
    focus_force()/SetForegroundWindow() (the same foreground-lock restriction
    that _set_foreground works around for pasting). Without this the dialog
    appears on top and accepts mouse clicks but never receives keystrokes — so
    its Entry/Text fields cannot be typed into. We grab the dialog's top-level
    HWND and route it through _set_foreground, then re-assert tk focus (which
    Tk delegates to the toplevel's focus child, i.e. the field we focus_set()).
    """
    try:
        win.update_idletasks()
        GA_ROOT = 2
        hwnd = ctypes.windll.user32.GetAncestor(win.winfo_id(), GA_ROOT)
        if hwnd:
            _set_foreground(hwnd)
        win.lift()
        # Route focus to the input field the dialog registered (win._focus_target),
        # not the bare toplevel — otherwise keystrokes land on the toplevel and are
        # silently dropped. Click-only dialogs leave it unset and focus the window.
        target = getattr(win, "_focus_target", None) or win
        target.focus_force()
    except Exception as e:
        _log(f"_focus_tk_window: {type(e).__name__}: {e}")


class PasteHandler:
    def paste_text(self, text: str, hwnd: int = 0) -> None:
        if not text:
            return
        pyperclip.copy(text)
        if hwnd:
            _set_foreground(hwnd)
        time.sleep(PASTE_DELAY)
        _send_ctrl_v()


# ---- Settings GUI (tkinter in background thread) ----

def _center(win: "tk.Toplevel") -> None:
    win.update_idletasks()
    w, h = win.winfo_reqwidth(), win.winfo_reqheight()
    sw, sh = win.winfo_screenwidth(), win.winfo_screenheight()
    win.geometry(f"{w}x{h}+{(sw - w) // 2}+{(sh - h) // 2}")


class SettingsManager:
    def __init__(self, app: "VoiceInputApp"):
        self._app = app
        self._q: queue.Queue = queue.Queue()
        self._root: "tk.Tk | None" = None
        self._error_toast: "tk.Toplevel | None" = None
        self._mic_win: "tk.Toplevel | None" = None
        # True while the mic picker holds level-meter streams open. Read by the
        # device monitor under _AUDIO_LOCK so it never re-inits PortAudio then.
        self.meter_active = False
        if _HAS_TK:
            threading.Thread(target=self._run_tk, daemon=True).start()

    def _run_tk(self) -> None:
        self._root = tk.Tk()
        self._root.withdraw()
        self._root.after(100, self._poll)
        self._root.mainloop()

    def _poll(self) -> None:
        try:
            while True:
                try:
                    self._q.get_nowait()()
                except queue.Empty:
                    break
                except Exception as e:
                    _log(f"SettingsManager callback error: {type(e).__name__}: {e}")
        except Exception:
            pass
        if self._root:
            self._root.after(100, self._poll)

    def _schedule(self, func) -> None:
        if _HAS_TK:
            self._q.put(func)

    # ---- tray menu entry points ----

    def show_new_mic_toast(self, names: "list[str]") -> None:
        self._schedule(lambda: self._do_new_mic_toast(names))

    def _do_new_mic_toast(self, names: "list[str]") -> None:
        if not self._root:
            return
        win = tk.Toplevel(self._root)
        win.title("Voice Input — 新しいマイク")
        win.resizable(False, False)
        win.attributes("-topmost", True)
        tk.Label(win, text="新しいマイクが接続されました", font=("", 10, "bold"), padx=16, pady=10).pack()
        for name in names:
            label = _mic_label(name)
            if label:
                tk.Label(win, text=label, font=("", 10, "bold"), padx=16).pack()
            tk.Label(win, text=name, fg="gray40", padx=16).pack(pady=(0, 6))

        def open_picker():
            win.destroy()
            self._schedule(self._do_mic)

        bf = tk.Frame(win)
        bf.pack(pady=(4, 12))
        tk.Button(bf, text="マイクを選ぶ", width=12, command=open_picker).pack(side="left", padx=4)
        tk.Button(bf, text="閉じる", width=9, command=win.destroy).pack(side="left", padx=4)
        _center(win)
        win.after(10000, lambda: win.winfo_exists() and win.destroy())

    def show_error_toast(self, title: str, message: str, settings_uri: "str | None" = None) -> None:
        self._schedule(lambda: self._do_error_toast(title, message, settings_uri))

    def _do_error_toast(self, title: str, message: str, settings_uri: "str | None") -> None:
        if not self._root:
            return
        # Replace rather than stack: repeated hotkey presses would otherwise pile
        # up one toast per failed attempt.
        if self._error_toast is not None:
            try:
                self._error_toast.destroy()
            except Exception:
                pass
        win = tk.Toplevel(self._root)
        self._error_toast = win
        win.title("Voice Input — 録音エラー")
        win.resizable(False, False)
        win.attributes("-topmost", True)
        tk.Label(win, text=title, font=("", 10, "bold"), fg="#CC3300", padx=16, pady=10).pack()
        tk.Label(win, text=message, justify="left", wraplength=440, padx=16).pack(pady=(0, 8))

        bf = tk.Frame(win)
        bf.pack(pady=(0, 12))
        if settings_uri:
            def open_settings():
                try:
                    os.startfile(settings_uri)
                except OSError as e:
                    _log(f"Could not open {settings_uri}: {e}")
                win.destroy()

            tk.Button(bf, text="設定を開く", width=12, command=open_settings).pack(side="left", padx=4)
        tk.Button(bf, text="閉じる", width=9, command=win.destroy).pack(side="left", padx=4)
        _center(win)
        win.after(15000, win.destroy)

    def show_mic_dialog(self, icon=None, item=None):
        self._schedule(self._do_mic)

    def show_hotkey_dialog(self, icon=None, item=None):
        self._schedule(self._do_hotkey)

    def show_startup_dialog(self, icon=None, item=None):
        self._schedule(self._do_startup)

    def show_refine_dialog(self, icon=None, item=None):
        self._schedule(self._do_refine)

    # ---- dialogs ----

    def _make_win(self, title: str) -> "tk.Toplevel":
        win = tk.Toplevel(self._root)
        win.title(title)
        win.resizable(False, False)
        win.attributes("-topmost", True)
        win.grab_set()
        win.focus_force()
        # focus_force() alone is ignored by Windows because the tk root runs in
        # a background thread that doesn't own the foreground lock. Re-assert OS
        # foreground once the dialog is realized so its fields accept keystrokes.
        win.after(50, lambda: _focus_tk_window(win))
        return win

    def _do_mic(self) -> None:
        # One picker at a time: its meters own the device streams.
        if self._mic_win is not None:
            try:
                self._mic_win.lift()
                _focus_tk_window(self._mic_win)
                return
            except tk.TclError:
                self._mic_win = None

        state = self._app._state
        with state.lock:
            busy = state.is_recording or state.is_processing
        try:
            with _AUDIO_LOCK:
                # Re-scan so a mic plugged in a moment ago is listed without
                # waiting for the device monitor. Skipped mid-recording, since
                # re-initialising PortAudio would kill the open stream.
                if not busy:
                    _refresh_audio()
                inputs = _list_input_devices()
                default_name = _default_input_name()
        except Exception as e:
            messagebox.showerror("Voice Input", f"マイクの一覧を取得できませんでした:\n{e}")
            return

        METER_W, METER_H = 140, 12
        win = self._make_win("Voice Input — マイクの設定")
        self._mic_win = win
        tk.Label(win, text="録音に使うマイクを選んでください", font=("", 10, "bold"),
                 anchor="w", padx=16, pady=10).pack(fill="x")
        tk.Label(win, text="声を出すと、その声を拾っているマイクのバーが動きます。",
                 anchor="w", padx=16).pack(fill="x")

        # Selection is keyed by device NAME (stable across hot-plug renumbering).
        # The system default needs a non-empty sentinel: "" is Tk's default
        # tristatevalue, which draws EVERY radio button as half-selected.
        DEFAULT = "<system-default>"
        saved = self._app._recorder._device or ""
        var = tk.StringVar(value=saved or DEFAULT)

        body = tk.Frame(win, padx=16, pady=8)
        body.pack(fill="x")
        body.columnconfigure(0, weight=1)
        row = 0
        bars: "dict[int, tuple[tk.Canvas, int]]" = {}

        def add_row(value: str, title: str, sub: "str | None" = None,
                    idx: "int | None" = None, note: "str | None" = None) -> None:
            nonlocal row
            tk.Radiobutton(body, text=title, variable=var, value=value, font=("", 10, "bold"),
                           anchor="w").grid(row=row, column=0, sticky="w", pady=(8, 0))
            if idx is not None:
                cv = tk.Canvas(body, width=METER_W, height=METER_H, bg="#e4e4e4",
                               highlightthickness=0)
                cv.grid(row=row, column=1, sticky="e", padx=(12, 0), pady=(8, 0))
                bars[idx] = (cv, cv.create_rectangle(0, 0, 0, METER_H, fill="#2e9d4f", width=0))
            elif note:
                tk.Label(body, text=note, fg="gray40").grid(row=row, column=1, sticky="e",
                                                            padx=(12, 0), pady=(8, 0))
            row += 1
            if sub:
                tk.Label(body, text=sub, fg="gray40", font=("", 8), anchor="w", justify="left",
                         wraplength=360).grid(row=row, column=0, columnspan=2, sticky="w",
                                              padx=(26, 0))
                row += 1

        default_label = (_mic_label(default_name) or default_name) if default_name else "なし"
        add_row(DEFAULT, "Windowsの既定のマイクを使う", sub=f"いまは「{default_label}」")
        names = {name for _, name in inputs}
        for idx, name in inputs:
            label = _mic_label(name)
            default_tag = "（Windowsの既定）" if name == default_name else ""
            if label:
                add_row(name, label, sub=f"{name}　{default_tag}".rstrip(), idx=idx)
            else:  # unrecognised: the device name itself is the title
                add_row(name, name, sub=default_tag or None, idx=idx)
        if saved and saved not in names:
            add_row(saved, "前回選んだマイク（いまは接続されていません）",
                    sub=f"{saved}\n接続されていないあいだは Windowsの既定のマイクで録音します",
                    note="未接続")

        tk.Label(win, justify="left", anchor="w", padx=16, fg="gray25", text=(
            "・iPhoneなどの有線イヤホンは「イヤホン端子のマイク」として表示されます。\n"
            "・一覧にないときは、挿し直してから「一覧を更新」を押してください。"
        )).pack(fill="x", pady=(4, 0))

        meter = _LevelMeter()
        job: "str | None" = None
        shown = {idx: 0.0 for idx in bars}

        def close() -> None:
            nonlocal job
            if job is not None:
                win.after_cancel(job)
                job = None
            with _AUDIO_LOCK:
                meter.close()
                self.meter_active = False
            self._mic_win = None
            win.destroy()

        def ok() -> None:
            v = var.get()
            self._app._apply_mic(None if v == DEFAULT else v)
            close()

        def rescan() -> None:
            close()
            self._schedule(self._do_mic)

        def tick() -> None:
            nonlocal job
            for idx, (cv, bar) in bars.items():
                level = max(meter.take(idx), shown[idx] * 0.8)  # fast attack, slow fall
                shown[idx] = level
                cv.coords(bar, 0, 0, round(METER_W * level), METER_H)
            job = win.after(50, tick)

        bf = tk.Frame(win, padx=16)
        bf.pack(fill="x", pady=(10, 12))
        tk.Button(bf, text="一覧を更新", width=11, command=rescan).pack(side="left")
        tk.Button(bf, text="キャンセル", width=9, command=close).pack(side="right", padx=(4, 0))
        tk.Button(bf, text="OK", width=9, command=ok).pack(side="right")
        win.protocol("WM_DELETE_WINDOW", close)
        win.bind("<Escape>", lambda e: close())
        win.bind("<Return>", lambda e: ok())

        with _AUDIO_LOCK:
            self.meter_active = True
            failed = meter.open(list(bars))
        for idx, err in failed.items():
            _log(f"Mic picker: level meter unavailable for {idx}: {err}")
            cv, bar = bars.pop(idx)
            cv.create_text(METER_W // 2, METER_H // 2, text="使用できません", fill="#CC3300",
                           font=("", 8))
        tick()
        _center(win)
        win.wait_window()

    def _do_hotkey(self) -> None:
        win = self._make_win("Hotkey Settings")
        tk.Label(win, text="New hotkey:", anchor="w", padx=16, pady=10).pack(fill="x")

        entry = tk.Entry(win, width=26)
        entry.insert(0, self._app._hotkey)
        entry.pack(padx=16, pady=(0, 4))
        tk.Label(win, text="e.g.  ctrl+space  /  ctrl+shift+f2", fg="gray", padx=16).pack(anchor="w")

        bf = tk.Frame(win)
        bf.pack(pady=(8, 12))

        def ok():
            h = entry.get().strip().lower()
            if not h:
                return
            try:
                self._app._apply_hotkey(h)
                win.destroy()
            except Exception as e:
                messagebox.showerror("Error", str(e), parent=win)

        entry.bind("<Return>", lambda _: ok())
        tk.Button(bf, text="OK", width=9, command=ok).pack(side="left", padx=4)
        tk.Button(bf, text="Cancel", width=9, command=win.destroy).pack(side="left", padx=4)
        _center(win)
        win._focus_target = entry   # picked up by _focus_tk_window after foregrounding
        entry.focus_set()
        entry.select_range(0, "end")
        win.wait_window()

    def _do_startup(self) -> None:
        win = self._make_win("Startup Settings")
        var = tk.BooleanVar(value=_is_startup_registered())

        tk.Checkbutton(
            win,
            text="Launch Voice Input when Windows starts",
            variable=var,
            padx=16, pady=14,
        ).pack(anchor="w")

        bf = tk.Frame(win)
        bf.pack(pady=(0, 12))

        def ok():
            _register_startup() if var.get() else _unregister_startup()
            win.destroy()

        tk.Button(bf, text="OK", width=9, command=ok).pack(side="left", padx=4)
        tk.Button(bf, text="Cancel", width=9, command=win.destroy).pack(side="left", padx=4)
        _center(win)
        win.wait_window()

    def _do_refine(self) -> None:
        win = self._make_win("Refine Settings")

        enabled_var = tk.BooleanVar(value=self._app._refine_enabled)
        tk.Checkbutton(
            win,
            text="文字起こしをAIで整形する",
            variable=enabled_var,
            anchor="w", padx=16,
        ).pack(fill="x", pady=(12, 4))

        tk.Label(win, text="モデル:", anchor="w", padx=16).pack(fill="x")
        model_entry = tk.Entry(win, width=40)
        model_entry.insert(0, self._app._refine_model)
        model_entry.pack(padx=16, pady=(0, 8), anchor="w")

        tk.Label(win, text="プロンプト（整形の指示）:", anchor="w", padx=16).pack(fill="x")
        text = tk.Text(win, width=56, height=9, wrap="word")
        text.insert("1.0", self._app._refine_prompt)
        text.pack(padx=16, pady=(0, 4))
        tk.Label(
            win,
            text="例: 箇条書きにまとめて / 敬語のメール文面に整えて / 英語に翻訳して",
            fg="gray", anchor="w", padx=16,
        ).pack(fill="x")

        bf = tk.Frame(win)
        bf.pack(pady=(8, 12))

        def ok():
            prompt = text.get("1.0", "end").strip()
            model = model_entry.get().strip()
            if enabled_var.get() and not prompt:
                messagebox.showerror("Error", "プロンプトを入力してください。", parent=win)
                return
            self._app._apply_refine(enabled_var.get(), prompt, model)
            win.destroy()

        tk.Button(bf, text="OK", width=9, command=ok).pack(side="left", padx=4)
        tk.Button(bf, text="Cancel", width=9, command=win.destroy).pack(side="left", padx=4)
        _center(win)
        win._focus_target = text   # picked up by _focus_tk_window after foregrounding
        text.focus_set()
        win.wait_window()


# ---- Tray icon ----

def _make_icon(state_name: str) -> Image.Image:
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.ellipse([4, 4, 60, 60], fill=TRAY_COLORS.get(state_name, TRAY_COLORS["idle"]))
    return img


# ---- Application ----

class VoiceInputApp:
    def __init__(self):
        load_dotenv()
        api_key = os.environ.get("GROQ_API_KEY")
        if not api_key:
            sys.exit("ERROR: GROQ_API_KEY not set. Copy .env.example to .env and add your key.")

        self._api_key = api_key
        self._hotkey = os.environ.get("HOTKEY", "ctrl+space")
        model = os.environ.get("WHISPER_MODEL", WHISPER_MODEL_DEFAULT)

        mic_name = self._load_mic_name()

        # ---- refinement (optional LLM post-processing) ----
        self._refine_model = os.environ.get("REFINE_MODEL", REFINE_MODEL_DEFAULT)
        self._refine_enabled = os.environ.get("REFINE_ENABLED", "").strip().lower() in (
            "1", "true", "yes", "on"
        )
        self._refine_prompt = self._load_refine_prompt()

        self._state = AppState()
        self._recorder = AudioRecorder(device=mic_name)
        self._transcriber = GroqTranscriber(api_key=api_key, model=model)
        self._refiner = GroqRefiner(api_key=api_key, model=self._refine_model)
        self._paste = PasteHandler()
        self._settings = SettingsManager(self)
        self._icon: pystray.Icon | None = None
        self._hotkey_listener: HotkeyListener | None = None
        self._hwnd: int = 0

    @staticmethod
    def _load_mic_name() -> "str | None":
        """Resolve the saved microphone to a device name.

        Prefers MICROPHONE_NAME. For backward compatibility, if only the legacy
        MICROPHONE_INDEX is present and still resolves to a real input device,
        migrate it to a name and persist it (one-time). A stale index that no
        longer points at an input device is ignored → system default.
        """
        name = os.environ.get("MICROPHONE_NAME", "").strip()
        if name:
            return name

        mic_raw = os.environ.get("MICROPHONE_INDEX", "").strip()
        try:
            idx = int(mic_raw)
        except (ValueError, TypeError):
            return None
        if idx < 0:
            return None
        try:
            info = sd.query_devices(idx, kind="input")
            migrated = info["name"]
        except Exception:
            _log(f"Legacy MICROPHONE_INDEX={mic_raw} no longer valid — using system default")
            return None
        _update_env("MICROPHONE_NAME", migrated)
        _log(f"Migrated MICROPHONE_INDEX={idx} → MICROPHONE_NAME={migrated!r}")
        return migrated

    @staticmethod
    def _load_refine_prompt() -> str:
        """Load the refinement prompt from refine_prompt.txt, or the default."""
        try:
            if REFINE_PROMPT_FILE.exists():
                text = REFINE_PROMPT_FILE.read_text("utf-8").strip()
                if text:
                    return text
        except Exception as e:
            _log(f"Could not read {REFINE_PROMPT_FILE.name}: {type(e).__name__}: {e}")
        return REFINE_PROMPT_DEFAULT

    # ---- live settings application ----

    def _apply_mic(self, device: "str | None") -> None:
        self._recorder._device = device
        _update_env("MICROPHONE_NAME", device or "")
        _log(f"Mic set to {device!r}")
        if self._icon:
            self._icon.update_menu()

    def _mic_menu_text(self) -> str:
        name = self._recorder._device
        if not name:
            return "Mic: Windowsの既定"
        return f"Mic: {_mic_label(name) or name}"

    def _toggle_refine(self, icon=None, item=None) -> None:
        """Tray toggle: enable/disable LLM refinement of the transcription."""
        self._refine_enabled = not self._refine_enabled
        _update_env("REFINE_ENABLED", "true" if self._refine_enabled else "false")
        _log(f"Refine {'enabled' if self._refine_enabled else 'disabled'}")
        if self._icon:
            self._icon.update_menu()

    def _apply_refine(self, enabled: bool, prompt: str, model: str) -> None:
        """Persist refinement settings from the dialog and apply them live."""
        self._refine_enabled = enabled
        self._refine_prompt = prompt
        if model and model != self._refine_model:
            self._refine_model = model
            self._refiner = GroqRefiner(api_key=self._api_key, model=model)
        _update_env("REFINE_ENABLED", "true" if enabled else "false")
        _update_env("REFINE_MODEL", self._refine_model)
        try:
            REFINE_PROMPT_FILE.write_text(prompt, "utf-8")
        except Exception as e:
            _log(f"Could not write {REFINE_PROMPT_FILE.name}: {type(e).__name__}: {e}")
        _log(f"Refine settings updated (enabled={enabled} model={self._refine_model!r})")
        if self._icon:
            self._icon.menu = self._build_menu()
            self._icon.update_menu()

    def _apply_hotkey(self, new_hotkey: str) -> None:
        """Stop the current HotkeyListener and start a new one for new_hotkey."""
        # Stop old listener first so it can unregister its hotkey before the
        # new listener tries to register (RegisterHotKey allows the same key
        # on different threads, but we want a clean state).
        if self._hotkey_listener is not None:
            self._hotkey_listener.stop()
            if self._hotkey_listener._thread is not None:
                self._hotkey_listener._thread.join(timeout=1.0)
        listener = HotkeyListener(new_hotkey, self._on_hotkey)
        listener.start()
        if not listener.registered:
            raise RuntimeError(
                f"RegisterHotKey failed — {new_hotkey!r} may be in use by another app"
            )
        self._hotkey_listener = listener
        self._hotkey = new_hotkey
        _update_env("HOTKEY", new_hotkey)
        _log(f"Hotkey changed to {new_hotkey!r}")
        if self._icon:
            self._icon.menu = self._build_menu()
            self._icon.update_menu()

    # ---- recording / transcription ----

    def _set_icon_state(self, state: str) -> None:
        if self._icon:
            self._icon.icon = _make_icon(state)
            self._icon.title = f"Voice Input [{state}]"

    def _on_hotkey(self) -> None:
        # Called from HotkeyListener's message-loop thread (not a hook callback).
        # Safe to take locks and spawn threads; no timeout constraints here.
        with self._state.lock:
            if self._state.is_processing:
                self._state.pending_record = True
                self._hwnd = ctypes.windll.user32.GetForegroundWindow()
                _log("Hotkey: queued (processing in progress)")
                return
            starting = not self._state.is_recording
            if starting:
                self._hwnd = ctypes.windll.user32.GetForegroundWindow()
                self._state.is_recording = True
                _log("Hotkey: START recording")
            else:
                self._state.is_recording = False
                self._state.is_processing = True
                _log("Hotkey: STOP recording → transcribe")

        if starting:
            threading.Thread(target=self._start_recording, daemon=True).start()
        else:
            threading.Thread(target=self._stop_and_transcribe, args=(self._hwnd,), daemon=True).start()

    def _start_recording(self) -> None:
        # Give immediate visual feedback before the slow InputStream.start() call.
        # Without this the icon stays gray for ~500 ms on the first press, causing
        # users to press again thinking the hotkey was missed — which immediately
        # stops the just-started recording.
        self._set_icon_state("recording")
        try:
            self._recorder.start()
            _log("Recording started")
        except Exception as e:
            _log(f"Recording start FAILED: {type(e).__name__}: {e}")
            with self._state.lock:
                self._state.is_recording = False
            self._set_icon_state("error")
            title, message, settings_uri = _describe_mic_failure(e)
            _log(f"Recording start failure cause: {title}")
            self._settings.show_error_toast(title, message, settings_uri)
            return
        # Guard against an immediate second hotkey press that already set
        # is_recording back to False before we could start the stream.
        with self._state.lock:
            if not self._state.is_recording:
                self._recorder.stop()
                self._set_icon_state("idle")
                return

    def _maybe_refine(self, text: str) -> str:
        """Run the transcription through the LLM refiner if enabled.

        Always fail-safe: on any error (or empty result) the original text is
        returned so the user never loses their dictation.
        """
        if not (self._refine_enabled and self._refine_prompt.strip()):
            return text
        try:
            refined = self._refiner.refine(text, self._refine_prompt)
            if refined:
                _log(f"Refine: {text!r} -> {refined!r}")
                return refined
            _log("Refine: empty result — keeping raw text")
        except Exception as e:
            _log(f"Refine failed ({type(e).__name__}: {e}) — keeping raw text")
        return text

    def _stop_and_transcribe(self, hwnd: int = 0) -> None:
        # Entire body is guarded by try/finally so is_processing is ALWAYS
        # reset to False, even if recorder.stop() or the API call throws.
        try:
            duration = self._recorder.estimate_duration()
            _log(f"Transcribe: duration={duration:.2f}s")
            wav_bytes = self._recorder.stop()
            self._set_icon_state("processing")

            if duration >= MIN_RECORDING_SECONDS:
                text = self._transcriber.transcribe(wav_bytes)
                _log(f"Transcribe: result={text!r}")
                if text:
                    text = self._maybe_refine(text)
                    self._paste.paste_text(text, hwnd)
            else:
                _log(f"Transcribe: skipped (too short)")
        except groq.APIError as e:
            _log(f"API error: {type(e).__name__}: {e}")
            self._set_icon_state("error")
            time.sleep(2.0)
        except Exception as e:
            _log(f"Error in transcribe: {type(e).__name__}: {e}")
            self._set_icon_state("error")
            time.sleep(2.0)
        finally:
            start_next = False
            with self._state.lock:
                self._state.is_processing = False
                if self._state.pending_record:
                    self._state.pending_record = False
                    self._state.is_recording = True
                    start_next = True
            if start_next:
                _log("Transcribe done: starting queued recording")
                threading.Thread(target=self._start_recording, daemon=True).start()
            else:
                self._set_icon_state("idle")

    # ---- device monitor ----

    def _device_monitor(self) -> None:
        """Poll for newly connected microphones every 5 s and notify the user."""
        INTERVAL = 5

        known: set[str] = set()
        try:
            with _AUDIO_LOCK:
                _refresh_audio()
                known = {name for _, name in _list_input_devices()}
        except Exception:
            pass

        while True:
            time.sleep(INTERVAL)
            # Skip refresh while recording OR processing to avoid disrupting audio state
            with self._state.lock:
                if self._state.is_recording or self._state.is_processing:
                    continue
            try:
                with _AUDIO_LOCK:
                    # The mic picker's level meters hold streams open; it
                    # re-scans by itself, so leave PortAudio alone meanwhile.
                    if self._settings.meter_active:
                        continue
                    _refresh_audio()
                    current = {name for _, name in _list_input_devices()}
            except Exception as e:
                _log(f"Device monitor: query_devices error: {e}")
                continue

            added = current - known
            if added:
                _log(f"Device monitor: new mic detected: {', '.join(added)}")
                self._settings.show_new_mic_toast(sorted(added))
            if current != known:
                known = current

    # ---- watchdog ----

    def _watchdog(self) -> None:
        """Background thread: detects and recovers from two failure modes.

        1. Stuck is_processing — if the transcription thread hangs (e.g. half-open
           TCP connection to Groq), is_processing stays True forever and every
           hotkey press is silently queued but never acted on.  We force-reset
           after STUCK_TIMEOUT seconds.

        2. Dead HotkeyListener — if the message-loop thread exits unexpectedly or
           RegisterHotKey failed silently, we restart it.
        """
        INTERVAL      = 30    # seconds between watchdog ticks
        STUCK_TIMEOUT = 90    # seconds before declaring is_processing stuck
        proc_since: float | None = None

        while True:
            time.sleep(INTERVAL)

            # Snapshot state outside lock to keep the lock brief
            with self._state.lock:
                is_proc = self._state.is_processing
                is_rec  = self._state.is_recording
                pending = self._state.pending_record

            # ---- stuck is_processing guard ----
            if is_proc:
                if proc_since is None:
                    proc_since = time.monotonic()
                elif time.monotonic() - proc_since > STUCK_TIMEOUT:
                    _log(f"Watchdog: is_processing stuck >{STUCK_TIMEOUT}s — force-resetting state")
                    with self._state.lock:
                        self._state.is_processing = False
                        self._state.pending_record = False
                    proc_since = None
                    self._set_icon_state("idle")
            else:
                proc_since = None

            # ---- HotkeyListener health check ----
            hl         = self._hotkey_listener
            alive      = hl is not None and hl.is_alive()
            registered = hl is not None and hl.registered

            _log(
                f"Watchdog: listener_alive={alive} registered={registered} "
                f"rec={is_rec} proc={is_proc} pend={pending}"
            )

            if not alive or not registered:
                _log("Watchdog: HotkeyListener dead or unregistered — restarting")
                try:
                    if hl is not None:
                        hl.stop()
                    new_listener = HotkeyListener(self._hotkey, self._on_hotkey)
                    new_listener.start()
                    self._hotkey_listener = new_listener
                    _log(
                        f"Watchdog: HotkeyListener restarted "
                        f"(registered={new_listener.registered})"
                    )
                except Exception as e:
                    _log(f"Watchdog: HotkeyListener restart FAILED: {e}")

    # ---- tray menu ----

    def _build_menu(self) -> pystray.Menu:
        hotkey = self._hotkey
        return pystray.Menu(
            pystray.MenuItem("Voice Input", action=None, enabled=False),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(f"Hotkey: {hotkey}", action=None, enabled=False),
            pystray.MenuItem(lambda item: self._mic_menu_text(), action=None, enabled=False),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Microphone...",  self._settings.show_mic_dialog),
            pystray.MenuItem("Hotkey...",      self._settings.show_hotkey_dialog),
            pystray.MenuItem("Startup...",     self._settings.show_startup_dialog),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(
                "Refine with AI",
                self._toggle_refine,
                checked=lambda item: self._refine_enabled,
            ),
            pystray.MenuItem("Refine prompt...", self._settings.show_refine_dialog),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Quit", self._on_quit),
        )

    def _on_quit(self, icon: pystray.Icon, item) -> None:
        if self._hotkey_listener is not None:
            self._hotkey_listener.stop()
        icon.stop()

    # ---- entry point ----

    def run(self) -> None:
        _log(f"Voice Input starting — hotkey={self._hotkey!r} mic={self._recorder._device!r}")

        # Mic is resolved by name at each recording start (see AudioRecorder.start),
        # so we do NOT clear the saved name here: a currently-absent device may be
        # plugged in later and will then resolve correctly. Just log what we see.
        if self._recorder._device is not None:
            idx = _resolve_input_device(self._recorder._device)
            if idx is None:
                _log(
                    f"NOTE: saved mic {self._recorder._device!r} not present at startup "
                    f"— will use system default until it reappears"
                )
            else:
                _log(f"Saved mic {self._recorder._device!r} resolved to index {idx}")

        try:
            listener = HotkeyListener(self._hotkey, self._on_hotkey)
            listener.start()
            if not listener.registered:
                raise RuntimeError(
                    f"RegisterHotKey failed — {self._hotkey!r} may be in use by another app"
                )
            self._hotkey_listener = listener
            _log("HotkeyListener started OK")
        except Exception as e:
            _log(f"FATAL: Failed to register hotkey: {e}")
            sys.exit(f"ERROR: Failed to register hotkey ({self._hotkey}): {e}")

        threading.Thread(target=self._watchdog, daemon=True, name="Watchdog").start()
        _log("Watchdog started")

        threading.Thread(target=self._device_monitor, daemon=True, name="DeviceMonitor").start()
        _log("DeviceMonitor started")

        self._icon = pystray.Icon(
            name="voiceinput",
            icon=_make_icon("idle"),
            title="Voice Input [idle]",
            menu=self._build_menu(),
        )
        self._icon.run()


if __name__ == "__main__":
    VoiceInputApp().run()
