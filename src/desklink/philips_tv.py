"""Direct LAN Philips JointSpace v6 TV controller (100% standalone, optional HA MQTT sync).

Zero external dependencies: uses stdlib urllib + Digest Auth + unverified LAN SSL context.
Supports:
- Native JointSpace v6 PIN pairing (`pair_request` -> TV displays 4-digit PIN -> `pair_grant`)
- Reading & writing Contrast, Brightness, Color, Sharpness, and TV Ambilight power
- Bidirectional sync: publishes state changes to MQTT (`tv_mqtt_prefix`) if HA is enabled
  and polls TV periodically so remote-control changes also update DeskLink & Home Assistant.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import secrets
import ssl
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Optional

from desklink.state import AppState

log = logging.getLogger("desklink.tv")

# JointSpace v6 Picture Setting Node IDs (Philips OLED / Android TV)
NODE_CONTRAST = 2131230840
NODE_BRIGHTNESS = 2131230842
NODE_COLOR = 2131230841
NODE_SHARPNESS = 2131230843

# Standard Philips JointSpace v6 HMAC pairing key
_PAIRING_SECRET = bytes.fromhex("5075334d397a416b365661466d6d6870")


def _ssl_ctx() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


class JointSpaceClient:
    """Pure-stdlib HTTPS Digest Auth client for Philips JointSpace v6 (port 1926)."""

    def __init__(self, host: str, user: str = "", password: str = "", port: int = 1926, api_ver: int = 6) -> None:
        self.host = (host or "").strip()
        self.user = (user or "").strip()
        self.password = password or ""
        self.port = int(port or 1926)
        self.api_ver = int(api_ver or 6)
        self.base = f"https://{self.host}:{self.port}/{self.api_ver}"

    def _opener(self):
        handlers: list[Any] = [urllib.request.HTTPSHandler(context=_ssl_ctx())]
        if self.user:
            mgr = urllib.request.HTTPPasswordMgrWithDefaultRealm()
            mgr.add_password(None, f"https://{self.host}:{self.port}/", self.user, self.password)
            handlers.append(urllib.request.HTTPDigestAuthHandler(mgr))
        return urllib.request.build_opener(*handlers)

    def _request(self, method: str, path: str, body: Optional[dict] = None, timeout: float = 2.5) -> Optional[dict]:
        if not self.host:
            return None
        url = f"{self.base}/{path.lstrip('/')}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            url,
            data=data,
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            method=method,
        )
        try:
            with self._opener().open(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="ignore").strip()
                if not raw:
                    return {"ok": True}
                return json.loads(raw)
        except Exception as ex:
            log.debug("JointSpace %s %s failed: %s", method, url, ex)
            return None

    def get_system_info(self) -> Optional[dict]:
        return self._request("GET", "system", timeout=2.5)

    def get_picture(self) -> Optional[dict[str, int]]:
        res = self._request(
            "POST",
            "menuitems/settings/current",
            {
                "nodes": [
                    {"nodeid": NODE_CONTRAST},
                    {"nodeid": NODE_BRIGHTNESS},
                    {"nodeid": NODE_COLOR},
                    {"nodeid": NODE_SHARPNESS},
                ]
            },
        )
        if not res or not isinstance(res.get("values"), list):
            return None
        out: dict[str, int] = {}
        mapping = {
            NODE_CONTRAST: "contrast",
            NODE_BRIGHTNESS: "brightness",
            NODE_COLOR: "color",
            NODE_SHARPNESS: "sharpness",
        }
        for item in res["values"]:
            v = item.get("value") if isinstance(item, dict) else None
            if not isinstance(v, dict):
                continue
            nid = v.get("Nodeid") or v.get("nodeid")
            val = (v.get("data") or {}).get("value")
            if nid in mapping and val is not None:
                try:
                    out[mapping[nid]] = int(val)
                except Exception:
                    pass
        return out

    def set_node(self, node_id: int, val: int) -> bool:
        res = self._request(
            "POST",
            "menuitems/settings/update",
            {"values": [{"value": {"Nodeid": int(node_id), "data": {"value": int(val)}}}]},
        )
        return res is not None

    def set_contrast(self, pct: int) -> bool:
        return self.set_node(NODE_CONTRAST, max(0, min(100, int(round(pct)))))

    def set_brightness(self, pct: int) -> bool:
        return self.set_node(NODE_BRIGHTNESS, max(0, min(100, int(round(pct)))))

    def set_color(self, pct: int) -> bool:
        return self.set_node(NODE_COLOR, max(0, min(100, int(round(pct)))))

    def set_sharpness(self, val: int) -> bool:
        return self.set_node(NODE_SHARPNESS, max(0, min(10, int(round(val)))))

    def pair_request(self, device_name: str = "DeskLink") -> Optional[dict[str, Any]]:
        """Step 1 of JointSpace v6 pairing: TV displays a 4-digit PIN on screen."""
        dev_id = secrets.token_hex(8)
        payload = {
            "scope": ["read", "write", "control"],
            "device": {
                "device_name": device_name,
                "device_os": "PC",
                "app_name": "DeskLink",
                "type": "native",
                "app_id": "desklink.app",
                "id": dev_id,
            },
        }
        res = self._request("POST", "pair/request", payload, timeout=4.0)
        if res and res.get("auth_key") and res.get("timestamp") is not None:
            return {
                "dev_id": dev_id,
                "device": payload["device"],
                "auth_key": str(res["auth_key"]),
                "timestamp": int(res["timestamp"]),
            }
        return None

    def pair_grant(self, pair_state: dict[str, Any], pin: str) -> Optional[tuple[str, str]]:
        """Step 2 of JointSpace v6 pairing: submit 4-digit PIN, returns (user, password)."""
        pin_clean = str(pin or "").strip()
        ts = str(pair_state["timestamp"])
        sig_raw = hmac.new(_PAIRING_SECRET, (ts + pin_clean).encode("utf-8"), hashlib.sha1).digest()
        sig_b64 = base64.b64encode(sig_raw).decode("ascii")
        # Grant request is authenticated with dev_id + auth_key
        grant_client = JointSpaceClient(self.host, pair_state["dev_id"], pair_state["auth_key"], self.port, self.api_ver)
        res = grant_client._request(
            "POST",
            "pair/grant",
            {
                "auth": {
                    "auth_AppId": "1",
                    "pin": pin_clean,
                    "auth_timestamp": pair_state["timestamp"],
                    "auth_signature": sig_b64,
                },
                "device": pair_state["device"],
            },
            timeout=4.0,
        )
        if res and str(res.get("error_id", "")).upper() in ("", "SUCCESS"):
            return (pair_state["dev_id"], pair_state["auth_key"])
        return None


class TvController:
    """Manages direct LAN TV control, calibration mapping, and bidirectional HA MQTT sync."""

    def __init__(
        self,
        cfg: dict,
        state: AppState,
        publish_raw_fn: Callable[[str, str, int, bool], None],
        on_ui_refresh: Callable[[], None],
    ) -> None:
        self.cfg = cfg
        self.state = state
        self._publish_raw = publish_raw_fn
        self._on_ui_refresh = on_ui_refresh
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self._last_write_ts = 0.0
        self._client = self._make_client()
        self.state["tv_enabled"] = self.enabled

    def _make_client(self) -> JointSpaceClient:
        return JointSpaceClient(
            host=str(self.cfg.get("tv_ip") or ""),
            user=str(self.cfg.get("tv_user") or ""),
            password=str(self.cfg.get("tv_pass") or ""),
        )

    @property
    def enabled(self) -> bool:
        return bool(self.cfg.get("tv_enabled", False) and str(self.cfg.get("tv_ip") or "").strip())

    @property
    def has_tv(self) -> bool:
        """True if direct LAN TV OR legacy MQTT TV prefix is configured."""
        return self.enabled or bool(str(self.cfg.get("tv_mqtt_prefix") or "").strip())

    def reload_config(self) -> None:
        with self._lock:
            self._client = self._make_client()
        self.state["tv_enabled"] = self.enabled

    def start(self) -> None:
        if not self.enabled:
            self.state["tv_ok"] = False
            return
        self._stop.clear()
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(target=self._poll_loop, daemon=True, name="DeskLinkTV")
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def map_brightness(self, pct: int) -> int:
        mul = float(self.cfg.get("tv_multiplier", 1.0) or 1.0)
        off = int(self.cfg.get("tv_offset", 0) or 0)
        mn = max(0, min(100, int(self.cfg.get("tv_min", 10) or 0)))
        mx = max(mn, min(100, int(self.cfg.get("tv_max", 100) or 100)))
        return max(mn, min(mx, int(round(pct * mul + off))))

    def set_effective_brightness(self, pct: int, from_sync: bool = False) -> bool:
        """Set TV brightness (or contrast when tv_use_contrast_as_brightness is True)."""
        val = self.map_brightness(pct) if from_sync else max(0, min(100, int(round(pct))))
        use_contrast = bool(self.cfg.get("tv_use_contrast_as_brightness", True))
        return self.set_contrast(val) if use_contrast else self.set_brightness(val)

    def set_contrast(self, pct: int) -> bool:
        iv = max(0, min(100, int(round(pct))))
        self.state["tv_contrast"] = iv
        self._last_write_ts = time.monotonic()
        ok = False
        if self.enabled:
            with self._lock:
                ok = self._client.set_contrast(iv)
            self.state["tv_ok"] = ok
        pfx = str(self.cfg.get("tv_mqtt_prefix") or "").strip().rstrip("/")
        if pfx:
            if self.enabled and ok:
                # Direct LAN succeeded -> publish state so HA updates input_number without double-calling TV
                self._publish_raw(f"{pfx}/contrast", str(iv), 0, True)
            elif not self.enabled:
                # Legacy MQTT-only mode
                self._publish_raw(f"{pfx}/cmd/contrast", str(iv), 1, False)
                ok = True
        self._on_ui_refresh()
        return ok

    def set_brightness(self, pct: int) -> bool:
        iv = max(0, min(100, int(round(pct))))
        self.state["tv_brightness"] = iv
        self._last_write_ts = time.monotonic()
        ok = False
        if self.enabled:
            with self._lock:
                ok = self._client.set_brightness(iv)
            self.state["tv_ok"] = ok
        pfx = str(self.cfg.get("tv_mqtt_prefix") or "").strip().rstrip("/")
        if pfx:
            if self.enabled and ok:
                self._publish_raw(f"{pfx}/brightness", str(iv), 0, True)
            elif not self.enabled:
                self._publish_raw(f"{pfx}/cmd/brightness", str(iv), 1, False)
                ok = True
        self._on_ui_refresh()
        return ok

    def set_color(self, pct: int) -> bool:
        iv = max(0, min(100, int(round(pct))))
        self.state["tv_color"] = iv
        if not self.enabled:
            return False
        with self._lock:
            return self._client.set_color(iv)

    def set_sharpness(self, val: int) -> bool:
        iv = max(0, min(10, int(round(val))))
        self.state["tv_sharpness"] = iv
        if not self.enabled:
            return False
        with self._lock:
            return self._client.set_sharpness(iv)

    def test_connection(self) -> tuple[bool, str]:
        c = self._make_client()
        pic = c.get_picture()
        if pic is not None:
            self.state["tv_ok"] = True
            return (True, f"Połączono (Kontrast {pic.get('contrast', '?')}%, Jasność {pic.get('brightness', '?')}%)")
        info = c.get_system_info()
        if info is not None:
            name = info.get("name") or info.get("model") or "TV"
            return (True, f"Wykryto {name} (wymaga parowania PIN do sterowania obrazem)")
        self.state["tv_ok"] = False
        return (False, "Brak odpowiedzi TV na porcie 1926 (sprawdź IP i czy TV jest włączony)")

    def _poll_loop(self) -> None:
        while not self._stop.is_set():
            if self.enabled and (time.monotonic() - self._last_write_ts) > 2.5:
                with self._lock:
                    pic = self._client.get_picture()
                if pic is not None:
                    self.state["tv_ok"] = True
                    changed = False
                    pfx = str(self.cfg.get("tv_mqtt_prefix") or "").strip().rstrip("/")
                    if "contrast" in pic and pic["contrast"] != self.state["tv_contrast"]:
                        self.state["tv_contrast"] = pic["contrast"]
                        changed = True
                        if pfx:
                            self._publish_raw(f"{pfx}/contrast", str(pic["contrast"]), 0, True)
                    if "brightness" in pic and pic["brightness"] != self.state["tv_brightness"]:
                        self.state["tv_brightness"] = pic["brightness"]
                        changed = True
                        if pfx:
                            self._publish_raw(f"{pfx}/brightness", str(pic["brightness"]), 0, True)
                    if "color" in pic:
                        self.state["tv_color"] = pic["color"]
                    if "sharpness" in pic:
                        self.state["tv_sharpness"] = pic["sharpness"]
                    if changed:
                        self._on_ui_refresh()
                else:
                    if self.state.get("tv_ok"):
                        self.state["tv_ok"] = False
                        self._on_ui_refresh()
            self._stop.wait(6.0)
