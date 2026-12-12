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
