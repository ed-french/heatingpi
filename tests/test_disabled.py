import os, sys, time, json, logging, threading, datetime
REAL_EXIT=os._exit
os.environ["GPIOZERO_PIN_FACTORY"]="mock"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # the repo root
logging.basicConfig(level=logging.INFO, format="%(threadName)s %(levelname)s: %(message)s")
from http.server import BaseHTTPRequestHandler, HTTPServer
import serial
opened=[]
class Boom:
    def __init__(self,*a,**k): opened.append(a); raise AssertionError("serial port opened!")
serial.Serial=Boom
import settings
settings.OIL_SENSOR_URL=""  # never send readings to the real server from tests
settings.NOTIFY_URL=""  # never message anyone from tests
settings.VALVE_BOARD_ENABLED=False
import simpler, relays
results=[]
def check(n,c): results.append(bool(c)); print(("PASS " if c else "FAIL ")+n)
P={"heating_currently_on":True,"hot_water_currently_on":True,"heating_boost_timeout":"2026-11-30T10:00:00",
   "hot_water_temperature":40.0,"hot_water_last_temp_dt":__import__("datetime").datetime.now().isoformat(),"hot_water_boost_requested":"2026-11-30T10:00:00"}
class H(BaseHTTPRequestHandler):
    def log_message(self,*a): pass
    def do_GET(self):
        b=json.dumps(P).encode(); self.send_response(200); self.end_headers(); self.wfile.write(b)
srv=HTTPServer(("127.0.0.1",0),H); threading.Thread(target=srv.serve_forever,daemon=True).start()
settings.URL_TO_FETCH_SYSTEM_STATE=f"http://127.0.0.1:{srv.server_port}/"

ms=simpler.MainState()
time.sleep(0.5)
check("serial thread not started", not ms.valve_temp_thread.is_alive() and not opened)
ms.control_pass()
check("demand -> OPENING_VALVE, boiler off", str(ms.hot_water)=="OPENING_VALVE" and str(ms.heating)=="OPENING_VALVE" and not relays.boiler_heat_req.is_on)
# pretend the timeout has elapsed
past=datetime.datetime.now()-datetime.timedelta(minutes=settings.VALVE_OPEN_TIMEOUT_MINS+0.1)
ms.hot_water._changed_mono-=10*60; ms.heating._changed_mono-=10*60
ms.control_pass()
check("after timeout -> HEATING, pumps + boiler on", str(ms.hot_water)=="HEATING" and str(ms.heating)=="HEATING"
      and relays.hot_water_pump.is_on and relays.heating_pump.is_on and relays.boiler_heat_req.is_on)
s=str(ms); check("status page says disabled", "board disabled" in s)
# main loop doesn't fail-safe exit just because the serial thread isn't running
exits=[]; simpler.os._exit=lambda c: exits.append(c)
REAL_SLEEP=time.sleep
ms.start(); REAL_SLEEP(1.5)
check("main loop runs without fail-safe exit", ms.is_alive() and exits==[])
check("serial never opened overall", not opened)
print("ALL PASS" if all(results) else "SOME FAILED")
REAL_EXIT(0 if all(results) else 1)
