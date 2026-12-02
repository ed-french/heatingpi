import os, sys, logging
os.environ["GPIOZERO_PIN_FACTORY"]="mock"
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # the repo root
lines=[]
class Cap(logging.Handler):
    def emit(self, r): lines.append(r.getMessage())
logging.basicConfig(level=logging.INFO, handlers=[Cap()])
import relays as R
results=[]
def check(n,c): results.append(c); print(("PASS " if c else "FAIL ")+n, flush=True)
check("no log lines at startup (all start off)", not [l for l in lines if "Switched" in l])
for i in range(10): R.boiler_heat_req.off()
check("10x off while off -> no log lines", not [l for l in lines if "Switched" in l])
R.boiler_heat_req.on(); R.boiler_heat_req.on(); R.boiler_heat_req.on()
check("off->on logged once", [l for l in lines if "Switched" in l]==[">>>>> Switched boiler_heat_req on"])
check("pin really on", R.boiler_heat_req.output.is_lit and R.boiler_heat_req.is_on)
R.boiler_heat_req.output.off()  # something else turned the pin off behind our back
R.boiler_heat_req.on()
check("on() re-asserts the pin even when we think it's on", R.boiler_heat_req.output.is_lit)
R.heating_pump.on(); lines.clear(); R.Relay.reset_all()
check("reset_all logs only the relays that change", sorted(lines)==[">>>>> Switched boiler_heat_req off",">>>>> Switched heating_pump off"])
check("reset_all: every pin off", not any(r.output.is_lit for r in R.Relay.instances))
print(f"{sum(results)}/{len(results)} passed")
os._exit(0 if all(results) else 1)
