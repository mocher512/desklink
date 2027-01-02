"""Direct Arylic Wi-Fi LAN Audio Bridge (100% pure pass-through + 1:1 volume sync).

Zero overhead when disabled (`arylic_enabled == False`).
- Linux: creates a PipeWire virtual sink (`desklink_arylic_virtual`) with
  `monitor.channel-volumes = false` so the physical USB DAC always gets 100% pure audio
  while the OS volume slider syncs 1:1 with `http://<arylic_ip>/httpapi.asp`.
- Windows: keeps the physical USB DAC at 100% (or syncs with DeskLink slider / media keys / VB-Cable)
  and synchronizes volume bidirectionally with Arylic over LAN.
"""
from __future__ import annotations

import json
import logging
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path
from typing import Callable, Optional

from desklink.config import clean_subprocess_env
from desklink.state import AppState

log = logging.getLogger("desklink.arylic")

VIRTUAL_SINK_NAME = "desklink_arylic_virtual"
VIRTUAL_SINK_DESC = "Arylic 100% (DeskLink)"


class ArylicClient:
    """Thin HTTP client for Arylic / Linkplay httpapi.asp."""

    def __init__(self, ip: str) -> None:
        self.ip = (ip or "").strip()

    def get_status(self, timeout: float = 1.8) -> Optional[dict]:
        if not self.ip:
            return None
        url = f"http://{self.ip}/httpapi.asp?command=getPlayerStatus"
        try:
            with urllib.request.urlopen(url, timeout=timeout) as resp:
                return json.loads(resp.read(16384).decode("utf-8", errors="ignore"))
        except Exception:
            return None

    def get_volume(self) -> Optional[tuple[int, bool]]:
        st = self.get_status()
        if not st or "vol" not in st:
            return None
        try:
            return (max(0, min(100, int(st["vol"]))), str(st.get("mute", "0")) == "1")
        except Exception:
            return None

    def set_volume(self, pct: int) -> bool:
        if not self.ip:
            return False
        v = max(0, min(100, int(round(pct))))
        url = f"http://{self.ip}/httpapi.asp?command=setPlayerCmd:vol:{v}"
        try:
            with urllib.request.urlopen(url, timeout=1.8) as resp:
                return resp.status == 200
        except Exception:
            return False

    def set_mute(self, muted: bool) -> bool:
        if not self.ip:
            return False
        m = 1 if muted else 0
        url = f"http://{self.ip}/httpapi.asp?command=setPlayerCmd:mute:{m}"
        try:
            with urllib.request.urlopen(url, timeout=1.8) as resp:
                return resp.status == 200
        except Exception:
            return False

    def switch_to_usb(self) -> bool:
        if not self.ip:
            return False
        url = f"http://{self.ip}/httpapi.asp?command=setPlayerCmd:switchmode:PCUSB"
        try:
            with urllib.request.urlopen(url, timeout=2.0) as resp:
                return resp.status == 200
        except Exception:
            return False


class ArylicBridge:
    """Bidirectional OS <-> Arylic 1:1 volume bridge with ad-hoc PipeWire virtual sink on Linux."""

    def __init__(
        self,
        cfg: dict,
        state: AppState,
        on_ui_refresh: Callable[[], None],
    ) -> None:
        self.cfg = cfg
        self.state = state
        self._on_ui_refresh = on_ui_refresh
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._last_os_vol: Optional[int] = None
        self._last_os_mute: Optional[bool] = None
        self._last_arylic_vol: Optional[int] = None
        self._last_arylic_mute: Optional[bool] = None
        self._last_write_ts = 0.0
        self._last_usb_switch_ts = 0.0
        self.state["arylic_enabled"] = self.enabled

    @property
    def enabled(self) -> bool:
        return bool(self.cfg.get("arylic_enabled", False) and str(self.cfg.get("arylic_ip") or "").strip())

    def _client(self) -> ArylicClient:
        return ArylicClient(str(self.cfg.get("arylic_ip") or ""))

    def test_connection(self) -> tuple[bool, str]:
        res = self._client().get_volume()
        if res is not None:
            vol, muted = res
            self.state["arylic_ok"] = True
            self.state["arylic_volume"] = vol
            return (True, f"Arylic Online — głośność {vol}%{' (wyciszony)' if muted else ''}")
        self.state["arylic_ok"] = False
        return (False, "Brak odpowiedzi Arylic (sprawdź IP w sieci LAN)")

    def setup_virtual_output_now(self) -> tuple[bool, str]:
        """Create virtual 100% pass-through sink on Linux (PipeWire) ad-hoc, or configure Windows 100% DAC."""
        if sys.platform != "win32":
            return self._setup_linux_pipewire_sink()
        # Windows: ensure physical USB DAC is at 100% and verify Arylic LAN
        ok, msg = self.test_connection()
        if ok:
            return (True, f"Windows: {msg} (użyj suwaka DeskLink lub VB-Cable dla wirtualnego wyjścia 100%)")
        return (False, msg)

    def _setup_linux_pipewire_sink(self) -> tuple[bool, str]:
        """Write persistent PipeWire bit-perfect null-sink (0 dBFS monitor) + pw-link to physical DAC."""
        phys = str(self.cfg.get("arylic_physical_device") or "").strip()
        conf_dir = Path.home() / ".config" / "pipewire" / "pipewire.conf.d"
        conf_path = conf_dir / "25-desklink-arylic-bridge.conf"
        try:
            conf_dir.mkdir(parents=True, exist_ok=True)
            # IMPORTANT: support.null-audio-sink with monitor.channel-volumes = false ensures
            # the OS volume slider NEVER attenuates PCM digitally — physical USB DAC always
            # receives pure 0 dBFS audio while DeskLink syncs the slider 1:1 to Arylic hardware!
            conf_path.write_text(
                f"""context.objects = [
    {{   factory = adapter
        args = {{
            factory.name            = support.null-audio-sink
            node.name               = "{VIRTUAL_SINK_NAME}"
            node.description        = "{VIRTUAL_SINK_DESC}"
            media.class             = "Audio/Sink"
            object.linger           = true
            node.virtual            = false
            device.icon-name        = "audio-speakers"
            audio.position          = [ FL FR ]
            monitor.channel-volumes = false
            monitor.passthrough     = true
        }}
    }}
]
""",
                encoding="utf-8",
            )
            pactl = shutil.which("pactl")
            if pactl:
                subprocess.run(["systemctl", "--user", "restart", "pipewire", "wireplumber"], timeout=5, check=False)
                time.sleep(1.5)
                if phys:
                    subprocess.run([pactl, "set-sink-volume", phys, "100%"], timeout=2, check=False)
                    subprocess.run([pactl, "set-sink-mute", phys, "0"], timeout=2, check=False)
                subprocess.run([pactl, "set-default-sink", VIRTUAL_SINK_NAME], timeout=2, check=False)
            self._ensure_linux_pw_links()
            ok, msg = self.test_connection()
            return (True, f"Utworzono wirtualne wyjście '{VIRTUAL_SINK_DESC}' (0 dBFS / 100% PCM). {msg}")
        except Exception as ex:
            log.error("PipeWire virtual sink setup failed: %s", ex)
            return (False, f"Błąd konfiguracji PipeWire: {ex}")

    def ensure_usb_dac_mode(self, *, force: bool = False) -> bool:
        """Switch Arylic back to PCUSB (mode 51) if idle or stuck in HCI mode; never interrupts Spotify/Wi-Fi playback."""
        if not self.enabled:
            return False
        now = time.monotonic()
        cooldown = 5.0 if force else 20.0
        if (now - self._last_usb_switch_ts) < cooldown:
            return False
        st = self._client().get_status()
        if not st:
            return False
        mode = str(st.get("mode", "")).strip()
        play_st = str(st.get("status", "")).strip().lower()
        # Never interrupt active Spotify Connect (31), AirPlay, Bluetooth or Wi-Fi streaming (10)
        if play_st == "play" and mode not in ("", "0", "51"):
            log.debug("Arylic busy playing in mode=%s — skipping PCUSB auto-switch", mode)
            return False
        if mode == "51" and not force:
            return False
        self._last_usb_switch_ts = now
        ok = self._client().switch_to_usb()
        if ok:
            log.info("Arylic auto-switched to PCUSB mode (prev mode=%s, status=%s, force=%s)", mode, play_st, force)
        return ok

    def on_wake(self) -> None:
        """Trigger immediate Arylic USB DAC recovery after system suspend/hibernation."""
        if not self.enabled:
            return
        self._last_usb_switch_ts = 0.0

        def _bg() -> None:
            time.sleep(2.5)
            if sys.platform != "win32":
                self._ensure_linux_pw_links()
            else:
                self.ensure_usb_dac_mode(force=False)

        threading.Thread(target=_bg, daemon=True, name="DeskLinkArylicWake").start()

    def _ensure_linux_pw_links(self) -> None:
        """Ensure monitor_FL/FR of virtual sink are linked directly to physical USB DAC at 0 dBFS."""
        if sys.platform == "win32":
            return
        phys = str(self.cfg.get("arylic_physical_device") or "").strip()
        pw_link = shutil.which("pw-link")
        if not phys or not pw_link:
            return
        env = clean_subprocess_env(c_locale=True)
        try:
            chk = subprocess.run([pw_link, "-l"], capture_output=True, text=True, timeout=1.5, env=env, check=False)
            out = chk.stdout or ""
            need_fl = f"{phys}:playback_FL" not in out or f"{VIRTUAL_SINK_NAME}:monitor_FL" not in out
            need_fr = f"{phys}:playback_FR" not in out or f"{VIRTUAL_SINK_NAME}:monitor_FR" not in out
            if not need_fl and not need_fr:
                return

            # Check whether physical USB DAC sink actually exists in PipeWire right now
            inp = subprocess.run([pw_link, "-i"], capture_output=True, text=True, timeout=1.5, env=env, check=False)
            in_ports = inp.stdout or ""
            if f"{phys}:playback_FL" not in in_ports:
                if "usb" in phys.lower() or "arylic" in phys.lower():
                    # Physical USB DAC vanished (e.g. after hibernation or HCI timeout) -> wake PCUSB via HTTP
                    if (time.monotonic() - self._last_usb_switch_ts) >= 20.0:
                        if self.ensure_usb_dac_mode(force=True):
                            for _ in range(8):
                                if self._stop.is_set():
                                    return
                                time.sleep(0.5)
                                inp2 = subprocess.run([pw_link, "-i"], capture_output=True, text=True, timeout=1.5, env=env, check=False)
                                if f"{phys}:playback_FL" in (inp2.stdout or ""):
                                    in_ports = inp2.stdout or ""
                                    break
                if f"{phys}:playback_FL" not in in_ports:
                    return

            pactl = shutil.which("pactl")
            if pactl:
                subprocess.run([pactl, "set-sink-volume", phys, "100%"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1.5, env=env, check=False)
                subprocess.run([pactl, "set-sink-mute", phys, "0"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1.5, env=env, check=False)
            subprocess.run(
                [pw_link, f"{VIRTUAL_SINK_NAME}:monitor_FL", f"{phys}:playback_FL"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1.5, env=env, check=False,
            )
            subprocess.run(
                [pw_link, f"{VIRTUAL_SINK_NAME}:monitor_FR", f"{phys}:playback_FR"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1.5, env=env, check=False,
            )
        except Exception:
            pass

    def set_volume(self, pct: int) -> bool:
        if not self.enabled:
            return False
        iv = max(0, min(100, int(round(pct))))
        self._last_write_ts = time.monotonic()
        ok = self._client().set_volume(iv)
        if ok:
            self._last_arylic_vol = iv
            self.state["arylic_volume"] = iv
            self.state["arylic_ok"] = True
            self.state["volume"] = iv
            self._set_linux_virtual_sink_vol(iv)
            self._on_ui_refresh()
        return ok

    def set_mute(self, muted: bool) -> bool:
        if not self.enabled:
            return False
        m = bool(muted)
        self._last_write_ts = time.monotonic()
        ok = self._client().set_mute(m)
        if ok:
            self._last_arylic_mute = m
            self._last_os_mute = m
            self.state["muted"] = m
            self._set_linux_virtual_sink_mute(m)
            self._on_ui_refresh()
        return ok

    def _get_linux_virtual_sink_mute(self) -> Optional[bool]:
        if sys.platform == "win32":
            return None
        pactl = shutil.which("pactl")
        if not pactl:
            return None
        try:
            r = subprocess.run(
                [pactl, "get-sink-mute", VIRTUAL_SINK_NAME],
                capture_output=True, text=True, timeout=1.5, check=False,
            )
            if r.returncode != 0:
                return None
            low = r.stdout.lower()
            if "yes" in low or "tak" in low:
                return True
            if "no" in low or "nie" in low:
                return False
            return None
        except Exception:
            return None

    def _set_linux_virtual_sink_mute(self, muted: bool) -> None:
        if sys.platform == "win32":
            return
        pactl = shutil.which("pactl")
        if pactl:
            try:
                subprocess.run([pactl, "set-sink-mute", VIRTUAL_SINK_NAME, "1" if muted else "0"], timeout=1.5, check=False)
            except Exception:
                pass

    def _get_linux_virtual_sink_vol(self) -> Optional[int]:
        if sys.platform == "win32":
            return None
        pactl = shutil.which("pactl")
        if not pactl:
            return None
        try:
            r = subprocess.run(
                [pactl, "get-sink-volume", VIRTUAL_SINK_NAME],
                capture_output=True, text=True, timeout=1.5, check=False,
            )
            if r.returncode != 0:
                return None
            import re
            m = re.search(r"(\d+)%", r.stdout)
            return int(m.group(1)) if m else None
        except Exception:
            return None

    def _set_linux_virtual_sink_vol(self, pct: int) -> None:
        if sys.platform == "win32":
            return
        pactl = shutil.which("pactl")
        if pactl:
            try:
                subprocess.run([pactl, "set-sink-volume", VIRTUAL_SINK_NAME, f"{pct}%"], timeout=1.5, check=False)
            except Exception:
                pass

    def start(self) -> None:
        self.state["arylic_enabled"] = self.enabled
        if not self.enabled:
            self.state["arylic_ok"] = False
            return
        self._stop.clear()
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(target=self._sync_loop, daemon=True, name="DeskLinkArylic")
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _sync_loop(self) -> None:
        tick = 0
        while not self._stop.is_set():
            if self.enabled:
                if tick % 4 == 0:
                    self._ensure_linux_pw_links()
                tick += 1
                # 1) Check if OS virtual sink slider or mute changed (Linux)
                os_vol = self._get_linux_virtual_sink_vol()
                os_mute = self._get_linux_virtual_sink_mute()
                if os_vol is not None and self._last_os_vol is not None and os_vol != self._last_os_vol:
                    self._last_os_vol = os_vol
                    self.set_volume(os_vol)
                    self._stop.wait(0.6)
                    continue
                if os_mute is not None and self._last_os_mute is not None and os_mute != self._last_os_mute:
                    self._last_os_mute = os_mute
                    self.set_mute(os_mute)
                    self._stop.wait(0.6)
                    continue
                if os_vol is not None:
                    self._last_os_vol = os_vol
                if os_mute is not None:
                    self._last_os_mute = os_mute

                # 2) Poll Arylic hardware knob / Spotify Connect volume & mute
                if (time.monotonic() - self._last_write_ts) > 1.2:
                    st = self._client().get_status()
                    res = None
                    if st and "vol" in st:
                        try:
                            res = (max(0, min(100, int(st["vol"]))), str(st.get("mute", "0")) == "1")
                        except Exception:
                            res = None
                    if res is not None:
                        av, muted = res
                        was_ok = self.state.get("arylic_ok", False)
                        self.state["arylic_ok"] = True
                        self.state["arylic_volume"] = av
                        # Auto-switch Arylic back to PCUSB (mode 51) if PC audio is playing
                        # and Arylic is sitting idle on Wi-Fi (mode != 51, status != play)
                        mode = str(st.get("mode", "")) if st else ""
                        status = str(st.get("status", "")).lower() if st else ""
                        if (
                            self.state.get("playing")
                            and mode != "51"
                            and status != "play"
                            and (time.monotonic() - self._last_usb_switch_ts) > 10.0
                        ):
                            self._last_usb_switch_ts = time.monotonic()
                            if self._client().switch_to_usb():
                                log.info("Arylic auto-switched from mode=%s (%s) back to PCUSB", mode, status)
                        changed = (self._last_arylic_vol != av) or (self._last_arylic_mute != muted) or (not was_ok)
                        if changed:
                            self._last_arylic_vol = av
                            self._last_arylic_mute = muted
                            self.state["volume"] = av
                            self.state["muted"] = muted
                            if os_vol is not None and os_vol != av:
                                self._last_os_vol = av
                                self._set_linux_virtual_sink_vol(av)
                            if os_mute is not None and os_mute != muted:
                                self._last_os_mute = muted
                                self._set_linux_virtual_sink_mute(muted)
                            self._on_ui_refresh()
                    else:
                        if self.state.get("arylic_ok"):
                            self.state["arylic_ok"] = False
                            self._on_ui_refresh()
            self._stop.wait(1.5)
