import logging
if __name__=="__main__":
    logging.basicConfig(level=logging.DEBUG)

import serial
import time

from dataclasses import dataclass

import threading
import json

PORT='/dev/ttyACM0'
RECONNECT_DELAY_S=5
MAX_LINE_LEN=1000


@dataclass
class ValveTempState:
    OutHW:float
    RetHW:float
    OutRad:float
    RetRad:float
    hw_valve_open:bool
    rad_valve_open:bool
    oil_flowing:bool

    @classmethod
    def new_blank(cls):
        return cls(-10,-10,-10,-10,False,False,False)
    
    def update(self,**new_vals):
        for key,val in new_vals.items():
            setattr(self,key,val)

    def get_hw_valve_open(self):
        return self.hw_valve_open
    
    def get_rad_valve_open(self):
        return self.rad_valve_open

class ValvesTemps(threading.Thread):
    def __init__(self,shared_state:ValveTempState):
        super().__init__()
        self.name="ValvesTempsDaaemon"
        self.state:ValveTempState=shared_state
        self.last_reading_time:float|None=None # time.monotonic() of last good line
        self.stopped=False
        self.stop_requested=False



    def get_live_state(self):
        return self.state
    
    def stop(self):
        self.stop_requested=True
        timeout=time.time()+10 # 10 second timeout on blocking shutdown
        while True:
            if time.time()>timeout:
                logging.error("ValvesTemps failed to stop properly :-(")
                return
            if self.stopped:
                logging.info("ValvesTemps closed properly")
                return
            time.sleep(0.5)




    def data_age_s(self)->float:
        """Seconds since the last good JSON line from the board (inf if none yet)"""
        if self.last_reading_time is None:
            return float("inf")
        return time.monotonic()-self.last_reading_time

    def run(self):
        # Keep (re)connecting until asked to stop: a USB glitch or missing board
        # must not kill this thread, it just makes the data go stale.
        try:
            while not self.stop_requested:
                try:
                    with serial.Serial(PORT,115200,timeout=1) as ser:
                        logging.info(f"Opened serial port {PORT}")
                        self._read_lines(ser)
                except (serial.SerialException,OSError) as e:
                    logging.error(f"Serial port {PORT} problem, retrying in {RECONNECT_DELAY_S}s: {e}")
                    time.sleep(RECONNECT_DELAY_S)
        finally:
            self.stopped=True

    def _read_lines(self,ser):
        ser.reset_input_buffer()
        line=b""
        while not self.stop_requested:
            x=ser.read(1) # reading single bytes at a time to overcome line end inconsistencies!
            if x in (b'\r',b'\n'): # we finished a line
                if line.startswith(b"{"):
                    self._handle_line(line)
                line=b""
            else:
                line+=x
                if len(line)>MAX_LINE_LEN:
                    line=b"" # garbage with no line end, drop it

    def _handle_line(self,line:bytes):
        # A single garbled line must not kill the reader: log it and carry on
        try:
            self.state.update(**json.loads(line.decode("ascii",errors="replace")))
            self.last_reading_time=time.monotonic()
        except (ValueError,TypeError) as e:
            logging.warning(f"Ignoring bad line from valve/temp board: {line[:80]!r} ({e})")



if __name__=="__main__":
    print("Starting")
    shared_state=ValveTempState.new_blank()
    scanner=ValvesTemps(shared_state=shared_state)
    scanner.start()
    while True:
        print(shared_state)
        time.sleep(2)


