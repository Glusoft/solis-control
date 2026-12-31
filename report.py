"""Daily energy cost report: electricity and gas for this week (Mon-today) and
month to date, with charts for the latest full day. Emails via SendGrid.

Costs are Octopus's estimates from its API, not a bill. Gas is only available per day.

.env keys used for email: SENDGRIDAPIKEY, SENDGRIDFROM (a SendGrid-verified sender),
SENDGRIDFROMNAME (optional display name), REPORTTO (addresses separated by | or ,).
Usage:  python3 report.py                  # print the text report
        python3 report.py --html out.html  # also save the HTML email to a file
        python3 report.py --send           # also email it
"""
import base64, json, os, re, sys, time, urllib.request
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from solis import load_env, call
from octo import gql, get_token, half_hourly
from config import INVERTER_SN, STANDARD_P as STD_P, CHEAP_P, in_cheap_window
import heating

LONDON = ZoneInfo("Europe/London")

# Chart colours (validated as colour-blind-safe together on white).
BLUE, ORANGE, AQUA, YELLOW = "#257de0", "#f47230", "#00b894", "#f2a600"
INK, INK2, GRID, AXIS, PAGE = "#191919", "#666666", "#e7e7e7", "#c2c2c2", "#f4f5f7"
FONT = "font-family:-apple-system,'Segoe UI',Helvetica,Arial,sans-serif"

GAS_DAILY = """query($a:String!,$s:DateTime!,$e:DateTime!,$m:String!){account(accountNumber:$a){properties{
 measurements(first:99,startAt:$s,endAt:$e,timezone:"Europe/London",utilityFilters:[{gasFilters:{
   readingFrequencyType:DAY_INTERVAL,marketSupplyPointId:$m}}]){
  edges{node{value ... on IntervalMeasurementType{startAt}
   metaData{statistics{type costInclTax{estimatedAmount}}}}}}}}}"""


# ---------- data ----------

def electricity(rows):
    """Per-day totals and per-day half-hour series from Octopus half-hourly rows."""
    days = defaultdict(lambda: defaultdict(float))
    slots = defaultdict(lambda: [dict(home_cheap=0.0, car=0.0, std=0.0) for _ in range(48)])
    for n in rows:
        start = datetime.fromisoformat(n["startAt"]).astimezone(LONDON)
        d = days[start.date()]
        slot = slots[start.date()][start.hour * 2 + start.minute // 30]
        d["kwh"] += float(n["value"])
        d["n"] += 1
        for s in n["metaData"]["statistics"] or []:
            pence = float((s.get("costInclTax") or {}).get("estimatedAmount") or 0)
            if s["type"] == "STANDING_CHARGE_COST":
                d["standing"] += pence
                continue
            label, kwh = s.get("label") or "", float(s.get("value") or 0)
            cheap, car = "Low" in label, label.startswith("EV")
            d["cheap_kwh" if cheap else "peak_kwh"] += kwh
            d["cheap_p" if cheap else "peak_p"] += pence
            if car:
                d["ev_kwh"] += kwh
                d["ev_p"] += pence
            slot["car" if (car and cheap) else "home_cheap" if cheap else "std"] += kwh
    for d in days.values():
        d["cost"] = d["cheap_p"] + d["peak_p"] + d["standing"]
    return days, slots


def gas(env, token, start, end):
    if not env.get("OCTOPUSGASMPRN"):
        return {}
    r = gql(GAS_DAILY, {"a": env["OCTOPUSACCOUNT"], "s": start, "e": end, "m": env["OCTOPUSGASMPRN"]}, token)
    days = {}
    for p in ((r.get("data") or {}).get("account") or {}).get("properties") or []:
        for e in p["measurements"]["edges"]:
            n = e["node"]
            day = datetime.fromisoformat(n["startAt"]).astimezone(LONDON).date()
            d = {"kwh": float(n["value"]), "standing": 0.0, "use_p": 0.0}
            for s in n["metaData"]["statistics"] or []:
                pence = float((s.get("costInclTax") or {}).get("estimatedAmount") or 0)
                d["standing" if s["type"] == "STANDING_CHARGE_COST" else "use_p"] += pence
            d["cost"] = d["standing"] + d["use_p"]
            days[day] = d
    return days


def battery_day(env, day):
    """Half-hour average battery charge (%) and solar output (kW) from the inverter."""
    try:
        r = call(env, "/v1/api/inverterDay", {"sn": INVERTER_SN, "money": "GBP", "time": f"{day:%Y-%m-%d}", "timeZone": 0})
        soc, pv, samples = defaultdict(list), defaultdict(list), []
        for x in r.get("data") or []:
            t = datetime.fromtimestamp(int(x["dataTimestamp"]) / 1000, LONDON)
            if t.date() != day:
                continue
            samples.append((t, float(x.get("batteryPower") or 0), float(x.get("batteryCapacitySoc") or 0),
                            -float(x.get("pSum") or 0)))
            i = t.hour * 2 + t.minute // 30
            soc[i].append(float(x.get("batteryCapacitySoc") or 0))
            pv[i].append(float(x.get("pac") or 0) / 1000)
        avg = lambda m: [sum(m[i]) / len(m[i]) if m[i] else 0 for i in range(48)]
        return (avg(soc), avg(pv), sorted(samples)) if soc else (None, None, [])
    except Exception:
        return None, None, []


def battery_events(samples):
    """Periods when the battery was charging: (start, end, kWh, soc from, soc to, source)."""
    runs, cur, last = [], [], None
    for i, (t, watts, soc, grid_in) in enumerate(samples):
        if watts > 150:
            if cur and (t - last) > timedelta(minutes=11):
                runs.append(cur)
                cur = []
            cur.append(i)
            last = t
    if cur:
        runs.append(cur)
    out = []
    for run in runs:
        a, b = run[0], min(run[-1] + 1, len(samples) - 1)
        kwh = sum((samples[i][1] if samples[i][1] > 0 else 0) * (samples[i + 1][0] - samples[i][0]).total_seconds() / 3.6e6
                  for i in range(a, b))
        if kwh < 0.5:   # ignore the inverter's small protective top-ups
            continue
        charge = sum(samples[i][1] for i in run) / len(run)
        grid = sum(max(samples[i][3], 0) for i in run) / len(run)
        out.append(dict(start=f"{samples[a][0]:%H:%M}", end=f"{samples[b][0]:%H:%M}", kwh=round(kwh, 2),
                        soc_from=round(samples[a][2]), soc_to=round(samples[b][2]),
                        source="grid" if grid >= 0.5 * charge else "solar"))
    return out


def car_events(slots):
    """Car charging periods from Octopus's half-hourly cost split."""
    out, cur = [], None
    hm = lambda i: f"{(i // 2) % 24:02d}:{'30' if i % 2 else '00'}"
    for i, s in enumerate(slots + [dict(car=0, std=0, home_cheap=0)]):
        kind = "smart" if s["car"] > 0.2 else "standard" if s["std"] >= 2.5 else None
        if cur and kind != cur["kind"]:
            cur["end"] = hm(i)
            cur["kwh"] = round(cur["kwh"], 2)
            out.append(cur)
            cur = None
        if kind and not cur:
            cur = dict(kind=kind, start=hm(i), kwh=0.0)
        if cur:
            cur["kwh"] += s["car"] if kind == "smart" else s["std"]
    return out


def store_events(day, events):
    """Keep each day's charging events in events.json next to this script."""
    path = os.path.join(HERE, "events.json")
    try:
        allev = json.load(open(path))
    except Exception:
        allev = {}
    allev[f"{day:%Y-%m-%d}"] = events
    with open(path, "w") as f:
        json.dump(allev, f, indent=1, sort_keys=True)


def total(days, first, last, keys):
    t = defaultdict(float)
    for day, d in days.items():
        if first <= day <= last:
            t["days"] += 1
            for k in keys:
                t[k] += d.get(k, 0)
    return t


EFFICIENCY = 0.95                # assumed loss each way between the grid side and the battery
IDLE_W = 120                     # battery power below this is the inverter's own standby draw, not use by the house
BKEYS = ("grid_kwh", "grid_p", "solar_kwh", "out_kwh", "out_p")


def battery_money(e_days, e_slots, first, last):
    """Per-day estimate of what charging the battery cost and what its output was worth.

    From the inverter's 5-minute readings in energy.db. Charging is counted as solar first (solar beyond
    what the house was using), the rest as grid, priced at that half-hour's rate. Output to the house is
    valued at the rate the grid would have charged in that half-hour. Returns {} if there is no data.
    """
    try:
        import db
        con = db.connect()
        a = datetime(first.year, first.month, first.day, tzinfo=LONDON).astimezone(timezone.utc).isoformat(timespec="seconds")
        b = (datetime(last.year, last.month, last.day, tzinfo=LONDON) + timedelta(days=1)).astimezone(timezone.utc).isoformat(timespec="seconds")
        rows = con.execute("SELECT ts, battery_w, load_w, grid_w, pv_w FROM inverter_5min WHERE ts >= ? AND ts < ? ORDER BY ts", (a, b)).fetchall()
        con.close()
    except Exception as e:
        print(f"battery costs not worked out: {e!r}")
        return {}
    tot = lambda k: sum(d.get(k, 0) for d in e_days.values())
    cheap = tot("cheap_p") / tot("cheap_kwh") if tot("cheap_kwh") > 1 else CHEAP_P
    std = tot("peak_p") / tot("peak_kwh") if tot("peak_kwh") > 1 else STD_P
    out = defaultdict(lambda: defaultdict(float))
    for i, (ts, bat, load, grid, pv) in enumerate(rows):
        t = datetime.fromisoformat(ts).astimezone(LONDON)
        nxt = datetime.fromisoformat(rows[i + 1][0]).astimezone(LONDON) if i + 1 < len(rows) else t + timedelta(minutes=5)
        hours = min((nxt - t).total_seconds(), 600) / 3600
        bat, load, pv = float(bat or 0), float(load or 0), float(pv or 0)
        slot = e_slots[t.date()][t.hour * 2 + t.minute // 30] if t.date() in e_slots else None
        if slot and slot["home_cheap"] + slot["car"] + slot["std"] > 0.01:
            rate = cheap if slot["home_cheap"] + slot["car"] >= slot["std"] else std
        else:      # nothing bought in that half-hour: go by the clock
            rate = cheap if in_cheap_window(t) else std
        d = out[t.date()]
        d["readings"] += 1
        d["direct_kwh"] += min(pv, load) * hours / 1000          # solar used by the house as it was generated
        d["direct_p"] += min(pv, load) * hours / 1000 * rate
        if abs(bat) < IDLE_W:
            continue
        if bat > 0:
            from_solar = min(bat, max(pv - load, 0))
            d["solar_kwh"] += from_solar * hours / 1000
            kwh = (bat - from_solar) * hours / 1000 / EFFICIENCY
            d["grid_kwh"] += kwh
            d["grid_p"] += kwh * rate
        else:
            kwh = -bat * hours / 1000 * EFFICIENCY
            d["out_kwh"] += kwh
            d["out_p"] += kwh * rate
    return out


SOLAR_FIRST_KWH = 3.3     # solar the house uses directly on a day before any is left over for the battery
CALIBRATION_DAYS = 60     # days used to scale the daily-totals model to the 5-minute figures


def year_view(today):
    """Per month for the last twelve: what electricity cost, and estimates of what solar and the battery saved.

    From energy.db. Each kWh the house did not buy is credited once, to solar or to the battery:
      solar    solar the house used as it was generated
      battery  what the battery supplied, less what charging it from the grid cost (stored solar counts here)
    Days with 5-minute inverter readings are worked out by battery_money, as in the email's battery card.
    Earlier days have only the inverter's daily totals, which do not say where the battery's charge came from
    or when it was used. For those a simple model is used (solar beyond SOLAR_FIRST_KWH a day goes to the
    battery; charging at the cheap rate, use at the standard rate) and then scaled by how far that model was
    from the measured figures over the first CALIBRATION_DAYS days that have both. Months that rely on it are
    marked rough. Returns [] if there is no data.
    """
    try:
        import db
        con = db.connect()
        elec = con.execute("SELECT start, home_cheap_kwh, ev_cheap_kwh, std_kwh, cost_p, standing_p FROM elec_halfhour "
                           "WHERE cost_p IS NOT NULL ORDER BY start").fetchall()
        inv = {r[0]: [float(x or 0) for x in r[1:]] for r in con.execute(
            "SELECT day, pv_kwh, export_kwh, bat_charge_kwh, bat_discharge_kwh FROM inverter_daily")}
        first5 = con.execute("SELECT MIN(ts) FROM inverter_5min").fetchone()[0]
        con.close()
    except Exception as e:
        print(f"yearly view not worked out: {e!r}")
        return []
    months = defaultdict(lambda: defaultdict(float))
    e_days = defaultdict(lambda: defaultdict(float))
    e_slots = defaultdict(lambda: [dict(home_cheap=0.0, car=0.0, std=0.0) for _ in range(48)])
    for start, home, car, std_kwh, cost, standing in elec:
        t = datetime.fromisoformat(start).astimezone(LONDON)
        m, d, slot = months[(t.year, t.month)], e_days[t.date()], e_slots[t.date()][t.hour * 2 + t.minute // 30]
        m["paid_p"] += cost + (standing or 0)
        m["kwh"] += home + car + std_kwh
        slot["home_cheap"] += home
        slot["car"] += car
        slot["std"] += std_kwh
        for x in (m, d):
            if home + car > 0.01 and std_kwh < 0.01:       # half-hours wholly at one rate give the rates
                x["cheap_kwh"] += home + car
                x["cheap_p"] += cost
            elif std_kwh > 0.01 and home + car < 0.01:
                x["peak_kwh"] += std_kwh
                x["peak_p"] += cost
    measured = {}
    if first5:
        since = datetime.fromisoformat(first5).astimezone(LONDON).date()
        recent = {d: v for d, v in e_days.items() if d >= since}
        measured = {d: v for d, v in battery_money(recent, e_slots, since, today).items() if v["readings"] >= 144}      # at least half a day of readings

    def model(d):
        """(solar saving, battery saving) in pence for one day, from the inverter's daily totals."""
        x, m = e_days[d], months[(d.year, d.month)]
        std = x["peak_p"] / x["peak_kwh"] if x["peak_kwh"] > 0.5 else m["peak_p"] / m["peak_kwh"] if m["peak_kwh"] > 1 else STD_P
        cheap = x["cheap_p"] / x["cheap_kwh"] if x["cheap_kwh"] > 0.2 else std     # a flat-rate day has no cheap rate
        pv, export, charge, discharge = inv.get(d.isoformat(), (0, 0, 0, 0))
        used = max(pv - export, 0)
        to_battery = min(charge, max(used - SOLAR_FIRST_KWH, 0))
        return (used - to_battery) * std, discharge * std - (charge - to_battery) * cheap

    both = sorted(d for d in measured if d in e_days)[:CALIBRATION_DAYS]
    scale = [1.0, 1.0]
    if len(both) >= 14:
        got = (sum(measured[d]["direct_p"] for d in both), sum(measured[d]["out_p"] - measured[d]["grid_p"] for d in both))
        for k in (0, 1):
            modelled = sum(model(d)[k] for d in both)
            scale[k] = got[k] / modelled if modelled > 0 else 1.0
    out = []
    for i in range(11, -1, -1):
        y, mo = (today.year * 12 + today.month - 1 - i) // 12, (today.year * 12 + today.month - 1 - i) % 12 + 1
        m = months.get((y, mo))
        if not m:
            continue
        mdays = [d for d in e_days if (d.year, d.month) == (y, mo)]
        solar_p = battery_p = 0.0
        rough = 0
        for d in mdays:
            if d in measured:
                solar_p += measured[d]["direct_p"]
                battery_p += measured[d]["out_p"] - measured[d]["grid_p"]
            else:
                s, b = model(d)
                solar_p += s * scale[0]
                battery_p += b * scale[1]
                rough += 1
        last_day = (datetime(y + mo // 12, mo % 12 + 1, 1) - timedelta(days=1)).day
        out.append(dict(month=datetime(y, mo, 1).date(), paid_p=m["paid_p"], solar_p=solar_p, battery_p=battery_p, kwh=m["kwh"],
                        partial=len(mdays) < last_day, rough=rough > len(mdays) / 2, scale=scale))
    return out


RETRIES, RETRY_WAIT = 24, 600      # wait up to four hours for Octopus to publish and cost yesterday


def heating_view(today):
    """The latest day of heating in detail and the last 14 days in brief, from energy.db.
    None if heating is not set up or nothing is recorded yet."""
    if not (heating.HA_ZONES or heating.HA_HOTWATER):
        return None
    try:
        import db
        con = db.connect()
        days = heating.recent(con, today - timedelta(days=1), 14)
        con.close()
    except Exception as e:
        print(f"heating not read: {e!r}")
        return None
    if not days:
        return None
    h = dict(days=days, focus=days[-1], png=None, series=[])
    try:
        import daychart
        h["series"] = daychart.heating_series(h["focus"])
        h["png"] = daychart.render_heating(h["focus"], LONDON)
    except Exception as e:
        print(f"heating chart not drawn: {e!r}")
    return h


def hm(hours):
    m = round(hours * 60)
    return f"{m // 60} h {m % 60:02d} min" if m >= 60 else f"{m} min"


def build(env):
    today = datetime.now(LONDON).date()
    month_start = today.replace(day=1)
    week_start = today - timedelta(days=today.weekday())
    start = min(month_start, week_start, today - timedelta(days=14))
    s_iso = datetime(start.year, start.month, start.day, tzinfo=LONDON).isoformat()
    e_iso = (datetime(today.year, today.month, today.day, tzinfo=LONDON) + timedelta(days=1)).isoformat()
    # Octopus sometimes returns the readings before it has costed them (kWh but no rate split).
    # When sending, wait and retry rather than email blanks.
    for attempt in range(RETRIES + 1):
        tok = get_token(env)
        e_days, e_slots = electricity(half_hourly(env, tok, s_iso, e_iso))
        uncosted = [d for d, v in e_days.items() if v["n"] >= 46 and v["kwh"] > 0.5 and v["cheap_kwh"] + v["peak_kwh"] == 0]
        yesterday = e_days.get(today - timedelta(days=1))
        ready = not uncosted and yesterday is not None and yesterday["n"] >= 46
        if ready or "--send" not in sys.argv or attempt == RETRIES:
            break
        print(f"Octopus does not have yesterday complete and costed yet; retrying in {RETRY_WAIT // 60} min", flush=True)
        time.sleep(RETRY_WAIT)
    g_days = gas(env, tok, s_iso, e_iso)
    full = [d for d, v in e_days.items() if v["n"] >= 46]
    focus = max(full) if full else None
    soc, pv, samples = battery_day(env, focus) if focus else (None, None, [])
    events = dict(car=car_events(e_slots[focus]), battery=battery_events(samples)) if focus else dict(car=[], battery=[])
    if focus:
        store_events(focus, events)
    chart = power_chart(env, focus) if focus else None
    b_days = battery_money(e_days, e_slots, start, today)
    year = year_view(today)
    r = dict(events=events, today=today, week_start=week_start, month_start=month_start, start=start,
             e_days=e_days, e_slots=e_slots, g_days=g_days, focus=focus, soc=soc, pv=pv, uncosted=bool(uncosted), chart=chart, b_days=b_days, year=year,
             heat=heating_view(today))
    try:
        import health
        r["health"] = health.run(env, r)
        r["health_summary"] = health.summary(r["health"])
    except Exception as e:
        r["health"], r["health_summary"] = [("problem", "Health check", f"Could not run: {e!r}"[:160])], "The health check could not run."
    return r


def periods(r):
    ekeys = ("kwh", "cheap_kwh", "peak_kwh", "cheap_p", "peak_p", "standing", "ev_kwh", "ev_p", "cost")
    out = []
    for title, first in ((f"This week (from {r['week_start']:%a %d %b})", r["week_start"]),
                         (f"This month ({r['month_start']:%B})", r["month_start"])):
        e = total(r["e_days"], first, r["today"], ekeys)
        g = total(r["g_days"], first, r["today"], ("kwh", "cost", "standing"))
        e["battery"] = total(r["b_days"], first, r["today"], BKEYS)
        out.append((title, e, g))
    return out


def profile_line():
    """One line describing the active seasonal profile, as last checked against the inverter."""
    try:
        st = json.load(open(os.path.join(HERE, "profile_state.json")))
        checked = datetime.fromisoformat(st["checked"])
        ok = "inverter matches" if st.get("matches") else "INVERTER DOES NOT MATCH: " + json.dumps(st.get("inverter"))
        return (f"Battery profile: {st['profile']}. Overnight charge {st['start']}-{st['end']} to {st['soc']}% "
                f"({st['why']}). Checked {checked:%a %H:%M}: {ok}.")
    except Exception:
        return "Battery profile: not recorded yet."


# status -> (label, badge colour, label colour). The label carries the meaning; colour only reinforces it.
HEALTH_LABEL = {"ok": ("OK", "#0aac23", "#ffffff"), "check": ("Check", "#fbb315", "#0b0b0b"), "problem": ("Problem", "#dc3c3d", "#ffffff")}


def money(p):
    return f"{'-' if p <= -0.5 else ''}£{abs(p) / 100:,.2f}"


def event_rows(ev):
    rows = []
    for c in ev["car"]:
        if c["kind"] == "smart":
            rows.append((c["start"], f"{c['start']}-{c['end']}", "Car, smart charge", f"{c['kwh']:.1f} kWh", "cheap rate"))
        else:
            rows.append((c["start"], f"{c['start']}-{c['end']}", "Heavy use (over 5 kW)", f"{c['kwh']:.1f} kWh", "STANDARD rate"))
    for b in ev["battery"]:
        rows.append((b["start"], f"{b['start']}-{b['end']}", f"Battery charged from {b['source']}", f"{b['kwh']:.1f} kWh",
                     f"{b['soc_from']}% to {b['soc_to']}%"))
    rows.sort()
    return [x[1:] for x in rows] or [("-", "No charging events", "", "")]


# ---------- plain text ----------

def as_text(r):
    out = [f"Energy costs as of {r['today']:%a %d %b %Y}", profile_line(), "", f"Health check: {r['health_summary']}"]
    out += [f"  [{HEALTH_LABEL[s][0]:<7}] {title}: {detail}" for s, title, detail in r["health"]]
    f = r["focus"]
    if f:
        e, g = r["e_days"][f], r["g_days"].get(f)
        out.append(f"Latest full day, {f:%a %d %b}: electricity {money(e['cost'])} ({e['kwh']:.1f} kWh), "
                   + (f"gas {money(g['cost'])} ({g['kwh']:.1f} kWh)" if g else "gas not in yet"))
    out.append("")
    if f:
        out.append(f"Charging events, {f:%a %d %b}")
        for when, what, energy, detail in event_rows(r["events"]):
            out.append(f"  {when:<14}{what:<34}{energy:>9}  {detail}")
        out.append("")
    for title, e, g in periods(r):
        share = 100 * e["cheap_kwh"] / e["kwh"] if e["kwh"] else 0
        out += [title,
                f"  {'Total':<32}{money(e['cost'] + g['cost'])}",
                f"  {'Electricity':<32}{money(e['cost'])}  ({e['kwh']:.1f} kWh, {share:.0f}% at cheap rate)",
                f"  {'  cheap rate':<32}{money(e['cheap_p'])}  ({e['cheap_kwh']:.1f} kWh)",
                f"  {'  standard rate':<32}{money(e['peak_p'])}  ({e['peak_kwh']:.1f} kWh)",
                f"  {'  of which car charging':<32}{money(e['ev_p'])}  ({e['ev_kwh']:.1f} kWh)",
                f"  {'  of which battery charging':<32}{money(e['battery']['grid_p'])}  ({e['battery']['grid_kwh']:.1f} kWh)",
                f"  {'Battery saving (estimate)':<32}{money(e['battery']['out_p'] - e['battery']['grid_p'])}  "
                f"(supplied {e['battery']['out_kwh']:.1f} kWh worth {money(e['battery']['out_p'])})",
                f"  {'Gas':<32}{money(g['cost'])}  ({g['kwh']:.1f} kWh, {g['days']:.0f} days of data)", ""]
    h = r.get("heat")
    if h:
        f = h["focus"]
        o = f["outside"]
        out.append(f"Heating, {f['day']:%a %d %b}" + (" (part day)" if f["partial"] else "")
                   + (f". Outside averaged {o['mean']:.1f}C ({o['low']:.1f} to {o['high']:.1f})." if o else ""))
        for z in f["zones"]:
            t = z["temp"]
            out.append(f"  {z['label']:<14}called for heat {hm(z['on_h']):<12}"
                       + (f"room {t['mean']:.1f}C ({t['low']:.1f} to {t['high']:.1f})" if t else ""))
        for w in f["water"]:
            out.append(f"  {w['label']:<14}scheduled on   {hm(w['on_h'])}")
        names = [x["label"] for x in f["zones"] + f["water"]]
        out += ["", "Heating by day: hours calling for heat (hot water: hours scheduled on); * = part day",
                f"{'Day':<12}{'outside':>8}" + "".join(f"{n[:11]:>12}" for n in names) + f"{'gas kWh':>9}"]
        for v in h["days"]:
            g = r["g_days"].get(v["day"])
            out.append(f"{v['day']:%a %d %b}{'*' if v['partial'] else ' '} "
                       + (f"{v['outside']['mean']:>7.1f}C" if v["outside"] else f"{'-':>8}")
                       + "".join(f"{x['on_h']:>12.1f}" for x in v["zones"] + v["water"])
                       + (f"{g['kwh']:>9.1f}" if g else f"{'-':>9}"))
        out.append("")
    if r.get("year"):
        out += ["Electricity by month: cost, and estimated savings from solar and the battery (* = part month, ~ = rough: from daily totals only)",
                f"{'Month':<10}{'paid':>10}{'solar':>10}{'battery':>10}{'without':>10}"]
        for m in r["year"]:
            out.append(f"{m['month']:%b %Y}{('*' if m['partial'] else '') + ('~' if m['rough'] else ''):<2}{money(m['paid_p']):>10}{money(m['solar_p']):>10}"
                       f"{money(m['battery_p']):>10}{money(m['paid_p'] + m['solar_p'] + m['battery_p']):>10}")
        tot = lambda k: sum(m[k] for m in r["year"])
        out += [f"{'Total':<10}{money(tot('paid_p')):>10}{money(tot('solar_p')):>10}{money(tot('battery_p')):>10}"
                f"{money(tot('paid_p') + tot('solar_p') + tot('battery_p')):>10}", ""]
    out.append(f"{'Day':<12}{'elec kWh':>9}{'cheap':>7}{'std':>7}{'elec':>8}{'gas kWh':>9}{'gas':>8}{'total':>8}")
    for d in sorted(set(r["e_days"]) | set(r["g_days"])):
        if d < min(r["month_start"], r["week_start"]):
            continue
        e, g = r["e_days"].get(d), r["g_days"].get(d)
        out.append(f"{d:%a %d %b}  "
                   + (f"{e['kwh']:>9.1f}{e['cheap_kwh']:>7.1f}{e['peak_kwh']:>7.1f}{money(e['cost']):>8}" if e else f"{'-':>9}{'-':>7}{'-':>7}{'-':>8}")
                   + (f"{g['kwh']:>9.1f}{money(g['cost']):>8}" if g else f"{'-':>9}{'-':>8}")
                   + f"{money((e or {}).get('cost', 0) + (g or {}).get('cost', 0)):>8}")
    return "\n".join(out)


# ---------- HTML email (tables and inline styles only, so it renders in mail clients) ----------

def power_chart(env, day):
    """PNG of the day's power flows and battery level from the inverter, or None if it can't be drawn."""
    try:
        import daychart
        r = call(env, "/v1/api/inverterDay", {"sn": INVERTER_SN, "money": "GBP", "time": f"{day:%Y-%m-%d}", "timeZone": 0})
        samples = []
        for x in r.get("data") or []:
            t = datetime.fromtimestamp(int(x["dataTimestamp"]) / 1000, LONDON)
            if t.date() == day:
                samples.append((t, float(x.get("pac") or 0), float(x.get("pSum") or 0), float(x.get("batteryPower") or 0),
                                float(x.get("familyLoadPower") or 0), float(x.get("batteryCapacitySoc") or 0)))
        if len(samples) < 12:
            return None
        socs = [s[5] for s in samples]
        return dict(png=daychart.render(samples, day), series=daychart.SERIES, soc_low=min(socs), soc_high=max(socs),
                    load_peak=max(s[4] for s in samples) / 1000, solar_peak=max(s[1] for s in samples) / 1000)
    except Exception as e:
        print(f"power chart not drawn: {e!r}")
        return None


def nice_max(v):
    for step in (0.5, 1, 2, 3, 4, 5, 6, 8, 10, 15, 20, 25, 30, 40, 50, 75, 100, 150, 200, 300, 500):
        if v <= step:
            return step
    return v


def columns(series, colours, top, unit, labels, height=120, value_fmt="{:g}", gap=1):
    """Stacked column chart. series: list of per-column lists (bottom segment first)."""
    n = len(series[0])
    cells = []
    for i in range(n):
        segs = []
        for s, colour in reversed(list(zip(series, colours))):   # emit top segment first
            px = round(height * min(s[i], top) / top) if top else 0
            if px >= 1:
                line = "border-top:2px solid #ffffff;" if segs else ""
                segs.append(f'<div style="height:{px}px;background:{colour};{line}font-size:0;line-height:0">&nbsp;</div>')
        cells.append(f'<td valign="bottom" style="padding:0 {gap}px;height:{height}px">{"".join(segs)}</td>')
    ticks = "".join(
        f'<td colspan="{span}" style="{FONT};font-size:11px;color:{INK2};padding-top:4px;text-align:{"center" if gap > 1 else "left"}">{text}</td>'
        for text, span in labels)
    axis = (f'<td valign="top" style="{FONT};font-size:11px;color:{INK2};padding-right:6px;text-align:right;white-space:nowrap">'
            f'{value_fmt.format(top)} {unit}</td>')
    return (f'<table role="presentation" cellpadding="0" cellspacing="0" width="100%" style="border-collapse:collapse;table-layout:fixed">'
            f'<tr><td width="52" valign="top" style="padding:0"><table role="presentation" cellpadding="0" cellspacing="0" width="100%"><tr>{axis}</tr>'
            f'<tr><td valign="bottom" style="{FONT};font-size:11px;color:{INK2};padding-right:6px;text-align:right;height:{height - 16}px">0</td></tr></table></td>'
            f'<td style="padding:0;border-top:1px solid {GRID};border-bottom:1px solid {AXIS}">'
            f'<table role="presentation" cellpadding="0" cellspacing="0" width="100%" style="table-layout:fixed"><tr>{"".join(cells)}</tr></table></td></tr>'
            f'<tr><td></td><td style="padding:0"><table role="presentation" cellpadding="0" cellspacing="0" width="100%" style="table-layout:fixed"><tr>{ticks}</tr></table></td></tr></table>')


def legend(items):
    return '<div style="margin:2px 0 10px">' + "".join(
        f'<span style="{FONT};font-size:12px;color:{INK2};white-space:nowrap;margin-right:14px">'
        f'<span style="display:inline-block;width:10px;height:10px;background:{c};border-radius:2px">&nbsp;</span>&nbsp;{t}</span>'
        for t, c in items) + "</div>"


def card(title, subtitle, body):
    return (f'<tr><td style="padding:0 0 14px"><table role="presentation" cellpadding="0" cellspacing="0" width="100%" '
            f'style="background:#ffffff;border-radius:10px"><tr><td style="padding:18px 20px">'
            f'<div style="{FONT};font-size:15px;font-weight:600;color:{INK}">{title}</div>'
            f'<div style="{FONT};font-size:12px;color:{INK2};margin:2px 0 12px">{subtitle}</div>{body}</td></tr></table></td></tr>')


def tiles(items):
    w = 100 // len(items)
    cells = "".join(
        f'<td width="{w}%" valign="top" style="padding:0 6px"><table role="presentation" cellpadding="0" cellspacing="0" width="100%" '
        f'style="background:#ffffff;border-radius:10px"><tr><td style="padding:14px 16px">'
        f'<div style="{FONT};font-size:12px;color:{INK2}">{label}</div>'
        f'<div style="{FONT};font-size:24px;font-weight:700;color:{INK};margin:2px 0">{value}</div>'
        f'<div style="{FONT};font-size:12px;color:{INK2}">{note}</div></td></tr></table></td>'
        for label, value, note in items)
    return f'<tr><td style="padding:0 0 14px"><table role="presentation" cellpadding="0" cellspacing="0" width="100%" style="margin:0 -6px"><tr>{cells}</tr></table></td></tr>'


HOURS = [(f"{h:02d}:00", 6) for h in range(0, 24, 3)]


CHART_CID = "daychart"
HEAT_CID = "heatchart"


def as_html(r, chart_src="cid:" + CHART_CID, heat_src="cid:" + HEAT_CID):
    f = r["focus"]
    parts = [f'<tr><td style="padding:4px 0 16px"><div style="{FONT};font-size:22px;font-weight:700;color:{INK}">Home energy</div>'
             f'<div style="{FONT};font-size:13px;color:{INK2}">{r["today"]:%A %d %B %Y}. Octopus estimates, not a bill.</div></td></tr>']
    parts.append(f'<tr><td style="padding:0 0 14px"><table role="presentation" cellpadding="0" cellspacing="0" width="100%" '
                 f'style="background:#ffffff;border-radius:10px"><tr><td style="{FONT};font-size:13px;color:{INK};padding:12px 16px">'
                 f'{profile_line()}</td></tr></table></td></tr>')
    order = {"problem": 0, "check": 1, "ok": 2}
    hrows = "".join(
        f'<tr><td valign="top" width="70" style="padding:6px 10px 6px 0;border-bottom:1px solid {GRID}">'
        f'<span style="{FONT};font-size:11px;font-weight:700;color:{HEALTH_LABEL[s][2]};background:{HEALTH_LABEL[s][1]};'
        f'padding:2px 7px;border-radius:9px;white-space:nowrap">{HEALTH_LABEL[s][0]}</span></td>'
        f'<td style="{FONT};font-size:13px;color:{INK};padding:6px 0;border-bottom:1px solid {GRID}"><b>{title}.</b> '
        f'<span style="color:{INK2}">{detail}</span></td></tr>'
        for s, title, detail in sorted(r["health"], key=lambda c: order[c[0]]))
    parts.append(card("Health check", r["health_summary"] + " Problems are listed first.",
                      f'<table role="presentation" cellpadding="0" cellspacing="0" width="100%">{hrows}</table>'))
    per = periods(r)
    tl = []
    if f:
        e, g = r["e_days"][f], r["g_days"].get(f)
        tl.append((f"{f:%a %d %b}", money(e["cost"] + (g["cost"] if g else 0)),
                   f"electricity {money(e['cost'])}, " + (f"gas {money(g['cost'])}" if g else "gas not in yet")))
    for (title, e, g), name in zip(per, ("This week", "This month")):
        tl.append((name, money(e["cost"] + g["cost"]), f"electricity {money(e['cost'])}, gas {money(g['cost'])}"))
    parts.append(tiles(tl))

    if f:
        sl, e = r["e_slots"][f], r["e_days"][f]
        series = [[s["home_cheap"] for s in sl], [s["car"] for s in sl], [s["std"] for s in sl]]
        top = nice_max(max(sum(v) for v in zip(*series)))
        share = 100 * e["cheap_kwh"] / e["kwh"] if e["kwh"] else 0
        parts.append(card(
            f"Electricity bought by half-hour, {f:%a %d %b}",
            f"Octopus meter readings. {e['kwh']:.1f} kWh from the grid, {share:.0f}% at the cheap rate. Cost {money(e['cost'])}.",
            legend([("Home, cheap rate", BLUE), ("Car, cheap rate", AQUA), ("Standard rate", ORANGE)])
            + columns(series, [BLUE, AQUA, ORANGE], top, "kWh", HOURS)))
        c = r.get("chart")
        if c:
            parts.append(card(
                f"Power through the day, {f:%a %d %b}",
                "Solis inverter readings, every 5 minutes. Grid below zero is power bought from the grid. "
                "Battery above zero is charging, below zero is discharging. "
                f"House load peaked at {c['load_peak']:.1f} kW, solar at {c['solar_peak']:.2f} kW.",
                legend(list(c["series"]))
                + f'<img src="{chart_src}" width="600" alt="Line chart of house load, grid, battery and solar power in kW, '
                  f'with the battery charge level below" style="display:block;width:100%;max-width:600px;height:auto;border:0">'
                + f'<div style="{FONT};font-size:12px;color:{INK2};margin-top:6px">Lower panel: battery charge level, '
                  f'low {c["soc_low"]:.0f}%, high {c["soc_high"]:.0f}%.</div>'))
        if r["soc"] and not c:
            parts.append(card(
                f"Battery charge level, {f:%a %d %b}",
                f"Solis inverter readings, half-hour average. Low {min(r['soc']):.0f}%, high {max(r['soc']):.0f}%.",
                columns([r["soc"]], [BLUE], 100, "%", HOURS, height=90)))
        if r["pv"] and max(r["pv"]) > 0.02 and not c:
            parts.append(card(
                f"Solar output, {f:%a %d %b}",
                f"Solis inverter readings, half-hour average, peaking at {max(r['pv']):.2f} kW.",
                columns([r["pv"]], [YELLOW], nice_max(max(r["pv"])), "kW", HOURS, height=70)))

    if f:
        etd = f'style="{FONT};font-size:13px;color:{INK};padding:6px 10px 6px 0;border-bottom:1px solid {GRID}"'
        enum = f'style="{FONT};font-size:13px;color:{INK};padding:6px 0 6px 10px;border-bottom:1px solid {GRID};text-align:right;white-space:nowrap"'
        rows = "".join(f"<tr><td {etd} width='96'>{when}</td><td {etd}>{what}</td><td {enum}>{energy}</td><td {enum}>{detail}</td></tr>"
                       for when, what, energy, detail in event_rows(r["events"]))
        parts.append(card(f"Charging events, {f:%a %d %b}",
                          "Car charging from Octopus's billing split; battery charging from the inverter.",
                          f'<table role="presentation" cellpadding="0" cellspacing="0" width="100%">{rows}</table>'))

    gd = [r["today"] - timedelta(days=i) for i in range(14, 0, -1)]
    gv = [r["g_days"].get(d, {}).get("cost", 0) / 100 for d in gd]
    if any(gv):
        missing = sum(1 for d in gd if d not in r["g_days"])
        parts.append(card(
            "Gas cost by day, last 14 days",
            "Octopus only provides gas per day." + (f" {missing} day(s) not in yet show as gaps." if missing else ""),
            columns([gv], [ORANGE], nice_max(max(gv)), "", [(f"{d:%a %d}", 2) for d in gd[::2]], height=90, value_fmt="£{:g}")))

    td = f'style="{FONT};font-size:13px;color:{INK};padding:6px 10px 6px 0;border-bottom:1px solid {GRID}"'
    num = f'style="{FONT};font-size:13px;color:{INK};padding:6px 0 6px 10px;border-bottom:1px solid {GRID};text-align:right;white-space:nowrap"'
    h = r.get("heat")
    if h:
        hf, o = h["focus"], h["focus"]["outside"]
        th = f'style="{FONT};font-size:12px;color:{INK2};padding:6px 0 6px 10px;border-bottom:1px solid {AXIS};text-align:right"'
        th_l = f'style="{FONT};font-size:12px;color:{INK2};padding:6px 10px 6px 0;border-bottom:1px solid {AXIS};text-align:left"'
        note = f'style="{FONT};font-size:12px;color:{INK2};margin-top:8px"'
        names = [x["label"] for x in hf["zones"] + hf["water"]]
        body = ""
        if h["png"]:
            body += (legend(h["series"])
                     + f'<img src="{heat_src}" width="600" alt="Step chart of room temperature and target for each heating zone, '
                       f'with bars below showing when each was on" style="display:block;width:100%;max-width:600px;height:auto;border:0">'
                     + f'<div {note}>Solid lines are room temperature, dashed lines the target. The bars underneath, top to bottom: '
                     + ", ".join(names) + ".</div>")
        rows = "".join(
            f"<tr><td {td}>{z['label']}</td><td {num}>{hm(z['on_h'])}</td>"
            + (f"<td {num}>{z['temp']['mean']:.1f}°C</td><td {num}>{z['temp']['low']:.1f} to {z['temp']['high']:.1f}°C</td>" if z["temp"]
               else f"<td {num}>-</td><td {num}>-</td>") + "</tr>" for z in hf["zones"])
        rows += "".join(f"<tr><td {td}>{w['label']} (scheduled on)</td><td {num}>{hm(w['on_h'])}</td><td {num}></td><td {num}></td></tr>"
                        for w in hf["water"])
        body += (f'<table role="presentation" cellpadding="0" cellspacing="0" width="100%" style="margin-top:10px">'
                 f"<tr><th {th_l}></th><th {th}>Calling for heat</th><th {th}>Room, average</th><th {th}>Room, range</th></tr>{rows}</table>")
        drows = ""
        for v in reversed(h["days"]):
            g = r["g_days"].get(v["day"])
            outside = f"{v['outside']['mean']:.1f}°C" if v["outside"] else "-"
            gas_kwh = f"{g['kwh']:.1f}" if g else "-"
            drows += (f"<tr><td {td}>{v['day']:%a %d %b}{' *' if v['partial'] else ''}</td>"
                      f"<td {num}>{outside}</td>"
                      + "".join(f"<td {num}>{x['on_h']:.1f} h</td>" for x in v["zones"] + v["water"])
                      + f"<td {num}>{gas_kwh}</td></tr>")
        body += (f'<div style="{FONT};font-size:13px;font-weight:600;color:{INK};margin:16px 0 2px">By day</div>'
                 f'<table role="presentation" cellpadding="0" cellspacing="0" width="100%">'
                 f"<tr><th {th_l}>Day</th><th {th}>Outside</th>" + "".join(f"<th {th}>{n}</th>" for n in names) + f"<th {th}>Gas kWh</th></tr>{drows}</table>"
                 f'<div {note}>Hours are when a thermostat was calling for heat, read about every two minutes, so short bursts are approximate. '
                 f"They are not gas burned: the boiler varies its output, and zones can call together. Hot water shows only when it was "
                 f"scheduled on, not when the cylinder was drawing heat. Gas arrives from Octopus a day or more late. * Part day.</div>")
        parts.append(card(
            f"Heating, {hf['day']:%a %d %b}" + (" (part day)" if hf["partial"] else ""),
            "From Home Assistant." + (f" Outside averaged {o['mean']:.1f}°C, from {o['low']:.1f} to {o['high']:.1f}°C." if o else ""),
            body))
    if r["b_days"]:
        cols = ([(f"{f:%a %d %b}", total(r["b_days"], f, f, BKEYS))] if f else []) + [
            (name, e["battery"]) for (title, e, g), name in zip(per, ("This week", "This month"))]
        lines = [("Charged from the grid", lambda b: f"{b['grid_kwh']:.1f} kWh"),
                 ("&nbsp;&nbsp;Cost of that charging", lambda b: money(b["grid_p"])),
                 ("Charged from solar (free)", lambda b: f"{b['solar_kwh']:.1f} kWh"),
                 ("Supplied to the house", lambda b: f"{b['out_kwh']:.1f} kWh"),
                 ("&nbsp;&nbsp;Cost of buying that from the grid instead", lambda b: money(b["out_p"])),
                 ("<b>Saving from having the battery</b>", lambda b: f"<b>{money(b['out_p'] - b['grid_p'])}</b>")]
        head = f"<tr><th {td}></th>" + "".join(f"<th {num}>{name}</th>" for name, _ in cols) + "</tr>"
        body = "".join(f"<tr><td {td}>{label}</td>" + "".join(f"<td {num}>{fn(b)}</td>" for _, b in cols) + "</tr>" for label, fn in lines)
        parts.append(card("Battery: cost and saving",
                          "Estimate from Solis inverter readings. Compares with having no battery: the energy it supplied "
                          "would have been bought from the grid at the rate in force at that time, mostly the standard day rate.",
                          f'<table role="presentation" cellpadding="0" cellspacing="0" width="100%">{head}{body}</table>'))
    for title, e, g in per:
        share = 100 * e["cheap_kwh"] / e["kwh"] if e["kwh"] else 0
        rows = [("<b>Total</b>", "", f"<b>{money(e['cost'] + g['cost'])}</b>"),
                ("Electricity", f"{e['kwh']:.1f} kWh", money(e["cost"])),
                ("&nbsp;&nbsp;Cheap rate", f"{e['cheap_kwh']:.1f} kWh", money(e["cheap_p"])),
                ("&nbsp;&nbsp;Standard rate", f"{e['peak_kwh']:.1f} kWh", money(e["peak_p"])),
                ("&nbsp;&nbsp;Standing charge", "", money(e["standing"])),
                ("&nbsp;&nbsp;Of which car charging", f"{e['ev_kwh']:.1f} kWh", money(e["ev_p"])),
                ("&nbsp;&nbsp;Of which battery charging", f"{e['battery']['grid_kwh']:.1f} kWh", money(e["battery"]["grid_p"])),
                ("Gas", f"{g['kwh']:.1f} kWh", money(g["cost"]))]
        body = '<table role="presentation" cellpadding="0" cellspacing="0" width="100%">' + "".join(
            f"<tr><td {td}>{a}</td><td {num}>{b}</td><td {num}>{c}</td></tr>" for a, b, c in rows) + "</table>"
        parts.append(card(title, f"{share:.0f}% of electricity at the cheap rate. Gas has {g['days']:.0f} day(s) of data.", body))

    if r.get("year"):
        ym = r["year"]
        pounds = lambda k: [max(m[k], 0) / 100 for m in ym]
        top = nice_max(max(max(m["paid_p"], 0) + max(m["solar_p"], 0) + max(m["battery_p"], 0) for m in ym) / 100)
        tot = lambda k: sum(m[k] for m in ym)
        without = lambda m: m["paid_p"] + m["solar_p"] + m["battery_p"]
        head = "".join(f'<th {num if i else td}>{h}</th>' for i, h in enumerate(
            ("Month", "Paid", "Solar saved", "Battery saved", "Without either")))
        body = "".join(f"<tr><td {td}>{m['month']:%b %Y}{' *' if m['partial'] else ''}{' †' if m['rough'] else ''}</td><td {num}>{money(m['paid_p'])}</td>"
                       f"<td {num}>{money(m['solar_p'])}</td><td {num}>{money(m['battery_p'])}</td><td {num}>{money(without(m))}</td></tr>"
                       for m in reversed(ym))
        foot = (f"<tr><td {td}><b>Total</b></td><td {num}><b>{money(tot('paid_p'))}</b></td><td {num}><b>{money(tot('solar_p'))}</b></td>"
                f"<td {num}><b>{money(tot('battery_p'))}</b></td><td {num}><b>{money(sum(map(without, ym)))}</b></td></tr>")
        note = ("* Part month. " if any(m["partial"] for m in ym) else "") + (
            "† Rough: the inverter's 5-minute readings do not go back this far, so these savings are worked out from "
            "its daily totals and scaled to match the later months. " if any(m["rough"] for m in ym) else "") + (
            "The savings are estimates: each kWh the house did not have to buy is valued at the rate it would have cost at the time, "
            "less what charging the battery from the grid cost. Solar stored in the battery and used later counts as "
            "a battery saving. A month in which the battery cost more than it saved "
            "shows as a minus in the table and as nothing in the chart.")
        parts.append(card("Electricity by month: cost against solar and battery",
                          f"The full height of each column is what the month's electricity would have cost with neither. "
                          f"Solar and battery have saved an estimated {money(tot('solar_p') + tot('battery_p'))} over these months.",
                          legend([("Paid to Octopus", BLUE), ("Saved by solar", YELLOW), ("Saved by battery", AQUA)])
                          + columns([pounds("paid_p"), pounds("solar_p"), pounds("battery_p")], [BLUE, YELLOW, AQUA], top, "",
                                    [(f"{m['month']:%b}", 1) for m in ym], height=150, value_fmt="£{:g}", gap=6)
                          + f'<table role="presentation" cellpadding="0" cellspacing="0" width="100%" style="margin-top:12px">'
                            f"<tr>{head}</tr>{body}{foot}</table>"
                          + f'<div style="{FONT};font-size:12px;color:{INK2};margin-top:8px">{note}</div>'))

    head = "".join(f'<th {num if i else td}>{h}</th>' for i, h in enumerate(
        ("Day", "Elec kWh", "Cheap", "Standard", "Elec", "Gas kWh", "Gas", "Total")))
    body = [f"<tr>{head}</tr>"]
    for d in sorted(set(r["e_days"]) | set(r["g_days"]), reverse=True):
        if d < min(r["month_start"], r["week_start"]):
            continue
        e, g = r["e_days"].get(d), r["g_days"].get(d)
        vals = ([f"{e['kwh']:.1f}", f"{e['cheap_kwh']:.1f}", f"{e['peak_kwh']:.1f}", money(e["cost"])] if e else ["-"] * 4) \
            + ([f"{g['kwh']:.1f}", money(g["cost"])] if g else ["-", "-"]) \
            + [money((e or {}).get("cost", 0) + (g or {}).get("cost", 0))]
        body.append(f"<tr><td {td}>{d:%a %d %b}</td>" + "".join(f"<td {num}>{v}</td>" for v in vals) + "</tr>")
    parts.append(card("By day", "Newest first.",
                      '<table role="presentation" cellpadding="0" cellspacing="0" width="100%">' + "".join(body) + "</table>"))

    return (f'<!doctype html><html><head><meta name="color-scheme" content="light only"><meta name="viewport" content="width=device-width,initial-scale=1"></head>'
            f'<body style="margin:0;padding:0;background:{PAGE}"><table role="presentation" cellpadding="0" cellspacing="0" width="100%" style="background:{PAGE}">'
            f'<tr><td align="center" style="padding:20px 12px"><table role="presentation" cellpadding="0" cellspacing="0" width="640" style="max-width:640px;width:100%">'
            f'{"".join(parts)}</table></td></tr></table></body></html>')


def send(env, subject, text, html, inline_png=()):
    """inline_png: (content id, PNG bytes) pairs shown in the HTML as <img src="cid:...">."""
    body = {
        "personalizations": [{"to": [{"email": a.strip()} for a in re.split(r"[|,;]", env["REPORTTO"]) if a.strip()]}],
        "from": {"email": env["SENDGRIDFROM"], **({"name": env["SENDGRIDFROMNAME"]} if env.get("SENDGRIDFROMNAME") else {})},
        "subject": subject,
        "content": [{"type": "text/plain", "value": text}, {"type": "text/html", "value": html}],
    }
    if inline_png:
        body["attachments"] = [{"content": base64.b64encode(png).decode(), "type": "image/png",
                                "filename": cid + ".png", "disposition": "inline", "content_id": cid} for cid, png in inline_png]
    req = urllib.request.Request(
        "https://api.sendgrid.com/v3/mail/send", data=json.dumps(body).encode(),
        headers={"Authorization": "Bearer " + env["SENDGRIDAPIKEY"], "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status
    except urllib.error.HTTPError as e:
        sys.exit(f"SendGrid error {e.code}: {e.read().decode()[:400]}")


if __name__ == "__main__":
    env = load_env(os.path.join(HERE, ".env"))
    r = build(env)
    text, html = as_text(r), as_html(r)
    if r["uncosted"]:
        note = ("Octopus had not yet worked out electricity costs when this was sent, so the electricity "
                "figures and chart below are blank or too low. Gas and battery figures are unaffected.")
        text = note + "\n\n" + text
        html = f'<p style="{FONT};font-size:14px;color:{INK};background:#fff4e5;padding:10px 14px;border-radius:8px">{note}</p>' + html
    print(text)
    images = [(cid, png) for cid, png in ((CHART_CID, (r.get("chart") or {}).get("png")), (HEAT_CID, (r.get("heat") or {}).get("png"))) if png]
    if "--html" in sys.argv:
        with open(sys.argv[sys.argv.index("--html") + 1], "w") as f:
            page = html
            for cid, png in images:
                page = page.replace("cid:" + cid, "data:image/png;base64," + base64.b64encode(png).decode())
            f.write(page)
    if "--send" in sys.argv:
        missing = [k for k in ("SENDGRIDAPIKEY", "SENDGRIDFROM", "REPORTTO") if not env.get(k)]
        if missing:
            sys.exit("Not sent; missing in .env: " + ", ".join(missing))
        print("SendGrid status:", send(env, f"Home energy {r['today']:%d %b}" + (" (electricity costs missing)" if r["uncosted"] else "")
                                       + (" - health check needs attention" if any(s == "problem" for s, _, _ in r["health"]) else ""), text, html, images))
