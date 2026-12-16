"""
Sends the burner's oil flow signal (on/off, from the valve board) to the house server's
/oil_sensor endpoint, which records burn time for its "Oil burn by day" graph.

A reading is sent when the signal changes, every OIL_REPORT_INTERVAL_MINS regardless (so the
server can tell "not burning" from "not reporting"), and once at startup.

- It runs in its own thread and only reads shared state, so a slow or dead server can't
  hold up the control loop.
- Nothing is sent while the valve board's data is stale or has never arrived.
- Readings are never queued: the server timestamps them on arrival, so a failed send is
  retried with whatever the state is by then.

If settings.OIL_SENSOR_URL is empty, the thread isn't started.
"""
import logging
import threading
import time

import requests

import settings

POLL_INTERVAL_S=0.5       # the board samples about once a second
RETRY_DELAY_S=30          # after a failed send
SEND_TIMEOUT_S=60         # the server can wait 30 s for its log file before it even starts
FAILURE_LOG_INTERVAL_S=3600 # repeated failures are logged this often


class OilReporter(threading.Thread):
    def __init__(self,valve_temp_thread,boiler_requested):
        """valve_temp_thread: the ValvesTemps reader.
        boiler_requested: callable, whether the Pi is asking the boiler to burn."""
        super().__init__(name="OilReporter",daemon=True)
        self.board=valve_temp_thread
        self.boiler_requested=boiler_requested
        # The value being seen now, and the board reading (monotonic time) it was first seen in
        self._candidate:bool|None=None
        self._candidate_since=0.0
        self._last_sent:bool|None=None # last value the server accepted
        self._last_sent_mono=0.0
        self._next_try_mono=0.0
        self._failures=0
        self._failure_logged_mono=0.0

    def run(self):
        while True:
            try:
                self.poll()
            except Exception as e:
                self._failed(e)
            time.sleep(POLL_INTERVAL_S)

    def steady_burning(self)->bool|None:
        """The burner state once it has held for OIL_STEADY_S, or None if it isn't known:
        stale board data, or the signal has only just changed."""
        if self.board.data_age_s()>=settings.VALVE_DATA_MAX_AGE_S:
            self._candidate=None
            return None
        burning=bool(self.board.state.oil_flowing)
        reading_time=self.board.last_reading_time
        if burning!=self._candidate:
            self._candidate=burning
            self._candidate_since=reading_time
        # Measured between board readings, so one reading followed by silence never counts as steady
        if reading_time-self._candidate_since<settings.OIL_STEADY_S:
            return None
        return burning

    def poll(self)->None:
        burning=self.steady_burning()
        now=time.monotonic()
        if burning is None or now<self._next_try_mono:
            return
        if burning==self._last_sent and now-self._last_sent_mono<settings.OIL_REPORT_INTERVAL_MINS*60:
            return
        try:
            self._send(burning)
        except Exception as e:
            self._failed(e)
            return
        if self._failures:
            logging.info(f"Oil flow reports working again after {self._failures} failures")
            self._failures=0
        self._last_sent=burning
        self._last_sent_mono=now

    def _send(self,burning:bool)->None:
        """Raises unless the server accepted the reading."""
        r=requests.get(settings.OIL_SENSOR_URL,timeout=SEND_TIMEOUT_S,
                       params={"burning":"yes" if burning else "no",
                               "scheduled":"yes" if self.boiler_requested() else "no",
                               # Required by the server, but only meant something on the old battery sensor
                               "volts":"0.00","reading":"0","vbus":"0.00"})
        r.raise_for_status()
        if r.text.strip()!="OK":
            raise ValueError(f"unexpected reply {r.text[:80]!r}")
        logging.info(f"Oil flow reported: burning={burning}")

    def _failed(self,e:Exception)->None:
        now=time.monotonic()
        self._next_try_mono=now+RETRY_DELAY_S
        self._failures+=1
        if self._failures==1 or now-self._failure_logged_mono>=FAILURE_LOG_INTERVAL_S:
            self._failure_logged_mono=now
            logging.warning(f"Oil flow report failed ({self._failures} in a row), retrying every {RETRY_DELAY_S}s: {e}")


def start_if_enabled(valve_temp_thread,boiler_requested)->OilReporter|None:
    """Never raises: the heating must run whether or not this does."""
    try:
        if not settings.OIL_SENSOR_URL or not settings.VALVE_BOARD_ENABLED:
            logging.info("Oil flow reports are off (OIL_SENSOR_URL empty or valve board disabled)")
            return None
        reporter=OilReporter(valve_temp_thread,boiler_requested)
        reporter.start()
        return reporter
    except Exception:
        logging.exception("Couldn't start oil flow reports; heating control carries on without them")
        return None
