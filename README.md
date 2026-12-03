# maximise_PV_self_consumption

Background service that polls FusionSolar every 5 minutes and switches a Meross MSS310
smart plug (hot water boiler) on/off to maximise solar self-consumption.

## Setup

```bash
cd solar_control
pip install -r requirements.txt
cp config.example.yaml config.yaml
# edit config.yaml with your credentials
```

## Run the service

```bash
python solar_control/main.py
```

Logs go to stdout and `solar_control/solar_control.log` (rotating, 5 MB × 3 files).

## Test scripts

Run each script independently to verify connectivity before starting the service.

**Test FusionSolar connection:**

```bash
python solar_control/tests/test_fusionsolar.py
```

Prints the current grid power reading, data timestamp, and whether the session was reused
from cache or required a fresh login.

**Test Meross toggle:**

```bash
python solar_control/tests/test_meross.py
```

Reads current plug state, toggles it, waits 3 seconds, reads again, then restores the
original state. Each step is printed.

## Control logic

| Condition | Action |
|-----------|--------|
| gridPower > `turn_on_threshold_kw` for `hysteresis_count` consecutive readings | Turn ON |
| gridPower < `turn_off_threshold_kw` | Turn OFF immediately |
| Data is stale (> `stale_data_threshold_minutes`) | Skip, log warning |

## session_cache.json

After the first successful login, FusionSolar session cookies are stored in
`solar_control/session_cache.json`. On each subsequent poll the service checks whether
the cached session is still active (`is_session_active()`) and only re-logs in when it
is not. This dramatically reduces the frequency of logins and therefore the risk of
triggering a CAPTCHA challenge.

The file is gitignored and stays local to your machine.

## CAPTCHA

If FusionSolar presents a CAPTCHA (logged as `CAPTCHA required`):

1. Delete `solar_control/session_cache.json`
2. Log in to FusionSolar in a browser to solve the CAPTCHA
3. Restart the service — it will perform a fresh login

## Configuration reference

| Key | Default | Description |
|-----|---------|-------------|
| `fusionsolar.subdomain` | `uni001eu5` | Huawei subdomain for your region |
| `fusionsolar.plant_index` | `0` | Index into your plant list |
| `fusionsolar.timezone` | `Europe/Madrid` | IANA time zone of the plant; FusionSolar timestamps are in plant local time |
| `control.turn_on_threshold_kw` | `0.5` | Min surplus (kW) to start the boiler |
| `control.turn_off_threshold_kw` | `-0.1` | Grid import level (kW) that triggers off |
| `control.hysteresis_count` | `2` | Consecutive readings above threshold before turning on |
| `control.poll_interval_seconds` | `300` | Seconds between polls |
| `control.stale_data_threshold_minutes` | `10` | Age limit for FusionSolar readings |
