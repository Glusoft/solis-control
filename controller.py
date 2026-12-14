"""Follow Octopus smart-charge slots with the house battery.

When Octopus is smart-charging a car outside the fixed overnight hold
(charge slot 1, set by profiles.py), set Solis charge slot 2 to cover that period so
the battery charges/holds on cheap power instead of discharging. When there is
no such slot, clear slot 2.

Run every 5 minutes from cron. Dry-run unless --live is given. Does nothing at all
unless FOLLOWSMARTSLOTS=1 is set in .env.
State is kept in controller_state.json; actions are logged to controller.log.
"""
import json, os, sys, time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from solis import load_env, call
from octo import gql, get_token
from config import INVERTER_SN, FOLLOW_SMART_SLOTS, CHEAP_START
import db

CID_SLOT2_TIME, CID_SLOT2_SOC, CID_SLOT2_CURRENT, CID_CLOCK = 5949, 5929, 5951, 56
SLOT2_SOC, SLOT2_CURRENT = "100", "50"
EMPTY = "00:00-00:00"
HOLD_FALLBACK = (CHEAP_START, "08:00")     # overnight hold (UK local) if no profile has been recorded yet
LEAD = timedelta(minutes=6)             # act on slots starting within this time
MIN_LENGTH = timedelta(minutes=5)
MAX_MANAGED_HOURS = 6.0                 # Octopus fair-use cap per 24 hours
CLOCK_TTL = 24 * 3600
LONDON = ZoneInfo("Europe/London")      # the inverter clock runs on UK local time
STATE = os.path.join(HERE, "controller_state.json")
LOGFILE = os.path.join(HERE, "controller.log")

DEVICES = "query($a:String!){devices(accountNumber:$a){id name}}"
PLANNED = "query($d:String!){flexPlannedDispatches(deviceId:$d){start end type}}"
COMPLETED = "query($a:String!){completedDispatches(accountNumber:$a){start end}}"


def log(msg):
    line = f"{datetime.now().isoformat(timespec='seconds')} {msg}"
    print(line)
    with open(LOGFILE, "a") as f:
        f.write(line + "\n")
    db.log_action("controller", msg)


def read_cid(env, cid):
    for _ in range(3):
        try:
            r = call(env, "/v2/api/atRead", {"inverterSn": INVERTER_SN, "cid": str(cid)})
            msg = (r.get("data") or {}).get("msg") if r.get("code") == "0" else None
            if msg and "error" not in msg.lower():     # the cloud sometimes answers "ERROR" for a failed read
                return msg
        except Exception:
            pass
        time.sleep(3)
    return None


def write_cid(env, cid, value):
    """Write then read back. A timed-out write is not resent; the readback decides."""
    try:
        call(env, "/v2/api/control", {"inverterSn": INVERTER_SN, "cid": str(cid), "value": value})
    except Exception as e:
        log(f"write cid {cid} raised {e!r}; checking by readback")
    time.sleep(5)
    return read_cid(env, cid) == value


def ask(query, variables, tok):
    r = gql(query, variables, tok)
    if r.get("errors") or not r.get("data"):
        raise RuntimeError(json.dumps(r)[:300])
    return r["data"]


def smart_blocks(env, now):
    """Merged SMART planned dispatch periods (UTC) plus hours already managed in the last 24h."""
    tok = get_token(env)
    acc = env["OCTOPUSACCOUNT"]
    spans = []
    for d in ask(DEVICES, {"a": acc}, tok)["devices"]:
        planned = ask(PLANNED, {"d": d["id"]}, tok)["flexPlannedDispatches"]
        if planned is None:
            raise RuntimeError(f"no planned-dispatch data for {d['name']}")
        for p in planned:
            if p["type"] == "SMART":
                spans.append((datetime.fromisoformat(p["start"]), datetime.fromisoformat(p["end"])))
    spans.sort()
    merged = []
    for s, e in spans:
        if merged and s <= merged[-1][1] + timedelta(minutes=1):
            merged[-1] = (merged[-1][0], max(merged[-1][1], e))
        else:
            merged.append((s, e))
    used = 0.0
    for c in ask(COMPLETED, {"a": acc}, tok)["completedDispatches"] or []:
        s, e = datetime.fromisoformat(c["start"]), datetime.fromisoformat(c["end"])
        s = max(s, now - timedelta(hours=24))
        if e > s:
            used += (min(e, now) - s).total_seconds() / 3600
    return merged, used


def clock_offset(env, state):
    """Seconds the inverter clock is ahead of real UK local time (cached)."""
    if time.time() - state.get("clock_checked", 0) < CLOCK_TTL and "clock_offset" in state:
        return state["clock_offset"]
    before = datetime.now(LONDON).replace(tzinfo=None)
    msg = read_cid(env, CID_CLOCK)
    after = datetime.now(LONDON).replace(tzinfo=None)
    if not msg:
        return state.get("clock_offset")
    inv = datetime.strptime(msg, "%Y-%m-%d %H:%M:%S")
    state["clock_offset"] = round((inv - (before + (after - before) / 2)).total_seconds())
    state["clock_checked"] = time.time()
    return state["clock_offset"]


def hold_window():
    """((start h, m), (end h, m)) of the overnight hold in UK local time, from the active profile."""
    start, end = HOLD_FALLBACK
    try:
        st = json.load(open(os.path.join(HERE, "profile_state.json")))
        start, end = st["start"], st["end"]
    except Exception:
        pass
    return tuple(map(int, start.split(":"))), tuple(map(int, end.split(":")))


def free_period(inv_now, shift):
    """(start, end) in inverter time of the current gap between overnight holds, or the next gap if a hold is running."""
    hold_start, hold_end = hold_window()
    day = inv_now.replace(second=0, microsecond=0)
    for d in (-1, 0, 1):
        lo = day.replace(hour=hold_end[0], minute=hold_end[1]) + timedelta(days=d) + shift
        hi = day.replace(hour=hold_start[0], minute=hold_start[1]) + timedelta(days=d) + shift
        if hi <= lo:              # the hold starts after midnight, so the gap runs into the next day
            hi += timedelta(days=1)
        if inv_now < hi:
            break
    return lo + timedelta(minutes=1), hi     # end is rounded down by the caller; slot 1 starts rounded up


def desired_slot(blocks, used_hours, now_utc, offset, have=None):
    """Slot 2 value in inverter clock time, or EMPTY. `have` is the slot now on the inverter."""
    if used_hours >= MAX_MANAGED_HOURS:
        return EMPTY, f"cap reached ({used_hours:.1f} h managed in last 24 h)"
    for s, e in blocks:
        if e <= now_utc or s > now_utc + LEAD:
            continue
        shift = timedelta(seconds=offset)
        inv_now = now_utc.astimezone(LONDON).replace(tzinfo=None) + shift
        s_inv = s.astimezone(LONDON).replace(tzinfo=None) + shift
        e_inv = e.astimezone(LONDON).replace(tzinfo=None) + shift
        # Slot 2 must stay clear of the overnight hold (slot 1), whose times come from the active profile.
        lo, hi = free_period(inv_now, shift)
        s_inv = max(s_inv, lo)
        e_inv = min(e_inv, hi)
        s_inv = (s_inv + timedelta(seconds=59)).replace(second=0, microsecond=0)  # start: round up
        e_inv = e_inv.replace(second=0, microsecond=0)                            # end: round down
        # Already running the slot for this smart charge and it ends at the right time: leave it alone.
        # Octopus moves the start forward every half-hour; rewriting or clearing the slot only opens
        # gaps in which the battery discharges into the car.
        if have and have != EMPTY and s <= now_utc and e_inv > inv_now:
            h_start, h_end = have.split("-")
            if h_end == f"{e_inv:%H:%M}" and h_start <= f"{inv_now:%H:%M}":
                return have, f"smart charge {s:%H:%M}-{e:%H:%M} UTC, slot already set"
        if e_inv - max(s_inv, inv_now) >= MIN_LENGTH:
            return f"{s_inv:%H:%M}-{e_inv:%H:%M}", f"smart charge {s:%H:%M}-{e:%H:%M} UTC"
    return EMPTY, "no smart charge outside the overnight hold"


def main():
    if not FOLLOW_SMART_SLOTS:
        return
    live = "--live" in sys.argv
    env = load_env(os.path.join(HERE, ".env"))
    state = json.load(open(STATE)) if os.path.exists(STATE) else {}
    now = datetime.now(timezone.utc)
    try:
        for attempt in range(3):          # Octopus often refuses the lookup on the half-hour, briefly
            try:
                blocks, used = smart_blocks(env, now)
                break
            except Exception:
                if attempt == 2:
                    raise
                time.sleep(25)
    except Exception as e:
        # Slots repeat daily, so a slot we set must not be left behind when we can't see the schedule.
        have = state.get("slot2")
        # But a slot still inside its own times is left to run: clearing it on one failed lookup lets
        # the battery discharge into the car. A later run clears it once its end time has passed.
        if have and have != EMPTY:
            inv_now = (now.astimezone(LONDON) + timedelta(seconds=state.get("clock_offset", 135))).strftime("%H:%M")
            h_start, h_end = have.split("-")
            if h_start <= inv_now < h_end:
                log(f"octopus error {e!r}; keeping slot 2 {have} until it ends")
                return
        if live and have != EMPTY:
            cleared = write_cid(env, CID_SLOT2_TIME, EMPTY)
            log(f"octopus error {e!r}; cleared slot 2: {cleared}")
            if cleared:
                state["slot2"] = EMPTY
            else:
                state.pop("slot2", None)
            with open(STATE, "w") as f:
                json.dump(state, f)
        else:
            log(f"octopus error {e!r}; slot 2 already empty, no action")
        return
    offset = clock_offset(env, state) if live else state.get("clock_offset", 135)
    if offset is None:
        log("could not read inverter clock; no action")
        return
    have = state.get("slot2")
    if have is None:
        have = read_cid(env, CID_SLOT2_TIME) if live else EMPTY
        if live and have is None:
            log("could not read slot 2 from the inverter; no action")
            return
        if live:
            state["slot2"] = have
    want, why = desired_slot(blocks, used, now, offset, have)
    if want != have:
        if not live:
            log(f"DRY RUN: would set slot 2 {have} -> {want} ({why})")
        else:
            if want != EMPTY and not state.get("slot2_prepared"):
                ok = write_cid(env, CID_SLOT2_SOC, SLOT2_SOC) and write_cid(env, CID_SLOT2_CURRENT, SLOT2_CURRENT)
                if not ok:
                    log("could not prepare slot 2 SOC/current; no action")
                    return
                state["slot2_prepared"] = True
            if write_cid(env, CID_SLOT2_TIME, want):
                log(f"slot 2 {have} -> {want} ({why})")
                state["slot2"] = want
            else:
                log(f"FAILED to set slot 2 to {want}; will retry next run")
                state.pop("slot2", None)   # force a fresh read next time
    with open(STATE, "w") as f:
        json.dump(state, f)


if __name__ == "__main__":
    main()
