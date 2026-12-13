# Generator Monitoring Service

The monitoring service runs on a host connected to your Kohler transfer switch and watches your generator around the clock. When utility power drops, the generator kicks in, or something goes wrong, it logs the event to Supabase and sends a push notification to your phone — typically within seconds.

It can run on a **Raspberry Pi** (systemd) or on **macOS** (`launchd`) — see [Deployment](#deployment) for both.

---

## Quick Start

Already have the host set up with the serial adapter? Here's the fastest path to running:

```bash
# 1. Pull the latest code (SSH in first if this is a Pi)
cd ~/GenStat && git pull

# 2. Install dependencies into the venv
~/GenStat/venv/bin/pip install -r monitoring/requirements.txt

# 3. Test without hardware first
cd monitoring
~/GenStat/venv/bin/python generator_monitor.py --mock --scenario all_states

# 4. Verify push notifications work
~/GenStat/venv/bin/python generator_monitor.py --test-push

# 5. Run for real
#    Raspberry Pi:  sudo systemctl restart generator-monitor
#    macOS:          sudo launchctl kickstart -k system/studio.offbyone.genstat
```

If the test push doesn't arrive, see [Troubleshooting](#troubleshooting) below.

---

## How It Works

The service reads voltage data from the transfer switch over RS-232 about once a minute and determines which of four states the system is in:

| Utility Voltage | Generator Voltage | State | What It Means |
|---|---|---|---|
| ≥ 90V | < 90V | **Normal** | Grid power is fine, generator is idle |
| ≥ 90V | ≥ 90V | **Weekly Test** | Generator is exercising, grid still powering the house |
| < 90V | ≥ 90V | **Outage** | Grid is down, generator is running |
| < 90V | < 90V | **Critical** | Grid is down AND generator isn't running — needs attention |

Both voltages up is also how every outage ends: after utility returns, the switch waits out its retransfer delay with the house still on the generator (`Emergency Position`), then transfers back and lets the engine cool down before it stops. So when both voltages are up the monitor also looks at the switch position, the `Exerciser Active` / `Test Mode Active` lines, and the previous state:

| Both voltages up, and… | State |
|---|---|
| `Exerciser Active` or `Test Mode Active` | **Weekly Test** (including a loaded exercise or test on emergency) |
| switch on `Emergency Position` | **Outage** — house is still on the generator |
| previous state was Outage or Critical | **Outage** — cool-down after retransfer; the outage ends when the generator stops |
| otherwise | **Weekly Test** |

This keeps the end of an outage from being logged as an exercise, so "Power Restored" fires and the outage duration is recorded when the generator stops. Try it with `--mock --scenario outage_retransfer`.

### What happens when the state changes

When the system transitions between states, two things happen:

1. **The event is recorded** — a row is inserted into Supabase with the previous state, new state, voltages, and how long the previous state lasted. Generator runtime hours are accumulated automatically. If the current totals can't be read or the update fails, that run's hours are kept in `monitoring/pending_runtime_hours.json` (gitignored) and added on a later poll; a failed read is never treated as zero, so the lifetime totals can't be wiped.

2. **You get a push notification** (for important transitions only):
   - **Outage starts** — "Utility power lost. Generator is supplying the house."
   - **Critical failure** — "Generator is NOT running! Immediate attention required."
   - **Power restored** — "Utility power is back. Check your exercise schedule."
   - Weekly test start/end is routine and doesn't notify.

   These three are the "state change" alerts. Each phone can switch them off in the app; see [Per-device alert switches](#per-device-alert-switches).

### Alert delivery and retries

A state-change alert is written to `monitoring/pending_alerts.json` (gitignored) before the push is attempted, and removed only once every phone that should get it has it. The queue records which phones already have it, so a retry goes only to the ones still missing it; a token APNs rejects for good (expired, or not for this app) doesn't hold it up. If the push fails — network down, Supabase unreachable so the device tokens can't be fetched, an APNs error, or an unreadable signing key — it's retried after 1, 2, 4 and 8 minutes, then every 15 minutes, for up to 24 hours. Because the queue is on disk, an alert also survives a crash or restart that happens after the new state was saved to Supabase. A retried alert that goes out more than 2 minutes late ends with "(This happened at …)". Alerts go out in the order they happened: while an older one is still failing, newer ones wait behind it, so "Power Restored" can't arrive before the "Power Outage" it follows.

APNs is asked to keep trying to reach a phone that's off or out of signal for 24 hours (`apns-expiration`), not 1.

A `generator_events` insert that still fails after its in-call retries is queued in memory, with its original `created_at`, and retried on later polls, so the event log has no gaps. Up to 100 are kept; this queue doesn't survive a restart.

### Overdue-exercise reminder

The Kohler RDT can clear its weekly exercise schedule after a transfer, so the monitor also checks that exercises keep happening:

- **Last exercise time** — `generator_status.last_exercise_at` in Supabase, written whenever the monitor sees a transition into Weekly Test. The monitor reads it at startup and also updates its own copy on every live exercise, so a failed Supabase write can't cause a false reminder.
- **When it fires** — once the last exercise is more than `exercise_reminder_days` whole days old (default 7, so the first reminder reads "8 days"). Counting whole days means a weekly exercise that starts a few seconds later than last week's never trips it.
- **How often** — at most once per local calendar day: on the first good serial read at or after `exercise_reminder_hour` in the host's local time (default 10, i.e. 10 AM). If the monitor was down at that hour, it sends at the next good read that day.
- **Message** — "Generator Exercise Overdue: Generator has not exercised in N days". The push carries the notification category `EXERCISE_OVERDUE`, so long-pressing it on the phone shows a **Remind me to reset at 12:30** button (see [GenStat/README.md](../GenStat/README.md#remind-me-to-reset-at-1230)). No other push sets a category.
- **Restarts** — the date of the last reminder is saved in `monitoring/exercise_reminder_state.json` (gitignored, created at runtime), so a restart doesn't resend it the same day. Don't copy this file between hosts.
- **Stopping** — reminders stop as soon as an exercise is seen, and the state file is cleared.
- **Failed sends** — if a device that should get the push hasn't (or the device tokens couldn't be fetched), it's retried an hour later rather than on every poll, and the retry goes only to the devices still missing today's reminder.
- **Not sent** — if no exercise has ever been recorded (the monitor can't tell "never" from "before monitoring began"), while the serial link is down (the monitor can't know whether the generator exercised; the staleness watchdog covers that), or in `--mock` mode.

The policy lives in `exercise_reminder.py`; `generator_monitor.py` calls it after each good read.

### Per-device alert switches

The GenStat app's Settings sheet lets each phone switch off two kinds of push. The choices are stored on that phone's row in Supabase's `device_tokens` table, and the notifier asks for only the tokens that have the matching column set:

| Alert | `device_tokens` column | Notifier category |
|---|---|---|
| Outage, critical, power restored | `notify_state_changes` | `state_changes` |
| Overdue-exercise reminder | `notify_exercise_overdue` | `exercise_overdue` |

- "GenStat Not Responding" and `--test-push` always go to every active device.
- Both columns default to `true`. They're added by the Migrations section of `supabase/schema.sql`.
- If the filtered query fails (for example, the database hasn't been migrated yet), the monitor logs a warning and sends to every active device, so a missing migration never silences alerts.

### Staleness watchdog

If the monitor goes `stale_threshold_minutes` (default 15, see [Configuration](#configuration)) without a single successful serial read, it sends a push alert ("GenStat Not Responding") and exits. On both deployments the process supervisor (`systemd` with `Restart=on-failure`, or `launchd` with `KeepAlive`) then restarts it automatically.

This exists because the supervisor alone only restarts a *crashed* process — a process that stays alive but silently stops receiving serial data (e.g. after a USB adapter reset) looks "healthy" to the supervisor indefinitely. The watchdog turns that failure mode into a normal restart-and-alert instead of a silent, unbounded outage.

- **Missing port.** If the serial port can't be opened at startup (adapter unplugged, or not enumerated yet after boot), the monitor keeps running and retries on every poll, so the watchdog alerts. It doesn't exit and restart silently.
- **Dropouts.** After a failed read, the port is closed and reopened on the next poll, which usually recovers from a USB reset before the watchdog has to restart anything.
- **One alert per outage.** "GenStat Not Responding" is sent once per outage, even though the watchdog keeps restarting the process. While the link stays down, it's repeated every `stale_reminder_hours` (default 6) with the total time down. When readings resume, one "GenStat Back Online" push says how long it was down. This state lives in `monitoring/stale_alert_state.json` (gitignored).

---

## ⚠️ Safety Warning

> [!CAUTION]
> **The monitoring hardware requires physical access to the interior of an automatic transfer switch enclosure. This is extremely dangerous work that can result in severe injury or death.**
>
> An automatic transfer switch contains live mains voltage at all times — including on the utility input terminals — even when the generator is off and the circuit breakers inside the panel are open. The utility feed entering the enclosure from the top cannot be de-energized without disconnecting power at the utility meter. Contact with these terminals will cause severe injury or death.
>
> **All electrical work associated with this project must be performed by a licensed electrician.** If you are not a licensed electrician, do not open the transfer switch enclosure, do not route cables through it, and do not connect anything to the terminals or circuit boards inside.
>
> The software components of this project — the Python monitoring script, the iOS app, and the Supabase backend — can all be developed and tested independently without touching the electrical hardware.

---

## Hardware

The system reads from the **Kohler RDT-CFNA-0100B** via its built-in RS-232 serial port. The host at the end of the chain can be either a **Raspberry Pi** (dedicated, low-power, always-on) or a **Mac** (e.g. a Mac mini already running other services) — the serial chain itself is identical either way.

```
Kohler RDT Transfer Switch
  RS-232 port (DB9 female, P7 on MPAC 500 board)
        ↕  DB9 male-to-female flat ribbon cable
  Null modem adapter (DB9, crosses TX/RX lines)
        ↕
  FTDI USB-to-RS232 adapter (DB9 male, FTDI chipset)
        ↕  USB
  Host (Raspberry Pi or Mac)
  /dev/ttyUSB0 (Linux)  or  /dev/cu.usbserial-XXXX (macOS)
```

The chain has four components between the transfer switch and the host:

1. **Flat ribbon cable** — a DB9 male-to-female cable that routes from the P7 connector on the MPAC 500 board out through a gap in the transfer switch enclosure. This gets the serial signal outside the panel without permanent modification.
2. **Null modem adapter** — a DB9 crossover that swaps the TX and RX lines. The RDT's serial port is wired as DTE (like a computer), and so is the FTDI adapter — without the null modem, they'd both be transmitting on the same pin and listening on the same pin. The crossover fixes this.
3. **FTDI USB-to-RS232 adapter** — converts the RS-232 signal levels to USB. Handles level conversion internally, so no separate MAX232 or GPIO wiring is needed.
4. **USB to the host** — the FTDI adapter shows up as `/dev/ttyUSB0` on Linux, or `/dev/cu.usbserial-<serial>` on macOS. The macOS device name is tied to the specific adapter and can change if a different FTDI adapter is used — check `ls /dev/cu.*` and update `monitor.conf` if so.

> For full transfer switch documentation see the [Kohler RDT Manual (TP-6346)](http://www.fireelectronics.com/docs/Kohler%20Literature/lit/tp6346.pdf). A copy is in the repo at [`Manuals/tp6346.pdf`](../Manuals/tp6346.pdf) and is bundled in the iOS app.

### Serial Protocol

The Kohler MPAC 500 controller outputs status data automatically about once a minute with no query required:

- **Baud:** 19200 | **Data:** 8N1 | **Flow:** XOn/XOff

Each transmission alternates between two data blocks. The one the service uses contains live measurements:

```
Code Version B1.07
Normal Voltage      222
Normal Frequency    60.0
Emergency Voltage   0
Emergency Frequency 0.0
Normal Position
```

`Normal Voltage` is the utility source. `Emergency Voltage` is the generator output. `Normal Position` / `Emergency Position` indicates which source is powering the house. `Exerciser Active` or `Test Mode Active` may appear as additional lines during exercise or test cycles.

> Source: [Kohler RDT Manual, Section 5.6](http://www.fireelectronics.com/docs/Kohler%20Literature/lit/tp6346.pdf#page52)

---

## Requirements

- Python 3.9+
- `pyserial`, `httpx[http2]`, `PyJWT[crypto]` (see `requirements.txt`)
- A host with a USB serial adapter — a Raspberry Pi, a Mac, or any always-on machine — or `--mock` mode for development without hardware
- APNs signing key (`.p8` file) in the project root for push notifications, from the same Apple Developer team that signs the app
- A configured `Secrets.xcconfig` with Supabase credentials — see the [root README](../README.md#setup)

---

## Deployment

### File layout (both platforms)

```
~/GenStat/
├── Secrets.xcconfig            ← Supabase credentials (manually copied)
├── AuthKey_2YAF9CJDHJ.p8      ← APNs signing key (manually copied)
├── venv/                       ← Python virtual environment
└── monitoring/
    ├── generator_monitor.py    ← entry point
    ├── monitor.conf            ← all operational settings
    ├── interfaces.py
    ├── config_secrets.py
    ├── supabase_client.py
    ├── transfer_switch.py
    ├── persistence_supabase.py
    ├── notifier_apns.py
    ├── exercise_reminder.py    ← overdue-exercise reminder policy
    ├── exercise_reminder_state.json  ← created at runtime (git-ignored)
    ├── alert_queue.py          ← undelivered state-change alerts, retried with backoff
    ├── pending_alerts.json     ← created at runtime (git-ignored)
    └── tests/                  ← pytest test suite
```

### Running directly (either platform)

```bash
# Real hardware
python3 generator_monitor.py

# Mock mode (no hardware required) — great for development
python3 generator_monitor.py --mock
python3 generator_monitor.py --mock --scenario outage
python3 generator_monitor.py --mock --scenario all_states --block-delay 3

# Test push notification delivery
python3 generator_monitor.py --test-push
```

Available mock scenarios: `normal`, `weekly_test`, `outage`, `critical`, `all_states`

### macOS (`launchd`) — current deployment

Runs as a `LaunchDaemon` so it starts at boot and restarts automatically (`KeepAlive`) if it ever exits — including exits triggered by the staleness watchdog.

```xml
<!-- /Library/LaunchDaemons/studio.offbyone.genstat.plist -->
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
        <string>studio.offbyone.genstat</string>
    <key>ProgramArguments</key>
        <array>
            <string>/Users/<user>/GenStat/venv/bin/python</string>
            <string>/Users/<user>/GenStat/monitoring/generator_monitor.py</string>
        </array>
    <key>WorkingDirectory</key>
        <string>/Users/<user>/GenStat/monitoring</string>
    <key>UserName</key>
        <string><user></string>
    <key>RunAtLoad</key>
        <true/>
    <key>KeepAlive</key>
        <true/>
    <key>StandardOutPath</key>
        <string>/Users/<user>/GenStat/monitoring/genstat-stderr.log</string>
    <key>StandardErrorPath</key>
        <string>/Users/<user>/GenStat/monitoring/genstat-stderr.log</string>
</dict>
</plist>
```

```bash
sudo launchctl bootstrap system /Library/LaunchDaemons/studio.offbyone.genstat.plist
sudo launchctl kickstart -k system/studio.offbyone.genstat

# Check it's running
launchctl list | grep offbyone
tail -f /Users/<user>/GenStat/monitoring/genstat.log
```

#### Log file and permissions

launchd can't rotate the file it redirects stdout to, which is how `genstat.log` once grew without limit. So the monitor writes and rotates `genstat.log` itself (`log_file = genstat.log` under `[monitor]` in `monitor.conf`), and the plist above sends launchd's own stdout/stderr to `genstat-stderr.log`, which only catches output from before logging starts, such as a crash on import. The two go together: with `log_file` set but the plist still pointing at `genstat.log`, launchd and the monitor both write it, lines can appear twice, and after a rotation launchd keeps writing into the renamed `genstat.log.1`. The monitor logs a warning at startup when it finds that.

To upgrade an install whose plist still points at `genstat.log`:

1. Make sure `monitor.conf` has `log_file = genstat.log` under `[monitor]`.
2. In the plist, point `StandardOutPath` and `StandardErrorPath` at `/Users/<user>/GenStat/monitoring/genstat-stderr.log`, then reload it (`launchctl bootout` then `bootstrap`); a restart of the process alone doesn't pick up plist changes.
3. Make the existing log and the secrets owner-only:
   ```bash
   chmod 600 ~/GenStat/monitoring/genstat.log ~/GenStat/Secrets.xcconfig ~/GenStat/AuthKey_*.p8 ~/GenStat/monitoring/monitor_secrets.conf
   ```
4. Restart the daemon if step 2 didn't already.

At startup the monitor logs a warning for `Secrets.xcconfig`, the APNs key or `monitoring/monitor_secrets.conf` (the Supabase secret key) if other users can read them. The log no longer contains full device tokens, because httpx's per-request INFO lines are switched off.

To restart after a code change, always use `launchctl kickstart -k` rather than manually `kill`-ing and re-launching the process by hand — a manually started process and the daemon's own respawned copy can end up running simultaneously and fighting over the serial port (`"device reports readiness to read but returned no data (device disconnected or multiple access on port?)"` in the log is the symptom).

### Raspberry Pi (`systemd`) — legacy / alternative

The original deployment target, still supported for anyone running this on a dedicated Pi rather than a general-purpose Mac.

```ini
# /etc/systemd/system/generator-monitor.service
# Adjust paths and User to match your Pi setup
[Unit]
Description=Kohler Generator Monitor
After=network-online.target
Wants=network-online.target

[Service]
ExecStart=/home/<user>/GenStat/venv/bin/python /home/<user>/GenStat/monitoring/generator_monitor.py
WorkingDirectory=/home/<user>/GenStat/monitoring
Restart=on-failure
RestartSec=30
User=<user>

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable generator-monitor
sudo systemctl start generator-monitor

# Check it's running
sudo systemctl status generator-monitor
```

`install.sh` automates writing and enabling this unit — run it once as root on a fresh Pi (`sudo bash install.sh`). It's for Raspberry Pi / systemd only; on macOS, install the LaunchDaemon plist above by hand.

---

## Configuration

All operational settings live in **`monitor.conf`** (INI format). Edit this file to change behavior without modifying code:

```ini
[serial]
port = /dev/ttyUSB0
baud_rate = 19200
read_timeout = 60
voltage_threshold = 90

[monitor]
poll_interval = 35
stale_threshold_minutes = 15
exercise_reminder_days = 7
exercise_reminder_hour = 10
log_file = genstat.log

[apns]
enabled = true
key_id = 2YAF9CJDHJ
team_id = U8CJZMVND9
bundle_id = studio.offbyone.KohlerStat
use_sandbox = true

[network]
timeout = 10
max_retries = 3
retry_delay = 2
```

- **`serial.port`** — `/dev/ttyUSB0` on a Pi; on macOS this is a `/dev/cu.usbserial-XXXX` path that's specific to the physical adapter (check `ls /dev/cu.*`).
- **`monitor.stale_threshold_minutes`** — how long the monitor can go without a successful serial read before it alerts and restarts itself (see [Staleness watchdog](#staleness-watchdog)). Omitting this key defaults to 15.
- **`monitor.critical_confirm_readings`** — how many consecutive Critical readings it takes before the monitor enters Critical and sends "Generator Critical". Default 2. The first reading after utility drops often shows both voltages low because the generator is still starting. Set to 1 to alert on a single reading.
- **`monitor.log_file`** — when set (for example `genstat.log`, relative to `monitoring/`), the monitor writes its log to this file itself, rotates it at 10 MB keeping 5 old copies (`genstat.log.1` … `.5`), and creates the files owner-only (`600`). When unset, it logs to stderr as before. Only set it together with the plist change described in [Log file and permissions](#log-file-and-permissions), or launchd and the monitor both write `genstat.log`.
- **`monitor.stale_reminder_hours`** — while the serial link stays down, how often "GenStat Not Responding" is repeated. Default 6.
- **`monitor.exercise_reminder_days`** — the reminder fires once the last exercise is more than this many whole days old. Default 7. See [Overdue-exercise reminder](#overdue-exercise-reminder).
- **`monitor.exercise_reminder_hour`** — the local hour (0–23) from which the daily reminder can be sent. Default 10.
- **`apns.key_id`** / **`apns.team_id`** — the APNs Auth Key and the Apple Developer team it belongs to. They must be the same team that signs the app: currently Off By One Studio LLC, `U8CJZMVND9`, with key `2YAF9CJDHJ`. The key file `AuthKey_<key_id>.p8` goes in the project root. See the [root README](../README.md#3-apple-developer-team-and-push-key).

Credentials (Supabase URL and publishable key) are stored separately in `Secrets.xcconfig` in the project root — see the [root README](../README.md#setup) for details.

The monitor also needs a Supabase **secret key**, because the publishable key can't write tables or read device tokens. Create one in the Supabase dashboard (Project Settings → API Keys → Secret keys), then on the monitoring host:

```bash
cp monitoring/monitor_secrets.conf.template monitoring/monitor_secrets.conf
# set SUPABASE_SECRET_KEY = sb_secret_...
chmod 600 monitoring/monitor_secrets.conf
```

`monitor_secrets.conf` is gitignored and lives only on the monitoring host — never put the secret key in `Secrets.xcconfig`, the app or the widget. At startup the log says `Supabase: using the secret key`; if it warns that it's falling back to the publishable key, the file is missing or still has the placeholder.

---

## Displaying Status on iPhone

Two ways to see current status on your phone:

1. **The Xcode iOS app** — full native UI, reads the same `generator_status` table, and is where you set which pushes each phone gets. It's signed with the paid Off By One Studio LLC team, so a development install keeps working until the earlier of two dates: when the Apple Development certificate that signed it expires, or when its provisioning profile does. For the current build the certificate expires first, on June 10, 2027 (the profile runs to December 12, 2027). Renewing the expired one in Xcode and reinstalling resets the clock. A free "personal team" signature lasts only 7 days; TestFlight would remove the cable install entirely.
2. **`scriptable/GenStat.js`** — a [Scriptable](https://apps.apple.com/us/app/scriptable/id1405459188) (free) Home Screen widget that fetches `generator_status` directly via the Supabase REST API using the publishable/anon key. No Xcode, no signing, no expiry — just paste the script into the Scriptable app and add it as a widget. Good lightweight alternative while the native app is unpublished.

---

## Troubleshooting

**Serial port not found**
The FTDI adapter may have been assigned a different device name. On a Pi, run `ls /dev/ttyUSB*`; on macOS run `ls /dev/cu.usbserial-*`. Update `monitor.conf` with whatever it finds.

**Log shows "No data received" indefinitely, but the process never restarts**
This was a real failure mode before the staleness watchdog was added — `KeepAlive`/`Restart=on-failure` only restart a process that actually exits, and a process stuck retrying a dead serial connection never does. Make sure you're running a version of `generator_monitor.py` with the watchdog (check for `STALE_THRESHOLD_MINUTES` near the top of the file); if it's there and you still see this, `stale_threshold_minutes` may be set unexpectedly high in `monitor.conf`.

**Log shows `"device reports readiness to read but returned no data (device disconnected or multiple access on port?)"`**
Two processes are both holding the serial port open — almost always caused by manually starting the script (`nohup`/foreground) while the supervisor (`launchd`/`systemd`) is also running its own copy. Check for duplicates with `ps aux | grep generator_monitor`, kill the stray one, and use the supervisor's own restart command (`launchctl kickstart -k ...` or `systemctl restart ...`) instead of manual `kill`+relaunch going forward.

**Supabase errors like `[Errno 8] nodename nor servname provided, or not known`**
This is a DNS resolution failure for the Supabase hostname, not a credentials problem. A common cause on the free tier: the project auto-pauses after a period of no API activity (which can happen if the monitor itself was silently down for a while — see the watchdog above) and a paused project's subdomain stops resolving. Check the project's status in the Supabase dashboard and un-pause it if needed; DNS can take a minute or two to come back after resuming.

**No push notification received**
Run `python3 generator_monitor.py --test-push` and check the output. Common causes:
- Device token in Supabase is stale (app was reinstalled) — tokens that APNs rejects (`410`, or `400 BadDeviceToken` / `DeviceTokenNotForTopic` while another device accepts the push) are marked inactive automatically. If APNs rejects *every* token, the monitor logs a config error and deactivates none — check `use_sandbox`, `bundle_id` and `team_id`
- Focus mode on the iPhone is blocking notifications — add GenStat to the allowed apps list
- `use_sandbox = true` in `monitor.conf` but the app was built with a production profile (or vice versa)
- The push key and the app are from different Apple Developer teams — APNs answers with `InvalidProviderToken` or `BadDeviceToken`. `team_id` and the key must match the team that signs the app (see [Configuration](#configuration))
- You switched off that kind of alert in the app's Settings sheet — check the `notify_*` columns for your device in `device_tokens`

**Supabase connection errors**
Verify `Secrets.xcconfig` has the correct URL and key. The service retries transient network failures automatically (configurable via `[network]` in `monitor.conf`), but persistent auth errors mean the credentials are wrong.

**Service crashes and restarts**
- Raspberry Pi: check the journal with `journalctl -u generator-monitor -f`.
- macOS: check the log directly with `tail -f monitoring/genstat.log`, and confirm the daemon is loaded with `launchctl list | grep offbyone`.

---

## Architecture

<details>
<summary>For developers working on the codebase — click to expand</summary>

### File Structure

```
monitoring/
├── generator_monitor.py        # Orchestrator: CLI, main loop, state machine, staleness watchdog
├── interfaces.py               # ABCs + shared types (State, TransferSwitchData)
├── config_secrets.py           # Configuration and secrets loading
├── monitor_secrets.conf.template # Copy to monitor_secrets.conf and add the Supabase secret key
├── monitor.conf                # Operational settings (serial, APNs, network, staleness, exercise reminder)
├── supabase_client.py          # Shared Supabase HTTP client with retry logic
├── transfer_switch.py          # Kohler RDT reader, mock reader, serial parsing
├── persistence_supabase.py     # Supabase persistence backend
├── notifier_apns.py            # APNs push notification notifier
├── exercise_reminder.py        # Overdue-exercise reminder policy and its state file
├── requirements.txt
├── host_hygiene.py             # Rotating log file, quiet httpx logging, secret-permission check
├── install.sh                  # Raspberry Pi / systemd installer (not used on macOS)
├── README.md
└── tests/                      # pytest test suite

scriptable/
└── GenStat.js                  # iPhone Home Screen widget (Scriptable app)
```

### Interfaces (`interfaces.py`)

Three abstract base classes define the contract between layers:

**`TransferSwitchReader`** — reads hardware status and determines state
- `read_status() → TransferSwitchData | None`
- `determine_state(data) → State`
- `close()`

**`PersistenceBackend`** — stores state changes, events, and device tokens
- `publish_state_change(old_state, new_state, data, duration_seconds)`
- `get_device_tokens(category=None) → list[str]` — with a category (`"state_changes"` or `"exercise_overdue"`), only devices that have that alert switched on
- `mark_token_inactive(token)`
- `get_last_exercise_at() → str | None` — stored time of the last exercise (has a default that returns `None`)

**`Notifier`** — sends notifications on state transitions
- `notify_state_change(old_state, new_state, data, occurred_at=None, delivered_to=None) → bool` — returns `False` if a device that should get the alert hasn't, so `generator_monitor` keeps it queued; `occurred_at` is passed on retries, and `delivered_to` is the queue's record of which devices already have it
- `notify_stale(minutes_down) → bool` — sent by the staleness watchdog before it restarts the process (once per outage, then every `stale_reminder_hours`)
- `notify_recovered(minutes_down) → bool` — "back online" after a stale alert
- `notify_exercise_overdue(days) → bool` — the daily overdue-exercise reminder; returns `False` if no device accepted it, so the caller retries later

Each notifier implements its own policy for which transitions warrant a notification, and tags each push with the category the app's per-device switches control. Notifiers that need device tokens (e.g., `APNsNotifier`) receive the `PersistenceBackend` via constructor injection rather than accessing the database directly.

### Concrete Implementations

| Interface | Implementation | File |
|---|---|---|
| `TransferSwitchReader` | `KohlerRDTReader` | `transfer_switch.py` |
| `TransferSwitchReader` | `MockKohlerReader` | `transfer_switch.py` |
| `PersistenceBackend` | `SupabasePersistence` | `persistence_supabase.py` |
| `Notifier` | `APNsNotifier` | `notifier_apns.py` |

### Infrastructure

**`supabase_client.py`** provides the shared Supabase HTTP access layer with `post()`, `upsert()`, `get()`, `patch()` operations and exponential backoff retry on transient network failures. Both `SupabasePersistence` and device token management use this single client.

**`config_secrets.py`** loads two configuration sources:
- `monitor.conf` — operational settings (serial port, APNs, network retry parameters, staleness threshold, exercise reminder)
- `Secrets.xcconfig` — Supabase URL and publishable key (gitignored)
- `monitor_secrets.conf` — the Supabase secret key, monitoring host only (gitignored)

**`exercise_reminder.py`** holds the `ExerciseReminder` class: it decides when the daily overdue push is due, saves the last-sent date to `exercise_reminder_state.json` with an atomic write, and clears that state when an exercise is seen. It also provides `parse_timestamp()`, which reads Supabase `timestamptz` strings on Python versions before 3.11.

### Extending

To add a new transfer switch protocol (e.g., CT clamps), implement `TransferSwitchReader` in a new file. To swap Supabase for another database, implement `PersistenceBackend` — notifiers will automatically use the new backend for device tokens since they access tokens through the interface, not Supabase directly. The orchestrator wires components together in `main()`.

</details>

---

## License

[Licensed under the MIT License](../GenStat/LICENSE.md)
