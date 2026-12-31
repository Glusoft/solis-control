"""Site settings, read from the .env file next to this script (see .env.example)."""
import os

from solis import load_env

HERE = os.path.dirname(os.path.abspath(__file__))
ENV = load_env(os.path.join(HERE, ".env"))

INVERTER_SN = ENV["SOLISINVERTERSN"]
STATION_ID = ENV.get("SOLISSTATIONID", "")
LAT, LON = float(ENV.get("LATITUDE") or 0), float(ENV.get("LONGITUDE") or 0)
FOLLOW_SMART_SLOTS = (ENV.get("FOLLOWSMARTSLOTS") or "").strip().lower() in ("1", "yes", "true", "on")
STANDARD_P = float(ENV.get("STANDARDRATEP") or 30.77)    # p/kWh, used only where Octopus's own figures are missing
CHEAP_P = float(ENV.get("CHEAPRATEP") or 5.23)


def _number(key, default, minimum):
    """A numeric setting; blank, unreadable or below the minimum gives the default."""
    try:
        v = float(ENV.get(key) or default)
        return v if minimum <= v < float("inf") else default
    except ValueError:
        return default


BATTERY_COUNT = int(_number("BATTERYCOUNT", 1, 1))
BATTERY_KWH = _number("BATTERYKWH", 4.8, 0.5)           # capacity of each battery
EXPORT_P = _number("EXPORTRATEP", 0, 0)                  # p/kWh paid for export; 0 = no export


def _clock(key, default):
    """A UK local time as "HH:MM"; blank or unreadable gives the default."""
    try:
        h, m = map(int, (ENV.get(key) or default).strip().split(":"))
        return f"{h:02d}:{m:02d}" if 0 <= h < 24 and 0 <= m < 60 else default
    except ValueError:
        return default


CHEAP_START, CHEAP_END = _clock("CHEAPSTART", "23:30"), _clock("CHEAPEND", "05:30")
if CHEAP_START == CHEAP_END:
    CHEAP_START, CHEAP_END = "23:30", "05:30"


def minutes(hhmm):
    return int(hhmm[:2]) * 60 + int(hhmm[3:5])


def in_cheap_window(t):
    """True if local time t falls in the cheap-rate window, which may run past midnight."""
    m, a, b = t.hour * 60 + t.minute, minutes(CHEAP_START), minutes(CHEAP_END)
    return a <= m < b if a < b else m >= a or m < b


# ---------- Heating, read from Home Assistant (optional) ----------

def _named(key):
    """'Label=entity_id, Label=entity_id' as a list of (label, entity id). A bare entity id is its own label."""
    out = []
    for part in (ENV.get(key) or "").split(","):
        label, _, entity = part.strip().rpartition("=")
        if entity.strip():
            out.append((label.strip() or entity.strip(), entity.strip()))
    return out


HA_URL = (ENV.get("HAURL") or "").strip().rstrip("/")
HA_TOKEN = (ENV.get("HATOKEN") or "").strip()
HA_ZONES = _named("HAHEATING")            # thermostats (climate entities)
HA_HOTWATER = _named("HAHOTWATER")        # on/off sensors
HA_OUTSIDE = (ENV.get("HAOUTSIDE") or "").strip()   # a weather entity, for the outside temperature
