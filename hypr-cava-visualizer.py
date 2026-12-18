#!/usr/bin/python3
"""
hypr-cava-visualizer -- Real-time audio visualizer for Hyprland.

Renders cava output as curve, bars, or radial visualizations with animated
color gradients on a Wayland layer surface (behind windows, above wallpaper).

Requires: GTK4, gtk4-layer-shell, cava
"""

import argparse
import atexit
import json
import math
import os
import select
import signal
import socket
import subprocess
import threading
import time

import cairo
import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gtk4LayerShell", "1.0")
from gi.repository import Gtk, Gdk, GLib, Gtk4LayerShell as LayerShell

# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

LAYER_MAP = {
    "background": LayerShell.Layer.BACKGROUND,
    "bottom": LayerShell.Layer.BOTTOM,
    "top": LayerShell.Layer.TOP,
    "overlay": LayerShell.Layer.OVERLAY,
}

_parser = argparse.ArgumentParser(
    description="Real-time audio visualizer for Hyprland (cava + GTK4 layer-shell)",
)
_parser.add_argument("--bars", type=int, default=50, help="Number of bars (default: 50)")
_parser.add_argument("--framerate", type=int, default=0, help="Framerate, 0 = auto-detect (default: 0)")
_parser.add_argument("--height-pct", type=float, default=20, help="Height as %% of monitor (default: 20)")
_parser.add_argument("--opacity", type=float, default=0.55, help="Bar opacity 0-1 (default: 0.55)")
_parser.add_argument("--mirror", action="store_true", default=True, help="Mirror bars vertically (default: true)")
_parser.add_argument("--no-mirror", action="store_true", help="Disable vertical mirroring")
_parser.add_argument("--monstercat", action="store_true", default=True, help="Monstercat smoothing (default: true)")
_parser.add_argument("--no-monstercat", action="store_true", help="Disable monstercat smoothing")
_parser.add_argument("--noise-reduction", type=float, default=0.50, help="Noise reduction 0-1 (default: 0.50)")
_parser.add_argument("--sensitivity", type=int, default=150, help="Cava sensitivity (default: 150)")
_parser.add_argument("--gradient-speed", type=float, default=0.15, help="Gradient animation speed in cycles/sec (default: 0.15)")
_parser.add_argument("--theme", type=str, default="curve", choices=["curve", "bars", "radial"],
                      help="Visualization theme: curve, bars, radial (default: curve)")
_parser.add_argument("--position", type=str, default="center", choices=["center", "top", "bottom"],
                      help="Visualization position for curve/bars: center, top, bottom (default: center)")
_parser.add_argument("--gradient-direction", type=str, default="horizontal", choices=["horizontal", "vertical"],
                      help="Gradient direction: horizontal or vertical (default: horizontal)")
_parser.add_argument("--layer", type=str, default="background", choices=LAYER_MAP.keys(),
                      help="Wayland layer (default: background)")
_parser.add_argument("--color-primary", type=str, default="#F2BF6E",
                      help='Primary gradient color as "#RRGGBB" (default: #F2BF6E)')
_parser.add_argument("--color-secondary", type=str, default="#E6BDC0",
                      help='Secondary gradient color as "#RRGGBB" (default: #E6BDC0)')
_parser.add_argument("--color-tertiary", type=str, default="#B5CF9E",
                      help='Tertiary gradient color as "#RRGGBB" (default: #B5CF9E)')
_parser.add_argument("--colors-file", type=str, default=None,
                      help="Path to Hyprland-format colors file (overrides --color-* flags)")
_parser.add_argument("--cava-config-dir", type=str, default=None,
                      help="Directory for generated cava config (default: $XDG_RUNTIME_DIR or /tmp)")
# Fade
_parser.add_argument("--fade", action="store_true", default=False,
                      help="Fade in/out on silence (default: off)")
_parser.add_argument("--no-fade", action="store_true", help="Disable fade (explicit)")
_parser.add_argument("--fade-in-speed", type=float, default=3.0,
                      help="Fade-in speed in opacity units/sec (default: 3.0)")
_parser.add_argument("--fade-out-speed", type=float, default=1.5,
                      help="Fade-out speed in opacity units/sec (default: 1.5)")
_parser.add_argument("--silence-threshold", type=float, default=0.02,
                      help="Peak level below which audio is considered silent (default: 0.02)")
# Saturation boost
_parser.add_argument("--boost-saturation", type=float, default=0.35,
                      help="Saturation boost at center, 0 to disable (default: 0.35)")
# Power-aware framerate
_parser.add_argument("--power-aware", action="store_true", default=False,
                      help="Scale framerate by power profile (default: off)")
_parser.add_argument("--no-power-aware", action="store_true", help="Disable power-aware scaling (explicit)")

args = _parser.parse_args()

if args.no_mirror:
    args.mirror = False
if args.no_monstercat:
    args.monstercat = False
if args.no_fade:
    args.fade = False

# ---------------------------------------------------------------------------
# Color helpers
# ---------------------------------------------------------------------------


def parse_hex_color(s):
    """Parse '#RRGGBB' or 'RRGGBB' into (r, g, b) floats 0-1."""
    s = s.strip().lstrip("#")
    if len(s) != 6 or not all(c in "0123456789abcdefABCDEF" for c in s):
        raise ValueError(f"Invalid hex color: '{s}' (expected 6-digit hex like '#FF8800')")
    return (int(s[0:2], 16) / 255, int(s[2:4], 16) / 255, int(s[4:6], 16) / 255)


def parse_hypr_colors(path):
    """Parse Hyprland-format color definitions: $name = rgb(RRGGBB)."""
    colors = {}
    try:
        with open(path) as f:
            for line in f:
                line = line.strip()
                if line.startswith("$") and "= rgb(" in line:
                    name, _, val = line.partition("=")
                    name = name.strip().lstrip("$")
                    hex_str = val.strip().removeprefix("rgb(").removesuffix(")")
                    colors[name] = parse_hex_color(hex_str)
    except Exception:
        pass
    return colors


def interpolate_color(c1, c2, t):
    return (
        c1[0] + (c2[0] - c1[0]) * t,
        c1[1] + (c2[1] - c1[1]) * t,
        c1[2] + (c2[2] - c1[2]) * t,
    )


def rgb_to_hsl(r, g, b):
    cmax, cmin = max(r, g, b), min(r, g, b)
    delta = cmax - cmin
    l = (cmax + cmin) / 2
    if delta == 0:
        return 0, 0, l
    denom = 1 - abs(2 * l - 1)
    s = delta / denom if denom > 1e-7 else 1.0
    if cmax == r:
        h = ((g - b) / delta) % 6
    elif cmax == g:
        h = (b - r) / delta + 2
    else:
        h = (r - g) / delta + 4
    return h / 6, min(max(s, 0.0), 1.0), l


def hsl_to_rgb(h, s, l):
    c = (1 - abs(2 * l - 1)) * s
    x = c * (1 - abs((h * 6) % 2 - 1))
    m = l - c / 2
    h6 = int(h * 6) % 6
    r, g, b = [(c, x, 0), (x, c, 0), (0, c, x), (0, x, c), (x, 0, c), (c, 0, x)][h6]
    return (r + m, g + m, b + m)


def boost_saturation(rgb, amount=0.35):
    h, s, l = rgb_to_hsl(*rgb)
    s = min(1.0, s + amount)
    return hsl_to_rgb(h, s, l)


# ---------------------------------------------------------------------------
# Color state
# ---------------------------------------------------------------------------


def load_colors():
    """Load colors from file (if given) or CLI hex values."""
    if args.colors_file:
        path = os.path.expanduser(args.colors_file)
        c = parse_hypr_colors(path)
        primary = c.get("primary", parse_hex_color(args.color_primary))
        secondary = c.get("secondary", parse_hex_color(args.color_secondary))
        tertiary = c.get("tertiary", parse_hex_color(args.color_tertiary))
        return primary, secondary, tertiary
    return (
        parse_hex_color(args.color_primary),
        parse_hex_color(args.color_secondary),
        parse_hex_color(args.color_tertiary),
    )


fg_primary, fg_secondary, fg_tertiary = load_colors()
# Pre-computed boosted colors (updated on color reload)
_boosted_primary = _boosted_secondary = _boosted_tertiary = (0, 0, 0)


def _recompute_boosted():
    global _boosted_primary, _boosted_secondary, _boosted_tertiary
    amt = args.boost_saturation
    if amt > 0:
        _boosted_primary = boost_saturation(fg_primary, amt)
        _boosted_secondary = boost_saturation(fg_secondary, amt)
        _boosted_tertiary = boost_saturation(fg_tertiary, amt)


def reload_colors():
    global fg_primary, fg_secondary, fg_tertiary
    fg_primary, fg_secondary, fg_tertiary = load_colors()
    _recompute_boosted()


_recompute_boosted()


# ---------------------------------------------------------------------------
# System detection
# ---------------------------------------------------------------------------


def detect_refresh_rate():
    """Read the active monitor's refresh rate from Hyprland IPC."""
    try:
        sig = os.environ.get("HYPRLAND_INSTANCE_SIGNATURE", "")
        runtime = os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
        sock_path = f"{runtime}/hypr/{sig}/.socket.sock"
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            s.settimeout(1)
            s.connect(sock_path)
            s.send(b"j/monitors")
            chunks = []
            while True:
                data = s.recv(8192)
                if not data:
                    break
                chunks.append(data)
        finally:
            s.close()
        monitors = json.loads(b"".join(chunks))
        for mon in (monitors or []):
            if mon.get("focused"):
                return int(mon.get("refreshRate", 60))
        if monitors:
            return int(monitors[0].get("refreshRate", 60))
    except Exception:
        pass
    return 60


def detect_power_profile():
    """Read active power profile via D-Bus (powerprofiles daemon)."""
    try:
        result = subprocess.run(
            ["busctl", "get-property", "net.hadess.PowerProfiles",
             "/net/hadess/PowerProfiles", "net.hadess.PowerProfiles", "ActiveProfile"],
            capture_output=True, text=True, timeout=2,
        )
        return result.stdout.strip().split('"')[1]
    except Exception:
        return "balanced"


def apply_power_scaling(refresh_rate):
    """Cap framerate based on power profile, scaled to monitor refresh rate."""
    if not args.power_aware:
        return max(30, refresh_rate // 2)
    profile = detect_power_profile()
    caps = {"power-saver": 30, "balanced": 45, "performance": 60}
    return caps.get(profile, 60)


if args.framerate <= 0:
    args.framerate = apply_power_scaling(detect_refresh_rate())

# ---------------------------------------------------------------------------
# Drawing state
# ---------------------------------------------------------------------------

bar_values = [0.0] * args.bars
win = None
drawing_area = None
_gradient_phase = 0.0
_last_draw_time = 0.0
_win_opacity = 0.0 if args.fade else 1.0
_cava_dirty = False
_data_frame = False  # True when the current draw was triggered by new cava data
# Cached curve points — reused during fade-only frames to skip bezier recomputation
_cached_points_top = None
_cached_points_bot = None
_points_valid = False


# ---------------------------------------------------------------------------
# Drawing
# ---------------------------------------------------------------------------


def smooth_curve(cr, points):
    """Draw a smooth curve through points using cubic bezier splines."""
    if len(points) < 2:
        return
    cr.move_to(*points[0])
    if len(points) == 2:
        cr.line_to(*points[1])
        return
    for i in range(1, len(points) - 1):
        x0, y0 = points[i - 1]
        x1, y1 = points[i]
        x2, y2 = points[i + 1]
        cp1x = x0 + (x1 - x0) * 0.5
        cp1y = y0 + (y1 - y0) * 0.5
        cp2x = x1
        cp2y = y1
        cr.curve_to(cp1x, cp1y, cp2x, cp2y, (x1 + x2) * 0.5, (y1 + y2) * 0.5)
    cr.line_to(*points[-1])


def _theme_color_at(t, boosted=False):
    """Return RGB for position t in [0,1) across the 3-color gradient."""
    t = t % 1.0
    if boosted and args.boost_saturation > 0:
        c1, c2, c3 = _boosted_primary, _boosted_secondary, _boosted_tertiary
    else:
        c1, c2, c3 = fg_primary, fg_secondary, fg_tertiary
    if t < 1 / 3:
        return interpolate_color(c1, c2, t * 3)
    if t < 2 / 3:
        return interpolate_color(c2, c3, (t - 1 / 3) * 3)
    return interpolate_color(c3, c1, (t - 2 / 3) * 3)


def _make_linear_gradient(width, phase, alpha, boosted=False, boost_mix=0.0):
    """Horizontal animated gradient used by curve/bars themes."""
    span = width * 1.5
    gx0 = -span + phase * span
    gx1 = gx0 + span
    g = cairo.LinearGradient(gx0, 0, gx1, 0)
    for stop, base, boost in ((0.00, fg_primary, _boosted_primary),
                              (0.33, fg_secondary, _boosted_secondary),
                              (0.66, fg_tertiary, _boosted_tertiary),
                              (1.00, fg_primary, _boosted_primary)):
        color = interpolate_color(base, boost, boost_mix) if (boosted and boost_mix > 0) else base
        g.add_color_stop_rgba(stop, *color, alpha)
    g.set_extend(cairo.Extend.REPEAT)
    return g


def _make_vertical_gradient(y_base, y_tip, phase, alpha, boosted=False, boost_mix=0.0):
    """Vertical 3-color gradient from base (primary) to tip (tertiary).

    Phase slides a repeating primary -> secondary -> tertiary band along the
    base-to-tip axis while preserving the base=primary anchoring at phase 0.
    """
    if abs(y_tip - y_base) < 1e-6:
        y_tip = y_base + 1.0
    g = cairo.LinearGradient(0, y_base, 0, y_tip)
    stops = (0.0, 0.5, 1.0)
    for idx, stop in enumerate(stops):
        # Fixed color order primary(base) -> secondary -> tertiary(tip).
        # Phase only animates intensity so the requested direction is stable.
        pulse = 0.88 + 0.12 * math.cos((phase + idx / 3) * math.tau)
        base = (fg_primary, fg_secondary, fg_tertiary)[idx]
        boost = (_boosted_primary, _boosted_secondary, _boosted_tertiary)[idx]
        color = tuple(channel * pulse for channel in base)
        if boosted and boost_mix > 0:
            color = interpolate_color(color, boost, boost_mix)
        g.add_color_stop_rgba(stop, *color, alpha)
    g.set_extend(cairo.Extend.PAD)
    return g


def _gradient_for_band(width, phase, alpha, direction, y_base, y_tip, boosted=False, boost_mix=0.0):
    if direction == "vertical":
        return _make_vertical_gradient(y_base, y_tip, phase, alpha, boosted=boosted, boost_mix=boost_mix)
    return _make_linear_gradient(width, phase, alpha, boosted=boosted, boost_mix=boost_mix)


def _curve_layout(height):
    max_h = height * (args.height_pct / 100)
    pos = args.position
    mirror = args.mirror and pos == "center"
    if pos == "top":
        band_top, band_bot = 0.0, max_h
        base_y = 0.0
        mode = "top"
    elif pos == "bottom":
        band_top, band_bot = height - max_h, float(height)
        base_y = float(height)
        mode = "bottom"
    else:
        center_y = height / 2
        band_top, band_bot = center_y - max_h * 0.5, center_y + max_h * 0.5
        base_y = center_y
        mode = "center_mirror" if mirror else "center_single"
    return max_h, band_top, band_bot, base_y, mode


def _draw_curve_theme(cr, width, height, phase, alpha_scale):
    global _cached_points_top, _cached_points_bot, _points_valid

    n = len(bar_values)
    max_h, band_top, band_bot, base_y, mode = _curve_layout(height)

    cr.save()
    cr.rectangle(0, band_top - 4, width, (band_bot - band_top) + 8)
    cr.clip()
    cr.set_operator(cairo.OPERATOR_SOURCE)
    cr.set_source_rgba(0, 0, 0, 0)
    cr.paint()
    cr.set_operator(cairo.OPERATOR_OVER)

    # Reuse cached curve points during fade-only frames (no new cava data)
    if _points_valid and _cached_points_top is not None and not _data_frame:
        points_top = _cached_points_top
        points_bot = _cached_points_bot
    else:
        step = width / max(1, n - 1)
        points_top = []
        points_bot = []
        for i, val in enumerate(bar_values):
            x = i * step
            h = val * max_h * 0.5
            if mode == "center_mirror":
                points_top.append((x, base_y - h))
                points_bot.append((x, base_y + h))
            elif mode == "center_single":
                points_top.append((x, base_y + max_h * 0.5 - h * 2))
                points_bot.append((x, base_y + max_h * 0.5))
            elif mode == "top":
                # anchored at top, expand downward
                points_top.append((x, base_y + h * 2))
                points_bot.append((x, base_y))
            else:  # bottom
                # anchored at bottom, expand upward
                points_top.append((x, base_y - h * 2))
                points_bot.append((x, base_y))
        _cached_points_top = points_top
        _cached_points_bot = points_bot
        _points_valid = True

    oa = args.opacity * alpha_scale
    lo = min(1.0, args.opacity * 2) * alpha_scale
    direction = args.gradient_direction

    # Gradient anchors (base -> tip). For horizontal, y anchors are ignored.
    if mode == "center_mirror":
        top_base, top_tip = base_y, base_y - max_h * 0.5
        bot_base, bot_tip = base_y, base_y + max_h * 0.5
    elif mode == "center_single":
        top_base, top_tip = base_y + max_h * 0.5, base_y - max_h * 0.5
        bot_base, bot_tip = top_base, top_tip
    elif mode == "top":
        top_base, top_tip = base_y, base_y + max_h
        bot_base, bot_tip = top_base, top_tip
    else:  # bottom
        top_base, top_tip = base_y, base_y - max_h
        bot_base, bot_tip = top_base, top_tip

    gradient = _gradient_for_band(width, phase, oa, direction, top_base, top_tip)
    line_gradient = _gradient_for_band(width, phase, lo, direction, top_base, top_tip)

    boost_amt = args.boost_saturation
    if boost_amt > 0:
        boost_alpha = (args.opacity + args.opacity * 0.5 * 0.6) * alpha_scale
        fill_top = _gradient_for_band(width, phase, boost_alpha, direction, top_base, top_tip, boosted=True, boost_mix=0.6)
        fill_bot = _gradient_for_band(width, phase, boost_alpha, direction, bot_base, bot_tip, boosted=True, boost_mix=0.6)
    else:
        fill_top = gradient
        fill_bot = gradient

    def _fill_shape(points, base_line_y, fill, stroke):
        cr.new_path()
        smooth_curve(cr, points)
        stroke_path = cr.copy_path()
        cr.line_to(width, base_line_y)
        cr.line_to(0, base_line_y)
        cr.close_path()
        cr.set_source(fill)
        cr.fill()
        cr.new_path()
        cr.append_path(stroke_path)
        cr.set_source(stroke)
        cr.set_line_width(2)
        cr.stroke()

    if mode == "center_mirror":
        _fill_shape(points_top, base_y, fill_top, line_gradient)
        _fill_shape(points_bot, base_y, fill_bot, _gradient_for_band(width, phase, lo, direction, bot_base, bot_tip))
    elif mode == "center_single":
        _fill_shape(points_top, base_y + max_h * 0.5, fill_top, line_gradient)
    elif mode == "top":
        _fill_shape(points_top, base_y, fill_top, line_gradient)
    else:  # bottom
        _fill_shape(points_top, base_y, fill_top, line_gradient)

    cr.restore()


def _draw_bars_theme(cr, width, height, phase, alpha_scale):
    n = len(bar_values)
    max_h = height * (args.height_pct / 100)
    pos = args.position
    mirror = args.mirror and pos == "center"

    if pos == "top":
        band_top, band_bot = 0.0, max_h
        base_y = 0.0
    elif pos == "bottom":
        band_top, band_bot = height - max_h, float(height)
        base_y = float(height)
    else:
        center_y = height / 2
        band_top, band_bot = center_y - max_h * 0.5, center_y + max_h * 0.5
        base_y = center_y

    cr.save()
    cr.rectangle(0, band_top - 4, width, (band_bot - band_top) + 8)
    cr.clip()
    cr.set_operator(cairo.OPERATOR_SOURCE)
    cr.set_source_rgba(0, 0, 0, 0)
    cr.paint()
    cr.set_operator(cairo.OPERATOR_OVER)

    oa = args.opacity * alpha_scale
    direction = args.gradient_direction

    # gradient anchor base->tip
    if pos == "top":
        y_base, y_tip = base_y, base_y + max_h
    elif pos == "bottom":
        y_base, y_tip = base_y, base_y - max_h
    else:
        # center: use upward gradient as default fill; mirrored draws both sides
        y_base, y_tip = base_y, base_y - max_h * 0.5

    gradient = _gradient_for_band(width, phase, oa, direction, y_base, y_tip)
    if args.boost_saturation > 0:
        center_alpha = (args.opacity * 1.25) * alpha_scale
        gradient_center = _gradient_for_band(width, phase, center_alpha, direction, y_base, y_tip, boosted=True, boost_mix=1.0)
    else:
        gradient_center = gradient

    bar_w = width / max(1, n)
    gap = min(2.0, bar_w * 0.15)
    draw_w = max(1.0, bar_w - gap)

    for i, val in enumerate(bar_values):
        x = i * bar_w + gap * 0.5
        if pos == "center":
            h = val * max_h * 0.5
            if h <= 0.5:
                continue
            if mirror:
                cr.rectangle(x, base_y - h, draw_w, h)
                cr.rectangle(x, base_y, draw_w, h)
            else:
                # single bars rising from lower band edge
                band_base = base_y + max_h * 0.5
                cr.rectangle(x, band_base - h * 2, draw_w, h * 2)
        elif pos == "top":
            h = val * max_h
            if h <= 0.5:
                continue
            cr.rectangle(x, base_y, draw_w, h)
        else:  # bottom
            h = val * max_h
            if h <= 0.5:
                continue
            cr.rectangle(x, base_y - h, draw_w, h)

    cr.set_source(gradient)
    cr.fill()

    # subtle center glow overlay when mirrored center
    if pos == "center" and mirror and args.boost_saturation > 0:
        glow_h = max_h * 0.2
        for i, val in enumerate(bar_values):
            h = val * max_h * 0.5
            if h <= 0.5:
                continue
            x = i * bar_w + gap * 0.5
            gh = min(h, glow_h)
            cr.rectangle(x, base_y - gh, draw_w, gh)
            cr.rectangle(x, base_y, draw_w, gh)
        cr.set_source(gradient_center)
        cr.fill()

    # For bottom/top with vertical gradient, add a subtle base glow overlay
    if pos in ("top", "bottom") and args.gradient_direction == "vertical" and args.boost_saturation > 0:
        glow_h = max_h * 0.2
        for i, val in enumerate(bar_values):
            h = val * max_h
            if h <= 0.5:
                continue
            x = i * bar_w + gap * 0.5
            gh = min(h, glow_h)
            if pos == "top":
                cr.rectangle(x, base_y, draw_w, gh)
            else:
                cr.rectangle(x, base_y - gh, draw_w, gh)
        cr.set_source(gradient_center)
        cr.fill()

    cr.restore()


def _draw_radial_theme(cr, width, height, phase, alpha_scale):
    n = len(bar_values)
    if n == 0:
        return

    # Clear full surface (radial occupies central area; full clear is simplest)
    cr.save()
    cr.set_operator(cairo.OPERATOR_SOURCE)
    cr.set_source_rgba(0, 0, 0, 0)
    cr.paint()
    cr.set_operator(cairo.OPERATOR_OVER)

    cx, cy = width / 2, height / 2
    # Reuse --height-pct to control radial size (percentage of monitor/min dimension)
    scale = min(width, height) * (args.height_pct / 100)
    base_r = scale * 0.6
    max_bar = scale * 0.9
    min_dim = max(2.0, base_r * math.tau / max(1, n))
    bar_w = max(2.0, min_dim * 0.6)

    oa = args.opacity * alpha_scale
    boost_amt = args.boost_saturation

    for i, val in enumerate(bar_values):
        h = val * max_bar
        if h <= 0.5:
            continue
        # angle around circle; start at top (-pi/2) for a natural look
        ang = (i / n) * math.tau - (math.pi / 2)
        dx = math.cos(ang)
        dy = math.sin(ang)
        px = -dy
        py = dx
        hw = bar_w * 0.5
        r1 = base_r
        r2 = base_r + h

        # rectangle oriented radially
        x1, y1 = cx + dx * r1 + px * hw, cy + dy * r1 + py * hw
        x2, y2 = cx + dx * r1 - px * hw, cy + dy * r1 - py * hw
        x3, y3 = cx + dx * r2 - px * hw, cy + dy * r2 - py * hw
        x4, y4 = cx + dx * r2 + px * hw, cy + dy * r2 + py * hw
        cr.new_path()
        cr.move_to(x1, y1)
        cr.line_to(x2, y2)
        cr.line_to(x3, y3)
        cr.line_to(x4, y4)
        cr.close_path()

        if args.gradient_direction == "vertical":
            # primary at base (inner radius) -> tertiary at tip (outer radius), animated
            g = cairo.LinearGradient(cx + dx * r1, cy + dy * r1, cx + dx * r2, cy + dy * r2)
            for idx, stop in enumerate((0.0, 0.5, 1.0)):
                pulse = 0.88 + 0.12 * math.cos((phase + idx / 3) * math.tau)
                base = (fg_primary, fg_secondary, fg_tertiary)[idx]
                boost = (_boosted_primary, _boosted_secondary, _boosted_tertiary)[idx]
                color = tuple(channel * pulse for channel in base)
                if boost_amt > 0 and stop < 0.4:
                    color = interpolate_color(color, boost, 0.35)
                a = (args.opacity + (args.opacity * 0.15 if (boost_amt > 0 and stop < 0.4) else 0.0)) * alpha_scale
                g.add_color_stop_rgba(stop, *color, a)
            cr.set_source(g)
            cr.fill()
        else:
            # horizontal/angular: color follows the animated 3-color gradient around the circle
            t = (phase + i / n) % 1.0
            color = _theme_color_at(t, boosted=False)
            if boost_amt > 0:
                # slight boost near the base of the bar
                color = interpolate_color(color, _theme_color_at(t, boosted=True), 0.35)
                alpha = (args.opacity + args.opacity * 0.15) * alpha_scale
            else:
                alpha = oa
            cr.set_source_rgba(*color, alpha)
            cr.fill()

    cr.restore()


def draw_func(_area, cr, width, height):
    global _gradient_phase, _last_draw_time, _win_opacity

    now = time.monotonic()
    dt = now - _last_draw_time if _last_draw_time > 0 else 0
    _last_draw_time = now
    _gradient_phase = (_gradient_phase + args.gradient_speed * dt) % 1.0

    # Fade window based on audio level
    if args.fade:
        peak = max(bar_values) if bar_values else 0.0
        if peak > args.silence_threshold:
            _win_opacity = min(1.0, _win_opacity + args.fade_in_speed * dt)
        else:
            _win_opacity = max(0.0, _win_opacity - args.fade_out_speed * dt)

        if _win_opacity < 0.005:
            cr.set_operator(cairo.OPERATOR_SOURCE)
            cr.set_source_rgba(0, 0, 0, 0)
            cr.paint()
            return

    n = len(bar_values)
    if n == 0:
        cr.set_operator(cairo.OPERATOR_SOURCE)
        cr.set_source_rgba(0, 0, 0, 0)
        cr.paint()
        return

    if args.theme == "bars":
        _draw_bars_theme(cr, width, height, _gradient_phase, _win_opacity)
    elif args.theme == "radial":
        _draw_radial_theme(cr, width, height, _gradient_phase, _win_opacity)
    else:
        _draw_curve_theme(cr, width, height, _gradient_phase, _win_opacity)


# ---------------------------------------------------------------------------
# Cava integration
# ---------------------------------------------------------------------------


def build_cava_config():
    """Write a temporary cava config and return its path."""
    if args.cava_config_dir:
        config_dir = os.path.expanduser(args.cava_config_dir)
    else:
        runtime = os.environ.get("XDG_RUNTIME_DIR", "/tmp")
        config_dir = os.path.join(runtime, "hypr-cava-visualizer")
    os.makedirs(config_dir, exist_ok=True)
    config_path = os.path.join(config_dir, "cava.conf")
    config = f"""[general]
bars = {args.bars}
framerate = {args.framerate}
autosens = 1
sensitivity = {args.sensitivity}
monstercat = {1 if args.monstercat else 0}
noise_reduction = {args.noise_reduction}

[output]
method = raw
raw_target = /dev/stdout
data_format = ascii
ascii_max_range = 1000
channels = mono
mono_option = average
"""
    with open(config_path, "w") as f:
        f.write(config)
    return config_path


_cava_proc = None


def cava_reader():
    """Read cava output in a background thread and update bar_values."""
    global bar_values, _cava_proc, _cava_dirty
    config_path = build_cava_config()
    proc = subprocess.Popen(
        ["cava", "-p", config_path],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    _cava_proc = proc
    try:
        fd = proc.stdout.fileno()
        os.set_blocking(fd, False)
        buf = b""
        while True:
            select.select([fd], [], [])
            # Drain all available data, keep only the last complete line
            while True:
                try:
                    chunk = os.read(fd, 65536)
                    if not chunk:
                        return
                    buf += chunk
                except BlockingIOError:
                    break
            if b"\n" not in buf:
                continue
            rest, _, trailing = buf.rpartition(b"\n")
            buf = trailing
            if b"\n" in rest:
                last_line = rest.rsplit(b"\n", 1)[1]
            else:
                last_line = rest
            vals = last_line.decode().strip().rstrip(";").split(";")
            try:
                bar_values = [min(1.0, int(v) / 1000) for v in vals if v]
            except ValueError:
                continue
            _cava_dirty = True
    except Exception:
        pass
    finally:
        proc.kill()
        proc.wait()


def _cleanup_cava():
    if _cava_proc and _cava_proc.poll() is None:
        _cava_proc.kill()
        _cava_proc.wait()


atexit.register(_cleanup_cava)


# ---------------------------------------------------------------------------
# Color file watcher
# ---------------------------------------------------------------------------


def color_reload_watcher():
    """Watch colors file for changes and reload on modification."""
    if not args.colors_file:
        return
    path = os.path.expanduser(args.colors_file)
    last_mtime = 0
    while True:
        try:
            mtime = os.path.getmtime(path)
            if mtime != last_mtime:
                last_mtime = mtime
                GLib.idle_add(reload_colors)
        except Exception:
            pass
        time.sleep(2)


# ---------------------------------------------------------------------------
# GTK application
# ---------------------------------------------------------------------------


def on_activate(app):
    global win, drawing_area

    win = Gtk.ApplicationWindow(application=app)

    LayerShell.init_for_window(win)
    LayerShell.set_layer(win, LAYER_MAP[args.layer])
    LayerShell.set_anchor(win, LayerShell.Edge.TOP, True)
    LayerShell.set_anchor(win, LayerShell.Edge.BOTTOM, True)
    LayerShell.set_anchor(win, LayerShell.Edge.LEFT, True)
    LayerShell.set_anchor(win, LayerShell.Edge.RIGHT, True)
    LayerShell.set_exclusive_zone(win, -1)
    LayerShell.set_keyboard_mode(win, LayerShell.KeyboardMode.NONE)
    LayerShell.set_namespace(win, "hypr-cava-visualizer")

    drawing_area = Gtk.DrawingArea()
    drawing_area.set_vexpand(True)
    drawing_area.set_hexpand(True)
    drawing_area.set_draw_func(draw_func)
    win.set_child(drawing_area)

    css = Gtk.CssProvider()
    css.load_from_string("window, window.background { background: transparent; }")
    Gtk.StyleContext.add_provider_for_display(
        Gdk.Display.get_default(), css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
    )

    win.present()

    # Vblank-synced frame tick — fires once per compositor frame via the
    # frame clock, eliminating timer drift that causes perceived lag.
    _frame_skip = max(1, round(detect_refresh_rate() / args.framerate))
    _frame_counter = [0]

    def frame_tick(widget, clock):
        global _cava_dirty, _data_frame
        _frame_counter[0] += 1
        if _frame_counter[0] % _frame_skip != 0:
            return True
        fading = args.fade and 0.005 < _win_opacity < 0.995
        if (_cava_dirty or fading) and drawing_area:
            _data_frame = _cava_dirty
            _cava_dirty = False
            drawing_area.queue_draw()
        return True

    drawing_area.add_tick_callback(frame_tick)

    threading.Thread(target=cava_reader, daemon=True).start()
    threading.Thread(target=color_reload_watcher, daemon=True).start()


def main():
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    app = Gtk.Application(application_id="dev.hypr.cava-visualizer")
    app.connect("activate", on_activate)
    app.run(None)


if __name__ == "__main__":
    main()
