"""Heating measurements from Home Assistant, for the daily email. Optional and read-only.

Reads each thermostat's room temperature, target and whether it is calling for heat,
plus hot water on/off and the outside temperature, from Home Assistant's history and
keeps them in energy.db. Nothing here changes the heating.

Switched on by HAURL, HATOKEN and HAHEATING in .env (see .env.example).

Usage:  python3 heating.py          # fetch now and print the last few days
"""
import json, os, sys, urllib.parse, urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from config import HA_URL, HA_TOKEN, HA_ZONES, HA_HOTWATER, HA_OUTSIDE
import db

LONDON = ZoneInfo("Europe/London")
FIRST_FETCH_DAYS = 10        # Home Assistant keeps about ten days of history
FULL_DAY_H = 23.5            # a day with less than this recorded is shown as a part day
UNKNOWN = ("unavailable", "unknown", "", None)


def configured():
    return bool(HA_URL and HA_TOKEN and (HA_ZONES or HA_HOTWATER))


def entities():
    return [e for _, e in HA_ZONES + HA_HOTWATER] + ([HA_OUTSIDE] if HA_OUTSIDE else [])


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def fetch(start, end):
    """State history between two datetimes: one list per entity, oldest first."""
    q = urllib.parse.urlencode({"filter_entity_id": ",".join(entities()), "end_time": end.isoformat(),
                                "significant_changes_only": "0"})
    url = f"{HA_URL}/api/history/period/{urllib.parse.quote(start.isoformat())}?{q}"
    req = urllib.request.Request(url, headers={"Authorization": "Bearer " + HA_TOKEN})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read())


def rows(history):
    """History as (ts, entity, state, current, target) rows, leaving out repeats."""
    zones, outside = {e for _, e in HA_ZONES}, HA_OUTSIDE
    out = []
    for series in history:
        last = None
        for s in series:
            entity, attrs = s["entity_id"], s.get("attributes") or {}
            state = None if s.get("state") in UNKNOWN else s["state"]
            current = target = None
            if state is not None and entity in zones:
                state = attrs.get("hvac_action") or state
                current, target = _num(attrs.get("current_temperature")), _num(attrs.get("temperature"))
            elif state is not None and entity == outside:
                current = _num(attrs.get("temperature"))
            if (state, current, target) != last:
                ts = datetime.fromisoformat(s.get("last_updated") or s["last_changed"]).astimezone(timezone.utc)
                out.append((ts.isoformat(timespec="seconds"), entity, state, current, target))
                last = (state, current, target)
    return out


def collect(con, now=None):
    """Fetch recent history and store it. Returns the number of rows stored."""
    if not configured():
        return 0
    now = now or datetime.now(timezone.utc)
    days = 2 if db.get_meta(con, "heating_until") else FIRST_FETCH_DAYS
    midnight = datetime.combine(now.astimezone(LONDON).date(), datetime.min.time(), LONDON)
    found = rows(fetch(midnight - timedelta(days=days), now))
    con.executemany("INSERT OR REPLACE INTO heating_log VALUES (?,?,?,?,?)", found)
    db.set_meta(con, "heating_until", now.isoformat(timespec="seconds"))
    return len(found)


def timeline(con, entity, t0, t1):
    """What an entity was doing between two UTC datetimes: (start, end, state, current, target)
    pieces, each held until the next change. Time with nothing known is left out."""
    until = db.get_meta(con, "heating_until")
    t1 = min(t1, datetime.fromisoformat(until)) if until else t0
    a, b = t0.isoformat(timespec="seconds"), t1.isoformat(timespec="seconds")
    seed = con.execute("SELECT ts,state,current,target FROM heating_log WHERE entity=? AND ts<=? ORDER BY ts DESC LIMIT 1",
                       (entity, a)).fetchall()
    found = seed + con.execute("SELECT ts,state,current,target FROM heating_log WHERE entity=? AND ts>? AND ts<? ORDER BY ts",
                               (entity, a, b)).fetchall()
    out = []
    for i, (ts, state, current, target) in enumerate(found):
        start = max(datetime.fromisoformat(ts), t0)
        end = datetime.fromisoformat(found[i + 1][0]) if i + 1 < len(found) else t1
        if state is not None and end > start:
            out.append((start, end, state, current, target))
    return out


def _hours(pieces, states=None):
    return sum((e - s).total_seconds() for s, e, state, _, _ in pieces if states is None or state in states) / 3600


def _temps(pieces):
    known = [(s, e, c) for s, e, _, c, _ in pieces if c is not None]
    span = sum((e - s).total_seconds() for s, e, _ in known)
    if not span:
        return None
    return dict(mean=sum(c * (e - s).total_seconds() for s, e, c in known) / span,
                low=min(c for _, _, c in known), high=max(c for _, _, c in known))


def day_view(con, day):
    """One local day: for each zone and hot water, hours on and the pieces to draw. None if nothing is recorded."""
    t0 = datetime.combine(day, datetime.min.time(), LONDON).astimezone(timezone.utc)
    t1 = datetime.combine(day + timedelta(days=1), datetime.min.time(), LONDON).astimezone(timezone.utc)
    zones = []
    for label, entity in HA_ZONES:
        p = timeline(con, entity, t0, t1)
        zones.append(dict(label=label, pieces=p, on_h=_hours(p, ("heating",)), known_h=_hours(p), temp=_temps(p)))
    water = []
    for label, entity in HA_HOTWATER:
        p = timeline(con, entity, t0, t1)
        water.append(dict(label=label, pieces=p, on_h=_hours(p, ("on",)), known_h=_hours(p)))
    known = max([x["known_h"] for x in zones + water], default=0)
    if not known:
        return None
    outside = _temps(timeline(con, HA_OUTSIDE, t0, t1)) if HA_OUTSIDE else None
    return dict(day=day, zones=zones, water=water, outside=outside, known_h=known,
                partial=known < FULL_DAY_H * (t1 - t0).total_seconds() / 86400)


def recent(con, last, days=14):
    """day_view for each of the days up to and including `last` that has anything recorded, oldest first."""
    views = [day_view(con, last - timedelta(days=i)) for i in range(days - 1, -1, -1)]
    return [v for v in views if v]


if __name__ == "__main__":
    if not configured():
        sys.exit("Heating is not set up: HAURL, HATOKEN and HAHEATING are needed in .env")
    con = db.connect()
    print(collect(con), "rows stored")
    con.commit()
    for v in recent(con, datetime.now(LONDON).date(), 5):
        o = v["outside"]
        print(f"{v['day']:%a %d %b}{'*' if v['partial'] else ' '}",
              "  ".join(f"{x['label']} {x['on_h']:.1f} h" for x in v["zones"] + v["water"]),
              f"  outside {o['mean']:.1f}C" if o else "")
