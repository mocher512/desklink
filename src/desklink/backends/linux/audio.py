"""Linux PipeWire / PulseAudio control (pactl) & MPRIS2 playback detection."""
from __future__ import annotations

import logging
import math
import os
import re
import shutil
import struct
import subprocess
import threading
import time

from desklink.backends.base import AudioState
from desklink.config import clean_subprocess_env

log = logging.getLogger("desklink.linux.audio")

KEEPALIVE_CLIENT_NAME = "DeskLinkKeepAlive"


class LinuxAudio:
    def __init__(self) -> None:
        self._pactl = shutil.which("pactl")
        self._pacat = shutil.which("pacat")
        self._busctl = shutil.which("busctl")
        self._env = clean_subprocess_env(c_locale=True)
        self._ka_lock = threading.Lock()
        self._ka_stop = threading.Event()
        self._ka_thread: threading.Thread | None = None
        self._ka_proc: subprocess.Popen | None = None

    def start_keepalive(self) -> None:
        """Stream an inaudible -69 dBFS 20 kHz tone (48 kHz, 16-bit stereo) via pacat to defeat DAC/amp zero-detect auto-mute."""
        with self._ka_lock:
            if self._ka_thread is not None and self._ka_thread.is_alive():
                return
            if not self._pacat:
                log.warning("Audio keep-alive unavailable: pacat not found")
                return
            self._ka_stop.clear()

            def _worker() -> None:
                # 0.25 s chunk @ 48 kHz stereo s16le (12000 frames = 48000 B);
                # 20 kHz @ amplitude 12 LSB (~-69 dBFS) is completely inaudible & ultrasonic,
                # yet defeats hardware zero-detect / auto-mute gates (e.g. Arylic BP1048B2 DSP).
                sr = 48000
                n_frames = sr // 4
                buf = bytearray(n_frames * 4)
                two_pi_f = 2.0 * math.pi * 20000.0 / sr
                for i in range(n_frames):
                    s = int(round(12.0 * math.sin(two_pi_f * i)))
                    struct.pack_into("<hh", buf, i * 4, s, s)
                chunk = bytes(buf)
                while not self._ka_stop.is_set():
                    proc = None
                    try:
                        cmd = [
                            self._pacat,
                            "--playback",
                            "--format=s16le",
                            "--rate=48000",
                            "--channels=2",
                            f"--client-name={KEEPALIVE_CLIENT_NAME}",
                            "--stream-name=KeepAlive",
                            "--latency-msec=250",
                        ]
                        proc = subprocess.Popen(
                            cmd,
                            stdin=subprocess.PIPE,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            env=self._env,
                        )
                        with self._ka_lock:
                            self._ka_proc = proc
                        log.info("Linux audio keep-alive active (inaudible -69 dBFS 20 kHz @ 48 kHz via pacat)")
                        while not self._ka_stop.is_set() and proc.poll() is None and proc.stdin is not None:
                            proc.stdin.write(chunk)
                            proc.stdin.flush()
                    except (BrokenPipeError, OSError):
                        pass
                    except Exception as ex:
                        log.debug("Linux audio keep-alive loop error: %s", ex)
                    finally:
                        if proc is not None:
                            try:
                                if proc.stdin:
                                    proc.stdin.close()
                            except Exception:
                                pass
                            try:
                                proc.terminate()
                                proc.wait(timeout=1.5)
                            except Exception:
                                try:
                                    proc.kill()
                                except Exception:
                                    pass
                        with self._ka_lock:
                            if self._ka_proc is proc:
                                self._ka_proc = None
                    if not self._ka_stop.is_set():
                        self._ka_stop.wait(3.0)

            self._ka_thread = threading.Thread(target=_worker, daemon=True, name="DeskLinkAudioKeepAlive")
            self._ka_thread.start()

    def stop_keepalive(self) -> None:
        self._ka_stop.set()
        with self._ka_lock:
            proc = self._ka_proc
            self._ka_proc = None
        if proc is not None:
            try:
                if proc.stdin:
                    proc.stdin.close()
            except Exception:
                pass
            try:
                proc.terminate()
                proc.wait(timeout=1.5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    def get_state(self) -> AudioState:
        vol = None
        muted = None
        playing = False
        if self._pactl:
            try:
                r = subprocess.run(
                    [self._pactl, "get-sink-volume", "@DEFAULT_SINK@"],
                    capture_output=True, text=True, timeout=2, env=self._env, check=False,
                )
                m = re.search(r"(\d+)%", r.stdout)
                if m:
                    vol = max(0, min(100, int(m.group(1))))
                rm = subprocess.run(
                    [self._pactl, "get-sink-mute", "@DEFAULT_SINK@"],
                    capture_output=True, text=True, timeout=2, env=self._env, check=False,
                )
                low_m = rm.stdout.lower()
                if "yes" in low_m or "tak" in low_m:
                    muted = True
                elif "no" in low_m or "nie" in low_m:
                    muted = False
                rs = subprocess.run(
                    [self._pactl, "list", "sink-inputs"],
                    capture_output=True, text=True, timeout=2, env=self._env, check=False,
                )
                for block in rs.stdout.split("Sink Input #")[1:]:
                    if KEEPALIVE_CLIENT_NAME in block:
                        continue
                    if "Corked: no" in block:
                        playing = True
                        break
            except Exception as ex:
                log.debug("pactl read error: %s", ex)

        if not playing and self._busctl:
            try:
                r = subprocess.run(
                    [self._busctl, "--user", "list", "--no-legend"],
                    capture_output=True, text=True, timeout=2, env=self._env, check=False,
                )
                for line in r.stdout.splitlines():
                    svc = line.split()[0] if line.split() else ""
                    if svc.startswith("org.mpris.MediaPlayer2."):
                        st = subprocess.run(
                            [
                                self._busctl, "--user", "get-property", svc,
                                "/org/mpris/MediaPlayer2", "org.mpris.MediaPlayer2.Player", "PlaybackStatus",
                            ],
                            capture_output=True, text=True, timeout=1.5, env=self._env, check=False,
                        )
                        if '"Playing"' in st.stdout:
                            playing = True
                            break
            except Exception:
                pass
        return AudioState(volume=vol, muted=muted, playing=playing)

    def set_volume(self, pct: int) -> None:
        if not self._pactl:
            return
        pct = max(0, min(100, int(round(float(pct)))))
        try:
            subprocess.run(
                [self._pactl, "set-sink-volume", "@DEFAULT_SINK@", f"{pct}%"],
                capture_output=True, timeout=2, env=self._env, check=False,
            )
        except Exception as ex:
            log.warning("pactl set_volume error: %s", ex)

    def set_mute(self, mute: bool) -> None:
        if not self._pactl:
            return
        try:
            subprocess.run(
                [self._pactl, "set-sink-mute", "@DEFAULT_SINK@", "1" if mute else "0"],
                capture_output=True, timeout=2, env=self._env, check=False,
            )
        except Exception as ex:
            log.warning("pactl set_mute error: %s", ex)
