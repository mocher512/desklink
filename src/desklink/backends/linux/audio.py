"""Linux PipeWire / PulseAudio control (pactl) & MPRIS2 playback detection."""
from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess

from desklink.backends.base import AudioState

log = logging.getLogger("desklink.linux.audio")


class LinuxAudio:
    def __init__(self) -> None:
        self._pactl = shutil.which("pactl")
        self._busctl = shutil.which("busctl")
        self._env = os.environ.copy()
        uid = os.getuid()
        self._env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{uid}")
        self._env.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path=/run/user/{uid}/bus")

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
                if "yes" in rm.stdout.lower():
                    muted = True
                elif "no" in rm.stdout.lower():
                    muted = False
                rs = subprocess.run(
                    [self._pactl, "list", "sink-inputs"],
                    capture_output=True, text=True, timeout=2, env=self._env, check=False,
                )
                for block in rs.stdout.split("Sink Input #")[1:]:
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
