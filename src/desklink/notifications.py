"""Home Assistant notification & sound dispatcher (with live chronometer/progress support)."""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import logging
import threading
import time
from typing import Callable, Optional

from desklink.backends.base import NotificationRequest, PlatformBackend
from desklink.state import AppState

log = logging.getLogger("desklink.notifications")

_MAX_LIVE_LIFETIME_S = 6 * 3600  # safety cap for forgotten live timers


def format_remaining_time(seconds: float) -> str:
    """Format remaining countdown seconds as MM:SS or H:MM:SS."""
    sec = max(0, int(round(seconds)))
    hours, rem = divmod(sec, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def parse_notification_payload(raw_payload: str) -> NotificationRequest:
    """Parse MQTT payload (either plain text or JSON object) into a NotificationRequest."""
    text = (raw_payload or "").strip()
    if not text:
        return NotificationRequest(title="Home Assistant", message="", sound="none")
    if text.startswith("{"):
        try:
            data = json.loads(text)
            if isinstance(data, dict):
                clear = bool(data.get("clear", False))
                default_title = "" if clear else "Home Assistant"
                tag = str(data.get("tag") or "").strip()[:64]
                chronometer = bool(data.get("chronometer", False))

                when_val: Optional[float] = None
                raw_when = data.get("when")
                if raw_when is not None and raw_when != "":
                    try:
                        w = float(raw_when)
                        if w > 1e11:  # milliseconds -> seconds
                            w /= 1000.0
                        if w > 0:
                            when_val = w
                    except (TypeError, ValueError):
                        when_val = None

                prog_val: Optional[float] = None
                raw_prog = data.get("progress")
                if raw_prog is not None and raw_prog != "":
                    try:
                        p = float(raw_prog)
                        if p > 1.0:
                            p /= 100.0
                        prog_val = max(0.0, min(1.0, p))
                    except (TypeError, ValueError):
                        prog_val = None

                return NotificationRequest(
                    title=str(data.get("title") or default_title)[:120],
                    message=str(data.get("message") or data.get("text") or "")[:1000],
                    sound=str(data.get("sound", "default") or "none").strip(),
                    urgency=str(data.get("urgency") or "normal").strip().lower(),
                    duration=max(2, min(60, int(data.get("duration", 7) or 7))),
                    popup=bool(data.get("popup", False)),
                    tag=tag,
                    chronometer=chronometer,
                    when=when_val,
                    clear=clear,
                    progress=prog_val,
                )
        except Exception:
            pass
    return NotificationRequest(title="Home Assistant", message=text[:1000], sound="default")


@dataclass
class _LiveNotification:
    tag: str
    title: str
    base_message: str
    urgency: str
    duration: int
    started_at: float
    when: float
    stop_event: threading.Event = field(default_factory=threading.Event)


class NotificationManager:
    """Routes incoming HA notifications and sound commands to OS native APIs + optional banner."""

    def __init__(
        self,
        cfg: dict,
        state: AppState,
        backend: PlatformBackend,
        on_popup_banner: Optional[Callable[[NotificationRequest], None]] = None,
        tick_interval: Optional[float] = None,
    ) -> None:
        self.cfg = cfg
        self.state = state
        self.backend = backend
        self._on_popup_banner = on_popup_banner
        self._tick_interval = tick_interval  # None = adaptive (3s / 5s / 10s)
        self._live_lock = threading.Lock()
        self._live_tasks: dict[str, _LiveNotification] = {}
        self.state["notifications_enabled"] = bool(cfg.get("notifications_enabled", True))
        self.state["notifications_muted"] = bool(cfg.get("notifications_muted", False))
        self.state["notification_sounds"] = bool(cfg.get("notification_sounds", True))

    def stop(self) -> None:
        """Stop all active live countdown notification threads."""
        with self._live_lock:
            tasks = list(self._live_tasks.values())
            self._live_tasks.clear()
        for task in tasks:
            task.stop_event.set()

    def _cancel_live_task(self, tag: str) -> Optional[_LiveNotification]:
        if not tag:
            return None
        with self._live_lock:
            old = self._live_tasks.pop(tag, None)
        if old is not None:
            old.stop_event.set()
        return old

    def _build_live_request(self, task: _LiveNotification, now: float, *, is_update: bool) -> tuple[NotificationRequest, float]:
        remaining = max(0.0, task.when - now)
        total = max(1.0, task.when - task.started_at)
        elapsed = max(0.0, now - task.started_at)
        progress = min(1.0, max(0.0, elapsed / total)) if remaining > 0 else 1.0

        if remaining > 0:
            progress_text = f"Pozostało {format_remaining_time(remaining)}"
            prefix = f"⏱ {progress_text}"
        else:
            progress_text = "Kończenie..."
            prefix = "⏱ Kończenie..."

        msg = f"{prefix} • {task.base_message}" if task.base_message else prefix
        req = NotificationRequest(
            title=task.title,
            message=msg,
            sound="none",
            urgency=task.urgency,
            duration=task.duration,
            popup=False,
            tag=task.tag,
            chronometer=True,
            when=task.when,
            clear=False,
            progress=progress,
            progress_text=progress_text,
            is_update=is_update,
        )
        return req, remaining

    def _next_interval(self, remaining: float) -> float:
        if self._tick_interval is not None:
            return max(0.02, float(self._tick_interval))
        if remaining <= 60:
            return 3.0
        if remaining <= 600:
            return 5.0
        return 10.0

    def _start_live_chronometer(self, req: NotificationRequest) -> bool:
        tag = req.tag or "_chronometer"
        now = time.time()
        old = self._cancel_live_task(tag)

        # Preserve original start time if ETA is updated for an already running timer
        started_at = now
        if old is not None and req.when is not None and old.started_at < req.when:
            started_at = old.started_at

        task = _LiveNotification(
            tag=tag,
            title=req.title or "Home Assistant",
            base_message=req.message or "",
            urgency=req.urgency,
            duration=req.duration,
            started_at=started_at,
            when=float(req.when or now),
        )
        with self._live_lock:
            self._live_tasks[tag] = task

        first_req, remaining = self._build_live_request(task, now, is_update=False)
        log.info(
            "Live notification: [%s] %s (tag=%s, progress=%.0f%%)",
            first_req.title,
            first_req.message,
            tag,
            (first_req.progress or 0.0) * 100,
        )
        ok = self.backend.show_notification(first_req)

        if req.popup and self._on_popup_banner is not None:
            try:
                self._on_popup_banner(first_req)
            except Exception as ex:
                log.warning("Popup banner error: %s", ex)

        if self.state.get("notification_sounds", True) and req.sound.lower() not in ("none", "off", "silent", ""):
            self.backend.play_sound(req.sound)

        if remaining > 0:
            t = threading.Thread(
                target=self._live_loop,
                args=(task,),
                daemon=True,
                name=f"DeskLinkLiveNotif-{tag[:20]}",
            )
            t.start()
        return ok

    def _live_loop(self, task: _LiveNotification) -> None:
        deadline_cap = time.time() + _MAX_LIVE_LIFETIME_S
        while not task.stop_event.is_set():
            now = time.time()
            if now >= deadline_cap:
                break
            remaining = max(0.0, task.when - now)
            wait_s = self._next_interval(remaining)
            if task.stop_event.wait(wait_s):
                break
            now = time.time()
            rem_after = max(0.0, task.when - now)
            if not self.state.get("notifications_enabled", True) or self.state.get("notifications_muted", False):
                if rem_after <= 0:
                    break
                continue
            upd_req, rem_after = self._build_live_request(task, now, is_update=True)
            try:
                self.backend.show_notification(upd_req)
            except Exception as ex:
                log.debug("Live notification update error (%s): %s", task.tag, ex)
            if rem_after <= 0:
                break

    def handle_notify(self, raw_payload: str) -> bool:
        req = parse_notification_payload(raw_payload)

        # Always honor clear requests (even when muted) so stale live notifications close cleanly
        if req.clear:
            if not req.tag:
                return False
            self._cancel_live_task(req.tag)
            log.info("Clearing notification tag=%s", req.tag)
            return self.backend.close_notification(req.tag)

        if not self.state.get("notifications_enabled", True) or self.state.get("notifications_muted", False):
            log.info(
                "Notification suppressed (enabled=%s, muted=%s)",
                self.state.get("notifications_enabled"),
                self.state.get("notifications_muted"),
            )
            return False

        if not req.message and not req.title:
            return False

        if req.chronometer and req.when is not None:
            return self._start_live_chronometer(req)

        # Non-chronometer notification with same tag cancels any prior countdown
        if req.tag:
            self._cancel_live_task(req.tag)

        log.info("Notification: [%s] %s (sound=%s, popup=%s, tag=%s)", req.title, req.message, req.sound, req.popup, req.tag)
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
            log.info(
                "Sound suppressed (notification_sounds=%s, muted=%s)",
                self.state.get("notification_sounds"),
                self.state.get("notifications_muted"),
            )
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
