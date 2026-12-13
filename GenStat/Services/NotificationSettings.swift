import Foundation

/// This iPhone's on/off switches for the pushes the generator monitor sends.
///
/// The monitor, not the app, sends every push, so the switches only work once
/// they reach it. Each device's choices are stored on its own row in the
/// Supabase `device_tokens` table (`notify_state_changes`,
/// `notify_exercise_overdue`), and the monitor only sends each kind of alert
/// to devices that have it switched on.
///
/// The choices are also kept in `UserDefaults`, so they show correctly offline
/// and can be sent as soon as the device token is known. A change that could
/// not be saved stays marked as unsynced and is retried the next time the app
/// registers for notifications or the settings sheet opens.
@MainActor
@Observable
final class NotificationSettings {
    static let shared = NotificationSettings()

    /// The state of the last attempt to save the switches to Supabase.
    enum SyncStatus: Equatable {
        case synced
        case saving
        case waitingForDevice
        case failed(String)
    }

    /// Outage, generator-critical and power-restored alerts.
    var stateChangeAlerts: Bool {
        didSet {
            defaults.set(stateChangeAlerts, forKey: Keys.stateChangeAlerts)
            scheduleSync()
        }
    }

    /// The daily reminder when the generator hasn't exercised in over a week.
    var exerciseAlerts: Bool {
        didSet {
            defaults.set(exerciseAlerts, forKey: Keys.exerciseAlerts)
            scheduleSync()
        }
    }

    private(set) var syncStatus: SyncStatus

    private let defaults: UserDefaults
    private var deviceToken: String?
    private var needsSync: Bool {
        didSet { defaults.set(needsSync, forKey: Keys.needsSync) }
    }
    private var syncTask: Task<Void, Never>?

    private enum Keys {
        static let stateChangeAlerts = "notifyStateChanges"
        static let exerciseAlerts = "notifyExerciseOverdue"
        static let needsSync = "notificationSettingsNeedSync"
        static let deviceToken = "apnsDeviceToken"
    }

    init(defaults: UserDefaults = .standard) {
        self.defaults = defaults
        stateChangeAlerts = defaults.object(forKey: Keys.stateChangeAlerts) as? Bool ?? true
        exerciseAlerts = defaults.object(forKey: Keys.exerciseAlerts) as? Bool ?? true
        needsSync = defaults.bool(forKey: Keys.needsSync)
        deviceToken = defaults.string(forKey: Keys.deviceToken)
        syncStatus = defaults.bool(forKey: Keys.needsSync) ? .waitingForDevice : .synced
    }

    /// Called after the device token has been registered with Supabase.
    /// Sends the current switches so the monitor has them for this device.
    func deviceTokenRegistered(_ token: String) {
        deviceToken = token
        defaults.set(token, forKey: Keys.deviceToken)
        scheduleSync()
    }

    /// Retries a save that failed earlier, if there is one.
    func retryIfNeeded() {
        if needsSync {
            scheduleSync()
        }
    }

    /// Queues a save of both switches. Saves run one at a time and each sends
    /// the values current when it starts, so the last one to finish always
    /// matches what the switches show.
    private func scheduleSync() {
        needsSync = true
        guard deviceToken != nil else {
            syncStatus = .waitingForDevice
            return
        }
        let previous = syncTask
        syncTask = Task {
            await previous?.value
            await sync()
        }
    }

    private func sync() async {
        guard let token = deviceToken else {
            syncStatus = .waitingForDevice
            return
        }
        let stateChanges = stateChangeAlerts
        let exercise = exerciseAlerts
        syncStatus = .saving
        do {
            try await SupabaseService.updateNotificationPreferences(
                token: token,
                stateChanges: stateChanges,
                exerciseOverdue: exercise
            )
            if stateChanges == stateChangeAlerts && exercise == exerciseAlerts {
                needsSync = false
                syncStatus = .synced
            }
        } catch {
            syncStatus = .failed(error.localizedDescription)
        }
    }
}
