"""Windows Display control: WMI + DDC/CI (dxva2.dll) + Display Power State + Fn key sync."""
from __future__ import annotations

import ctypes
from ctypes import wintypes as wt
import logging
import os
import re
import threading
import time
from typing import Callable, Optional

from desklink.backends.base import DdcMonitorCaps, MonitorInfo

log = logging.getLogger("desklink.win.display")

_ddc_lock = threading.Lock()


class _PHYSICAL_MONITOR(ctypes.Structure):
    _fields_ = [("hPhysicalMonitor", wt.HANDLE), ("szPhysicalMonitorDescription", wt.WCHAR * 128)]


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wt.DWORD),
        ("Data2", wt.WORD),
        ("Data3", wt.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class _POWERBROADCAST_SETTING(ctypes.Structure):
    _fields_ = [
        ("PowerSetting", _GUID),
        ("DataLength", wt.DWORD),
        ("Data", ctypes.c_ubyte * 1),
    ]


def parse_ddc_vcp_caps(caps_str: str) -> dict[int, list[int]]:
    """Parse MCCS capabilities string 'vcp(...)' -> {code_int: [supported_vals]}."""
    result: dict[int, list[int]] = {}
    if not caps_str:
        return result
    m = re.search(r"vcp\s*\(", caps_str, re.IGNORECASE)
    if not m:
        return result
    idx = m.end()
    depth = 1
    buf = []
    while idx < len(caps_str) and depth > 0:
        ch = caps_str[idx]
        if ch == "(":
            depth += 1
            buf.append(ch)
        elif ch == ")":
            depth -= 1
            if depth > 0:
                buf.append(ch)
        else:
            buf.append(ch)
        idx += 1
    body = "".join(buf)
    i, n = 0, len(body)
    while i < n:
        while i < n and body[i].isspace():
            i += 1
        if i >= n:
            break
        m_code = re.match(r"([0-9A-Fa-f]{2})", body[i:])
        if not m_code:
            i += 1
            continue
        code = int(m_code.group(1), 16)
        i += 2
        while i < n and body[i].isspace():
            i += 1
        vals: list[int] = []
        if i < n and body[i] == "(":
            i += 1
            start = i
            while i < n and body[i] != ")":
                i += 1
            for tok in re.findall(r"[0-9A-Fa-f]{2}", body[start:i]):
                v = int(tok, 16)
                if v not in vals:
                    vals.append(v)
            if i < n and body[i] == ")":
                i += 1
        result[code] = vals
    return result


def list_monitors() -> list[MonitorInfo]:
    try:
        import screen_brightness_control as sbc

        logging.getLogger("screen_brightness_control").setLevel(logging.ERROR)
        try:
            infos = sbc.list_monitors_info(allow_duplicates=True)
        except Exception:
            infos = sbc.list_monitors_info()
    except Exception:
        return []

    out: list[MonitorInfo] = []
    for m in infos:
        meth = m.get("method")
        meth_name = getattr(meth, "__name__", str(meth)).lower()
        out.append(
            MonitorInfo(
                index=int(m.get("index", 0)),
                name=(m.get("name") or "Monitor")[:24],
                method=meth_name,
                is_internal=("wmi" in meth_name),
            )
        )
    return out


def get_monitor_brightness(mon: MonitorInfo) -> Optional[int]:
    try:
        import screen_brightness_control as sbc

        logging.getLogger("screen_brightness_control").setLevel(logging.CRITICAL)
        if "vcp" in mon.method:
            v = sbc.windows.VCP.get_brightness(display=mon.index, max_tries=2)
        else:
            v = sbc.get_brightness(display=mon.index, method=mon.method)
        return int(v[0] if isinstance(v, list) else v)
    except Exception:
        return None


def set_monitor_brightness(mon: MonitorInfo, pct: int) -> bool:
    try:
        import screen_brightness_control as sbc

        if "vcp" in mon.method:
            sbc.windows.VCP.set_brightness(pct, display=mon.index, max_tries=4)
        else:
            sbc.set_brightness(pct, display=mon.index, method=mon.method)
        return True
    except Exception as ex:
        log.warning("Set brightness failed for %s (%s): %s", mon.name, mon.method, ex)
        return False


def _ddc_with_monitors(fn):
    with _ddc_lock:
        user32 = ctypes.windll.user32
        dxva2 = ctypes.windll.dxva2
        hmonitors = []
        MonitorEnumProc = ctypes.WINFUNCTYPE(wt.BOOL, wt.HMONITOR, wt.HDC, ctypes.POINTER(wt.RECT), wt.LPARAM)

        def _cb(hMon, hdc, rect, lparam):
            hmonitors.append(hMon)
            return True

        user32.EnumDisplayMonitors(0, 0, MonitorEnumProc(_cb), 0)
        handles = []
        try:
            for hMon in hmonitors:
                cnt = wt.DWORD()
                if dxva2.GetNumberOfPhysicalMonitorsFromHMONITOR(hMon, ctypes.byref(cnt)) and cnt.value > 0:
                    arr = (_PHYSICAL_MONITOR * cnt.value)()
                    if dxva2.GetPhysicalMonitorsFromHMONITOR(hMon, cnt, arr):
                        for i in range(cnt.value):
                            handles.append((len(handles), arr[i].szPhysicalMonitorDescription, arr[i].hPhysicalMonitor))
            return fn(handles, dxva2)
        finally:
            for _, _, h in handles:
                try:
                    dxva2.DestroyPhysicalMonitor(h)
                except Exception:
                    pass


def ddc_probe_monitors() -> list[DdcMonitorCaps]:
    def _run(handles, dxva2):
        found: list[DdcMonitorCaps] = []
        for idx, desc, h in handles:
            length = wt.DWORD()
            caps_str = ""
            if dxva2.GetCapabilitiesStringLength(h, ctypes.byref(length)) and 0 < length.value < 8192:
                buf = ctypes.create_string_buffer(length.value)
                if dxva2.CapabilitiesRequestAndCapabilitiesReply(h, buf, length):
                    caps_str = buf.value.decode("ascii", errors="ignore")
            vcp_caps = parse_ddc_vcp_caps(caps_str)
            if not vcp_caps:
                cur_t, max_t = wt.DWORD(), wt.DWORD()
                if dxva2.GetVCPFeatureAndVCPFeatureReply(h, wt.BYTE(0x10), None, ctypes.byref(cur_t), ctypes.byref(max_t)):
                    vcp_caps[0x10] = []
                if dxva2.GetVCPFeatureAndVCPFeatureReply(h, wt.BYTE(0x12), None, ctypes.byref(cur_t), ctypes.byref(max_t)):
                    vcp_caps[0x12] = []
            if not vcp_caps:
                continue
            model_m = re.search(r"model\(([^)]+)\)", caps_str, re.IGNORECASE)
            if not model_m:
                model_m = re.search(r"type\([^)]+\)\s*([A-Za-z0-9_-]{3,24})\s*cmds\(", caps_str, re.IGNORECASE)
            model_name = model_m.group(1).strip() if model_m else (desc or f"Monitor {idx + 1}")
            values: dict[int, tuple[int, int]] = {}
            for code in (0x10, 0x12, 0x14, 0x15, 0x16, 0x18, 0x1A, 0x60, 0x62, 0x8D, 0xD6, 0xDC):
                if code not in vcp_caps:
                    continue
                cur_v, max_v = wt.DWORD(), wt.DWORD()
                if dxva2.GetVCPFeatureAndVCPFeatureReply(h, wt.BYTE(code), None, ctypes.byref(cur_v), ctypes.byref(max_v)):
                    val = int(cur_v.value) & 0xFF if code in (0x14, 0x15, 0x60, 0x8D, 0xD6, 0xDC) else int(cur_v.value)
                    values[code] = (val, int(max_v.value) or 100)
            found.append(DdcMonitorCaps(index=idx, name=model_name, caps_str=caps_str, vcp_caps=vcp_caps, values=values))
        return found

    try:
        return _ddc_with_monitors(_run) or []
    except Exception as ex:
        log.warning("DDC probe error: %s", ex)
        return []


def ddc_set_vcp(mon_index: int, code: int, value: int) -> bool:
    def _run(handles, dxva2):
        for idx, _, h in handles:
            if idx == mon_index:
                return bool(dxva2.SetVCPFeature(h, wt.BYTE(code), wt.DWORD(int(value))))
        return False

    try:
        return bool(_ddc_with_monitors(_run))
    except Exception as ex:
        log.warning("DDC set VCP 0x%02X=%s error: %s", code, value, ex)
        return False


def set_ext_contrast(pct: int) -> bool:
    pct = max(0, min(100, int(round(float(pct)))))

    def _run(handles, dxva2):
        for _, _, h in handles:
            cur_v, max_v = wt.DWORD(), wt.DWORD()
            if dxva2.GetVCPFeatureAndVCPFeatureReply(h, wt.BYTE(0x12), None, ctypes.byref(cur_v), ctypes.byref(max_v)):
                if dxva2.SetVCPFeature(h, wt.BYTE(0x12), wt.DWORD(pct)):
                    return True
        return False

    try:
        return bool(_ddc_with_monitors(_run))
    except Exception:
        return False


def start_display_power_monitor(
    stop_event: threading.Event,
    on_display_power: Callable[[bool], None],
    on_suspend: Callable[[], None],
) -> None:
    def _worker() -> None:
        try:
            import win32gui

            WM_QUERYENDSESSION = 0x0011
            WM_ENDSESSION = 0x0016
            WM_POWERBROADCAST = 0x0218
            PBT_POWERSETTINGCHANGE = 0x8013
            guid_console = _GUID(
                0x6FE69556,
                0x704A,
                0x47A0,
                (ctypes.c_ubyte * 8)(0x8F, 0x24, 0xC2, 0x8D, 0x93, 0x6F, 0xDA, 0x47),
            )
            suspend_called = {"ts": 0.0}

            def _trigger_suspend() -> None:
                now = time.monotonic()
                if (now - suspend_called["ts"]) < 2.0:
                    return
                suspend_called["ts"] = now
                try:
                    on_suspend()
                except Exception as ex:
                    log.error("on_suspend callback error: %s", ex)

            def wnd_proc(hwnd, msg, wparam, lparam):
                if msg == WM_QUERYENDSESSION:
                    _trigger_suspend()
                    return 1
                if msg == WM_ENDSESSION and wparam:
                    _trigger_suspend()
                    return 0
                if msg == WM_POWERBROADCAST and wparam == 0x0004:  # PBT_APMSUSPEND
                    _trigger_suspend()
                    return 1
                if msg == WM_POWERBROADCAST and wparam == PBT_POWERSETTINGCHANGE and lparam:
                    try:
                        pbs = ctypes.cast(lparam, ctypes.POINTER(_POWERBROADCAST_SETTING)).contents
                        if pbs.PowerSetting.Data1 == 0x6FE69556 and pbs.DataLength >= 1:
                            on_display_power(int(pbs.Data[0]) != 0)
                    except Exception as ex:
                        log.error("Display power parse error: %s", ex)
                    return 1
                return win32gui.DefWindowProc(hwnd, msg, wparam, lparam)

            wc = win32gui.WNDCLASS()
            wc.lpfnWndProc = wnd_proc
            wc.lpszClassName = f"DeskLinkDisplayMon_{os.getpid()}"
            wc.hInstance = win32gui.GetModuleHandle(None)
            cls_atom = win32gui.RegisterClass(wc)
            hwnd = win32gui.CreateWindowEx(0, cls_atom, "DeskLinkDisplayMon", 0, 0, 0, 0, 0, 0, 0, wc.hInstance, None)

            reg_fn = ctypes.windll.user32.RegisterPowerSettingNotification
            reg_fn.argtypes = [wt.HANDLE, ctypes.POINTER(_GUID), wt.DWORD]
            reg_fn.restype = wt.HANDLE
            notify_handle = reg_fn(hwnd, ctypes.byref(guid_console), 0)

            def _watch_stop() -> None:
                stop_event.wait()
                try:
                    ctypes.windll.user32.PostMessageW(hwnd, 0x0012, 0, 0)  # WM_QUIT
                except Exception:
                    pass

            threading.Thread(target=_watch_stop, daemon=True, name="DeskLinkDisplayMonStop").start()

            msg = wt.MSG()
            get_msg = ctypes.windll.user32.GetMessageW
            try:
                while not stop_event.is_set():
                    if get_msg(ctypes.byref(msg), hwnd, 0, 0) <= 0:
                        break
                    ctypes.windll.user32.TranslateMessage(ctypes.byref(msg))
                    ctypes.windll.user32.DispatchMessageW(ctypes.byref(msg))
            finally:
                if notify_handle:
                    try:
                        ctypes.windll.user32.UnregisterPowerSettingNotification(notify_handle)
                    except Exception:
                        pass
                try:
                    win32gui.DestroyWindow(hwnd)
                except Exception:
                    pass
        except Exception as ex:
            log.warning("Display power monitor stopped: %s", ex)

    threading.Thread(target=_worker, daemon=True, name="DeskLinkDisplayMon").start()


def start_fn_key_watcher(
    stop_event: threading.Event,
    on_fn_brightness: Callable[[int, int], None],
) -> None:
    def _worker() -> None:
        last_wmi: Optional[int] = None
        fail_streak = 0
        while not stop_event.is_set():
            stop_event.wait(0.4)
            if stop_event.is_set():
                break
            try:
                import screen_brightness_control as sbc

                v = sbc.get_brightness(display=0, method="wmi")
                cur = int(v[0] if isinstance(v, list) else v)
                fail_streak = 0
            except Exception:
                last_wmi = None
                fail_streak += 1
                if fail_streak >= 5:
                    log.info("No WMI laptop backlight detected — stopping Fn brightness watcher")
                    return
                continue
            if last_wmi is None:
                last_wmi = cur
                continue
            if cur != last_wmi:
                time.sleep(0.12)
                try:
                    v2 = sbc.get_brightness(display=0, method="wmi")
                    cur = int(v2[0] if isinstance(v2, list) else v2)
                except Exception:
                    pass
                delta = cur - last_wmi
                last_wmi = cur
                if delta != 0:
                    on_fn_brightness(cur, delta)

    threading.Thread(target=_worker, daemon=True, name="DeskLinkFnSync").start()
