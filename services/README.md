# Voltesse Dash Systemd Services

Systemd service unit definitions for running the Voltesse Cockpit and Technician Web Portal on embedded displays (e.g. Raspberry Pi) on startup.

## Files
- `voltesse-dash.service`: Runs the PyQt6 driver cockpit in kiosk mode using the `cage` Wayland kiosk compositor.
- `voltesse-figma-gui.service`: Runs the React + FastAPI technician web portal on port 8501 with real-time 20 Hz push stream.
- `voltesse-backup.timer` / `voltesse-backup.service`: Backs up the database every 5 days with `db/scripts/backup.sh` (SRS PR-5).

## Installation on Raspberry Pi

```bash
# 00. Each program has its own database account (db/roles.sql). Create them once
#     as the admin account, then set their passwords by hand:
psql -U voltesse -d voltesse_dash -f db/roles.sql
psql -U voltesse -d voltesse_dash -c '\password voltesse_writer'   # cockpit
psql -U voltesse -d voltesse_dash -c '\password voltesse_api'      # technician portal

# 0. Database settings for the cockpit live outside git. Create the file once,
#    then put the real password in it (never commit it):
sudo install -d -m 755 /etc/voltesse
sudo install -m 600 services/voltesse-dash.env.example /etc/voltesse/dash.env
sudo nano /etc/voltesse/dash.env
#    The technician portal reads its settings from figma-gui/.env (see figma-gui/.env.example).

# 0b. Settings for the 5-day backup timer (database login, backup folder, how many to keep):
sudo install -m 600 services/voltesse-backup.env.example /etc/voltesse/backup.env
sudo nano /etc/voltesse/backup.env

# 1. Copy service files to systemd directory
sudo cp services/voltesse-dash.service /etc/systemd/system/
sudo cp services/voltesse-figma-gui.service /etc/systemd/system/
sudo cp services/voltesse-backup.service services/voltesse-backup.timer /etc/systemd/system/

# 2. Reload systemd daemon
sudo systemctl daemon-reload

# 3. Enable services to launch on boot
sudo systemctl enable voltesse-dash.service
sudo systemctl enable voltesse-figma-gui.service
sudo systemctl enable --now voltesse-backup.timer   # the timer starts the backup service

# 4. Restart or start immediately
sudo systemctl restart voltesse-dash.service
sudo systemctl restart voltesse-figma-gui.service
```

## Backups

```bash
systemctl list-timers voltesse-backup.timer      # next and last scheduled backup
sudo systemctl start voltesse-backup.service     # one backup now, logged as SCHEDULED
journalctl -u voltesse-backup.service            # what it did
```

## Monitoring Logs

```bash
# Cockpit logs
journalctl -u voltesse-dash.service -f

# Technician Portal logs (FastAPI/React GUI)
journalctl -u voltesse-figma-gui.service -f
```
