#if DEBUG
import AppKit
import ServiceManagement
import SwiftUI
import UserNotifications

/// Debug builds only: `open ClaudeUsageMonitor.app --args --dump <folder>` writes
/// state.json and window.png there every 10 s, so the app can be checked from a script.
@MainActor
enum DebugDump {
    static var notificationAuth = -1

    static func startIfRequested(_ model: AppModel) {
        let args = CommandLine.arguments
        guard let i = args.firstIndex(of: "--dump"), i + 1 < args.count else { return }
        let dir = URL(fileURLWithPath: args[i + 1], isDirectory: true)
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        // Menu actions from a script: the same calls the menu items make.
        DistributedNotificationCenter.default().addObserver(forName: .init("claude-usage-monitor.debug"), object: nil, queue: .main) { note in
            Task { @MainActor in
                switch note.object as? String {
                case "test-notification": model.testNotification()
                case "login-on": model.setLogin(true)
                case "login-off": model.setLogin(false)
                case "refresh": model.refreshLimits()
                default: break
                }
                write(model, to: dir)
            }
        }
        Timer.scheduledTimer(withTimeInterval: 10, repeats: true) { _ in
            Task { @MainActor in write(model, to: dir) }
        }
    }

    static func write(_ model: AppModel, to dir: URL) {
        var limits: [String: Any] = [:]
        for (k, v) in model.limits?.items ?? [:] {
            limits[k] = ["utilization": v.utilization as Any, "resets_at": v.resetsAt as Any, "shown": Fmt.reset(v.resetsAt)]
        }
        let t = model.tokens
        var state: [String: Any] = [
            "menuTitle": model.menuTitle,
            "limits": limits,
            "limitsError": model.limitsError as Any,
            "updated": model.updated.map { Fmt.clock.string(from: $0) } as Any,
            "plan": model.plan as Any,
            "loginEnabled": model.loginEnabled,
            "windowVisible": model.window?.isVisible as Any,
            "windowLevel": model.window?.level.rawValue as Any,
            "tokens": ["block": t.block.total, "today": t.today, "week": t.week, "rate": t.ratePerMinute,
                       "blockStart": t.blockStart.map { Fmt.hourMinute.string(from: $0) } as Any,
                       "blockMessages": t.blockMessages, "records": t.recordCount, "files": t.fileCount,
                       "scannedAt": t.scannedAt.map { Fmt.clock.string(from: $0) } as Any,
                       "models": t.models.map { "\($0.name) \($0.tokens) \($0.messages)" },
                       "lastMinutes": Array(t.perMinute.suffix(10))],
        ]
        state["loginStatus"] = SMAppService.mainApp.status.rawValue
        state["notificationAuth"] = notificationAuth
        UNUserNotificationCenter.current().getNotificationSettings { s in
            Task { @MainActor in notificationAuth = s.authorizationStatus.rawValue }
        }
        if let data = try? JSONSerialization.data(withJSONObject: state, options: [.prettyPrinted, .sortedKeys]) {
            try? data.write(to: dir.appendingPathComponent("state.json"))
        }
        let content = VStack(alignment: .leading, spacing: 4) {
            PanelSection("Plan limits") { LimitsPanel() }
            PanelSection("Claude Code tokens (this computer)") { TokensPanel() }
            PanelSection("Last 60 minutes (tokens/min)") { ActivityChart(perMinute: t.perMinute) }
            PanelSection("Today by model") { ModelsPanel() }
        }
        .padding(12)
        .font(.system(size: 13))
        .foregroundStyle(Theme.fg)
        .frame(width: 440)
        .background(Theme.bg)
        .environmentObject(model)
        .environment(\.colorScheme, .dark)
        let renderer = ImageRenderer(content: content)
        renderer.scale = 2
        if let img = renderer.nsImage, let tiff = img.tiffRepresentation,
           let png = NSBitmapImageRep(data: tiff)?.representation(using: .png, properties: [:]) {
            try? png.write(to: dir.appendingPathComponent("window.png"))
        }
    }
}
#endif
