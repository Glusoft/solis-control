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
  estimate of what the battery saved; a month-by-month chart of electricity cost
  against what solar and the battery saved over the last year; and a health check of
  the automation itself.
- **Optionally reports on the heating.** If you run Home Assistant and it can see
  your thermostats, the daily report gains a heating card: room and target
  temperature through the day, when each zone was calling for heat, and gas used
  against the outside temperature. It only reads; it never changes the heating. See
  [Heating from Home Assistant](#heating-from-home-assistant-hive).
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
python3 collect.py --backfill-electricity 2026-02-01   # once: Octopus history from that date, for the yearly chart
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

## Running it in Docker instead

If you would rather not set up Python and cron, the repository includes a Dockerfile
that runs the same schedule in a container.

```sh
mkdir data
cp .env.example data/.env       # then fill it in, as under "Setting up"
docker compose up -d --build
```

Everything the scripts write (the database, logs and state) goes in the `data` folder
beside `.env`, so it survives rebuilding the image.

Run the check-only commands first, before starting the schedule:

```sh
docker compose run --rm solis-control python3 profiles.py
docker compose run --rm solis-control python3 health.py
docker compose run --rm solis-control python3 alert.py --test
```

`docker compose logs -f` shows what each job printed. To update, pull the new code and
run `docker compose up -d --build` again.

Run either the container or the cron lines above, not both.

## Heating from Home Assistant (Hive)

Optional. If Home Assistant can already see your Hive heating, the daily report can
include a heating card:

- a chart of room temperature and target for each zone through the day, with bars
  underneath showing when each zone was calling for heat and when hot water was on;
- for the latest day, how long each zone called for heat and its average, lowest and
  highest room temperature, with the outside temperature;
- the last 14 days of heating hours beside outside temperature and gas used.

It only reads Home Assistant's history. Nothing here changes the heating, and nothing
talks to Hive directly.

This assumes the Hive integration is already set up in Home Assistant, and that Home
Assistant can be reached from the machine running these scripts.

### 1. Find the entity names

In Home Assistant go to **Settings > Devices & services > Entities** and search for
`hive`. You need:

| What | Looks like | Notes |
|---|---|---|
| A thermostat for each zone | `climate.downstairs`, `climate.upstairs` | One per Hive thermostat |
| Hot water on/off | `binary_sensor.hotwater_state` | Only if you have Hive hot water |
| Outside temperature | `weather.forecast_home` | Home Assistant's own weather forecast, not part of Hive |

Click an entity to see its exact ID. Yours may be named after your own rooms.

### 2. Check Home Assistant is keeping history

Open **History** in the sidebar and pick one of the thermostats. If you see a
temperature line, history is on, which is the default. Home Assistant keeps about ten
days.

### 3. Create an access token

1. Click your name at the bottom of the sidebar to open your profile.
2. Open the **Security** tab and scroll to **Long-lived access tokens**.
3. Click **Create token**, give it a name such as `solis-control`, and copy the token.
   It is shown only once.

Treat the token like a password: it gives access to everything in your Home Assistant.
It belongs in `.env` and nowhere else. You can delete it from the same page at any time.

### 4. Fill in `.env`

```sh
HAURL=http://localhost:8123
HATOKEN=paste-the-token-here
HAHEATING=Downstairs=climate.downstairs,Upstairs=climate.upstairs
HAHOTWATER=Hot water=binary_sensor.hotwater_state
HAOUTSIDE=weather.forecast_home
```

- `HAURL` is Home Assistant's address as seen from where the scripts run. Use
  `http://localhost:8123` if they are on the same machine.
- `HAHEATING` is a list of `Name=entity`, separated by commas. The name is what the
  report calls the zone.
- Leave `HAHOTWATER` or `HAOUTSIDE` blank if you do not have them.
- Leave `HATOKEN` blank to switch the whole thing off.

### 5. Check it

```sh
python3 heating.py                     # fetches now and prints the last few days
python3 report.py --html report.html   # the heating card should be in the report
```

The first run pulls everything Home Assistant has, up to ten days. After that
`collect.py` keeps it up to date every 10 minutes, and the card appears in the next
daily report. A day that is only partly recorded is marked as a part day.

### In Docker

Inside the container, `localhost` is the container itself, not the machine running Home
Assistant. Set `HAURL` to that machine's address on your network instead, for example
`http://192.168.1.20:8123`.

### What the figures mean

- **Calling for heat** is the time a thermostat was asking the boiler for heat. It is
  not gas burned: the boiler varies its output, and two zones can call at once.
- **Hive is read about every two minutes**, so short bursts are approximate.
- **Hot water** shows when it was scheduled on, not when the cylinder was actually
  taking heat. The cylinder's own thermostat decides that, and Hive does not report it.
- **Gas** comes from Octopus a day or more late, so the newest days show a dash.

Other thermostats should work too, as long as Home Assistant shows them as `climate`
entities that report whether they are heating. Only Hive has been tested.

## The scripts

| Script | Runs | What it does |
|---|---|---|
| `profiles.py` | every 10 min | Applies the seasonal profile to charge slot 1 and guards the other settings |
| `controller.py` | every 5 min | Optional and off by default; see `FOLLOWSMARTSLOTS` in `.env.example` |
| `alert.py` | every 5 min | Emails when the car seems to be charging at the standard rate |
| `collect.py` | every 10 min | Stores inverter readings, Octopus slots, billing and weather in `energy.db` |
| `report.py` | daily | Builds and emails the daily report |
| `health.py` | with the report | The health check; run it by hand at any time |
| `daychart.py` | with the report | Draws the power chart and the heating chart |
| `heating.py` | with `collect.py` | Optional: reads thermostats from Home Assistant for the heating card |
| `solis.py`, `octo.py`, `db.py`, `config.py` | | Helpers for SolisCloud, Octopus, the database and `.env` |

Files written at run time, all ignored by git: `energy.db`, `*.log`, `*_state.json`,
`events.json`.

## Things to adjust

| Where | What | Default |
|---|---|---|
| `.env`, `CHEAPSTART` and `CHEAPEND` | When your cheap rate runs | 23:30 to 05:30 |
| `.env`, `BATTERYCOUNT` and `BATTERYKWH` | How many batteries, and the size of each | 1 of 4.8 kWh |
| `.env`, `EXPORTRATEP` | What you are paid for export | blank: no export |
| `profiles.py`, `BASE` | Months and charge target for each season, for one 4.8 kWh battery | 100%, except summer (45%) |
| `report.py`, `SOLAR_FIRST_KWH` | Solar the house uses directly each day before any reaches the battery; used only in the yearly chart, for days older than the 5-minute readings | 3.3 kWh |
| `profiles.py`, `DAY_KWH` | What your house takes from the battery on a day with no solar | 14.5 kWh |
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

The table shows the defaults: one 4.8 kWh battery, no export, cheap rate 23:30 to
05:30. `python3 profiles.py --show` prints the table for your own settings. The months
and base targets are the `BASE` table at the top of `profiles.py`. The daily email
states which profile is active and whether the inverter matches it.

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

### More batteries, and export

Three settings in `.env` change the charge targets. The times never change.

- **`BATTERYCOUNT` and `BATTERYKWH`.** With no paid export, solar that the battery has
  no room for is wasted. So a bigger battery is charged to the same amount of energy,
  which is a lower percentage, and the rest is left for the sun. In summer that is
  the energy the 45% target gives one battery (two batteries: 28%). In spring and autumn, once the battery
  holds more than `DAY_KWH`, it is charged to a day's use and no further (four
  batteries: 88%). Winter always fills to 100%.
- **`EXPORTRATEP`.** If you are paid more for export than a cheap-rate unit costs
  after charging losses (5.23p / 0.9 = 5.8p), room for solar is worth nothing: every
  profile fills to 100% and the solar the house does not use is sold. The summer trial
  no longer applies. At a lower export rate, or none, the leave-room targets stay.

`DAY_KWH` and the summer target are measured from one house. Set them from your own
daily email before relying on the targets for a large battery. Two things the scripts do not
do: they never change the inverter's export limit, and they never discharge the
battery to the grid. Check also that the inverter's charge current can fill your
batteries within the cheap window; the scripts do not set it for the overnight slot.

## Best practice for saving money

The scripts make sure the battery is full of cheap electricity every morning. How much
that saves depends mostly on a few habits.

**Car charging**

- Plug the car in and let Octopus schedule it. A "bump" or "boost" charge in the
  Octopus app is billed at the standard rate outside 23:30 to 05:30, roughly six times
  the cheap rate.
- Switch off any charging timer in the car or the charger itself. If the car starts
  charging the moment it is plugged in, Octopus cannot move it to cheap hours.
- Check that every car is still connected to Octopus. A car that has dropped off the
  Octopus app charges at whatever rate applies when you plug it in.
- Octopus gives six hours of cheap smart charging in each midday-to-midday period.
  Charging beyond that is billed at the standard rate, so top up little and often
  rather than running the car down and doing one long charge.
- Act on the alert email. It means something is drawing car-sized power at the
  standard rate right now.

**The house**

- Run timed appliances after 23:30: dishwasher, washing machine, tumble dryer,
  immersion heater. Starting at 23:00 instead of 23:35 costs about six times as much.
- Find your background load. The power chart in the daily email shows what the house
  draws when nothing obvious is on. Every 10 W that runs all day costs about £1 a
  month once the battery is empty.
- Watch when the battery runs out. The lower panel of the chart shows it. Everything
  the house uses between that moment and 23:30 is bought at the standard rate, so that
  is the time of day to move usage away from.

**The battery and inverter**

- Leave the automation's settings alone in the Solis app. It will put them back, and
  in the meantime an overnight charge can be missed.
- Read the health check at the top of the daily email. A missed overnight charge
  costs a full day at the standard rate, and the check tells you the same morning.
- In summer, do not fill the battery overnight unless you are paid for export. Leave
  room for solar; that is what the summer profile is for.
- If the battery is empty by mid-afternoon most days in winter, a second battery is
  the only thing that fixes it. The "Battery: cost and saving" table in the email
  gives you real figures to judge the payback from.

**The bill**

- The latest day's costs are provisional. Octopus can price a smart charge at the
  standard rate at first and correct those half-hours some hours later, so do not
  worry about one expensive-looking day until it has settled.
- Check settled days now and then for car charging billed at the standard rate. If
  Octopus scheduled the charge and still billed it at the standard rate, query it with
  them.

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
