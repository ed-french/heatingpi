

URL_TO_FETCH_SYSTEM_STATE="http://192.168.1.125/systemstate"

HOT_WATER_SHUTDOWN_TEMPERATURE=64 # Tank at/above this: hot water forced off whatever the server asks (logged as an error)

HOT_WATER_TEMP_MAX_AGE_MINS=20 # Tank reading older than this (by the server's clock): don't heat hot water

HOT_WATER_OFF_TEMPERATURE=47 # Once heating, the tank is heated until it reaches this
HOT_WATER_ON_TEMPERATURE=45 # Heating only starts when the tank is below this
if HOT_WATER_OFF_TEMPERATURE-HOT_WATER_ON_TEMPERATURE<1.9:
    raise ValueError(f"{HOT_WATER_OFF_TEMPERATURE=} must be about 2C above {HOT_WATER_ON_TEMPERATURE=} for stability")


SERVER_REQUEST_TIMEOUT_S=10 # Give up on a single request to the house server after this

SERVER_FAILURE_GRACE_S=60 # Keep acting on the last good server state for this long after fetches start failing,
                          # so one blip doesn't cycle the valves and pumps; after that, "everything off"

# Safe mode, so the house can't freeze while the server can't be reached (docs/safe-mode-plan.md).
# Without the server, the radiators run SAFE_MODE_ON_MINS in every SAFE_MODE_PERIOD_MINS; hot water stays off.
SAFE_MODE_AFTER_MINS=15      # no good server reply for this long (or since start-up): safe mode
SAFE_MODE_ON_MINS=30         # radiators on for this long (including the valve opening)...
SAFE_MODE_PERIOD_MINS=120    # ...in every period of this length; the first burst starts at once
SAFE_MODE_SKIP_MONTHS=(5,6,7,8,9) # no bursts in these months, but only if the clock is known to be right

VALVE_BOARD_ENABLED=True # ESP32 valve/temp board on /dev/ttyACM0. Opening its port used to reset the whole
                         # Pi while the one-wire temperature sensors were connected (and on the Trixie
                         # kernel); fine on Bookworm 2024-11-19 (kernel 6.6, held) with sensors unplugged.
                         # Set False to never open the port: pumps then start after VALVE_OPEN_TIMEOUT_MINS.

VALVE_DATA_MAX_AGE_S=30 # Valve/temp board readings older than this are ignored (board sends every few seconds)

VALVE_OPEN_TIMEOUT_MINS=3.0 # If a zone valve hasn't acknowledged opening by then, assume it has and start the pump

PUMP_OVERRUN_MINS=2.0 # After a circuit stops heating, its pump keeps running (valve still open) this long
                       # to carry the leftover heat out of the boiler. Not for an over-temperature tank.

# Problem notifications via the house server's /device_fault endpoint (Telegram). Empty = log only.
NOTIFY_URL="http://192.168.1.125/device_fault"
ALERT_REMIND_HOURS=12            # repeat a still-active problem this often
SERVER_UNREACHABLE_ALERT_MINS=5  # house server failing this long before it's reported
VALVE_DATA_ALERT_MINS=2          # no valve-board data this long before it's reported
POWER_CHECK_INTERVAL_MINS=5      # how often to check the Pi for under-voltage

# Burner on/off readings for the house server's "Oil burn by day" graph (oil_reporter.py). Empty = off.
# KEEP EMPTY until the HomeServer fix for long gaps is live: before that, the first reading would
# record about 15 months of false burning. Then set it to "http://192.168.1.125/oil_sensor".
OIL_SENSOR_URL=""
OIL_REPORT_INTERVAL_MINS=10      # repeat the current state this often, even with no change
OIL_STEADY_S=5                   # the signal must hold this long to count as a change
