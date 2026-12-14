"""Seasonal battery profiles: the single source of truth for charge slot 1.

Each profile gives the overnight grid-charge window (UK local time) and the
charge level to reach. `python3 profiles.py` applies the profile for today's
date if the inverter differs, and records what it found in profile_state.json
(read by the controller and the daily email).

Usage:  python3 profiles.py            # check only: report what would change
        python3 profiles.py --live     # write changes to the inverter
        python3 profiles.py --show     # print the profile table
"""
import json, os, sys, time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from solis import load_env, call
from config import INVERTER_SN, BATTERY_COUNT, BATTERY_KWH, EXPORT_P, CHEAP_P, CHEAP_START, CHEAP_END
import db

LONDON = ZoneInfo("Europe/London")
CID_SLOT1_TIME, CID_SLOT1_SOC, CID_CLOCK, CID_MODE = 5946, 5928, 56, 636
FIXED = ((160, "force-charge level", "10"), (158, "discharge floor", "12"))   # checked in this order
SWITCH_BASE = 5916          # on/off switch of charge slot 1; the next eleven cids are the other slots
MODE_GRID_CHARGE = "33"    # self-use with grid charging allowed; without it the overnight slot does nothing
STATE = os.path.join(HERE, "profile_state.json")
LOGFILE = os.path.join(HERE, "profile.log")

FLOOR = int(FIXED[1][2])   # % the battery is never discharged below
DAY_KWH = 14.5             # what the house takes from the battery on a day with no solar
BASE_KWH = 4.8             # the battery size the targets in BASE were set for
# The battery is held full until this time, past the end of the cheap rate, so that a car still
# charging in the morning does not drain it. If the cheap rate ends later, the hold ends with it.
HOLD_UNTIL = max("08:00", CHEAP_END) if CHEAP_END <= "12:00" else CHEAP_END
CHARGE_LOSS = 0.9          # share of grid electricity put into the battery that comes back out

# months -> profile, for one 4.8 kWh battery and no export. Times are UK local time and follow the
# cheap-rate window in .env; "soc" is the
# overnight charge target (%). resolve() below adjusts the targets for the batteries and export
# rate given in .env, and PROFILES is the result.
BASE = {
    "Winter": dict(months=(11, 12, 1, 2), start=CHEAP_START, end=HOLD_UNTIL, soc=100,
                   why="little solar: fill overnight, hold through morning car charging"),
    "Spring": dict(months=(3, 4), start=CHEAP_START, end=HOLD_UNTIL, soc=100,
                   why="house still uses more than the sun gives: fill overnight, solar refills by day"),
    # needs_trial: until a one-night trial has been run and marked as passed
    # (python3 profiles.py --trial-passed), summer runs with the winter settings.
    "Summer": dict(months=(5, 6, 7, 8), start=CHEAP_START, end=CHEAP_END, soc=45, needs_trial=True,
                   why="enough for the morning; solar fills the rest"),
    "Autumn": dict(months=(9, 10), start=CHEAP_START, end=HOLD_UNTIL, soc=100,
                   why="house still uses more than the sun gives: fill overnight, solar refills by day"),
}


def resolve(count=BATTERY_COUNT, each_kwh=BATTERY_KWH, export_p=EXPORT_P, cheap_p=CHEAP_P):
    """BASE with the charge targets adjusted for the battery capacity and the export rate.

    Only the targets change, never the times. With no paid export, solar the battery has no room
    for is wasted, so a larger battery is charged to the same kWh as before (a lower %), leaving
    the rest for solar. When export pays more than a cheap-rate kWh costs after charging losses,
    room for solar is worth nothing: fill every night and let the solar go to the grid.
    """
    total = count * each_kwh
    usable = total * (100 - FLOOR) / 100
    pct = lambda kwh: max(FLOOR + 5, min(100, round(FLOOR + 100 * kwh / total)))
    out = {}
    for name, base in BASE.items():
        p = dict(base)
        if export_p > cheap_p / CHARGE_LOSS:
            if p["soc"] != 100:
                p.update(soc=100, why="export pays more than cheap-rate charging costs: fill overnight, sell the solar")
                p.pop("needs_trial", None)
        elif name == "Summer":
            p["soc"] = pct((p["soc"] - FLOOR) / 100 * BASE_KWH)     # the same kWh as on the base battery
        elif name != "Winter" and usable > DAY_KWH and pct(DAY_KWH) < 100:
            p.update(soc=pct(DAY_KWH), why="battery holds more than a day's use: charge a day's worth, leave the rest for solar")
        out[name] = p
    return out


PROFILES = resolve()


TRIAL = os.path.join(HERE, "profile_trial.json")          # {"night_of": "YYYY-MM-DD"}: run summer settings for one night
TRIAL_PASSED = os.path.join(HERE, "summer_trial_passed")  # exists once the trial has been checked and accepted


def profile_for(now):
    """Profile for this moment. A one-night trial runs from noon on its date to noon the next day."""
    try:
        night = datetime.strptime(json.load(open(TRIAL))["night_of"], "%Y-%m-%d").replace(hour=12, tzinfo=LONDON)
        if night <= now < night + timedelta(days=1):
            return "Trial of summer settings", dict(PROFILES["Summer"], why="one-night trial of the summer settings")
    except Exception:
        pass
    for name, p in PROFILES.items():
        if now.month in p["months"]:
            if p.get("needs_trial") and not os.path.exists(TRIAL_PASSED):
                return name, dict(PROFILES["Winter"], why="summer settings not yet trialled, so running the winter settings")
            return name, p
    raise ValueError("no profile for month")


def log(msg):
    line = f"{datetime.now().isoformat(timespec='seconds')} {msg}"
    print(line)
    with open(LOGFILE, "a") as f:
        f.write(line + "\n")
    db.log_action("profiles", msg)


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
    """Write once, then let the readback decide; a timed-out write is not resent."""
    try:
        call(env, "/v2/api/control", {"inverterSn": INVERTER_SN, "cid": str(cid), "value": value})
    except Exception as e:
        log(f"write cid {cid} raised {e!r}; checking by readback")
    time.sleep(5)
    return read_cid(env, cid) == value


def clock_offset(env):
    """Seconds the inverter clock is ahead of UK local time (handles drift and a missed BST change)."""
    before = datetime.now(LONDON).replace(tzinfo=None)
    msg = read_cid(env, CID_CLOCK)
    after = datetime.now(LONDON).replace(tzinfo=None)
    if not msg:
        return None
    inv = datetime.strptime(msg, "%Y-%m-%d %H:%M:%S")
    return round((inv - (before + (after - before) / 2)).total_seconds())


def slot_in_inverter_time(p, offset):
    """Slot string on the inverter's clock: start rounded up, end rounded down, so it never runs outside the window."""
    def shift(hhmm, up):
        t = datetime.strptime(hhmm, "%H:%M") + timedelta(seconds=offset)
        if up and t.second:
            t += timedelta(minutes=1)
        return t.strftime("%H:%M")
    return f"{shift(p['start'], True)}-{shift(p['end'], False)}"


def warn(env, was):
    """Email when the work mode had changed underneath us; that silently stops overnight charging."""
    try:
        from report import send
        text = (f"The inverter's work mode had changed to {was}, which switches off grid charging, so the overnight "
                f"charge would not have run. It has been set back to {MODE_GRID_CHARGE} (self-use, grid charging allowed).\n\n"
                "If you changed it on purpose in the Solis app, stop the automation putting it back by removing the "
                "profiles.py line from the crontab.")
        send(env, "Inverter work mode was changed; grid charging restored", text, "<p>" + text.replace("\n\n", "</p><p>") + "</p>")
    except (Exception, SystemExit) as e:
        log(f"could not send work-mode email: {e!r}")


def close_enough(have, want):
    """True if the inverter's slot is within a minute or two of the wanted one.

    One minute of slack the "wrong" way on each end: when the clock offset sits on a minute boundary the
    wanted slot flips between two values, and without the slack the guard would rewrite slot 1 each time.
    """
    try:
        mins = lambda x: int(x[:2]) * 60 + int(x[3:5])
        (hs, he), (ws, we) = (map(mins, v.split("-")) for v in (have, want))
        return (hs - ws + 1) % 1440 <= 3 and (we - he + 1) % 1440 <= 4
    except Exception:
        return False


def guard_switches(env, live):
    """Keep the on/off switches of charge slots 1 and 2 on; a slot with its switch off never runs.

    The twelve switches (cids 5916-5927: charge 1-6, discharge 1-6) share one register, so each
    write must carry the current state of all of them as a bitmask ("yuanzhi").
    """
    bits = [read_cid(env, SWITCH_BASE + i) for i in range(12)]
    if None in bits[:2]:
        log("could not read the charge-slot switches; not checked")
        return
    for i in (0, 1):
        if bits[i] == "1":
            continue
        if not live:
            log(f"CHECK ONLY: charge slot {i + 1} switch is off")
            continue
        if None in bits:
            log("could not read every slot switch; not changing any")
            return
        mask = sum(1 << n for n, b in enumerate(bits) if b == "1")
        try:
            call(env, "/v2/api/control", {"inverterSn": INVERTER_SN, "cid": str(SWITCH_BASE + i), "value": "1", "yuanzhi": str(mask)})
        except Exception as e:
            log(f"switch write raised {e!r}; checking by readback")
        time.sleep(5)
        if read_cid(env, SWITCH_BASE + i) == "1":
            bits[i] = "1"
            log(f"charge slot {i + 1} switch off -> on (had been switched off)")
        else:
            log(f"charge slot {i + 1} switch is off and the write did not take")


def load_state():
    try:
        return json.load(open(STATE))
    except Exception:
        return {}


def main():
    if "--show" in sys.argv:
        print(f"{BATTERY_COUNT} x {BATTERY_KWH:g} kWh battery, " + (f"export paid at {EXPORT_P:g}p/kWh" if EXPORT_P else "no export")
              + f", cheap rate {CHEAP_START}-{CHEAP_END}")
        for name, p in PROFILES.items():
            print(f"{name:<7} months {p['months']}  {p['start']}-{p['end']}  to {p['soc']}%  ({p['why']})")
        return
    if "--arm-trial" in sys.argv:
        night = sys.argv[sys.argv.index("--arm-trial") + 1]
        datetime.strptime(night, "%Y-%m-%d")
        json.dump({"night_of": night}, open(TRIAL, "w"))
        log(f"trial of summer settings armed for the night of {night}")
        return
    if "--trial-passed" in sys.argv:
        open(TRIAL_PASSED, "w").write(datetime.now(LONDON).isoformat(timespec="minutes"))
        log("summer trial marked as passed; summer settings will apply from May")
        return
    live = "--live" in sys.argv
    env = load_env(os.path.join(HERE, ".env"))
    name, p = profile_for(datetime.now(LONDON))
    offset = clock_offset(env)
    if offset is None:
        log("could not read the inverter clock; nothing checked")
        return
    want = {"slot": slot_in_inverter_time(p, offset), "soc": str(p["soc"]), "mode": MODE_GRID_CHARGE}
    have = {"slot": read_cid(env, CID_SLOT1_TIME), "soc": read_cid(env, CID_SLOT1_SOC), "mode": read_cid(env, CID_MODE)}
    if None in have.values():
        log("could not read slot 1 from the inverter; nothing checked")
        return
    if close_enough(have["slot"], want["slot"]):
        want["slot"] = have["slot"]        # within a couple of minutes: don't rewrite for clock jitter
    changed = []
    if have != want:
        if not live:
            log(f"CHECK ONLY: {name} wants {want}, inverter has {have}")
        else:
            if have["soc"] != want["soc"] and write_cid(env, CID_SLOT1_SOC, want["soc"]):
                changed.append(f"target {have['soc']}% -> {want['soc']}%")
                have["soc"] = want["soc"]
            if have["slot"] != want["slot"] and write_cid(env, CID_SLOT1_TIME, want["slot"]):
                changed.append(f"slot {have['slot']} -> {want['slot']}")
                have["slot"] = want["slot"]
            if have["mode"] != want["mode"]:
                was = have["mode"]
                if write_cid(env, CID_MODE, want["mode"]):
                    changed.append(f"work mode {was} -> {want['mode']} (grid charging had been switched off)")
                    have["mode"] = want["mode"]
                    warn(env, was)
            log(f"{name}: " + ("; ".join(changed) if changed else "writes did not take") )
    # Settings that are the same in every profile; put back quietly if something has changed them.
    for cid, label, value in FIXED:
        now_value = read_cid(env, cid)
        if now_value is not None and now_value != value:
            if not live:
                log(f"CHECK ONLY: {label} is {now_value}, should be {value}")
            elif write_cid(env, cid, value):
                log(f"{label} {now_value} -> {value} (had been changed)")
    guard_switches(env, live)
    state = dict(profile=name, start=p["start"], end=p["end"], soc=p["soc"], why=p["why"],
                 expected=want, inverter=have, matches=have == want, clock_offset=offset,
                 checked=datetime.now(LONDON).isoformat(timespec="minutes"))
    with open(STATE, "w") as f:
        json.dump(state, f, indent=1)
    if not changed:
        print(f"{name}: inverter {'matches' if have == want else 'DIFFERS'} ({have})")


if __name__ == "__main__":
    main()
