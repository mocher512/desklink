"""Windows native Toast notifications (with Tag, ProgressBar & Clear) and sound playback."""
from __future__ import annotations

import logging
import re
import subprocess
import tempfile
import threading
import urllib.request
from pathlib import Path

from desklink.backends.base import NotificationRequest
from desklink.sound_gen import get_preset_wav

log = logging.getLogger("desklink.win.notify")

_WIN_TAG_LOCK = threading.Lock()
_WIN_PROC_LOCK = threading.Lock()
_WIN_LAST_PROC: subprocess.Popen | None = None
_WIN_AUMID_REGISTERED = False
_WIN_SEQ: dict[str, int] = {}
_WIN_GROUP = "desklink"
_WIN_APP_ID = "DeskLink"


def _ensure_aumid_registered() -> None:
    """Ensure HKCU\\Software\\Classes\\AppUserModelId\\DeskLink exists so Win10/11 displays Toasts."""
    global _WIN_AUMID_REGISTERED
    if _WIN_AUMID_REGISTERED:
        return
    _WIN_AUMID_REGISTERED = True
    try:
        import winreg
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, rf"Software\Classes\AppUserModelId\{_WIN_APP_ID}") as k:
            winreg.SetValueEx(k, "DisplayName", 0, winreg.REG_SZ, "DeskLink")
    except Exception:
        pass


def _run_toast_ps(ps: str) -> None:
    """Spawn PowerShell toast command serialized against the previous toast process to avoid Show/Remove races."""
    global _WIN_LAST_PROC
    _ensure_aumid_registered()
    with _WIN_PROC_LOCK:
        prev = _WIN_LAST_PROC
        if prev is not None and prev.poll() is None:
            try:
                prev.wait(timeout=3.0)
            except Exception:
                pass
        _WIN_LAST_PROC = subprocess.Popen(
            ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps],
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )


def _ps_escape(text: str) -> str:
    return (
        (text or "")
        .replace("\r", " ")
        .replace("\n", " ")
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace("'", "''")
    )


def _ps_str_escape(text: str) -> str:
    return (text or "").replace("\r", " ").replace("\n", " ").replace("'", "''")


def _win_tag(tag: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]", "_", (tag or "").strip())
    return cleaned[:64]


def _next_seq(wtag: str) -> int:
    with _WIN_TAG_LOCK:
        seq = _WIN_SEQ.get(wtag, 0) + 1
        _WIN_SEQ[wtag] = seq
        return seq


def _build_windows_toast_ps(req: NotificationRequest) -> str:
    """Build PowerShell WinRT command for showing or updating a Toast notification."""
    wtag = _win_tag(req.tag)
    title = _ps_escape(req.title or "Home Assistant")
    msg = _ps_escape(req.message or "")
    header = (
        "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null; "
        "[Windows.UI.Notifications.NotificationData, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null; "
        "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] > $null; "
        f"$notifier = [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('{_WIN_APP_ID}'); "
    )

    if req.progress is not None and wtag:
        seq = _next_seq(wtag)
        prog_val = f"{max(0.0, min(1.0, req.progress)):.2f}"
        val_str = _ps_str_escape(req.progress_text or f"{int(round(req.progress * 100))}%")
        status_str = _ps_str_escape(req.message or "")
        data_block = (
            "$data = New-Object Windows.UI.Notifications.NotificationData; "
            f"$data.SequenceNumber = [uint32]{seq}; "
            f"$data.Values['progressValue'] = '{prog_val}'; "
            f"$data.Values['progressValueString'] = '{val_str}'; "
            f"$data.Values['progressStatus'] = '{status_str}'; "
        )
        if req.is_update:
            return header + data_block + f"$notifier.Update($data, '{wtag}', '{_WIN_GROUP}') > $null"

        xml = (
            "<toast><visual><binding template=\"ToastGeneric\">"
            f"<text>{title}</text>"
            "<progress value=\"{progressValue}\" valueStringOverride=\"{progressValueString}\" status=\"{progressStatus}\" />"
            "</binding></visual><audio silent=\"true\"/></toast>"
        )
        return (
            header
            + f"$xml = '{xml}'; "
            + "$doc = New-Object Windows.Data.Xml.Dom.XmlDocument; $doc.LoadXml($xml); "
            + "$toast = New-Object Windows.UI.Notifications.ToastNotification $doc; "
            + f"$toast.Tag = '{wtag}'; $toast.Group = '{_WIN_GROUP}'; "
            + data_block
            + "$toast.Data = $data; "
            + "$notifier.Show($toast)"
        )

    tag_lines = f"$toast.Tag = '{wtag}'; $toast.Group = '{_WIN_GROUP}'; " if wtag else ""
    xml = (
        "<toast><visual><binding template=\"ToastGeneric\">"
        f"<text>{title}</text><text>{msg}</text>"
        "</binding></visual><audio silent=\"true\"/></toast>"
    )
    return (
        header
        + f"$xml = '{xml}'; "
        + "$doc = New-Object Windows.Data.Xml.Dom.XmlDocument; $doc.LoadXml($xml); "
        + "$toast = New-Object Windows.UI.Notifications.ToastNotification $doc; "
        + tag_lines
        + "$notifier.Show($toast)"
    )


def show_windows_toast(req: NotificationRequest) -> bool:
    """Show or update native Windows 10/11 Toast notification using WinRT via hidden PowerShell."""
    ps = _build_windows_toast_ps(req)
    try:
        _run_toast_ps(ps)
        return True
    except Exception as ex:
        log.warning("Windows toast error: %s", ex)
        return False


def close_windows_toast(tag: str) -> bool:
    """Remove an existing Windows Toast notification by Tag from Action Center."""
    wtag = _win_tag(tag)
    if not wtag:
        return False
    with _WIN_TAG_LOCK:
        _WIN_SEQ.pop(wtag, None)
    ps = (
        "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null; "
        f"[Windows.UI.Notifications.ToastNotificationManager]::History.Remove('{wtag}', '{_WIN_GROUP}', '{_WIN_APP_ID}')"
    )
    try:
        _run_toast_ps(ps)
        return True
    except Exception as ex:
        log.warning("Windows toast close error: %s", ex)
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
                        safe_path = _ps_str_escape(str(path_to_play))
                        ps_play = (
                            f"Add-Type -AssemblyName presentationCore; "
                            f"$p = New-Object System.Windows.Media.MediaPlayer; "
                            f"$p.Open([uri]'{safe_path}'); $p.Play(); Start-Sleep -Seconds 6"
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
