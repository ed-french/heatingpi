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

1. **Cut off hot water if the tank gets too hot.** `HOT_WATER_SHUTDOWN_TEMPERATURE` (64 °C) is set but never used. If the tank is at or above it, force the hot-water valve, the hot-water pump and the boiler request off, whatever the server asks for, and log an error.
2. **Don't heat hot water on an old tank reading.** The server sends `hot_water_last_temp_dt`, but nothing checks it. If the reading is older than about 10 minutes, treat hot water as not wanted. Work out the age from the server's own clock, or allow for clock differences, so a slightly wrong clock on the Pi doesn't block or allow heating.
3. **Use `time.monotonic()` for the valve timeout.** `SimpleState` uses `datetime.now()`. The Pi 3 has no real-time clock, so the clock jumps forward when it syncs with NTP after boot. A valve that starts opening just before the jump looks as if it timed out at once, and its pump starts before the valve is open. Keep `datetime` only for display.

### 2. Stop unnecessary switching

4. **Hysteresis for hot water.** At the moment hot water heats whenever the tank is below `HOT_WATER_OFF_TEMPERATURE` (47 °C), so it can switch on and off around that one temperature. Start heating below `HOT_WATER_ON_TEMPERATURE` (45 °C) and keep going until 47 °C.
5. **Ride out a single failed server fetch.** One timeout or bad reply currently means "everything off", which closes the valves and stops the pumps. Keep the last good state for a few fetches (about 1 minute) before failing safe to off.
6. **Pump overrun.** The old wiring didn't do this, but it's the prudent choice. When the burn ends, keep the pump that was running going for about 2 minutes, with its valve still open, to carry the remaining heat out of the boiler. Make the time a setting, such as `PUMP_OVERRUN_MINS = 2`. If demand comes back during the overrun, go straight back to heating. The fail-safe exit still switches everything off at once.

### 3. Report problems

7. **Review how the system reports problems.** At the moment problems only show up in the journal, so nobody hears about them. The household server has an endpoint that sends Telegram messages.
   - Decide which events should send a message: the fail-safe exit or a service restart, a valve that hasn't confirmed it is open (the timeout), stale valve-board data, the server unreachable for several minutes, the over-temperature cutoff, and an old tank reading.
   - Send each problem once, plus a message when it clears, not every 7-second pass.
   - Send messages from a background thread with a short timeout, so a slow or failed send can never hold up the control loop.
   - Messages sent while the server is down will fail. A restart notice sent once the service is back up covers most of that gap.

### 4. Cut log writes and make rebuilds repeatable

8. **Log relay changes only when the state changes.** `Relay.set_value` logs every call, so "boiler_heat_req off" is written every 7 seconds. Log only when `is_on` changes. This is also less wear on the SD card.
9. **Update the "Setting up a new SD card" section for the image we now use.** That is Raspberry Pi OS Bookworm 2024-11-19 with kernel 6.6. The current Raspberry Pi Imager doesn't apply its customisation to that image, so:
   - Add the boot-partition prep script (`firstrun.sh` plus the hook in `cmdline.txt`) to `deploy/`.
   - Add the kernel hold (`apt-mark hold linux-image-rpi-v8 linux-image-rpi-2712 raspi-firmware`) to `setup.sh`.
10. **Add the test scripts to the repo**, for the fail-safe exit, serial faults and the board being disabled, so they can be re-run after changes.

### 5. Hardware

11. **Find the faulty one-wire temperature sensor.** Reconnect the sensors one at a time, with the service stopped and `sudo shutdown -r +10` as a safety net. Opening the serial port reset the Pi while they were all connected.
12. **Turn on the overlay filesystem** once the system has run for a week or so without problems (see [Protecting the SD card](#protecting-the-sd-card)).

### 6. Tidying up

13. Remove `FAKE_WAIT_FOR_VALVE_TIME_S`, which nothing uses. Fix the "damand" typo on the status page.
14. Delete the old `sd-card-rebuild` branch, locally and on GitHub. It is already merged into master.
