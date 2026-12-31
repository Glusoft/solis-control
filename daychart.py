"""Draw the day's power flows and battery level as a PNG for the daily email.

Two panels on one time axis: power in kW (house load, grid, battery, solar) and
battery charge in %. Follows the Solis app's signs: grid below zero means buying
from the grid; battery above zero means charging, below zero discharging.

Needs Pillow. report.py falls back to its plain HTML charts if this fails.
"""
import io, math
from datetime import datetime, timedelta

from PIL import Image, ImageDraw, ImageFont

# Validated together as colour-blind-safe on white (all pairs).
LOAD, GRID_C, BATTERY, SOLAR = "#c2337a", "#257de0", "#00b894", "#f2a600"
SERIES = (("House load", LOAD), ("Grid", GRID_C), ("Battery", BATTERY), ("Solar", SOLAR))
INK2, GRIDLINE, AXIS = "#666666", "#e7e7e7", "#9a9a9a"

S = 4                       # draw at 4x, shrink to 2x for smooth lines
W, H = 600, 380             # size in email pixels; the PNG is twice this
LEFT, RIGHT = 46, 10
P_TOP, P_BOT = 10, 232      # power panel
B_TOP, B_BOT = 272, 352     # battery-level panel
MAX_GAP = timedelta(minutes=16)


def _rgb(hex_colour, alpha=255):
    h = hex_colour.lstrip("#")
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4)) + (alpha,)


def _step(span):
    for s in (0.25, 0.5, 1, 2, 2.5, 5, 10):
        if span / s <= 6:
            return s
    return 10


def render(samples, day):
    """samples: list of (datetime, solar_w, grid_w, battery_w, load_w, soc). Returns PNG bytes."""
    samples = sorted(samples)
    kw = [(t, pv / 1000, grid / 1000, bat / 1000, load / 1000, soc) for t, pv, grid, bat, load, soc in samples]
    lo = min(min(r[1:5]) for r in kw)
    hi = max(max(r[1:5]) for r in kw)
    step = _step(max(hi - min(lo, 0), 0.5))
    lo, hi = math.floor(min(lo, 0) / step) * step, max(math.ceil(hi / step) * step, step)

    img = Image.new("RGBA", (W * S, H * S), (255, 255, 255, 255))
    start = datetime(day.year, day.month, day.day, tzinfo=samples[0][0].tzinfo)
    x = lambda t: (LEFT + (W - LEFT - RIGHT) * (t - start).total_seconds() / 86400) * S
    yp = lambda v: (P_BOT - (P_BOT - P_TOP) * (v - lo) / (hi - lo)) * S
    yb = lambda v: (B_BOT - (B_BOT - B_TOP) * v / 100) * S

    def runs(index):
        """Split a series into unbroken runs, so a gap in the readings is left blank."""
        out, cur = [], []
        for i, r in enumerate(kw):
            if cur and r[0] - kw[i - 1][0] > MAX_GAP:
                out.append(cur)
                cur = []
            cur.append((r[0], r[index]))
        return out + [cur] if cur else out

    d = ImageDraw.Draw(img)
    # Gridlines and the zero line.
    v = lo
    while v <= hi + 1e-9:
        d.line([(LEFT * S, yp(v)), ((W - RIGHT) * S, yp(v))], fill=_rgb(AXIS if abs(v) < 1e-9 else GRIDLINE), width=S)
        v += step
    for pct in (0, 50, 100):
        d.line([(LEFT * S, yb(pct)), ((W - RIGHT) * S, yb(pct))], fill=_rgb(AXIS if pct == 0 else GRIDLINE), width=S)

    # Light fills under house load and grid, then the lines on top.
    fill = Image.new("RGBA", img.size, (0, 0, 0, 0))
    fd = ImageDraw.Draw(fill)
    for index, colour in ((4, LOAD), (2, GRID_C)):
        for run in runs(index):
            if len(run) > 1:
                fd.polygon([(x(run[0][0]), yp(0))] + [(x(t), yp(v)) for t, v in run] + [(x(run[-1][0]), yp(0))], fill=_rgb(colour, 34))
    for run in runs(5):
        if len(run) > 1:
            fd.polygon([(x(run[0][0]), yb(0))] + [(x(t), yb(v)) for t, v in run] + [(x(run[-1][0]), yb(0))], fill=_rgb(BATTERY, 46))
    img = Image.alpha_composite(img, fill)
    d = ImageDraw.Draw(img)
    for index, colour in ((1, SOLAR), (2, GRID_C), (3, BATTERY), (4, LOAD)):
        for run in runs(index):
            if len(run) > 1:
                d.line([(x(t), yp(v)) for t, v in run], fill=_rgb(colour), width=2 * S, joint="curve")
    for run in runs(5):
        if len(run) > 1:
            d.line([(x(t), yb(v)) for t, v in run], fill=_rgb(BATTERY), width=2 * S, joint="curve")

    img = img.resize((W * 2, H * 2), Image.LANCZOS).convert("RGB")
    d = ImageDraw.Draw(img)
    font = ImageFont.load_default(size=22)
    k = 2

    def label(text, right, y):
        d.text((right, y), text, fill=INK2, font=font, anchor="rm")

    v = lo
    while v <= hi + 1e-9:
        label(f"{v:g}", (LEFT - 6) * k, yp(v) / S * k)
        v += step
    d.text((0, 0), "kW", fill=INK2, font=font, anchor="la")
    for pct in (0, 50, 100):
        label(f"{pct}%", (LEFT - 6) * k, yb(pct) / S * k)
    for bottom in (P_BOT, B_BOT):
        for hour in range(0, 24, 3):
            t = start + timedelta(hours=hour)
            d.text((x(t) / S * k, (bottom + 6) * k), f"{hour:02d}:00", fill=INK2, font=font, anchor="la")
    out = io.BytesIO()
    img.save(out, "PNG", optimize=True)
    return out.getvalue()


# ---------- Heating: room and target temperature per zone, with when each was calling for heat ----------

ZONE_COLOURS = (GRID_C, LOAD, BATTERY)      # one hue per zone, from the same validated set
WATER_COLOUR = SOLAR
T_TOP, T_BOT = 10, 196      # temperature panel
STRIP_TOP, STRIP_H, STRIP_GAP = 226, 12, 6


def heating_series(view):
    """(label, colour) for each line and strip, in the order they are drawn."""
    zones = [(z["label"], ZONE_COLOURS[i % len(ZONE_COLOURS)]) for i, z in enumerate(view["zones"])]
    return zones + [(w["label"], WATER_COLOUR) for w in view["water"]]


def render_heating(view, tz):
    """view: heating.day_view(). Step lines for each zone's room temperature (solid) and target
    (dashed), on one temperature axis, with a strip per zone and for hot water showing when it was on.
    Returns PNG bytes."""
    day = view["day"]
    start = datetime(day.year, day.month, day.day, tzinfo=tz)
    temps = [v for z in view["zones"] for _, _, _, c, t in z["pieces"] for v in (c, t) if v is not None]
    if not temps:
        return None
    step = 1 if max(temps) - min(temps) <= 5 else 2
    lo, hi = math.floor(min(temps) / step) * step, math.ceil(max(temps) / step) * step
    hi = hi if hi > lo else lo + step
    strips = len(view["zones"]) + len(view["water"])
    height = STRIP_TOP + strips * (STRIP_H + STRIP_GAP) + 4

    img = Image.new("RGBA", (W * S, height * S), (255, 255, 255, 255))
    d = ImageDraw.Draw(img)
    x = lambda t: (LEFT + (W - LEFT - RIGHT) * (t - start).total_seconds() / 86400) * S
    y = lambda v: (T_BOT - (T_BOT - T_TOP) * (v - lo) / (hi - lo)) * S

    v = lo
    while v <= hi + 1e-9:
        d.line([(LEFT * S, y(v)), ((W - RIGHT) * S, y(v))], fill=_rgb(AXIS if v == lo else GRIDLINE), width=S)
        v += step

    def steps(pieces, index):
        """Runs of (x0, x1, value), each run unbroken in time."""
        out, cur = [], []
        for s, e, *rest in pieces:
            value = rest[index]
            if value is None or (cur and x(s) - cur[-1][1] > S):
                if cur:
                    out.append(cur)
                cur = []
            if value is not None and cur and cur[-1][2] == value:
                cur[-1] = (cur[-1][0], x(e), value)        # same value carried on: one longer step
            elif value is not None:
                cur.append((x(s), x(e), value))
        return out + [cur] if cur else out

    def dashes(x0, x1, yy, colour, width):
        a = x0
        while a < x1:
            d.line([(a, yy), (min(a + 5 * S, x1), yy)], fill=colour, width=width)
            a += 9 * S

    series = heating_series(view)
    for z, (_, colour) in zip(view["zones"], series):        # targets first, so room temperature sits on top
        for run in steps(z["pieces"], 2):
            for i, (x0, x1, value) in enumerate(run):
                dashes(x0, x1, y(value), _rgb(colour), int(1.5 * S))
                if i and run[i - 1][2] != value:
                    d.line([(x0, y(run[i - 1][2])), (x0, y(value))], fill=_rgb(colour), width=S)
    for z, (_, colour) in zip(view["zones"], series):
        for run in steps(z["pieces"], 1):
            pts = []
            for x0, x1, value in run:
                pts += [(x0, y(value)), (x1, y(value))]
            if len(pts) > 1:
                d.line(pts, fill=_rgb(colour), width=2 * S, joint="curve")

    on = [("heating",)] * len(view["zones"]) + [("on",)] * len(view["water"])
    for i, (item, (_, colour), states) in enumerate(zip(view["zones"] + view["water"], series, on)):
        top = (STRIP_TOP + i * (STRIP_H + STRIP_GAP)) * S
        d.rectangle([LEFT * S, top, (W - RIGHT) * S, top + STRIP_H * S], fill=_rgb("#f1f1f1"))
        for s, e, state, _, _ in item["pieces"]:
            if state in states:
                d.rectangle([x(s), top, max(x(e), x(s) + S), top + STRIP_H * S], fill=_rgb(colour))

    img = img.resize((W * 2, height * 2), Image.LANCZOS).convert("RGB")
    d = ImageDraw.Draw(img)
    font = ImageFont.load_default(size=22)
    k = 2
    v = lo
    while v <= hi + 1e-9:
        d.text(((LEFT - 6) * k, y(v) / S * k), f"{v:g}", fill=INK2, font=font, anchor="rm")
        v += step
    d.text((0, 0), "°C", fill=INK2, font=font, anchor="la")
    for hour in range(0, 24, 3):
        d.text((x(start + timedelta(hours=hour)) / S * k, (T_BOT + 6) * k), f"{hour:02d}:00", fill=INK2, font=font, anchor="la")
    out = io.BytesIO()
    img.save(out, "PNG", optimize=True)
    return out.getvalue()
