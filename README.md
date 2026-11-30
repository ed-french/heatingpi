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
