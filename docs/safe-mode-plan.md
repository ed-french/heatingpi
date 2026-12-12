# Plan: safe mode, so the house can't freeze when the Pi can't see the server

Written 2026-12-11, after an access point fault cut the Pi off from the house server for a while.

**Status (2026-12-12):**
- **Done:**
  - step 2: safe mode is built (`63bf71a`);
  - step 3: the automated tests (`tests/test_safe_mode.py`), and a real burst on the Pi (below).
- **Still to do:**
  - step 1: the logs, and checking the NTP flag file on the Pi;
  - the cold-night test in step 3: is 30 min in 2 h enough?
  - step 4: making outages less likely.

### Real-Pi test, 2026-12-12

Method: the server was blocked with `sudo ip route add unreachable 192.168.1.125`, and the status page was polled every 20 s. Every step behaved as designed.

| Time | What happened |
|---|---|
| ~14:51 | Server blocked. The "server unreachable" alert showed on the status page after 5 min. |
| 15:06 | Safe mode on, 15 min after the last good reply. The radiator valve opened and confirmed at once, and the pump and boiler started straight away. `oil_flowing=1`. |
| 15:06–15:36 | Radiators heating. Hot water off throughout. |
| 15:35:41 | `oil_flowing` went to 0 shortly before the burst ended: the burner had already stopped by itself (the boiler's own thermostat, presumably). |
| 15:36 | Burst ended at 30 min: boiler request off, pump overrunning. |
| 15:38 | Overrun done: valve and pump off, and the valve reported closed. |
| Route removed | Safe mode off, server alert cleared, and both Telegram messages arrived ("Safe mode ended…" and "House server reachable again"). |

For the oil-flow project: the burner stopped before the 30 min were up, so a burst may give less burn time than its length suggests. Oil flow per burst would show how much heat a burst really delivers.

One change from the plan: the clock is also trusted if it matched the server's `Date` header at the last good reply, as well as when the NTP flag file exists.

## The problem

When the Pi gets no good reply from the server for 60 s (`SERVER_FAILURE_GRACE_S`), it turns everything off and leaves it off until the server is back. In a long winter outage the house could freeze.

- The server decides heating from a schedule and boost only. It doesn't use a room temperature.
- The Pi has no air temperature either, and the pipe sensors are unplugged (to-do 11).
- The same Wi-Fi outage also stops the valve board's data: its firmware calls `ESP.restart()` when Wi-Fi drops, and restarts every 30 s or so until it reconnects. Pumps then start after the 3 min valve timeout instead.
- The Pi's own alert goes through the server, so it can't get out. HomeServer separately reports "Heating Pi is offline" after 10 min without a poll (`Check_Heating_Pi_Polling` in its `app/monitor.py`).

## Decisions made

| Question | Decision |
|---|---|
| Thermostat or room sensor | **Not an option.** Too far away to wire, and one on the network would fail in the same outage. Safe mode works by time alone. |
| How much heat | **30 min in every 2 h**, as a starting point. A later project will use oil flow to work out cost against outdoor and indoor temperature, and can refine this. |
| Time of year | **October to April only, but only when the date can be trusted.** If it can't, assume winter and heat. |
| Hot water | Stays off in safe mode, because the tank temperature is unknown. |

## Can the Pi lose track of the date?

Yes. It has no real-time clock, so at boot it starts from the last time saved on the SD card, then corrects itself over the network (NTP). While it stays powered the clock keeps running, so a network outage alone is harmless.

| Event, with no network afterwards | What the date does |
|---|---|
| Service restart, or a quick reboot | Right to within minutes |
| Power cut | Behind by however long the power was off. Only matters if that was weeks or months |
| **Reboot with the overlay filesystem on (to-do 12)** | **Goes back to about when the overlay was turned on, possibly months ago**, because the saved time is never written to the card |
| New SD card, or a corrupted one | Goes back to roughly the date of the OS image, or another old date |

A power cut can easily take out the access point and reboot the Pi together, so this combination is realistic. With the overlay turned on in June, a January power cut could leave the Pi believing it is June.

**The rule:** skip safe mode only if the month is May to September **and** the clock has been set from the network since this boot. In every other case, heat. The worst outcome is some wasted oil in summer, never a frozen house.

systemd-timesyncd creates `/run/systemd/timesync/synchronized` when it first syncs. `/run` is emptied at every boot, so the file existing should mean "synced since this boot", and it survives a service restart. Check this on the Pi first. With this rule there is no need to buy a clock module.

## Steps

### 1. Look at what happened

On the Pi, do this soon: the logs are capped at 50 MB, so the outage will eventually be overwritten. Adjust the date to cover it.

```bash
journalctl -u heatingpi --since "2026-12-04" | grep -E "Failed to fetch|No good server|Switched|Fail-safe" > ~/outage.txt
sudo journalctl -u NetworkManager --since "2026-12-04" > ~/wifi.txt
ls -l /run/systemd/timesync/synchronized    # the file the date rule relies on
timedatectl                                 # "System clock synchronized: yes"
```

- How long was the outage, and did the Pi rejoin the Wi-Fi by itself?
- What did the valves and pumps do?
- Did the "Heating Pi is offline" Telegram message arrive?

### 2. Build safe mode (`settings.py`, `simpler.py`)

New settings:

```python
SAFE_MODE_AFTER_MINS=15        # no good server reply for this long: start safe mode
SAFE_MODE_ON_MINS=30           # radiators on for this long...
SAFE_MODE_PERIOD_MINS=120      # ...in every period of this length
SAFE_MODE_SKIP_MONTHS=(5,6,7,8,9)  # only skipped if the date can be trusted
```

- **Trigger:** 15 min since the last good reply, or since the service started if there hasn't been one. Any failed fetch counts: no network, timeout, HTTP error or bad data.
- **Action:** in `control_pass`, safe mode asks for radiators in place of the server. The existing state machine then handles the valve, pump, boiler and overrun. The first burst starts straight away.
- **Timing:** use `time.monotonic()`, never the wall clock. The date is used only for the month check.
- **Flapping connection:** remember when the last burst started, even after safe mode ends, and don't start another within 2 h of it.
- **Recovery:** the first good reply ends safe mode and the server is back in control.
- **Visibility:** show it on the status page, log entering and leaving it, and say in the "server reachable again" message that safe mode ran. Correct the N4 alert text, which says heating is off until the server is back.

The 30 min includes the valve opening, so with no valve data the boiler runs for about 27 min.

### 3. Test

Automated, in a new `tests/test_safe_mode.py`:

- each kind of failure starts safe mode after 15 min, and not before;
- the server being down from startup;
- a full cycle: 30 min on, overrun, off, on again at 2 h;
- a flapping connection doesn't cause extra bursts;
- no valve board data: the pump starts after the valve timeout, then the boiler;
- hot water stays off;
- the server coming back during a burst, wanting heating on and wanting it off;
- the date rule: January; July trusted (skipped); July not trusted (heats).

On the real Pi: block the server, then watch a full burst, including the radiators getting warm. Repeat over a cold night to see whether 30 min in 2 h is enough. Until that is done, the figure is a guess.

### 4. Make outages less likely

- Make sure the Pi keeps retrying the Wi-Fi forever (NetworkManager's `connection.autoconnect-retries`), or use Ethernet if a cable will reach.
- Valve board firmware (`heating_esp32_display/heatsys`): keep reading the valves and sending data when there is no Wi-Fi, instead of restarting.

## What this won't cover

- **The Pi itself being dead, or the service crashing repeatedly.** The relays go off and nothing heats. HomeServer should report it as offline if the Pi stops polling, but someone has to act.
- **The server answering, but wrongly leaving the heating off.** To the Pi that looks normal.
- **A power cut**, or a boiler fault.
