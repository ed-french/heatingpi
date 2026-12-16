import logging

if __name__=="__main__":
    logging.basicConfig(level=logging.DEBUG)

import relays
import settings
import notifier
import oil_reporter
from notifier import alerts
from dataclasses import dataclass
import valves_and_temps
import datetime
import email.utils
import requests
import time
import os

import threading

NTP_SYNC_FLAG="/run/systemd/timesync/synchronized" # exists once the clock has synced since boot

def current_month()->int:
    return datetime.datetime.now().month


def fail_safe_exit(reason:str="unknown"):
    """Switch every relay off and kill the whole process (systemd restarts it).
    os._exit is used so a stuck non-daemon thread can't keep a broken process alive."""
    try:
        relays.Relay.reset_all()
    except BaseException:
        logging.exception("Failed to reset relays during fail-safe exit")
    logging.critical(f"Fail-safe exit ({reason}): all relays off, exiting so systemd restarts the service")
    try:
        notifier.report_fail_safe_exit(reason) # relays are already off; this waits at most a few seconds
    except BaseException:
        logging.exception("Failed to send fail-safe notification")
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
    fetch_error:str|None=None # set when the fetch failed and this is the "everything off" stand-in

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
        shs=SysHeatState(False,False,now,-100.0,hour_ago,hour_ago,now,fetch_error=f"{type(e).__name__}: {e}")
    return shs

def tank_reading_ok(server_state:SysHeatState)->bool:
    """The tank reading is recent enough to act on (by the server's clock)."""
    # A small negative age is clock jitter; a large one means the timestamp can't be trusted
    return -2<=server_state.hot_water_temp_age_mins()<=settings.HOT_WATER_TEMP_MAX_AGE_MINS

def hot_water_wanted(server_state:SysHeatState,*,heating_now:bool)->bool:
    """Whether to heat the tank. The safety checks come first and override the server.
    heating_now: the tank is already being heated (valve opening or pump running)."""
    temp=server_state.hot_water_temperature
    if temp>=settings.HOT_WATER_SHUTDOWN_TEMPERATURE:
        logging.error(f"Tank at {temp}C, at/above the {settings.HOT_WATER_SHUTDOWN_TEMPERATURE}C shutdown "
                      f"temperature: hot water forced off")
        return False
    if not server_state.hot_water_currently_on:
        return False
    if not tank_reading_ok(server_state):
        logging.warning(f"Tank reading is {server_state.hot_water_temp_age_mins():.1f} min old "
                        f"(limit {settings.HOT_WATER_TEMP_MAX_AGE_MINS}): not heating hot water")
        return False
    # Hysteresis: start below the ON temperature, then keep going until the OFF temperature,
    # so the tank isn't switched on and off around a single temperature
    if heating_now:
        return temp<settings.HOT_WATER_OFF_TEMPERATURE
    return temp<settings.HOT_WATER_ON_TEMPERATURE

def update_server_alerts(server_state:SysHeatState)->None:
    """Notifications for the house server and the tank reading it passes on."""
    alerts.update("server",server_state.fetch_error is not None,
                  f"Can't get heating/hot water demand from the house server "
                  f"({server_state.fetch_error}): hot water off, and radiators in safe mode "
                  f"({settings.SAFE_MODE_ON_MINS} min in every {settings.SAFE_MODE_PERIOD_MINS} min) "
                  f"after {settings.SAFE_MODE_AFTER_MINS} min",
                  raise_after_s=settings.SERVER_UNREACHABLE_ALERT_MINS*60,
                  clear_text="House server reachable again")
    if server_state.fetch_error is not None:
        return # the stand-in state says nothing about the tank; leave those alerts as they are
    temp=server_state.hot_water_temperature
    alerts.update("tank-hot",temp>=settings.HOT_WATER_SHUTDOWN_TEMPERATURE,
                  f"Hot water tank at {temp}C, at/above the {settings.HOT_WATER_SHUTDOWN_TEMPERATURE}C shutdown "
                  f"temperature: hot water forced off. Is the hot water valve stuck open or passing?",
                  clear_text=f"Hot water tank back below {settings.HOT_WATER_SHUTDOWN_TEMPERATURE}C")
    # Only matters while hot water is wanted
    stale=server_state.hot_water_currently_on and not tank_reading_ok(server_state)
    alerts.update("tank-reading",stale,
                  f"Hot water tank reading is {server_state.hot_water_temp_age_mins():.0f} min old "
                  f"(limit {settings.HOT_WATER_TEMP_MAX_AGE_MINS}): hot water not heating. Check the tank sensor",
                  clear_text="Hot water tank reading up to date again (or hot water no longer wanted)")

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
        # OVERRUN: demand has ended and the boiler request is off, but the pump keeps running
        # (valve still open) for PUMP_OVERRUN_MINS to carry the leftover heat out of the boiler
        self.heating=SimpleState(["OFF","OPENING_VALVE","HEATING","OVERRUN"],"OFF")
        self.hot_water=SimpleState(["OFF","OPENING_VALVE","HEATING","OVERRUN"],"OFF")
        self.last_good_server_state:SysHeatState|None=None
        self.last_good_server_mono=0.0 # time.monotonic() of last_good_server_state
        self.started_mono=time.monotonic() # safe mode counts from here if the server has never answered
        self.clock_matched_server=False # the Pi's clock agreed with the server's at the last good fetch
        # Safe mode (see _safe_mode_heat). The last burst's start is kept after safe mode ends,
        # so a connection that keeps dropping can't give more than one burst per period.
        self.safe_mode=False
        self.safe_mode_since_mono=0.0
        self.safe_mode_bursts=0
        self.safe_mode_last_burst_mono:float|None=None
        self.valve_temp_states=valves_and_temps.ValveTempState.new_blank() # Continuously updates by the thread below by serial monitoring
        self.valve_temp_thread=valves_and_temps.ValvesTemps(self.valve_temp_states)
        if settings.VALVE_BOARD_ENABLED:
            self.valve_temp_thread.start()
        else:
            # Never open the serial port (see VALVE_BOARD_ENABLED in settings.py)
            logging.warning(f"Valve/temp board DISABLED in settings: pumps will start after the "
                            f"{settings.VALVE_OPEN_TIMEOUT_MINS} min valve-open timeout instead of on valve confirmation")

    def run(self):
        # If anything unexpected goes wrong, or the serial thread dies, we can no longer
        # trust our state: switch every relay off and exit so systemd restarts us cleanly.
        try:
            notifier.report_startup()
            oil_reporter.start_if_enabled(self.valve_temp_thread,lambda: relays.boiler_heat_req.is_on)
            next_power_check=0.0
            while True:
                if settings.VALVE_BOARD_ENABLED and not self.valve_temp_thread.is_alive():
                    raise RuntimeError("Valve/temperature serial thread has died")
                self.control_pass()
                if time.monotonic()>=next_power_check:
                    notifier.check_undervoltage()
                    next_power_check=time.monotonic()+settings.POWER_CHECK_INTERVAL_MINS*60
                time.sleep(7)
        except BaseException as e:
            logging.exception("Control loop failed")
            fail_safe_exit(f"control loop failed: {type(e).__name__}: {e}")

    def _server_state_with_grace(self,fetched:SysHeatState)->SysHeatState:
        """Ride out a brief server failure: keep using the last good state for up to
        SERVER_FAILURE_GRACE_S, then fall back to the "everything off" stand-in."""
        now=time.monotonic()
        if fetched.fetch_error is None:
            self.last_good_server_state=fetched
            self.last_good_server_mono=now
            self.clock_matched_server=abs((datetime.datetime.now()-fetched.server_time).total_seconds())<3600
            return fetched
        if self.last_good_server_state is not None:
            age_s=now-self.last_good_server_mono
            if age_s<=settings.SERVER_FAILURE_GRACE_S:
                logging.warning(f"Server fetch failed; keeping the last good state from {age_s:.0f}s ago "
                                f"(everything off after {settings.SERVER_FAILURE_GRACE_S}s)")
                return self.last_good_server_state
            logging.error(f"No good server state for {age_s:.0f}s: hot water off, radiators in safe mode "
                          f"after {settings.SAFE_MODE_AFTER_MINS} min")
        return fetched

    def clock_trusted(self)->bool:
        """The Pi's date is known to be right. It has no RTC: after a reboot without a network it
        can be out by however long it was off, or by months with the overlay filesystem on.
        systemd-timesyncd creates NTP_SYNC_FLAG on its first sync; /run is emptied at every boot."""
        return os.path.exists(NTP_SYNC_FLAG) or self.clock_matched_server

    def _safe_mode_heat(self,fetched:SysHeatState)->bool|None:
        """Safe mode: once there has been no good server reply for SAFE_MODE_AFTER_MINS, run the
        radiators SAFE_MODE_ON_MINS in every SAFE_MODE_PERIOD_MINS so the house can't freeze.
        Returns whether safe mode wants the radiators on, or None when not in safe mode."""
        now=time.monotonic()
        if fetched.fetch_error is None:
            if self.safe_mode:
                self.safe_mode=False
                mins=(now-self.safe_mode_since_mono)/60
                text=(f"Safe mode ended after {mins:.0f} min ({self.safe_mode_bursts} heating bursts) "
                      f"while the house server couldn't be reached. The server is back in control")
                logging.warning(text)
                # A "fault", not an "ok": the server drops an "ok" if the start message never reached it
                notifier.notify("safe-mode",text)
            return None
        last_ok=self.last_good_server_mono if self.last_good_server_state is not None else self.started_mono
        if now-last_ok<settings.SAFE_MODE_AFTER_MINS*60:
            return None
        if not self.safe_mode:
            self.safe_mode=True
            self.safe_mode_since_mono=now
            self.safe_mode_bursts=0
            text=(f"Safe mode ON: no good reply from the house server for {(now-last_ok)/60:.0f} min "
                  f"({fetched.fetch_error}). Radiators {settings.SAFE_MODE_ON_MINS} min in every "
                  f"{settings.SAFE_MODE_PERIOD_MINS} min, hot water off")
            logging.error(text)
            notifier.notify("safe-mode",text) # gets through only if the server is up but answering badly
        if current_month() in settings.SAFE_MODE_SKIP_MONTHS and self.clock_trusted():
            return False # summer, and the date can be trusted
        last=self.safe_mode_last_burst_mono
        if last is None or now-last>=settings.SAFE_MODE_PERIOD_MINS*60:
            self.safe_mode_last_burst_mono=last=now
            self.safe_mode_bursts+=1
            logging.warning(f"Safe mode: radiators on for {settings.SAFE_MODE_ON_MINS} min")
        return now-last<settings.SAFE_MODE_ON_MINS*60

    def _safe_mode_str(self)->str:
        if not self.safe_mode:
            return "off"
        mins=(time.monotonic()-self.safe_mode_since_mono)/60
        if (current_month() in settings.SAFE_MODE_SKIP_MONTHS and self.clock_trusted()) \
                or self.safe_mode_last_burst_mono is None:
            return f"ON for {mins:.0f} min (house server unreachable), but not heating in summer"
        left=settings.SAFE_MODE_ON_MINS-(time.monotonic()-self.safe_mode_last_burst_mono)/60
        burst=f"burst {self.safe_mode_bursts}, {left:.0f} min left" if left>0 else "between bursts"
        return (f"ON for {mins:.0f} min (house server unreachable): radiators {settings.SAFE_MODE_ON_MINS} min "
                f"in every {settings.SAFE_MODE_PERIOD_MINS} min, now {burst}")

    def control_pass(self):
        # Fetch requirements from server
        fetched:SysHeatState=get_main_system_state(settings.URL_TO_FETCH_SYSTEM_STATE)
        update_server_alerts(fetched) # alerts see the real result, not the stand-in below
        server_state=self._server_state_with_grace(fetched)

        # Calculate if we want to heat water (includes the over-temperature and stale-reading cutoffs)
        heat_water=hot_water_wanted(server_state,heating_now=str(self.hot_water) in ("OPENING_VALVE","HEATING"))
        # An over-hot tank stops at once: no overrun pushing more heat into it
        tank_overheated=server_state.hot_water_temperature>=settings.HOT_WATER_SHUTDOWN_TEMPERATURE

        # Calculate if we want to heat radiators: the server decides, unless it can't be reached
        safe_mode_heat=self._safe_mode_heat(fetched)
        heat_radiators=server_state.heating_currently_on if safe_mode_heat is None else safe_mode_heat

        logging.info(f"Heating wanted: {heat_radiators}{' (safe mode)' if self.safe_mode else ''}, "
                     f"Hot water wanted: {heat_water}")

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
        if settings.VALVE_BOARD_ENABLED:
            age="none received since start" if valve_data_age_s==float("inf") else f"last data {valve_data_age_s/60:.0f} min ago"
            alerts.update("valve-board",not valve_data_fresh,
                          f"No data from the valve board on the Pi's USB ({age}): pumps will start "
                          f"{settings.VALVE_OPEN_TIMEOUT_MINS} min after their valve is told to open, without confirmation",
                          raise_after_s=settings.VALVE_DATA_ALERT_MINS*60,
                          clear_text="Valve board data arriving again")
        hw_valve_open=valve_data_fresh and bool(self.valve_temp_states.hw_valve_open)
        rad_valve_open=valve_data_fresh and bool(self.valve_temp_states.rad_valve_open)
        # A valve confirming it's open clears any earlier "didn't confirm" problem for it
        if hw_valve_open:
            alerts.update("hw-valve",False,clear_text="Hot water valve confirmed open")
        if rad_valve_open:
            alerts.update("heating-valve",False,clear_text="Heating valve confirmed open")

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
                        if valve_data_fresh: # if the board is silent, that's already its own alert
                            alerts.update("hw-valve",True,
                                          f"Hot water valve didn't confirm it opened within {settings.VALVE_OPEN_TIMEOUT_MINS} min; "
                                          f"pump started anyway. Check the valve motor and its switch")
                        relays.hot_water_pump.on()
                        self.hot_water.change_state("HEATING")

                case "OVERRUN":
                    # Demand back during the overrun: valve and pump are still on
                    logging.info("Hotter water demanded again during pump overrun, back to heating")
                    self.hot_water.change_state("HEATING")


        else:
            match self.hot_water:
                case "HEATING" if tank_overheated:
                    relays.hot_water_valve.off()
                    relays.hot_water_pump.off()
                    self.hot_water.change_state("OFF")
                    logging.info("Hot water stopped at once (tank over-temperature, no overrun)")

                case "HEATING":
                    # Boiler request goes off below; keep the pump going to carry the heat away
                    self.hot_water.change_state("OVERRUN")
                    logging.info(f"Hot water stopped, pump overrun for {settings.PUMP_OVERRUN_MINS} min")

                case "OVERRUN":
                    if tank_overheated or self.hot_water.mins_since_change()>=settings.PUMP_OVERRUN_MINS:
                        relays.hot_water_valve.off()
                        relays.hot_water_pump.off()
                        self.hot_water.change_state("OFF")
                        logging.info("Hot water pump overrun finished")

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
                        if valve_data_fresh: # if the board is silent, that's already its own alert
                            alerts.update("heating-valve",True,
                                          f"Heating valve didn't confirm it opened within {settings.VALVE_OPEN_TIMEOUT_MINS} min; "
                                          f"pump started anyway. Check the valve motor and its switch")
                        relays.heating_pump.on()
                        self.heating.change_state("HEATING")

                case "OVERRUN":
                    # Demand back during the overrun: valve and pump are still on
                    logging.info("Heating demanded again during pump overrun, back to heating")
                    self.heating.change_state("HEATING")


        else:
            match self.heating:
                case "HEATING":
                    # Boiler request goes off below; keep the pump going to carry the heat away
                    self.heating.change_state("OVERRUN")
                    logging.info(f"Heating stopped, pump overrun for {settings.PUMP_OVERRUN_MINS} min")

                case "OVERRUN":
                    if self.heating.mins_since_change()>=settings.PUMP_OVERRUN_MINS:
                        relays.heating_valve.off()
                        relays.heating_pump.off()
                        self.heating.change_state("OFF")
                        logging.info("Heating pump overrun finished")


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

    def _valve_temps_str(self)->str:
        if not settings.VALVE_BOARD_ENABLED:
            return "board disabled in settings (VALVE_BOARD_ENABLED=False)"
        return f"{self.valve_temp_states} ({self.valve_temp_thread.data_age_s():.0f}s old)"

    def __str__(self):
        problems="".join(f"\n            - {p}" for p in alerts.active()) or " none"
        return f"""Problems:{problems}
Safe mode: {self._safe_mode_str()}
Heating:
        Radiators demand: {self.heating}
        Hot water demand: {self.hot_water}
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
