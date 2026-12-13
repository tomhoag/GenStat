import Foundation
import Testing
import UserNotifications
@testable import GenStat

@Suite("Exercise Reminder Action")
struct ExerciseReminderActionTests {

    private var calendar: Calendar {
        var calendar = Calendar(identifier: .gregorian)
        calendar.timeZone = TimeZone(identifier: "America/New_York") ?? .gmt
        return calendar
    }

    private func date(_ day: Int, _ hour: Int, _ minute: Int) -> Date {
        let components = DateComponents(year: 2026, month: 12, day: day, hour: hour, minute: minute)
        return calendar.date(from: components) ?? .distantPast
    }

    @Test("Before 12:30 the reminder is today")
    func beforeSlotIsToday() {
        #expect(ExerciseReminderAction.nextReminderDate(after: date(13, 10, 0), calendar: calendar) == date(13, 12, 30))
    }

    @Test("After 12:30 the reminder is tomorrow")
    func afterSlotIsTomorrow() {
        #expect(ExerciseReminderAction.nextReminderDate(after: date(13, 14, 0), calendar: calendar) == date(14, 12, 30))
    }

    @Test("Exactly 12:30 rolls to tomorrow")
    func atSlotIsTomorrow() {
        #expect(ExerciseReminderAction.nextReminderDate(after: date(13, 12, 30), calendar: calendar) == date(14, 12, 30))
    }

    @Test("Month end rolls into the next month")
    func monthEnd() {
        let next = ExerciseReminderAction.nextReminderDate(after: date(31, 18, 0), calendar: calendar)
        let expected = calendar.date(from: DateComponents(year: 2027, month: 1, day: 1, hour: 12, minute: 30))
        #expect(next == expected)
    }

    @Test("Category has the one background action")
    func categoryHasOneBackgroundAction() {
        let category = ExerciseReminderAction.category
        #expect(category.identifier == "EXERCISE_OVERDUE")
        #expect(category.actions.count == 1)
        let action = category.actions.first
        #expect(action?.identifier == ExerciseReminderAction.remindActionIdentifier)
        #expect(action?.options.contains(.foreground) == false)
    }

    @Test("Button reads \"Remind me to reset at 12:30\"")
    func buttonTitle() {
        #expect(ExerciseReminderAction.category.actions.first?.title == "Remind me to reset at 12:30")
    }

    @Test("Reminder request fires once at 12:30 with a fixed identifier")
    func reminderRequest() throws {
        let request = ExerciseReminderAction.reminderRequest(now: date(13, 9, 0), calendar: calendar)
        #expect(request.identifier == ExerciseReminderAction.reminderRequestIdentifier)
        #expect(!request.content.body.isEmpty)
        let trigger = try #require(request.trigger as? UNCalendarNotificationTrigger)
        #expect(trigger.repeats == false)
        #expect(trigger.dateComponents.day == 13)
        #expect(trigger.dateComponents.hour == 12)
        #expect(trigger.dateComponents.minute == 30)
    }

    @Test("Other actions are ignored")
    func otherActionsIgnored() async {
        let handled = await ExerciseReminderAction.handle(actionIdentifier: UNNotificationDefaultActionIdentifier)
        #expect(handled == false)
    }

    @Test("Category identifier matches the monitor")
    func matchesMonitor() throws {
        let root = URL(filePath: #filePath).deletingLastPathComponent().deletingLastPathComponent()
        let python = try String(contentsOf: root.appending(path: "monitoring/notifier_apns.py"), encoding: .utf8)
        #expect(python.contains("EXERCISE_OVERDUE_APNS_CATEGORY = \"\(ExerciseReminderAction.categoryIdentifier)\""))
    }
}
