"""Home Assistant Voice Satellite (Output TTS announcements + Input Mic -> HA Assist WebSocket).

Zero overhead when disabled (`voice_tts_enabled == False and voice_assist_enabled == False`).
- Cross-platform audio device listing (output & input) with built-in refresh support.
- Output test chime & HA announcement/TTS URL playback on the chosen output device.
- Live microphone VU-meter test (Linux `parec` / Windows `winmm` or `sounddevice`).
- Native HA WebSocket API (`assist_pipeline/pipeline/list` + `assist_pipeline/run`):
  no extra ports, no Wyoming add-on needed — uses HA URL + Long-Lived Access Token.
"""
from __future__ import annotations

import base64
import json
import logging
import math
import os
import shutil
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

from desklink.sound_gen import get_preset_wav
from desklink.state import AppState

log = logging.getLogger("desklink.voice")

REFRESH_OPTION_LABEL = "↻ Odśwież listę"


@dataclass(frozen=True)
class AudioDevice:
    id: str
    name: str
    is_input: bool


def list_audio_devices(is_input: bool = False) -> list[AudioDevice]:
    """Enumerate system audio output or input devices with zero heavy dependencies."""
    devices: list[AudioDevice] = []
    if sys.platform != "win32":
        pactl = shutil.which("pactl")
        if pactl:
            kind = "sources" if is_input else "sinks"
            try:
                env = os.environ.copy()
                env["LC_ALL"] = "C"
                env["LANG"] = "C"
                r = subprocess.run([pactl, "list", kind], capture_output=True, text=True, timeout=2.5, check=False, env=env)
                cur_name = ""
                cur_desc = ""
                for line in r.stdout.splitlines():
                    s = line.strip()
                    if s.startswith("Name:"):
                        cur_name = s.split(":", 1)[1].strip()
                    elif s.startswith("Description:"):
                        cur_desc = s.split(":", 1)[1].strip()
                        if cur_name and not (is_input and cur_name.endswith(".monitor")):
                            devices.append(AudioDevice(id=cur_name, name=cur_desc or cur_name, is_input=is_input))
                        cur_name = ""
                        cur_desc = ""
            except Exception as ex:
                log.debug("pactl list %s error: %s", kind, ex)
    else:
        # Windows: enumerate via PowerShell Win32_SoundDevice / pycaw / winmm
        try:
            import ctypes
            from ctypes import wintypes

            winmm = ctypes.windll.winmm
            if is_input:
                class WAVEINCAPSW(ctypes.Structure):
                    _fields_ = [
                        ("wMid", wintypes.WORD),
                        ("wPid", wintypes.WORD),
                        ("vDriverVersion", wintypes.UINT),
                        ("szPname", wintypes.WCHAR * 32),
                        ("dwFormats", wintypes.DWORD),
                        ("wChannels", wintypes.WORD),
                        ("wReserved1", wintypes.WORD),
                    ]
                n = winmm.waveInGetNumDevs()
                for i in range(n):
                    caps = WAVEINCAPSW()
                    if winmm.waveInGetDevCapsW(i, ctypes.byref(caps), ctypes.sizeof(caps)) == 0:
                        devices.append(AudioDevice(id=str(i), name=caps.szPname.strip() or f"Mikrofon {i}", is_input=True))
            else:
                class WAVEOUTCAPSW(ctypes.Structure):
                    _fields_ = [
                        ("wMid", wintypes.WORD),
                        ("wPid", wintypes.WORD),
                        ("vDriverVersion", wintypes.UINT),
                        ("szPname", wintypes.WCHAR * 32),
                        ("dwFormats", wintypes.DWORD),
                        ("wChannels", wintypes.WORD),
                        ("wReserved1", wintypes.WORD),
                        ("dwSupport", wintypes.DWORD),
                    ]
                n = winmm.waveOutGetNumDevs()
                for i in range(n):
                    caps = WAVEOUTCAPSW()
                    if winmm.waveOutGetDevCapsW(i, ctypes.byref(caps), ctypes.sizeof(caps)) == 0:
                        devices.append(AudioDevice(id=str(i), name=caps.szPname.strip() or f"Wyjście {i}", is_input=False))
        except Exception as ex:
            log.debug("Windows winmm enum error: %s", ex)
    return devices


def _play_win_wav_on_device(wav_path: Path, dev_num: int) -> bool:
    """Play a PCM WAV file on a specific Windows WinMM output device index."""
    try:
        import ctypes
        from ctypes import wintypes
        import wave

        with wave.open(str(wav_path), "rb") as wf:
            n_ch = wf.getnchannels()
            samp_w = wf.getsampwidth()
            rate = wf.getframerate()
            pcm = wf.readframes(wf.getnframes())
        if not pcm:
            return True

        class WAVEFORMATEX(ctypes.Structure):
            _fields_ = [
                ("wFormatTag", wintypes.WORD),
                ("nChannels", wintypes.WORD),
                ("nSamplesPerSec", wintypes.DWORD),
                ("nAvgBytesPerSec", wintypes.DWORD),
                ("nBlockAlign", wintypes.WORD),
                ("wBitsPerSample", wintypes.WORD),
                ("cbSize", wintypes.WORD),
            ]

        class WAVEHDR(ctypes.Structure):
            _fields_ = [
                ("lpData", ctypes.c_char_p),
                ("dwBufferLength", wintypes.DWORD),
                ("dwBytesRecorded", wintypes.DWORD),
                ("dwUser", ctypes.c_void_p),
                ("dwFlags", wintypes.DWORD),
                ("dwLoops", wintypes.DWORD),
                ("lpNext", ctypes.c_void_p),
                ("reserved", ctypes.c_void_p),
            ]

        winmm = ctypes.windll.winmm
        hwo = wintypes.HANDLE()
        block_align = n_ch * samp_w
        wfx = WAVEFORMATEX(1, n_ch, rate, rate * block_align, block_align, samp_w * 8, 0)
        if winmm.waveOutOpen(ctypes.byref(hwo), dev_num, ctypes.byref(wfx), 0, 0, 0) != 0:
            return False
        try:
            buf = ctypes.create_string_buffer(pcm)
            hdr = WAVEHDR()
            hdr.lpData = ctypes.cast(buf, ctypes.c_char_p)
            hdr.dwBufferLength = len(pcm)
            winmm.waveOutPrepareHeader(hwo, ctypes.byref(hdr), ctypes.sizeof(hdr))
            winmm.waveOutWrite(hwo, ctypes.byref(hdr), ctypes.sizeof(hdr))
            dur = len(pcm) / max(1, rate * block_align)
            deadline = time.monotonic() + dur + 2.0
            while not (hdr.dwFlags & 0x00000001) and time.monotonic() < deadline:
                time.sleep(0.015)
            winmm.waveOutReset(hwo)
            winmm.waveOutUnprepareHeader(hwo, ctypes.byref(hdr), ctypes.sizeof(hdr))
            return True
        finally:
            winmm.waveOutClose(hwo)
    except Exception as ex:
        log.debug("_play_win_wav_on_device fallback: %s", ex)
        return False


def play_wav_on_device(wav_path: Path, output_device_id: str = "") -> bool:
    """Play a WAV/MP3/OGG file on the selected output device (or system default)."""
    if not wav_path.is_file():
        return False
    try:
        if sys.platform != "win32":
            from desklink.config import clean_subprocess_env
            env = clean_subprocess_env()
            # Prefer ffmpeg -> paplay pipe on Linux: handles MP3/WAV/OGG/FLAC uniformly,
            # adds 450ms trailing silence, and paplay properly drains PipeWire/ALSA buffers
            # (unlike ffplay -autoexit which cuts off the last 300-700ms).
            if shutil.which("ffmpeg") and shutil.which("paplay"):
                pa_cmd = ["paplay"]
                if output_device_id:
                    pa_cmd.extend(["--device", output_device_id])
                ff_cmd = [
                    "ffmpeg", "-nostdin", "-loglevel", "error",
                    "-i", str(wav_path),
                    "-af", "apad=pad_dur=0.45",
                    "-f", "wav", "pipe:1",
                ]
                ff_proc = subprocess.Popen(ff_cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env)
                pa_proc = subprocess.Popen(pa_cmd, stdin=ff_proc.stdout, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)
                if ff_proc.stdout:
                    ff_proc.stdout.close()
                try:
                    pa_proc.wait(timeout=120)
                    ff_proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pa_proc.kill()
                    ff_proc.kill()
                    pa_proc.wait(timeout=2)
                    ff_proc.wait(timeout=2)
                return pa_proc.returncode == 0
            if shutil.which("paplay") and wav_path.suffix.lower() in (".wav", ".ogg", ".flac"):
                cmd = ["paplay"]
                if output_device_id:
                    cmd.extend(["--device", output_device_id])
                cmd.append(str(wav_path))
                r = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=120, env=env, check=False)
                return r.returncode == 0
            if shutil.which("mpv"):
                cmd = ["mpv", "--no-video", "--really-quiet"]
                if output_device_id:
                    cmd.append(f"--audio-device=pulse/{output_device_id}")
                cmd.append(str(wav_path))
                r = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=120, env=env, check=False)
                if r.returncode == 0:
                    return True
            if shutil.which("ffplay"):
                if output_device_id:
                    env["PULSE_SINK"] = output_device_id
                r = subprocess.run(
                    ["ffplay", "-nodisp", "-autoexit", "-loglevel", "quiet", str(wav_path)],
                    env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=120, check=False,
                )
                return r.returncode == 0
            if shutil.which("pw-play"):
                cmd = ["pw-play"]
                if output_device_id:
                    cmd.extend(["--target", output_device_id])
                cmd.append(str(wav_path))
                r = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=120, env=env, check=False)
                return r.returncode == 0
        else:
            if wav_path.suffix.lower() == ".wav":
                if output_device_id and str(output_device_id).isdigit():
                    if _play_win_wav_on_device(wav_path, int(output_device_id)):
                        return True
                import winsound
                winsound.PlaySound(str(wav_path), winsound.SND_FILENAME)
                return True
            # Native Windows WinMM MCI playback for MP3 / M4A (zero extra dependencies!)
            import ctypes
            winmm = ctypes.windll.winmm
            alias = f"dl_tts_{os.getpid()}_{int(time.monotonic() * 1000) % 100000}"
            pstr = str(wav_path).replace('"', "")
            rc = winmm.mciSendStringW(f'open "{pstr}" type mpegvideo alias {alias}', None, 0, None)
            if rc == 0:
                winmm.mciSendStringW(f"play {alias} wait", None, 0, None)
                winmm.mciSendStringW(f"close {alias}", None, 0, None)
                return True
            return False
    except Exception as ex:
        log.warning("play_wav_on_device error: %s", ex)
    return False


def _detect_audio_ext(url: str, content_type: str, data: bytes) -> str:
    """Detect real audio extension from magic bytes, HTTP Content-Type, or URL suffix."""
    if data.startswith(b"RIFF") and b"WAVE" in data[:16]:
        return ".wav"
    if data.startswith(b"OggS"):
        return ".ogg"
    if data.startswith(b"fLaC"):
        return ".flac"
    if data.startswith(b"ID3") or (len(data) >= 2 and data[0] == 0xFF and (data[1] & 0xE0) == 0xE0):
        return ".mp3"
    ct = (content_type or "").lower()
    if "mpeg" in ct or "mp3" in ct:
        return ".mp3"
    if "ogg" in ct:
        return ".ogg"
    if "flac" in ct:
        return ".flac"
    if "wav" in ct:
        return ".wav"
    ext = Path(urllib.parse.urlparse(url).path).suffix.lower()
    return ext if ext in (".wav", ".mp3", ".ogg", ".flac", ".m4a") else ".mp3"


def play_audio_url(url: str, output_device_id: str = "", ha_url: str = "", ha_token: str = "") -> bool:
    """Download an audio URL (relative to ha_url if needed) and play it on output_device_id."""
    full_url = (url or "").strip()
    if not full_url:
        return False
    if full_url.startswith("/") and ha_url:
        full_url = ha_url.rstrip("/") + full_url
    headers = {}
    if ha_token and ha_url and full_url.startswith(ha_url.rstrip("/")):
        headers["Authorization"] = f"Bearer {ha_token}"
    tmp_path = None
    try:
        req = urllib.request.Request(full_url, headers=headers)
        with urllib.request.urlopen(req, timeout=30) as resp:
            ctype = resp.headers.get("Content-Type", "")
            data = resp.read(15 * 1024 * 1024)
        ext = _detect_audio_ext(full_url, ctype, data)
        log.info("Playing TTS audio (%s, %d bytes, out=%s)", ext, len(data), output_device_id or "default")
        with tempfile.NamedTemporaryFile(prefix="desklink_tts_", suffix=ext, delete=False) as tf:
            tf.write(data)
            tmp_path = Path(tf.name)
        return play_wav_on_device(tmp_path, output_device_id)
    except Exception as ex:
        log.warning("play_audio_url failed (%s): %s", full_url, ex)
        return False
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except Exception:
                pass


class _WinMicRecorder:
    """Pure-ctypes WinMM 16kHz mono 16-bit PCM microphone recorder for Windows (0 extra deps)."""

    def __init__(self, device_id: str = "", chunk_ms: int = 80) -> None:
        import ctypes
        from ctypes import wintypes

        self._ctypes = ctypes
        self._winmm = ctypes.windll.winmm
        self._hwi = wintypes.HANDLE()
        self._chunk_bytes = int(16000 * 2 * chunk_ms / 1000)
        dev_num = int(device_id) if str(device_id).isdigit() else 0xFFFFFFFF  # WAVE_MAPPER

        class WAVEFORMATEX(ctypes.Structure):
            _fields_ = [
                ("wFormatTag", wintypes.WORD),
                ("nChannels", wintypes.WORD),
                ("nSamplesPerSec", wintypes.DWORD),
                ("nAvgBytesPerSec", wintypes.DWORD),
                ("nBlockAlign", wintypes.WORD),
                ("wBitsPerSample", wintypes.WORD),
                ("cbSize", wintypes.WORD),
            ]

        class WAVEHDR(ctypes.Structure):
            _fields_ = [
                ("lpData", ctypes.c_char_p),
                ("dwBufferLength", wintypes.DWORD),
                ("dwBytesRecorded", wintypes.DWORD),
                ("dwUser", ctypes.c_void_p),
                ("dwFlags", wintypes.DWORD),
                ("dwLoops", wintypes.DWORD),
                ("lpNext", ctypes.c_void_p),
                ("reserved", ctypes.c_void_p),
            ]

        self._WAVEHDR = WAVEHDR
        wfx = WAVEFORMATEX(1, 1, 16000, 32000, 2, 16, 0)
        res = self._winmm.waveInOpen(ctypes.byref(self._hwi), dev_num, ctypes.byref(wfx), 0, 0, 0)
        if res != 0:
            raise OSError(f"waveInOpen failed (err={res})")

        # Use a 3-buffer ring so audio capture is continuous with zero gaps between chunks
        self._ring: list[tuple[Any, Any]] = []
        self._ring_idx = 0
        self._closed = False
        for _ in range(3):
            buf = ctypes.create_string_buffer(self._chunk_bytes)
            hdr = WAVEHDR()
            hdr.lpData = ctypes.cast(buf, ctypes.c_char_p)
            hdr.dwBufferLength = self._chunk_bytes
            self._winmm.waveInPrepareHeader(self._hwi, ctypes.byref(hdr), ctypes.sizeof(hdr))
            self._winmm.waveInAddBuffer(self._hwi, ctypes.byref(hdr), ctypes.sizeof(hdr))
            self._ring.append((buf, hdr))
        self._winmm.waveInStart(self._hwi)

    def read_chunk(self) -> bytes:
        if self._closed or not self._ring:
            return b""
        c = self._ctypes
        buf, hdr = self._ring[self._ring_idx]
        deadline = time.monotonic() + 1.0
        while not (hdr.dwFlags & 0x00000001) and time.monotonic() < deadline:  # WHDR_DONE
            time.sleep(0.005)
        if not (hdr.dwFlags & 0x00000001):
            # Timed out (e.g. mic unplugged) — reset driver before unpreparing to prevent DMA into freed memory
            self.close()
            return b""
        data = buf.raw[: int(hdr.dwBytesRecorded)]
        hdr.dwFlags &= ~0x00000001
        hdr.dwBytesRecorded = 0
        self._winmm.waveInAddBuffer(self._hwi, c.byref(hdr), c.sizeof(hdr))
        self._ring_idx = (self._ring_idx + 1) % len(self._ring)
        return data

    def close(self) -> None:
        if getattr(self, "_closed", False):
            return
        self._closed = True
        c = self._ctypes
        try:
            self._winmm.waveInStop(self._hwi)
            self._winmm.waveInReset(self._hwi)
            for _buf, hdr in getattr(self, "_ring", []):
                try:
                    self._winmm.waveInUnprepareHeader(self._hwi, c.byref(hdr), c.sizeof(hdr))
                except Exception:
                    pass
            self._winmm.waveInClose(self._hwi)
        except Exception:
            pass
        self._ring = []


# ---------------------------------------------------------------------------
# Pure-Python minimal WebSocket client (zero extra pip dependencies!)
# ---------------------------------------------------------------------------
class _SimpleWebSocket:
    """RFC 6455 minimal synchronous WebSocket client for Home Assistant /api/websocket."""

    def __init__(self, url: str, timeout: float = 10.0) -> None:
        parsed = urllib.parse.urlparse(url)
        use_tls = parsed.scheme == "wss"
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or (443 if use_tls else 80)
        path = parsed.path or "/api/websocket"
        if parsed.query:
            path += "?" + parsed.query

        raw = socket.create_connection((host, port), timeout=timeout)
        if use_tls:
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            self.sock = ctx.wrap_socket(raw, server_hostname=host)
        else:
            self.sock = raw
        self.sock.settimeout(timeout)

        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self.sock.sendall(req.encode("ascii"))
        hdr = b""
        while b"\r\n\r\n" not in hdr:
            chunk = self.sock.recv(1024)
            if not chunk:
                raise ConnectionError("WebSocket handshake closed")
            hdr += chunk
        if b"101" not in hdr.splitlines()[0]:
            raise ConnectionError(f"WebSocket upgrade rejected: {hdr.splitlines()[0]!r}")
        self._buf = hdr.split(b"\r\n\r\n", 1)[1]

    def _read_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self.sock.recv(max(4096, n - len(self._buf)))
            if not chunk:
                raise ConnectionError("WebSocket EOF")
            self._buf += chunk
        out = self._buf[:n]
        self._buf = self._buf[n:]
        return out

    def send_frame(self, payload: bytes, opcode: int = 0x1) -> None:
        mask = os.urandom(4)
        n = len(payload)
        header = bytearray([0x80 | opcode])
        if n < 126:
            header.append(0x80 | n)
        elif n < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", n))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", n))
        header.extend(mask)
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        self.sock.sendall(bytes(header) + masked)

    def send_json(self, obj: dict) -> None:
        self.send_frame(json.dumps(obj).encode("utf-8"), opcode=0x1)

    def send_binary(self, data: bytes) -> None:
        self.send_frame(data, opcode=0x2)

    def recv_json(self) -> Optional[dict]:
        while True:
            b1, b2 = self._read_exact(2)
            opcode = b1 & 0x0F
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._read_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._read_exact(8))[0]
            payload = self._read_exact(length)
            if opcode == 0x8:
                return None
            if opcode == 0x9:
                self.send_frame(payload, opcode=0xA)
                continue
            if opcode == 0x1:
                return json.loads(payload.decode("utf-8", errors="ignore"))

    def close(self) -> None:
        try:
            self.sock.close()
        except Exception:
            pass


def _ha_ws_url(ha_url: str) -> str:
    u = (ha_url or "").strip().rstrip("/")
    if not u:
        return ""
    if u.startswith("https://"):
        return "wss://" + u[len("https://"):] + "/api/websocket"
    if u.startswith("http://"):
        return "ws://" + u[len("http://"):] + "/api/websocket"
    return f"ws://{u}/api/websocket"


def fetch_ha_assist_pipelines(ha_url: str, ha_token: str) -> tuple[bool, list[dict[str, str]], str]:
    """Fetch available Assist pipelines from Home Assistant via WebSocket API."""
    ws_url = _ha_ws_url(ha_url)
    if not ws_url or not (ha_token or "").strip():
        return (False, [], "Podaj URL Home Assistanta i Token w zakładce Ogólne i HA")
    ws = None
    try:
        ws = _SimpleWebSocket(ws_url, timeout=6.0)
        hello = ws.recv_json()
        if not hello or hello.get("type") != "auth_required":
            return (False, [], "Nieoczekiwana odpowiedź serwera HA")
        ws.send_json({"type": "auth", "access_token": ha_token.strip()})
        auth = ws.recv_json()
        if not auth or auth.get("type") != "auth_ok":
            return (False, [], "Błędny Token Home Assistanta")
        ws.send_json({"id": 1, "type": "assist_pipeline/pipeline/list"})
        res = ws.recv_json()
        if not res or not res.get("success"):
            return (False, [], "Nie udało się pobrać listy Asystentów z HA")
        result = res.get("result") or {}
        pref = result.get("preferred_pipeline", "")
        pipes = []
        for p in result.get("pipelines", []):
            pid = str(p.get("id", ""))
            name = str(p.get("name", pid))
            if pid == pref:
                name += " (domyślny)"
            pipes.append({"id": pid, "name": name})
        return (True, pipes, f"Pobrano {len(pipes)} asystentów z HA")
    except Exception as ex:
        return (False, [], f"Błąd połączenia z HA: {ex}")
    finally:
        if ws is not None:
            ws.close()


def measure_mic_level_rms(pcm_bytes: bytes) -> float:
    """Return normalized 0.0..1.0 RMS microphone level from 16-bit signed LE PCM."""
    if len(pcm_bytes) < 4:
        return 0.0
    count = len(pcm_bytes) // 2
    samples = struct.unpack(f"<{count}h", pcm_bytes[: count * 2])
    mean_sq = sum(s * s for s in samples) / max(1, count)
    rms = math.sqrt(mean_sq) / 32768.0
    return min(1.0, rms * 6.5)


class HaVoiceManager:
    """Manages HA TTS announcements and Push-to-Talk HA Assist (RMB on tray icon)."""

    def __init__(
        self,
        cfg: dict,
        state: AppState,
        on_ui_refresh: Callable[[], None],
    ) -> None:
        self.cfg = cfg
        self.state = state
        self._on_ui_refresh = on_ui_refresh
        self._busy_lock = threading.Lock()
        self._mic_test_stop = threading.Event()

    @property
    def assist_enabled(self) -> bool:
        return bool(
            self.cfg.get("voice_assist_enabled", False)
            and str(self.cfg.get("ha_url") or "").strip()
            and str(self.cfg.get("ha_token") or "").strip()
        )

    @property
    def tts_enabled(self) -> bool:
        return bool(self.cfg.get("voice_tts_enabled", False))

    def play_test_output(self, device_id: str = "") -> bool:
        wav = get_preset_wav("chime")
        if not wav:
            return False
        tmp = None
        try:
            with tempfile.NamedTemporaryFile(prefix="desklink_outtest_", suffix=".wav", delete=False) as tf:
                tf.write(wav)
                tmp = Path(tf.name)
            return play_wav_on_device(tmp, device_id or str(self.cfg.get("voice_output_device") or ""))
        finally:
            if tmp:
                tmp.unlink(missing_ok=True)

    def handle_announce_url(self, payload: str) -> bool:
        """Play a TTS / announcement URL from Home Assistant on the configured output device."""
        if not self.tts_enabled:
            return False
        if self.state.get("notifications_muted", False):
            log.info("Skipping HA voice announcement (notifications muted)")
            return False
        url = payload.strip()
        if url.startswith("{"):
            try:
                obj = json.loads(url)
                url = str(obj.get("url") or obj.get("media_content_id") or "").strip()
            except Exception:
                pass
        return play_audio_url(
            url,
            output_device_id=str(self.cfg.get("voice_output_device") or ""),
            ha_url=str(self.cfg.get("ha_url") or ""),
            ha_token=str(self.cfg.get("ha_token") or ""),
        )

    def start_mic_vu_test(
        self,
        input_device_id: str,
        on_level: Callable[[float], None],
        duration: float = 6.0,
    ) -> None:
        """Stream live microphone RMS level (0.0..1.0) to UI VU-meter for `duration` seconds."""
        self._mic_test_stop.clear()

        def _worker() -> None:
            deadline = time.monotonic() + duration
            proc = None
            try:
                if sys.platform != "win32" and shutil.which("parec"):
                    cmd = [
                        "parec",
                        "--format=s16le",
                        "--rate=16000",
                        "--channels=1",
                        "--latency-msec=25",
                        "--process-time-msec=20",
                    ]
                    if input_device_id:
                        cmd.extend(["--device", input_device_id])
                    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
                    while not self._mic_test_stop.is_set() and time.monotonic() < deadline:
                        chunk = proc.stdout.read(1280) if proc.stdout else b""
                        if not chunk:
                            break
                        on_level(measure_mic_level_rms(chunk))
                elif sys.platform == "win32":
                    wrec = _WinMicRecorder(input_device_id, chunk_ms=50)
                    try:
                        while not self._mic_test_stop.is_set() and time.monotonic() < deadline:
                            chunk = wrec.read_chunk()
                            if not chunk:
                                break
                            on_level(measure_mic_level_rms(chunk))
                    finally:
                        wrec.close()
                else:
                    on_level(0.0)
            except Exception as ex:
                log.debug("Mic VU test error: %s", ex)
            finally:
                if proc is not None:
                    try:
                        proc.terminate()
                    except Exception:
                        pass
                on_level(0.0)

        threading.Thread(target=_worker, daemon=True, name="DeskLinkMicVU").start()

    def stop_mic_vu_test(self) -> None:
        self._mic_test_stop.set()

    def trigger_assist_listen(self) -> None:
        """Record a voice command from the selected mic, send to HA Assist WebSocket, and play TTS reply."""
        if not self.assist_enabled:
            return
        if not self._busy_lock.acquire(blocking=False):
            return

        def _worker() -> None:
            ws = None
            rec_proc = None
            try:
                log.info("HA Assist: starting voice session (pipeline=%s)", self.cfg.get("voice_pipeline_id") or "default")
                self.state["voice_listening"] = True
                self._on_ui_refresh()
                # Subtle start chime
                self.play_test_output()

                ws_url = _ha_ws_url(str(self.cfg.get("ha_url") or ""))
                token = str(self.cfg.get("ha_token") or "").strip()
                ws = _SimpleWebSocket(ws_url, timeout=35.0)
                if (ws.recv_json() or {}).get("type") != "auth_required":
                    return
                ws.send_json({"type": "auth", "access_token": token})
                if (ws.recv_json() or {}).get("type") != "auth_ok":
                    return

                run_msg: dict[str, Any] = {
                    "id": 2,
                    "type": "assist_pipeline/run",
                    "start_stage": "stt",
                    "end_stage": "tts",
                    "input": {"sample_rate": 16000},
                }
                pid = str(self.cfg.get("voice_pipeline_id") or "").strip()
                if pid:
                    run_msg["pipeline"] = pid
                ws.send_json(run_msg)

                handler_id = None
                for _ in range(5):
                    ev = ws.recv_json()
                    if not ev:
                        break
                    if ev.get("type") == "event" and (ev.get("event") or {}).get("type") == "run-start":
                        handler_id = ((ev["event"].get("data") or {}).get("runner_data") or {}).get("stt_binary_handler_id")
                        break
                if handler_id is None:
                    return

                # Record 16kHz mono PCM for up to 6s (stops early after 1.3s of silence once speech heard)
                def _stream_chunks(read_chunk: Callable[[], bytes]) -> None:
                    heard_speech = False
                    silent_chunks = 0
                    for _ in range(60):  # max 6 seconds (100ms chunks)
                        chunk = read_chunk()
                        if not chunk:
                            break
                        ws.send_binary(bytes([int(handler_id)]) + chunk)
                        if measure_mic_level_rms(chunk) > 0.08:
                            heard_speech = True
                            silent_chunks = 0
                        elif heard_speech:
                            silent_chunks += 1
                            if silent_chunks >= 13:
                                break
                    ws.send_binary(bytes([int(handler_id)]))

                mic_id = str(self.cfg.get("voice_input_device") or "").strip()
                if sys.platform != "win32" and shutil.which("parec"):
                    cmd = ["parec", "--format=s16le", "--rate=16000", "--channels=1", "--latency-msec=25", "--process-time-msec=20"]
                    if mic_id:
                        cmd.extend(["--device", mic_id])
                    rec_proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
                    _stream_chunks(lambda: rec_proc.stdout.read(3200) if rec_proc and rec_proc.stdout else b"")
                    rec_proc.terminate()
                    rec_proc = None
                elif sys.platform == "win32":
                    wrec = _WinMicRecorder(mic_id, chunk_ms=100)
                    try:
                        _stream_chunks(wrec.read_chunk)
                    finally:
                        wrec.close()

                self.state["voice_listening"] = False
                self._on_ui_refresh()

                # Wait for TTS URL in pipeline events
                tts_url = ""
                for _ in range(25):
                    ev = ws.recv_json()
                    if not ev:
                        break
                    if ev.get("type") == "event":
                        et = (ev.get("event") or {}).get("type")
                        edata = (ev.get("event") or {}).get("data") or {}
                        if et == "tts-end":
                            tts_url = str((edata.get("tts_output") or {}).get("url") or "")
                        elif et == "error":
                            log.warning("HA Assist pipeline error: %s", edata)
                            break
                        elif et == "run-end":
                            break
                if tts_url:
                    log.info("HA Assist: playing TTS reply")
                    play_audio_url(
                        tts_url,
                        output_device_id=str(self.cfg.get("voice_output_device") or ""),
                        ha_url=str(self.cfg.get("ha_url") or ""),
                        ha_token=token,
                    )
            except Exception as ex:
                log.warning("HA Assist voice session failed: %s", ex)
            finally:
                if rec_proc is not None:
                    try:
                        rec_proc.terminate()
                    except Exception:
                        pass
                if ws is not None:
                    ws.close()
                self.state["voice_listening"] = False
                self._on_ui_refresh()
                try:
                    self._busy_lock.release()
                except RuntimeError:
                    pass

        threading.Thread(target=_worker, daemon=True, name="DeskLinkAssist").start()
