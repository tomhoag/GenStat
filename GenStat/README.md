# GenStat iOS App

A SwiftUI iPhone app for monitoring a Kohler residential standby generator and automatic transfer switch in real time.

## Key Features

- **Live status display** — Ready, Exercising, Running, Critical, or Unknown with severity-based color coding
- **Generator visualization** — Custom power flow diagram showing which source — utility or generator — is currently supplying the house
- **Runtime tracking** — Total generator hours (outage only, exercise excluded), days since last exercise (highlighted in red when overdue), and last outage with duration
- **Event log** — Chronological history of every state transition with voltage readings and duration, loaded via infinite scroll pagination
- **Push notifications** — APNs alerts for power outages, critical states, and power restoration, plus a daily reminder when the generator hasn't exercised in over a week — sent directly from the monitoring host via HTTP/2
- **Home Screen and Lock Screen widgets** — WidgetKit extension with four widget families (small, medium, accessory circular, accessory rectangular) showing current generator state and last update time
- **Exercise schedule reminder** — After an outage, the app surfaces a reminder to verify the weekly exercise schedule, since the Kohler RDT clears it after a transfer event
- **Service reminders** — Server-driven banner when generator maintenance is due based on runtime hours, with confirmation flow to log service completion and a "Next Service" stat row
- **Foreground refresh** — Automatic refresh on launch and when the app is brought to the foreground, with a manual refresh button
- **Dynamic app icon** — App icon changes automatically to reflect the current generator state (green for ready, orange for running, red for critical, blue for exercising, gray for unknown)
- **Error handling** — Dismissable error banner with automatic recovery on the next successful poll
- **Settings sheet** — Gear button in the toolbar. Per-phone on/off switches for the state-change alerts and the overdue-exercise reminder, each with a one-line explanation, and the two equipment manuals
- **Bundled manuals** — The generator (TP-7092) and RDT transfer switch (TP-6346) PDFs ship inside the app and open in an in-app Quick Look viewer, so they work with no internet connection

---

## Architecture

### Tech Stack

| Layer | Technology |
|---|---|
| UI | SwiftUI (iOS 26+) |
| State | `@Observable` / `@State` |
| Networking | `URLSession` async/await |
| Backend | Supabase (PostgreSQL + REST API) |
| Testing | Swift Testing framework |
| Language | Swift 6.0, strict concurrency |

### Project Structure

```
GenStat/
├── GenStatApp.swift              # App entry point, notification permission, remote notification registration
├── Models/
│   ├── GeneratorState.swift      # Raw DB state enum (normal, weekly_test, outage, critical, unknown)
│   ├── DisplayStatus.swift       # User-facing status enum with labels and colors
│   ├── GeneratorStatus.swift     # Current status snapshot (Codable model)
│   └── GeneratorEvent.swift      # State-change event (Codable model)
├── Services/
│   ├── AppDelegate.swift         # UIApplicationDelegate — APNs token registration, foreground notification display, notification actions
│   ├── ExerciseReminderAction.swift # "Remind me to reset at 12:30" button on the overdue-exercise push
│   ├── SupabaseService.swift     # REST API client with ISO 8601 date decoding, device token registration, notification switches
│   ├── GeneratorMonitor.swift    # @Observable polling controller
│   └── NotificationSettings.swift # @Observable per-device alert switches, saved locally and to device_tokens
├── Views/
│   ├── ContentView.swift         # Root view, owns GeneratorMonitor, manages scene lifecycle
│   ├── StatusView.swift          # Main dashboard: power flow diagram, stats, toolbar (Settings, Event Log)
│   ├── SettingsView.swift        # Settings sheet: alert switches, bundled manuals (Quick Look)
│   ├── PowerFlowView.swift       # Replaceable power flow diagram — takes GeneratorState as input only
│   ├── EventLogView.swift        # Paginated event history list
│   ├── EventRow.swift            # Single event row: date, state transition, duration, voltages
│   └── ErrorBanner.swift         # Dismissable error notification banner
└── Assets.xcassets/

../Manuals/                       # PDFs bundled into the app target (synced folder in the Xcode project)
├── PDF-tp7092.pdf                # Generator manual
└── tp6346.pdf                    # RDT transfer switch manual
```

### Data Flow

```
Supabase REST API
       │
       ▼
 SupabaseService          Static async methods: fetchStatus(), fetchEvents()
       │
       ▼
 GeneratorMonitor         @Observable, @MainActor — owns state and refresh logic
       │
       ▼
   ContentView            @State owner, passes monitor to child views
    ┌──┴──┐
    ▼     ▼
StatusView  EventLogView  Read monitor properties, trigger refresh
```

### Notification Settings

The monitoring host, not the app, sends every push, so the Settings switches only take effect once they reach it. Each device's choices are stored on its own row in Supabase's `device_tokens` table:

| Switch | Column | Pushes it controls |
|---|---|---|
| Generator State Changes | `notify_state_changes` | Power outage, generator critical, power restored |
| Overdue Exercise | `notify_exercise_overdue` | Daily "Generator has not exercised in N days. Press and hold to set a 12:30 reminder." |

```
SettingsView toggle
       │
       ▼
NotificationSettings      @Observable — saves to UserDefaults, then queues a save
       │
       ▼
SupabaseService           POST /rest/v1/rpc/set_notification_preferences
       │
       ▼
Monitoring host           sends each push only to devices with that column true
```

- **Per device** — the switches apply to the phone they're set on. Other phones keep their own choices.
- **Offline and before registration** — choices are kept in `UserDefaults`, so they show correctly without a network. If the device token isn't known yet, they're sent as soon as `AppDelegate` registers it.
- **Failed saves** — a save that fails is marked unsynced, shown in red under the switches, and retried when the Settings sheet next opens or the app re-registers for notifications. Saves run one at a time and each sends the current values, so the last save always matches what the switches show.
- **Always sent** — "GenStat Not Responding" (the monitor's staleness alert) and the monitor's `--test-push` ignore the switches.
- Both columns default to `true`, so a device that has never opened Settings gets every alert.
- **Writes go through functions** — the app can't write any table directly. Registering a token, saving the switches, clearing the schedule check and logging a service all call `SECURITY DEFINER` functions (`SupabaseService.RPC`), which check their inputs and touch only the row they're for.

#### Remind me to reset at 12:30

The "Generator has not exercised in N days" push says "Press and hold to set a 12:30 reminder." Long-press it to get a **Remind me to reset at 12:30** button. Tapping it schedules a local notification for the next 12:30 PM (the generator's old exercise slot): "Reset the transfer switch exercise now." The app doesn't open, and it needs no Calendar or Reminders access.

- The monitor sets the push's category to `EXERCISE_OVERDUE`; `AppDelegate` registers that category, with its one action, at launch (`ExerciseReminderAction`).
- Tapping the button again replaces the pending reminder rather than adding a second one.
- At or after 12:30 the reminder is set for 12:30 the next day.

### Bundled Manuals

The PDFs live in the repo-root `Manuals/` folder, which is added to the GenStat target as a synced folder, so any PDF placed there is copied into the app bundle. The `Manual` enum in `SettingsView.swift` maps each manual to its file name, and the Settings sheet opens it with SwiftUI's `.quickLookPreview`, which provides paging and search. If a PDF is missing from a build, its button is disabled. `.gitignore` ignores `*.pdf` except `Manuals/*.pdf`.

### UI Architecture Note

`PowerFlowView` is deliberately isolated — it accepts a single `GeneratorState` value and has no knowledge of networking, Supabase, or app logic. The power flow diagram can be redesigned or replaced without touching any other file in the project.

### Status Color Scheme

| Status | Color | Meaning |
|---|---|---|
| Ready | Green | Generator is standing by, utility power OK |
| Exercising | Blue | Weekly exercise cycle in progress |
| Running | Orange | Generator is powering the home (outage) |
| Critical | Red | Generator fault or alarm condition |
| Unknown | Gray | Cannot determine state (e.g. network error) |

---

## Requirements

- iOS 26.2 or later
- Xcode 26.3 or later
- Swift 6.0
- A Supabase project with the tables described in the [root README](../README.md#database-schema) and its access model applied: anonymous `SELECT` on `generator_status` and `generator_events`, and the four app functions in `supabase/migrations/20261213_1_add_app_functions.sql`
- Membership in the Off By One Studio LLC Apple Developer team for device builds

---

## Build

1. Create `Secrets.xcconfig` in the project root (see [root README](../README.md#setup))
2. Make sure both manuals are in `Manuals/` at the repo root
3. Open `GenStat.xcodeproj` in Xcode
4. Signing uses the **Off By One Studio LLC** team (`U8CJZMVND9`) with Automatic signing; sign in to that team in Xcode's Accounts settings (see [root README](../README.md#3-apple-developer-team-and-push-key))
5. Build and run on a device or simulator

---

## Testing

The project includes 39 unit tests using the Swift Testing framework (`import Testing`), organized across six test files in the `GenStatTests/` target:

| File | Tests | Coverage |
|---|---|---|
| `GeneratorStateTests.swift` | 6 | Raw values, init, displayStatus/displayName/color mapping |
| `DisplayStatusTests.swift` | 4 | Labels, colors, `from(nil)`, `from(status)` mapping |
| `DecodingTests.swift` | 12 | ISO 8601 dates, GeneratorStatus/GeneratorEvent JSON, service hours computation |
| `GeneratorMonitorTests.swift` | 13 | Refresh logic, polling, error handling, pagination, service reminder guard |
| `DeviceTokenRegistrationTests.swift` | 4 | APNs device token hex encoding and registration |
| `MockDataSource.swift` | — | Mock `GeneratorDataFetching` and `TestFixtures` factory |

Tests use dependency injection via the `GeneratorDataFetching` protocol to avoid network calls. Run all tests from the GenStat scheme in Xcode.

---

## License

[Licensed under the MIT License](LICENSE.md)
