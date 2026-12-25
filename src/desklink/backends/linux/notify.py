"""Linux desktop notifications (notify-send / D-Bus) and sound playback (pw-play/paplay/aplay)."""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
import tempfile
import threading
import urllib.request
from pathlib import Path

from desklink.backends.base import NotificationRequest
from desklink.sound_gen import get_preset_wav

log = logging.getLogger("desklink.linux.notify")


def _user_env() -> dict[str, str]:
    env = os.environ.copy()
    uid = os.getuid()
    env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{uid}")
    env.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path=/run/user/{uid}/bus")
    return env


def show_linux_notification(req: NotificationRequest) -> bool:
    env = _user_env()
    notify_send = shutil.which("notify-send")
    urg = req.urgency if req.urgency in ("low", "normal", "critical") else "normal"
    if notify_send:
        try:
            subprocess.Popen(
                [
                    notify_send,
                    "-a", "DeskLink",
                    "-u", urg,
                    "-t", str(int(req.duration * 1000)),
                    req.title or "Home Assistant",
                    req.message or "",
                ],
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return True
        except Exception as ex:
            log.warning("notify-send error: %s", ex)

    busctl = shutil.which("busctl")
    if busctl:
        try:
            subprocess.Popen(
                [
                    busctl, "--user", "call",
                    "org.freedesktop.Notifications",
                    "/org/freedesktop/Notifications",
                    "org.freedesktop.Notifications",
                    "Notify", "susssasa{sv}i",
                    "DeskLink", "0", "", req.title or "Home Assistant", req.message or "",
                    "0", "0", str(int(req.duration * 1000)),
                ],
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return True
        except Exception as ex:
            log.warning("D-Bus Notify error: %s", ex)
    return False


def play_linux_sound(sound: str) -> bool:
    s = (sound or "").strip()
    if not s or s.lower() in ("none", "off", "silent"):
        return True

    def _play() -> None:
        env = _user_env()
        tmp_file: Path | None = None
        try:
            wav_bytes = get_preset_wav(s)
            path_to_play: Path | None = None
            if wav_bytes is not None:
                fd, tmp_name = tempfile.mkstemp(suffix=".wav", prefix="desklink_snd_")
                with open(fd, "wb") as f:
                    f.write(wav_bytes)
                tmp_file = Path(tmp_name)
                path_to_play = tmp_file
            elif s.lower().startswith(("http://", "https://")):
                ext = ".mp3" if ".mp3" in s.lower() else ".wav"
                with urllib.request.urlopen(s, timeout=5.0) as resp:
                    data = resp.read(5 * 1024 * 1024)
                fd, tmp_name = tempfile.mkstemp(suffix=ext, prefix="desklink_snd_")
                with open(fd, "wb") as f:
                    f.write(data)
                tmp_file = Path(tmp_name)
                path_to_play = tmp_file
            else:
                p = Path(s)
                if p.is_file():
                    path_to_play = p
                else:
                    fallback = get_preset_wav("default")
                    if fallback:
                        fd, tmp_name = tempfile.mkstemp(suffix=".wav", prefix="desklink_snd_")
                        with open(fd, "wb") as f:
                            f.write(fallback)
                        tmp_file = Path(tmp_name)
                        path_to_play = tmp_file

            if path_to_play is None:
                return

            players: list[list[str]] = []
            if path_to_play.suffix.lower() == ".wav":
                for exe in ("pw-play", "paplay", "aplay"):
                    if shutil.which(exe):
                        players.append([exe, str(path_to_play)])
            for exe, extra in (("mpv", ["--no-video", "--really-quiet"]), ("ffplay", ["-nodisp", "-autoexit", "-loglevel", "quiet"])):
                if shutil.which(exe):
                    players.append([exe, *extra, str(path_to_play)])

            if players:
                subprocess.run(players[0], env=env, timeout=12, check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception as ex:
            log.warning("Linux sound play error (%s): %s", s, ex)
        finally:
            if tmp_file and tmp_file.exists():
                try:
                    tmp_file.unlink()
                except Exception:
                    pass

    threading.Thread(target=_play, daemon=True, name="DeskLinkSound").start()
    return True
