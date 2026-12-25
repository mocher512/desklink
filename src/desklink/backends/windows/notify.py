"""Windows native Toast notifications and sound playback (presets, local WAV/MP3, HTTP URL)."""
from __future__ import annotations

import logging
import subprocess
import tempfile
import threading
import urllib.request
from pathlib import Path

from desklink.backends.base import NotificationRequest
from desklink.sound_gen import get_preset_wav

log = logging.getLogger("desklink.win.notify")


def _ps_escape(text: str) -> str:
    return (text or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("'", "''")


def show_windows_toast(req: NotificationRequest) -> bool:
    """Show native Windows 10/11 Toast notification using WinRT via hidden PowerShell."""
    title = _ps_escape(req.title or "Home Assistant")
    msg = _ps_escape(req.message or "")
    ps = (
        "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null; "
        "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] > $null; "
        f"$xml = '<toast><visual><binding template=\"ToastGeneric\"><text>{title}</text><text>{msg}</text></binding></visual>"
        "<audio silent=\"true\"/></toast>'; "
        "$doc = New-Object Windows.Data.Xml.Dom.XmlDocument; "
        "$doc.LoadXml($xml); "
        "$toast = New-Object Windows.UI.Notifications.ToastNotification $doc; "
        "$notifier = [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('DeskLink'); "
        "$notifier.Show($toast)"
    )
    try:
        subprocess.Popen(
            ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps],
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True
    except Exception as ex:
        log.warning("Windows toast error: %s", ex)
        return False


def play_windows_sound(sound: str) -> bool:
    """Play built-in preset WAV, local file, or remote URL asynchronously."""
    s = (sound or "").strip()
    if not s or s.lower() in ("none", "off", "silent"):
        return True

    def _play() -> None:
        try:
            import winsound

            wav_bytes = get_preset_wav(s)
            if wav_bytes is not None:
                winsound.PlaySound(wav_bytes, winsound.SND_MEMORY)
                return

            low = s.lower()
            if low in ("system_asterisk", "system_exclamation", "system_hand"):
                alias = {
                    "system_asterisk": "SystemAsterisk",
                    "system_exclamation": "SystemExclamation",
                    "system_hand": "SystemHand",
                }[low]
                winsound.PlaySound(alias, winsound.SND_ALIAS)
                return

            # Remote URL -> download to temp file
            path_to_play: Path | None = None
            tmp_file: Path | None = None
            if low.startswith(("http://", "https://")):
                ext = ".mp3" if ".mp3" in low else ".wav"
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

            if path_to_play is not None:
                try:
                    if path_to_play.suffix.lower() == ".wav":
                        winsound.PlaySound(str(path_to_play), winsound.SND_FILENAME)
                    else:
                        # MP3 / WMA via Windows Media Player COM / MCI
                        ps_play = (
                            f"Add-Type -AssemblyName presentationCore; "
                            f"$p = New-Object System.Windows.Media.MediaPlayer; "
                            f"$p.Open([uri]'{str(path_to_play)}'); $p.Play(); Start-Sleep -Seconds 6"
                        )
                        subprocess.run(
                            ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps_play],
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
                            timeout=10,
                            check=False,
                        )
                finally:
                    if tmp_file and tmp_file.exists():
                        try:
                            tmp_file.unlink()
                        except Exception:
                            pass
            else:
                # Unknown name -> fallback to default chime
                fallback = get_preset_wav("default")
                if fallback:
                    winsound.PlaySound(fallback, winsound.SND_MEMORY)
        except Exception as ex:
            log.warning("Windows sound play error (%s): %s", s, ex)

    threading.Thread(target=_play, daemon=True, name="DeskLinkSound").start()
    return True
