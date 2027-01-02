"""Windows audio control (pycaw) + pure digital silence keep-alive (winmm.dll)."""
from __future__ import annotations

import ctypes
from ctypes import wintypes as wt
import logging
import math
import os
import struct
import threading
from typing import Any

from desklink.backends.base import AudioState

log = logging.getLogger("desklink.win.audio")


class _WAVEFORMATEX(ctypes.Structure):
    _fields_ = [
        ("wFormatTag", wt.WORD), ("nChannels", wt.WORD), ("nSamplesPerSec", wt.DWORD),
        ("nAvgBytesPerSec", wt.DWORD), ("nBlockAlign", wt.WORD), ("wBitsPerSample", wt.WORD),
        ("cbSize", wt.WORD),
    ]


class _WAVEHDR(ctypes.Structure):
    _fields_ = [
        ("lpData", ctypes.c_char_p), ("dwBufferLength", wt.DWORD), ("dwBytesRecorded", wt.DWORD),
        ("dwUser", ctypes.c_size_t), ("dwFlags", wt.DWORD), ("dwLoops", wt.DWORD),
        ("lpNext", ctypes.c_void_p), ("reserved", ctypes.c_size_t),
    ]


class WindowsAudio:
    def __init__(self, cfg: dict) -> None:
        self.cfg = cfg
        self._ka_lock = threading.Lock()
        self._ka_state: dict[str, Any] = {"hwo": None, "hdr": None, "buf": None, "dev_id": None}

    def start_keepalive(self) -> None:
        with self._ka_lock:
            if self._ka_state["hwo"] is not None:
                return
            try:
                winmm = ctypes.windll.winmm
                sr = 48000
                wfx = _WAVEFORMATEX(
                    wFormatTag=1, nChannels=2, nSamplesPerSec=sr,
                    nAvgBytesPerSec=sr * 4, nBlockAlign=4, wBitsPerSample=16, cbSize=0,
                )
                hwo = ctypes.c_void_p()
                if winmm.waveOutOpen(ctypes.byref(hwo), 0xFFFFFFFF, ctypes.byref(wfx), 0, 0, 0) != 0:
                    return
                # Inaudible -69 dBFS 20 kHz tone defeats hardware DAC/amp zero-detect auto-mute
                n_frames = sr // 4
                raw = bytearray(n_frames * 4)
                two_pi_f = 2.0 * math.pi * 20000.0 / sr
                for i in range(n_frames):
                    s = int(round(12.0 * math.sin(two_pi_f * i)))
                    struct.pack_into("<hh", raw, i * 4, s, s)
                buf = ctypes.create_string_buffer(bytes(raw), len(raw))
                hdr = _WAVEHDR(
                    lpData=ctypes.cast(buf, ctypes.c_char_p),
                    dwBufferLength=len(raw),
                    dwFlags=0,
                    dwLoops=0xFFFFFFFF,
                )
                if winmm.waveOutPrepareHeader(hwo, ctypes.byref(hdr), ctypes.sizeof(hdr)) != 0:
                    winmm.waveOutClose(hwo)
                    return
                hdr.dwFlags |= 0x00000004 | 0x00000008  # WHDR_BEGINLOOP | WHDR_ENDLOOP
                if winmm.waveOutWrite(hwo, ctypes.byref(hdr), ctypes.sizeof(hdr)) != 0:
                    winmm.waveOutUnprepareHeader(hwo, ctypes.byref(hdr), ctypes.sizeof(hdr))
                    winmm.waveOutClose(hwo)
                    return
                self._ka_state.update({"hwo": hwo, "hdr": hdr, "buf": buf})
                log.info("Audio keep-alive active (inaudible -69 dBFS 20 kHz @ 48 kHz)")
            except Exception as ex:
                log.warning("Audio keep-alive error: %s", ex)

    def stop_keepalive(self) -> None:
        with self._ka_lock:
            hwo = self._ka_state["hwo"]
            hdr = self._ka_state["hdr"]
            if hwo is None:
                return
            try:
                winmm = ctypes.windll.winmm
                winmm.waveOutReset(hwo)
                if hdr is not None:
                    winmm.waveOutUnprepareHeader(hwo, ctypes.byref(hdr), ctypes.sizeof(hdr))
                winmm.waveOutClose(hwo)
            except Exception:
                pass
            self._ka_state["hwo"] = None
            self._ka_state["hdr"] = None
            self._ka_state["buf"] = None

    def get_state(self) -> AudioState:
        try:
            from comtypes import CoInitialize
            from pycaw.pycaw import AudioUtilities

            CoInitialize()
            dev = AudioUtilities.GetSpeakers()
            try:
                cur_id = getattr(dev, "id", None)
                if cur_id and self._ka_state.get("dev_id") is None:
                    self._ka_state["dev_id"] = cur_id
                elif cur_id and self._ka_state.get("dev_id") != cur_id:
                    self._ka_state["dev_id"] = cur_id
                    if self.cfg.get("audio_keepalive", True):
                        self.stop_keepalive()
                        self.start_keepalive()
            except Exception:
                pass
            ep = dev.EndpointVolume
            vol = round(ep.GetMasterVolumeLevelScalar() * 100)
            muted = bool(ep.GetMute())
            playing = False
            try:
                my_pid = os.getpid()
                for sess in AudioUtilities.GetAllSessions():
                    if sess.State == 1:
                        if sess.Process and sess.Process.pid == my_pid:
                            continue
                        playing = True
                        break
            except Exception:
                pass
            return AudioState(volume=vol, muted=muted, playing=playing)
        except Exception as ex:
            log.debug("Audio read error: %s", ex)
            return AudioState()

    def set_volume(self, pct: int) -> None:
        try:
            from comtypes import CoInitialize
            from pycaw.pycaw import AudioUtilities

            CoInitialize()
            pct = max(0, min(100, int(round(float(pct)))))
            dev = AudioUtilities.GetSpeakers()
            dev.EndpointVolume.SetMasterVolumeLevelScalar(pct / 100.0, None)
        except Exception as ex:
            log.error("Set volume error: %s", ex)

    def set_mute(self, mute: bool) -> None:
        try:
            from comtypes import CoInitialize
            from pycaw.pycaw import AudioUtilities

            CoInitialize()
            dev = AudioUtilities.GetSpeakers()
            dev.EndpointVolume.SetMute(1 if mute else 0, None)
        except Exception as ex:
            log.error("Set mute error: %s", ex)
