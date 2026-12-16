"""Oil flow (burner on/off) readings sent to the house server: oil_reporter.py.

Most checks call poll() directly with a fake clock; the last ones run the real threads."""
import os, sys, time, json, logging, threading, datetime, types
from urllib.parse import urlparse, parse_qs
os.environ["GPIOZERO_PIN_FACTORY"]="mock"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # the repo root
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import settings
settings.OIL_SENSOR_URL=""  # set to the fake server below; never the real one
settings.NOTIFY_URL=""  # never message anyone from tests
settings.VALVE_BOARD_ENABLED=True
settings.SERVER_REQUEST_TIMEOUT_S=2
import valves_and_temps as vt
vt.PORT="COM_DOES_NOT_EXIST"; vt.RECONNECT_DELAY_S=0.2
import oil_reporter, simpler, relays

results=[]
def check(name, cond):
    results.append((name, bool(cond))); print(("PASS " if cond else "FAIL ")+name, flush=True)

LOGS=[]
class Capture(logging.Handler):
    def emit(self, record): LOGS.append((record.levelno, record.getMessage()))
logging.getLogger().addHandler(Capture()); logging.getLogger().setLevel(logging.INFO)
def oil_logs(text): return [m for _,m in LOGS if text in m]

# ---- fake house server: /systemstate and /oil_sensor ----
GOT=[]; TRIES=[0]; MODE={"m":"ok"}; RELEASE=threading.Event()
class H(BaseHTTPRequestHandler):
    def log_message(self,*a): pass
    def reply(self, code, body): self.send_response(code); self.end_headers(); self.wfile.write(body)
    def do_GET(self):
        u=urlparse(self.path)
        if u.path=="/oil_sensor":
            TRIES[0]+=1
            if MODE["m"]=="500": return self.reply(500,b"")
            if MODE["m"]=="400": return self.reply(400,b"Malformed reading")
            if MODE["m"]=="html": return self.reply(200,b"<html>log in</html>")
            if MODE["m"]=="hang": RELEASE.wait(20)
            GOT.append({k:v[0] for k,v in parse_qs(u.query).items()})
            return self.reply(200,b"OK")
        now=datetime.datetime.now().isoformat()
        self.reply(200,json.dumps({"heating_currently_on":False,"hot_water_currently_on":False,"heating_boost_timeout":now,
            "hot_water_temperature":50.0,"hot_water_last_temp_dt":now,"hot_water_boost_requested":now}).encode())
srv=ThreadingHTTPServer(("127.0.0.1",0),H); srv.handle_error=lambda *a: None
threading.Thread(target=srv.serve_forever,daemon=True).start()
BASE=f"http://127.0.0.1:{srv.server_port}"
settings.URL_TO_FETCH_SYSTEM_STATE=BASE+"/systemstate"
settings.OIL_SENSOR_URL=BASE+"/oil_sensor"

# ---- fake clock for the reporter and the board reader ----
FAKE={"t":1000.0}
fake_time=types.SimpleNamespace(monotonic=lambda: FAKE["t"], sleep=time.sleep, time=time.time)
oil_reporter.time=fake_time; vt.time=fake_time
BOILER={"on":False}
def new():
    GOT.clear(); LOGS.clear(); TRIES[0]=0; MODE["m"]="ok"
    board=vt.ValvesTemps(vt.ValveTempState.new_blank())  # not started: lines are fed in by hand
    return board, oil_reporter.OilReporter(board, lambda: BOILER["on"])
def run(board, rep, secs, oil=None):
    """Advance the clock second by second. oil: the board's signal (a list repeats), None = board silent."""
    for i in range(secs):
        FAKE["t"]+=1
        if oil is not None:
            v=oil[i%len(oil)] if isinstance(oil,list) else oil
            board._handle_line(json.dumps({"OutHW":-10.0,"oil_flowing":v}).encode())
        rep.poll()
def burning(): return [g["burning"] for g in GOT]

# ---- startup ----
b,r=new(); run(b,r,60)
check("no board data yet -> nothing sent", TRIES[0]==0)
run(b,r,10,oil=0)
check("startup: one 'no' after the first good readings", burning()==["no"])
check("  ... all five parameters, as the server wants them",
      GOT[0]=={"burning":"no","scheduled":"no","volts":"0.00","reading":"0","vbus":"0.00"})
b,r=new(); run(b,r,10,oil=1)
check("startup during a burn: one 'yes'", burning()==["yes"])

# ---- changes ----
b,r=new(); run(b,r,10,oil=0); BOILER["on"]=True; run(b,r,4,oil=1)
check("change not sent until it has held", burning()==["no"])
run(b,r,10,oil=1)
check("burner on -> one 'yes', scheduled=yes", burning()==["no","yes"] and GOT[-1]["scheduled"]=="yes")
BOILER["on"]=False; run(b,r,10,oil=0)
check("burner off -> one 'no', scheduled=no", burning()==["no","yes","no"] and GOT[-1]["scheduled"]=="no")
run(b,r,60,oil=[1,0,0]); run(b,r,60,oil=[1,1,0])
check("flickering signal -> nothing sent", burning()==["no","yes","no"])

# ---- 10-minute repeat ----
b,r=new(); run(b,r,10,oil=0); run(b,r,590,oil=0)
check("no repeat before 10 min", len(GOT)==1)
run(b,r,10,oil=0)
check("repeated at 10 min", burning()==["no","no"])
run(b,r,3600,oil=0)
check("about 6 repeats an hour", 5<=len(GOT)-2<=6)

# ---- stale board data ----
b,r=new(); run(b,r,10,oil=1); run(b,r,3600)
check("board goes quiet -> no repeats of the old value", burning()==["yes"])
run(b,r,10,oil=0)
check("board back -> current state sent", burning()==["yes","no"])
b,r=new(); run(b,r,1,oil=1); run(b,r,60)
check("a single reading then silence -> nothing sent", TRIES[0]==0)

# ---- server failing: retry with the current state, quiet log ----
for mode in ["500","400","html"]:
    b,r=new(); MODE["m"]=mode; run(b,r,10,oil=1)
    ok=TRIES[0]==1 and not GOT; MODE["m"]="ok"; run(b,r,40,oil=1)
    check(f"server replies '{mode}' -> retried after 30 s, then accepted", ok and burning()==["yes"])
b,r=new(); run(b,r,10,oil=0); MODE["m"]="500"; LOGS.clear(); run(b,r,300,oil=1); run(b,r,300,oil=0); run(b,r,300,oil=1)
check("server failing -> tries no more than every 30 s", 20<=TRIES[0]-1<=31)
check("  ... one warning, not one per try", len(oil_logs("report failed"))==1)
MODE["m"]="ok"; run(b,r,40,oil=1)
check("server back -> only the current state, nothing replayed", burning()==["no","yes"])
check("  ... and one 'working again' line", len(oil_logs("working again"))==1)
MODE["m"]="500"; LOGS.clear(); run(b,r,600,oil=1); run(b,r,3*3600,oil=1)
check("failing for 3 h -> about one warning an hour", 3<=len(oil_logs("report failed"))<=4)
b,r=new(); url=settings.OIL_SENSOR_URL; settings.OIL_SENSOR_URL="http://127.0.0.1:1/oil_sensor"
oil_reporter.SEND_TIMEOUT_S=1; run(b,r,10,oil=1); settings.OIL_SENSOR_URL=url; run(b,r,40,oil=1)
check("server unreachable -> retried once it's back", burning()==["yes"])

# ---- real threads: a hanging server can't hold up the control loop ----
oil_reporter.time=time; vt.time=time; settings.OIL_STEADY_S=0.2; oil_reporter.SEND_TIMEOUT_S=15
GOT.clear(); TRIES[0]=0; MODE["m"]="hang"
ms=simpler.MainState()
def feeder():
    while True: ms.valve_temp_thread._handle_line(b'{"oil_flowing":1}'); time.sleep(0.1)
threading.Thread(target=feeder,daemon=True).start()
rep=oil_reporter.start_if_enabled(ms.valve_temp_thread, lambda: relays.boiler_heat_req.is_on)
end=time.time()+5
while TRIES[0]==0 and time.time()<end: time.sleep(0.05)
t0=time.time(); ms.control_pass(); ms.control_pass(); took=time.time()-t0
check("server hanging mid-send -> control passes not held up", TRIES[0]==1 and not GOT and took<2)
RELEASE.set(); end=time.time()+5
while not GOT and time.time()<end: time.sleep(0.05)
check("slow reply still counts as sent", burning()==["yes"])
rep.poll=lambda: 1/0; LOGS.clear(); time.sleep(1.5)
check("unexpected error in the thread -> keeps running, logged once", rep.is_alive() and len(oil_logs("report failed"))==1)

# ---- switched on from the main thread's run(), and off when the URL is empty ----
calls=[]; real_start=oil_reporter.start_if_enabled
oil_reporter.start_if_enabled=lambda board, req: calls.append((board, req()))
ms2=simpler.MainState(); ms2.start(); time.sleep(1)
check("MainState.run starts the reporter with its board reader", calls==[(ms2.valve_temp_thread, False)] and ms2.is_alive())
oil_reporter.start_if_enabled=real_start
settings.OIL_SENSOR_URL=""; n=TRIES[0]
check("empty URL -> not started", real_start(ms.valve_temp_thread, lambda: False) is None)
settings.OIL_SENSOR_URL=BASE; settings.VALVE_BOARD_ENABLED=False
check("valve board disabled -> not started", real_start(ms.valve_temp_thread, lambda: False) is None)
settings.VALVE_BOARD_ENABLED=True
class Broken:
    def __init__(self,*a): raise RuntimeError("can't start new thread")
oil_reporter.OilReporter=Broken
check("reporter can't start -> no exception reaches the heating", real_start(None, None) is None)

failed=[n for n,ok in results if not ok]
print(f"\n{len(results)-len(failed)}/{len(results)} passed", flush=True)
os._exit(1 if failed else 0)
