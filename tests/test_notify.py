import os, sys, time, json, logging, threading, datetime, types
os.environ["GPIOZERO_PIN_FACTORY"]="mock"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # the repo root
logging.basicConfig(level=logging.CRITICAL)
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer as HTTPServer

import settings
settings.OIL_SENSOR_URL=""  # never send readings to the real server from tests
settings.NOTIFY_URL=""  # set to the fake server below before anything can send
settings.VALVE_BOARD_ENABLED=True
settings.SERVER_REQUEST_TIMEOUT_S=2
import valves_and_temps as vt
vt.PORT="COM_DOES_NOT_EXIST"; vt.RECONNECT_DELAY_S=0.2
import notifier, simpler, relays
from notifier import alerts
notifier.RETRY_DELAYS_S=[0.3,0.3]

results=[]
def check(name, cond):
    results.append((name, bool(cond))); print(("PASS " if cond else "FAIL ")+name, flush=True)

# ---- fake house server: /systemstate and /device_fault ----
STATE={}
def reset_state(**kw):
    STATE.clear(); STATE.update(temp=40.0, hw_on=False, heat_on=False, reading_age_min=2); STATE.update(kw)
reset_state()
GOT=[]; FAULT_MODE={"m":"ok","fail_count":0}
class H(BaseHTTPRequestHandler):
    def log_message(self,*a): pass
    def do_GET(self):
        now=datetime.datetime.now()
        body={"heating_currently_on":STATE["heat_on"],"hot_water_currently_on":STATE["hw_on"],
              "heating_boost_timeout":now.isoformat(),"hot_water_temperature":STATE["temp"],
              "hot_water_last_temp_dt":(now-datetime.timedelta(minutes=STATE["reading_age_min"])).isoformat(),
              "hot_water_boost_requested":now.isoformat()}
        b=json.dumps(body).encode(); self.send_response(200); self.end_headers(); self.wfile.write(b)
    def do_POST(self):
        data=json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if FAULT_MODE["m"]=="hang": time.sleep(5)
        if FAULT_MODE["m"]=="fail_once" and FAULT_MODE["fail_count"]==0:
            FAULT_MODE["fail_count"]+=1; self.send_response(500); self.end_headers(); return
        GOT.append(data); self.send_response(200); self.end_headers(); self.wfile.write(b"sent\n")
srv=HTTPServer(("127.0.0.1",0),H); threading.Thread(target=srv.serve_forever,daemon=True).start()
BASE=f"http://127.0.0.1:{srv.server_port}"
settings.URL_TO_FETCH_SYSTEM_STATE=BASE+"/systemstate"
settings.NOTIFY_URL=BASE+"/device_fault"

def wait_for(pred, t=4):
    end=time.time()+t
    while time.time()<end:
        if pred(): return True
        time.sleep(0.05)
    return pred()
def got(device, status=None, contains=""):
    return [g for g in GOT if g["device"]==device and (status is None or g["status"]==status) and contains in g["message"]]
def backdate(key, secs):
    alerts._first_seen[key]-=secs

# ---- startup ----
notifier._uptime_mins=lambda: 2.0
notifier.report_startup()
check("startup soon after boot -> fault 'Pi rebooted'", wait_for(lambda: got("heatingpi","fault","Pi rebooted")))
notifier._uptime_mins=lambda: 500.0
notifier.report_startup()
check("service restart -> ok 'running again'", wait_for(lambda: got("heatingpi","ok","running again")))

ms=simpler.MainState(); t=ms.valve_temp_thread
def feed(hw=0, rad=0): t._handle_line(json.dumps({"OutHW":50,"hw_valve_open":hw,"rad_valve_open":rad}).encode())

# ---- valve board silent ----
ms.control_pass()
check("board silent: not reported straight away", not got("heatingpi-valve-board"))
backdate("valve-board", 3*60); ms.control_pass()
check("board silent 3 min -> fault", wait_for(lambda: got("heatingpi-valve-board","fault","none received")))
feed(); ms.control_pass()
check("board data back -> ok", wait_for(lambda: got("heatingpi-valve-board","ok")))

# ---- house server unreachable ----
settings.URL_TO_FETCH_SYSTEM_STATE="http://127.0.0.1:1/systemstate"
feed(); ms.control_pass()
check("server down: not reported straight away", not got("heatingpi-server"))
backdate("server", 6*60); feed(); ms.control_pass()
check("server down 6 min -> fault", wait_for(lambda: got("heatingpi-server","fault","house server")))
settings.URL_TO_FETCH_SYSTEM_STATE=BASE+"/systemstate"
feed(); ms.control_pass()
check("server back -> ok, says how long", wait_for(lambda: got("heatingpi-server","ok","Cleared after 6 min")))

# ---- tank too hot (immediately), only cleared by a real reading ----
reset_state(temp=65.0); feed(); ms.control_pass()
check("tank 65C -> fault", wait_for(lambda: got("heatingpi-tank-hot","fault","65.0C")))
settings.URL_TO_FETCH_SYSTEM_STATE="http://127.0.0.1:1/systemstate"; n=len(GOT)
feed(); ms.control_pass(); time.sleep(0.5)
check("server down doesn't falsely clear tank-hot", not got("heatingpi-tank-hot","ok") and "tank-hot" in alerts._raised)
settings.URL_TO_FETCH_SYSTEM_STATE=BASE+"/systemstate"
reset_state(temp=50.0); feed(); ms.control_pass()
check("tank cools -> ok", wait_for(lambda: got("heatingpi-tank-hot","ok")))

# ---- old tank reading, only while hot water wanted ----
reset_state(reading_age_min=60); feed(); ms.control_pass(); time.sleep(0.4)
check("old reading, hot water not wanted -> nothing", not got("heatingpi-tank-reading"))
reset_state(reading_age_min=60, hw_on=True); feed(); ms.control_pass()
check("old reading, hot water wanted -> fault", wait_for(lambda: got("heatingpi-tank-reading","fault","60 min old")))
reset_state(hw_on=True, temp=50.0); feed(); ms.control_pass()
check("fresh reading -> ok", wait_for(lambda: got("heatingpi-tank-reading","ok")))

# ---- valve timeout with the board working: reported; cleared when it confirms ----
reset_state(hw_on=True, temp=40.0); feed(); ms.control_pass()
check("hot water OPENING_VALVE", str(ms.hot_water)=="OPENING_VALVE")
ms.hot_water._changed_mono-=4*60; feed(hw=0); ms.control_pass()
check("valve timeout -> fault, pump on", wait_for(lambda: got("heatingpi-hw-valve","fault","didn't confirm")) and relays.hot_water_pump.is_on)
feed(hw=1); ms.control_pass()
check("valve confirms -> ok", wait_for(lambda: got("heatingpi-hw-valve","ok","confirmed open")))

# ---- valve timeout with the board silent: only the board alert, not a valve alert ----
reset_state(heat_on=True); feed(); ms.control_pass()
t.last_reading_time=time.monotonic()-999
ms.heating._changed_mono-=4*60; ms.control_pass(); time.sleep(0.4)
check("board silent + timeout -> no heating-valve alert", not got("heatingpi-heating-valve") and relays.heating_pump.is_on)

# ---- reminder ----
n=len(got("heatingpi-valve-board"))
backdate("valve-board",3*60); ms.control_pass()   # raise (board silent since above)
wait_for(lambda: len(got("heatingpi-valve-board"))>n)
alerts._raised["valve-board"]-=13*3600; ms.control_pass()
check("still active after 12h -> reminder", wait_for(lambda: got("heatingpi-valve-board","fault","Still a problem")))
check("status page lists active problem", "No data from the valve board" in str(ms))

# ---- under-voltage ----
notifier.subprocess=types.SimpleNamespace(run=lambda *a,**k: types.SimpleNamespace(stdout="throttled=0x50000\n"))
notifier.check_undervoltage()
check("under-voltage since boot -> fault", wait_for(lambda: got("heatingpi-power","fault","0x50000")))

# ---- delivery: retry, truncation, never blocks the control loop ----
FAULT_MODE["m"]="fail_once"; notifier.notify("retrytest","hello")
check("server error -> retried and delivered", wait_for(lambda: got("heatingpi-retrytest","fault","hello")))
FAULT_MODE["m"]="ok"; notifier.notify("long","x"*500)
check("message cut to 300 chars", wait_for(lambda: got("heatingpi-long")) and len(got("heatingpi-long")[0]["message"])==300)
FAULT_MODE["m"]="hang"
t0=time.time()
for i in range(5): notifier.notify("hangtest",f"m{i}")
alerts.update("x",True,"y"); feed(); ms.control_pass()
check("notify server hanging -> control loop not held up", time.time()-t0<3)
FAULT_MODE["m"]="ok"

# ---- fail-safe exit: relays off, message sent before exit ----
relays.heating_pump.on()
exited=[]
simpler.os=types.SimpleNamespace(_exit=lambda c: exited.append(c))   # only simpler's view of os
time.sleep(1)
simpler.fail_safe_exit("control loop failed: RuntimeError: simulated")
check("fail-safe: relays off, exit(1)", exited==[1] and not relays.heating_pump.is_on)
check("fail-safe: fault sent synchronously", bool(got("heatingpi","fault","FAIL-SAFE EXIT") and "simulated" in got("heatingpi","fault","FAIL-SAFE")[0]["message"]))

# ---- NOTIFY_URL empty: log only, nothing sent ----
settings.NOTIFY_URL=""; n=len(GOT)
notifier.notify("quiet","x"); notifier.send_now("quiet","y"); time.sleep(0.5)
check("NOTIFY_URL empty -> nothing sent", len(GOT)==n)

failed=[n for n,ok in results if not ok]
print(f"\n{len(results)-len(failed)}/{len(results)} passed", flush=True)
os._exit(1 if failed else 0)
