"""
Problem notifications, sent to the house server's /device_fault endpoint, which passes
them on to the administrators (Telegram). See HomeServer docs: "Device fault reports".

- notify(device, message, ok=False): queue a report; a background thread sends it, retrying
  for a while, so a slow or dead server can never hold up the control loop.
- alerts.update(key, active, ...): a condition that is either active or not. A fault is sent
  once when it becomes active (optionally only after it has stayed active for a while), a
  reminder every ALERT_REMIND_HOURS while it stays active, and an "ok" when it clears.
- send_now(device, message): blocking send with a short timeout, for the fail-safe exit
  just before the process dies.

Each kind of problem uses its own device name ("heatingpi-<key>"), because the server's
"ok" clears every outstanding fault for a device name. The server also de-duplicates and
rate-limits, so a crash loop can't flood anyone.

If settings.NOTIFY_URL is empty, reports are only logged.
"""
import logging
import queue
import subprocess
import threading
import time

import requests

import settings

DEVICE="heatingpi"
DEVICE_MAX_LEN=40
MESSAGE_MAX_LEN=300
QUEUE_MAX=50
SEND_TIMEOUT_S=10
RETRY_DELAYS_S=[30,120,600] # after the first try; then the report is dropped (and logged)


def device_name(key:str|None)->str:
    return (DEVICE if not key else f"{DEVICE}-{key}")[:DEVICE_MAX_LEN]

def _post(device:str,message:str,ok:bool,timeout:float)->None:
    """The one place that knows the house server's format. Raises on failure.
    The server answers 200 ("sent" or "suppressed: ...") for any valid report."""
    r=requests.post(settings.NOTIFY_URL,
                    json={"device":device,"message":message[:MESSAGE_MAX_LEN],"status":"ok" if ok else "fault"},
                    timeout=timeout)
    r.raise_for_status()
    logging.info(f"Notification [{device} {'ok' if ok else 'fault'}] {message!r}: server says {r.text.strip()!r}")


_queue:"queue.Queue[tuple[str,str,bool]]"=queue.Queue(maxsize=QUEUE_MAX)

def _sender_loop():
    while True:
        device,message,ok=_queue.get()
        for delay in [0]+RETRY_DELAYS_S:
            time.sleep(delay)
            try:
                _post(device,message,ok,SEND_TIMEOUT_S)
                break
            except Exception as e:
                logging.warning(f"Notification send failed ({e}): [{device}] {message}")
        else:
            logging.error(f"Gave up sending notification: [{device}] {message}")

_sender=threading.Thread(target=_sender_loop,name="Notifier",daemon=True)
_sender_started=False
_start_lock=threading.Lock()

def notify(key:str|None,message:str,ok:bool=False)->None:
    global _sender_started
    device=device_name(key)
    if not settings.NOTIFY_URL:
        logging.warning(f"Notification (NOTIFY_URL not set, log only) [{device} {'ok' if ok else 'fault'}]: {message}")
        return
    with _start_lock:
        if not _sender_started:
            _sender.start()
            _sender_started=True
    try:
        _queue.put_nowait((device,message,ok))
    except queue.Full:
        logging.error(f"Notification queue full, dropped: [{device}] {message}")

def send_now(key:str|None,message:str,timeout:float=5)->None:
    """Blocking best-effort fault report, for when the process is about to exit."""
    device=device_name(key)
    if not settings.NOTIFY_URL:
        logging.warning(f"Notification (NOTIFY_URL not set, log only) [{device}]: {message}")
        return
    try:
        _post(device,message,False,timeout)
    except Exception as e:
        logging.error(f"Couldn't send notification ({e}): [{device}] {message}")


class Alerts:
    """Tracks named problem conditions and notifies on raise / reminder / clear."""
    def __init__(self):
        self._lock=threading.Lock()
        self._first_seen:dict[str,float]={} # active (maybe not yet raised) -> monotonic time first seen
        self._raised:dict[str,float]={}     # raised -> monotonic time of last report
        self._text:dict[str,str]={}

    def update(self,key:str,active:bool,text:str="",raise_after_s:float=0,clear_text:str|None=None)->None:
        now=time.monotonic()
        with self._lock:
            if active:
                self._text[key]=text
                first=self._first_seen.setdefault(key,now)
                if key not in self._raised:
                    if now-first>=raise_after_s:
                        self._raised[key]=now
                        notify(key,text)
                elif now-self._raised[key]>=settings.ALERT_REMIND_HOURS*3600:
                    self._raised[key]=now
                    notify(key,f"Still a problem after {(now-first)/3600:.1f} h: {text}")
            else:
                first=self._first_seen.pop(key,None)
                if key in self._raised:
                    del self._raised[key]
                    mins=(now-first)/60 if first is not None else 0
                    notify(key,f"Cleared after {mins:.0f} min: {clear_text or self._text.get(key,key)}",ok=True)
                self._text.pop(key,None)

    def active(self)->list[str]:
        """Descriptions of the raised alerts, for the status page."""
        with self._lock:
            return [self._text[k] for k in self._raised]

alerts=Alerts()


# ---- Startup and fail-safe exit (device "heatingpi") ----

REBOOT_UPTIME_MINS=10 # service started this soon after boot => report it as a Pi reboot

def _uptime_mins()->float|None:
    try:
        with open("/proc/uptime") as f:
            return float(f.read().split()[0])/60
    except Exception:
        return None

def report_startup()->None:
    """A Pi reboot (deliberate, power cut or brownout) is reported as a fault. A plain service
    restart is sent as "ok": the server passes that on only if a fail-safe exit is outstanding,
    so manual restarts stay quiet and a crash is followed by "running again"."""
    board="" if settings.VALVE_BOARD_ENABLED else " Valve board DISABLED in settings."
    uptime=_uptime_mins()
    if uptime is not None and uptime<REBOOT_UPTIME_MINS:
        notify(None,f"Pi rebooted (up {uptime:.0f} min), controller started.{board} "
                    f"If unexpected: power cut, brownout or crash")
    else:
        notify(None,f"Controller running again after restart.{board}",ok=True)

def report_fail_safe_exit(reason:str)->None:
    send_now(None,f"FAIL-SAFE EXIT, all relays off, service restarting: {reason}")


# ---- Pi power ----

def check_undervoltage()->None:
    """vcgencmd get_throttled: bit 16 = under-voltage has happened since boot."""
    try:
        out=subprocess.run(["vcgencmd","get_throttled"],capture_output=True,text=True,timeout=5).stdout
        flags=int(out.strip().split("=")[1],16)
    except Exception:
        return # not on a Pi, or vcgencmd unavailable
    alerts.update("power",bool(flags&0x10000),
                  f"Pi power supply under-voltage since boot (get_throttled={flags:#x}): risk of resets and SD card corruption")
