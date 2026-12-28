"""Home Assistant notification & sound dispatcher."""
from __future__ import annotations

import json
import logging
from typing import Callable, Optional

from desklink.backends.base import NotificationRequest, PlatformBackend
from desklink.state import AppState

log = logging.getLogger("desklink.notifications")


def parse_notification_payload(raw_payload: str) -> NotificationRequest:
    """Parse MQTT payload (either plain text or JSON object) into a NotificationRequest."""
    text = (raw_payload or "").strip()
    if not text:
        return NotificationRequest(title="Home Assistant", message="", sound="none")
    if text.startswith("{"):
        try:
            data = json.loads(text)
            if isinstance(data, dict):
                return NotificationRequest(
                    title=str(data.get("title") or "Home Assistant")[:120],
                    message=str(data.get("message") or data.get("text") or "")[:1000],
                    sound=str(data.get("sound", "default") or "none").strip(),
                    urgency=str(data.get("urgency") or "normal").strip().lower(),
                    duration=max(2, min(60, int(data.get("duration", 7) or 7))),
                    popup=bool(data.get("popup", False)),
                )
        except Exception:
            pass
    return NotificationRequest(title="Home Assistant", message=text[:1000], sound="default")


class NotificationManager:
    """Routes incoming HA notifications and sound commands to OS native APIs + optional banner."""

    def __init__(
        self,
        cfg: dict,
        state: AppState,
        backend: PlatformBackend,
        on_popup_banner: Optional[Callable[[NotificationRequest], None]] = None,
    ) -> None:
        self.cfg = cfg
        self.state = state
        self.backend = backend
        self._on_popup_banner = on_popup_banner
        self.state["notifications_enabled"] = bool(cfg.get("notifications_enabled", True))
        self.state["notifications_muted"] = bool(cfg.get("notifications_muted", False))
        self.state["notification_sounds"] = bool(cfg.get("notification_sounds", True))

    def handle_notify(self, raw_payload: str) -> bool:
        if not self.state.get("notifications_enabled", True) or self.state.get("notifications_muted", False):
            log.info("Notification suppressed (enabled=%s, muted=%s)", self.state.get("notifications_enabled"), self.state.get("notifications_muted"))
            return False
        req = parse_notification_payload(raw_payload)
        if not req.message and not req.title:
            return False

        log.info("Notification: [%s] %s (sound=%s, popup=%s)", req.title, req.message, req.sound, req.popup)
        ok = self.backend.show_notification(req)
        if req.popup and self._on_popup_banner is not None:
            try:
                self._on_popup_banner(req)
            except Exception as ex:
                log.warning("Popup banner error: %s", ex)

        if self.state.get("notification_sounds", True) and req.sound.lower() not in ("none", "off", "silent", ""):
            self.backend.play_sound(req.sound)
        return ok

    def handle_play_sound(self, raw_payload: str) -> bool:
        if not self.state.get("notification_sounds", True) or self.state.get("notifications_muted", False):
            log.info("Sound suppressed (notification_sounds=%s, muted=%s)", self.state.get("notification_sounds"), self.state.get("notifications_muted"))
            return False
        sound = (raw_payload or "").strip() or "default"
        if sound.startswith("{"):
            try:
                data = json.loads(sound)
                sound = str(data.get("sound") or data.get("url") or data.get("file") or "default")
            except Exception:
                pass
        log.info("Play sound: %s", sound)
        return self.backend.play_sound(sound)
