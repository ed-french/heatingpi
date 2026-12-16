import os, sys, time, json, logging, threading
REAL_EXIT=os._exit
os.environ["GPIOZERO_PIN_FACTORY"]="mock"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # the repo root
logging.basicConfig(level=logging.INFO, format="%(threadName)s %(levelname)s: %(message)s")
from http.server import BaseHTTPRequestHandler, HTTPServer

import settings
settings.OIL_SENSOR_URL=""  # never send readings to the real server from tests
settings.NOTIFY_URL=""  # never message anyone from tests
settings.SERVER_REQUEST_TIMEOUT_S=2
settings.VALVE_BOARD_ENABLED=True
import valves_and_temps as vt
vt.RECONNECT_DELAY_S=0.2
vt.PORT="COM_DOES_NOT_EXIST"
import simpler, relays

results=[]
def check(name, cond):
    results.append((name, bool(cond))); print(("PASS " if cond else "FAIL ")+name)

# --- fake house server ---
PAYLOAD={"heating_currently_on":True,"hot_water_currently_on":True,
 "heating_boost_timeout":"2026-11-30T10:00:00","hot_water_temperature":40.0,
 "hot_water_last_temp_dt":__import__("datetime").datetime.now().isoformat(),"hot_water_boost_requested":"2026-11-30T10:00:00"}
MODE={"m":"ok"}
class H(BaseHTTPRequestHandler):
    def log_message(self,*a): pass
    def do_GET(self):
        if MODE["m"]=="hang": time.sleep(5)
        body=dict(PAYLOAD)
        if MODE["m"]=="null": body["hot_water_temperature"]=None
        b=json.dumps(body).encode()
        self.send_response(200); self.end_headers(); self.wfile.write(b)
srv=HTTPServer(("127.0.0.1",0),H); threading.Thread(target=srv.serve_forever,daemon=True).start()
settings.URL_TO_FETCH_SYSTEM_STATE=f"http://127.0.0.1:{srv.server_port}/"

# 1. missing serial port: thread keeps retrying, data stale
ms=simpler.MainState()
time.sleep(1)
check("serial thread survives missing port", ms.valve_temp_thread.is_alive())
check("data age infinite before any reading", ms.valve_temp_thread.data_age_s()==float("inf"))

# 2. bad lines don't kill the parser
t=ms.valve_temp_thread
t._handle_line(b'{"OutHW": 1.5, garbage')
t._handle_line(b'{"OutHW": \xff\xfe}')
check("bad lines ignored, still no fresh data", t.data_age_s()==float("inf"))
t._handle_line(b'{"OutHW": 50.5, "hw_valve_open": 1, "rad_valve_open": 1}')
check("good line parsed", ms.valve_temp_states.OutHW==50.5 and t.data_age_s()<1)

# 3. control pass with fresh 'open' flags -> pumps + boiler on
ms.control_pass(); ms.control_pass()
check("fresh open flags -> HEATING both", str(ms.hot_water)=="HEATING" and str(ms.heating)=="HEATING" and relays.boiler_heat_req.is_on)

# 4. stale flags are ignored (stay OPENING_VALVE, pump off)
relays.Relay.reset_all(); ms.hot_water.change_state("OFF"); ms.heating.change_state("OFF")
t.last_reading_time=time.monotonic()-999
ms.control_pass(); ms.control_pass()
check("stale open flags ignored", str(ms.hot_water)=="OPENING_VALVE" and not relays.hot_water_pump.is_on and not relays.boiler_heat_req.is_on)

# 5. null temperature from server -> treated as everything off, no crash
MODE["m"]="null"; before=(str(ms.hot_water),str(ms.heating)); ms.control_pass()
ok_grace=(str(ms.hot_water),str(ms.heating))==before
ms.last_good_server_mono-=61; ms.control_pass()
check("null temp -> no crash, last state kept in grace, then off", ok_grace and str(ms.hot_water)=="OFF" and str(ms.heating)=="OFF")

# 6. hanging server -> times out
MODE["m"]="hang"; t0=time.monotonic(); ms.control_pass(); dt=time.monotonic()-t0
check(f"hanging server times out ({dt:.1f}s)", dt<4)
MODE["m"]="ok"

# 7. exception in loop -> relays off + exit(1)
exits=[]
simpler.os._exit=lambda code: exits.append(code)
relays.boiler_heat_req.on()
def boom(): raise RuntimeError("simulated bug")
ms.control_pass=boom
ms.start(); ms.join(3)
check("crash -> fail_safe_exit(1) with relays off", exits==[1] and not any(r.is_on for r in relays.Relay.instances))

print("ALL PASS" if all(ok for _,ok in results) else "SOME FAILED")
REAL_EXIT(0 if all(ok for _,ok in results) else 1)
