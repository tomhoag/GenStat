# Kohler GenStat

<div>
<img src="hero.png" alt="GenStat App Icon" width="200" height="150" align="left" hspace="16" vspace="4">

A complete home generator monitoring system: a monitoring service (running on a Raspberry Pi or a Mac) reads real-time data from a Kohler transfer switch over RS-232 and publishes state changes to Supabase. A SwiftUI iPhone app displays the current status, runtime history, and event log, and dynamically changes its icon to reflect the generator state. The system sends APNs push notifications for outages and critical events, plus a daily reminder when the weekly exercise has stopped running, with per-phone on/off switches in the app. It also includes Home Screen and Lock Screen widgets for at-a-glance status, and bundles the generator and transfer switch manuals so they open with no internet connection.

<br clear="both">
</div>

---

## Why This Exists

Residential standby generators run infrequently — typically a weekly exercise cycle and the occasional power outage. Between those events they sit idle, and most homeowners have no easy way to confirm the system is healthy without physically walking to the generator or the transfer switch panel to check the status LEDs.

This creates several blind spots:

- **Missed exercise cycles** — The Kohler RDT transfer switch has a known firmware issue where the weekly exercise schedule is cleared after a transfer event. Without visibility, the schedule may go unset for weeks or months without the homeowner knowing.
- **Silent failures** — If the generator fails to start during an outage, the homeowner may not know until they notice the lights are out. There is no built-in notification system.
- **No outage history** — The transfer switch has no accessible log. There is no way to know when the last outage occurred, how long it lasted, or how many hours the generator has accumulated.
- **Maintenance timing** — Generator manufacturers recommend service intervals based on runtime hours, but tracking those hours manually against a machine that runs for 20 minutes a week is impractical.

GenStat solves this by providing at-a-glance visibility into the operational state of the system. The monitoring service determines the current state from live voltage readings and publishes every state change to Supabase. The iOS app reads the Supabase database, presents the information in a clear, glanceable format, dynamically changes its app icon to reflect the current generator state, and sends push notifications when the generator enters a critical state or when an outage begins or ends. Home Screen and Lock Screen widgets provide persistent status visibility without opening the app.

The system catches all four meaningful states:

| State | Meaning |
|---|---|
| **Normal** | Utility power present, generator idle — everything is fine |
| **Weekly Test** | Generator running its exercise cycle — both voltages present |
| **Outage** | Utility power lost, generator supplying the house |
| **Critical** | Utility power lost AND generator not running — immediate attention required |

If the generator goes more than a week without exercising, the monitoring service pushes a reminder once a day until it exercises again, so a cleared exercise schedule can't go unnoticed for long. See [monitoring/README.md](monitoring/README.md#overdue-exercise-reminder).

The monitoring service also watches itself: if it goes too long without a successful reading from the transfer switch, it alerts and restarts automatically rather than failing silently — see [monitoring/README.md](monitoring/README.md#staleness-watchdog).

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

## Repository Structure

```
GenStat/                              ← repo root
├── README.md                         # This file — project overview
├── Secrets.xcconfig                  # Actual credentials — gitignored, never committed
├── Secrets.xcconfig.template         # Template for new developers — committed
├── GenStat.xcodeproj/
├── GenStat/                          # iOS app source (see GenStat/README.md)
│   ├── Models/
│   ├── Services/
│   ├── Views/
│   └── README.md
├── GenStatWidget/                    # WidgetKit extension — Home Screen and Lock Screen widgets
├── GenStatTests/                     # Swift Testing unit tests
├── Manuals/                          # Kohler PDFs bundled in the app (generator TP-7092, RDT transfer switch TP-6346)
├── monitoring/                       # Generator monitoring service — Raspberry Pi or macOS (see monitoring/README.md)
│   ├── generator_monitor.py
│   ├── exercise_reminder.py          # Daily overdue-exercise push policy
│   ├── install.sh                    # Raspberry Pi / systemd installer only (macOS uses a LaunchDaemon plist)
│   ├── requirements.txt
│   └── README.md
├── scriptable/                       # iPhone Home Screen widget script (Scriptable app)
│   └── GenStat.js
└── supabase/
    └── schema.sql                    # Database table definitions and RLS policies
```

> **Note:** All paths shown above reflect the expected repository structure. Verify that actual paths on your deployment match before running the monitoring service or install script.

---

## Setup

### 1. Create your secrets file

Both the iOS app and the Python monitoring script read credentials from a single `Secrets.xcconfig` file in the project root. This file is gitignored and must be created manually on each machine.

```bash
cp Secrets.xcconfig.template Secrets.xcconfig
```

Edit `Secrets.xcconfig` and replace the placeholder values with your actual Supabase project URL and publishable API key:

```
SUPABASE_URL = https://your-project.supabase.co
SUPABASE_KEY = sb_publishable_...
```

> **Note:** `Secrets.xcconfig` must never be committed to the repository. It is listed in `.gitignore`. Each developer and each deployment (including the monitoring host) must have its own copy.

### 2. Set up Supabase

Create a [Supabase](https://supabase.com) project and set up the three tables described in the [Database Schema](#database-schema) section below. The complete SQL for all tables, indexes, triggers, and RLS policies is provided in [`supabase/schema.sql`](supabase/schema.sql) — run it in the Supabase SQL editor to set up the entire schema at once.

`schema.sql` is safe to re-run: on an existing database, its **Migrations** section adds any columns that are missing (such as the `device_tokens` notification switches), so re-run it after pulling schema changes.

Changes to who can write what are shipped as ordered files in [`supabase/migrations/`](supabase/migrations/), because they have to be run in step with app and monitor deploys. Each file's header says what must be in place before it runs.

> **Note:** Free-tier Supabase projects auto-pause after a period of no API activity, and a paused project's endpoint stops resolving until you un-pause it from the dashboard. Worth knowing if the monitoring service or app suddenly can't reach Supabase after a long period of inactivity.

### 3. Apple Developer team and push key

The app and the push key must belong to the **same** Apple Developer team, or Apple rejects the pushes. This project is set up for **Off By One Studio LLC** (team ID `U8CJZMVND9`):

- **Signing** — all three targets (app, widget, tests) use Automatic signing with `DEVELOPMENT_TEAM = U8CJZMVND9`. Bundle IDs: `studio.offbyone.KohlerStat` (app) and `studio.offbyone.KohlerStat.Gen-Stat-Widget` (widget). A bundle ID can only be registered to one team at a time, so moving the app to another team means deleting these IDs from the old team first.
- **Push key** — an APNs Auth Key (`.p8`) created in the same team's developer account (Keys → Apple Push Notifications service). Put `AuthKey_<KEY_ID>.p8` in the project root on the monitoring host, and set `key_id`, `team_id` and `bundle_id` in `monitoring/monitor.conf`. The current key ID is `2YAF9CJDHJ`. Apple only lets you download a key once, so keep a backup. `*.p8` is gitignored.
- **Reinstalling after a team change** — iOS won't install a build from a new team over a copy signed by the old one. Delete the old app first (this clears its on-device data), then install; the new install registers a new push token.

### 4. Component-specific setup

- **iOS app** — See [GenStat/README.md](GenStat/README.md) for Xcode build instructions
- **Monitoring service** — See [monitoring/README.md](monitoring/README.md) for deployment on a Raspberry Pi (systemd) or a Mac (`launchd`)
- **Scriptable widget** — An alternative, lightweight way to see status on your iPhone Home Screen without installing the iOS app — see [monitoring/README.md](monitoring/README.md#displaying-status-on-iphone)

---

## Database Schema

All monitoring data is stored in **Supabase** (hosted PostgreSQL with REST API). Three tables are used:

**`generator_status`** (single row, id = 1)

| Column | Type | Description |
|---|---|---|
| `id` | `int` | Always 1 |
| `updated_at` | `timestamptz` | Last backend update |
| `current_state` | `text` | One of: normal, weekly_test, outage, critical, unknown |
| `utility_voltage` | `float` | Mains voltage |
| `generator_voltage` | `float` | Generator output voltage |
| `generator_runtime_hours` | `float` | Lifetime runtime hours (outage only, excludes exercise) |
| `last_exercise_at` | `timestamptz` | Last completed exercise |
| `last_outage_at` | `timestamptz` | Most recent outage start |
| `last_outage_duration_seconds` | `int` | Most recent outage duration |
| `exercise_schedule_check_needed` | `boolean` | Flag for exercise schedule reminder |
| `last_service_hours` | `float` | Runtime hours at last service |
| `service_interval_hours` | `float` | Hours between services (default 200) |
| `service_check_needed` | `boolean` | Flag for service reminder |

**`generator_events`** (append-only log)

| Column | Type | Description |
|---|---|---|
| `id` | `int` | Auto-incrementing primary key |
| `created_at` | `timestamptz` | When the event was recorded |
| `previous_state` | `text` | State before transition |
| `new_state` | `text` | State after transition |
| `utility_voltage` | `float` | Voltage at time of event |
| `generator_voltage` | `float` | Voltage at time of event |
| `duration_seconds` | `int` | How long the previous state lasted |

**`device_tokens`** (push notification registration)

| Column | Type | Description |
|---|---|---|
| `id` | `bigint` | Auto-generated identity primary key |
| `token` | `text` | APNs device token (unique) |
| `platform` | `text` | Device platform, default `'ios'` |
| `active` | `boolean` | Whether the token is currently valid, default `true` |
| `notify_state_changes` | `boolean` | This device wants outage, critical and power-restored alerts, default `true` |
| `notify_exercise_overdue` | `boolean` | This device wants the daily overdue-exercise reminder, default `true` |
| `created_at` | `timestamptz` | When the token was first registered |
| `updated_at` | `timestamptz` | Last update (auto-maintained by trigger) |

The two `notify_*` columns are set from the app's Settings sheet; the monitoring service only sends each kind of push to devices that have it switched on (see [monitoring/README.md](monitoring/README.md#per-device-alert-switches)).

All tables use Row Level Security. The publishable (anon) key that ships in the app and the Scriptable widget can only read `generator_status` and `generator_events`; it can't write any table or read `device_tokens`. The app's writes go through four `SECURITY DEFINER` functions (register a device token, save its alert switches, clear the schedule check, log a service). The monitoring service uses a Supabase secret key, kept on the monitoring host in `monitoring/monitor_secrets.conf`, which bypasses RLS. Since October 30, 2026 Supabase no longer grants the API roles access to new tables automatically, so `schema.sql` grants each role exactly what it needs (anon: read status and events; service_role: everything the monitor does). The complete schema including indexes, triggers, and RLS policies is defined in [`supabase/schema.sql`](supabase/schema.sql).

---

## Next Steps

- **Live Activity** — An iOS Live Activity showing current status on the Lock Screen during an active outage or exercise cycle
- **Historical charts** — Visualize runtime hours, outage frequency, and voltage trends over time using Swift Charts
- **SMS notifications** — Send SMS alerts on state changes via Twilio or similar, as a fallback when push delivery depends on network/internet availability
- **More notification preferences** — The Settings sheet already switches state-change and overdue-exercise pushes on or off per phone; still to do are SMS on/off with a phone number, and choosing individual state transitions
- **Extended telemetry** — Connect to the generator controller's Modbus interface to monitor battery voltage, coolant temperature, oil pressure, and RPM, in addition to the transfer switch data currently collected
- **Multiple generators** — Support monitoring more than one generator from a single app instance
- **Localization** — Add string catalog entries for all user-facing text
- **TestFlight distribution** — Move the iOS app to TestFlight so installs don't expire and require reinstalling via cable

---

## License

[Licensed under the MIT License](GenStat/LICENSE.md)

---

## Built With Claude

This project was developed collaboratively with [Claude](https://claude.ai), Anthropic's AI assistant, over several sessions in early 2026.

The collaboration followed a clear division of roles. The code — the Python monitoring service, the systemd and launchd configuration, the Supabase schema and RLS policies, and the GenStat iOS app specification — was written by Claude. Everything that shaped what got built was driven by the homeowner: defining the goals, asking the questions, providing hardware photographs and measurements, running commands on the monitoring host and reporting back the actual output, making design decisions when there were options, and pushing back when a proposed solution wasn't right.

The project started as a simple troubleshooting session for a Kohler generator that wouldn't start. Diagnosing a 7-year-old battery failure from fault codes led naturally to the question of ongoing visibility — and that question grew into the full monitoring system documented here. At each stage the homeowner decided what mattered, Claude figured out how to build it, and the back-and-forth between those two things is what produced the result.

It's a reasonable example of what human-AI collaboration looks like in practice: the human brings judgment, context, and real-world grounding; the AI brings breadth of knowledge and the ability to write and iterate on code quickly. Neither half works as well without the other.
