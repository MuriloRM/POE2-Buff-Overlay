#!/usr/bin/env python3
"""
POE2 Buff Overlay.

Watches a screen rectangle you pick once, finds saved buff icons inside it,
and shows them in a small always-on-top window you can drag.

buffs/static    — timeless icons. The overlay draws the saved PNG.
buffs/dynamic   — one live line under the icon (a countdown or a charge).
buffs/dynamic2  — both lines (a charge and a countdown). The live crop is taller.

The first launch asks for two clicks (top-left, then bottom-right of the buff
bar, below the numbers) and writes region.txt. Later launches load that file.
Delete region.txt to pick the area again.

A separate options window sets opacity, refresh, position lock, and clickthrough.
Dragging the overlay saves its position in
settings.txt.

Requirements:
    pip install mss opencv-python pillow numpy
"""

import ctypes
import os
import signal
import time
from ctypes import wintypes

import cv2
import mss
import numpy as np
import tkinter as tk
from PIL import Image, ImageTk

# ==================== CONFIG ====================
MATCH_THRESHOLD = 0.82
EXTRA_HEIGHT_BELOW = 28   # dynamic: one line, a timer or a charge
EXTRA_HEIGHT_BOTH = 56    # dynamic2: charge and timer stacked
HOLD_FRAMES = 2
UPDATE_MS = 200
ICON_PADDING = 2
OVERLAP_THRESH = 0.5
MIN_REGION_PX = 40
TRANSPARENT_COLOR = "#ff00ff"
ALPHA_MIN = 0.25
UPDATE_MS_MIN = 100
UPDATE_MS_MAX = 400
UPDATE_MS_STEP = 50
IDLE_LIMITS = {
    "idle_after_s": (1, 600),
    "idle_add_s": (0, 120),
    "idle_long_after_s": (1, 3600),
    "idle_long_s": (1, 600),
}
# =================================================

ROOT = os.path.dirname(os.path.abspath(__file__))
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
    "idle_after_s": 30,
    "idle_add_s": 3,
    "idle_long_after_s": 180,
    "idle_long_s": 20,
}
STATIC_DIR = os.path.join(ROOT, "buffs", "static")
DYNAMIC_DIR = os.path.join(ROOT, "buffs", "dynamic")
DYNAMIC2_DIR = os.path.join(ROOT, "buffs", "dynamic2")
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


def read_region():
    """Load left, top, width, height. Returns None when the file is missing or unusable."""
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
    if width < MIN_REGION_PX or height < MIN_REGION_PX:
        return None
    return {"left": left, "top": top, "width": width, "height": height}


def write_region(region):
    with open(REGION_PATH, "w", encoding="utf-8") as handle:
        handle.write(
            f"{region['left']}\n{region['top']}\n{region['width']}\n{region['height']}\n"
        )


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

    state = {"phase": "wait_release", "points": []}

    def inside_prompt(x, y):
        root.update_idletasks()
        px = root.winfo_rootx()
        py = root.winfo_rooty()
        pw = root.winfo_width()
        ph = root.winfo_height()
        return px <= x < px + pw and py <= y < py + ph

    def finish(region):
        write_region(region)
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
    region = read_region()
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
        f"idle_after_s={int(settings['idle_after_s'])}",
        f"idle_add_s={int(settings['idle_add_s'])}",
        f"idle_long_after_s={int(settings['idle_long_after_s'])}",
        f"idle_long_s={int(settings['idle_long_s'])}",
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


def idle_interval_ms(settings, quiet_s):
    """Normal refresh, then base plus a few seconds, then a long gap."""
    if quiet_s >= settings["idle_long_after_s"]:
        return int(settings["idle_long_s"] * 1000)
    if quiet_s >= settings["idle_after_s"]:
        return int(settings["update_ms"] + settings["idle_add_s"] * 1000)
    return int(settings["update_ms"])


def load_region():
    region = read_region()
    if region is not None:
        print(
            f"Loaded region: left={region['left']} top={region['top']} "
            f"width={region['width']} height={region['height']}"
        )
        return region
    print("No region.txt yet. Click the buff bar to set it.")
    print("Delete region.txt later if you want to pick the area again.")
    return calibrate_region()


def imread_color(path):
    """cv2.imread breaks on this Windows profile path (non-ASCII)."""
    data = np.fromfile(path, dtype=np.uint8)
    if data.size == 0:
        return None
    return cv2.imdecode(data, cv2.IMREAD_COLOR)


def load_templates():
    templates = []
    for kind, folder in (
        ("static", STATIC_DIR),
        ("dynamic", DYNAMIC_DIR),
        ("dynamic2", DYNAMIC2_DIR),
    ):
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
            templates.append(
                {
                    "key": f"{kind}:{name}",
                    "kind": kind,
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
        self.root.title("POE2 Buff Overlay")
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
        # Quit from the terminal with Ctrl+C. In-game keys stay free.
        # self.root.bind("<Escape>", lambda e: self.root.quit())
        # self.root.bind("q", lambda e: self.root.quit())
        # self.root.bind("Q", lambda e: self.root.quit())
        signal.signal(signal.SIGINT, lambda signum, frame: self.root.after(0, self._quit))

        self.root.geometry(f"+{self.settings['x']}+{self.settings['y']}")
        self.root.attributes("-alpha", self.settings["alpha"])
        self._build_options()
        self.root.update_idletasks()
        self._apply_click_through()
        self.update_overlay()
        self.root.mainloop()

    def _quit(self):
        self.root.quit()
        self.root.destroy()

    def _build_options(self):
        win = tk.Toplevel(self.root)
        win.title("POE2 Buff Overlay")
        win.protocol("WM_DELETE_WINDOW", self._quit)
        win.attributes("-topmost", True)
        win.resizable(False, False)
        win.geometry("+40+40")

        tk.Label(win, text="Opacity").pack(anchor="w", padx=10, pady=(8, 0))
        opacity = tk.Scale(
            win,
            from_=int(ALPHA_MIN * 100),
            to=100,
            orient="horizontal",
            length=220,
            command=self._on_opacity,
        )
        opacity.set(int(round(self.settings["alpha"] * 100)))
        opacity.pack(anchor="w", padx=10)

        tk.Label(win, text="Refresh").pack(anchor="w", padx=10, pady=(6, 0))
        self.refresh_label = tk.Label(win, text="")
        refresh = tk.Scale(
            win,
            from_=UPDATE_MS_MIN,
            to=UPDATE_MS_MAX,
            resolution=UPDATE_MS_STEP,
            orient="horizontal",
            length=220,
            command=self._on_refresh,
        )
        refresh.set(self.settings["update_ms"])
        refresh.pack(anchor="w", padx=10)
        self.refresh_label.pack(anchor="w", padx=10)
        self._set_refresh_label()

        tk.Label(win, text="When nothing matches").pack(anchor="w", padx=10, pady=(8, 0))
        first = tk.Frame(win)
        first.pack(anchor="w", padx=10)
        tk.Label(first, text="After").pack(side="left")
        self._idle_spin(first, "idle_after_s")
        tk.Label(first, text="s, add").pack(side="left")
        self._idle_spin(first, "idle_add_s")
        tk.Label(first, text="s").pack(side="left")
        second = tk.Frame(win)
        second.pack(anchor="w", padx=10, pady=(2, 0))
        tk.Label(second, text="After").pack(side="left")
        self._idle_spin(second, "idle_long_after_s")
        tk.Label(second, text="s, every").pack(side="left")
        self._idle_spin(second, "idle_long_s")
        tk.Label(second, text="s").pack(side="left")

        self.template_var = tk.IntVar(value=self.settings["show_template"])
        tk.Checkbutton(
            win,
            text="Show template",
            variable=self.template_var,
            command=self._on_template,
        ).pack(anchor="w", padx=10, pady=(6, 0))

        self.locked_var = tk.IntVar(value=self.settings["locked"])
        tk.Checkbutton(
            win,
            text="Lock position",
            variable=self.locked_var,
            command=self._on_lock,
        ).pack(anchor="w", padx=10, pady=(6, 0))

        self.click_var = tk.IntVar(value=self.settings["click_through"])
        tk.Checkbutton(
            win,
            text="Toggle clickthrough",
            variable=self.click_var,
            command=self._on_click_through,
        ).pack(anchor="w", padx=10, pady=(0, 10))
        self.options = win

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
        width, height = 160, 48
        self._set_size(width, height)
        self.canvas.create_rectangle(0, 0, width, height, fill="black", outline="black")
        self.canvas.create_text(
            width // 2,
            height // 2,
            text="template",
            fill="white",
            font=("Segoe UI", 12),
        )
        self._template_drawn = True

    def _set_size(self, width, height):
        x = self.root.winfo_x()
        y = self.root.winfo_y()
        self.root.geometry(f"{width}x{height}+{x}+{y}")

    def _apply_hold(self, hits, frame):
        used = set()
        for hit in hits:
            best_i = None
            for i, entry in enumerate(self.shown):
                if entry["key"] == hit["key"]:
                    best_i = i
                    break
            if best_i is None:
                self.shown.append({"key": hit["key"], "misses": 0})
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
                bgr=hit["bgr"],
            )
            if hit["kind"] in EXTRA_BY_KIND:
                entry["crop"] = self._dynamic_crop(frame, hit)

        kept = []
        for i, entry in enumerate(self.shown):
            if i not in used:
                entry["misses"] += 1
            if entry["misses"] <= HOLD_FRAMES:
                kept.append(entry)
        self.shown = kept

    def _dynamic_crop(self, frame, hit):
        img_h, img_w = frame.shape[:2]
        x2 = min(img_w, hit["x"] + hit["w"])
        y2 = min(img_h, hit["y"] + hit["h"] + EXTRA_BY_KIND[hit["kind"]])
        crop = frame[hit["y"]:y2, hit["x"]:x2]
        if crop.size == 0:
            return None
        return crop.copy()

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
                if self.shown:
                    self._template_drawn = False
                    self._redraw()
                elif self.settings["show_template"]:
                    self._show_template()
                else:
                    self._show_nothing()
        except Exception as exc:
            print(f"Update error: {exc}")
        self.root.after(self._effective_update_ms(), self.update_overlay)

    def _redraw(self):
        self.canvas.delete("all")
        self.photo_images.clear()

        entries = sorted(self.shown, key=lambda item: item["x"])
        x_offset = ICON_PADDING
        max_h = 0

        for entry in entries:
            if entry["kind"] == "static":
                source = entry["bgr"]
            else:
                source = entry.get("crop")
                if source is None:
                    source = entry["bgr"]
            rgb = cv2.cvtColor(source, cv2.COLOR_BGR2RGB)
            photo = ImageTk.PhotoImage(Image.fromarray(rgb))
            self.photo_images.append(photo)
            self.canvas.create_image(x_offset, ICON_PADDING, image=photo, anchor="nw")
            x_offset += photo.width() + ICON_PADDING
            max_h = max(max_h, photo.height())

        if max_h > 0:
            self._set_size(x_offset, max_h + ICON_PADDING * 2)


def main():
    print("Starting POE2 Buff Overlay...")
    print("Drag the overlay with the left mouse button. The options window saves the spot.")
    print("Press Ctrl+C in this terminal to quit.")
    os.makedirs(STATIC_DIR, exist_ok=True)
    os.makedirs(DYNAMIC_DIR, exist_ok=True)
    os.makedirs(DYNAMIC2_DIR, exist_ok=True)
    region = load_region()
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
