"""Safe mode: with no good reply from the house server for 15 min, the radiators run
30 min in every 2 h and hot water stays off (docs/safe-mode-plan.md).

simpler gets a fake clock (FAKE["t"]), so hours of safe mode run in no time."""
import os, sys, time, json, logging, threading, datetime, types
os.environ["GPIOZERO_PIN_FACTORY"]="mock"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # the repo root
logging.basicConfig(level=logging.CRITICAL)
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import settings
settings.OIL_SENSOR_URL=""  # never send readings to the real server from tests
settings.NOTIFY_URL=""  # never message anyone from tests
settings.VALVE_BOARD_ENABLED=False
settings.SERVER_REQUEST_TIMEOUT_S=1
import simpler, relays, notifier

results=[]
def check(name, cond):
    results.append((name, bool(cond))); print(("PASS " if cond else "FAIL ")+name, flush=True)

# ---- fake clock, month and NTP flag for simpler ----
FAKE={"t":1000.0}
simpler.time=types.SimpleNamespace(monotonic=lambda: FAKE["t"], sleep=time.sleep, time=time.time)
MONTH={"m":1}
simpler.current_month=lambda: MONTH["m"]
simpler.NTP_SYNC_FLAG=os.path.join(os.path.dirname(os.path.abspath(__file__)), "no-such-ntp-flag")

SENT=[]  # notifications
notifier.notify=lambda key, message, ok=False: SENT.append((key, message, ok))

# ---- fake house server ----
MODE={"m":"ok", "heat":False}
class H(BaseHTTPRequestHandler):
    def log_message(self,*a): pass
    def do_GET(self):
        m=MODE["m"]
        if m=="500": self.send_response(500); self.end_headers(); return
        if m=="hang": time.sleep(2)
        now=datetime.datetime.now()
        body={"heating_currently_on":MODE["heat"],"hot_water_currently_on":True,"heating_boost_timeout":now.isoformat(),
              "hot_water_temperature":40.0,"hot_water_last_temp_dt":now.isoformat(),"hot_water_boost_requested":now.isoformat()}
        b=json.dumps(body).encode()
        if m=="garbage": b=b"<html>not json"
        if m=="badfield": b=json.dumps({**body,"heating_currently_on":None,"hot_water_temperature":None}).encode()
        self.send_response(200); self.end_headers(); self.wfile.write(b)
srv=ThreadingHTTPServer(("127.0.0.1",0),H); srv.handle_error=lambda *a: None  # "hang" makes the client give up
threading.Thread(target=srv.serve_forever,daemon=True).start()
GOOD_URL=f"http://127.0.0.1:{srv.server_port}/"
settings.URL_TO_FETCH_SYSTEM_STATE=GOOD_URL
NO_SERVER_URL="http://127.0.0.1:1/"  # nothing listens there: connection refused, like no network

R=relays
def run(ms, mins, step_s=60):
    """Advance the fake clock, doing a control pass every step_s."""
    end=FAKE["t"]+mins*60
    while FAKE["t"]<end-1e-6:
        FAKE["t"]+=min(step_s, end-FAKE["t"]); ms.control_pass()
def rads_heating(ms): return str(ms.heating)=="HEATING" and R.heating_pump.is_on and R.heating_valve.is_on and R.boiler_heat_req.is_on
def rads_off(ms): return str(ms.heating)=="OFF" and not R.heating_pump.is_on and not R.heating_valve.is_on and not R.boiler_heat_req.is_on
def hw_off(ms): return str(ms.hot_water)=="OFF" and not R.hot_water_pump.is_on and not R.hot_water_valve.is_on
def fresh():
    SENT.clear(); R.Relay.reset_all()  # the relays are shared by every MainState
    return simpler.MainState()

# ---- each kind of failure starts safe mode after 15 min, not before ----
for mode in ["no network","500","garbage","badfield","hang"]:
    MODE.update(m="ok", heat=False); settings.URL_TO_FETCH_SYSTEM_STATE=GOOD_URL
    ms=fresh(); ms.control_pass()
    if mode=="no network": settings.URL_TO_FETCH_SYSTEM_STATE=NO_SERVER_URL
    else: MODE["m"]=mode
    run(ms, 14, step_s=120 if mode=="hang" else 60)
    ok_before=not ms.safe_mode and rads_off(ms)
    run(ms, 1.5)
    check(f"'{mode}': no safe mode at 14 min, safe mode by 15.5 min with the valve opening",
          ok_before and ms.safe_mode and str(ms.heating)=="OPENING_VALVE")
settings.URL_TO_FETCH_SYSTEM_STATE=GOOD_URL

# ---- server down from start-up: counts from when the service started ----
MODE.update(m="500")
ms=fresh(); run(ms, 14)
check("down from start-up: off for the first 14 min", not ms.safe_mode and rads_off(ms))
run(ms, 1)
check("down from start-up: safe mode at 15 min", ms.safe_mode and str(ms.heating)=="OPENING_VALVE")
check("  ... 'safe mode ON' notification", any(k=="safe-mode" and "Safe mode ON" in m for k,m,_ in SENT))

# ---- a full cycle, with no valve board data ----
run(ms, 4)   # valve timeout (just over 3 min) -> pump and boiler on
check("valve not confirmed: pump and boiler on after the 3 min timeout", rads_heating(ms))
check("hot water stays off in safe mode", hw_off(ms))
check("status page shows safe mode and the burst", "Safe mode: ON" in str(ms) and "burst 1" in str(ms))
run(ms, 26)  # 30 min since the burst started
check("burst ends at 30 min -> boiler off, pump overrunning", str(ms.heating)=="OVERRUN" and not R.boiler_heat_req.is_on and R.heating_pump.is_on)
run(ms, 3)
check("overrun done -> radiators off", rads_off(ms))
check("status page: between bursts", "between bursts" in str(ms))
run(ms, 86)  # 1 min short of 2 h since the burst started
check("still off just before 2 h", rads_off(ms))
run(ms, 2)
check("second burst at 2 h", str(ms.heating)=="OPENING_VALVE" and ms.safe_mode_bursts==2)
check("hot water still off", hw_off(ms))

# ---- server back during a burst ----
run(ms, 5); assert rads_heating(ms)
MODE.update(m="ok", heat=False); SENT.clear(); ms.control_pass()
check("server back, heating not wanted -> safe mode off, overrun", not ms.safe_mode and str(ms.heating)=="OVERRUN")
check("  ... 'safe mode ended' report with the burst count",
      any(k=="safe-mode" and "ended" in m and "2 heating bursts" in m and not ok for k,m,ok in SENT))
check("  ... hot water back under the server (tank at 40C wanted)", str(ms.hot_water)=="OPENING_VALVE")

MODE.update(m="500"); ms=fresh(); run(ms, 20); assert rads_heating(ms)
MODE.update(m="ok", heat=True); ms.control_pass()
check("server back, heating wanted -> carries on heating", not ms.safe_mode and rads_heating(ms))
run(ms, 60)
check("  ... and keeps heating past the burst length (server in control)", rads_heating(ms))

# ---- a flapping connection can't give extra bursts ----
MODE.update(m="500", heat=False); ms=fresh(); run(ms, 16)   # burst 1 starts at 15 min
check("flapping: first burst", ms.safe_mode_bursts==1 and str(ms.heating)!="OFF")
first_burst=ms.safe_mode_last_burst_mono
for _ in range(3):   # server back for a pass, then away for 16 min, three times
    MODE["m"]="ok"; ms.control_pass(); MODE["m"]="500"; run(ms, 16)
check("flapping: no new burst within 2 h of the first", ms.safe_mode_last_burst_mono==first_burst and rads_off(ms))
run(ms, 136-16*4)  # to 136 min: the first burst started at 15 min
check("flapping: next burst once 2 h have passed", ms.safe_mode_last_burst_mono==first_burst+2*3600 and str(ms.heating)!="OFF")

# ---- the date rule ----
MODE.update(m="ok", heat=False)
MONTH["m"]=7; ms=fresh(); ms.control_pass()   # server answered: its Date matches the Pi's clock
check("server's clock matches the Pi's -> clock trusted", ms.clock_trusted())
MODE["m"]="500"; run(ms, 30)
check("July, clock trusted -> safe mode but no heating", ms.safe_mode and rads_off(ms) and "not heating in summer" in str(ms))

MODE["m"]="500"; ms=fresh(); run(ms, 20)       # never reached the server, no NTP flag
check("July, clock NOT trusted -> heats anyway", not ms.clock_trusted() and ms.safe_mode and str(ms.heating)!="OFF")

flag=os.path.join(os.path.dirname(os.path.abspath(__file__)), "fake-ntp-flag")
open(flag,"w").close(); simpler.NTP_SYNC_FLAG=flag
try:
    ms=fresh(); run(ms, 20)
    check("July, NTP synced since boot -> clock trusted, no heating", ms.clock_trusted() and ms.safe_mode and rads_off(ms))
    MONTH["m"]=1; ms=fresh(); run(ms, 20)
    check("January, clock trusted -> heats", ms.safe_mode and str(ms.heating)!="OFF")
finally:
    os.remove(flag)

MONTH["m"]=10; ms=fresh(); run(ms, 20)
check("October -> heats", ms.safe_mode and str(ms.heating)!="OFF")

# ---- server alert wording ----
check("server alert text mentions safe mode", any("safe mode" in m for k,m,_ in SENT if k=="server") or
      "safe mode" in (simpler.alerts._text.get("server") or ""))

failed=[n for n,ok in results if not ok]
print(f"\n{len(results)-len(failed)}/{len(results)} passed", flush=True)
os._exit(1 if failed else 0)
