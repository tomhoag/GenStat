import Foundation
import Testing
@testable import GenStat

/// The app's writes go through database functions, not table writes (#3).
/// These must match the function signatures in
/// supabase/migrations/20261213_1_add_app_functions.sql.
@Suite("Supabase RPC calls")
struct SupabaseRPCTests {

    private let token = String(repeating: "ab", count: 32)

    @Test("Register device token")
    func registerDeviceToken() {
        let rpc = SupabaseService.RPC.registerDeviceToken(token: token)
        #expect(rpc.path == "/rest/v1/rpc/register_device_token")
        #expect(rpc.parameters["p_token"] as? String == token)
        #expect(rpc.parameters["p_platform"] as? String == "ios")
        #expect(rpc.parameters.count == 2)
    }

    @Test("Set notification preferences")
    func setNotificationPreferences() {
        let rpc = SupabaseService.RPC.setNotificationPreferences(
            token: token, stateChanges: false, exerciseOverdue: true
        )
        #expect(rpc.path == "/rest/v1/rpc/set_notification_preferences")
        #expect(rpc.parameters["p_token"] as? String == token)
        #expect(rpc.parameters["p_notify_state_changes"] as? Bool == false)
        #expect(rpc.parameters["p_notify_exercise_overdue"] as? Bool == true)
    }

    @Test("Clear exercise schedule check takes no arguments")
    func clearExerciseScheduleCheck() {
        let rpc = SupabaseService.RPC.clearExerciseScheduleCheck
        #expect(rpc.path == "/rest/v1/rpc/clear_exercise_schedule_check")
        #expect(rpc.parameters.isEmpty)
    }

    @Test("Log service completed")
    func logServiceCompleted() {
        let rpc = SupabaseService.RPC.logServiceCompleted(hours: 212.5)
        #expect(rpc.path == "/rest/v1/rpc/log_service_completed")
        #expect(rpc.parameters["p_hours"] as? Float == 212.5)
    }

    @Test("Parameters serialize to JSON")
    func parametersSerialize() throws {
        let rpcs: [SupabaseService.RPC] = [
            .registerDeviceToken(token: token),
            .setNotificationPreferences(token: token, stateChanges: true, exerciseOverdue: false),
            .clearExerciseScheduleCheck,
            .logServiceCompleted(hours: 1),
        ]
        for rpc in rpcs {
            let data = try JSONSerialization.data(withJSONObject: rpc.parameters)
            #expect(!data.isEmpty)
        }
    }

    @Test("Function names match the SQL migration")
    func namesMatchMigration() throws {
        let migration = URL(filePath: #filePath)
            .deletingLastPathComponent()
            .deletingLastPathComponent()
            .appending(path: "supabase/migrations/20261213_1_add_app_functions.sql")
        let sql = try String(contentsOf: migration, encoding: .utf8)
        for name in ["register_device_token", "set_notification_preferences",
                     "clear_exercise_schedule_check", "log_service_completed"] {
            #expect(sql.contains("FUNCTION public.\(name)("))
        }
        for parameter in ["p_token", "p_platform", "p_notify_state_changes",
                          "p_notify_exercise_overdue", "p_hours"] {
            #expect(sql.contains(parameter))
        }
    }
}
