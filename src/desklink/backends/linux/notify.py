"""Linux desktop notifications (notify-send / D-Bus with live progress & close) and sound playback."""
from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import urllib.request
from pathlib import Path

from desklink.backends.base import NotificationRequest
from desklink.config import clean_subprocess_env
from desklink.sound_gen import get_preset_wav

log = logging.getLogger("desklink.linux.notify")

_TAG_LOCK = threading.Lock()
_TAG_TO_ID: dict[str, int] = {}

_URGENCY_BYTE = {"low": "0", "normal": "1", "critical": "2"}


def _user_env() -> dict[str, str]:
    return clean_subprocess_env()


def _reap_proc(proc: subprocess.Popen) -> None:
    threading.Thread(target=proc.wait, daemon=True, name="DeskLinkReap").start()


def _store_tag_id(tag: str, nid: int) -> None:
    if tag and nid > 0:
        with _TAG_LOCK:
            _TAG_TO_ID[tag] = nid


def _get_tag_id(tag: str) -> int:
    if not tag:
        return 0
    with _TAG_LOCK:
        return _TAG_TO_ID.get(tag, 0)


def show_linux_notification(req: NotificationRequest) -> bool:
    env = _user_env()
    notify_send = shutil.which("notify-send")
    urg = req.urgency if req.urgency in ("low", "normal", "critical") else "normal"
    timeout_ms = 0 if req.chronometer else int(req.duration * 1000)
    replaces_id = _get_tag_id(req.tag)
    needs_id_tracking = bool(req.tag or req.progress is not None)

    if notify_send:
        try:
            cmd = [
                notify_send,
                "-a", "DeskLink",
                "-u", urg,
                "-t", str(timeout_ms),
            ]
            if needs_id_tracking:
                cmd.append("-p")
                if replaces_id > 0:
                    cmd.extend(["-r", str(replaces_id)])
                if req.tag:
                    cmd.extend(["-h", f"string:x-canonical-private-synchronous:{req.tag}"])
                if req.progress is not None:
                    pct = int(round(max(0.0, min(1.0, req.progress)) * 100))
                    cmd.extend(["-h", f"int32:value:{pct}"])
            cmd.extend(["--", req.title or "Home Assistant", req.message or ""])

            if needs_id_tracking:
                res = subprocess.run(
                    cmd,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=3,
                    check=False,
                )
                if res.returncode == 0:
                    out = (res.stdout or "").strip()
                    if out and req.tag:
                        try:
                            nid = int(out.splitlines()[-1].strip())
                            _store_tag_id(req.tag, nid)
                        except ValueError:
                            pass
                    return True
                log.debug("notify-send -p failed (rc=%s), falling back to busctl", res.returncode)
            else:
                p = subprocess.Popen(
                    cmd,
                    env=env,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                _reap_proc(p)
                return True
        except Exception as ex:
            log.warning("notify-send error: %s", ex)

    busctl = shutil.which("busctl")
    if busctl:
        try:
            hints: list[str] = ["urgency", "y", _URGENCY_BYTE.get(urg, "1")]
            hint_count = 1
            if req.tag:
                hints.extend(["x-canonical-private-synchronous", "s", req.tag])
                hint_count += 1
            if req.progress is not None:
                pct = int(round(max(0.0, min(1.0, req.progress)) * 100))
                hints.extend(["value", "i", str(pct)])
                hint_count += 1

            cmd = [
                busctl, "--user", "call",
                "org.freedesktop.Notifications",
                "/org/freedesktop/Notifications",
                "org.freedesktop.Notifications",
                "Notify", "susssasa{sv}i",
                "DeskLink", str(replaces_id), "",
                req.title or "Home Assistant", req.message or "",
                "0", str(hint_count), *hints, str(timeout_ms),
            ]
            if needs_id_tracking:
                res = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=3, check=False)
                if res.returncode == 0:
                    m = re.search(r"\bu\s+(\d+)", res.stdout or "")
                    if m and req.tag:
                        _store_tag_id(req.tag, int(m.group(1)))
                    return True
                return False
            p = subprocess.Popen(
                cmd,
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            _reap_proc(p)
            return True
        except Exception as ex:
            log.warning("D-Bus Notify error: %s", ex)
    return False


def close_linux_notification(tag: str) -> bool:
    """Close an active desktop notification associated with `tag` via D-Bus CloseNotification."""
    if not tag:
        return False
    with _TAG_LOCK:
        nid = _TAG_TO_ID.pop(tag, None)
    if not nid or nid <= 0:
        return False

    env = _user_env()
    busctl = shutil.which("busctl")
    if busctl:
        try:
            res = subprocess.run(
                [
                    busctl, "--user", "call",
                    "org.freedesktop.Notifications",
                    "/org/freedesktop/Notifications",
                    "org.freedesktop.Notifications",
                    "CloseNotification", "u", str(nid),
                ],
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=3,
                check=False,
            )
            return res.returncode == 0
        except Exception as ex:
            log.warning("D-Bus CloseNotification error: %s", ex)

    gdbus = shutil.which("gdbus")
    if gdbus:
        try:
            res = subprocess.run(
                [
                    gdbus, "call", "--session",
                    "--dest", "org.freedesktop.Notifications",
                    "--object-path", "/org/freedesktop/Notifications",
                    "--method", "org.freedesktop.Notifications.CloseNotification",
                    str(nid),
                ],
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=3,
                check=False,
            )
            return res.returncode == 0
        except Exception as ex:
            log.warning("gdbus CloseNotification error: %s", ex)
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
