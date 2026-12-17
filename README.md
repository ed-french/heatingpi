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
| `oil_reporter.py` | Sends the burner's on/off signal to the house server for its oil burn graph (off for now) |
| `settings.py` | Server URL, temperatures, timeouts and notification settings |
| `force_just_heat.py`, `force_heat_and_water.py` | Manual override scripts. **Stop the service first.** |
| `deploy/prep_sd_card.sh` | Run on the dev PC: prepares a freshly flashed card for its first boot |
| `deploy/setup.sh`, `deploy/heatingpi.service` | Run on the Pi: installs everything and the systemd service |
| `tests/` | Tests for the control loop and notifications; `tests/run_all.py` runs them all |

## How it works

In the diagrams, **N1** to **N10** mark where a fault notification is sent; the numbers match the [notifications table](#notifications).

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
    grace --> rad["Radiator demand<br>from the server, or after 15 min<br>without it, safe mode (N10)"]
    hw --> circ["Circuit state machines<br>(N8 valve timeout)"]
    rad --> circ
    board[Valve board<br>USB serial] --> fresh["Data under 30 s old? (N7)"]
    fresh -- "valve-open flags,<br>ignored when stale" --> circ
```

Radiator demand comes from the server. Only hot water has the temperature checks.

### Safe mode

If the server can't be reached, the house mustn't freeze. Any failed fetch counts: no network, a timeout, an HTTP error or bad data.

1. For the first 60 s, the last good state is kept.
2. Then everything goes off.
3. After 15 min without a good reply (counted from start-up if the server has never answered), the Pi goes into **safe mode**. The radiators run **30 min in every 2 h**, starting at once. Hot water stays off, because the tank temperature is unknown.
4. The first good reply ends safe mode, and the server is back in control.

More about safe mode:
- **Bursts:** each burst goes through the normal valve, pump and overrun steps. With no valve board data, the pump and boiler start after the 3 min valve timeout. A connection that keeps dropping can't give more than one burst every 2 h.
- **Summer:** from May to September there are no bursts, but only when the Pi's clock is known to be right. That means it has synced over the network since boot, or matched the server's clock at the last good reply. The Pi has no real-time clock, so after a reboot without a network its date can be months out. If in doubt, it heats.
- **Settings:** the `SAFE_MODE_*` values in `settings.py`.
- **Background:** the reasons are in [docs/safe-mode-plan.md](docs/safe-mode-plan.md).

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
| N10 | Safe mode on, then a report when it ends (how long, how many bursts) | `heatingpi-safe-mode` | On entry, and when the server is back | The end report is sent as a fault, because the server drops an "ok" for a fault it never received | The entry message usually gets lost, because the server is unreachable; the end report gets through |

HomeServer itself reports the Pi going silent for 10 min. Not reported yet: "cleared" messages for faults lasting more than an hour, and a stuck valve or no oil flow. See to-do items 16 and 17.

### Oil flow readings

`oil_reporter.py` sends the valve board's `oil_flowing` signal (burner on/off) to the house server's `/oil_sensor` endpoint, for its "Oil burn by day" graph.

> **On** since 2026-12-17: `OIL_SENSOR_URL` in `settings.py` is `http://192.168.1.125/oil_sensor`. Set it to `""` to switch the readings off.

- **When it sends:** at every burner on/off change (which is what the server's burn times come from), plus a repeat of the current state every 10 min so the server can tell "not burning" from "not reporting", and once at startup.
- **Known limits:** the server assumes each state lasts until the next reading, so during a network outage of under 30 min the last state is counted for the whole gap (longer gaps count as no data). A failed send is retried after 30 s. A fix would be for the Pi to also send its total burn seconds, with the server using differences; that needs a HomeServer change.
- **Flicker:** the signal must hold for `OIL_STEADY_S` (5 s) to count as a change. This delays the start and end of a burn equally, so the recorded length stays right.
- **Valve board silent:** nothing is sent, so an old value is never reported as current.
- **Server down:** it retries every 30 s with the state at that moment. Nothing is queued, because the server timestamps readings on arrival. A burn that starts and ends during an outage is lost.
- **Heating control is never affected.** It runs in its own thread, and repeated failures are logged only once an hour.

## Rebuilding the SD card

Allow about an hour. The Pi runs **Raspberry Pi OS Lite (64-bit) Bookworm 2024-11-19**, kept on its kernel 6.6. Don't use a newer image: on newer kernels, opening the valve board's serial port reset the Pi (see [Notes for future work](#notes-for-future-work)).

You need:
- a microSD card of 16 GB or more, and a card reader for the dev PC;
- Git Bash and a clone of this repo on the dev PC;
- the Wi-Fi name and password;
- a password for the `pi` user.

Before you start, **unplug the one-wire temperature sensors** from the valve board if they are connected (to-do 11). The valve board itself can stay plugged in.

### On the dev PC

1. **Download the image.** Go to <https://downloads.raspberrypi.com/raspios_lite_arm64/images/>, open `raspios_lite_arm64-2024-11-19/`, and download `2024-11-19-raspios-bookworm-arm64-lite.img.xz`. There is no need to unzip it.
2. **Flash the card** with [Raspberry Pi Imager](https://www.raspberrypi.com/software/):
   1. *Device*: Raspberry Pi 3.
   2. *Operating system*: scroll to the bottom, choose **Use custom**, and pick the `.img.xz` file.
   3. *Storage*: the SD card. Check the size, because Imager erases whatever you pick.
   4. When it asks about OS customisation, choose **No**. Imager doesn't apply customisation to this older image; step 4 does that job.
   5. Write the card, and let Imager verify it.
3. **Remount the card.** Imager ejects the card when it finishes. Take it out and put it back in. Windows mounts the small `bootfs` partition as a drive, for example `D:`.
   > **Windows may offer to format the other partition. Click Cancel.** That partition is the Linux system, which Windows can't read.
4. **Prepare the first boot.** In Git Bash, from the repo folder, run the following, using your drive letter:
   ```bash
   bash deploy/prep_sd_card.sh /d
   ```
   It asks for the Wi-Fi name, the Wi-Fi password and the new `pi` password, then writes a one-shot `firstrun.sh` to the card. At first boot that script does the following, then deletes itself:
   - sets the hostname to `heatingpi`;
   - creates the user `pi`;
   - turns on SSH;
   - sets up Wi-Fi, the GB keyboard and the London timezone.
5. **Eject the card safely** from Windows.

### On the Pi

6. **Boot it.** Put the card in the Pi and power on. It runs the first-boot setup, reboots once, then joins the Wi-Fi. Wait about 3 minutes, then connect from the dev PC:
   ```bash
   ssh pi@heatingpi.local
   ```
   If the Pi can't be found:
   - Look for `heatingpi` in the router's device list and connect by IP address instead.
   - If it isn't on the network at all, power it off and put the card back in the PC. `cmdline.txt` should have lost its `systemd.run=` hook; if the hook is still there, first boot didn't run. Re-run step 4.
   - Otherwise connect a screen and keyboard, and read `/var/log/firstrun.log`.
7. **Install git and the code.** Don't run `apt upgrade` yet: until `setup.sh` holds the kernel, an upgrade would move the Pi to a newer kernel.
   ```bash
   sudo apt update && sudo apt install -y git
   git clone https://github.com/ed-french/heatingpi.git ~/heatingpi/heatingpi
   ~/heatingpi/heatingpi/deploy/setup.sh
   ```
   `setup.sh` does the following, and is safe to re-run:
   - holds the kernel at 6.6, and warns if the running kernel isn't 6.6;
   - builds `.venv` with the system Python and the versions pinned in `requirements.txt` (`uv` segfaults on the Pi 3);
   - adds `pi` to the `dialout` and `gpio` groups;
   - keeps the journald logs across reboots, capped at 50 MB;
   - turns off Wi-Fi power saving, which made the Pi drop off the network;
   - installs, enables and starts the `heatingpi` systemd service.
8. **Upgrade the other packages (optional), then reboot.** The upgrade is safe now that the kernel is held. The reboot makes the new group memberships apply.
   ```bash
   sudo apt full-upgrade -y
   sudo reboot
   ```
9. **Check it.** SSH back in and run:
   ```bash
   uname -r                       # should start with 6.6.
   apt-mark showhold              # should list linux-image-rpi-v8, linux-image-rpi-2712, raspi-firmware
   systemctl status heatingpi     # should be active (running)
   curl http://localhost:8181/    # status page: no "Problems:" line, and valve data present
   journalctl -u heatingpi -f     # watch a few passes; Ctrl+C to stop
   ```
   Also:
   - A Telegram message saying the Pi rebooted should arrive within a minute or so (N1). It shows the notifications work.
   - Run the tests on the Pi, as described in [Running the tests](#running-the-tests).
10. **Finish off.**
    - Give the Pi a DHCP reservation on the router, if other devices reach it by IP address.
    - Once it has run for a week or so without problems, consider the overlay filesystem (see [Protecting the SD card](#protecting-the-sd-card)).

`settings.py` is in git, so there is nothing else to copy across. If you changed settings on the old card and didn't commit them, they are lost.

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

## Running the tests

Run these after any change to the control loop, and again on the Pi before restarting the service on the new code:

```bash
.venv/bin/python tests/run_all.py            # on the Pi
.venv/Scripts/python.exe tests/run_all.py    # on the Windows dev PC
```

The tests use mock GPIO pins and fake house and notification servers, so they never switch a relay or send a Telegram message. They can run on the Pi while the service is running. They take about 30 seconds.

| Test | What it covers |
|---|---|
| `test_safety.py` | Over-temperature cut-off, the age of the tank reading (against the server's clock), the valve timeout using monotonic time |
| `test_grace.py` | Riding out server failures for 60 s, then everything off |
| `test_safe_mode.py` | Safe mode: when it starts, the burst cycle, flapping connections, recovery and the summer/date rule (uses a fake clock) |
| `test_overrun.py` | Pump overrun, demand coming back during an overrun, and over-temperature skipping the overrun |
| `test_notify.py` | Raising, debouncing, reminding and clearing faults; retries when the house server is down |
| `test_oil_reporter.py` | Oil flow readings: changes, flicker, the 10 min repeat, stale board data, server down or slow, and switched off |
| `test_failures.py` | Fail-safe exits: a control-loop crash, the serial thread dying, and every relay going off |
| `test_disabled.py` | Running with `VALVE_BOARD_ENABLED=False` |
| `test_relaylog.py` | Relays log only real changes, but the pins are driven on every pass |

A new test is a `tests/test_*.py` script that exits 0 when it passes; `run_all.py` finds it automatically. Before the first import of `simpler`, set `settings.NOTIFY_URL=""` and `settings.OIL_SENSOR_URL=""` (or a fake local server), so the test can never message anyone or send false readings. The Pi runs Python 3.11, so don't use newer syntax.

## Notes for future work

Things learned the hard way, which the code alone doesn't explain:

- **Stick to kernel 6.6.** The Pi kept resetting whenever the service opened the valve board's serial port (`/dev/ttyACM0`). This happened on newer images, with the one-wire temperature sensors connected to the board. Going back to Bookworm 2024-11-19 (kernel 6.6) and unplugging the sensors fixed it. It's still unknown which of the two mattered, or whether one sensor is faulty (to-do 11), so `setup.sh` holds the kernel packages. Lift the hold only when you can test with a `sudo shutdown -r +10` safety net.
- **No `uv` on the Pi.** `uv` segfaults on the Pi 3. Use `uv` on the dev PC, and have the Pi install from the exported `requirements.txt` with pip (see [Changing dependencies](#changing-dependencies)).
- **Imager customisation doesn't work on this image**, which is why `deploy/prep_sd_card.sh` exists. If a future image uses cloud-init (Trixie onwards), Imager's own settings should work again, and the script will no longer be needed.
- **The Pi has no real-time clock.** Its clock can jump when NTP syncs after boot. So timers use `time.monotonic()`, and the tank reading's age is measured against the house server's own clock (its HTTP `Date` header), not the Pi's.
- **How `/device_fault` behaves** (HomeServer, `app/device_faults.py`):
  - an "ok" clears every fault for that device name, which is why each kind of fault has its own `heatingpi-<key>` name;
  - the same message repeated within an hour is suppressed;
  - at most 6 messages an hour per device, and 20 in total;
  - a fault is forgotten after an hour, so the "ok" for a longer fault is dropped (to-do 16).
- **Testing on the real hardware:**
  - stop the service (`sudo systemctl stop heatingpi`);
  - isolate the boiler;
  - remember that the `force_*.py` scripts drive the relays directly, with none of the safety checks.
- **The house server** at `192.168.1.125` runs the HomeServer project. It provides:
  - the demand and tank temperature (`/systemstate`);
  - the notification endpoint (`/device_fault`).

  Changes to either side of that interface need both repos updating.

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

4a. ✅ **Safe mode when the server can't be reached** (see [Safe mode](#safe-mode)). Still to do from [the plan](docs/safe-mode-plan.md): look at last week's logs, check the NTP flag file on the Pi, test a real burst, and make outages less likely.

### 2. Stop unnecessary switching

4. ✅ **Hysteresis for hot water** (`51f3db9`). Starts below 45 °C, then heats until 47 °C.
5. ✅ **Ride out a single failed server fetch** (`2b79ca2`). The last good server state is used for up to `SERVER_FAILURE_GRACE_S` (60 s), then everything goes off.
6. ✅ **Pump overrun** (`514e3ad`). After each burn the pump keeps running, valve open, for `PUMP_OVERRUN_MINS` (2). Demand coming back during the overrun goes straight back to heating.

### 3. Report problems

7. ✅ **Report problems** (`938f91c`). `notifier.py` sends to the house server's `/device_fault` endpoint (Telegram): fail-safe exits, Pi reboots, the valve board going silent, valves not confirming, the house server unreachable, the tank too hot or its reading too old, and under-voltage. Each problem is sent once, with a reminder every 12 h and a message when it clears. Problems also show at the top of the status page.

### 4. Cut log writes and make rebuilds repeatable

8. ✅ **Log relay changes only when the state changes**. The pin is still driven on every pass, but only actual changes are logged.
9. ✅ **Step-by-step rebuild instructions for the image we now use** (Bookworm 2024-11-19, kernel 6.6). See [Rebuilding the SD card](#rebuilding-the-sd-card). The boot-partition prep script is now `deploy/prep_sd_card.sh`, and `setup.sh` holds the kernel. Not yet tried end to end on a blank card.
10. ✅ **Test scripts in the repo** (`tests/`, run with `tests/run_all.py`).

### 5. Hardware

11. **Find the faulty one-wire temperature sensor.** Reconnect the sensors one at a time, with the service stopped and `sudo shutdown -r +10` as a safety net. Opening the serial port reset the Pi while they were all connected.
12. **Turn on the overlay filesystem** once the system has run for a week or so without problems (see [Protecting the SD card](#protecting-the-sd-card)). Do safe mode first: with the overlay on, a reboot without a network can put the Pi's date back by months, and the plan allows for that.

### 6. Tidying up

13. ✅ **Unused code removed:**
    - the `FAKE_WAIT_FOR_VALVE_TIME_S` and `SERVER_STATE_FETCH_INTERVAL_S` settings;
    - helper methods and imports that nothing called;
    - the blank log line written on every pass.

    The "damand" typo on the status page is fixed. `pyproject.toml` now allows Python 3.11, which is what the Pi runs.
14. ✅ **The old `sd-card-rebuild` branch is deleted**, locally and on GitHub.

### 7. Follow-ups found along the way

15. ✅ **Watchdog on the house server for the Pi going silent.** HomeServer sends one message when the Pi hasn't polled for 10 min, and another when it's back (`app/heartbeats.py`). It recognises the Pi by its IP address, `192.168.1.149`.
16. **Keep `/device_fault` faults outstanding until cleared** (HomeServer). The endpoint forgets a fault after an hour, so the "cleared" message for a longer fault is dropped. Apply the one-hour limit to repeats only.
17. **More checks from the valve board:**
    - a valve reporting open after it was told to close (stuck valve or switch);
    - the boiler asked to burn with no `oil_flowing`.
18. **Decide what hot-water boost should do.** `hot_water_boost_requested` isn't used, so boost does nothing while the tank is between 45 and 47 °C.
19. ✅ **Switch on the oil flow readings** (see [Oil flow readings](#oil-flow-readings)). Switched on 2026-12-17, once the HomeServer fix for long gaps was live. Still to check: readings arrive and match a real burn.
