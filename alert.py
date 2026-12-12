"""Email an alert when the car appears to be charging at the standard rate.

Run every 5 minutes. It alerts when the house load stays above THRESHOLD_KW for
two readings in a row, outside the 23:30-05:30 cheap window, while Octopus has
no smart-charge slot covering the present moment. One email per episode.

Usage:  python3 alert.py          # normal run
        python3 alert.py --test   # send a sample alert now, whatever the load
"""
import json, os, sys, time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from solis import load_env, call
from octo import gql, get_token
from report import send, FONT, INK, INK2
from config import INVERTER_SN, STANDARD_P, CHEAP_P
import db

LONDON = ZoneInfo("Europe/London")
THRESHOLD_KW = 6.0            # a 7 kW charger plus the house; cooking alone rarely holds this
NEEDED = 2                    # consecutive high readings before alerting
GIVE_UP_AFTER = 4             # alert anyway after this many high readings if Octopus can't be reached
STATE = os.path.join(HERE, "alert_state.json")
LOGFILE = os.path.join(HERE, "alert.log")

DEVICES = "query($a:String!){devices(accountNumber:$a){id name status{currentState}}}"
PLANNED = "query($d:String!){flexPlannedDispatches(deviceId:$d){start end type}}"

STATES = {
    "SMART_CONTROL_CAPABLE": "plugged in, no smart charge scheduled",
    "SMART_CONTROL_IN_PROGRESS": "smart charge scheduled or running",
    "SMART_CONTROL_NOT_AVAILABLE": "not available to Octopus (away, unplugged or disconnected)",
    "BOOSTING": "manual boost (bump) charge",
    "SMART_CONTROL_OFF": "smart control switched off",
    "LOST_CONNECTION": "Octopus has lost its connection",
}


def log(msg):
    with open(LOGFILE, "a") as f:
        f.write(f"{datetime.now().isoformat(timespec='seconds')} {msg}\n")
    db.log_action("alert", msg)
    print(msg)


def in_cheap_window(t):
    m = t.hour * 60 + t.minute
    return m >= 23 * 60 + 30 or m < 5 * 60 + 30


def octopus_view(env, now):
    """(smart slot covers now?, [(car name, state text)])"""
    tok = get_token(env)
    r = gql(DEVICES, {"a": env["OCTOPUSACCOUNT"]}, tok)
    if r.get("errors") or not r.get("data"):
        raise RuntimeError(json.dumps(r)[:200])
    covered, cars = False, []
    for d in r["data"]["devices"]:
        state = d["status"]["currentState"]
        cars.append((d["name"], STATES.get(state, state.replace("_", " ").lower())))
        p = gql(PLANNED, {"d": d["id"]}, tok)
        if p.get("errors") or not p.get("data") or p["data"]["flexPlannedDispatches"] is None:
            raise RuntimeError(json.dumps(p)[:200])
        for x in p["data"]["flexPlannedDispatches"]:
            s, e = datetime.fromisoformat(x["start"]), datetime.fromisoformat(x["end"])
            if x["type"] == "SMART" and s - timedelta(minutes=3) <= now <= e + timedelta(minutes=3):
                covered = True
    return covered, cars


def email(env, load_kw, since, cars, confirmed, test=False):
    extra = load_kw * (STANDARD_P - CHEAP_P)
    when = f"{since:%H:%M}"
    cars_txt = "\n".join(f"  {n}: {s}" for n, s in cars) or "  (Octopus could not be reached)"
    lead = (f"The house has been drawing {load_kw:.1f} kW since about {when}, and Octopus has no smart-charge slot running. "
            if confirmed else
            f"The house has been drawing {load_kw:.1f} kW since about {when}. Octopus could not be reached to check for a smart-charge slot. ")
    text = (("TEST ALERT. " if test else "") + lead +
            f"If this is a car, it is charging at the standard rate ({STANDARD_P:.1f}p/kWh, not {CHEAP_P:.1f}p), "
            f"costing about {extra:.0f}p more per hour than a smart charge.\n\n"
            f"What Octopus says about the cars:\n{cars_txt}\n\n"
            "To stop it: cancel the bump charge in the Octopus app, or unplug and let Octopus schedule it.\n")
    rows = "".join(f'<tr><td style="{FONT};font-size:14px;color:{INK};padding:4px 14px 4px 0">{n}</td>'
                   f'<td style="{FONT};font-size:14px;color:{INK2};padding:4px 0">{s}</td></tr>' for n, s in cars)
    html = (f'<div style="{FONT};color:{INK};max-width:560px">'
            f'<div style="font-size:20px;font-weight:700;margin-bottom:8px">{"TEST: " if test else ""}Possible car charging at standard rate</div>'
            f'<p style="font-size:14px;line-height:1.5">{lead}If this is a car, it is charging at the standard rate '
            f'(<b>{STANDARD_P:.1f}p/kWh</b>, not {CHEAP_P:.1f}p), costing about <b>{extra:.0f}p more per hour</b> than a smart charge.</p>'
            f'<table role="presentation" cellpadding="0" cellspacing="0">{rows}</table>'
            f'<p style="font-size:14px;line-height:1.5;color:{INK2}">To stop it: cancel the bump charge in the Octopus app, '
            f'or unplug and let Octopus schedule it.</p></div>')
    return send(env, ("TEST: " if test else "") + f"Car may be charging at standard rate ({load_kw:.1f} kW)", text, html)


def main():
    env = load_env(os.path.join(HERE, ".env"))
    now = datetime.now(timezone.utc)
    local = now.astimezone(LONDON)
    if "--test" in sys.argv:
        try:
            _, cars = octopus_view(env, now)
        except Exception:
            cars = []
        print("SendGrid status:", email(env, 7.4, local, cars, True, test=True))
        return
    state = json.load(open(STATE)) if os.path.exists(STATE) else {}
    d = call(env, "/v1/api/inverterDetail", {"sn": INVERTER_SN}).get("data") or {}
    stamp, load = d.get("dataTimestamp"), float(d.get("familyLoadPower") or 0)
    if not stamp or stamp == state.get("stamp"):
        return
    state["stamp"] = stamp
    high = load >= THRESHOLD_KW and not in_cheap_window(local)
    if not high:
        if state.get("count"):
            log(f"load back to {load:.1f} kW; episode over")
        state.update(count=0, alerted=False, since=None, was_covered=False)
    else:
        state["count"] = state.get("count", 0) + 1
        state["since"] = state.get("since") or local.isoformat(timespec="minutes")
        if state["count"] >= NEEDED and not state.get("alerted"):
            since = datetime.fromisoformat(state["since"])
            try:
                for attempt in range(3):          # Octopus often refuses the lookup on the half-hour, briefly
                    try:
                        covered, cars = octopus_view(env, now)
                        break
                    except Exception:
                        if attempt == 2:
                            raise
                        time.sleep(20)
                if covered:
                    log(f"load {load:.1f} kW but a smart-charge slot is running; no alert")
                    state["was_covered"] = True
                else:
                    log(f"ALERT load {load:.1f} kW, no smart slot; email status {email(env, load, since, cars, True)}")
                    state["alerted"] = True
            except Exception as e:
                if state.get("was_covered"):
                    log(f"load {load:.1f} kW; Octopus check failed ({e!r}) but this charge was a smart slot earlier; no alert")
                elif state["count"] >= GIVE_UP_AFTER:
                    log(f"ALERT (unconfirmed, {e!r}); email status {email(env, load, since, [], False)}")
                    state["alerted"] = True
                else:
                    log(f"load {load:.1f} kW; Octopus check failed ({e!r}), will retry")
    with open(STATE, "w") as f:
        json.dump(state, f)


if __name__ == "__main__":
    main()
