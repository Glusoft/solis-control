# Solis battery control for Intelligent Octopus Go

Small Python scripts that run a Solis hybrid inverter and home battery around the
Intelligent Octopus Go tariff, and email a daily summary of what it cost.

They run from cron on any always-on Linux machine (a Raspberry Pi is plenty) and talk
to two cloud services: SolisCloud, to read and set the inverter, and Octopus Energy,
to see the car-charging schedule and what each half-hour cost.

## What it does

- **Charges the battery overnight at the cheap rate.** A profile sets the overnight
  charge window and target (for example 23:30 to 08:00, to 100%, in winter).
- **Switches profile with the seasons, automatically.** Winter, spring, summer and
  autumn each have their own profile. On the first day of a new season the next run
  writes the new settings to the inverter; there is nothing to remember to change.
- **Guards the inverter settings.** Every 10 minutes it checks the charge slot, work
  mode, discharge floor and slot on/off switches, and puts back anything that has
  changed. It emails you if the work mode had been changed, because that silently
  stops overnight charging.
- **Alerts you when the car is charging at the standard rate.** If the house draws
  more than 6 kW outside the cheap window and Octopus has no smart slot running, you
  get an email.
- **Emails a daily report.** Electricity and gas cost for the latest day, week and
  month; a chart of power through the day; car and battery charging events; an
  estimate of what the battery saved; and a health check of the automation itself.
- **Keeps a history.** Everything it reads and everything it does goes into a local
  SQLite database, `energy.db`.

## What you need

- A Solis hybrid inverter with a battery, connected to SolisCloud. This was built on
  a Solis S5-EH1P5K-L with one Pylontech US5000. Other Solis hybrids should work if
  they use the same setting numbers (see [Inverter settings used](#inverter-settings-used)).
- Octopus Energy's **Intelligent Octopus Go** tariff with a smart meter.
- A **SolisCloud API key** (see below). This is the step people miss.
- An Octopus API key.
- A free SendGrid account, for the emails.
- Python 3.9 or newer. The only package to install is Pillow, and only for the chart
  in the daily email.

## Getting a SolisCloud API key

The scripts cannot do anything without this. The key belongs to your SolisCloud
account, and Solis does not switch API access on by default.

1. Log in at [soliscloud.com](https://www.soliscloud.com) in a web browser (not the
   phone app) with the **owner** account for the system.
2. Open **Basic Settings** from the account menu at the top right, then
   **API Management**.
3. Choose **Activate now** and accept the terms.
4. Choose **View Key**. Solis emails you a verification code; enter it.
5. Copy the three values shown into `.env`:
   - **KeyID** goes in `SOLISKEYID`
   - **KeySecret** goes in `SOLISSECRET`
   - **API URL** goes in `SOLISAPIURL` (normally `https://www.soliscloud.com:13333`)

If there is no API Management page, or activation is refused, raise a ticket with
Solis support and ask them to enable API access for your account. If your installer
set the system up under their own account, ask them to make you the owner first.

Treat the KeySecret like a password: anyone holding it can change your inverter's
settings.

### Ask Solis to switch off cloud scheduling

SolisCloud has its own scheduler (shown as "AI service", "TOU" or "EMS" depending on
the app version). If it is on, it overwrites the work mode and discharge floor about
once an hour and the overnight charge stops working. Ask Solis support to turn it off
for your plant. The daily health check reports whether it is on.

## Setting up

```sh
git clone <this repository> solis-control
cd solis-control
cp .env.example .env
pip install -r requirements.txt      # optional: only for the chart in the email
```

Then fill in `.env`:

1. **SolisCloud keys**, as above.
2. **Inverter serial and station ID.** Once the three Solis keys are in, look them up:

   ```sh
   python3 solis.py .env /v1/api/inverterList '{"pageNo":1,"pageSize":10}'
   ```

   Copy `sn` into `SOLISINVERTERSN` and `stationId` into `SOLISSTATIONID`.
3. **Octopus.** Your API key and account number are on the Octopus website under
   Personal details > API access. The MPAN (electricity) and MPRN (gas) are on the
   same page and on your bill. Leave the gas lines blank if you have no gas.
4. **SendGrid.** Create an API key with permission to send mail, verify a sender
   address, and put both in `.env` along with where the emails should go.
5. **Location** (optional). A rough latitude and longitude for the solar forecast.
   Two decimal places is enough; it is sent to open-meteo.com.

## Checking it before going live

Every script that changes the inverter does nothing unless you pass `--live`. Run
these first and read what they say:

```sh
python3 profiles.py --show      # the seasonal profiles
python3 profiles.py             # what it would change on the inverter (changes nothing)
python3 collect.py --daily      # fill energy.db with recent data
python3 health.py               # the health check
python3 report.py --html report.html   # build the daily report without sending it
python3 alert.py --test         # send a sample alert email
```

Before the first live run, look at the profiles at the top of `profiles.py` and
change them to suit your house. See [Things to adjust](#things-to-adjust).

## Deployment

Copy the folder to the machine that will run it (keep `.env` with it), then add these
lines with `crontab -e`:

```cron
*/5 * * * *     cd $HOME/solis-control && /usr/bin/python3 controller.py --live >> cron.log 2>&1
3-59/5 * * * *  cd $HOME/solis-control && /usr/bin/python3 alert.py >> cron.log 2>&1
2-59/10 * * * * cd $HOME/solis-control && /usr/bin/python3 collect.py >> cron.log 2>&1
7-59/10 * * * * cd $HOME/solis-control && /usr/bin/python3 profiles.py --live >> cron.log 2>&1
30 7 * * *      cd $HOME/solis-control && /usr/bin/python3 report.py --send >> report.log 2>&1
```

The jobs are staggered on purpose. Octopus allows only a few schedule lookups a
minute, so do not line them up on the same minute.

The machine's clock must be right and its time zone does not matter: the scripts work
in UK local time themselves.

The daily report waits until Octopus has published and priced yesterday's readings,
which can be several hours after 07:30, so the email arrives when the figures are
ready rather than at a fixed time.

To update a running copy, pull or copy the new `.py` files over the old ones. State
and history live in files the repository ignores, so they are left alone.

## The scripts

| Script | Runs | What it does |
|---|---|---|
| `profiles.py` | every 10 min | Applies the seasonal profile to charge slot 1 and guards the other settings |
| `controller.py` | every 5 min | Optional and off by default; see `FOLLOWSMARTSLOTS` in `.env.example` |
| `alert.py` | every 5 min | Emails when the car seems to be charging at the standard rate |
| `collect.py` | every 10 min | Stores inverter readings, Octopus slots, billing and weather in `energy.db` |
| `report.py` | daily | Builds and emails the daily report |
| `health.py` | with the report | The health check; run it by hand at any time |
| `daychart.py` | with the report | Draws the power chart |
| `solis.py`, `octo.py`, `db.py`, `config.py` | | Helpers for SolisCloud, Octopus, the database and `.env` |

Files written at run time, all ignored by git: `energy.db`, `*.log`, `*_state.json`,
`events.json`.

## Things to adjust

| Where | What | Default |
|---|---|---|
| `profiles.py`, `PROFILES` | Overnight charge window and target for each season | 23:30 to 08:00 to 100%, except summer |
| `profiles.py`, `FIXED` | Discharge floor and force-charge level | 12% and 10% |
| `alert.py`, `THRESHOLD_KW` | House load that counts as a car charging | 6 kW (a 7 kW charger) |
| `.env`, `STANDARDRATEP` and `CHEAPRATEP` | Your unit rates, used when Octopus's figures are missing | 30.77p and 5.23p |

## Seasonal profiles

`profiles.py` picks the profile from today's date every time it runs, so the change
of season needs nothing from you.

| Season | Months | Overnight charge | Why |
|---|---|---|---|
| Winter | November to February | 23:30 to 08:00, to 100% | Little solar: fill overnight |
| Spring | March and April | 23:30 to 08:00, to 100% | House still uses more than the sun gives |
| Summer | May to August | 23:30 to 05:30, to 45% | Enough for the morning; solar fills the rest |
| Autumn | September and October | 23:30 to 08:00, to 100% | As spring |

The months, times and targets are the `PROFILES` table at the top of `profiles.py`.
The daily email states which profile is active and whether the inverter matches it.

The window runs to 08:00, later than the cheap rate ends at 05:30. The battery is
already full by then and takes no more from the grid; the slot just holds it, so it
does not discharge into a car that is still charging in the early morning.

The summer profile is the one exception to switching by itself. It charges to only
45%, which is a bigger change, so until you have tried it for one night and accepted
it, summer runs with the winter settings.

```sh
python3 profiles.py --arm-trial 2026-06-01   # use the summer settings for that one night
python3 profiles.py --trial-passed           # accept them; summer then applies May to August
```

## Inverter settings used

SolisCloud addresses each inverter setting by a number, a "cid". These are the ones
the scripts read and write. They were checked on the S5-EH1P5K-L; confirm them on
another model before going live, for example:

```sh
python3 solis.py .env /v2/api/atRead '{"inverterSn":"YOUR_SERIAL","cid":"5946"}'
```

| cid | Setting |
|---|---|
| 636 | Work mode (33 = self-use with grid charging allowed) |
| 5946, 5928, 5948 | Charge slot 1: time, target %, current |
| 5949, 5929, 5951 | Charge slot 2: time, target %, current |
| 5916 to 5927 | On/off switches for charge slots 1 to 6 and discharge slots 1 to 6 |
| 158 | Discharge floor % |
| 160 | Force-charge level % |
| 56 | Inverter clock (read only) |

Two things worth knowing:

- A charge slot does nothing while its on/off switch is off, whatever its times say.
- The inverter's clock drifts. The scripts read it and shift the slot times to match,
  so the times you see in the Solis app can be a few minutes off the real ones.

## Caveats

- The costs come from Octopus's estimates, not your bill. The latest day's figures
  can change for some hours after they first appear.
- SolisCloud reads and writes sometimes fail or time out. Every write is read back,
  and anything that did not take is retried on the next run.
- This changes settings on equipment in your house. It is shared as-is; read the code
  and use the check-only runs before trusting it.

## Licence

MIT. See [LICENSE](LICENSE).
