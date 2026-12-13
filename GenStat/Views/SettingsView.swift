import QuickLook
import SwiftUI

/// Notification switches and links to the equipment manuals.
struct SettingsView: View {
    @Bindable var settings: NotificationSettings
    @Environment(\.dismiss) private var dismiss
    @State private var openManual: URL?

    var body: some View {
        NavigationStack {
            Form {
                Section {
                    Toggle(isOn: $settings.stateChangeAlerts) {
                        Text("Generator State Changes")
                        Text("Outage, critical and power restored.")
                    }
                    Toggle(isOn: $settings.exerciseAlerts) {
                        Text("Overdue Exercise")
                        Text("Daily once it's missed a week.")
                    }
                } header: {
                    Text("Notifications")
                } footer: {
                    NotificationsFooter(syncStatus: settings.syncStatus)
                }

                Section("Manuals") {
                    ForEach(Manual.allCases) { manual in
                        Button(manual.title, systemImage: "book") {
                            openManual = manual.url
                        }
                        .disabled(manual.url == nil)
                    }
                }
            }
            .navigationTitle("Settings")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .confirmationAction) {
                    Button("Done") {
                        dismiss()
                    }
                }
            }
            .onAppear {
                settings.retryIfNeeded()
            }
            .quickLookPreview($openManual)
        }
    }
}

private struct NotificationsFooter: View {
    let syncStatus: NotificationSettings.SyncStatus

    var body: some View {
        switch syncStatus {
        case .synced:
            EmptyView()
        case .saving:
            Text("Saving…")
        case .waitingForDevice:
            Text("Will be saved once this iPhone is registered for notifications.")
        case .failed(let message):
            Text("Not saved to the monitor yet: \(message). It will try again the next time you open Settings.")
                .foregroundStyle(.red)
        }
    }
}

/// The Kohler manuals bundled with the app (from the repo's `Manuals/` folder),
/// so they open with no internet connection.
enum Manual: String, CaseIterable, Identifiable {
    /// TP-7092, the generator operation manual.
    case generator = "PDF-tp7092"
    /// TP-6346, the RDT transfer switch manual.
    case transferSwitch = "tp6346"

    var id: String { rawValue }

    var title: LocalizedStringKey {
        switch self {
        case .generator: "Generator Manual"
        case .transferSwitch: "Transfer Switch Manual"
        }
    }

    /// The bundled PDF, or `nil` if it is missing from the build.
    var url: URL? {
        Bundle.main.url(forResource: rawValue, withExtension: "pdf")
    }
}

#Preview {
    SettingsView(settings: NotificationSettings(defaults: UserDefaults(suiteName: "preview") ?? .standard))
}
