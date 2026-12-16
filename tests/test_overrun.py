import os, sys, time, json, logging, threading, datetime
os.environ["GPIOZERO_PIN_FACTORY"]="mock"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # the repo root
logging.basicConfig(level=logging.CRITICAL)
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import settings
settings.OIL_SENSOR_URL=""  # never send readings to the real server from tests
settings.NOTIFY_URL=""  # never message anyone from tests
settings.VALVE_BOARD_ENABLED=False
import simpler, relays

results=[]
def check(name, cond):
    results.append((name, bool(cond))); print(("PASS " if cond else "FAIL ")+name, flush=True)

S={}
def demand(heat=False, hw=False, temp=40.0): S.update(heat=heat, hw=hw, temp=temp)
class H(BaseHTTPRequestHandler):
    def log_message(self,*a): pass
    def do_GET(self):
        now=datetime.datetime.now()
        b=json.dumps({"heating_currently_on":S["heat"],"hot_water_currently_on":S["hw"],"heating_boost_timeout":now.isoformat(),
            "hot_water_temperature":S["temp"],"hot_water_last_temp_dt":now.isoformat(),"hot_water_boost_requested":now.isoformat()}).encode()
        self.send_response(200); self.end_headers(); self.wfile.write(b)
srv=ThreadingHTTPServer(("127.0.0.1",0),H); threading.Thread(target=srv.serve_forever,daemon=True).start()
settings.URL_TO_FETCH_SYSTEM_STATE=f"http://127.0.0.1:{srv.server_port}/"

def age(circuit, mins): circuit._changed_mono-=mins*60
def heating_up(ms, circuit):   # OFF -> OPENING_VALVE -> HEATING (via the valve timeout)
    ms.control_pass(); age(circuit, 10); ms.control_pass()
R=relays

# ---- radiators ----
demand(heat=True); ms=simpler.MainState(); heating_up(ms, ms.heating)
check("heating HEATING, boiler on", str(ms.heating)=="HEATING" and R.heating_pump.is_on and R.boiler_heat_req.is_on)
demand(heat=False); ms.control_pass()
check("demand ends -> OVERRUN: boiler off at once", str(ms.heating)=="OVERRUN" and not R.boiler_heat_req.is_on)
check("  ... pump and valve still on", R.heating_pump.is_on and R.heating_valve.is_on)
age(ms.heating, 1.9); ms.control_pass()
check("1.9 min -> still overrunning", str(ms.heating)=="OVERRUN" and R.heating_pump.is_on)
age(ms.heating, 0.15); ms.control_pass()
check("2 min -> OFF, pump and valve off", str(ms.heating)=="OFF" and not R.heating_pump.is_on and not R.heating_valve.is_on)

demand(heat=True); heating_up(ms, ms.heating); demand(heat=False); ms.control_pass()
demand(heat=True); ms.control_pass()
check("demand back during overrun -> HEATING straight away, boiler on", str(ms.heating)=="HEATING"
      and R.heating_pump.is_on and R.heating_valve.is_on and R.boiler_heat_req.is_on)

demand(heat=False); ms.control_pass(); age(ms.heating, 3); ms.control_pass()
demand(heat=True); ms.control_pass(); demand(heat=False); ms.control_pass()
check("demand ends while valve only opening -> OFF at once (pump never ran)", str(ms.heating)=="OFF" and not R.heating_valve.is_on)

# ---- hot water ----
demand(hw=True, temp=40.0); ms=simpler.MainState(); heating_up(ms, ms.hot_water)
check("hot water HEATING", str(ms.hot_water)=="HEATING" and R.hot_water_pump.is_on and R.boiler_heat_req.is_on)
demand(hw=True, temp=47.0); ms.control_pass()
check("tank reaches 47 -> OVERRUN, boiler off, pump on", str(ms.hot_water)=="OVERRUN" and R.hot_water_pump.is_on and not R.boiler_heat_req.is_on)
demand(hw=True, temp=46.0); ms.control_pass()
check("46C during overrun -> no restart (band), still OVERRUN", str(ms.hot_water)=="OVERRUN")
age(ms.hot_water, 2); ms.control_pass()
check("overrun ends -> OFF", str(ms.hot_water)=="OFF" and not R.hot_water_pump.is_on and not R.hot_water_valve.is_on)

# Over-temperature: no overrun, from HEATING or during an overrun
demand(hw=True, temp=40.0); heating_up(ms, ms.hot_water)
demand(hw=True, temp=65.0); ms.control_pass()
check("tank 65C while HEATING -> OFF at once, no overrun", str(ms.hot_water)=="OFF" and not R.hot_water_pump.is_on and not R.boiler_heat_req.is_on)
demand(hw=True, temp=40.0); heating_up(ms, ms.hot_water); demand(hw=False); ms.control_pass()
check("hot water request off -> OVERRUN", str(ms.hot_water)=="OVERRUN")
demand(hw=False, temp=65.0); ms.control_pass()
check("tank 65C during overrun -> OFF at once", str(ms.hot_water)=="OFF" and not R.hot_water_pump.is_on)

# ---- both circuits: one overruns while the other keeps the boiler going ----
demand(heat=True, hw=True, temp=40.0); ms=simpler.MainState(); ms.control_pass()
age(ms.heating, 10); age(ms.hot_water, 10); ms.control_pass()
check("both HEATING", str(ms.heating)=="HEATING" and str(ms.hot_water)=="HEATING")
demand(heat=True, hw=True, temp=47.0); ms.control_pass()
check("hot water overruns, heating still burning -> boiler stays on", str(ms.hot_water)=="OVERRUN"
      and str(ms.heating)=="HEATING" and R.boiler_heat_req.is_on and R.hot_water_pump.is_on)
demand(heat=False, hw=True, temp=47.0); ms.control_pass()
check("both overrunning -> boiler off, both pumps on", str(ms.heating)=="OVERRUN" and str(ms.hot_water)=="OVERRUN"
      and not R.boiler_heat_req.is_on and R.heating_pump.is_on and R.hot_water_pump.is_on)
check("status page shows OVERRUN", "OVERRUN" in str(ms))

# Fail-safe during overrun: everything off at once
import types
exited=[]; simpler.os=types.SimpleNamespace(_exit=lambda c: exited.append(c))
simpler.fail_safe_exit("test")
check("fail-safe during overrun -> all relays off at once", exited==[1] and not any(r.is_on for r in R.Relay.instances))

failed=[n for n,ok in results if not ok]
print(f"\n{len(results)-len(failed)}/{len(results)} passed", flush=True)
os._exit(1 if failed else 0)
