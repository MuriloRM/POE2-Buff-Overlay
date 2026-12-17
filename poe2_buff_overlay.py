#!/usr/bin/env python3
"""
POE2 Buff Overlay.

Watches a screen rectangle you pick once, finds saved buff icons inside it,
and shows them in a small always-on-top window you can drag.

buffs/static    — timeless icons. The overlay draws the saved PNG.
buffs/dynamic   — one live line under the icon (a countdown or a charge).
buffs/dynamic2  — both lines (a charge and a countdown). The live crop is taller.

The first launch asks for two clicks (top-left, then bottom-right of the buff
bar, below the numbers). That rectangle is stored in settings.txt with the
other options. Pick the buff bar again from the Window tab.

Requirements:
    pip install mss opencv-python pillow numpy
"""

import ctypes
import json
import os
import signal
import sys
import threading
import time
import urllib.error
import urllib.request
from ctypes import wintypes

import cv2
import mss
import numpy as np
import tkinter as tk
from tkinter import ttk
from PIL import Image, ImageDraw, ImageTk

# ==================== CONFIG ====================
MATCH_THRESHOLD = 0.82
EXTRA_HEIGHT_BELOW = 28   # dynamic: one line, a timer or a charge
EXTRA_HEIGHT_BOTH = 56    # dynamic2: charge and timer stacked
HOLD_FRAMES = 2
APPEAR_HITS = 2
UPDATE_MS = 200
ICON_PADDING = 2
OVERLAP_THRESH = 0.5
MIN_REGION_PX = 40
TRANSPARENT_COLOR = "#ff00ff"
ALPHA_MIN = 0.25
UPDATE_MS_MIN = 50
UPDATE_MS_MAX = 400
UPDATE_MS_STEP = 50
SCALE_MIN = 20
SCALE_MAX = 400
SCALE_STEP = 10
GAP_MIN = 0
GAP_MAX = 30
APP_VERSION = "0.1.2"
GITHUB_REPO = "MuriloRM/POE2-Buff-Overlay"
IDLE_LIMITS = {
    "idle_after_s": (1, 600),
    "idle_add_s": (0, 120),
    "idle_long_after_s": (1, 3600),
    "idle_long_s": (1, 600),
}
# =================================================

def app_dir():
    """Files sit beside the exe when frozen, and beside the script otherwise."""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


ROOT = app_dir()
REGION_PATH = os.path.join(ROOT, "region.txt")
SETTINGS_PATH = os.path.join(ROOT, "settings.txt")
DEFAULT_SETTINGS = {
    "x": 200,
    "y": 400,
    "alpha": 1.0,
    "locked": 0,
    "click_through": 0,
    "show_template": 0,
    "update_ms": UPDATE_MS,
    "scale": 100,
    "buff_gap": ICON_PADDING,
    "close_to_tray": 0,
    "minimize_to_tray": 0,
    "idle_after_s": 30,
    "idle_add_s": 3,
    "idle_long_after_s": 180,
    "idle_long_s": 20,
    "region_left": 0,
    "region_top": 0,
    "region_width": 0,
    "region_height": 0,
}
STATIC_DIR = os.path.join(ROOT, "buffs", "static")
DYNAMIC_DIR = os.path.join(ROOT, "buffs", "dynamic")
DYNAMIC2_DIR = os.path.join(ROOT, "buffs", "dynamic2")
HEIGHTS_PATH = os.path.join(ROOT, "buffs", "heights.json")
EXTRA_BY_KIND = {
    "dynamic": EXTRA_HEIGHT_BELOW,
    "dynamic2": EXTRA_HEIGHT_BOTH,
}

user32 = ctypes.windll.user32
user32.GetAsyncKeyState.restype = ctypes.c_short
user32.GetParent.argtypes = [wintypes.HWND]
user32.GetParent.restype = wintypes.HWND
user32.SetWindowPos.argtypes = [
    wintypes.HWND,
    wintypes.HWND,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_uint,
]
user32.SetWindowPos.restype = wintypes.BOOL
VK_LBUTTON = 0x01
SM_CXSCREEN = 0
GWL_EXSTYLE = -20
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020


class POINT(ctypes.Structure):
    _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]


def cursor_pos():
    pt = POINT()
    user32.GetCursorPos(ctypes.byref(pt))
    return int(pt.x), int(pt.y)


def left_button_down():
    return bool(user32.GetAsyncKeyState(VK_LBUTTON) & 0x8000)


def valid_region(region):
    if not region:
        return None
    try:
        cleaned = {
            "left": int(region["left"]),
            "top": int(region["top"]),
            "width": int(region["width"]),
            "height": int(region["height"]),
        }
    except (KeyError, TypeError, ValueError):
        return None
    if cleaned["width"] < MIN_REGION_PX or cleaned["height"] < MIN_REGION_PX:
        return None
    return cleaned


def region_from_settings(settings):
    return valid_region(
        {
            "left": settings.get("region_left", 0),
            "top": settings.get("region_top", 0),
            "width": settings.get("region_width", 0),
            "height": settings.get("region_height", 0),
        }
    )


def store_region(settings, region):
    settings["region_left"] = int(region["left"])
    settings["region_top"] = int(region["top"])
    settings["region_width"] = int(region["width"])
    settings["region_height"] = int(region["height"])


def read_legacy_region():
    """One-time read of the old region.txt, used only if settings lack an area."""
    if not os.path.isfile(REGION_PATH):
        return None
    try:
        with open(REGION_PATH, "r", encoding="utf-8") as handle:
            lines = [line.strip() for line in handle.readlines() if line.strip()]
        if len(lines) != 4:
            return None
        left, top, width, height = (int(value) for value in lines)
    except (OSError, ValueError):
        return None
    return valid_region({"left": left, "top": top, "width": width, "height": height})


def _box_from_points(p1, p2):
    x1, y1 = p1
    x2, y2 = p2
    left = min(x1, x2)
    top = min(y1, y2)
    width = abs(x2 - x1)
    height = abs(y2 - y1)
    return {"left": left, "top": top, "width": width, "height": height}


def calibrate_region():
    """Two screen clicks define the buff bar. Clicks on the prompt itself are ignored."""
    root = tk.Tk()
    root.title("Pick buff bar")
    root.overrideredirect(True)
    root.attributes("-topmost", True)
    root.configure(bg="#1a1a1a")

    screen_w = user32.GetSystemMetrics(SM_CXSCREEN) or 1920
    win_w, win_h = 460, 120
    root.geometry(f"{win_w}x{win_h}+{max(0, screen_w - win_w - 40)}+40")

    label = tk.Label(
        root,
        text="Click the top-left corner of the buff bar.",
        fg="white",
        bg="#1a1a1a",
        font=("Segoe UI", 12),
        wraplength=440,
        justify="left",
    )
    label.pack(fill="both", expand=True, padx=12, pady=12)

    state = {"phase": "wait_release", "points": [], "region": None}

    def inside_prompt(x, y):
        root.update_idletasks()
        px = root.winfo_rootx()
        py = root.winfo_rooty()
        pw = root.winfo_width()
        ph = root.winfo_height()
        return px <= x < px + pw and py <= y < py + ph

    def finish(region):
        state["region"] = region
        print(
            f"Saved region: left={region['left']} top={region['top']} "
            f"width={region['width']} height={region['height']}"
        )
        root.destroy()

    def poll():
        if not root.winfo_exists():
            return
        down = left_button_down()
        if state["phase"] == "wait_release":
            if not down:
                state["phase"] = "wait_click"
            root.after(30, poll)
            return

        if down:
            x, y = cursor_pos()
            state["phase"] = "wait_release"
            if inside_prompt(x, y):
                root.after(30, poll)
                return
            state["points"].append((x, y))
            if len(state["points"]) == 1:
                label.config(
                    text="Click the bottom-right, below the lowest number. Include both lines when a buff shows a charge and a timer."
                )
            else:
                region = _box_from_points(state["points"][0], state["points"][1])
                if region["width"] < MIN_REGION_PX or region["height"] < MIN_REGION_PX:
                    state["points"].clear()
                    label.config(
                        text="That box is too small. Click the top-left corner of the buff bar."
                    )
                else:
                    finish(region)
                    return
        root.after(30, poll)

    root.after(30, poll)
    root.mainloop()
    region = state["region"]
    if region is None:
        raise SystemExit("Region was not saved.")
    return region


def load_settings():
    settings = dict(DEFAULT_SETTINGS)
    if not os.path.isfile(SETTINGS_PATH):
        return settings
    try:
        with open(SETTINGS_PATH, "r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                key = key.strip()
                if key not in settings:
                    continue
                if key == "alpha":
                    settings[key] = float(value.strip())
                else:
                    settings[key] = int(float(value.strip()))
    except (OSError, ValueError):
        return dict(DEFAULT_SETTINGS)
    settings["alpha"] = min(1.0, max(ALPHA_MIN, settings["alpha"]))
    snapped = UPDATE_MS_MIN + UPDATE_MS_STEP * round(
        (settings["update_ms"] - UPDATE_MS_MIN) / UPDATE_MS_STEP
    )
    settings["update_ms"] = min(UPDATE_MS_MAX, max(UPDATE_MS_MIN, snapped))
    settings["locked"] = 1 if settings["locked"] else 0
    settings["click_through"] = 1 if settings["click_through"] else 0
    settings["show_template"] = 1 if settings["show_template"] else 0
    settings["close_to_tray"] = 1 if settings["close_to_tray"] else 0
    settings["minimize_to_tray"] = 1 if settings["minimize_to_tray"] else 0
    settings["scale"] = min(SCALE_MAX, max(SCALE_MIN, int(settings["scale"])))
    settings["buff_gap"] = min(GAP_MAX, max(GAP_MIN, int(settings["buff_gap"])))
    for key, (low, high) in IDLE_LIMITS.items():
        settings[key] = min(high, max(low, int(settings[key])))
    if settings["idle_long_after_s"] < settings["idle_after_s"]:
        settings["idle_long_after_s"] = settings["idle_after_s"]
    return settings


def save_settings(settings):
    lines = [
        f"x={int(settings['x'])}",
        f"y={int(settings['y'])}",
        f"alpha={float(settings['alpha']):.2f}",
        f"locked={int(settings['locked'])}",
        f"click_through={int(settings['click_through'])}",
        f"show_template={int(settings['show_template'])}",
        f"update_ms={int(settings['update_ms'])}",
        f"scale={int(settings['scale'])}",
        f"buff_gap={int(settings['buff_gap'])}",
        f"close_to_tray={int(settings['close_to_tray'])}",
        f"minimize_to_tray={int(settings['minimize_to_tray'])}",
        f"idle_after_s={int(settings['idle_after_s'])}",
        f"idle_add_s={int(settings['idle_add_s'])}",
        f"idle_long_after_s={int(settings['idle_long_after_s'])}",
        f"idle_long_s={int(settings['idle_long_s'])}",
        f"region_left={int(settings['region_left'])}",
        f"region_top={int(settings['region_top'])}",
        f"region_width={int(settings['region_width'])}",
        f"region_height={int(settings['region_height'])}",
    ]
    with open(SETTINGS_PATH, "w", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")


def _style_funcs():
    if ctypes.sizeof(ctypes.c_void_p) >= 8:
        getter = user32.GetWindowLongPtrW
        setter = user32.SetWindowLongPtrW
    else:
        getter = user32.GetWindowLongW
        setter = user32.SetWindowLongW
    getter.restype = ctypes.c_ssize_t
    getter.argtypes = [wintypes.HWND, ctypes.c_int]
    setter.restype = ctypes.c_ssize_t
    setter.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
    return getter, setter


def set_click_through(root, enabled):
    """Clicks hit the overlay when disabled, and the game when enabled."""
    hwnd = user32.GetParent(wintypes.HWND(root.winfo_id()))
    if not hwnd:
        hwnd = wintypes.HWND(root.winfo_id())
    getter, setter = _style_funcs()
    style = getter(hwnd, GWL_EXSTYLE)
    if enabled:
        style |= WS_EX_LAYERED | WS_EX_TRANSPARENT
    else:
        style &= ~WS_EX_TRANSPARENT
    setter(hwnd, GWL_EXSTYLE, style)
    user32.SetWindowPos(
        hwnd,
        wintypes.HWND(0),
        0,
        0,
        0,
        0,
        SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED,
    )


def parse_version(text):
    numbers = []
    for part in str(text).lstrip("vV").split("."):
        digits = ""
        for char in part:
            if char.isdigit():
                digits += char
            else:
                break
        if digits:
            numbers.append(int(digits))
    return tuple(numbers) or (0,)


def fetch_latest_release():
    url = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
    request = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "POE2-Buff-Overlay",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise


def release_exe_asset(release):
    assets = release.get("assets") or []
    exes = [asset for asset in assets if str(asset.get("name", "")).lower().endswith(".exe")]
    if not exes:
        return None
    for asset in exes:
        if "buff" in asset.get("name", "").lower():
            return asset
    return exes[0]


def write_png(path, bgr):
    ok, encoded = cv2.imencode(".png", bgr)
    if not ok:
        raise OSError(f"Could not encode {path}")
    encoded.tofile(path)


def idle_interval_ms(settings, quiet_s):
    """Normal refresh, then base plus a few seconds, then a long gap."""
    if quiet_s >= settings["idle_long_after_s"]:
        return int(settings["idle_long_s"] * 1000)
    if quiet_s >= settings["idle_after_s"]:
        return int(settings["update_ms"] + settings["idle_add_s"] * 1000)
    return int(settings["update_ms"])


def load_region(settings):
    region = region_from_settings(settings)
    if region is None:
        region = read_legacy_region()
    if region is None:
        print("Click the buff bar to set the detection area.")
        region = calibrate_region()
    store_region(settings, region)
    save_settings(settings)
    if os.path.isfile(REGION_PATH):
        os.remove(REGION_PATH)
    print(
        f"Detection area: left={region['left']} top={region['top']} "
        f"width={region['width']} height={region['height']}"
    )
    return region


def load_heights():
    if not os.path.isfile(HEIGHTS_PATH):
        return {}
    try:
        with open(HEIGHTS_PATH, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        if not isinstance(data, dict):
            return {}
        return {str(key): int(value) for key, value in data.items()}
    except (OSError, ValueError, json.JSONDecodeError):
        return {}


def save_heights(heights):
    os.makedirs(os.path.dirname(HEIGHTS_PATH), exist_ok=True)
    with open(HEIGHTS_PATH, "w", encoding="utf-8") as handle:
        json.dump(heights, handle, indent=2)
        handle.write("\n")


def imread_color(path):
    """cv2.imread breaks on this Windows profile path (non-ASCII)."""
    data = np.fromfile(path, dtype=np.uint8)
    if data.size == 0:
        return None
    return cv2.imdecode(data, cv2.IMREAD_COLOR)


def load_templates():
    heights = load_heights()
    templates = []
    folders = (
        ("static", STATIC_DIR, 0),
        ("dynamic", DYNAMIC_DIR, EXTRA_HEIGHT_BELOW),
        ("dynamic2", DYNAMIC2_DIR, EXTRA_HEIGHT_BOTH),
    )
    for folder_name, folder, default_extra in folders:
        if not os.path.isdir(folder):
            continue
        for name in sorted(os.listdir(folder)):
            if not name.lower().endswith(".png"):
                continue
            path = os.path.join(folder, name)
            image = imread_color(path)
            if image is None or image.size == 0:
                print(f"Skipped unreadable template: {path}")
                continue
            rel = f"{folder_name}/{name}"
            extra = max(0, int(heights.get(rel, default_extra)))
            templates.append(
                {
                    "key": rel,
                    "rel": rel,
                    "kind": "static" if extra == 0 else "live",
                    "extra": extra,
                    "name": name,
                    "bgr": image,
                }
            )
    return templates


def rects_overlap(a, b, thresh=OVERLAP_THRESH):
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    inter_w = max(0, min(ax + aw, bx + bw) - max(ax, bx))
    inter_h = max(0, min(ay + ah, by + bh) - max(ay, by))
    inter = inter_w * inter_h
    if inter == 0:
        return False
    smaller = min(aw * ah, bw * bh)
    return inter / float(smaller) > thresh


def best_peak(result, width, height, threshold):
    """One buff never appears twice, so each template keeps only its best peak."""
    _, max_val, _, max_loc = cv2.minMaxLoc(result)
    if max_val < threshold:
        return None
    x, y = max_loc
    return (float(max_val), int(x), int(y), int(width), int(height))


def match_templates(frame, templates):
    frame_h, frame_w = frame.shape[:2]
    candidates = []
    for template in templates:
        image = template["bgr"]
        th, tw = image.shape[:2]
        if th > frame_h or tw > frame_w:
            continue
        result = cv2.matchTemplate(frame, image, cv2.TM_CCOEFF_NORMED)
        peak = best_peak(result, tw, th, MATCH_THRESHOLD)
        if peak is None:
            continue
        score, x, y, w, h = peak
        candidates.append(
            {
                "key": template["key"],
                "kind": template["kind"],
                "name": template["name"],
                "bgr": image,
                "score": score,
                "x": x,
                "y": y,
                "w": w,
                "h": h,
                "extra": template["extra"],
            }
        )
    candidates.sort(key=lambda item: item["score"], reverse=True)
    kept = []
    for hit in candidates:
        rect = (hit["x"], hit["y"], hit["w"], hit["h"])
        if any(rects_overlap(rect, (other["x"], other["y"], other["w"], other["h"])) for other in kept):
            continue
        kept.append(hit)
    kept.sort(key=lambda item: item["x"])
    return kept


class IconOverlay:
    def __init__(self, region, templates):
        self.region = region
        self.templates = templates
        self.settings = load_settings()
        self.shown = []
        self.photo_images = []
        self._dragging = False
        self._template_drawn = False
        self._idle_since = time.monotonic()
        self._idle_vars = {}
        self._idle_spins = {}
        self.sct = mss.MSS()

        self.root = tk.Tk()
        self.root.title("POE2 Buff Overlay Icons")
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        self.root.attributes("-transparentcolor", TRANSPARENT_COLOR)
        self.root.configure(bg=TRANSPARENT_COLOR)

        self.canvas = tk.Canvas(
            self.root,
            bg=TRANSPARENT_COLOR,
            highlightthickness=0,
            bd=0,
        )
        self.canvas.pack(fill="both", expand=True)

        self.drag_x = 0
        self.drag_y = 0
        self.canvas.bind("<Button-1>", self.start_drag)
        self.canvas.bind("<B1-Motion>", self.do_drag)
        self.canvas.bind("<ButtonRelease-1>", self.end_drag)
        self.canvas.bind("<Double-Button-1>", lambda event: self._show_options())
        # Quit from the terminal with Ctrl+C. In-game keys stay free.
        # self.root.bind("<Escape>", lambda e: self.root.quit())
        # self.root.bind("q", lambda e: self.root.quit())
        # self.root.bind("Q", lambda e: self.root.quit())
        signal.signal(signal.SIGINT, lambda signum, frame: self.root.after(0, self._quit))

        self.root.geometry(f"+{self.settings['x']}+{self.settings['y']}")
        self.root.attributes("-alpha", self.settings["alpha"])
        self._build_options()
        self._start_tray()
        self.root.update_idletasks()
        self._apply_click_through()
        self.update_overlay()
        self.root.mainloop()

    def _quit(self):
        if getattr(self, "_quitting", False):
            return
        self._quitting = True
        tray = getattr(self, "tray", None)
        if tray is not None:
            try:
                tray.stop()
            except Exception:
                pass
        self.root.quit()
        try:
            self.root.destroy()
        except tk.TclError:
            pass

    def _show_options(self):
        if not getattr(self, "options", None):
            return
        self.options.deiconify()
        self.options.lift()

    def _on_options_close(self):
        if self.settings.get("close_to_tray"):
            self.options.withdraw()
        else:
            self._quit()

    def _start_tray(self):
        self.tray = None
        try:
            import pystray
        except ImportError:
            print("Install pystray to get a tray icon. The X button still follows the close option.")
            return
        image = Image.new("RGB", (64, 64), "#1a1a1a")
        draw = ImageDraw.Draw(image)
        draw.rectangle((8, 8, 55, 55), outline="white", width=4)
        menu = pystray.Menu(
            pystray.MenuItem(
                "Show",
                lambda icon, item: self.root.after(0, self._show_options),
                default=True,
            ),
            pystray.MenuItem("Quit", lambda icon, item: self.root.after(0, self._quit)),
        )
        self.tray = pystray.Icon("POE2 Buff Overlay", image, "POE2 Buff Overlay", menu)
        threading.Thread(target=self.tray.run, daemon=True).start()

    def _build_options(self):
        win = tk.Toplevel(self.root)
        win.title("POE2 Buff Overlay")
        win.protocol("WM_DELETE_WINDOW", self._on_options_close)
        win.attributes("-topmost", True)
        win.resizable(False, False)
        win.geometry("+40+40")
        notebook = ttk.Notebook(win)
        notebook.pack(fill="both", expand=True, padx=8, pady=8)

        display = self._options_page(notebook, "Display")
        timing = self._options_page(notebook, "Timing")
        window = self._options_page(notebook, "Window")
        buffs = self._options_page(notebook, "Buffs")
        update = self._options_page(notebook, "Update")

        tk.Label(display, text="Opacity").pack(anchor="w")
        opacity = tk.Scale(
            display,
            from_=int(ALPHA_MIN * 100),
            to=100,
            orient="horizontal",
            length=280,
            command=self._on_opacity,
        )
        opacity.set(int(round(self.settings["alpha"] * 100)))
        opacity.pack(anchor="w")

        tk.Label(display, text="Size").pack(anchor="w", pady=(8, 0))
        scale = tk.Scale(
            display,
            from_=SCALE_MIN,
            to=SCALE_MAX,
            resolution=SCALE_STEP,
            orient="horizontal",
            length=280,
            command=self._on_scale,
        )
        scale.set(int(self.settings["scale"]))
        scale.pack(anchor="w")
        tk.Label(display, text="20% to 400%. 100% is the captured size.").pack(anchor="w")

        tk.Label(display, text="Distance between buffs").pack(anchor="w", pady=(8, 0))
        gap = tk.Scale(
            display,
            from_=GAP_MIN,
            to=GAP_MAX,
            orient="horizontal",
            length=280,
            command=self._on_gap,
        )
        gap.set(int(self.settings["buff_gap"]))
        gap.pack(anchor="w")
        tk.Label(display, text="0 to 30 px.").pack(anchor="w")

        self.template_var = tk.IntVar(value=self.settings["show_template"])
        tk.Checkbutton(
            display,
            text="Show template when nothing matches",
            variable=self.template_var,
            command=self._on_template,
        ).pack(anchor="w", pady=(8, 0))

        tk.Label(timing, text="Refresh").pack(anchor="w")
        self.refresh_label = tk.Label(timing, text="")
        refresh = tk.Scale(
            timing,
            from_=UPDATE_MS_MIN,
            to=UPDATE_MS_MAX,
            resolution=UPDATE_MS_STEP,
            orient="horizontal",
            length=280,
            command=self._on_refresh,
        )
        refresh.set(self.settings["update_ms"])
        refresh.pack(anchor="w")
        self.refresh_label.pack(anchor="w")
        self._set_refresh_label()

        tk.Label(timing, text="When nothing matches").pack(anchor="w", pady=(10, 0))
        first = tk.Frame(timing)
        first.pack(anchor="w")
        tk.Label(first, text="After").pack(side="left")
        self._idle_spin(first, "idle_after_s")
        tk.Label(first, text="s, add").pack(side="left")
        self._idle_spin(first, "idle_add_s")
        tk.Label(first, text="s").pack(side="left")
        second = tk.Frame(timing)
        second.pack(anchor="w", pady=(4, 0))
        tk.Label(second, text="After").pack(side="left")
        self._idle_spin(second, "idle_long_after_s")
        tk.Label(second, text="s, every").pack(side="left")
        self._idle_spin(second, "idle_long_s")
        tk.Label(second, text="s").pack(side="left")

        self.locked_var = tk.IntVar(value=self.settings["locked"])
        tk.Checkbutton(
            window,
            text="Lock position",
            variable=self.locked_var,
            command=self._on_lock,
        ).pack(anchor="w")
        self.click_var = tk.IntVar(value=self.settings["click_through"])
        tk.Checkbutton(
            window,
            text="Toggle clickthrough",
            variable=self.click_var,
            command=self._on_click_through,
        ).pack(anchor="w", pady=(4, 8))
        tk.Label(window, text="Detection area").pack(anchor="w")
        tk.Button(window, text="Pick the buff bar again", command=self._repick_region).pack(anchor="w", pady=(4, 0))
        self.region_status = tk.Label(window, text=self._region_text(), wraplength=300, justify="left")
        self.region_status.pack(anchor="w", pady=(2, 8))
        self.close_var = tk.IntVar(value=self.settings["close_to_tray"])
        tk.Checkbutton(
            window,
            text="Close to tray",
            variable=self.close_var,
            command=self._on_close_mode,
        ).pack(anchor="w")
        self.minimize_var = tk.IntVar(value=self.settings["minimize_to_tray"])
        tk.Checkbutton(
            window,
            text="Minimize to tray",
            variable=self.minimize_var,
            command=self._on_minimize_mode,
        ).pack(anchor="w")
        tk.Label(
            window,
            text="Double-click the overlay, or choose Show in the tray, to open this window again.",
            wraplength=300,
            justify="left",
        ).pack(anchor="w", pady=(8, 0))

        tk.Label(
            buffs,
            text="Click the icon square only. Extra pixels are the live strip under that buff. 0 keeps the saved picture.",
            wraplength=300,
            justify="left",
        ).pack(anchor="w")
        tk.Button(buffs, text="Capture icon", command=self._capture_buff).pack(anchor="w", pady=(8, 4))
        self.buff_list = tk.Listbox(buffs, height=6, width=46, exportselection=False)
        self.buff_list.pack(anchor="w")
        self.buff_list.bind("<<ListboxSelect>>", self._on_buff_select)
        extra_row = tk.Frame(buffs)
        extra_row.pack(anchor="w", pady=(6, 0))
        tk.Label(extra_row, text="Extra pixels").pack(side="left")
        self.extra_var = tk.IntVar(value=0)
        tk.Spinbox(extra_row, from_=0, to=200, width=5, textvariable=self.extra_var).pack(side="left", padx=6)
        tk.Button(extra_row, text="Apply", command=self._apply_extra).pack(side="left")
        tk.Button(extra_row, text="Delete", command=self._delete_buff).pack(side="left", padx=(6, 0))
        self.buff_status = tk.Label(buffs, text="", wraplength=300, justify="left")
        self.buff_status.pack(anchor="w", pady=(6, 0))
        self._fill_buff_list()

        tk.Label(update, text=f"This copy is {APP_VERSION}.").pack(anchor="w")
        tk.Button(update, text="Check for updates", command=self._check_for_update).pack(anchor="w", pady=(8, 4))
        self.update_status = tk.Label(update, text="", wraplength=300, justify="left")
        self.update_status.pack(anchor="w")
        self._suppress_unmap = False
        win.bind("<Unmap>", self._on_options_unmap)
        self.options = win

    def _options_page(self, notebook, title):
        page = ttk.Frame(notebook, padding=12)
        notebook.add(page, text=title)
        return page

    def _idle_spin(self, parent, key):
        low, high = IDLE_LIMITS[key]
        var = tk.IntVar(value=int(self.settings[key]))
        spin = tk.Spinbox(
            parent,
            from_=low,
            to=high,
            width=4,
            textvariable=var,
            command=lambda key=key: self._commit_idle(key),
        )
        spin.pack(side="left", padx=2)
        spin.bind("<FocusOut>", lambda event, key=key: self._commit_idle(key))
        spin.bind("<Return>", lambda event, key=key: self._commit_idle(key))
        self._idle_vars[key] = var
        self._idle_spins[key] = spin

    def _commit_idle(self, key):
        try:
            value = int(float(self._idle_spins[key].get()))
        except ValueError:
            value = int(self.settings[key])
        low, high = IDLE_LIMITS[key]
        value = min(high, max(low, value))
        self.settings[key] = value
        if self.settings["idle_long_after_s"] < self.settings["idle_after_s"]:
            self.settings["idle_long_after_s"] = self.settings["idle_after_s"]
        for name in ("idle_after_s", "idle_add_s", "idle_long_after_s", "idle_long_s"):
            self._idle_vars[name].set(int(self.settings[name]))
        save_settings(self.settings)
        self._set_refresh_label(self._effective_update_ms())

    def _on_opacity(self, value):
        alpha = min(1.0, max(ALPHA_MIN, float(value) / 100.0))
        self.settings["alpha"] = alpha
        self.root.attributes("-alpha", alpha)
        save_settings(self.settings)

    def _on_refresh(self, value):
        self.settings["update_ms"] = int(float(value))
        save_settings(self.settings)
        self._effective_update_ms()

    def _set_refresh_label(self, effective_ms=None):
        base = int(self.settings["update_ms"])
        if effective_ms is None:
            effective_ms = base
        if int(effective_ms) == base:
            text = f"Every {base} ms ({1000 / base:.1f}/s)"
        else:
            text = f"Every {base} ms, idle every {effective_ms / 1000:g} s"
        if self.refresh_label.cget("text") != text:
            self.refresh_label.config(text=text)

    def _on_template(self):
        self.settings["show_template"] = 1 if self.template_var.get() else 0
        save_settings(self.settings)
        if self.shown:
            return
        if self.settings["show_template"]:
            self._show_template()
        else:
            self._template_drawn = False
            self._show_nothing()

    def _on_lock(self):
        self.settings["locked"] = 1 if self.locked_var.get() else 0
        save_settings(self.settings)

    def _on_click_through(self):
        self.settings["click_through"] = 1 if self.click_var.get() else 0
        self._apply_click_through()
        save_settings(self.settings)

    def _on_scale(self, value):
        snapped = int(round(float(value) / SCALE_STEP) * SCALE_STEP)
        self.settings["scale"] = min(SCALE_MAX, max(SCALE_MIN, snapped))
        save_settings(self.settings)
        self._template_drawn = False

    def _on_gap(self, value):
        self.settings["buff_gap"] = min(GAP_MAX, max(GAP_MIN, int(float(value))))
        save_settings(self.settings)
        visible = [
            entry for entry in self.shown
            if entry.get("hits", 0) >= self._appear_hits_needed()
        ]
        if visible:
            self._redraw(visible)

    def _region_text(self):
        region = self.region
        return (
            f"Current area: {region['width']}×{region['height']} "
            f"at {region['left']}, {region['top']}"
        )

    def _repick_region(self):
        self.options.withdraw()
        points = self._pick_two_clicks(
            "Click the top-left corner of the buff bar.",
            "Click the bottom-right, below the lowest timer or charge.",
        )
        self._show_options()
        if not points:
            return
        region = _box_from_points(points[0], points[1])
        if region["width"] < MIN_REGION_PX or region["height"] < MIN_REGION_PX:
            self.region_status.config(text="That box is too small. The previous area is unchanged.")
            return
        store_region(self.settings, region)
        save_settings(self.settings)
        self.region = region
        self.region_status.config(text=self._region_text())

    def _on_close_mode(self):
        self.settings["close_to_tray"] = 1 if self.close_var.get() else 0
        save_settings(self.settings)

    def _on_minimize_mode(self):
        self.settings["minimize_to_tray"] = 1 if self.minimize_var.get() else 0
        save_settings(self.settings)

    def _on_options_unmap(self, event):
        if event.widget is not self.options or self._suppress_unmap:
            return
        if not self.settings.get("minimize_to_tray"):
            return
        if self.options.state() != "iconic":
            return
        self._suppress_unmap = True
        self.options.withdraw()
        self._suppress_unmap = False

    def _selected_buff_rel(self):
        selected = self.buff_list.curselection()
        if not selected or selected[0] >= len(self.templates):
            return None
        return self.templates[selected[0]]["rel"]

    def _fill_buff_list(self, keep_rel=None):
        self.buff_list.delete(0, "end")
        restore = None
        for index, template in enumerate(self.templates):
            self.buff_list.insert("end", f"{template['rel']}    +{template['extra']}")
            if keep_rel is not None and template["rel"] == keep_rel:
                restore = index
        if restore is not None:
            self.buff_list.selection_set(restore)
            self.buff_list.activate(restore)
            self.buff_list.see(restore)

    def _on_buff_select(self, event):
        selected = self.buff_list.curselection()
        if not selected:
            return
        self.extra_var.set(int(self.templates[selected[0]]["extra"]))

    def _apply_extra(self):
        selected = self.buff_list.curselection()
        if not selected:
            self.buff_status.config(text="Select a buff first.")
            return
        try:
            extra = int(self.extra_var.get())
        except (tk.TclError, ValueError):
            extra = 0
        extra = max(0, min(200, extra))
        template = self.templates[selected[0]]
        heights = load_heights()
        heights[template["rel"]] = extra
        save_heights(heights)
        self._reload_templates(template["rel"])
        self.buff_status.config(text=f"{template['name']} now uses {extra} extra pixels.")

    def _delete_buff(self):
        selected = self.buff_list.curselection()
        if not selected:
            self.buff_status.config(text="Select a buff first.")
            return
        index = selected[0]
        template = self.templates[index]
        path = os.path.join(ROOT, "buffs", template["rel"].replace("/", os.sep))
        if os.path.isfile(path):
            os.remove(path)
        heights = load_heights()
        heights.pop(template["rel"], None)
        save_heights(heights)
        self._reload_templates()
        if self.templates:
            next_index = min(index, len(self.templates) - 1)
            self.buff_list.selection_set(next_index)
            self.buff_list.activate(next_index)
            self.buff_list.see(next_index)
            self.extra_var.set(int(self.templates[next_index]["extra"]))
        self.buff_status.config(text=f"Deleted {template['name']}.")

    def _reload_templates(self, keep_rel=None):
        if keep_rel is None:
            keep_rel = self._selected_buff_rel()
        self.templates = load_templates()
        self.shown = []
        self._template_drawn = False
        self._fill_buff_list(keep_rel)

    def _capture_buff(self):
        self.options.withdraw()
        points = self._pick_two_clicks(
            "Click the top-left of the icon square.",
            "Click the bottom-right of the square. Leave the numbers out.",
        )
        self._show_options()
        if not points:
            return
        region = _box_from_points(points[0], points[1])
        if region["width"] < 8 or region["height"] < 8:
            self.buff_status.config(text="That box is too small.")
            return
        shot = np.array(self.sct.grab(region))
        bgr = cv2.cvtColor(shot, cv2.COLOR_BGRA2BGR)
        self._ask_buff_save(bgr)

    def _pick_two_clicks(self, first_text, second_text):
        done = tk.IntVar(value=0)
        points = []
        win = tk.Toplevel(self.root)
        win.title("Capture buff")
        win.overrideredirect(True)
        win.attributes("-topmost", True)
        win.configure(bg="#1a1a1a")
        screen_w = user32.GetSystemMetrics(SM_CXSCREEN) or 1920
        win.geometry(f"460x110+{max(0, screen_w - 500)}+40")
        label = tk.Label(
            win,
            text=first_text,
            fg="white",
            bg="#1a1a1a",
            font=("Segoe UI", 11),
            wraplength=440,
            justify="left",
        )
        label.pack(fill="both", expand=True, padx=12, pady=(12, 0))
        tk.Button(win, text="Cancel", command=lambda: finish(False)).pack(pady=8)
        state = {"phase": "wait_release"}

        def inside_prompt(x, y):
            win.update_idletasks()
            return (
                win.winfo_rootx() <= x < win.winfo_rootx() + win.winfo_width()
                and win.winfo_rooty() <= y < win.winfo_rooty() + win.winfo_height()
            )

        def finish(ok):
            done.set(1 if ok else 2)
            win.destroy()

        def poll():
            if not win.winfo_exists():
                return
            down = left_button_down()
            if state["phase"] == "wait_release":
                if not down:
                    state["phase"] = "wait_click"
                win.after(30, poll)
                return
            if down:
                x, y = cursor_pos()
                state["phase"] = "wait_release"
                if inside_prompt(x, y):
                    win.after(30, poll)
                    return
                points.append((x, y))
                if len(points) == 1:
                    label.config(text=second_text)
                else:
                    finish(True)
                    return
            win.after(30, poll)

        win.protocol("WM_DELETE_WINDOW", lambda: finish(False))
        win.after(30, poll)
        self.root.wait_variable(done)
        if done.get() != 1 or len(points) != 2:
            return None
        return points

    def _ask_buff_save(self, bgr):
        dialog = tk.Toplevel(self.options)
        dialog.title("Save buff")
        dialog.attributes("-topmost", True)
        dialog.resizable(False, False)
        tk.Label(dialog, text="Name").grid(row=0, column=0, padx=8, pady=8, sticky="w")
        name_var = tk.StringVar()
        entry = tk.Entry(dialog, textvariable=name_var, width=24)
        entry.grid(row=0, column=1, padx=8, pady=8)
        entry.focus_set()
        tk.Label(dialog, text="Extra pixels below").grid(row=1, column=0, padx=8, sticky="w")
        extra_var = tk.IntVar(value=28)
        tk.Spinbox(dialog, from_=0, to=200, width=6, textvariable=extra_var).grid(
            row=1, column=1, padx=8, sticky="w"
        )
        tk.Label(
            dialog,
            text="0 draws the saved picture. A higher number copies that many live pixels under the icon.",
            wraplength=320,
            justify="left",
        ).grid(row=2, column=0, columnspan=2, padx=8, pady=8)

        def save():
            name = "".join(ch for ch in name_var.get().strip() if ch.isalnum() or ch in "-_")
            if not name:
                return
            try:
                extra = int(extra_var.get())
            except (tk.TclError, ValueError):
                extra = 0
            extra = max(0, min(200, extra))
            folder_name = "static" if extra == 0 else "dynamic"
            folder = STATIC_DIR if extra == 0 else DYNAMIC_DIR
            os.makedirs(folder, exist_ok=True)
            path = os.path.join(folder, f"{name}.png")
            heights = load_heights()
            for label, directory in (
                ("static", STATIC_DIR),
                ("dynamic", DYNAMIC_DIR),
                ("dynamic2", DYNAMIC2_DIR),
            ):
                other = os.path.join(directory, f"{name}.png")
                if os.path.abspath(other) != os.path.abspath(path) and os.path.isfile(other):
                    os.remove(other)
                heights.pop(f"{label}/{name}.png", None)
            write_png(path, bgr)
            if extra > 0:
                heights[f"{folder_name}/{name}.png"] = extra
            save_heights(heights)
            self._reload_templates()
            self.buff_status.config(text=f"Saved {folder_name}/{name}.png with {extra} extra pixels.")
            dialog.destroy()

        tk.Button(dialog, text="Save", command=save).grid(row=3, column=1, sticky="e", padx=8, pady=8)
        dialog.bind("<Return>", lambda event: save())

    def _check_for_update(self):
        self.update_status.config(text="Checking GitHub releases...")
        threading.Thread(target=self._update_worker, daemon=True).start()

    def _update_worker(self):
        try:
            message, restart = self._download_update()
        except Exception as exc:
            message, restart = f"Update failed: {exc}", False
        self.root.after(0, lambda: self._finish_update(message, restart))

    def _download_update(self):
        release = fetch_latest_release()
        if not release:
            return "No release has been published yet.", False
        latest = parse_version(release.get("tag_name", ""))
        if latest <= parse_version(APP_VERSION):
            return f"You are on the newest release ({APP_VERSION}).", False
        asset = release_exe_asset(release)
        if asset is None:
            return "The latest release has no exe to download.", False
        destination = os.path.join(ROOT, "POE2 Buff Overlay.new.exe")
        request = urllib.request.Request(
            asset["browser_download_url"],
            headers={"User-Agent": "POE2-Buff-Overlay"},
        )
        with urllib.request.urlopen(request, timeout=120) as response:
            payload = response.read()
        with open(destination, "wb") as handle:
            handle.write(payload)
        if not getattr(sys, "frozen", False):
            final_path = os.path.join(ROOT, "POE2 Buff Overlay.exe")
            os.replace(destination, final_path)
            return f"Downloaded {final_path}", False
        bat_path = os.path.join(ROOT, "update.bat")
        current = os.path.abspath(sys.executable)
        script = (
            "@echo off\r\n"
            "timeout /t 2 /nobreak >nul\r\n"
            f'move /y "{destination}" "{current}"\r\n'
            f'start "" "{current}"\r\n'
            'del "%~f0"\r\n'
        )
        with open(bat_path, "w", encoding="ascii", errors="ignore") as handle:
            handle.write(script)
        os.startfile(bat_path)
        return "Installing the new exe...", True

    def _finish_update(self, message, restart):
        self.update_status.config(text=message)
        if restart:
            self._quit()

    def _apply_click_through(self):
        set_click_through(self.root, bool(self.settings["click_through"]))

    def start_drag(self, event):
        if self.settings["locked"]:
            return
        self._dragging = True
        self.drag_x = event.x
        self.drag_y = event.y

    def do_drag(self, event):
        if self.settings["locked"] or not self._dragging:
            return
        x = self.root.winfo_x() + (event.x - self.drag_x)
        y = self.root.winfo_y() + (event.y - self.drag_y)
        self.root.geometry(f"+{x}+{y}")

    def end_drag(self, event):
        if not self._dragging:
            return
        self._dragging = False
        self.settings["x"] = self.root.winfo_x()
        self.settings["y"] = self.root.winfo_y()
        save_settings(self.settings)

    def capture_region(self):
        img = np.array(self.sct.grab(self.region))
        return cv2.cvtColor(img, cv2.COLOR_BGRA2BGR)

    def _show_nothing(self):
        self._template_drawn = False
        self.canvas.delete("all")
        self.photo_images.clear()
        if self.root.winfo_width() != 1 or self.root.winfo_height() != 1:
            self._set_size(1, 1)

    def _show_template(self):
        if self._template_drawn:
            return
        self.canvas.delete("all")
        self.photo_images.clear()
        scale = self.settings["scale"] / 100.0
        width = max(1, int(round(160 * scale)))
        height = max(1, int(round(48 * scale)))
        self._set_size(width, height)
        self.canvas.create_rectangle(0, 0, width, height, fill="black", outline="black")
        self.canvas.create_text(
            width // 2,
            height // 2,
            text="template",
            fill="white",
            font=("Segoe UI", max(8, int(round(12 * scale)))),
        )
        self._template_drawn = True

    def _set_size(self, width, height):
        x = self.root.winfo_x()
        y = self.root.winfo_y()
        self.root.geometry(f"{width}x{height}+{x}+{y}")

    def _appear_hits_needed(self):
        if self._idle_since is not None and time.monotonic() - self._idle_since >= self.settings["idle_after_s"]:
            return 1
        return APPEAR_HITS

    def _apply_hold(self, hits, frame):
        loaded = {template["key"] for template in self.templates}
        self.shown = [entry for entry in self.shown if entry["key"] in loaded]
        needed = self._appear_hits_needed()
        used = set()
        for hit in hits:
            best_i = None
            for i, entry in enumerate(self.shown):
                if entry["key"] == hit["key"]:
                    best_i = i
                    break
            if best_i is None:
                self.shown.append({"key": hit["key"], "misses": 0, "hits": 0})
                best_i = len(self.shown) - 1
            used.add(best_i)
            entry = self.shown[best_i]
            entry.update(
                kind=hit["kind"],
                x=hit["x"],
                y=hit["y"],
                w=hit["w"],
                h=hit["h"],
                misses=0,
                hits=entry.get("hits", 0) + 1,
                bgr=hit["bgr"],
                extra=hit.get("extra", 0),
            )
            if entry["extra"] > 0 and entry["hits"] >= needed:
                entry["strip"] = self._live_strip(hit)

        kept = []
        for i, entry in enumerate(self.shown):
            if i not in used:
                if entry.get("hits", 0) < needed:
                    continue
                entry["misses"] += 1
            if entry["misses"] <= HOLD_FRAMES:
                kept.append(entry)
        self.shown = kept

    def _live_strip(self, hit):
        """Copy only the live numbers under a saved icon, never the icon art itself."""
        extra = max(0, int(hit.get("extra", 0)))
        if extra <= 0:
            return None
        left = int(self.region["left"] + hit["x"])
        top = int(self.region["top"] + hit["y"] + hit["h"])
        width = int(hit["w"])
        height = extra
        bounds = self.sct.monitors[0]
        right_limit = bounds["left"] + bounds["width"]
        bottom_limit = bounds["top"] + bounds["height"]
        if left < bounds["left"]:
            width -= bounds["left"] - left
            left = bounds["left"]
        if top < bounds["top"]:
            height -= bounds["top"] - top
            top = bounds["top"]
        width = min(width, right_limit - left)
        height = min(height, bottom_limit - top)
        if width <= 0 or height <= 0:
            return None
        shot = np.array(self.sct.grab({"left": left, "top": top, "width": width, "height": height}))
        if shot.size == 0:
            return None
        return cv2.cvtColor(shot, cv2.COLOR_BGRA2BGR)

    def _note_idle(self, found):
        if found:
            self._idle_since = None
        elif self._idle_since is None:
            self._idle_since = time.monotonic()

    def _effective_update_ms(self):
        if self._idle_since is None:
            quiet = 0.0
        else:
            quiet = time.monotonic() - self._idle_since
        interval = idle_interval_ms(self.settings, quiet)
        self._set_refresh_label(interval)
        return interval

    def update_overlay(self):
        try:
            if not self.templates:
                self.shown = []
                self._note_idle(False)
                if self.settings["show_template"]:
                    self._show_template()
                else:
                    self._show_nothing()
            else:
                frame = self.capture_region()
                hits = match_templates(frame, self.templates)
                self._note_idle(bool(hits))
                self._apply_hold(hits, frame)
                visible = [
                    entry for entry in self.shown
                    if entry.get("hits", 0) >= self._appear_hits_needed()
                ]
                if visible:
                    self._template_drawn = False
                    self._redraw(visible)
                elif self.settings["show_template"]:
                    self._show_template()
                else:
                    self._show_nothing()
        except Exception as exc:
            print(f"Update error: {exc}")
        self.root.after(self._effective_update_ms(), self.update_overlay)

    def _scaled_photo(self, bgr):
        rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
        image = Image.fromarray(rgb)
        scale = self.settings["scale"] / 100.0
        if abs(scale - 1.0) > 0.001:
            width = max(1, int(round(image.width * scale)))
            height = max(1, int(round(image.height * scale)))
            image = image.resize((width, height), Image.Resampling.LANCZOS)
        photo = ImageTk.PhotoImage(image)
        self.photo_images.append(photo)
        return photo

    def _redraw(self, entries):
        self.canvas.delete("all")
        self.photo_images.clear()

        entries = sorted(entries, key=lambda item: item["x"])
        gap = min(GAP_MAX, max(GAP_MIN, int(self.settings.get("buff_gap", ICON_PADDING))))
        x_offset = ICON_PADDING
        max_h = 0

        for index, entry in enumerate(entries):
            source = entry["bgr"]
            strip = entry.get("strip")
            if strip is not None and strip.size:
                if strip.shape[1] != source.shape[1]:
                    strip = cv2.resize(strip, (source.shape[1], strip.shape[0]))
                source = np.vstack([source, strip])
            photo = self._scaled_photo(source)
            self.canvas.create_image(x_offset, ICON_PADDING, image=photo, anchor="nw")
            x_offset += photo.width()
            if index < len(entries) - 1:
                x_offset += gap
            max_h = max(max_h, photo.height())

        if max_h > 0:
            self._set_size(x_offset + ICON_PADDING, max_h + ICON_PADDING * 2)


_instance_mutex = None


def acquire_single_instance():
    """Return False when another copy is already open. That copy's window is shown."""
    kernel32 = ctypes.windll.kernel32
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    kernel32.GetLastError.restype = wintypes.DWORD
    kernel32.SetLastError(0)
    handle = kernel32.CreateMutexW(None, False, "Local\\POE2BuffOverlay")
    if kernel32.GetLastError() == 183:
        reveal_running_window()
        if handle:
            kernel32.CloseHandle(handle)
        return False
    global _instance_mutex
    _instance_mutex = handle
    return True


def reveal_running_window():
    user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
    user32.FindWindowW.restype = wintypes.HWND
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL
    hwnd = user32.FindWindowW(None, "POE2 Buff Overlay")
    if not hwnd:
        return
    user32.ShowWindow(hwnd, 5)
    user32.SetWindowPos(
        hwnd,
        wintypes.HWND(-1),
        0,
        0,
        0,
        0,
        SWP_NOMOVE | SWP_NOSIZE | 0x0040,
    )
    user32.SetForegroundWindow(hwnd)


def main():
    if not acquire_single_instance():
        print("POE2 Buff Overlay is already open.")
        return
    print("Starting POE2 Buff Overlay...")
    print("Drag the overlay with the left mouse button. The options window saves the spot.")
    print("Press Ctrl+C in this terminal to quit.")
    os.makedirs(STATIC_DIR, exist_ok=True)
    os.makedirs(DYNAMIC_DIR, exist_ok=True)
    os.makedirs(DYNAMIC2_DIR, exist_ok=True)
    settings = load_settings()
    region = load_region(settings)
    templates = load_templates()
    print(f"Templates: {len(templates)}")
    for template in templates:
        th, tw = template["bgr"].shape[:2]
        if tw > region["width"] or th > region["height"]:
            print(
                f"{template['name']} is {tw}x{th}, larger than the capture region "
                f"{region['width']}x{region['height']}. It will not match."
            )
    if not templates:
        print(f"Put timeless icon PNGs in {STATIC_DIR}")
        print(f"Put one-line countdown or charge icon PNGs in {DYNAMIC_DIR}")
        print(f"Put icons that show both a charge and a timer in {DYNAMIC2_DIR}")
        print("Crop each file to the square frame only. Leave the digits out.")
    IconOverlay(region, templates)


if __name__ == "__main__":
    main()
