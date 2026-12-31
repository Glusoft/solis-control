"""SQLite store for everything the automation observes and does (energy.db)."""
import os, sqlite3
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
PATH = os.path.join(HERE, "energy.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS inverter_5min (      -- inverter readings, about every 5 minutes
  ts TEXT PRIMARY KEY,                           -- UTC, ISO 8601
  soc REAL, battery_w REAL, load_w REAL, grid_w REAL, pv_w REAL);   -- battery_w > 0 = charging; grid_w < 0 = importing
CREATE TABLE IF NOT EXISTS inverter_daily (
  day TEXT PRIMARY KEY, pv_kwh REAL, load_kwh REAL, import_kwh REAL, export_kwh REAL,
  bat_charge_kwh REAL, bat_discharge_kwh REAL);
CREATE TABLE IF NOT EXISTS elec_halfhour (       -- Octopus billing split per half-hour
  start TEXT PRIMARY KEY,                        -- UTC, ISO 8601
  home_cheap_kwh REAL, ev_cheap_kwh REAL, std_kwh REAL, cost_p REAL, standing_p REAL);
CREATE TABLE IF NOT EXISTS gas_daily (
  day TEXT PRIMARY KEY, kwh REAL, cost_p REAL, standing_p REAL);
CREATE TABLE IF NOT EXISTS dispatch_planned (    -- Octopus smart-charge slots as they were planned
  device TEXT, start TEXT, end TEXT, type TEXT, first_seen TEXT, last_seen TEXT,
  PRIMARY KEY (device, start, end, type));
CREATE TABLE IF NOT EXISTS dispatch_completed (
  start TEXT PRIMARY KEY, end TEXT, kwh REAL, source TEXT, location TEXT);
CREATE TABLE IF NOT EXISTS car_state (           -- changes in what Octopus says about each car
  ts TEXT, device TEXT, state TEXT, PRIMARY KEY (ts, device));
CREATE TABLE IF NOT EXISTS weather (             -- solar radiation, MJ/m2 per day
  day TEXT PRIMARY KEY, forecast_mj REAL, forecast_made TEXT, actual_mj REAL, sunshine_h REAL);
CREATE TABLE IF NOT EXISTS inverter_settings (   -- daily snapshot, to catch settings changing unnoticed
  ts TEXT, cid INTEGER, name TEXT, value TEXT, PRIMARY KEY (ts, cid));
CREATE TABLE IF NOT EXISTS heating_log (         -- Home Assistant: each change in a thermostat, hot water or outside temperature
  ts TEXT, entity TEXT,                          -- UTC, ISO 8601
  state TEXT,                                    -- heating/idle/off for a thermostat, on/off for hot water; NULL = not known
  current REAL, target REAL,                     -- temperatures in C, where the entity has them
  PRIMARY KEY (ts, entity));
CREATE TABLE IF NOT EXISTS actions (             -- everything the automation did, and why
  ts TEXT, source TEXT, what TEXT, detail TEXT);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
"""


def connect():
    con = sqlite3.connect(PATH, timeout=30)
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript(SCHEMA)
    return con


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def log_action(source, what, detail=""):
    """Record something the automation did. Never raises: logging must not break control."""
    try:
        with connect() as con:
            con.execute("INSERT INTO actions VALUES (?,?,?,?)", (now(), source, what, str(detail)))
    except Exception:
        pass


def get_meta(con, key, default=None):
    row = con.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row[0] if row else default


def set_meta(con, key, value):
    con.execute("INSERT INTO meta VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(value)))
