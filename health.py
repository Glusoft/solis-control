"""Daily health check of the battery automation, for the daily email.

run(env, r) returns a list of (status, title, detail), status being "ok", "check"
or "problem". Every check is independent: one that cannot be completed reports
"check" with the reason rather than stopping the others.

Usage:  python3 health.py     # print the checks now
"""
import json, os, sys, time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from solis import load_env, call
from config import INVERTER_SN, STATION_ID, FOLLOW_SMART_SLOTS
import db

LONDON = ZoneInfo("Europe/London")
OK, CHECK, PROBLEM = "ok", "check", "problem"


def utc(t):
    return t.astimezone(timezone.utc).isoformat(timespec="seconds")


def hhmm(ts):
    return datetime.fromisoformat(ts).astimezone(LONDON).strftime("%H:%M")


def profile_state():
    return json.load(open(os.path.join(HERE, "profile_state.json")))


def overnight_charge(con, now):
    """Did the battery reach its target in the overnight window that ended most recently (or is running)?"""
    st = profile_state()
    h, m = map(int, st["start"].split(":"))
    start = now.replace(hour=h, minute=m, second=0, microsecond=0)
    if start > now:
        start -= timedelta(days=1)
    eh, em = map(int, st["end"].split(":"))
    end = start.replace(hour=eh, minute=em)
    if end <= start:
        end += timedelta(days=1)
    rows = con.execute("SELECT ts, soc, battery_w FROM inverter_5min WHERE ts >= ? AND ts <= ? AND soc IS NOT NULL ORDER BY ts",
                       (utc(start), utc(min(end, now)))).fetchall()
    title, target = f"Overnight charge ({start - timedelta(hours=12):%a} night)", float(st["soc"])
    if len(rows) < 6:
        return CHECK, title, "Too few inverter readings for last night to tell."
    first, peak = rows[0][1], max(r[1] for r in rows)
    began = next((r[0] for r in rows if (r[2] or 0) > 500), None)
    reached = next((r[0] for r in rows if r[1] >= target - 2), None)
    if reached:
        return OK, title, (f"Charged from {first:.0f}% to {peak:.0f}% (target {target:.0f}%), "
                           f"starting {hhmm(began) if began else 'on time'} and reaching it by {hhmm(reached)}.")
    if began is None:
        return PROBLEM, title, f"The battery did not charge. It stayed at {first:.0f}-{peak:.0f}%; target was {target:.0f}%."
    return PROBLEM, title, f"Charging started at {hhmm(began)} but only reached {peak:.0f}%; target was {target:.0f}%."


def settings(con, now):
    st = profile_state()
    age = (now - datetime.fromisoformat(st["checked"])).total_seconds() / 60
    title = "Inverter settings"
    if age > 45:
        return PROBLEM, title, f"Not checked for {age / 60:.1f} hours; the settings guard may have stopped."
    if not st["matches"]:
        return PROBLEM, title, f"Do not match the {st['profile']} profile: inverter has {st['inverter']}, expected {st['expected']}."
    return OK, title, f"Match the {st['profile']} profile (charge {st['start']}-{st['end']} to {st['soc']}%)."


def restored(con, now):
    """Times in the last 24 hours the guard had to put a setting back."""
    rows = con.execute("SELECT what FROM actions WHERE source='profiles' AND ts >= ? AND what LIKE '% -> %'",
                       (utc(now - timedelta(hours=24)),)).fetchall()
    title = "Settings changed by something else"
    if not rows:
        return OK, title, "None in the last 24 hours."
    mode = sum("work mode" in w for (w,) in rows)
    status = PROBLEM if mode else CHECK
    return status, title, (f"The guard put settings back {len(rows)} time(s) in the last 24 hours"
                           + (f", {mode} of them the work mode, which stops grid charging" if mode else "") + ".")


def solis_scheduler(env):
    title = "Solis cloud scheduling"
    if not STATION_ID:
        return None
    d = call(env, "/v1/api/stationDetail", {"id": STATION_ID}).get("data") or {}
    flag = d.get("touscdSwitch")
    if flag is None:
        return CHECK, title, "Could not read the setting from Solis."
    if str(flag) != "0":
        return PROBLEM, title, "Switched ON again. It overrides the inverter settings; ask Solis to turn it off."
    return OK, title, "Off."


def automation(con, now):
    """Each job leaves a file or a database row when it runs; report any that have gone quiet."""
    title, stale = "Scheduled jobs", []
    limits = (("smart-charge controller", "controller_state.json", 20), ("settings guard", "profile_state.json", 45),
              ("standard-rate alert", "alert_state.json", 45))
    for name, fname, limit in limits:
        if fname == "controller_state.json" and not FOLLOW_SMART_SLOTS:
            continue
        path = os.path.join(HERE, fname)
        age = (time.time() - os.path.getmtime(path)) / 60 if os.path.exists(path) else None
        if age is None or age > limit:
            stale.append(f"{name} ({'never ran' if age is None else f'last ran {age / 60:.1f} h ago'})")
    last = con.execute("SELECT max(ts) FROM inverter_5min").fetchone()[0]
    age = (now - datetime.fromisoformat(last)).total_seconds() / 60 if last else None
    if age is None or age > 60:
        stale.append(f"data collection ({'no data' if age is None else f'last reading {age / 60:.1f} h ago'})")
    if stale:
        return PROBLEM, title, "Not running: " + "; ".join(stale) + "."
    return OK, title, "All jobs have run in the last hour."


def octopus_lookups(con, now):
    if not FOLLOW_SMART_SLOTS:
        return None
    since = utc(now - timedelta(hours=24))
    fails = con.execute("SELECT count(*) FROM actions WHERE source='controller' AND ts >= ? AND what LIKE 'octopus error%'", (since,)).fetchone()[0]
    followed = con.execute("SELECT count(*) FROM actions WHERE source='controller' AND ts >= ? AND what LIKE 'slot 2 % -> %'", (since,)).fetchone()[0]
    title, pct = "Octopus smart-charge lookups", 100 * fails / 288
    extra = f" The battery slot was changed {followed} time(s) to follow daytime smart charges." if followed else ""
    if pct > 10:
        return CHECK, title, f"{fails} of about 288 lookups failed in the last 24 hours ({pct:.0f}%).{extra}"
    return OK, title, (f"{fails} of about 288 failed in the last 24 hours." if fails else "All worked in the last 24 hours.") + extra


def standard_rate_alerts(con, now):
    n = con.execute("SELECT count(*) FROM actions WHERE source='alert' AND ts >= ? AND what LIKE 'ALERT%'",
                    (utc(now - timedelta(hours=24)),)).fetchone()[0]
    title = "Car charging at standard rate"
    return (CHECK, title, f"{n} alert(s) sent in the last 24 hours.") if n else (OK, title, "No alerts in the last 24 hours.")


def collection_errors(con, now):
    n = con.execute("SELECT count(*) FROM actions WHERE source='collect' AND what='errors' AND ts >= ?",
                    (utc(now - timedelta(hours=24)),)).fetchone()[0]
    title = "Data collection"
    if n > 14:      # one run in ten
        return CHECK, title, f"{n} of about 144 runs had an error in the last 24 hours."
    return OK, title, f"{n} of about 144 runs had an error in the last 24 hours." if n else "No errors in the last 24 hours."


def octopus_data(r, now):
    title = "Octopus billing data"
    if r is None:
        return None
    y = r["e_days"].get(r["today"] - timedelta(days=1))
    gas_days = [d for d in r["g_days"]]
    notes = []
    if not y or y["n"] < 46:
        notes.append("yesterday's electricity is incomplete")
    if r.get("uncosted"):
        notes.append("some electricity has no costs yet")
    if gas_days and (r["today"] - max(gas_days)).days > 3:
        notes.append(f"gas is {(r['today'] - max(gas_days)).days} days behind")
    if notes:
        return CHECK, title, "; ".join(notes).capitalize() + "."
    return OK, title, "Yesterday's electricity is complete and costed" + (f"; gas is in up to {max(gas_days):%a %d %b}." if gas_days else ".")


def battery_health(env):
    title = "Battery health"
    soh = (call(env, "/v1/api/inverterDetail", {"sn": INVERTER_SN}).get("data") or {}).get("batteryHealthSoh")
    if soh is None:
        return CHECK, title, "Could not read it from the inverter."
    return (OK if float(soh) >= 80 else CHECK), title, f"{float(soh):.0f}% of its original capacity, as reported by the battery."


def run(env, r=None):
    now = datetime.now(LONDON)
    out = []
    try:
        con = db.connect()
    except Exception as e:
        return [(PROBLEM, "Health check", f"Could not open the database: {e!r}")]
    for name, fn in (("Overnight charge", lambda: overnight_charge(con, now)),
                     ("Inverter settings", lambda: settings(con, now)),
                     ("Settings changed by something else", lambda: restored(con, now)),
                     ("Solis cloud scheduling", lambda: solis_scheduler(env)),
                     ("Scheduled jobs", lambda: automation(con, now)),
                     ("Octopus smart-charge lookups", lambda: octopus_lookups(con, now)),
                     ("Car charging at standard rate", lambda: standard_rate_alerts(con, now)),
                     ("Data collection", lambda: collection_errors(con, now)),
                     ("Octopus billing data", lambda: octopus_data(r, now)),
                     ("Battery health", lambda: battery_health(env))):
        try:
            result = fn()
            if result:
                out.append(result)
        except Exception as e:
            out.append((CHECK, name, f"Could not be checked: {e!r}"[:160]))
    con.close()
    return out


def summary(checks):
    problems = sum(1 for s, _, _ in checks if s == PROBLEM)
    to_check = sum(1 for s, _, _ in checks if s == CHECK)
    if not problems and not to_check:
        return f"All {len(checks)} checks passed."
    parts = ([f"{problems} problem{'s' if problems != 1 else ''}"] if problems else []) + ([f"{to_check} to check"] if to_check else [])
    return f"{' and '.join(parts)}, out of {len(checks)} checks."


if __name__ == "__main__":
    checks = run(load_env(os.path.join(HERE, ".env")))
    print(summary(checks))
    for status, title, detail in checks:
        print(f"  [{status.upper():<7}] {title}: {detail}")
