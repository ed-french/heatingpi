import os, sys, time, json, logging, threading, datetime, email.utils
os.environ["GPIOZERO_PIN_FACTORY"]="mock"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # the repo root
logging.basicConfig(level=logging.WARNING, format="%(levelname)s: %(message)s")
from http.server import BaseHTTPRequestHandler, HTTPServer

import settings
settings.OIL_SENSOR_URL=""  # never send readings to the real server from tests
settings.NOTIFY_URL=""  # never message anyone from tests
settings.VALVE_BOARD_ENABLED=False
settings.SERVER_REQUEST_TIMEOUT_S=2
import simpler, relays

results=[]
def check(name, cond):
    results.append((name, bool(cond))); print(("PASS " if cond else "FAIL ")+name, flush=True)

# Fake server: CFG controls the tank temperature, the reading's age and the Date header
CFG={}
def reset_cfg():
    CFG.clear(); CFG.update(temp=40.0, hw_on=True, heat_on=False, reading_age_min=2, date_offset_min=0, date="normal", ts_suffix="")
class H(BaseHTTPRequestHandler):
    def log_message(self,*a): pass
    def date_time_string(self, timestamp=None):  # what send_response puts in the Date header
        if CFG["date"]=="none": return None
        if CFG["date"]=="garbage": return "not a date"
        return email.utils.formatdate(time.time()+CFG["date_offset_min"]*60, usegmt=True)
    def send_header(self, k, v):
        if k=="Date" and v is None: return
        super().send_header(k, v)
    def do_GET(self):
        server_now=datetime.datetime.now()+datetime.timedelta(minutes=CFG["date_offset_min"])
        reading=(server_now-datetime.timedelta(minutes=CFG["reading_age_min"])).isoformat()+CFG["ts_suffix"]
        body={"heating_currently_on":CFG["heat_on"],"hot_water_currently_on":CFG["hw_on"],
              "heating_boost_timeout":"2026-11-30T10:00:00","hot_water_temperature":CFG["temp"],
              "hot_water_last_temp_dt":reading,"hot_water_boost_requested":"2026-11-30T10:00:00"}
        b=json.dumps(body).encode()
        self.send_response(200); self.send_header("Content-Type","application/json"); self.end_headers(); self.wfile.write(b)
srv=HTTPServer(("127.0.0.1",0),H); threading.Thread(target=srv.serve_forever,daemon=True).start()
URL=f"http://127.0.0.1:{srv.server_port}/"
settings.URL_TO_FETCH_SYSTEM_STATE=URL

def wanted(heating_now=True, **kw):
    reset_cfg(); CFG.update(kw)
    return simpler.hot_water_wanted(simpler.get_main_system_state(URL), heating_now=heating_now)

# --- item 2: reading age, measured by the server's clock ---
check("fresh reading, cool tank -> heat", wanted() is True)
check("tank at 47 -> no heat (normal off)", wanted(temp=47.0) is False)
check("hot water not requested -> no heat", wanted(hw_on=False) is False)
check("reading 21 min old -> no heat", wanted(reading_age_min=21) is False)
check("reading 19 min old -> heat", wanted(reading_age_min=19) is True)
check("reading 10 min in the future -> no heat", wanted(reading_age_min=-10) is False)
check("reading 1 min in the future (jitter) -> heat", wanted(reading_age_min=-1) is True)
# Server clock 3 h ahead of the Pi, reading 2 min old by the server: still fresh
check("server clock 3h ahead of Pi, fresh by server -> heat", wanted(date_offset_min=180) is True)
check("server clock 3h behind Pi, fresh by server -> heat", wanted(date_offset_min=-180) is True)
check("server clock 3h ahead, stale by server -> no heat", wanted(date_offset_min=180, reading_age_min=30) is False)
check("no Date header -> falls back to Pi clock (fresh) -> heat", wanted(date="none") is True)
check("garbage Date header -> falls back to Pi clock -> heat", wanted(date="garbage") is True)
check("no Date header, stale by Pi clock -> no heat", wanted(date="none", reading_age_min=20) is False)
# Timestamp sent with a timezone: converted to local, still works
off=datetime.datetime.now().astimezone().strftime("%z"); off=off[:3]+":"+off[3:]
check("timestamp with tz offset -> heat", wanted(ts_suffix=off) is True)

# --- item 1: over-temperature cutoff ---
check("tank at 64 -> no heat", wanted(temp=64.0) is False)
check("tank at 70, hot water not requested -> no heat", wanted(temp=70.0, hw_on=False) is False)
check("tank at 63.9 -> no heat (above off temp anyway)", wanted(temp=63.9) is False)
# Shutdown applies even if settings were changed so OFF temp is above shutdown
old=settings.HOT_WATER_OFF_TEMPERATURE; settings.HOT_WATER_OFF_TEMPERATURE=80
check("cutoff overrides a too-high OFF temperature", wanted(temp=65.0) is False and wanted(temp=60.0) is True)
settings.HOT_WATER_OFF_TEMPERATURE=old

# Full control pass: hot water heating, then tank overheats -> valve, pump, boiler off
reset_cfg()
ms=simpler.MainState()
ms.control_pass()
ms.hot_water._changed_mono-=10*60   # valve timeout passes
ms.control_pass()
check("control pass: hot water HEATING, boiler on", str(ms.hot_water)=="HEATING" and relays.hot_water_pump.is_on and relays.boiler_heat_req.is_on)
CFG["temp"]=65.0
ms.control_pass()
check("control pass: overheat -> HW valve, pump, boiler off", str(ms.hot_water)=="OFF" and not relays.hot_water_valve.is_on
      and not relays.hot_water_pump.is_on and not relays.boiler_heat_req.is_on)
reset_cfg(); CFG["reading_age_min"]=30
ms.control_pass()
check("control pass: stale reading -> stays OFF", str(ms.hot_water)=="OFF" and not relays.hot_water_valve.is_on)

# --- item 3: valve timeout ignores wall-clock jumps ---
reset_cfg(); CFG.update(hw_on=False, heat_on=True)
ms2=simpler.MainState()
ms2.control_pass()
check("heating OPENING_VALVE", str(ms2.heating)=="OPENING_VALVE")
real_dt=datetime.datetime
class JumpedDT(real_dt):
    @classmethod
    def now(cls, tz=None): return real_dt.now(tz)+datetime.timedelta(hours=5)
simpler.datetime.datetime=JumpedDT
try:
    ms2.control_pass()
finally:
    simpler.datetime.datetime=real_dt
check("wall clock jumps +5h -> no timeout, pump still off", str(ms2.heating)=="OPENING_VALVE" and not relays.heating_pump.is_on)
ms2.heating._changed_mono-=3.1*60
ms2.control_pass()
check("3.1 real minutes -> timeout fires, pump on", str(ms2.heating)=="HEATING" and relays.heating_pump.is_on)

# Server unreachable -> fallback state doesn't crash hot_water_wanted
check("unreachable server -> no heat, no crash", simpler.hot_water_wanted(simpler.get_main_system_state("http://127.0.0.1:1/"), heating_now=True) is False)

# --- item 4: hysteresis, start below 45, keep going until 47 ---
check("not heating, 46C -> don't start", wanted(heating_now=False, temp=46.0) is False)
check("not heating, 45.0C -> don't start", wanted(heating_now=False, temp=45.0) is False)
check("not heating, 44.9C -> start", wanted(heating_now=False, temp=44.9) is True)
check("heating, 46.9C -> keep going", wanted(heating_now=True, temp=46.9) is True)
check("heating, 47.0C -> stop", wanted(heating_now=True, temp=47.0) is False)
check("heating, stale reading -> stop", wanted(heating_now=True, temp=40.0, reading_age_min=30) is False)
check("heating, 64C -> stop", wanted(heating_now=True, temp=64.0) is False)

reset_cfg(); CFG.update(temp=46.0)
ms3=simpler.MainState()
seq=[]
for temp in [46.0, 44.5, 45.5, 46.5, "timeout", 47.0, 46.0, 45.0, 44.9, 47.0, 46.0, "timeout", 45.5, 44.9]:
    if temp=="timeout":  # valve timeout / pump overrun time passes
        ms3.hot_water._changed_mono-=10*60; ms3.control_pass(); seq.append(("timeout", str(ms3.hot_water))); continue
    CFG["temp"]=temp; ms3.control_pass(); seq.append((temp, str(ms3.hot_water)))
print("   sequence:", seq)
check("control pass sequence follows the 45-47 band", [s for _,s in seq]==
      ["OFF","OPENING_VALVE","OPENING_VALVE","OPENING_VALVE","HEATING",   # start below 45, keep going
       "OVERRUN","OVERRUN","OVERRUN","HEATING",                            # 47 stops; 44.9 resumes from overrun
       "OVERRUN","OVERRUN","OFF","OFF","OPENING_VALVE"])                   # overrun ends; 45.5 stays off
CFG["hw_on"]=False; ms3.control_pass()
check("hot water switched off by the server mid-band -> stop (was only opening)", str(ms3.hot_water)=="OFF")

failed=[n for n,ok in results if not ok]
print(f"\n{len(results)-len(failed)}/{len(results)} passed", flush=True)
os._exit(1 if failed else 0)
