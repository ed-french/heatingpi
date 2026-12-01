# heatingpi

Raspberry Pi controller for the oil boiler, the heating and hot-water zone valves, and their pumps.

- Every 7 s it polls the house server (`settings.URL_TO_FETCH_SYSTEM_STATE`) to see whether heating or hot water is wanted, along with the tank temperature.
- It reads valve-open switches and pipe temperatures as JSON lines from the microcontroller on `/dev/ttyACM0` (`valves_and_temps.py`).
- It drives 5 relays through GPIO (`relays.py`). The sequence is: open the valve, wait for the valve to confirm it is open, start the pump, then ask the boiler to burn.
- It serves a plain-text status page on port **8181**.

| File | Purpose |
|---|---|
| `main.py` | Entry point: starts the control thread and the Flask status page |
| `simpler.py` | The control loop / state machine |
| `relays.py` | Relay → GPIO pin mapping |
| `valves_and_temps.py` | Serial reader for the valve/temperature board |
| `notifier.py` | Fault notifications to the house server's `/device_fault` endpoint (Telegram) |
| `settings.py` | Server URL, temperatures, timeouts and notification settings |
| `force_just_heat.py`, `force_heat_and_water.py` | Manual override scripts. **Stop the service first.** |
| `deploy/` | systemd unit and the fresh-SD-card setup script |

## How it works

In the diagrams, **N1** to **N9** mark where a fault notification is sent; the numbers match the [notifications table](#notifications).

### Each circuit (hot water and radiators)

Hot water and radiators each run their own copy of this state machine:

```mermaid
stateDiagram-v2
    [*] --> OFF
    OFF --> OPENING_VALVE: demand starts, valve on
    OPENING_VALVE --> OFF: demand ends, valve off at once
    OPENING_VALVE --> HEATING: valve confirms open, pump on (clears N8)
    OPENING_VALVE --> HEATING: no confirmation in 3 min, pump on anyway (N8)
    HEATING --> OVERRUN: demand ends, boiler off, pump keeps going
    OVERRUN --> HEATING: demand back
    OVERRUN --> OFF: 2 min done, or tank ≥ 64 °C (hot water)
    HEATING --> OFF: tank ≥ 64 °C, hot water only, no overrun (N5)
```

| State | Valve | Pump | Boiler request |
|---|---|---|---|
| `OFF` | off | off | — |
| `OPENING_VALVE` | **on** | off | — |
| `HEATING` | **on** | **on** | **on** |
| `OVERRUN` | **on** | **on** | off |

The boiler request is on while either circuit is in `HEATING` with demand. If one circuit overruns while the other is still heating, the boiler keeps burning for the other one. A fail-safe exit (N3) switches every relay off, whatever the state.

### Service lifecycle

```mermaid
flowchart LR
    start[systemd starts the service] --> report["Startup report<br>N1 reboot / N2 restart"]
    report --> loop["Control loop every 7 s<br>power check every 5 min (N9)"]
    loop -- "crash, serial thread died,<br>web server stopped" --> fs["Fail-safe exit<br>all relays off (N3)"]
    fs -. "systemd restarts it after 10 s" .-> start
```

### Each control pass

```mermaid
flowchart LR
    fetch[Fetch demand from<br>house server] --> grace["On failure: last good state<br>for 60 s, then all off (N4)"]
    grace --> hw["Hot water demand<br>≥ 64 °C (N5) or old reading (N6): off<br>otherwise the 45–47 °C band"]
    hw --> circ["Circuit state machines<br>(N8 valve timeout)"]
    board[Valve board<br>USB serial] --> fresh["Data under 30 s old? (N7)"]
    fresh -- "valve-open flags,<br>ignored when stale" --> circ
```

Radiator demand goes straight from the server to the circuit. Only hot water has the extra checks.

### Notifications

Faults go to the house server's `/device_fault` endpoint, which passes them on by Telegram. Each fault is sent once, with a reminder every 12 hours while it lasts, and an "ok" when it clears. Each kind of fault uses its own device name, because the server's "ok" clears every fault for a device name. If `NOTIFY_URL` is empty in `settings.py`, faults are only logged.

| # | Condition | Device name | Sent | Cleared | Not sent when |
|---|---|---|---|---|---|
| N1 | Pi rebooted (deliberate, power cut, brownout or crash) | `heatingpi` | Service starts within 10 min of boot | No "ok" | — |
| N2 | Running again after a service restart | `heatingpi` (ok) | Service starts more than 10 min after boot | This is the "ok" for N3 | The server passes it on only if a fail-safe fault is outstanding, so manual restarts are silent |
| N3 | Fail-safe exit, with the error | `heatingpi` | Immediately, before the exit (5 s limit) | By N2 on restart | The server is unreachable at that moment |
| N4 | House server unreachable or bad reply | `heatingpi-server` | After 5 min of failures | When a fetch succeeds (says how long) | Outage longer than about 17 min: the alert goes to the same server and its retries run out |
| N5 | Tank at or above 64 °C | `heatingpi-tank-hot` | Immediately | Tank back below 64 °C | — |
| N6 | Tank reading older than 20 min | `heatingpi-tank-reading` | Immediately | Reading fresh again, or hot water no longer wanted | Hot water isn't wanted |
| N7 | No data from the valve board | `heatingpi-valve-board` | After 2 min | Data arriving again | Board disabled in settings |
| N8 | Valve didn't confirm it opened; pump started anyway | `heatingpi-hw-valve`, `heatingpi-heating-valve` | At the 3 min timeout | Next time that valve confirms open | Board data stale (N7 covers it), or board disabled |
| N9 | Pi under-voltage since boot | `heatingpi-power` | Within 5 min | Only by a reboot (the flag is sticky) | — |

Not reported yet: the Pi dying silently, "cleared" messages for faults lasting more than an hour, and a stuck valve or no oil flow. See to-do items 15–17.

## Setting up a new SD card

1. **Image the card** with [Raspberry Pi Imager](https://www.raspberrypi.com/software/):
   - OS: *Raspberry Pi OS Lite (64-bit)*
   - In the customisation settings:
     - Set the hostname (e.g. `heatingpi`).
     - Set the username to **`pi`** and choose a password.
     - Set up Wi-Fi if the Pi isn't wired.
     - Set your timezone.
     - On the Services tab, **enable SSH**. If you can, use public-key authentication.
2. Boot the Pi and SSH in: `ssh pi@heatingpi.local`
3. Install git, clone the repo and run setup:
   ```bash
   sudo apt update && sudo apt install -y git
   git clone https://github.com/ed-french/heatingpi.git ~/heatingpi/heatingpi
   ~/heatingpi/heatingpi/deploy/setup.sh
   ```
   `setup.sh` does the following, and is safe to re-run:
   - builds `.venv` with the system Python and the versions pinned in `requirements.txt` (`uv` segfaults on the Pi 3)
   - adds the user to the `dialout` and `gpio` groups
   - caps the journald log size
   - turns off Wi-Fi power saving (it makes the Pi drop off the network)
   - installs and starts the `heatingpi` systemd service
4. Reboot once (`sudo reboot`) so the new group memberships apply, then check:
   ```bash
   systemctl status heatingpi
   curl http://localhost:8181/
   ```

If other devices reach the Pi by IP, give it a DHCP reservation on the router.

## Day to day

```bash
journalctl -u heatingpi -f            # live log
journalctl -u heatingpi --since today # today's log
sudo systemctl restart heatingpi      # after a git pull / settings change
sudo systemctl stop heatingpi         # before running a force_*.py script
```

To update the code: `cd ~/heatingpi/heatingpi && git pull && .venv/bin/pip install -r requirements.txt && sudo systemctl restart heatingpi`

## Protecting the SD card

The previous card died, so writes are now kept down:

- Logs go to journald, which is capped at 50 MB. Previously they went to an `output.txt` that grew without limit.
- The full server-state dump is logged at DEBUG level only.

For more protection, once everything is working, turn on the read-only overlay filesystem. In `sudo raspi-config`, go to *Performance Options → Overlay File System* and say yes to both prompts.

With the overlay on, nothing is written to the card at all, and logs are lost on reboot. Turn it off again before running `git pull` or changing settings.

## Changing dependencies

Manage dependencies with `uv` on the dev machine (`uv add ...`). Then regenerate the file the Pi installs from, and commit it:

```bash
uv export --frozen --no-dev --no-emit-project --no-hashes --no-header --no-annotate -o requirements.txt
```

## To do

These are in priority order: safety first, then stopping things from switching on and off for no reason, then reporting problems, then housekeeping. Before deploying any change to the control loop, test it on the Pi with the service stopped and the boiler isolated.

### 1. Safety

1. ✅ **Cut off hot water if the tank gets too hot** (`c2d31aa`). At or above `HOT_WATER_SHUTDOWN_TEMPERATURE` (64 °C), hot water is forced off whatever the server asks, with no pump overrun.
2. ✅ **Don't heat hot water on an old tank reading** (`c2d31aa`). The reading's age is measured against the server's own clock (its HTTP `Date` header); older than `HOT_WATER_TEMP_MAX_AGE_MINS` (20) means no hot water.
3. ✅ **Use `time.monotonic()` for the valve timeout** (`c2d31aa`). An NTP clock jump after boot can no longer make a valve time out at once.

### 2. Stop unnecessary switching

4. ✅ **Hysteresis for hot water** (`51f3db9`). Starts below 45 °C, then heats until 47 °C.
5. ✅ **Ride out a single failed server fetch** (`2b79ca2`). The last good server state is used for up to `SERVER_FAILURE_GRACE_S` (60 s), then everything goes off.
6. ✅ **Pump overrun** (`514e3ad`). After each burn the pump keeps running, valve open, for `PUMP_OVERRUN_MINS` (2). Demand coming back during the overrun goes straight back to heating.

### 3. Report problems

7. ✅ **Report problems** (`938f91c`). `notifier.py` sends to the house server's `/device_fault` endpoint (Telegram): fail-safe exits, Pi reboots, the valve board going silent, valves not confirming, the house server unreachable, the tank too hot or its reading too old, and under-voltage. Each problem is sent once, with a reminder every 12 h and a message when it clears. Problems also show at the top of the status page.

### 4. Cut log writes and make rebuilds repeatable

8. ✅ **Log relay changes only when the state changes**. The pin is still driven on every pass, but only actual changes are logged.
9. **Update the "Setting up a new SD card" section for the image we now use.** That is Raspberry Pi OS Bookworm 2024-11-19 with kernel 6.6. The current Raspberry Pi Imager doesn't apply its customisation to that image, so:
   - Add the boot-partition prep script (`firstrun.sh` plus the hook in `cmdline.txt`) to `deploy/`.
   - Add the kernel hold (`apt-mark hold linux-image-rpi-v8 linux-image-rpi-2712 raspi-firmware`) to `setup.sh`.
10. **Add the test scripts to the repo**, for the fail-safe exit, serial faults and the board being disabled, so they can be re-run after changes.

### 5. Hardware

11. **Find the faulty one-wire temperature sensor.** Reconnect the sensors one at a time, with the service stopped and `sudo shutdown -r +10` as a safety net. Opening the serial port reset the Pi while they were all connected.
12. **Turn on the overlay filesystem** once the system has run for a week or so without problems (see [Protecting the SD card](#protecting-the-sd-card)).

### 6. Tidying up

13. Remove `FAKE_WAIT_FOR_VALVE_TIME_S` and `SERVER_STATE_FETCH_INTERVAL_S`, which nothing uses. Fix the "damand" typo on the status page.
14. Delete the old `sd-card-rebuild` branch, locally and on GitHub. It is already merged into master.

### 7. Follow-ups found along the way

15. **Watchdog on the house server for the Pi going silent.** The Pi can't report its own power cut, hang or Wi-Fi loss. The Pi would check in regularly, and HomeServer would alert if it stops.
16. **Keep `/device_fault` faults outstanding until cleared** (HomeServer). The endpoint forgets a fault after an hour, so the "cleared" message for a longer fault is dropped. Apply the one-hour limit to repeats only.
17. **More checks from the valve board:**
    - a valve reporting open after it was told to close (stuck valve or switch);
    - the boiler asked to burn with no `oil_flowing`.
18. **Decide what hot-water boost should do.** `hot_water_boost_requested` isn't used, so boost does nothing while the tank is between 45 and 47 °C.
