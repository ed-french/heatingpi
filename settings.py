

URL_TO_FETCH_SYSTEM_STATE="http://192.168.1.125/systemstate"

HOT_WATER_SHUTDOWN_TEMPERATURE=64

HOT_WATER_OFF_TEMPERATURE=47 # if it's above this the hot water will stop heating
HOT_WATER_ON_TEMPERATURE=45 # If it falls below this the hot water will heat
if HOT_WATER_OFF_TEMPERATURE-HOT_WATER_ON_TEMPERATURE<1.9:
    raise ValueError(f"{HOT_WATER_OFF_TEMPERATURE=} must always be 2degC above {HOT_WATER_ON_TEMPERATURE} for stability")



SERVER_STATE_FETCH_INTERVAL_S=100

SERVER_REQUEST_TIMEOUT_S=10 # Give up on the house server after this; treated as "everything off"

VALVE_BOARD_ENABLED=False # ESP32 valve/temp board on /dev/ttyACM0. Disabled because opening its serial
                          # port resets the Pi on the Trixie build. When False the port is never opened
                          # and pumps start after VALVE_OPEN_TIMEOUT_MINS instead of on valve confirmation.

VALVE_DATA_MAX_AGE_S=30 # Valve/temp board readings older than this are ignored (board sends every few seconds)

VALVE_OPEN_TIMEOUT_MINS=3.0 # If a zone valve hasn't acknowledged opening by then, assume it has and start the pump

FAKE_WAIT_FOR_VALVE_TIME_S=10