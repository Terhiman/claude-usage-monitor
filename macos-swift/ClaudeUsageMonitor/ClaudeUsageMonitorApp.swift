import AppKit
import SwiftUI

@main
struct ClaudeUsageMonitorApp: App {
    @NSApplicationDelegateAdaptor(AppDelegate.self) private var appDelegate
    @StateObject private var model = AppModel.shared

    var body: some Scene {
        Window("Claude Usage", id: "main") {
            MainView().environmentObject(model)
        }
        .defaultSize(width: 440, height: 860)

        MenuBarExtra {
            MenuContent().environmentObject(model)
        } label: {
            Text(model.menuTitle)
        }
    }
}

final class AppDelegate: NSObject, NSApplicationDelegate {
    func applicationDidFinishLaunching(_ notification: Notification) {
        Task { @MainActor in AppModel.shared.start() }
    }

    // The menu-bar item keeps the app alive after the window is closed.
    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { false }
}
