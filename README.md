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
| `settings.py` | Server URL and hot-water thresholds |
| `force_just_heat.py`, `force_heat_and_water.py` | Manual override scripts. **Stop the service first.** |
| `deploy/` | systemd unit and the fresh-SD-card setup script |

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
