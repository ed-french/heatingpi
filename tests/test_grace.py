import os, sys, time, json, logging, threading, datetime
os.environ["GPIOZERO_PIN_FACTORY"]="mock"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # the repo root
logging.basicConfig(level=logging.CRITICAL)
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import settings
settings.OIL_SENSOR_URL=""  # never send readings to the real server from tests
settings.NOTIFY_URL=""  # never message anyone from tests
settings.VALVE_BOARD_ENABLED=False
settings.SERVER_REQUEST_TIMEOUT_S=1
import simpler, relays

results=[]
def check(name, cond):
    results.append((name, bool(cond))); print(("PASS " if cond else "FAIL ")+name, flush=True)

MODE={"m":"ok"}
class H(BaseHTTPRequestHandler):
    def log_message(self,*a): pass
    def do_GET(self):
        m=MODE["m"]
        if m=="500": self.send_response(500); self.end_headers(); return
        if m=="hang": time.sleep(3)
        now=datetime.datetime.now()
        body={"heating_currently_on":True,"hot_water_currently_on":True,"heating_boost_timeout":now.isoformat(),
              "hot_water_temperature":40.0,"hot_water_last_temp_dt":now.isoformat(),"hot_water_boost_requested":now.isoformat()}
        b=json.dumps(body).encode()
        if m=="garbage": b=b"<html>not json"
        if m=="badfield": b=json.dumps({**body,"hot_water_temperature":None}).encode()
        self.send_response(200); self.end_headers(); self.wfile.write(b)
srv=ThreadingHTTPServer(("127.0.0.1",0),H); threading.Thread(target=srv.serve_forever,daemon=True).start()
settings.URL_TO_FETCH_SYSTEM_STATE=f"http://127.0.0.1:{srv.server_port}/"

def all_on(ms):
    return str(ms.heating)=="HEATING" and str(ms.hot_water)=="HEATING" and relays.heating_pump.is_on \
        and relays.hot_water_pump.is_on and relays.boiler_heat_req.is_on
def overrunning(ms):
    return str(ms.heating)=="OVERRUN" and str(ms.hot_water)=="OVERRUN" and relays.heating_pump.is_on         and relays.hot_water_pump.is_on and not relays.boiler_heat_req.is_on
def end_overrun(ms):
    ms.heating._changed_mono-=10*60; ms.hot_water._changed_mono-=10*60; ms.control_pass()
def all_off(ms):
    return str(ms.heating)=="OFF" and str(ms.hot_water)=="OFF" and not any(r.is_on for r in relays.Relay.instances)

# Server down from the start: nothing to fall back on -> stays off
MODE["m"]="500"
ms=simpler.MainState(); ms.control_pass()
check("server down from start -> everything off", all_off(ms))

# Get both circuits heating
MODE["m"]="ok"; ms.control_pass()
ms.heating._changed_mono-=10*60; ms.hot_water._changed_mono-=10*60; ms.control_pass()
check("server ok -> both HEATING", all_on(ms))

for mode in ["500","garbage","badfield","hang"]:
    MODE["m"]=mode; ms.control_pass(); ms.control_pass()
    check(f"server '{mode}' within grace -> keeps heating, no relay changes", all_on(ms))
    MODE["m"]="ok"; ms.control_pass()


MODE["m"]="500"; ms.control_pass()
check("server alert tracking started on failure", "server" in simpler.alerts._first_seen)
ms.last_good_server_mono-=61
ms.control_pass()
check("failing for >60s -> boiler off, pumps overrunning", overrunning(ms))
end_overrun(ms)
check("after overrun -> everything off", all_off(ms))
ms.control_pass()
check("still failing -> stays off", all_off(ms))

MODE["m"]="ok"; ms.control_pass()
check("server back -> valves opening again", str(ms.heating)=="OPENING_VALVE" and str(ms.hot_water)=="OPENING_VALVE")
check("server back -> alert tracking cleared", "server" not in simpler.alerts._first_seen)

# Grace is measured from the last GOOD fetch, not reset by failures
MODE["m"]="500"; ms.last_good_server_mono-=50; ms.control_pass()
check("50s since good -> still on grace", str(ms.heating)=="OPENING_VALVE")
ms.last_good_server_mono-=15; ms.control_pass()
check("65s since good (failures in between) -> off", all_off(ms))  # was only opening: no overrun

failed=[n for n,ok in results if not ok]
print(f"\n{len(results)-len(failed)}/{len(results)} passed", flush=True)
os._exit(1 if failed else 0)
