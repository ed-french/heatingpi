import logging

if __name__=="__main__":
    logging.basicConfig(level=logging.DEBUG)

import relays
import settings
from dataclasses import dataclass
import valves_and_temps
import datetime
import email.utils
import requests
import time
import os

import threading


def fail_safe_exit():
    """Switch every relay off and kill the whole process (systemd restarts it).
    os._exit is used so a stuck non-daemon thread can't keep a broken process alive."""
    try:
        relays.Relay.reset_all()
    except BaseException:
        logging.exception("Failed to reset relays during fail-safe exit")
    logging.critical("Fail-safe exit: all relays off, exiting so systemd restarts the service")
    os._exit(1)

def _local_naive(dt:datetime.datetime)->datetime.datetime:
    """The server sends naive local times; if one ever arrives with a timezone, convert it to match."""
    if dt.tzinfo is not None:
        dt=dt.astimezone().replace(tzinfo=None)
    return dt

def _server_now(response)->datetime.datetime:
    """The server's own clock (from the HTTP Date header) as naive local time, so the age of
    its timestamps doesn't depend on the Pi's clock (no RTC, can be wrong until NTP syncs)."""
    try:
        dt=email.utils.parsedate_to_datetime(response.headers["Date"])
        if dt.tzinfo is None: # "-0000" form: UTC with no zone given
            dt=dt.replace(tzinfo=datetime.timezone.utc)
        return dt.astimezone().replace(tzinfo=None)
    except Exception as e:
        logging.warning(f"No usable Date header from server ({e}), using the Pi's clock")
        return datetime.datetime.now()

@dataclass
class SysHeatState:
    heating_currently_on:bool
    hot_water_currently_on:bool
    heating_boost_timeout:datetime.datetime
    hot_water_temperature:float
    hot_water_last_temp_dt:datetime.datetime
    hot_water_boost_requested:datetime.datetime
    server_time:datetime.datetime # server's clock when it answered, naive local

    @classmethod
    def from_JSON(cls,jsondict,server_time:datetime.datetime):
        # Coerce types here so bad/missing values fail inside get_main_system_state's
        # try (=> "everything off") rather than later in the control loop
        return cls(bool(jsondict["heating_currently_on"]),
                   bool(jsondict["hot_water_currently_on"]),
                   _local_naive(datetime.datetime.fromisoformat(jsondict["heating_boost_timeout"])),
                   float(jsondict["hot_water_temperature"]),
                   _local_naive(datetime.datetime.fromisoformat(jsondict["hot_water_last_temp_dt"])),
                   _local_naive(datetime.datetime.fromisoformat(jsondict["hot_water_boost_requested"])),
                   server_time)

    def hot_water_temp_age_mins(self)->float:
        """Age of the tank reading by the server's clock. Negative means the timestamp is in the future."""
        return (self.server_time-self.hot_water_last_temp_dt).total_seconds()/60.0



def get_main_system_state(url)->SysHeatState:
    try:
        r=requests.get(url,timeout=settings.SERVER_REQUEST_TIMEOUT_S)
        r.raise_for_status()
        main_state=r.json()
        logging.debug(f"Found state: {main_state}")
        shs=SysHeatState.from_JSON(main_state,_server_now(r))
        logging.info(f"""Server says:.....................
                {shs.heating_currently_on=}
                {shs.hot_water_temperature=}
                {shs.hot_water_last_temp_dt=} ({shs.hot_water_temp_age_mins():.1f} min old)
                {shs.hot_water_currently_on=}""")
    except Exception as e:
        logging.error(f"Failed to fetch system state from {url}, assuming everything off: {e}")
        now=datetime.datetime.now()
        hour_ago=now-datetime.timedelta(hours=1)
        shs=SysHeatState(False,False,now,-100.0,hour_ago,hour_ago,now)
    return shs

def hot_water_wanted(server_state:SysHeatState)->bool:
    """Whether to heat the tank. The safety checks come first and override the server."""
    temp=server_state.hot_water_temperature
    if temp>=settings.HOT_WATER_SHUTDOWN_TEMPERATURE:
        logging.error(f"Tank at {temp}C, at/above the {settings.HOT_WATER_SHUTDOWN_TEMPERATURE}C shutdown "
                      f"temperature: hot water forced off")
        return False
    if not server_state.hot_water_currently_on:
        return False
    age_mins=server_state.hot_water_temp_age_mins()
    # A small negative age is clock jitter; a large one means the timestamp can't be trusted
    if not -2<=age_mins<=settings.HOT_WATER_TEMP_MAX_AGE_MINS:
        logging.warning(f"Tank reading is {age_mins:.1f} min old (limit {settings.HOT_WATER_TEMP_MAX_AGE_MINS}): "
                        f"not heating hot water")
        return False
    return temp<settings.HOT_WATER_OFF_TEMPERATURE

class SimpleState:
    def __init__(self,valid_states,starting_state):
        self.valid_states=valid_states
        self.state=starting_state
        self.last_changed=datetime.datetime.now() # for display only
        self._changed_mono=time.monotonic()

    def change_state(self,new_state):
        if new_state not in self.valid_states:
            raise ValueError(f"{new_state} is not one of the valid states ({self.valid_states})")
        self.last_changed=datetime.datetime.now()
        self._changed_mono=time.monotonic()
        self.state=new_state

    def mins_since_change(self)->float:
        # Monotonic, so the wall clock jumping (NTP sync after boot; the Pi has no RTC)
        # can't make a valve look as if it timed out straight away
        return (time.monotonic()-self._changed_mono)/60.0

    def __str__(self):
        return self.state

    def __eq__(self,other):
        if str(other) not in self.valid_states:
            raise ValueError(f"{other} is not one of the valid states ({self.valid_states})")
        return str(other)==str(self)

class MainState(threading.Thread):
    def __init__(self):
        super().__init__(daemon=True)
        self.name="HeatingPiMainThread"
        self.daemon=True
        self.heating=SimpleState(["OFF","OPENING_VALVE","HEATING"],"OFF")
        self.hot_water=SimpleState(["OFF","OPENING_VALVE","HEATING"],"OFF")   
        self.valve_temp_states=valves_and_temps.ValveTempState.new_blank() # Continuously updates by the thread below by serial monitoring
        self.valve_temp_thread=valves_and_temps.ValvesTemps(self.valve_temp_states)
        if settings.VALVE_BOARD_ENABLED:
            self.valve_temp_thread.start()
        else:
            # Never open the serial port: on the current build doing so resets the whole Pi
            logging.warning(f"Valve/temp board DISABLED in settings: pumps will start after the "
                            f"{settings.VALVE_OPEN_TIMEOUT_MINS} min valve-open timeout instead of on valve confirmation")

    def run(self):
        # If anything unexpected goes wrong, or the serial thread dies, we can no longer
        # trust our state: switch every relay off and exit so systemd restarts us cleanly.
        try:
            while True:
                if settings.VALVE_BOARD_ENABLED and not self.valve_temp_thread.is_alive():
                    raise RuntimeError("Valve/temperature serial thread has died")
                self.control_pass()
                time.sleep(7)
        except BaseException:
            logging.exception("Control loop failed")
            fail_safe_exit()

    def control_pass(self):
        # Fetch requirements from server
        server_state:SysHeatState=get_main_system_state(settings.URL_TO_FETCH_SYSTEM_STATE)

        # Calculate if we want to heat water (includes the over-temperature and stale-reading cutoffs)
        heat_water=hot_water_wanted(server_state)

        # Calculate if we want to heat radiators
        heat_radiators=server_state.heating_currently_on

        logging.info(f"Heating wanted: {heat_radiators}, Hotter water wanted: {heat_water}")

        # Only trust the valve-open flags if the board has reported recently; stale flags
        # (e.g. frozen at "open" after a USB glitch) could start a pump before its valve opens.
        # If stale, the valve-open timeout below still gets the pumps going.
        valve_data_age_s=self.valve_temp_thread.data_age_s()
        valve_data_fresh=settings.VALVE_BOARD_ENABLED and valve_data_age_s<settings.VALVE_DATA_MAX_AGE_S
        if not settings.VALVE_BOARD_ENABLED:
            pass # warned once at startup; valve-open timeout handles the pumps
        elif valve_data_fresh:
            logging.info(f"Valves and temps: {self.valve_temp_states}")
        else:
            logging.warning(f"Valve/temp data is stale ({valve_data_age_s:.0f}s old), ignoring valve-open flags: {self.valve_temp_states}")
        hw_valve_open=valve_data_fresh and bool(self.valve_temp_states.hw_valve_open)
        rad_valve_open=valve_data_fresh and bool(self.valve_temp_states.rad_valve_open)

        # Update the hw_state
        if heat_water:
            match self.hot_water:
                case "OFF":
                    # open the valve
                    relays.hot_water_valve.on()
                    logging.info("Hotter water demanded, starting to open valve")
                    self.hot_water.change_state("OPENING_VALVE")
                    

                case "OPENING_VALVE":
                    # is the valve open
                    if hw_valve_open:
                        relays.hot_water_pump.on()
                        self.hot_water.change_state("HEATING")

                    elif self.hot_water.mins_since_change()>settings.VALVE_OPEN_TIMEOUT_MINS:
                        # Valve never acknowledged opening - assume it has and run the pump anyway
                        logging.error(f"\n{'='*60}\nHot water valve failed to acknowledge opening in {settings.VALVE_OPEN_TIMEOUT_MINS} minutes, turning pump on anyway!\n{'='*60}\n")
                        relays.hot_water_pump.on()
                        self.hot_water.change_state("HEATING")


        else:
            match self.hot_water:
                case "HEATING":
                    # We need to switch off the heating
                    relays.hot_water_valve.off()
                    relays.hot_water_pump.off()
                    self.hot_water.change_state("OFF")
                    

                case "OPENING_VALVE":
                    # We want the heating to stop, so kill it
                    relays.hot_water_valve.off()
                    relays.hot_water_pump.off()
                    self.hot_water.change_state("OFF")
                    

        # Update the heating state
        if heat_radiators:
            match self.heating:
                case "OFF":
                    # open the valve
                    relays.heating_valve.on()
                    self.heating.change_state("OPENING_VALVE")
                    logging.info(f"started opening heating valve\n\t because:\n\t\t{heat_radiators=}, {self.heating=}" )
                    

                case "OPENING_VALVE":
                    # is the valve open
                    if rad_valve_open:
                        relays.heating_pump.on()
                        self.heating.change_state("HEATING")

                    elif self.heating.mins_since_change()>settings.VALVE_OPEN_TIMEOUT_MINS:
                        # Valve never acknowledged opening - assume it has and run the pump anyway
                        logging.error(f"\n{'='*60}\nHeating valve failed to acknowledge opening in {settings.VALVE_OPEN_TIMEOUT_MINS} minutes, turning pump on anyway!\n{'='*60}\n")
                        relays.heating_pump.on()
                        self.heating.change_state("HEATING")
                    

        else:
            match self.heating:
                case "HEATING":
                    # We need to switch off the heating
                    relays.heating_valve.off()
                    relays.heating_pump.off()
                    self.heating.change_state("OFF")
                    logging.info("heating stopped")
                    

                case "OPENING_VALVE":
                    # We want the heating to stop, so kill it
                    relays.heating_valve.off()
                    relays.heating_pump.off()
                    self.heating.change_state("OFF")
                    logging.info("Heating stopped early")
                    
        # Calculate if boiler should be burning

        boiler_required= (heat_water and self.hot_water=="HEATING") or (heat_radiators and self.heating=="HEATING")
        if boiler_required:
            relays.boiler_heat_req.on()
        else:
            relays.boiler_heat_req.off()

        logging.info("\n\n")

    def _valve_temps_str(self)->str:
        if not settings.VALVE_BOARD_ENABLED:
            return "board disabled in settings (VALVE_BOARD_ENABLED=False)"
        return f"{self.valve_temp_states} ({self.valve_temp_thread.data_age_s():.0f}s old)"

    def __str__(self):
        return f"""Heating:
        Radiators demand: {self.heating}
        Hotter water damand: {self.hot_water}
        Valve temps: {self._valve_temps_str()}
        Relays: 
            HW valve {relays.hot_water_valve}
            HW pump {relays.hot_water_pump}
            Heating valve {relays.heating_valve}
            Heating pump {relays.heating_pump}
            Boiler heat req {relays.boiler_heat_req}"""



if __name__=="__main__":
    t=MainState()
    t.start()
    while True:
        time.sleep(60)


                    

