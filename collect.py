"""Collect observations into energy.db. Read-only towards the inverter and Octopus.

Every run (cron, every 10 minutes): inverter 5-minute readings for today, and
Octopus's planned and completed smart-charge slots and car states.
Once a day: Octopus half-hourly electricity and daily gas for recent days, the
inverter's daily totals, tomorrow's solar forecast with recent actuals, and a
snapshot of the inverter's settings.

Usage:  python3 collect.py           # normal run
        python3 collect.py --daily   # force the once-a-day part as well
"""
import json, os, sys, time, urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from solis import load_env, call
from octo import gql, get_token, half_hourly
from config import INVERTER_SN, LAT, LON
import db

LONDON = ZoneInfo("Europe/London")
SETTINGS = {636: "work mode", 5946: "charge slot 1 time", 5928: "charge slot 1 target",
            5948: "charge slot 1 current", 5949: "charge slot 2 time", 158: "discharge floor",
            160: "force-charge level", 696: "feed-in limit W"}

DEVICES = "query($a:String!){devices(accountNumber:$a){id name status{currentState}}}"
PLANNED = "query($d:String!){flexPlannedDispatches(deviceId:$d){start end type}}"
COMPLETED = "query($a:String!){completedDispatches(accountNumber:$a){start end delta meta{source location}}}"
GAS = """query($a:String!,$s:DateTime!,$e:DateTime!,$m:String!){account(accountNumber:$a){properties{
 measurements(first:99,startAt:$s,endAt:$e,timezone:"Europe/London",utilityFilters:[{gasFilters:{
   readingFrequencyType:DAY_INTERVAL,marketSupplyPointId:$m}}]){
  edges{node{value ... on IntervalMeasurementType{startAt}
   metaData{statistics{type costInclTax{estimatedAmount}}}}}}}}}"""


def utc(s):
    return datetime.fromisoformat(s).astimezone(timezone.utc).isoformat(timespec="seconds")


def inverter_5min(env, con, day):
    r = call(env, "/v1/api/inverterDay", {"sn": INVERTER_SN, "money": "GBP", "time": f"{day:%Y-%m-%d}", "timeZone": 0})
    rows = [(datetime.fromtimestamp(int(x["dataTimestamp"]) / 1000, timezone.utc).isoformat(timespec="seconds"),
             x.get("batteryCapacitySoc"), x.get("batteryPower"), x.get("familyLoadPower"), x.get("pSum"), x.get("pac"))
            for x in r.get("data") or []]
    con.executemany("INSERT OR REPLACE INTO inverter_5min VALUES (?,?,?,?,?,?)", rows)
    return len(rows)


def octopus_slots(env, con, tok):
    stamp = db.now()
    devs = gql(DEVICES, {"a": env["OCTOPUSACCOUNT"]}, tok)["data"]["devices"]
    for d in devs:
        state = d["status"]["currentState"]
        last = con.execute("SELECT state FROM car_state WHERE device=? ORDER BY ts DESC LIMIT 1", (d["name"],)).fetchone()
        if not last or last[0] != state:
            con.execute("INSERT OR REPLACE INTO car_state VALUES (?,?,?)", (stamp, d["name"], state))
        planned = (gql(PLANNED, {"d": d["id"]}, tok).get("data") or {}).get("flexPlannedDispatches")
        for p in planned or []:
            con.execute("""INSERT INTO dispatch_planned VALUES (?,?,?,?,?,?)
                           ON CONFLICT(device,start,end,type) DO UPDATE SET last_seen=excluded.last_seen""",
                        (d["name"], utc(p["start"]), utc(p["end"]), p["type"], stamp, stamp))
    done = (gql(COMPLETED, {"a": env["OCTOPUSACCOUNT"]}, tok).get("data") or {}).get("completedDispatches") or []
    for c in done:
        meta = c.get("meta") or {}
        con.execute("INSERT OR REPLACE INTO dispatch_completed VALUES (?,?,?,?,?)",
                    (utc(c["start"]), utc(c["end"]), -float(c["delta"] or 0), meta.get("source"), meta.get("location")))


def electricity(env, con, tok, days_back=4):
    today = datetime.now(LONDON).date()
    start = datetime.combine(today - timedelta(days=days_back), datetime.min.time(), LONDON)
    end = datetime.combine(today + timedelta(days=1), datetime.min.time(), LONDON)
    for n in half_hourly(env, tok, start.isoformat(), end.isoformat()):
        v = dict(home=0.0, ev=0.0, std=0.0, cost=0.0, standing=0.0)
        for s in n["metaData"]["statistics"] or []:
            pence = float((s.get("costInclTax") or {}).get("estimatedAmount") or 0)
            if s["type"] == "STANDING_CHARGE_COST":
                v["standing"] += pence
                continue
            label, kwh = s.get("label") or "", float(s.get("value") or 0)
            v["cost"] += pence
            v["ev" if (label.startswith("EV") and "Low" in label) else "home" if "Low" in label else "std"] += kwh
        con.execute("INSERT OR REPLACE INTO elec_halfhour VALUES (?,?,?,?,?,?)",
                    (utc(n["startAt"]), v["home"], v["ev"], v["std"], v["cost"], v["standing"]))


def gas(env, con, tok, days_back=10):
    if not env.get("OCTOPUSGASMPRN"):
        return
    today = datetime.now(LONDON).date()
    s = datetime.combine(today - timedelta(days=days_back), datetime.min.time(), LONDON).isoformat()
    e = datetime.combine(today + timedelta(days=1), datetime.min.time(), LONDON).isoformat()
    r = gql(GAS, {"a": env["OCTOPUSACCOUNT"], "s": s, "e": e, "m": env["OCTOPUSGASMPRN"]}, tok)
    for p in ((r.get("data") or {}).get("account") or {}).get("properties") or []:
        for edge in p["measurements"]["edges"]:
            n = edge["node"]
            day = datetime.fromisoformat(n["startAt"]).astimezone(LONDON).date().isoformat()
            standing = use = 0.0
            for st in n["metaData"]["statistics"] or []:
                pence = float((st.get("costInclTax") or {}).get("estimatedAmount") or 0)
                if st["type"] == "STANDING_CHARGE_COST":
                    standing += pence
                else:
                    use += pence
            con.execute("INSERT OR REPLACE INTO gas_daily VALUES (?,?,?,?)", (day, float(n["value"]), use + standing, standing))


def inverter_daily(env, con):
    today = datetime.now(LONDON).date()
    for month in {f"{today:%Y-%m}", f"{today - timedelta(days=5):%Y-%m}"}:
        r = call(env, "/v1/api/inverterMonth", {"sn": INVERTER_SN, "money": "GBP", "month": month, "timeZone": 0})
        for x in r.get("data") or []:
            con.execute("INSERT OR REPLACE INTO inverter_daily VALUES (?,?,?,?,?,?,?)",
                        (x["dateStr"], x.get("energy"), x.get("homeLoadEnergy"), x.get("gridPurchasedEnergy"),
                         x.get("gridSellEnergy"), x.get("batteryChargeEnergy"), x.get("batteryDischargeEnergy")))


def weather(con):
    url = (f"https://api.open-meteo.com/v1/forecast?latitude={LAT}&longitude={LON}"
           "&daily=shortwave_radiation_sum,sunshine_duration&timezone=Europe%2FLondon&past_days=5&forecast_days=3")
    d = json.loads(urllib.request.urlopen(url, timeout=40).read())["daily"]
    today = datetime.now(LONDON).date().isoformat()
    for day, mj, sun in zip(d["time"], d["shortwave_radiation_sum"], d["sunshine_duration"]):
        if mj is None:
            continue
        if day < today:
            con.execute("""INSERT INTO weather (day, actual_mj, sunshine_h) VALUES (?,?,?)
                           ON CONFLICT(day) DO UPDATE SET actual_mj=excluded.actual_mj, sunshine_h=excluded.sunshine_h""",
                        (day, mj, (sun or 0) / 3600))
        elif day > today:      # keep the latest forecast made before the day
            con.execute("""INSERT INTO weather (day, forecast_mj, forecast_made) VALUES (?,?,?)
                           ON CONFLICT(day) DO UPDATE SET forecast_mj=excluded.forecast_mj, forecast_made=excluded.forecast_made""",
                        (day, mj, db.now()))


def settings_snapshot(env, con):
    stamp = db.now()
    for cid, name in SETTINGS.items():
        try:
            r = call(env, "/v2/api/atRead", {"inverterSn": INVERTER_SN, "cid": str(cid)})
            value = (r.get("data") or {}).get("msg")
        except Exception:
            value = None
        if value is not None:
            con.execute("INSERT OR REPLACE INTO inverter_settings VALUES (?,?,?,?)", (stamp, cid, name, value))
        time.sleep(1)


def step(name, fn, errors):
    try:
        fn()
    except (Exception, SystemExit) as e:
        errors.append(f"{name}: {e!r}"[:200])


def main():
    env = load_env(os.path.join(HERE, ".env"))
    con = db.connect()
    errors = []
    today = datetime.now(LONDON).date()
    step("inverter 5-min", lambda: inverter_5min(env, con, today), errors)
    tok = None
    try:
        tok = get_token(env)
    except SystemExit as e:
        errors.append(f"octopus token: {e}"[:200])
    if tok:
        step("octopus slots", lambda: octopus_slots(env, con, tok), errors)
    con.commit()
    if datetime.now(LONDON).hour < 6:      # Solis can be hours late with the evening's readings, so keep refetching
        step("inverter 5-min yesterday (refetch)", lambda: inverter_5min(env, con, today - timedelta(days=1)), errors)
    if "--daily" in sys.argv or db.get_meta(con, "daily_done") != today.isoformat():
        step("inverter 5-min yesterday", lambda: inverter_5min(env, con, today - timedelta(days=1)), errors)
        step("inverter daily", lambda: inverter_daily(env, con), errors)
        if LAT or LON:
            step("weather", lambda: weather(con), errors)
        if tok:
            step("electricity", lambda: electricity(env, con, tok), errors)
            step("gas", lambda: gas(env, con, tok), errors)
        step("settings", lambda: settings_snapshot(env, con), errors)
        db.set_meta(con, "daily_done", today.isoformat())
    if errors:
        con.execute("INSERT INTO actions VALUES (?,?,?,?)", (db.now(), "collect", "errors", "; ".join(errors)))
        print("; ".join(errors))
    con.commit()
    con.close()


if __name__ == "__main__":
    main()
