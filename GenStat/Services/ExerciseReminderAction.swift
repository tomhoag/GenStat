import Foundation
import UserNotifications

/// The "Remind me to reset at 12:30" button on the monitor's overdue-exercise push.
///
/// The monitor tags that push with `categoryIdentifier`. Long-pressing it
/// shows the button; tapping it schedules a local notification for the next
/// 12:30 PM (the generator's old exercise slot) without opening the app.
enum ExerciseReminderAction {

    /// Must match `EXERCISE_OVERDUE_APNS_CATEGORY` in monitoring/notifier_apns.py.
    static let categoryIdentifier = "EXERCISE_OVERDUE"
    static let remindActionIdentifier = "REMIND_AT_1230"
    /// Reusing one identifier means tapping the button twice leaves one reminder.
    static let reminderRequestIdentifier = "exercise-reset-reminder"

    static let reminderHour = 12
    static let reminderMinute = 30

    /// The category to register at launch: one action that runs in the background.
    static var category: UNNotificationCategory {
        let remind = UNNotificationAction(
            identifier: remindActionIdentifier,
            title: String(localized: "Remind me to reset at 12:30"),
            options: []
        )
        return UNNotificationCategory(
            identifier: categoryIdentifier,
            actions: [remind],
            intentIdentifiers: [],
            options: []
        )
    }

    /// The next 12:30 PM strictly after `now`, in the calendar's time zone.
    static func nextReminderDate(after now: Date, calendar: Calendar = .current) -> Date {
        let components = DateComponents(hour: reminderHour, minute: reminderMinute, second: 0)
        return calendar.nextDate(
            after: now,
            matching: components,
            matchingPolicy: .nextTime
        ) ?? now.addingTimeInterval(24 * 3600)
    }

    /// The local notification to schedule when the button is tapped.
    static func reminderRequest(now: Date = .now, calendar: Calendar = .current) -> UNNotificationRequest {
        let content = UNMutableNotificationContent()
        content.title = String(localized: "Reset the Exercise Schedule")
        content.body = String(localized: "Reset the transfer switch exercise now.")
        content.sound = .default
        content.interruptionLevel = .timeSensitive

        let fireDate = nextReminderDate(after: now, calendar: calendar)
        let trigger = UNCalendarNotificationTrigger(
            dateMatching: calendar.dateComponents([.year, .month, .day, .hour, .minute], from: fireDate),
            repeats: false
        )
        return UNNotificationRequest(identifier: reminderRequestIdentifier, content: content, trigger: trigger)
    }

    /// Handles a tap on a notification action. Returns true if it was ours.
    @discardableResult
    static func handle(actionIdentifier: String, center: UNUserNotificationCenter = .current()) async -> Bool {
        guard actionIdentifier == remindActionIdentifier else { return false }
        do {
            try await center.add(reminderRequest())
        } catch {
            print("Failed to schedule the exercise reset reminder: \(error)")
        }
        return true
    }
}
