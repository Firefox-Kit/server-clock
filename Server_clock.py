#!/usr/bin/env python3
"""
Server Clock — Compact Edition (HTML / WebView2)
- Window size follows the screen: the same share of any screen as 560x224 on 2560x1440, and never
  smaller than 420x168 logical pixels; adapts when the resolution or the monitor changes
- Dragging any corner resizes the window and all of its contents in proportion
- Clamped within screen working-area boundaries on move, resize, and log expansion
- Pinned to screen top-left (0, 0 working area) and UI anchored top-left
- Braun Matte (#EFECE6) title bar with status dot, status text, English dropdown menu
  to the left of Minimize (Reset Position / Reset Size), and Windows native system icons
- Log toggle expands/contracts only below the footer without changing main screen height
- Custom overlay Log scrollbar with reliable auto-hide on pointer leave / slider release
- Server time measured to within the network round trip by locating the server's second rollover
- Caches, and servers known to date their answers late or ahead, are recognised and read accordingly
- Automatic server re-sync every 60 seconds; after repeated connection failures the displayed time
  resets to 0 (once any armed alert has finished) and the server is retried at growing intervals
- Alert beeps queued on the audio clock so they stay on time while the window is minimized
- Countdown beep seconds set in the dropdown menu like a print dialog's page field (1-5, 8, 11-13)
- Volume feedback beep plays only after drag release, scroll end, or arrow keyup
"""

import base64
import ctypes
import datetime
import email.utils
import http.client
import io
import json
import math
import os
import re
import socket
import ssl
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request

try:
    import webview
except ImportError as exc:
    raise SystemExit(
        "pywebview is required to run or build ServerClock_compact.exe.\n"
        "Install with: pip install pywebview"
    ) from exc


DEFAULT_SERVER_URL = "https://www.time.gov"

# Server time measurement
PROBE_TIMEOUT_S = 4.0
MAX_PROBES = 12
MAX_TRIES = 40  # The same with those that brought nothing usable: no answer may keep a sync going forever
MAX_REDIRECTS = 5
SYNC_BUDGET_S = 8.0
SYNC_LIMIT_S = 12.0  # The same when the measurement had to start over
SYNC_PRECISION_S = 0.025  # Stop once the range is this close to the network round trip
HINT_MARGIN_S = 0.01  # Re-sync probes land this far either side of the last known rollover
LAG_SHIFT_S = 0.1  # A rollover moving more than this between syncs means the Date header lags
LAG_HISTORY_S = 600.0
STEP_SYNCS = 3  # This many agreeing syncs after a single jump mean the server's clock was corrected
# Extra probes around the rollover found (+ is before it). Older Tomcats write a Date on request and
# reuse it for a second: the last probe, 0.9 s after the second one, then still gets the old one
AGREE_CHECKS_S = (0.15, -0.25, -0.45, -0.15)
FROZEN_MARGIN_S = 0.5  # A timestamp standing still this much longer than its step is a cached one
JSON_DATE_TOLERANCE_S = 60.0  # A JSON time further than this from the Date header is something else
JSON_API_URL = re.compile(r"timeapi|worldtime|(?<![a-z])(?:api|json)(?![a-z])", re.IGNORECASE)

# Where the Date header comes from: a cache may keep the one of the stored page
CLOCK_SPREAD_S = 1.2  # The whole seconds of a running clock stray this little from the local clock
OLD_COPY_S = 5.0  # A page dated this much before the redirect leading to it is a stored one
STORED_DATE_RANGE_S = (-1.0, 3.0)  # Current time minus (Date + Age) of a stored page, as measured
# Some servers refresh the header on a timer of their own, up to this much late. They are known by name,
# by traces of applications that only run on them or by the order of their headers
LATE_DATE_S = 1.03
LATE_DATE_SIGNS = (
    (
        "Server",
        r".*Microsoft-(IIS|HTTPAPI)|Kestrel|Cowboy|uvicorn|Apache-Coyote|lighttpd/1|fasthttp|Warp/|Rocket"
        r"|pekko-http|akka-http/10\.[2-9]|Ktor/([12]|3\.[0-5]|3\.6\.[0-2])\b|ESA$",
    ),
    ("uWebSockets", ""),
    ("X-Amz-Apigw-Id", ""),
    ("Set-Cookie", r"ASP\.NET_|ASPSESSIONID|\.ASPX|\.AspNetCore|ARRAffinity"),
    ("X-AspNet-Version", ""),
    ("X-AspNetMvc-Version", ""),
    ("X-Powered-By", r"ASP\.NET"),
    ("ETag", r'(W/)?"[0-9a-f]{10,16}:\d+"'),  # IIS
    ("X-Request-Id", r"[FG][\w-]{19}$"),  # Phoenix, which runs on Cowboy or Bandit
)
# http.sys, the part of Windows that answers for IIS, writes the headers it knows in this order, then all
# others and then the Date. That gives IIS away even without its name and any trace of ASP.NET
HTTP_SYS_ORDER = (
    "cache-control connection keep-alive pragma trailer transfer-encoding upgrade via warning allow"
    " content-length content-type content-encoding content-language content-location content-md5 content-range"
    " expires last-modified accept-ranges age etag location proxy-authenticate retry-after server set-cookie"
    " vary www-authenticate"
).split()
# These proxies and CDNs replace the header with an exact one of their own, whatever server is behind them
EXACT_DATE_FRONTS = re.compile(r"nginx|openresty|tengine|cloudflare|akamai|netlify|vercel|ston edge", re.IGNORECASE)
EXACT_DATE_HEADERS = ("X-Azure-Ref", "Akamai-GRN", "X-Timer")
# Cookies of load balancers and firewalls, whose clock is not the web server's
FRONT_COOKIES = re.compile(
    r"AWSALB|__?cf|cf_|visid_|incap_|nlbi_|_abck|ak_|bm_|BIGip|TS[0-9a-f]{6}|citrix_|NSC_|datadome", re.IGNORECASE
)

# Windows DWM & Win32 constants
DWMWA_WINDOW_CORNER_PREFERENCE = 33
DWMWCP_ROUND = 2
DWMWA_BORDER_COLOR = 34

WM_NCLBUTTONDOWN = 0x00A1
VK_LBUTTON = 0x01
VK_RBUTTON = 0x02
SM_SWAPBUTTON = 23

HTCAPTION = 2
HTBOTTOM = 15


class POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


# Isolated WinDLL instances so argtypes/restype never collide with pywebview's shared windll
_user32 = None
_dwmapi = None
if hasattr(ctypes, "WinDLL"):
    try:
        _user32 = ctypes.WinDLL("user32", use_last_error=True)
        _user32.ReleaseCapture.argtypes = []
        _user32.ReleaseCapture.restype = ctypes.c_bool
        _user32.PostMessageW.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint,
            ctypes.c_size_t,
            ctypes.c_ssize_t,
        ]
        _user32.PostMessageW.restype = ctypes.c_bool
        _user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
        _user32.GetAsyncKeyState.restype = ctypes.c_short
        _user32.GetCursorPos.argtypes = [ctypes.POINTER(POINT)]
        _user32.GetCursorPos.restype = ctypes.c_bool
        _user32.GetSystemMetrics.argtypes = [ctypes.c_int]
        _user32.GetSystemMetrics.restype = ctypes.c_int
        if hasattr(_user32, "GetDpiForWindow"):
            _user32.GetDpiForWindow.argtypes = [ctypes.c_void_p]
            _user32.GetDpiForWindow.restype = ctypes.c_uint
    except Exception:
        _user32 = None

    try:
        _dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
        _dwmapi.DwmSetWindowAttribute.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint,
            ctypes.c_void_p,
            ctypes.c_uint,
        ]
        _dwmapi.DwmSetWindowAttribute.restype = ctypes.c_long
    except Exception:
        _dwmapi = None


def _cursor_pos():
    """Cursor position on the screen in physical pixels, or None."""
    pt = POINT()
    if _user32 is None or not _user32.GetCursorPos(ctypes.byref(pt)):
        return None
    return pt.x, pt.y


def _cursor_lparam() -> int:
    x, y = _cursor_pos() or (0, 0)
    return ((y & 0xFFFF) << 16) | (x & 0xFFFF)


def _button_down() -> bool:
    """Whether the primary mouse button is held (the right one when the user has swapped them)."""
    if _user32 is None:
        return False
    key = VK_RBUTTON if _user32.GetSystemMetrics(SM_SWAPBUTTON) else VK_LBUTTON
    return bool(_user32.GetAsyncKeyState(key) & 0x8000)


def _rgb_to_colorref(r: int, g: int, b: int) -> int:
    return (b << 16) | (g << 8) | r


def _set_dwm_attr(hwnd: int, attr: int, value: int) -> None:
    if _dwmapi is None:
        return
    try:
        val = ctypes.c_int(value)
        _dwmapi.DwmSetWindowAttribute(
            ctypes.c_void_p(hwnd),
            ctypes.c_uint(attr),
            ctypes.byref(val),
            ctypes.sizeof(val),
        )
    except Exception:
        pass


HTML_APP = r"""<!DOCTYPE html>
<html lang="ko">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Server Clock</title>
<style>
  :root {
    --s: 1;
    --w-bg: #EFECE6;
    --w-ctrl: #E4E0D8;
    --w-field: #F7F5F0;
    --w-display: #F7F5F0;
    --w-ink: #1B1B1A;
    --w-muted: #66635C;
    --w-accent: #E05A1E;
    --w-wire: #C8C2B6;
    --danger: #DC2626;
    --safe: #22A06B;
    --vtimer-col-w: calc(42px * var(--s));
    --vol-col-w: calc(40px * var(--s));
    --right-gap: calc(6px * var(--s));
    --right-col-w: calc(var(--vtimer-col-w) + var(--vol-col-w) + var(--right-gap));
    --side-btn-w: calc(66px * var(--s));
    --col-gap: calc(8px * var(--s));
  }

  * { box-sizing: border-box; margin: 0; padding: 0; }
  html, body {
    width: 100%;
    height: 100%;
    background: var(--w-bg);
    color: var(--w-ink);
    font-family: "Ubuntu", "Segoe UI Light", "Segoe UI", "Malgun Gothic", sans-serif;
    font-weight: 300;
    overflow: hidden;
    -webkit-font-smoothing: antialiased;
    user-select: none;
  }

  .app-window {
    position: relative;
    width: 100%;
    height: 100%;
    background: var(--w-bg);
    border: 1px solid #C6C0B4;
    display: flex;
    flex-direction: column;
    align-items: stretch;
    justify-content: flex-start;
  }

  /* Everything above the log keeps the proportions of the 560x224 design (less the 1px window border) */
  .main-part {
    flex: 0 0 calc(224px * var(--s) - 2px);
    min-height: 0;
    display: flex;
    flex-direction: column;
  }

  /* Bottom resize hit edge (active only when log drawer is open) */
  .resize-edge { position: fixed; z-index: 900; display: none; }
  .resize-s { bottom: 0; left: 0; right: 0; height: 6px; cursor: ns-resize; }
  .resize-s.active { display: block; }

  /* Corners: resize the whole window in proportion */
  .resize-corner { position: fixed; z-index: 1100; width: 12px; height: 12px; }
  .resize-corner[data-dir="nw"] { top: 0; left: 0; cursor: nwse-resize; }
  .resize-corner[data-dir="ne"] { top: 0; right: 0; width: 6px; height: 6px; cursor: nesw-resize; }
  .resize-corner[data-dir="sw"] { bottom: 0; left: 0; cursor: nesw-resize; }
  .resize-corner[data-dir="se"] { bottom: 0; right: 0; cursor: nwse-resize; }

  /* Titlebar with Windows native Segoe Fluent Icons */
  .win-titlebar {
    height: calc(32px * var(--s));
    width: 100%;
    display: flex;
    align-items: center;
    justify-content: space-between;
    padding-left: calc(12px * var(--s));
    background: var(--w-bg);
    font-size: calc(12px * var(--s));
    user-select: none;
    flex-shrink: 0;
  }
  .win-title-drag {
    flex: 1;
    height: 100%;
    display: flex;
    align-items: center;
    gap: calc(8px * var(--s));
    font-weight: 400;
    min-width: 0;
  }
  .status-dot {
    width: calc(7px * var(--s));
    height: calc(7px * var(--s));
    border-radius: 50%;
    background: var(--safe);
    flex-shrink: 0;
  }
  .status-dot.syncing { background: #D9A404; }
  .status-dot.armed { background: var(--w-accent); }
  .status-dot.triggered { background: var(--safe); }
  .status-dot.error { background: var(--danger); }
  .status-text {
    color: var(--w-muted);
    font-size: calc(11.5px * var(--s));
    font-weight: 300;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }
  .status-text.error { color: var(--danger); }

  .win-controls {
    display: flex;
    align-items: stretch;
    height: 100%;
    flex-shrink: 0;
    position: relative;
  }
  .win-menu-wrap {
    position: relative;
    display: flex;
    align-items: stretch;
  }
  .win-caption-btn {
    width: calc(46px * var(--s));
    height: calc(32px * var(--s));
    border: none;
    background: transparent;
    color: var(--w-ink);
    font-family: "Segoe Fluent Icons", "Segoe MDL2 Assets", "Segoe UI Symbol", sans-serif;
    font-size: calc(10px * var(--s));
    line-height: 1;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    cursor: default;
    transition: background 0.1s ease, color 0.1s ease;
  }
  .win-caption-btn.menu-btn {
    width: calc(34px * var(--s));
    font-size: calc(9px * var(--s));
    color: var(--w-muted);
    cursor: pointer;
  }
  .win-caption-btn:hover { background: #E2DDD4; color: var(--w-ink); }
  .win-caption-btn:active { background: #D6D0C5; }
  .win-caption-btn.menu-btn.open { background: #E2DDD4; color: var(--w-ink); }
  .win-caption-btn.close-btn:hover { background: #C42B1C; color: #FFFFFF; }
  .win-caption-btn.close-btn:active { background: #A52215; color: #FFFFFF; }

  /* English Dropdown Menu (positioned directly left of Minimize) */
  .win-dropdown {
    display: none;
    position: absolute;
    top: calc(32px * var(--s));
    right: 0;
    min-width: calc(132px * var(--s));
    background: var(--w-field);
    border: 1px solid var(--w-wire);
    border-radius: calc(7px * var(--s));
    box-shadow: 0 8px 20px rgba(27, 27, 26, 0.14);
    padding: calc(4px * var(--s));
    z-index: 1000;
  }
  .win-dropdown.open { display: flex; flex-direction: column; gap: calc(2px * var(--s)); }
  .win-dropdown-item {
    width: 100%;
    border: none;
    border-radius: calc(5px * var(--s));
    background: transparent;
    color: var(--w-ink);
    font-family: inherit;
    font-size: calc(12px * var(--s));
    font-weight: 400;
    text-align: left;
    padding: calc(6px * var(--s)) calc(10px * var(--s));
    cursor: pointer;
    white-space: nowrap;
    transition: background 0.12s ease;
  }
  .win-dropdown-item:hover { background: #E4E0D8; }
  .alert-field {
    display: flex;
    flex-direction: column;
    gap: calc(4px * var(--s));
    width: calc(204px * var(--s));
    margin-top: calc(2px * var(--s));
    padding: calc(7px * var(--s)) calc(10px * var(--s)) calc(6px * var(--s));
    border-top: 1px solid var(--w-wire);
    font-size: calc(12px * var(--s));
    font-weight: 400;
  }
  .alert-row { display: flex; gap: calc(5px * var(--s)); }
  .alert-field input {
    flex: 1;
    min-width: 0;
    background: #FFFFFF;
    color: var(--w-ink);
    border: 1px solid var(--w-wire);
    border-radius: calc(5px * var(--s));
    padding: calc(5px * var(--s)) calc(8px * var(--s));
    font: inherit;
    font-variant-numeric: tabular-nums;
    outline: none;
    user-select: text;
  }
  .alert-field input:focus { border-color: var(--w-accent); }
  .alert-field input.invalid { border-color: var(--danger); }
  .alert-ok {
    width: calc(28px * var(--s));
    flex-shrink: 0;
    display: flex;
    align-items: center;
    justify-content: center;
    border: none;
    border-radius: calc(5px * var(--s));
    background: var(--w-accent);
    color: #FFFFFF;
    cursor: pointer;
    transition: background 0.12s ease;
  }
  .alert-ok:hover { background: #C94D16; }
  .alert-ok:focus-visible { outline: 2px solid var(--w-ink); outline-offset: 1px; }
  .alert-ok svg { width: calc(14px * var(--s)); height: calc(14px * var(--s)); }
  .alert-hint { font-size: calc(11px * var(--s)); line-height: 1.3; color: var(--w-muted); white-space: pre-line; }
  .alert-hint.invalid { color: var(--danger); }

  /* Top Toolbar (scales proportionally with --s) */
  .win-toolbar {
    display: flex;
    align-items: center;
    gap: var(--col-gap);
    padding: calc(6px * var(--s)) calc(12px * var(--s)) calc(6px * var(--s));
    flex-shrink: 0;
  }
  .toolbar-left {
    flex: 1;
    display: flex;
    align-items: center;
    gap: calc(7px * var(--s));
    min-width: 0;
  }
  .toolbar-right {
    width: var(--right-col-w);
    flex-shrink: 0;
    display: grid;
    grid-template-columns: var(--vtimer-col-w) var(--vol-col-w);
    align-items: center;
    gap: var(--right-gap);
  }
  .toolbar-right .win-btn {
    width: 100%;
    padding: calc(6px * var(--s)) 0;
  }
  .server-label {
    font-size: calc(11.5px * var(--s));
    font-weight: 400;
    letter-spacing: 0.03em;
    color: var(--w-muted);
    flex-shrink: 0;
  }
  .server-input {
    flex: 1;
    min-width: calc(80px * var(--s));
    background: var(--w-field);
    color: var(--w-ink);
    border: 1px solid transparent;
    border-radius: calc(6px * var(--s));
    padding: calc(6px * var(--s)) calc(9px * var(--s));
    font-family: inherit;
    font-weight: 300;
    font-size: calc(12px * var(--s));
    outline: none;
    user-select: text;
    transition: border-color 0.15s, background 0.15s;
  }
  .server-input:focus { border-color: var(--w-accent); background: #FFFFFF; }

  .win-btn {
    background: var(--w-ctrl);
    color: var(--w-ink);
    border: 1px solid transparent;
    border-radius: calc(6px * var(--s));
    padding: calc(6px * var(--s)) calc(8px * var(--s));
    font-family: inherit;
    font-size: calc(11.5px * var(--s));
    font-weight: 400;
    cursor: pointer;
    transition: background-color 0.14s ease, color 0.14s ease, border-color 0.14s ease;
    flex-shrink: 0;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    gap: calc(4px * var(--s));
  }
  .win-btn:hover { background: #DCD7CD; }
  .win-btn.primary { background: var(--w-accent); color: #FFFFFF; }
  .win-btn.primary:hover { background: #C94D16; }
  .win-btn.active-log { background: var(--w-ink); color: #F7F5F0; }
  .win-btn.toggled { background: var(--w-accent); color: #FFFFFF; }
  .win-btn.toggled:hover { background: #C94D16; }

  /* Middle Shell (Main Screen): scales proportionally via --s */
  .win-shell {
    flex: 1;
    display: flex;
    align-items: stretch;
    gap: var(--col-gap);
    padding: calc(4px * var(--s)) calc(12px * var(--s)) calc(10px * var(--s));
    min-height: calc(122px * var(--s));
  }
  .shell-left-center {
    flex: 1;
    display: flex;
    align-items: stretch;
    gap: var(--col-gap);
    min-width: 0;
  }

  /* Left Mode Rail (aligned vertically with display box & mode actions at every scale) */
  .left-rail {
    width: var(--side-btn-w);
    flex-shrink: 0;
    padding-top: calc(28px * var(--s));
    display: flex;
    flex-direction: column;
    gap: var(--col-gap);
  }
  .mode-btn {
    width: 100%;
    flex: 1;
    min-height: calc(36px * var(--s));
    border: 1px solid transparent;
    background: var(--w-ctrl);
    color: var(--w-muted);
    border-radius: calc(6px * var(--s));
    font-family: inherit;
    font-size: calc(12px * var(--s));
    font-weight: 400;
    cursor: pointer;
    transition: background-color 0.15s ease, color 0.15s ease, border-color 0.15s ease;
  }
  .mode-btn:hover { color: var(--w-ink); background: #DCD7CD; }
  .mode-btn.active { background: var(--w-accent); color: #FFFFFF; }

  /* Center Stage */
  .main-stage {
    flex: 1;
    display: flex;
    flex-direction: column;
    min-width: 0;
  }
  .view-panel { display: none; width: 100%; flex: 1; }
  .view-panel.active { display: flex; flex-direction: column; align-items: stretch; }

  .stage-top {
    height: calc(22px * var(--s));
    margin-bottom: calc(6px * var(--s));
    display: flex;
    align-items: flex-end;
    justify-content: space-between;
    gap: var(--col-gap);
    padding: 0 calc(2px * var(--s));
    flex-shrink: 0;
  }
  .clock-date-matched {
    font-size: calc(13px * var(--s));
    font-weight: 300;
    letter-spacing: -0.01em;
    color: var(--w-ink);
    line-height: 1.3;
    white-space: nowrap;
  }
  .clock-ampm-inner {
    position: absolute;
    left: calc(8px * var(--s));
    top: calc(8px * var(--s));
    font-size: calc(9.5px * var(--s));
    font-weight: 500;
    letter-spacing: 0.05em;
    color: var(--w-accent);
    line-height: 1;
    pointer-events: none;
  }
  .timer-status-line {
    font-size: calc(13px * var(--s));
    font-weight: 300;
    color: var(--w-muted);
    font-variant-numeric: tabular-nums;
    line-height: 1.3;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }
  .timer-status-line strong { font-weight: 500; color: var(--w-accent); }
  .timer-status-line.triggered strong { color: var(--safe); }

  .mode-body {
    flex: 1;
    display: flex;
    align-items: stretch;
    gap: var(--col-gap);
    min-height: calc(80px * var(--s));
  }
  .time-display-box {
    position: relative;
    flex: 1;
    min-width: 0;
    min-height: calc(80px * var(--s));
    background: var(--w-display);
    border-radius: calc(10px * var(--s));
    padding: calc(8px * var(--s)) calc(6px * var(--s)) calc(6px * var(--s));
    display: flex;
    flex-direction: column;
    align-items: center;
    justify-content: center;
  }
  .time-grid {
    display: grid;
    grid-template-columns:
      calc(44px * var(--s)) calc(10px * var(--s))
      calc(44px * var(--s)) calc(10px * var(--s))
      calc(44px * var(--s)) calc(10px * var(--s))
      calc(66px * var(--s));
    column-gap: calc(1px * var(--s));
    align-items: center;
    height: calc(40px * var(--s));
  }
  .time-slot {
    width: 100%;
    height: calc(40px * var(--s));
    display: flex;
    align-items: center;
    justify-content: center;
    text-align: center;
    font-family: inherit;
    font-weight: 300;
    font-variant-numeric: tabular-nums;
    font-size: calc(30px * var(--s));
    line-height: calc(38px * var(--s));
    color: var(--w-ink);
    background: transparent;
    border: 1px solid transparent;
    border-radius: calc(6px * var(--s));
    padding: 0;
    outline: none;
    transition: background 0.12s ease, border-color 0.12s ease;
  }
  .time-slot.ms { color: var(--w-accent); }
  input.time-slot { user-select: text; }
  input.time-slot:hover:not(:disabled) { background: rgba(239, 236, 230, 0.72); }
  input.time-slot:focus:not(:disabled) { background: #FFFFFF; border-color: var(--w-accent); }
  input.time-slot:disabled { opacity: 1; cursor: default; }

  .time-sep {
    width: calc(10px * var(--s));
    height: calc(40px * var(--s));
    display: flex;
    align-items: center;
    justify-content: center;
    font-size: calc(26px * var(--s));
    line-height: calc(36px * var(--s));
    color: var(--w-muted);
  }
  .unit-labels {
    display: grid;
    grid-template-columns:
      calc(44px * var(--s)) calc(10px * var(--s))
      calc(44px * var(--s)) calc(10px * var(--s))
      calc(44px * var(--s)) calc(10px * var(--s))
      calc(66px * var(--s));
    column-gap: calc(1px * var(--s));
    height: calc(15px * var(--s));
    margin-top: calc(3px * var(--s));
    align-items: center;
  }
  .unit-labels span {
    text-align: center;
    font-size: calc(9px * var(--s));
    font-weight: 400;
    letter-spacing: 0.08em;
    color: var(--w-muted);
  }
  #view-clock.hide-ms .time-grid,
  #view-clock.hide-ms .unit-labels {
    grid-template-columns:
      calc(44px * var(--s)) calc(10px * var(--s))
      calc(44px * var(--s)) calc(10px * var(--s))
      calc(44px * var(--s));
  }
  #view-clock.hide-ms .ms-part { display: none; }

  /* Mode Function Buttons */
  .mode-actions {
    width: var(--side-btn-w);
    min-height: calc(80px * var(--s));
    flex-shrink: 0;
    display: flex;
    flex-direction: column;
    gap: var(--col-gap);
  }
  .mode-actions .win-btn {
    width: 100%;
    flex: 1;
    min-height: calc(36px * var(--s));
    padding: 0 calc(6px * var(--s));
    font-size: calc(12px * var(--s));
  }

  /* Persistent Right Rail (scales proportionally with main screen) */
  .right-rail {
    width: var(--right-col-w);
    flex-shrink: 0;
    display: grid;
    grid-template-columns: var(--vtimer-col-w) var(--vol-col-w);
    align-items: stretch;
    justify-items: center;
    gap: var(--right-gap);
  }

  .v-timer-meter {
    display: flex;
    flex-direction: column;
    align-items: center;
    justify-content: center;
    width: 100%;
    height: 100%;
    min-height: calc(108px * var(--s));
    min-width: 0;
    padding: calc(4px * var(--s));
    border-radius: calc(8px * var(--s));
    border: 1px solid transparent;
    background: transparent;
    cursor: pointer;
    outline: none;
    transition: background 0.15s ease;
  }
  .v-timer-meter:hover { border-color: transparent; background: rgba(247, 245, 240, 0.85); }
  .v-timer-meter:focus-visible { border-color: var(--w-accent); }
  .v-timer-segs {
    display: flex;
    flex-direction: column;
    gap: calc(3px * var(--s));
    width: calc(16px * var(--s));
    height: 100%;
    min-height: calc(100px * var(--s));
    justify-content: space-between;
  }
  .v-seg {
    flex: 1;
    width: 100%;
    border-radius: calc(2px * var(--s));
    background: #DDD8CE;
    transition: background 0.14s ease;
  }
  .v-seg.lit { background: var(--danger); }
  .v-seg.triggered-lit { background: var(--safe); }

  .vol-widget {
    display: flex;
    flex-direction: column;
    align-items: center;
    justify-content: space-between;
    gap: calc(4px * var(--s));
    padding: calc(4px * var(--s)) calc(4px * var(--s));
    border-radius: calc(8px * var(--s));
    border: 1px solid transparent;
    outline: none;
    transition: border-color 0.14s, background 0.14s;
    width: 100%;
    height: 100%;
    min-height: calc(108px * var(--s));
    min-width: 0;
  }
  .vol-widget:hover { background: rgba(247, 245, 240, 0.6); }
  .vol-widget:focus { border-color: var(--w-accent); background: rgba(247, 245, 240, 0.85); }
  .vol-val-text {
    font-size: calc(10.5px * var(--s));
    font-weight: 400;
    font-variant-numeric: tabular-nums;
    color: var(--w-muted);
    line-height: 1;
    flex-shrink: 0;
  }
  .vol-track-wrap {
    position: relative;
    width: calc(22px * var(--s));
    flex: 1;
    min-height: calc(58px * var(--s));
    display: flex;
    align-items: center;
    justify-content: center;
    cursor: pointer;
  }
  .vol-track {
    position: relative;
    width: calc(6px * var(--s));
    height: calc(100% - 4px * var(--s));
    min-height: calc(54px * var(--s));
    background: #DDD8CE;
    border-radius: 999px;
    overflow: hidden;
  }
  .vol-fill {
    position: absolute;
    left: 0; right: 0; bottom: 0;
    height: 70%;
    background: var(--w-accent);
    border-radius: 999px;
    transition: height 0.06s linear, background 0.15s;
  }
  .vol-thumb {
    position: absolute;
    left: 50%;
    bottom: 70%;
    transform: translate(-50%, 50%);
    width: calc(12px * var(--s));
    height: calc(12px * var(--s));
    border-radius: 50%;
    background: var(--w-ink);
    border: calc(2px * var(--s)) solid #EFECE6;
    box-shadow: 0 1px 4px rgba(0, 0, 0, 0.25);
    pointer-events: none;
    transition: bottom 0.06s linear, background 0.15s;
  }
  .vol-widget.muted .vol-fill { background: #B0AAA0; }
  .vol-widget.muted .vol-thumb { background: #8A847A; }

  .vol-mute-field {
    display: flex;
    align-items: center;
    justify-content: center;
    width: calc(28px * var(--s));
    height: calc(22px * var(--s));
    padding: 0;
    border-radius: calc(5px * var(--s));
    border: none;
    background: var(--w-ctrl);
    color: var(--w-ink);
    cursor: pointer;
    flex-shrink: 0;
    transition: background 0.14s, color 0.14s;
  }
  .vol-mute-field:hover { background: #DCD7CD; }
  .vol-widget.muted .vol-mute-field { background: #E8D9D5; color: var(--danger); }
  .vol-mute-field svg { width: calc(12px * var(--s)); height: calc(12px * var(--s)); flex-shrink: 0; }

  /* Compact Text-Fit Footer */
  .telemetry-bar {
    width: 100%;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: calc(8px * var(--s));
    padding: calc(3px * var(--s)) calc(12px * var(--s)) calc(4px * var(--s));
    border-top: 1px solid var(--w-wire);
    font-size: calc(11px * var(--s));
    line-height: 1.25;
    font-weight: 300;
    font-variant-numeric: tabular-nums;
    color: var(--w-muted);
    flex-shrink: 0;
  }
  .telemetry-left { display: flex; flex-wrap: nowrap; gap: calc(12px * var(--s)); white-space: nowrap; }
  .telemetry-left strong { color: var(--w-ink); font-weight: 400; }
  .telemetry-method { font-weight: 400; color: var(--w-ink); white-space: nowrap; }
  .telemetry-method.error { color: var(--danger); }

  /* Vertically Resizable Log Drawer with Custom Auto-Hiding Overlay Scrollbar */
  .log-drawer {
    display: none;
    width: 100%;
    min-height: calc(90px * var(--s));
    flex: 1;
    padding: calc(2px * var(--s)) calc(12px * var(--s)) calc(6px * var(--s));
    background: var(--w-bg);
  }
  .log-drawer.open { display: flex; flex-direction: column; }
  .log-scroll-container {
    position: relative;
    width: 100%;
    flex: 1;
    min-height: 0;
  }
  .log-table-wrap {
    width: 100%;
    height: 100%;
    overflow-y: auto;
    padding-right: calc(10px * var(--s));
    scrollbar-width: none;
  }
  .log-table-wrap::-webkit-scrollbar {
    display: none;
  }
  .log-scrollbar {
    position: absolute;
    top: calc(2px * var(--s));
    right: 0;
    bottom: calc(2px * var(--s));
    width: calc(8px * var(--s));
    opacity: 0;
    pointer-events: none;
    transition: opacity 0.16s ease;
    z-index: 10;
  }
  .log-scroll-container.sb-visible .log-scrollbar.has-overflow {
    opacity: 1;
    pointer-events: auto;
  }
  .log-scrollbar-thumb {
    position: absolute;
    left: calc(1px * var(--s));
    right: calc(1px * var(--s));
    top: 0;
    height: calc(24px * var(--s));
    border-radius: 999px;
    background: rgba(102, 99, 92, 0.42);
    cursor: pointer;
    transition: background 0.12s ease;
  }
  .log-scrollbar-thumb:hover,
  .log-scrollbar-thumb.dragging {
    background: rgba(102, 99, 92, 0.72);
  }

  .log-table { width: 100%; border-collapse: collapse; font-size: calc(11px * var(--s)); font-variant-numeric: tabular-nums; }
  .log-table th, .log-table td { text-align: left; padding: calc(3px * var(--s)) calc(5px * var(--s)); }
  .log-table th:first-child, .log-table td:first-child { padding-left: 0; }
  .log-table th:last-child, .log-table td:last-child { padding-right: 0; text-align: right; }
  .log-table th { color: var(--w-muted); font-weight: 400; }
  .log-table tr.log-error td { color: var(--danger); }
  .log-table tr.log-info td { color: var(--w-accent); font-weight: 400; }
  .log-table td.log-method-cell {
    max-width: calc(240px * var(--s));
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }
</style>
</head>
<body>
<!-- Bottom resize edge (enabled only when log drawer is open) -->
<div class="resize-edge resize-s" id="resizeBottomEdge" data-dir="s"></div>
<!-- Corner handles: resize in proportion -->
<div class="resize-corner" data-dir="nw"></div>
<div class="resize-corner" data-dir="ne"></div>
<div class="resize-corner" data-dir="sw"></div>
<div class="resize-corner" data-dir="se"></div>

<div class="app-window" id="appWindow">
  <div class="main-part">
  <!-- Titlebar -->
  <div class="win-titlebar">
    <div class="win-title-drag" id="titleDragArea">
      <span class="status-dot syncing" id="statusDot"></span>
      <span>Server Clock</span>
      <span class="status-text" id="statusText">Syncing...</span>
    </div>

    <div class="win-controls">
      <!-- Dropdown menu directly left of Minimize (Windows Fluent chevron) -->
      <div class="win-menu-wrap" id="winMenuWrap">
        <button type="button" class="win-caption-btn menu-btn" id="winMenuBtn" title="Window options" aria-haspopup="true" aria-expanded="false">&#xE70D;</button>
        <div class="win-dropdown" id="winDropdown" role="menu">
          <button type="button" class="win-dropdown-item" id="menuResetPos" role="menuitem">Reset Position</button>
          <button type="button" class="win-dropdown-item" id="menuResetSize" role="menuitem">Reset Size</button>
          <div class="alert-field" role="group">
            <label for="alertInput">Countdown beeps (seconds left)</label>
            <div class="alert-row">
              <input type="text" id="alertInput" value="1-10, 20, 30" maxlength="200" spellcheck="false" autocomplete="off" aria-describedby="alertHint">
              <button type="button" class="alert-ok" id="alertOkBtn" title="Apply" aria-label="Apply countdown beeps">
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round" stroke-linejoin="round"><polyline points="20 6 9 17 4 12"></polyline></svg>
              </button>
            </div>
            <div class="alert-hint" id="alertHint" aria-live="polite"></div>
          </div>
        </div>
      </div>

      <!-- Windows native Segoe Fluent caption icons -->
      <button type="button" class="win-caption-btn" id="winMinBtn" title="Minimize" aria-label="Minimize">&#xE921;</button>
      <button type="button" class="win-caption-btn close-btn" id="winCloseBtn" title="Close" aria-label="Close">&#xE8BB;</button>
    </div>
  </div>

  <!-- Top Toolbar -->
  <div class="win-toolbar">
    <div class="toolbar-left">
      <span class="server-label">Server</span>
      <input type="text" class="server-input" id="serverInput" value="https://www.time.gov" placeholder="Enter a server address">
    </div>
    <div class="toolbar-right">
      <button type="button" class="win-btn primary" id="applyBtn">Go</button>
      <button type="button" class="win-btn" id="logBtn" title="Toggle sync log">Log</button>
    </div>
  </div>

  <!-- Middle Shell (Main Screen) -->
  <div class="win-shell">
    <div class="shell-left-center">
      <nav class="left-rail" aria-label="Mode switch">
        <button type="button" class="mode-btn active" id="btnClock">Clock</button>
        <button type="button" class="mode-btn" id="btnTimer">Timer</button>
      </nav>

      <div class="main-stage">
        <div class="view-panel active" id="view-clock">
          <div class="stage-top">
            <div class="clock-date-matched" id="cDate">—</div>
          </div>
          <div class="mode-body">
            <div class="time-display-box">
              <span class="clock-ampm-inner" id="cAmPm"></span>
              <div class="time-grid">
                <span class="time-slot" id="cHour">00</span>
                <span class="time-sep">:</span>
                <span class="time-slot" id="cMin">00</span>
                <span class="time-sep">:</span>
                <span class="time-slot" id="cSec">00</span>
                <span class="time-sep ms-part">.</span>
                <span class="time-slot ms ms-part" id="cMs">000</span>
              </div>
              <div class="unit-labels">
                <span>HR</span><span></span><span>MIN</span><span></span><span>SEC</span><span class="ms-part"></span><span class="ms-part">MS</span>
              </div>
            </div>
            <div class="mode-actions">
              <button type="button" class="win-btn toggled" id="msToggleBtn" aria-pressed="true" title="Toggle milliseconds">MS</button>
              <button type="button" class="win-btn" id="formatBtn" title="Switch 12H / 24H">24H</button>
            </div>
          </div>
        </div>

        <div class="view-panel" id="view-timer">
          <div class="stage-top">
            <div class="timer-status-line" id="timerStatusLine">Target server time</div>
          </div>
          <div class="mode-body">
            <div class="time-display-box">
              <div class="time-grid" id="timerTimeGrid">
                <input type="text" inputmode="numeric" maxlength="2" class="time-slot" id="tH" value="00" data-min="0" data-max="23" data-pad="2" aria-label="Target Hour">
                <span class="time-sep">:</span>
                <input type="text" inputmode="numeric" maxlength="2" class="time-slot" id="tM" value="00" data-min="0" data-max="59" data-pad="2" aria-label="Target Minute">
                <span class="time-sep">:</span>
                <input type="text" inputmode="numeric" maxlength="2" class="time-slot" id="tS" value="00" data-min="0" data-max="59" data-pad="2" aria-label="Target Second">
                <span class="time-sep">.</span>
                <input type="text" inputmode="numeric" maxlength="3" class="time-slot ms" id="tMs" value="000" data-min="0" data-max="999" data-pad="3" aria-label="Target Millisecond">
              </div>
              <div class="unit-labels">
                <span>HR</span><span></span><span>MIN</span><span></span><span>SEC</span><span></span><span>MS</span>
              </div>
            </div>
            <div class="mode-actions">
              <button type="button" class="win-btn primary" id="timerSetBtn">Set</button>
              <button type="button" class="win-btn" id="timerResetBtn">Reset</button>
            </div>
          </div>
        </div>
      </div>
    </div>

    <aside class="right-rail" aria-label="Vertical timer and alert volume">
      <button type="button" class="v-timer-meter" id="vTimerMeter" role="switch" aria-checked="false" aria-label="Toggle timer alarm" title="Click to arm/cancel timer">
        <span class="v-timer-segs" id="vTimerSegs">
          <span class="v-seg" data-step="10"></span>
          <span class="v-seg" data-step="9"></span>
          <span class="v-seg" data-step="8"></span>
          <span class="v-seg" data-step="7"></span>
          <span class="v-seg" data-step="6"></span>
          <span class="v-seg" data-step="5"></span>
          <span class="v-seg" data-step="4"></span>
          <span class="v-seg" data-step="3"></span>
          <span class="v-seg" data-step="2"></span>
          <span class="v-seg" data-step="1"></span>
        </span>
      </button>

      <div class="vol-widget" id="volWidget" tabindex="0" role="slider" aria-label="Alert volume" aria-valuemin="0" aria-valuemax="100" aria-valuenow="70">
        <div class="vol-val-text" id="volValText">70</div>
        <div class="vol-track-wrap" id="volTrackWrap" title="Drag, scroll, or use Up/Down keys">
          <div class="vol-track"><div class="vol-fill" id="volFill"></div></div>
          <div class="vol-thumb" id="volThumb"></div>
        </div>
        <button type="button" class="vol-mute-field" id="volMuteField" aria-label="Toggle mute" title="Toggle mute">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
            <polygon points="11 5 6 9 2 9 2 15 6 15 11 19 11 5"></polygon>
            <path id="spkWave1" d="M15.54 8.46a5 5 0 0 1 0 7.07"></path>
            <path id="spkWave2" d="M19.07 4.93a10 10 0 0 1 0 14.14"></path>
            <line id="spkSlash" x1="22" y1="2" x2="2" y2="22" style="display:none;"></line>
          </svg>
        </button>
      </div>
    </aside>
  </div>

  <!-- Compact Text-Fit Telemetry Footer -->
  <div class="telemetry-bar">
    <div class="telemetry-left">
      <span>Offset <strong id="tOffset">+0.000 s (+0 ms)</strong></span>
      <span>Uncertainty <strong id="tUncert">±0 ms</strong></span>
    </div>
    <span class="telemetry-method" id="tMethod">HTTP Date header</span>
  </div>
  </div>

  <!-- Compact Expanding Bottom Log Drawer -->
  <div class="log-drawer" id="logDrawer">
    <div class="log-scroll-container" id="logScrollContainer">
      <div class="log-table-wrap" id="logTableWrap">
        <table class="log-table">
          <thead>
            <tr><th>Time</th><th>Offset</th><th>Uncertainty</th><th>Change</th><th>Method / Status</th></tr>
          </thead>
          <tbody id="logBody"></tbody>
        </table>
      </div>
      <div class="log-scrollbar" id="logScrollbar" aria-hidden="true">
        <div class="log-scrollbar-thumb" id="logScrollbarThumb"></div>
      </div>
    </div>
  </div>
</div>

<script>
(function () {
  const DEFAULT_URL = 'https://www.time.gov';
  const RESYNC_INTERVAL_MS = 60000;
  const FIRST_RESYNC_MS = 15000;  // Confirms a new server early (exposes a drifting Date header)
  const SYNC_RETRY_MS = 3000;
  const SYNC_RETRY_LIMIT = 2;
  const FAILED_RETRY_MS = [5000, 10000, 20000, 40000];  // Then every RESYNC_INTERVAL_MS
  const DRAG_THRESHOLD_PX = 4;
  const CLOCK_JUMP_THRESHOLD_MS = 3000;
  const LOG_DUMP_CLICKS = 5;
  const LOG_DUMP_WINDOW_MS = 1500;
  const MAX_DUMP_LOGS = 2000;

  let activeMode = 'clock';
  let logOpen = false;
  let togglingLog = false;
  let use12Hour = false;
  let showMs = true;
  let offsetMs = 0;
  let anchorWallMs = Date.now();
  let anchorPerfMs = performance.now();
  let lastDriftResyncPerf = -Infinity;
  let uncertMs = 0;
  let connMethod = 'HTTP Date header';
  let lastSyncState = 'syncing'; // 'syncing' | 'synced' | 'error'
  let syncFailed = false;         // Display zeroed, timer blocked
  let zeroResetPending = false;   // Sync lost while an alert is armed: zero once it is done
  let syncRetries = 0;
  let failedAttempts = 0;         // Since the connection was reported as failed
  let syncedUrl = '';             // Server that offsetMs belongs to
  let loggedOffsetMs = null;      // Last fully measured offset for syncedUrl
  let syncSeq = 0;
  let autoSyncTimer = null;
  let initSyncStarted = false;
  let currentServerUrl = '';
  const logs = [];
  const allLogs = [];
  let logClickTimes = [];
  let dumpingLogs = false;
  let dumpFeedbackTimer = null;

  // Cached DOM references (avoid per-frame getElementById)
  const btnClock = document.getElementById('btnClock');
  const btnTimer = document.getElementById('btnTimer');
  const applyBtn = document.getElementById('applyBtn');
  const logBtn = document.getElementById('logBtn');
  const viewClock = document.getElementById('view-clock');
  const viewTimer = document.getElementById('view-timer');
  const logDrawer = document.getElementById('logDrawer');
  const logScrollContainer = document.getElementById('logScrollContainer');
  const logTableWrap = document.getElementById('logTableWrap');
  const logScrollbar = document.getElementById('logScrollbar');
  const logScrollbarThumb = document.getElementById('logScrollbarThumb');
  const logBodyEl = document.getElementById('logBody');
  const statusDot = document.getElementById('statusDot');
  const statusText = document.getElementById('statusText');
  const tOffsetEl = document.getElementById('tOffset');
  const tUncertEl = document.getElementById('tUncert');
  const tMethodEl = document.getElementById('tMethod');
  const cHourEl = document.getElementById('cHour');
  const cMinEl = document.getElementById('cMin');
  const cSecEl = document.getElementById('cSec');
  const cMsEl = document.getElementById('cMs');
  const cDateEl = document.getElementById('cDate');
  const cAmPm = document.getElementById('cAmPm');
  const formatBtn = document.getElementById('formatBtn');
  const msToggleBtn = document.getElementById('msToggleBtn');
  const serverInput = document.getElementById('serverInput');
  const winMenuWrap = document.getElementById('winMenuWrap');
  const titleDragArea = document.getElementById('titleDragArea');
  const winMenuBtn = document.getElementById('winMenuBtn');
  const winDropdown = document.getElementById('winDropdown');
  const resizeBottomEdge = document.getElementById('resizeBottomEdge');

  // Values now on screen, for dirty-checking. Never reset one without its element: in 24-hour mode the
  // AM/PM text is '', so a reset prevAmPm would match it and leave the old tag on screen
  let prevHour = '';
  let prevMin = '';
  let prevSec = '';
  let prevMs = '';
  let prevDate = '';
  let prevAmPm = '';
  let prevMeterKey = '';
  let lastDateDayKey = -1;
  let cachedDateStr = '';
  let tickRafId = 0;
  let tickTimeoutId = 0;

  // Only treat pywebview API as ready once methods (e.g. sync_server) are actually bound
  function getApi() {
    if (window.pywebview && window.pywebview.api && typeof window.pywebview.api.sync_server === 'function') {
      return window.pywebview.api;
    }
    return null;
  }

  function setClockAnchor(wallMs) {
    anchorWallMs = typeof wallMs === 'number' ? wallMs : Date.now();
    anchorPerfMs = performance.now();
  }

  function getServerNowMs() {
    const nowWall = Date.now();
    const nowPerf = performance.now();
    const wallElapsed = nowWall - anchorWallMs;
    const perfElapsed = nowPerf - anchorPerfMs;
    if (Math.abs(wallElapsed - perfElapsed) > CLOCK_JUMP_THRESHOLD_MS) {
      // The PC clock was changed: server time carries on, only its offset to the PC clock differs
      offsetMs += perfElapsed - wallElapsed;
      anchorWallMs = nowWall;
      anchorPerfMs = nowPerf;
      if (!syncFailed && (nowPerf - lastDriftResyncPerf) > 5000 && getApi()) {
        lastDriftResyncPerf = nowPerf;
        runServerSync(true);
      }
      return nowWall + offsetMs;
    }
    return anchorWallMs + perfElapsed + offsetMs;
  }

  // ===== Scale: the contents follow the window width; the log scrollbar follows its height =====
  const BASE_WIDTH_PX = 560;  // Width at scale 1, as in ServerClockApi
  function applyScale() {
    if (window.innerWidth < BASE_WIDTH_PX / 4) return;  // Minimized
    document.documentElement.style.setProperty('--s', String(window.innerWidth / BASE_WIDTH_PX));
  }
  applyScale();

  let resizeRaf = 0;
  window.addEventListener('resize', () => {
    applyScale();
    if (!logOpen || resizeRaf) return;
    resizeRaf = requestAnimationFrame(() => {
      resizeRaf = 0;
      if (logOpen) updateLogScrollbar();
    });
  });

  // ===== Custom Overlay Scrollbar (Reliable Auto-Hide on Pointer Leave / Slider Release) =====
  let logHovered = false;
  let logDragging = false;
  let logDragStartY = 0;
  let logDragStartScroll = 0;

  function syncLogScrollbarVisibility() {
    logScrollContainer.classList.toggle('sb-visible', logHovered || logDragging);
  }

  function updateLogScrollbar() {
    const sh = logTableWrap.scrollHeight;
    const ch = logTableWrap.clientHeight;
    if (sh <= ch + 1) {
      logScrollbar.classList.remove('has-overflow');
      return;
    }
    logScrollbar.classList.add('has-overflow');
    const th = logScrollbar.clientHeight || ch;
    const thumbH = Math.max(18, Math.round((ch / sh) * th));
    const maxScroll = Math.max(1, sh - ch);
    const maxTop = Math.max(0, th - thumbH);
    const thumbTop = Math.round((logTableWrap.scrollTop / maxScroll) * maxTop);
    logScrollbarThumb.style.height = thumbH + 'px';
    logScrollbarThumb.style.top = thumbTop + 'px';
  }

  function isPointInLogContainer(clientX, clientY) {
    if (typeof clientX !== 'number' || typeof clientY !== 'number') return false;
    const r = logScrollContainer.getBoundingClientRect();
    return clientX >= r.left && clientX <= r.right && clientY >= r.top && clientY <= r.bottom;
  }

  logTableWrap.addEventListener('scroll', updateLogScrollbar, { passive: true });
  logScrollContainer.addEventListener('pointerenter', () => {
    logHovered = true;
    updateLogScrollbar();
    syncLogScrollbarVisibility();
  });
  logScrollContainer.addEventListener('pointerleave', () => {
    logHovered = false;
    syncLogScrollbarVisibility();
  });

  logScrollbarThumb.addEventListener('pointerdown', (e) => {
    if (e.button !== 0) return;
    e.preventDefault();
    e.stopPropagation();
    logDragging = true;
    logDragStartY = e.clientY;
    logDragStartScroll = logTableWrap.scrollTop;
    logScrollbarThumb.classList.add('dragging');
    try { logScrollbarThumb.setPointerCapture(e.pointerId); } catch (err) {}
    syncLogScrollbarVisibility();
  });

  logScrollbarThumb.addEventListener('pointermove', (e) => {
    if (!logDragging) return;
    const sh = logTableWrap.scrollHeight;
    const ch = logTableWrap.clientHeight;
    const maxScroll = Math.max(0, sh - ch);
    const th = logScrollbar.clientHeight || ch;
    const thumbH = logScrollbarThumb.offsetHeight || 18;
    const maxTop = Math.max(1, th - thumbH);
    const deltaY = e.clientY - logDragStartY;
    logTableWrap.scrollTop = Math.max(0, Math.min(maxScroll, logDragStartScroll + (deltaY / maxTop) * maxScroll));
    updateLogScrollbar();
  });

  function finishLogScrollbarDrag(e) {
    if (!logDragging) return;
    logDragging = false;
    logScrollbarThumb.classList.remove('dragging');
    logHovered = e ? isPointInLogContainer(e.clientX, e.clientY) : false;
    syncLogScrollbarVisibility();
  }
  logScrollbarThumb.addEventListener('pointerup', finishLogScrollbarDrag);
  logScrollbarThumb.addEventListener('pointercancel', finishLogScrollbarDrag);
  logScrollbarThumb.addEventListener('lostpointercapture', () => {
    if (!logDragging) return;
    logDragging = false;
    logScrollbarThumb.classList.remove('dragging');
    syncLogScrollbarVisibility();
  });

  logScrollbar.addEventListener('pointerdown', (e) => {
    if (e.button !== 0 || e.target === logScrollbarThumb) return;
    e.preventDefault();
    e.stopPropagation();
    const rect = logScrollbar.getBoundingClientRect();
    const ratio = Math.max(0, Math.min(1, (e.clientY - rect.top) / Math.max(1, rect.height)));
    const maxScroll = Math.max(0, logTableWrap.scrollHeight - logTableWrap.clientHeight);
    logTableWrap.scrollTop = ratio * maxScroll;
    updateLogScrollbar();
  });

  // ===== Native Window Drag (threshold-gated), Bottom Log Resize, Caption Controls & Dropdown Menu =====
  const alertInput = document.getElementById('alertInput');
  const alertHint = document.getElementById('alertHint');
  const MAX_ALERT_SEC = 86399;
  let appliedAlertText = alertInput.value;
  let alertSeconds = parseAlertSeconds(appliedAlertText);

  // Print-dialog page syntax: comma-separated whole numbers and ranges. Returns null when invalid.
  function parseAlertSeconds(text) {
    const seconds = new Set();
    // Accept what a Korean IME or a paste may produce: full-width characters, dashes, tildes
    const plain = text.normalize('NFKC').replace(/[\u2010-\u2015\u2212\u301C~]/g, '-').replace(/\u3001/g, ',');
    for (const part of plain.split(',')) {
      if (!part.trim()) continue;
      const m = /^\s*(\d+)\s*(?:-\s*(\d+)\s*)?$/.exec(part);
      if (!m) return null;
      const a = Number(m[1]);
      const b = m[2] === undefined ? a : Number(m[2]);
      if (Math.min(a, b) < 1 || Math.max(a, b) > MAX_ALERT_SEC) return null;
      for (let sec = Math.min(a, b); sec <= Math.max(a, b); sec++) seconds.add(sec);
    }
    return seconds;
  }

  function showAlertHint(seconds) {
    alertInput.classList.toggle('invalid', !seconds);
    alertHint.classList.toggle('invalid', !seconds);
    alertInput.setAttribute('aria-invalid', String(!seconds));
    if (!seconds) alertHint.textContent = `Whole numbers from 1 to ${MAX_ALERT_SEC}\ne.g. 1-5, 8, 11-13`;
    else if (!seconds.size) alertHint.textContent = 'No countdown, only at the target time';
    else alertHint.textContent = 'e.g. 1-5, 8, 11-13';
  }

  // Applies the field; an invalid entry is flagged and leaves the current setting untouched
  function applyAlertField() {
    const seconds = parseAlertSeconds(alertInput.value);
    showAlertHint(seconds);
    if (!seconds) return false;
    appliedAlertText = alertInput.value;
    alertSeconds = seconds;
    return true;
  }

  function revertAlertField() {
    alertInput.value = appliedAlertText;
    showAlertHint(alertSeconds);
  }

  alertInput.addEventListener('input', () => showAlertHint(parseAlertSeconds(alertInput.value) || alertSeconds));
  alertInput.addEventListener('blur', applyAlertField);
  function confirmAlertField() {
    if (applyAlertField()) setMenuOpen(false);
    else alertInput.focus();
  }
  alertInput.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && !e.isComposing) confirmAlertField();
  });
  document.getElementById('alertOkBtn').addEventListener('click', confirmAlertField);

  function setMenuOpen(open) {
    if (open) revertAlertField();
    winDropdown.classList.toggle('open', open);
    winMenuBtn.classList.toggle('open', open);
    winMenuBtn.setAttribute('aria-expanded', String(open));
  }

  winMenuBtn.addEventListener('click', (e) => {
    e.stopPropagation();
    setMenuOpen(!winDropdown.classList.contains('open'));
  });
  document.addEventListener('click', (e) => {
    // Like a print dialog, stay open on an invalid entry so the message is seen (Esc discards it)
    const menuOpen = winDropdown.classList.contains('open');
    if (menuOpen && !winMenuWrap.contains(e.target) && applyAlertField()) setMenuOpen(false);
  });
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') {
      revertAlertField();
      setMenuOpen(false);
    }
  });

  document.getElementById('menuResetPos').addEventListener('click', () => {
    setMenuOpen(false);
    const api = getApi();
    if (api && api.reset_position) api.reset_position();
  });
  document.getElementById('menuResetSize').addEventListener('click', async () => {
    setMenuOpen(false);
    const api = getApi();
    if (api && api.reset_size) {
      await api.reset_size(logOpen);
    }
  });

  // Threshold-gated drag: prevents simple clicks or double-clicks on titlebar from entering OS modal drag loop
  let dragPending = false;
  let dragStartX = 0;
  let dragStartY = 0;

  titleDragArea.addEventListener('pointerdown', (e) => {
    if (e.button !== 0 || e.detail >= 2) return;
    setMenuOpen(false);
    dragPending = true;
    dragStartX = e.clientX;
    dragStartY = e.clientY;
  });

  window.addEventListener('pointermove', (e) => {
    if (!dragPending) return;
    if ((e.buttons & 1) === 0) {
      dragPending = false;
      return;
    }
    if (Math.hypot(e.clientX - dragStartX, e.clientY - dragStartY) >= DRAG_THRESHOLD_PX) {
      dragPending = false;
      const api = getApi();
      if (api && api.start_drag) api.start_drag();
    }
  });

  function cancelPendingDrag() { dragPending = false; }
  window.addEventListener('pointerup', cancelPendingDrag);
  window.addEventListener('pointercancel', cancelPendingDrag);

  resizeBottomEdge.addEventListener('pointerdown', (e) => {
    if (e.button !== 0 || !logOpen) return;
    setMenuOpen(false);
    const api = getApi();
    if (api && api.start_resize) api.start_resize('s');
  });

  // The cursor is followed by the Python side; capturing the pointer only keeps the resize cursor shape
  document.querySelectorAll('.resize-corner').forEach((corner) => {
    corner.addEventListener('pointerdown', (e) => {
      if (e.button !== 0) return;
      setMenuOpen(false);
      corner.setPointerCapture(e.pointerId);
      const api = getApi();
      if (api && api.start_resize) api.start_resize(corner.dataset.dir);
    });
  });

  document.getElementById('winMinBtn').addEventListener('click', () => {
    setMenuOpen(false);
    const api = getApi();
    if (api && api.minimize_window) api.minimize_window();
  });
  document.getElementById('winCloseBtn').addEventListener('click', () => {
    const api = getApi();
    if (api && api.close_window) api.close_window();
  });

  function escapeHtml(str) {
    return String(str)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;');
  }

  function refreshTitleStatus() {
    statusDot.classList.remove('syncing', 'armed', 'triggered', 'error');
    statusText.classList.remove('error');

    if (lastSyncState === 'syncing') {
      statusDot.classList.add('syncing');
      statusText.textContent = 'Syncing...';
      return;
    }
    if (lastSyncState === 'error') {
      statusDot.classList.add('error');
      statusText.classList.add('error');
      statusText.textContent = timerArmed ? 'Armed, connection failed' : 'Connection failed';
      return;
    }
    if (timerTriggeredActive) {
      statusDot.classList.add('triggered');
      statusText.textContent = 'Alert triggered';
    } else if (timerArmed) {
      statusDot.classList.add('armed');
      statusText.textContent = 'Armed';
    } else {
      statusText.textContent = 'Synced';
    }
  }

  function updateModeViews() {
    viewClock.classList.toggle('active', activeMode === 'clock');
    viewTimer.classList.toggle('active', activeMode === 'timer');
    btnClock.classList.toggle('active', activeMode === 'clock');
    btnTimer.classList.toggle('active', activeMode === 'timer');
  }

  async function toggleLogDrawer() {
    if (togglingLog) return;
    togglingLog = true;
    const nextOpen = !logOpen;
    const api = getApi();
    try {
      if (nextOpen) {
        logOpen = true;
        logBtn.classList.add('active-log');
        logDrawer.classList.add('open');
        renderLogs();
        resizeBottomEdge.classList.add('active');
        if (api && api.set_log_open) await api.set_log_open(true);
        requestAnimationFrame(updateLogScrollbar);
      } else {
        logOpen = false;
        logBtn.classList.remove('active-log');
        resizeBottomEdge.classList.remove('active');
        logDrawer.classList.remove('open');
        logHovered = false;
        logDragging = false;
        syncLogScrollbarVisibility();
        if (api && api.set_log_open) await api.set_log_open(false);
      }
    } finally {
      togglingLog = false;
    }
  }

  function formatLocalTimestamp(d) {
    const y = d.getFullYear();
    const mo = String(d.getMonth() + 1).padStart(2, '0');
    const da = String(d.getDate()).padStart(2, '0');
    return `${y}-${mo}-${da} ${d.toTimeString().slice(0, 8)}`;
  }

  function showLogDumpFeedback(ok, filename) {
    if (dumpFeedbackTimer) { clearTimeout(dumpFeedbackTimer); dumpFeedbackTimer = null; }
    logBtn.textContent = ok ? 'Saved' : 'Error';
    statusText.textContent = ok ? `Log dumped (${filename})` : 'Log dump failed';
    statusText.classList.toggle('error', !ok);
    dumpFeedbackTimer = setTimeout(() => {
      dumpFeedbackTimer = null;
      logBtn.textContent = 'Log';
      refreshTitleStatus();
    }, 1800);
  }

  function pushDumpErrorLog(reason) {
    const now = new Date();
    recordLogEntry({
      timestamp: formatLocalTimestamp(now),
      time: now.toTimeString().slice(0, 8),
      offset: 'Dump',
      uncert: '—',
      change: 'Failed',
      method: `Dump failed: ${reason || 'Unknown error'}`,
      isError: true
    });
    if (!logOpen) toggleLogDrawer();
  }

  async function dumpSyncLogs() {
    if (dumpingLogs) return;
    const api = getApi();
    if (!api || typeof api.dump_logs !== 'function') {
      pushDumpErrorLog('Dump API unavailable');
      showLogDumpFeedback(false, '');
      return;
    }
    dumpingLogs = true;
    try {
      const payload = {
        serverUrl: serverInput.value.trim() || DEFAULT_URL,
        offsetText: tOffsetEl.textContent || '—',
        uncertText: tUncertEl.textContent || '—',
        methodText: tMethodEl.textContent || '—',
        entries: allLogs
      };
      const res = await api.dump_logs(JSON.stringify(payload));
      if (res && res.ok) {
        showLogDumpFeedback(true, res.filename || '');
      } else {
        const reason = (res && res.error) ? res.error : 'Unknown dump error';
        pushDumpErrorLog(reason);
        showLogDumpFeedback(false, '');
      }
    } catch (e) {
      const reason = (e && e.message) ? e.message : 'Unexpected dump error';
      pushDumpErrorLog(reason);
      showLogDumpFeedback(false, '');
    } finally {
      dumpingLogs = false;
    }
  }

  function handleLogBtnClick() {
    const now = performance.now();
    logClickTimes.push(now);
    while (logClickTimes.length > 0 && (now - logClickTimes[0]) > LOG_DUMP_WINDOW_MS) {
      logClickTimes.shift();
    }
    if (logClickTimes.length >= LOG_DUMP_CLICKS) {
      logClickTimes = [];
      dumpSyncLogs();
      return;
    }
    toggleLogDrawer();
  }

  btnClock.addEventListener('click', () => { activeMode = 'clock'; updateModeViews(); ensureTickLoop(); });
  btnTimer.addEventListener('click', () => { activeMode = 'timer'; updateModeViews(); ensureTickLoop(); });
  logBtn.addEventListener('click', handleLogBtnClick);

  formatBtn.addEventListener('click', () => {
    use12Hour = !use12Hour;
    formatBtn.classList.toggle('toggled', use12Hour);
    formatBtn.textContent = use12Hour ? '12H' : '24H';
    ensureTickLoop();
  });

  msToggleBtn.addEventListener('click', () => {
    showMs = !showMs;
    msToggleBtn.classList.toggle('toggled', showMs);
    msToggleBtn.setAttribute('aria-pressed', String(showMs));
    viewClock.classList.toggle('hide-ms', !showMs);
    if (showMs) prevMs = '';
    ensureTickLoop();
  });

  function renderLogs() {
    if (!logOpen) return;
    logBodyEl.innerHTML = logs.map(l => {
      const cls = l.isError ? ' class="log-error"' : (l.isInfo ? ' class="log-info"' : '');
      const methodEsc = escapeHtml(l.method);
      return `<tr${cls}><td>${escapeHtml(l.time)}</td><td>${escapeHtml(l.offset)}</td><td>${escapeHtml(l.uncert)}</td><td>${escapeHtml(l.change)}</td><td class="log-method-cell" title="${methodEsc}">${methodEsc}</td></tr>`;
    }).join('');
    requestAnimationFrame(updateLogScrollbar);
  }

  function recordLogEntry(entry) {
    logs.unshift(entry);
    if (logs.length > 20) logs.pop();
    allLogs.unshift(entry);
    if (allLogs.length > MAX_DUMP_LOGS) allLogs.pop();
    renderLogs();
  }

  function pushErrorLog(reason) {
    const now = new Date();
    recordLogEntry({
      timestamp: formatLocalTimestamp(now),
      time: now.toTimeString().slice(0, 8),
      offset: 'Error',
      uncert: '—',
      change: 'Failed',
      method: reason || 'Connection failed',
      isError: true
    });
  }

  function setClockDisplay(h, m, s, ms, dateStr, ampmStr) {
    if (h !== prevHour) { prevHour = h; cHourEl.textContent = h; }
    if (m !== prevMin) { prevMin = m; cMinEl.textContent = m; }
    if (s !== prevSec) { prevSec = s; cSecEl.textContent = s; }
    if (showMs && ms !== prevMs) { prevMs = ms; cMsEl.textContent = ms; }
    if (dateStr !== prevDate) { prevDate = dateStr; cDateEl.textContent = dateStr; }
    if (ampmStr !== prevAmPm) { prevAmPm = ampmStr; cAmPm.textContent = ampmStr; }
  }

  function resetDisplaysToZero() {
    cancelScheduledTick();
    prevMs = '';
    lastDateDayKey = -1;
    setClockDisplay('00', '00', '00', '000', '—', '');
    cMsEl.textContent = '000';
    prevMs = '000';
    tOffsetEl.textContent = '—';
    tUncertEl.textContent = '—';

    disarmTimer();
    setZeroTargetInputs();
  }

  function scheduleNextAutoSync(delayMs) {
    if (autoSyncTimer) clearTimeout(autoSyncTimer);
    autoSyncTimer = setTimeout(() => { runServerSync(true); }, delayMs);
  }

  const signed = (n) => (n >= 0 ? '+' : '') + n;

  function applySyncResult(res) {
    syncFailed = false;
    offsetMs = res.offsetMs;
    setClockAnchor(Date.now());
    uncertMs = res.uncertMs;
    connMethod = res.method;
    tOffsetEl.textContent = `${offsetMs >= 0 ? '+' : ''}${(offsetMs / 1000).toFixed(3)} s (${signed(offsetMs)} ms)`;
    tUncertEl.textContent = `±${uncertMs} ms`;
    tMethodEl.textContent = connMethod;
    tMethodEl.classList.remove('error');
  }

  function applyZeroReset() {
    zeroResetPending = false;
    syncFailed = true;
    syncedUrl = '';
    resetDisplaysToZero();
    refreshTitleStatus();
  }

  // Returns the delay until the next attempt
  function handleSyncFailure(reason) {
    pushErrorLog(reason);
    // The clock keeps running on the last good offset, so a brief outage must not wipe it
    const offsetStillValid = syncedUrl === currentServerUrl;
    if (offsetStillValid && syncRetries < SYNC_RETRY_LIMIT) {
      syncRetries++;
      return SYNC_RETRY_MS;
    }
    tMethodEl.textContent = 'Sync failed';
    tMethodEl.classList.add('error');
    lastSyncState = 'error';
    if (offsetStillValid && timerArmed) {
      zeroResetPending = true;
      refreshTitleStatus();
    } else {
      applyZeroReset();
    }
    return FAILED_RETRY_MS[failedAttempts++] || RESYNC_INTERVAL_MS;
  }

  async function runServerSync(isAuto) {
    const seq = ++syncSeq;
    if (autoSyncTimer) { clearTimeout(autoSyncTimer); autoSyncTimer = null; }
    // Only Go applies the address field; an automatic re-sync must not pick up a half-typed one
    let url = currentServerUrl;
    if (!isAuto || !url) {
      if (!serverInput.value.trim()) serverInput.value = DEFAULT_URL;
      url = serverInput.value.trim();
    }
    const normUrl = url.includes('://') ? url : ('https://' + url);
    if (currentServerUrl !== normUrl) {
      const changeNow = new Date();
      recordLogEntry({
        timestamp: formatLocalTimestamp(changeNow),
        time: changeNow.toTimeString().slice(0, 8),
        offset: 'Server',
        uncert: '—',
        change: 'Changed',
        method: normUrl,
        isError: false,
        isInfo: true
      });
    }
    currentServerUrl = normUrl;
    const known = syncedUrl === normUrl;
    if (!isAuto) failedAttempts = 0;
    if (!known || !isAuto) {
      syncRetries = 0;
      lastSyncState = 'syncing';
      refreshTitleStatus();
    }

    let nextDelayMs = RESYNC_INTERVAL_MS;
    try {
      const api = getApi();
      if (!api) throw new Error('Backend API unavailable');

      // A new server is shown at once from a single reading, then measured precisely
      let res = null;
      if (!known) {
        res = await api.sync_server(url, true);
        if (seq !== syncSeq) return;
        if (res && res.ok) {
          applySyncResult(res);
          syncedUrl = normUrl;
          loggedOffsetMs = null;
          ensureTickLoop();
        }
      }
      if (!isAuto || !known) {
        const editingTimer = timeInputs.includes(document.activeElement);
        if ((known || (res && res.ok)) && !timerArmed && !editingTimer) setDefaultTargetInputs(getServerNowMs());
      }
      if (known || (res && res.ok)) {
        res = await api.sync_server(url, false);
        if (seq !== syncSeq) return;
      }

      if (res && res.ok) {
        applySyncResult(res);
        syncRetries = 0;
        failedAttempts = 0;
        zeroResetPending = false;
        const now = new Date(getServerNowMs());
        recordLogEntry({
          timestamp: formatLocalTimestamp(now),
          time: now.toTimeString().slice(0, 8),
          offset: `${signed(offsetMs)} ms`,
          uncert: `±${uncertMs} ms`,
          change: loggedOffsetMs === null ? 'Initial' : `${signed(offsetMs - loggedOffsetMs)} ms`,
          method: connMethod,
          isError: false
        });
        if (loggedOffsetMs === null) nextDelayMs = FIRST_RESYNC_MS;
        loggedOffsetMs = offsetMs;
        lastSyncState = 'synced';
        refreshTitleStatus();
        ensureTickLoop();
      } else {
        nextDelayMs = handleSyncFailure((res && res.error) ? res.error : 'Unable to reach server');
      }
    } catch (e) {
      if (seq !== syncSeq) return;
      nextDelayMs = handleSyncFailure((e && e.message) ? `Error: ${e.message}` : 'Unexpected sync error');
    } finally {
      if (seq === syncSeq) scheduleNextAutoSync(nextDelayMs);
    }
  }

  // Added only once the page is up: pywebview waits for the page load, so a blocked font server
  // would otherwise leave the window without sync and without a working Close button
  function loadWebFont() {
    const link = document.createElement('link');
    link.rel = 'stylesheet';
    link.href = 'https://fonts.googleapis.com/css2?family=Ubuntu:wght@300;400;500&display=swap';
    document.head.appendChild(link);
  }

  function startInitialSync() {
    if (initSyncStarted || !getApi()) return;
    initSyncStarted = true;
    runServerSync(false);
    loadWebFont();
  }

  // Windows reports the network as back: do not wait for the next retry
  window.addEventListener('online', () => {
    if (syncRetries === 0 && failedAttempts === 0) return;
    failedAttempts = 0;
    runServerSync(true);
  });

  applyBtn.addEventListener('click', () => runServerSync(false));
  serverInput.addEventListener('keydown', (e) => {
    if ((e.key === 'Enter' || e.keyCode === 13) && !e.isComposing) {
      e.preventDefault();
      applyBtn.click();
    }
  });
  if (getApi()) {
    startInitialSync();
  } else {
    window.addEventListener('pywebviewready', startInitialSync, { once: true });
  }

  // ===== Audio Engine =====
  let audioCtx = null;
  let volumeNode = null;  // Shared gain, so volume/mute also applies to beeps already queued

  function getAudioCtx() {
    if (!audioCtx) {
      const Ctx = window.AudioContext || window.webkitAudioContext;
      if (Ctx) {
        audioCtx = new Ctx();
        volumeNode = audioCtx.createGain();
        volumeNode.gain.value = muted ? 0 : volume / 100;
        volumeNode.connect(audioCtx.destination);
      }
    }
    if (audioCtx && audioCtx.state === 'suspended') {
      audioCtx.resume().catch(() => {});
    }
    return audioCtx;
  }

  // Pre-unlock AudioContext on first user interaction
  function unlockAudio() { getAudioCtx(); }
  window.addEventListener('pointerdown', unlockAudio, { once: true, passive: true });
  window.addEventListener('keydown', unlockAudio, { once: true, passive: true });

  function emitBeepPulse(ctx, freq, start, duration, amp) {
    const osc = ctx.createOscillator();
    const filter = ctx.createBiquadFilter();
    const gain = ctx.createGain();
    osc.type = 'square';
    osc.frequency.setValueAtTime(freq, start);
    filter.type = 'lowpass';
    filter.frequency.setValueAtTime(2600, start);
    gain.gain.setValueAtTime(0.0001, start);
    gain.gain.linearRampToValueAtTime(amp, start + 0.005);
    gain.gain.setValueAtTime(amp, start + Math.max(0.01, duration - 0.012));
    gain.gain.exponentialRampToValueAtTime(0.0001, start + duration);
    osc.connect(filter);
    filter.connect(gain);
    gain.connect(volumeNode);
    osc.onended = () => {
      try {
        osc.disconnect();
        filter.disconnect();
        gain.disconnect();
      } catch (e) {}
    };
    osc.start(start);
    osc.stop(start + duration + 0.005);
    return osc;
  }

  function playVolumeFeedback() {
    if (muted || volume <= 0) return;
    try {
      const ctx = getAudioCtx();
      if (ctx) emitBeepPulse(ctx, 1000, ctx.currentTime, 0.065, 0.14);
    } catch (e) {}
  }

  function queueAlertBeep(isFinal, delayMs) {
    try {
      const ctx = getAudioCtx();
      if (!ctx) return;
      const start = Math.max(ctx.currentTime, ctx.currentTime + delayMs / 1000 - (ctx.outputLatency || 0));
      queuedBeeps.push(isFinal
        ? emitBeepPulse(ctx, 1400, start, 0.6, 0.2)
        : emitBeepPulse(ctx, 1000, start, 0.085, 0.16));
    } catch (e) {}
  }

  // ===== Vertical Volume Control (Beep only after drag release, scroll end, or arrow keyup) =====
  let volume = 70;
  let muted = false;
  let hoveredControl = null;
  let volWheelDebounce = null;
  let volKeyActive = false;

  const volWidget = document.getElementById('volWidget');
  const volTrackWrap = document.getElementById('volTrackWrap');
  const volFill = document.getElementById('volFill');
  const volThumb = document.getElementById('volThumb');
  const volValText = document.getElementById('volValText');
  const volMuteField = document.getElementById('volMuteField');
  const spkWave1 = document.getElementById('spkWave1');
  const spkWave2 = document.getElementById('spkWave2');
  const spkSlash = document.getElementById('spkSlash');

  function renderVolume() {
    volFill.style.height = volume + '%';
    volThumb.style.bottom = volume + '%';
    volValText.textContent = muted ? 'MUTE' : String(volume);
    volWidget.setAttribute('aria-valuenow', String(volume));
    volWidget.classList.toggle('muted', muted);
    if (volumeNode) volumeNode.gain.value = muted ? 0 : volume / 100;
    spkWave1.style.display = muted || volume === 0 ? 'none' : '';
    spkWave2.style.display = muted || volume < 45 ? 'none' : '';
    spkSlash.style.display = muted ? '' : 'none';
  }

  function setVolumeSilent(nextVol) {
    const clamped = Math.max(0, Math.min(100, Math.round(nextVol)));
    if (clamped !== volume) {
      volume = clamped;
      renderVolume();
    }
  }
  renderVolume();

  let draggingVol = false;
  function updateVolFromPointer(clientY) {
    const rect = volTrackWrap.getBoundingClientRect();
    const h = Math.max(1, rect.height);
    const ratio = 1 - (clientY - rect.top) / h;
    setVolumeSilent(ratio * 100);
  }
  volTrackWrap.addEventListener('pointerdown', (e) => {
    if (e.button !== 0) return;
    draggingVol = true;
    volWidget.focus();
    try { volTrackWrap.setPointerCapture(e.pointerId); } catch (err) {}
    updateVolFromPointer(e.clientY);
  });
  volTrackWrap.addEventListener('pointermove', (e) => {
    if (draggingVol) updateVolFromPointer(e.clientY);
  });
  function finishVolDrag() {
    if (!draggingVol) return;
    draggingVol = false;
    playVolumeFeedback();
  }
  volTrackWrap.addEventListener('pointerup', finishVolDrag);
  volTrackWrap.addEventListener('pointercancel', finishVolDrag);

  volMuteField.addEventListener('click', (e) => {
    e.stopPropagation();
    muted = !muted;
    renderVolume();
    if (!muted) playVolumeFeedback();
  });
  volWidget.addEventListener('mouseenter', () => { hoveredControl = volWidget; });
  volWidget.addEventListener('mouseleave', () => { if (hoveredControl === volWidget) hoveredControl = null; });
  volWidget.addEventListener('wheel', (e) => {
    e.preventDefault();
    setVolumeSilent(volume + (e.deltaY < 0 ? 1 : -1));
    if (volWheelDebounce) clearTimeout(volWheelDebounce);
    volWheelDebounce = setTimeout(() => {
      volWheelDebounce = null;
      playVolumeFeedback();
    }, 220);
  }, { passive: false });

  // ===== Server-Time Target Timer =====
  const pad2 = n => String(n).padStart(2, '0');
  const pad3 = n => String(n).padStart(3, '0');
  const days = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'];
  const months = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];

  const tH = document.getElementById('tH');
  const tM = document.getElementById('tM');
  const tS = document.getElementById('tS');
  const tMs = document.getElementById('tMs');
  const timeInputs = [tH, tM, tS, tMs];
  const timerSetBtn = document.getElementById('timerSetBtn');
  const timerResetBtn = document.getElementById('timerResetBtn');
  const timerStatusLine = document.getElementById('timerStatusLine');
  const vTimerMeter = document.getElementById('vTimerMeter');
  const vSegs = Array.from(document.querySelectorAll('#vTimerSegs .v-seg'));

  const COUNTDOWN_STEPS = 10;
  const ALERT_POLL_MS = 200;
  const ALERT_LOOKAHEAD_MS = 600;
  const ALERT_MAX_LATE_MS = 250;
  let lastQueuedSec = 0;   // Every second at or above this has been dealt with
  let queuedBeeps = [];
  let stopAlertTicker = null;
  let triggerFlashTimeout = null;
  let timerArmed = false;
  let timerTriggeredActive = false;
  let targetEpochMs = null;
  let savedTarget = { h: '00', m: '00', s: '00', ms: '000' };

  function setDefaultTargetInputs(baseServerMs) {
    const serverBase = typeof baseServerMs === 'number' ? baseServerMs : getServerNowMs();
    const d = new Date(serverBase + 60000);
    tH.value = pad2(d.getHours());
    tM.value = pad2(d.getMinutes());
    tS.value = pad2(d.getSeconds());
    tMs.value = '000';
    savedTarget = { h: tH.value, m: tM.value, s: tS.value, ms: tMs.value };
  }
  setDefaultTargetInputs();

  function setZeroTargetInputs() {
    tH.value = '00'; tM.value = '00'; tS.value = '00'; tMs.value = '000';
    savedTarget = { h: '00', m: '00', s: '00', ms: '000' };
  }

  function restoreTargetInputs() {
    tH.value = savedTarget.h; tM.value = savedTarget.m;
    tS.value = savedTarget.s; tMs.value = savedTarget.ms;
  }

  function formatInput(el, val) {
    const min = Number(el.dataset.min), max = Number(el.dataset.max), pad = Number(el.dataset.pad);
    el.value = String(Math.max(min, Math.min(max, val))).padStart(pad, '0');
  }

  function stepTimeInput(el, delta) {
    if (timerArmed) return;
    const min = Number(el.dataset.min), max = Number(el.dataset.max), pad = Number(el.dataset.pad);
    const range = max - min + 1;
    const cur = parseInt(el.value, 10) || 0;
    const wrapped = (((cur - min + delta) % range) + range) % range + min;
    el.value = String(wrapped).padStart(pad, '0');
  }

  timeInputs.forEach(inp => {
    inp.addEventListener('mouseenter', () => { hoveredControl = inp; });
    inp.addEventListener('mouseleave', () => { if (hoveredControl === inp) hoveredControl = null; });
    inp.addEventListener('wheel', (e) => { e.preventDefault(); stepTimeInput(inp, e.deltaY < 0 ? 1 : -1); }, { passive: false });
    inp.addEventListener('input', () => { inp.value = inp.value.replace(/[^0-9]/g, ''); });
    inp.addEventListener('blur', () => { formatInput(inp, parseInt(inp.value, 10) || 0); });
  });

  window.addEventListener('keydown', (e) => {
    if (e.key !== 'ArrowUp' && e.key !== 'ArrowDown') return;
    const activeEl = document.activeElement;
    const target = (timeInputs.includes(activeEl) || activeEl === volWidget) ? activeEl : hoveredControl;
    if (!target || (activeEl && activeEl.tagName === 'INPUT' && target !== activeEl)) return;
    e.preventDefault();
    const delta = e.key === 'ArrowUp' ? 1 : -1;
    if (target === volWidget) {
      volKeyActive = true;
      setVolumeSilent(volume + delta);
    } else if (timeInputs.includes(target)) {
      stepTimeInput(target, delta);
    }
  });

  window.addEventListener('keyup', (e) => {
    if ((e.key === 'ArrowUp' || e.key === 'ArrowDown') && volKeyActive) {
      volKeyActive = false;
      playVolumeFeedback();
    }
  });

  window.addEventListener('blur', () => {
    cancelPendingDrag();
    volKeyActive = false;
    logHovered = false;
    logDragging = false;
    logScrollbarThumb.classList.remove('dragging');
    syncLogScrollbarVisibility();
  });

  function computeTargetEpoch(serverNowMs) {
    const d = new Date(serverNowMs);
    d.setHours(parseInt(tH.value, 10) || 0, parseInt(tM.value, 10) || 0, parseInt(tS.value, 10) || 0, parseInt(tMs.value, 10) || 0);
    if (d.getTime() <= serverNowMs) d.setDate(d.getDate() + 1);
    return d.getTime();
  }

  function clearTriggerFlash() {
    if (triggerFlashTimeout) { clearTimeout(triggerFlashTimeout); triggerFlashTimeout = null; }
    timerTriggeredActive = false;
  }

  // Page timers are throttled to once a second or worse while minimized; worker timers are not
  function startAlertTicker() {
    if (stopAlertTicker) return;
    const onTick = () => evaluateTimer(getServerNowMs());
    try {
      const code = `setInterval(() => postMessage(0), ${ALERT_POLL_MS})`;
      const codeUrl = URL.createObjectURL(new Blob([code], { type: 'text/javascript' }));
      const worker = new Worker(codeUrl);
      worker.onmessage = onTick;
      stopAlertTicker = () => { worker.terminate(); URL.revokeObjectURL(codeUrl); };
    } catch (e) {
      const id = setInterval(onTick, ALERT_POLL_MS);
      stopAlertTicker = () => clearInterval(id);
    }
  }

  // Hands beeps to the audio clock shortly before they are due, so they start on the exact moment
  function queueDueBeeps(remainMs) {
    let sec = Math.min(lastQueuedSec - 1, Math.floor((remainMs + ALERT_MAX_LATE_MS) / 1000));
    for (; sec >= 0 && sec * 1000 >= remainMs - ALERT_LOOKAHEAD_MS; sec--) {
      lastQueuedSec = sec;
      if (sec === 0 || alertSeconds.has(sec)) queueAlertBeep(sec === 0, remainMs - sec * 1000);
    }
  }

  function disarmTimer(keepBeeps) {
    if (stopAlertTicker) { stopAlertTicker(); stopAlertTicker = null; }
    if (!keepBeeps) {
      queuedBeeps.forEach(osc => { try { osc.stop(); } catch (e) {} });
    }
    queuedBeeps = [];
    clearTriggerFlash();
    timerArmed = false;
    targetEpochMs = null;
    setTimerArmedState(false);
    timerStatusLine.classList.remove('triggered');
    timerStatusLine.textContent = 'Target server time';
    renderVerticalMeter('idle', 0);
  }

  function renderVerticalMeter(state, remainSec) {
    const activeStep = state === 'countdown'
      ? Math.min(COUNTDOWN_STEPS, Math.max(1, Math.ceil(remainSec)))
      : 0;
    const key = `${state}:${activeStep}`;
    if (key === prevMeterKey) return;
    prevMeterKey = key;

    for (let i = 0; i < vSegs.length; i++) {
      const seg = vSegs[i];
      const step = Number(seg.dataset.step);
      seg.classList.remove('lit', 'triggered-lit');
      if (state === 'waiting') {
        seg.classList.add('lit');
      } else if (state === 'countdown') {
        if (step <= activeStep) seg.classList.add('lit');
      } else if (state === 'triggered') {
        seg.classList.add('triggered-lit');
      }
    }
  }

  function setTimerArmedState(armed) {
    timeInputs.forEach(inp => { inp.disabled = armed; });
    timerSetBtn.textContent = armed ? 'Cancel' : 'Set';
    vTimerMeter.setAttribute('aria-checked', String(armed));
  }

  function setRemainingToInputs(remainMs) {
    const clamped = Math.max(0, Math.floor(remainMs));
    const h = pad2(Math.floor(clamped / 3600000));
    const m = pad2(Math.floor((clamped % 3600000) / 60000));
    const s = pad2(Math.floor((clamped % 60000) / 1000));
    const ms = pad3(clamped % 1000);
    if (tH.value !== h) tH.value = h;
    if (tM.value !== m) tM.value = m;
    if (tS.value !== s) tS.value = s;
    if (tMs.value !== ms) tMs.value = ms;
  }

  function evaluateTimer(serverNow) {
    if (!timerArmed || targetEpochMs === null) return;
    const remainMs = targetEpochMs - serverNow;
    queueDueBeeps(remainMs);
    if (remainMs <= 0) {
      // The moment passed unseen (PC asleep or stalled, server time stepped): late beats silent
      if (lastQueuedSec > 0) queueAlertBeep(true, 0);
      disarmTimer(true);
      restoreTargetInputs();
      timerStatusLine.classList.add('triggered');
      timerStatusLine.innerHTML = '<strong>Alert triggered</strong>';
      timerTriggeredActive = true;
      refreshTitleStatus();
      renderVerticalMeter('triggered', 0);
      triggerFlashTimeout = setTimeout(() => {
        clearTriggerFlash();
        renderVerticalMeter('idle', 0);
        refreshTitleStatus();
        if (zeroResetPending) applyZeroReset();
      }, 1500);
      return;
    }
    if (document.hidden) return;
    if (activeMode === 'timer') setRemainingToInputs(remainMs);
    const remainSec = remainMs / 1000;
    renderVerticalMeter(remainSec <= COUNTDOWN_STEPS ? 'countdown' : 'waiting', remainSec);
  }

  function toggleTimerArm() {
    if (syncFailed) return;
    if (timerArmed) {
      disarmTimer();
      restoreTargetInputs();
      if (zeroResetPending) applyZeroReset();
    } else {
      clearTriggerFlash();
      timeInputs.forEach(inp => formatInput(inp, parseInt(inp.value, 10) || 0));
      savedTarget = { h: tH.value, m: tM.value, s: tS.value, ms: tMs.value };
      const serverNow = getServerNowMs();
      targetEpochMs = computeTargetEpoch(serverNow);
      lastQueuedSec = Math.ceil((targetEpochMs - serverNow) / 1000);
      timerArmed = true;
      setTimerArmedState(true);
      timerStatusLine.classList.remove('triggered');
      timerStatusLine.innerHTML = `Target <strong>${savedTarget.h}:${savedTarget.m}:${savedTarget.s}.${savedTarget.ms}</strong>`;
      getAudioCtx();  // Open the audio device now, not at the first beep
      startAlertTicker();
    }
    refreshTitleStatus();
    ensureTickLoop();
  }

  timerSetBtn.addEventListener('click', toggleTimerArm);
  vTimerMeter.addEventListener('click', toggleTimerArm);

  timerResetBtn.addEventListener('click', () => {
    disarmTimer();
    setZeroTargetInputs();
    if (zeroResetPending) applyZeroReset();
    refreshTitleStatus();
    ensureTickLoop();
  });

  function cancelScheduledTick() {
    if (tickRafId) { cancelAnimationFrame(tickRafId); tickRafId = 0; }
    if (tickTimeoutId) { clearTimeout(tickTimeoutId); tickTimeoutId = 0; }
  }

  function ensureTickLoop() {
    cancelScheduledTick();
    tick();
  }

  // Every frame only while milliseconds are on screen; otherwise at the next visible change
  function scheduleNextTick(serverNow) {
    if (activeMode === 'clock' ? showMs : timerArmed) {
      tickRafId = requestAnimationFrame(tick);
    } else if (activeMode === 'clock') {
      const untilNextSecond = (ms) => ((ms % 1000) + 1000) % 1000 || 1000;
      let delay = untilNextSecond(-serverNow);
      if (timerArmed) delay = Math.min(delay, untilNextSecond(targetEpochMs - serverNow));
      tickTimeoutId = setTimeout(tick, Math.ceil(delay) + 1);
    }
  }

  function tick() {
    tickRafId = 0;
    tickTimeoutId = 0;
    if (document.hidden || syncFailed) return;
    const serverNow = getServerNowMs();
    if (activeMode === 'clock') {
      const d = new Date(serverNow);
      const rawH = d.getHours();
      const displayH = use12Hour ? (rawH % 12 || 12) : rawH;
      const dayKey = d.getFullYear() * 10000 + d.getMonth() * 100 + d.getDate();
      if (dayKey !== lastDateDayKey) {
        lastDateDayKey = dayKey;
        cachedDateStr = `${days[d.getDay()]}, ${months[d.getMonth()]} ${d.getDate()}`;
      }
      const ampmStr = use12Hour ? (rawH >= 12 ? 'PM' : 'AM') : '';
      setClockDisplay(
        pad2(displayH),
        pad2(d.getMinutes()),
        pad2(d.getSeconds()),
        showMs ? pad3(d.getMilliseconds()) : prevMs,
        cachedDateStr,
        ampmStr
      );
    }
    evaluateTimer(serverNow);
    if (!syncFailed) scheduleNextTick(serverNow);
  }

  document.addEventListener('visibilitychange', () => {
    if (document.hidden) {
      cancelScheduledTick();
    } else {
      ensureTickLoop();
    }
  });

  ensureTickLoop();
})();
</script>
</body>
</html>
"""


def _parse_json_timestamp(data, date_ts=None):
    """Return (unix seconds, resolution in seconds) from the most precise known field, or None.

    date_ts is the Date header of the same response; fields that contradict it are not the current time.
    Raises ValueError when the only usable field is a local time of an unknown zone.
    """
    if not isinstance(data, dict):
        return None
    found = []
    zoneless = False
    for k in ("unixtime", "timestamp", "epoch", "time", "currentTimeMillis"):
        val = data.get(k)
        if isinstance(val, (int, float)) and not isinstance(val, bool) and 0 < val < 1e16:
            sec = val / 1000.0 if val > 1e12 else float(val)
            if 1e9 < sec < 5e9:
                found.append((1.0 if sec.is_integer() else 0.001, sec))
    for k in ("dateTime", "datetime", "utc_datetime", "currentDateTime", "iso"):
        val = data.get(k)
        if isinstance(val, str):
            try:
                dt = datetime.datetime.fromisoformat(val.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    if date_ts is None:
                        zoneless = True  # Could be any zone; guessing may be hours off
                        continue
                    sec = dt.replace(tzinfo=datetime.timezone.utc).timestamp()
                    # Zone-less local time: the Date header reveals its UTC offset (15 min steps)
                    sec -= round((sec - date_ts) / 900.0) * 900
                else:
                    sec = dt.timestamp()
                found.append((0.001 if dt.microsecond else 1.0, sec))
            except Exception:
                pass
    if date_ts is not None:
        found = [f for f in found if abs(f[1] - date_ts) <= JSON_DATE_TOLERANCE_S]
    if not found:
        if zoneless:
            raise ValueError("JSON time has no time zone")
        return None
    resolution, sec = min(found)
    return sec, resolution


def _parse_http_date(text):
    """Return an HTTP date in unix seconds, or None."""
    try:
        dt = email.utils.parsedate_to_datetime(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


def _parse_age(text):
    """Return the seconds in an Age header, 0 without a plausible one."""
    return int(text) if re.fullmatch(r"\s*[0-9]{1,9}\s*", text or "") else 0


def _is_http_sys(headers):
    """True if the headers of an answer to HEAD come in the order that is peculiar to http.sys.

    Go, which sorts them by name, comes close to it, but writes Content-Length after the Date.
    """
    names = [name.lower() for name in headers.keys()]
    if len(names) < 4 or "date" not in names:  # So few could come from anything
        return False
    at = names.index("date")
    ranks = [
        HTTP_SYS_ORDER.index(name) if name in HTTP_SYS_ORDER and name not in names[:i] else len(HTTP_SYS_ORDER)
        for i, name in enumerate(names[:at])
    ]
    return (
        ranks == sorted(ranks)
        and "content-length" in names[:at]
        and set(names[at + 1:]) <= {"connection"}
        and headers.get("Connection", "close").lower() == "close"
    )


def _is_date_late(headers):
    """True if the server writing the Date header is known to refresh it up to LATE_DATE_S late."""
    fronts = " ".join(headers.get_all("Server", []) + headers.get_all("Via", []))
    if EXACT_DATE_FRONTS.search(fronts) or any(name in headers for name in EXACT_DATE_HEADERS):
        return False
    return _is_http_sys(headers) or any(
        re.match(sign, value.strip(), re.IGNORECASE)
        for name, sign in LATE_DATE_SIGNS
        for value in headers.get_all(name, [])
    )


def _is_s3_date_right(status, headers):
    """True if Amazon S3 dated this answer to a GET request by its clock.

    It does so for objects, found or missing. Lists, redirects and error pages are dated up to a second
    ahead or late, and so is a copy that CloudFront merely had confirmed.
    """
    if "X-Amz-Bucket-Region" in headers:
        return False
    if status in (403, 404):
        return "xml" in headers.get("Content-Type", "")
    return status in (200, 206) and headers.get("X-Cache", "Miss").startswith("Miss")


def _parse_expiry_times(headers, date):
    """Return {(field, minutes ahead): unix seconds} for the expiry times that reveal the current time.

    Web applications compute them from the exact clock, mostly as now plus some whole minutes, so that
    the seconds are those of the current time. Only times within a second of the Date header qualify.
    """
    texts = {"Expires": headers.get("Expires")}
    for cookie in headers.get_all("Set-Cookie", []):
        expires = re.search(r";\s*expires=([^;]+)", cookie, re.IGNORECASE)
        if expires and not FRONT_COOKIES.match(cookie.strip()):
            texts[cookie.partition("=")[0].strip()] = expires[1]
    times = {}
    for field, text in texts.items():
        ts = _parse_http_date(text)
        if ts is not None:
            minutes = round((ts - date) / 60.0)
            if abs(ts - minutes * 60.0 - date) <= 1.0:
                times[field, minutes] = ts - minutes * 60.0
    return times


def _describe_exception(exc: Exception) -> str:
    if isinstance(exc, socket.gaierror):
        return "DNS lookup failed (host not found)"
    if isinstance(exc, TimeoutError):
        return f"Connection timed out ({PROBE_TIMEOUT_S:g}s)"
    if isinstance(exc, ssl.SSLCertVerificationError):
        return f"SSL certificate error ({exc.verify_message or 'verification failed'})"
    if isinstance(exc, ssl.SSLError):
        return f"SSL/TLS error ({getattr(exc, 'reason', str(exc))})"
    if isinstance(exc, ConnectionRefusedError):
        return "Connection refused by server"
    if isinstance(exc, ConnectionResetError):
        return "Connection reset by server"
    if isinstance(exc, (http.client.InvalidURL, ValueError)):
        return "Invalid URL format"
    if isinstance(exc, http.client.HTTPException):
        return f"HTTP protocol error ({type(exc).__name__})"
    return f"{type(exc).__name__}: {exc}"


def _is_fatal_network_error(exc: Exception) -> bool:
    return isinstance(
        exc,
        (
            socket.gaierror,
            TimeoutError,
            ssl.SSLError,
            ConnectionRefusedError,
            http.client.InvalidURL,
            ValueError,
        ),
    )


class _DeadlineReader(io.RawIOBase):
    """Socket reader with one deadline for the whole response instead of one per received chunk."""

    def __init__(self, sock, raw):
        self._sock, self._raw = sock, raw
        self._deadline = time.perf_counter() + PROBE_TIMEOUT_S

    def readable(self):
        return True

    def readinto(self, buf):
        left = self._deadline - time.perf_counter()
        if left <= 0:
            raise TimeoutError("response not finished in time")
        self._sock.settimeout(left)
        return self._raw.readinto(buf)

    def close(self):
        if not self.closed:
            try:
                self._sock.settimeout(PROBE_TIMEOUT_S)  # The next request or TLS handshake starts afresh
            except OSError:
                pass
            self._raw.close()
        super().close()


class _DeadlineResponse(http.client.HTTPResponse):
    """Keeps a server that trickles its answer from blocking the sync, and every later one, forever."""

    def __init__(self, sock, *args, **kwargs):
        super().__init__(sock, *args, **kwargs)
        self.fp = io.BufferedReader(_DeadlineReader(sock, self.fp.detach()))


class _TimeProbe:
    """Keep-alive HTTP(S) connection that brackets each server timestamp between two local readings.

    It also learns how to ask a server and how to read its answers, so it is kept for the next sync.
    """

    HEADERS = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) ServerClock/1.0",
        "Cache-Control": "no-cache",
        "Connection": "keep-alive",
    }

    # Ways to ask, in the order in which they are tried while the answers come from a cache
    PAGE, PAGE_QUERY, ROBOTS_QUERY, STORED_PAGE = range(4)
    QUERIES = (PAGE_QUERY, ROBOTS_QUERY)

    def __init__(self, url: str, ssl_ctx, method: str = "HEAD"):
        self.url = url
        self.method = method
        self.way = self.PAGE
        self.error = None
        self.lagging = False  # The last timestamp may be up to LATE_DATE_S late
        self.stored = False  # It is the time of a stored page plus its age
        self.doubtful = False  # It came from a cache; there may be a better way to ask
        self.has_date = False  # The last response carried a usable Date header
        self.date_only = False  # Its JSON timestamp proved useless
        self.expiry_field = None  # The expiry time that the last timestamp was taken from
        self.keep_alive = True
        self.answers = 0  # Responses received over the current connection
        self._start_url = url
        self._ssl_ctx = ssl_ctx
        self._conn = None
        self._origin = ""
        self._path = "/"
        self._headers = self.HEADERS
        self._via_proxy = False  # Plain http through a proxy, which may answer in the server's place
        self._usable = False  # The page is a stored one, but tells the time roughly
        self._misled = False  # The last redirect led to an old page, maybe the error page for HEAD
        self._forget_readings()
        self.begin()

    def begin(self):
        """Prepare for a new sync."""
        self.error = None
        self._redirects = 0
        self._redirect_offset = None  # Date header minus local time in the last redirect
        self._expiry_fields = None  # Those that agreed with the Date header in every response so far

    def _forget_readings(self):
        self.stored = False
        self._late = False  # One of the servers that answer is known to refresh its Date late
        # Lowest and highest server minus local time, reading the Date header without and with Age
        self._offsets = ([math.inf, -math.inf], [math.inf, -math.inf])

    def _is_last_way(self):
        return self.way == self.STORED_PAGE or (self.way == self.ROBOTS_QUERY and not self._usable)

    def next_way(self):
        """Ask differently after an answer from a cache; False if nothing is left to try.

        A query that is new every time gets past most caches. Some ignore it for their pages, but hardly
        any for robots.txt. What remains is the stored page, provided that it revealed its age.
        """
        if not (self._misled and self.use_get()):
            if self._is_last_way():
                return False
            self.way += 1
        self._expiry_fields = None
        self._forget_readings()
        return True

    def leave_query(self):
        """Ask differently after an address with a query brought no usable answer at all."""
        return self.way in self.QUERIES and self.next_way()

    def use_get(self):
        """Ask for the whole page if HEAD, which some servers do not support, brought no usable answer."""
        if self.method == "GET" or self.way in self.QUERIES:
            return False
        self.close()
        self.method, self.url = "GET", self._start_url
        self._redirects = 0
        return True

    def connect(self):
        """Open the connection up front so DNS/TCP/TLS time never counts as request latency."""
        if self._conn is None:
            parts = urllib.parse.urlsplit(self.url)
            scheme, host, port = parts.scheme.lower(), parts.hostname, parts.port
            self._path = urllib.parse.quote(parts.path or "/", safe="/%:@!$&'()*+,;=~")
            if parts.query:
                self._path += "?" + urllib.parse.quote(parts.query, safe="/%:@!$&'()*+,;=~?")
            self._origin = ""
            self._headers = dict(self.HEADERS)
            self._via_proxy = False

            proxies = urllib.request.getproxies()
            proxy = proxies.get(scheme)
            if proxy and urllib.request.proxy_bypass(host):
                proxy = None
            via = urllib.parse.urlsplit(proxy if "://" in proxy else "http://" + proxy) if proxy else None
            if via is not None and via.scheme in ("http", "https") and via.hostname:
                auth = {}
                if via.username:
                    cred = f"{urllib.parse.unquote(via.username)}:{urllib.parse.unquote(via.password or '')}"
                    auth["Proxy-Authorization"] = "Basic " + base64.b64encode(cred.encode()).decode()
                if scheme == "https":
                    self._conn = http.client.HTTPSConnection(
                        via.hostname, via.port or 80, timeout=PROBE_TIMEOUT_S, context=self._ssl_ctx
                    )
                    self._conn.set_tunnel(host, port or 443, auth)
                else:
                    self._conn = http.client.HTTPConnection(
                        via.hostname, via.port or 80, timeout=PROBE_TIMEOUT_S
                    )
                    self._origin = f"http://{parts.netloc}"
                    self._headers.update(auth)
                    self._via_proxy = True
            elif scheme == "https":
                self._conn = http.client.HTTPSConnection(
                    host, port, timeout=PROBE_TIMEOUT_S, context=self._ssl_ctx
                )
            else:
                self._conn = http.client.HTTPConnection(host, port, timeout=PROBE_TIMEOUT_S)
            self._conn.response_class = _DeadlineResponse
        if self._conn.sock is None:
            self.answers = 0
            self._conn.connect()

    def sample(self):
        """Return (server timestamp, its resolution, local time before, after, label), or None if untimed."""
        while True:
            self.connect()
            path = "/robots.txt" if self.way == self.ROBOTS_QUERY else self._path
            if self.way in self.QUERIES:
                path += f"{'&' if '?' in path else '?'}_={time.time_ns()}"
            t0 = time.perf_counter()
            self._conn.request(self.method, self._origin + path, headers=self._headers)
            resp = self._conn.getresponse()
            t1 = time.perf_counter()
            self.answers += 1

            status, reason = resp.status, resp.reason or ""
            ctype = (resp.getheader("Content-Type") or "").lower()
            is_json = self.method == "GET" and "json" in ctype and 200 <= status < 300
            body = b""
            if self.method == "HEAD":
                resp.read()
            elif is_json or (resp.length is not None and resp.length <= 65536):
                body = resp.read(65536)
                if not resp.isclosed():
                    self.close()
            else:
                self.close()  # Only the headers matter; do not download a full page
            if not self.keep_alive:
                self.close()
            if self.method == "HEAD" and resp.getheader("Server") == "AmazonS3":
                self.method = "GET"  # Amazon S3 dates its answers to HEAD a second ahead, those to GET right
                continue

            date = _parse_http_date(resp.headers.get("Date"))
            location = resp.getheader("Location")
            if (
                status in (301, 302, 303, 307, 308)
                and location
                and self._redirects < MAX_REDIRECTS
                and self.way not in self.QUERIES  # There, any answer of the server will do
            ):
                target = _normalize_url(urllib.parse.urljoin(self.url, location))
                if target is not None:
                    self._redirects += 1
                    if date is not None:
                        self._redirect_offset = date - t1
                    self.close()
                    self.url = target
                    continue

            if status in (407, 511) or (self._via_proxy and status in (502, 503, 504)):
                # Written by a proxy or login gateway: its Date is not the server's clock
                self.error = f"Proxy or gateway error: HTTP {status} {reason}".strip()
                return None

            self.has_date = date is not None
            stamp, label = self._read_headers(status, resp.headers, date, t0, t1) if self.has_date else (None, None)
            untimed = "No Date header or JSON timestamp in response"
            if is_json and not self.date_only:
                try:
                    data = json.loads(body.decode("utf-8", errors="ignore"))
                except ValueError:
                    data = None
                try:
                    parsed = _parse_json_timestamp(data, stamp[0] if stamp else None)
                except ValueError as exc:
                    parsed, untimed = None, str(exc)
                if parsed is not None:
                    stamp, label = parsed, "JSON API timestamp"
                    self.lagging, self.expiry_field = False, None
            if stamp is None:
                self.error = (
                    f"HTTP {status} {reason}".strip() + " (no Date header)"
                    if status >= 400
                    else untimed
                )
                return None
            return (*stamp, t0, t1, label)

    def _read_headers(self, status, headers, date, t0, t1):
        """Return ((server timestamp, its resolution), label) from the clock that the headers show best."""
        self.lagging, self.expiry_field = False, None

        # The Date of a cached page is either the current time (Cloudflare, Fastly) or that of the stored
        # copy, which Age brings up to now (CloudFront, Squid). Only the right reading runs like a clock;
        # until that shows, the one nearer to the local clock is taken
        age = _parse_age(headers.get("Age"))
        local, wall = (t0 + t1) / 2.0, time.time()
        ranks = []
        for offsets, ts in zip(self._offsets, (date, date + age)):
            offsets[:] = min(offsets[0], ts - local), max(offsets[1], ts - local)
            ranks.append((max(offsets[1] - offsets[0], CLOCK_SPREAD_S), abs(ts - wall)))
        self.stored = (age > 0 or self.stored) and ranks[1] <= ranks[0]

        older = self._redirect_offset is not None and date - local < self._redirect_offset - OLD_COPY_S
        self._misled = older and not self.stored
        vague = headers.get("Server") == "AmazonS3" and not _is_s3_date_right(status, headers)
        self.doubtful = (self.stored or older or vague) and not self._is_last_way()
        if self.doubtful and self.way == self.PAGE:
            self._usable = True
        if self.stored:
            earliest, latest = STORED_DATE_RANGE_S
            return (date + age + earliest, latest - earliest), "HTTP Date + Age headers"

        if vague:
            return (date - 1.0, 3.0), "HTTP Date header"

        self._late = self._late or _is_date_late(headers)
        if self._late:
            # An expiry time may agree with the Date header by chance, but not in all responses
            times = _parse_expiry_times(headers, date)
            if self._expiry_fields is not None:
                times = {field: ts for field, ts in times.items() if field in self._expiry_fields}
            self._expiry_fields = set(times)
            if times:
                self.expiry_field = min(times)
                return (times[self.expiry_field], 1.0), "Page expiry time"
            self.lagging = True
        return (date, 1.0), "HTTP Date header"

    def close(self):
        self.answers = 0
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None


class _Measurement:
    """Range of server time minus local time that is left after the readings taken so far."""

    def __init__(self, hint=None):
        self.hint = hint  # (rollover offset, round trip) of the previous sync
        self.deadline = math.inf
        self.samples = 0
        self.low = self.high = self.proven = self.rtt = None
        self.behind = self.ahead = None  # Readings that put the server's clock furthest back / forward
        self.disagree = False
        self._checks = [] if hint else list(AGREE_CHECKS_S)
        self._stamp = self._stamp_since = None
        self._changed = None  # Local time of the last change of the timestamp
        self._steady = False  # It changed twice within a second, so it does not wait for requests
        self._blur = 0.0  # Width that remains even at the rollover
        self._jumps = 0

    def _is_located(self):
        return (
            self.samples >= 2
            and self._changed is not None
            and self.high - self.low <= self._blur + self.rtt + SYNC_PRECISION_S
        )

    def is_complete(self):
        # A timestamp that is known to be steady does not need the last check
        return self._is_located() and len(self._checks) <= self._steady

    def rollover(self):
        """Offset of the clock whose full seconds coincide with the changes of the timestamp."""
        return (self.low + self.high - self._blur) / 2.0

    def next_wait(self):
        """Seconds to wait so that the next request meets the predicted second rollover of the server."""
        if self.hint and self.samples < 2:
            # Straddle the known rollover with two probes
            aim, rtt = self.hint
            aim += -HINT_MARGIN_S if self.samples else HINT_MARGIN_S
        elif self.samples:
            aim, rtt = self.rollover(), self.rtt
            if self._is_located():
                aim += self._checks[0]
        else:
            return 0.0
        return 1.0 - (time.perf_counter() + aim + rtt / 2.0) % 1.0

    def add(self, ts, resolution, t0, t1):
        """Take a reading into account; False if the timestamp stands still, as in a cached response."""
        located = self._is_located()
        if ts != self._stamp:
            if self._stamp is not None:
                self._steady = self._steady or (self._changed is not None and t1 - self._changed < 1.0)
                self._changed = t0
            self._stamp, self._stamp_since = ts, t1
        elif t0 - self._stamp_since > min(resolution, 1.0) + FROZEN_MARGIN_S:
            return False

        self.samples += 1
        # The server read its clock somewhere in [t0, t1] and truncated it to the resolution
        low, high, rtt = ts - t1, ts + resolution - t0, t1 - t0
        self._blur = max(0.0, resolution - 1.0)
        self.rtt = rtt if self.rtt is None else min(self.rtt, rtt)
        if self.low is None:
            self.deadline = time.perf_counter() + SYNC_BUDGET_S
            self.low, self.high, self.proven = low, high, low
            self.behind = self.ahead = (low, high)
            return True
        self.behind = min(self.behind, (low, high), key=lambda r: r[1])
        self.ahead = max(self.ahead, (low, high), key=lambda r: r[0])
        self.proven = max(self.proven, low)
        both_low, both_high = max(self.low, low), min(self.high, high)
        if both_low <= both_high:
            self.low, self.high = both_low, both_high
        elif both_low - both_high < SYNC_PRECISION_S:
            self.low, self.high = both_high, both_low  # Rollover jitter of a few ms on the server side
        else:
            # The clock was set just now, or servers with different clocks answer by turns
            self.low, self.high = low, high
            self._jumps += 1
            self.disagree = located or self._jumps > 1
        if located:
            self._checks.pop(0)
        return True


def _normalize_url(raw: str):
    """Return a validated http(s) URL without fragment, or None."""
    raw = (raw or "").strip() or DEFAULT_SERVER_URL
    if "://" not in raw:
        raw = "https://" + raw
    try:
        parts = urllib.parse.urlsplit(raw)
        parts.port  # Raises ValueError when out of range
        if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
            return None
    except ValueError:
        return None
    if any(ch.isspace() for ch in raw):
        return None
    return urllib.parse.urlunsplit(parts._replace(fragment=""))


class ServerClockApi:
    # The design: every size of the window keeps these proportions
    BASE_WIDTH = 560
    COMPACT_HEIGHT = 224
    LOG_EXTRA_HEIGHT = 90
    EXPANDED_HEIGHT = COMPACT_HEIGHT + LOG_EXTRA_HEIGHT
    # The screen the design was made for. On any other the window takes up the same share of the screen
    BASE_SCREEN = (2560, 1440)
    MIN_SCALE = 0.75  # In logical pixels: smaller text is hard to read. A 1920x1080 screen gives exactly this
    SCREEN_CHECK_MS = 1000
    DRAG_INTERVAL_MS = 10
    CORNERS = {"nw": (-1, -1), "ne": (1, -1), "sw": (-1, 1), "se": (1, 1)}

    def __init__(self):
        self._window = None
        self._log_open = False
        self._log_height = self.LOG_EXTRA_HEIGHT  # At scale 1
        self._zoom = 1.0  # Size chosen by dragging a corner, relative to the automatic one
        self._fitted = None  # The screen the window was last fitted to
        self._screen_timer = None
        self._drag_timer = None  # Set while a corner is being dragged
        self._wf = None  # Cached (System, WinForms, SD)
        self._ssl_ctx = None
        self._sync_lock = threading.Lock()
        self._sync_cancel = threading.Event()
        self._sync_hints = {}  # URL -> (probe, rollover offset, round trip) of the last full sync
        self._sync_history = {}  # (URL, label) -> [(measured at, low, high), ...] of recent full syncs

    def _get_ssl_context(self):
        if self._ssl_ctx is None:
            self._ssl_ctx = ssl.create_default_context()
        return self._ssl_ctx

    def _ensure_winforms(self):
        if self._wf is not None:
            return self._wf
        import clr
        clr.AddReference("System.Windows.Forms")
        clr.AddReference("System.Drawing")
        import System
        import System.Windows.Forms as WinForms
        import System.Drawing as SD
        self._wf = (System, WinForms, SD)
        return self._wf

    def _post_ui(self, fn):
        """Schedule UI work asynchronously on the WinForms UI thread to prevent GIL/Invoke deadlocks."""
        if self._window is None:
            return
        form = getattr(self._window, "native", None)
        if form is None:
            return
        try:
            System, _, _ = self._ensure_winforms()
            if getattr(form, "IsDisposed", False) or not getattr(form, "IsHandleCreated", True):
                return
            if form.InvokeRequired:
                form.BeginInvoke(System.Action(fn))
            else:
                fn()
        except Exception:
            pass

    def _dpi_scale(self, form) -> float:
        try:
            if _user32 is not None and hasattr(_user32, "GetDpiForWindow"):
                hwnd = form.Handle.ToInt64()
                dpi = _user32.GetDpiForWindow(ctypes.c_void_p(hwnd))
                if dpi:
                    return dpi / 96.0
        except Exception:
            pass
        return 1.0

    def _native_form(self):
        """The WinForms window while it is neither minimized nor maximized, else None."""
        form = getattr(self._window, "native", None)
        if form is None or getattr(form, "IsDisposed", False):
            return None
        _, WinForms, _ = self._ensure_winforms()
        return form if form.WindowState == WinForms.FormWindowState.Normal else None

    def _screen_info(self, form):
        """(whole screen, work area) of the monitor the window is on, each as (left, top, width, height)."""
        _, WinForms, _ = self._ensure_winforms()
        screen = WinForms.Screen.FromControl(form)
        return tuple((r.Left, r.Top, r.Width, r.Height) for r in (screen.Bounds, screen.WorkingArea))

    @classmethod
    def _width_limits(cls, area, dpi_scale: float):
        """Smallest and largest window width. At the largest, the log still fits on the screen."""
        widest = min(area[2], int(area[3] * cls.BASE_WIDTH / cls.EXPANDED_HEIGHT))
        return min(int(round(cls.BASE_WIDTH * cls.MIN_SCALE * dpi_scale)), widest), widest

    @classmethod
    def _auto_width(cls, bounds) -> float:
        """The width that takes up the same share of this screen as the design does of BASE_SCREEN."""
        return cls.BASE_WIDTH * min(bounds[2] / cls.BASE_SCREEN[0], bounds[3] / cls.BASE_SCREEN[1])

    @classmethod
    def _fit_width(cls, bounds, area, dpi_scale: float, zoom: float) -> int:
        narrowest, widest = cls._width_limits(area, dpi_scale)
        return max(narrowest, min(widest, int(round(cls._auto_width(bounds) * zoom))))

    def _height_for(self, width: int, area_height: int) -> int:
        scale = width / self.BASE_WIDTH
        if not self._log_open:
            return int(round(self.COMPACT_HEIGHT * scale))
        return min(int(round((self.COMPACT_HEIGHT + self._log_height) * scale)), area_height)

    def _fit_window(self, form) -> None:
        """Give the window its size for the screen it is on, inside the work area, and lock that size.

        Only the bottom edge can then still be dragged, to make an open log taller.
        """
        _, _, SD = self._ensure_winforms()
        bounds, area = self._screen_info(form)
        dpi_scale = self._dpi_scale(form)
        width = self._fit_width(bounds, area, dpi_scale, self._zoom)
        height = self._height_for(width, area[3])
        left = max(area[0], min(form.Left, area[0] + area[2] - width))
        top = max(area[1], min(form.Top, area[1] + area[3] - height))
        form.MinimumSize = form.MaximumSize = SD.Size.Empty
        form.SetBounds(left, top, width, height)
        if self._log_open:
            form.MinimumSize = SD.Size(width, int(round(self.EXPANDED_HEIGHT * width / self.BASE_WIDTH)))
            form.MaximumSize = SD.Size(width, area[3])
        else:
            form.MinimumSize = form.MaximumSize = SD.Size(width, height)
        self._fitted = (bounds, area, dpi_scale)

    def _keep_log_height(self, form) -> None:
        """Remember the height the user gave the log."""
        if self._log_open:
            height = form.Height * self.BASE_WIDTH / form.Width - self.COMPACT_HEIGHT
            self._log_height = max(self.LOG_EXTRA_HEIGHT, height)

    def _on_resize_end(self, sender, args):
        """The user has finished moving the window or dragging its bottom edge."""
        try:
            form = self._native_form()
            if form is None:
                return
            if self._fitted == (*self._screen_info(form), self._dpi_scale(form)):
                self._keep_log_height(form)
            self._fit_window(form)
        except Exception:
            pass

    def _on_screen_check(self, sender, args):
        """Adapt to a changed resolution, scaling or taskbar, and to a move to another monitor by keyboard."""
        try:
            form = self._native_form()
            if form is None or self._drag_timer is not None or _button_down():
                return
            if self._fitted != (*self._screen_info(form), self._dpi_scale(form)):
                self._fit_window(form)
        except Exception:
            pass

    def _start_timer(self, interval_ms: int, on_tick):
        System, WinForms, _ = self._ensure_winforms()
        timer = WinForms.Timer()
        timer.Interval = interval_ms
        timer.Tick += System.EventHandler(on_tick)
        timer.Start()
        return timer

    def _apply_window_setup(self):
        """Apply rounded Windows 11 corners and border color, pin top-left and fit the size to the screen."""
        def _setup():
            form = getattr(self._window, "native", None)
            if form is None:
                return
            try:
                hwnd = form.Handle.ToInt64()
                _set_dwm_attr(hwnd, DWMWA_WINDOW_CORNER_PREFERENCE, DWMWCP_ROUND)
                _set_dwm_attr(hwnd, DWMWA_BORDER_COLOR, _rgb_to_colorref(198, 192, 180))
                System, WinForms, SD = self._ensure_winforms()
                form.MaximizeBox = False
                area = WinForms.Screen.PrimaryScreen.WorkingArea
                form.Location = SD.Point(area.Left, area.Top)
                self._fit_window(form)
                if self._screen_timer is None:
                    form.ResizeEnd += System.EventHandler(self._on_resize_end)
                    self._screen_timer = self._start_timer(self.SCREEN_CHECK_MS, self._on_screen_check)
            except Exception:
                pass
        self._post_ui(_setup)

    def start_drag(self):
        def _drag():
            if not _button_down():
                return
            form = getattr(self._window, "native", None)
            if form is None:
                return
            hwnd = form.Handle.ToInt64()
            lparam = _cursor_lparam()
            _user32.ReleaseCapture()
            _user32.PostMessageW(ctypes.c_void_p(hwnd), WM_NCLBUTTONDOWN, HTCAPTION, lparam)
        self._post_ui(_drag)
        return True

    def start_resize(self, direction: str):
        """Follow the mouse from a corner (whole window, in proportion) or the bottom edge (height of the log)."""
        direction = (direction or "").lower()
        if direction in self.CORNERS:
            self._post_ui(lambda: self._drag_corner(*self.CORNERS[direction]))
            return True
        if not self._log_open or direction != "s":
            return False

        def _resize():
            if not self._log_open or not _button_down():
                return
            form = getattr(self._window, "native", None)
            if form is None:
                return
            hwnd = form.Handle.ToInt64()
            lparam = _cursor_lparam()
            _user32.ReleaseCapture()
            _user32.PostMessageW(ctypes.c_void_p(hwnd), WM_NCLBUTTONDOWN, HTBOTTOM, lparam)
        self._post_ui(_resize)
        return True

    def _drag_corner(self, side_x: int, side_y: int) -> None:
        """Resize in proportion until the button is released; the opposite corner stays where it is.

        Windows' own resizing cannot keep the proportions without hooking into the window's messages.
        """
        form, start = self._native_form(), _cursor_pos()
        if form is None or start is None or self._drag_timer is not None or not _button_down():
            return
        _, _, SD = self._ensure_winforms()
        bounds, area = self._screen_info(form)
        self._keep_log_height(form)
        left, top, width, height = form.Left, form.Top, form.Width, form.Height
        right, bottom = left + width, top + height
        room_x = area[0] + area[2] - left if side_x > 0 else right - area[0]
        room_y = area[1] + area[3] - top if side_y > 0 else bottom - area[1]
        narrowest, widest = self._width_limits(area, self._dpi_scale(form))
        widest = max(narrowest, min(widest, room_x, int(room_y * width / height)))
        form.MinimumSize = form.MaximumSize = SD.Size.Empty

        def _follow(sender, args):
            try:
                if _button_down():
                    x, y = _cursor_pos() or start
                    # The point on the window's diagonal nearest to the cursor
                    along = (x - start[0]) * side_x * width + (y - start[1]) * side_y * height
                    new_w = int(round(width + along * width / (width * width + height * height)))
                    new_w = max(narrowest, min(widest, new_w))
                    new_h = self._height_for(new_w, area[3])
                    form.SetBounds(left if side_x > 0 else right - new_w, top if side_y > 0 else bottom - new_h, new_w, new_h)
                    return
                if form.Width != width:
                    self._zoom = form.Width / self._auto_width(bounds)
                self._stop_drag()
                self._fit_window(form)
            except Exception:
                self._stop_drag()

        self._drag_timer = self._start_timer(self.DRAG_INTERVAL_MS, _follow)

    def _stop_drag(self) -> None:
        timer, self._drag_timer = self._drag_timer, None
        if timer is not None:
            timer.Stop()
            timer.Dispose()

    def minimize_window(self):
        if self._window is not None:
            try:
                self._window.minimize()
            except Exception:
                pass
        return True

    def close_window(self):
        if self._window is not None:
            try:
                self._window.destroy()
            except Exception:
                pass
        return True

    def reset_position(self):
        """Reset window position to top-left of the primary screen working area."""
        def _reset_pos():
            form = getattr(self._window, "native", None)
            if form is None:
                return
            _, WinForms, SD = self._ensure_winforms()
            if form.WindowState != WinForms.FormWindowState.Normal:
                form.WindowState = WinForms.FormWindowState.Normal
            area = WinForms.Screen.PrimaryScreen.WorkingArea
            form.Location = SD.Point(area.Left, area.Top)
            self._fit_window(form)
        self._post_ui(_reset_pos)
        return True

    def reset_size(self, is_log_open: bool = False):
        """Back to the automatic size for this screen and the default height of the log."""
        self._log_open = bool(is_log_open)
        self._log_height = self.LOG_EXTRA_HEIGHT
        self._zoom = 1.0

        def _reset_sz():
            form = getattr(self._window, "native", None)
            if form is None:
                return
            _, WinForms, _ = self._ensure_winforms()
            if form.WindowState != WinForms.FormWindowState.Normal:
                form.WindowState = WinForms.FormWindowState.Normal
            self._fit_window(form)
        self._post_ui(_reset_sz)
        return True

    def set_log_open(self, is_open: bool):
        prev = self._log_open
        self._log_open = bool(is_open)
        if prev == self._log_open:
            return True

        def _adjust():
            form = self._native_form()
            if form is None:
                self._fitted = None  # Minimized: the screen check fits it once it is back
            else:
                self._fit_window(form)
        self._post_ui(_adjust)
        return True

    def _cancel_sync(self):
        """Stop the running measurement (superseded by a newer one, or the window is closing)."""
        self._sync_cancel.set()

    def _settle_range(self, clock, low, high, proven, lagging):
        """Reconcile this measurement with recent ones of the same clock.

        Servers like IIS/http.sys refresh their Date header slightly slower than once a second, so the
        visible rollover drifts anywhere from 0 to 1 s late. Every measurement then still proves
        low <= offset <= high + 1, and combining several narrows that down as the lag sweeps by.
        Masked server names are caught by the rollover moving between syncs. A single jump may just as
        well be a corrected server clock: both are covered until the next syncs show which one it was.
        """
        def spread(entries):  # Positive when the entries contradict each other
            return max(h[1] for h in entries) - min(h[2] for h in entries)

        now = time.perf_counter()
        history = [h for h in self._sync_history.get(clock, []) if now - h[0] < LAG_HISTORY_S]
        history.append((now, proven, high))
        jumps = sum(spread(pair) > LAG_SHIFT_S for pair in zip(history, history[1:]))
        recent = history[-STEP_SYNCS:]
        if spread(history) >= LATE_DATE_S:
            history = history[-1:]  # Further than any lag: the clock was set
        elif not lagging and jumps == 1 and len(recent) == STEP_SYNCS and spread(recent) <= SYNC_PRECISION_S:
            history = recent
        self._sync_history = {clock: history}

        lowest = max(h[1] for h in history)
        highest = min(h[2] for h in history)
        if (lagging or lowest - highest > LAG_SHIFT_S) and lowest < highest + LATE_DATE_S:
            if not lagging and jumps == 1:
                return min(low, lowest), highest + LATE_DATE_S
            return lowest, highest + LATE_DATE_S
        return low, high

    def sync_server(self, url: str, quick: bool = False):
        """Measure server time minus local time.

        A Date header only has whole seconds, so one reading is up to 0.5 s off. Each reading still
        bounds the true offset; timing the next request to land where the server's second should
        roll over halves that range until only the network round trip is left. A few more probes around
        the rollover then make sure that it is real: a cached timestamp never advances, and servers
        sharing one address may disagree. When the answers turn out to come from a cache, or from another
        clock than before, the server is asked differently and the measurement starts over.
        quick=True returns after the first reading so the display can update at once.
        """
        target = _normalize_url(url)
        if target is None:
            return {"ok": False, "error": "Invalid URL format"}

        with self._sync_lock:
            self._cancel_sync()
            cancel = self._sync_cancel = threading.Event()
            probe, *hint = (None if quick else self._sync_hints.pop(target, None)) or (None,)
            if probe is None:
                method = "GET" if JSON_API_URL.search(target) else "HEAD"
                probe = _TimeProbe(target, self._get_ssl_context(), method)

        probe.begin()
        found = _Measurement(hint)
        clock = label = error = None
        standing = set()  # Timestamps that did not advance
        failures = 0
        latest = time.perf_counter() + SYNC_LIMIT_S
        try:
            for _ in range(MAX_TRIES):
                if found.samples >= MAX_PROBES or found.disagree or cancel.is_set():
                    break
                try:
                    probe.connect()
                    if found.samples and (
                        quick or found.is_complete() or time.perf_counter() > min(found.deadline, latest)
                    ):
                        break
                    if cancel.wait(found.next_wait()):
                        break
                    reading = probe.sample()
                except Exception as exc:
                    reused = probe.answers > 0 and not isinstance(exc, TimeoutError)
                    probe.close()
                    if reused:
                        probe.keep_alive = False  # The server closed or garbled the connection after an answer
                        continue
                    failures += 1
                    if not found.samples and probe.leave_query():
                        continue
                    if not standing:
                        error = _describe_exception(exc)
                    if failures >= 3 or (not found.samples and _is_fatal_network_error(exc)):
                        break
                    if failures == 2 and not found.samples:
                        probe.use_get()
                    continue

                if reading is None:
                    if not standing:
                        error = probe.error
                    if probe.use_get() or (not found.samples and probe.leave_query()):
                        continue
                    break

                *reading, label = reading
                if clock != (label, probe.expiry_field):
                    if clock is not None:
                        found = _Measurement()
                    clock = label, probe.expiry_field
                if reading[0] in standing or not found.add(*reading):
                    standing.add(reading[0])
                    error = "Server time is not advancing (cached response)"
                    if label.startswith("JSON") and probe.has_date:
                        probe.date_only = True  # Some other time; use the Date header
                    elif not probe.next_way():
                        found.samples = 0
                        break
                elif probe.doubtful and not (quick and probe.stored):
                    probe.next_way()
                else:
                    continue
                found, clock = _Measurement(), None
        finally:
            probe.close()

        if cancel.is_set():
            return {"ok": False, "error": "Cancelled"}
        if not found.samples:
            return {"ok": False, "error": error or "Unable to connect to server"}

        low, high = found.low, found.high
        if probe.lagging and found.proven < found.behind[1] + LATE_DATE_S:
            # Servers with the same clock contradict each other, too, when each is late by a time of its own
            high, found.disagree = found.behind[1], False
        if found.disagree:
            # The clocks of the servers that disagreed lie within the span of these two readings
            low, high = found.behind[0], found.ahead[1]
            label += " (server clocks disagree)"
        elif not quick:
            self._sync_hints = {target: (probe, found.rollover(), found.rtt)}
            low, high = self._settle_range((target, label), low, high, found.proven, probe.lagging)
        if probe.lagging and (quick or found.disagree):
            high += LATE_DATE_S
        middle, half = (low + high) / 2.0, (high - low) / 2.0
        # Measured on the monotonic clock; expressed against the wall clock the page uses
        offset = middle + time.perf_counter() - time.time()
        return {
            "ok": True,
            "offsetMs": round(offset * 1000.0),
            "uncertMs": max(1, math.ceil(half * 1000.0)),
            "method": label,
        }

    def dump_logs(self, payload=None):
        try:
            if isinstance(payload, str):
                data = json.loads(payload)
            elif isinstance(payload, dict):
                data = payload
            else:
                data = {}
            if not isinstance(data, dict):
                data = {}
            entries = data.get("entries") if isinstance(data.get("entries"), list) else []

            now_dt = datetime.datetime.now()
            stem = f"Server_clock_log_{now_dt.strftime('%Y%m%d_%H%M%S')}"

            lines = [
                "Server Clock — Sync Log Dump",
                f"Exported : {now_dt.strftime('%Y-%m-%d %H:%M:%S')}",
                f"Records  : {len(entries)}",
                "-" * 84,
                f"{'Timestamp':<19} | {'Offset':<10} | {'Uncertainty':<11} | {'Change':<10} | Method / Status",
                "-" * 84,
            ]
            if entries:
                for item in entries:
                    if not isinstance(item, dict):
                        continue
                    ts = str(item.get("timestamp") or item.get("time") or "")
                    off = str(item.get("offset") or "")
                    unc = str(item.get("uncert") or "")
                    chg = str(item.get("change") or "")
                    mth = str(item.get("method") or "")
                    lines.append(f"{ts:<19} | {off:<10} | {unc:<11} | {chg:<10} | {mth}")
            else:
                lines.append("(No sync log entries recorded yet)")
            content = "\n".join(lines) + "\n"

            base_dir = os.path.dirname(
                os.path.abspath(sys.executable if getattr(sys, "frozen", False) else __file__)
            )
            candidate_dirs = [base_dir]
            home_dir = os.path.expanduser("~")
            for sub in ("Desktop", "Downloads"):
                cand = os.path.join(home_dir, sub)
                if cand not in candidate_dirs and os.path.isdir(cand):
                    candidate_dirs.append(cand)
            tmp_dir = tempfile.gettempdir()
            if tmp_dir not in candidate_dirs:
                candidate_dirs.append(tmp_dir)

            last_exc = None
            for target_dir in candidate_dirs:
                try:
                    filename = f"{stem}.txt"
                    full_path = os.path.join(target_dir, filename)
                    suffix = 2
                    while os.path.exists(full_path):
                        filename = f"{stem}_{suffix}.txt"
                        full_path = os.path.join(target_dir, filename)
                        suffix += 1
                    with open(full_path, "w", encoding="utf-8-sig") as f:
                        f.write(content)
                    return {
                        "ok": True,
                        "filename": filename,
                        "path": full_path,
                        "count": len(entries),
                    }
                except Exception as exc:
                    last_exc = exc
                    continue

            err_msg = f"{type(last_exc).__name__}: {last_exc}" if last_exc else "Unable to write log file"
            return {"ok": False, "error": err_msg}
        except Exception as exc:
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def _resolve_icon_path():
    candidates = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(os.path.join(meipass, "icon.ico"))
    base_dir = os.path.dirname(
        os.path.abspath(sys.executable if getattr(sys, "frozen", False) else __file__)
    )
    candidates.append(os.path.join(base_dir, "icon.ico"))
    for path in candidates:
        if os.path.isfile(path):
            return path
    return None


def main():
    if hasattr(ctypes, "WinDLL"):
        try:
            shell32 = ctypes.WinDLL("shell32", use_last_error=True)
            shell32.SetCurrentProcessExplicitAppUserModelID.argtypes = [ctypes.c_wchar_p]
            shell32.SetCurrentProcessExplicitAppUserModelID.restype = ctypes.c_long
            shell32.SetCurrentProcessExplicitAppUserModelID("ServerClock.Compact")
        except Exception:
            pass

    icon_path = _resolve_icon_path()
    api = ServerClockApi()
    win = webview.create_window(
        title="Server Clock",
        html=HTML_APP,
        js_api=api,
        x=0,
        y=0,
        width=api.BASE_WIDTH,
        height=api.COMPACT_HEIGHT,
        min_size=(int(api.BASE_WIDTH * api.MIN_SCALE), int(api.COMPACT_HEIGHT * api.MIN_SCALE)),
        resizable=True,
        frameless=True,
        easy_drag=False,
        background_color="#EFECE6",
    )
    api._window = win
    win.events.shown += api._apply_window_setup
    win.events.closing += api._cancel_sync
    webview.start(gui="edgechromium", icon=icon_path)


if __name__ == "__main__":
    main()
