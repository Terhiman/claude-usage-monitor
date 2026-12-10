import AppKit
import ServiceManagement
import SwiftUI
import UserNotifications

@MainActor
final class AppModel: ObservableObject {
    static let shared = AppModel()

    // Plan limits
    @Published private(set) var limits: LimitsData?
    @Published private(set) var limitsError: String?
    @Published private(set) var updated: Date?
    @Published private(set) var plan: String?
    @Published private(set) var fetching = false

    // Local token usage
    @Published private(set) var tokens = TokenSnapshot()

    // Settings and state
    @Published private(set) var loginEnabled = false
    @Published private(set) var loginNote: String?
    @Published private(set) var notificationNote: String?
    @Published var onTop: Bool = UserDefaults.standard.object(forKey: "onTop") as? Bool ?? true {
        didSet {
            UserDefaults.standard.set(onTop, forKey: "onTop")
            applyWindowLevel()
        }
    }
    weak var window: NSWindow? { didSet { applyWindowLevel() } }

    private let service = LimitsService()
    private let reader = LogReader()
    private let logQueue = DispatchQueue(label: "claude-usage-monitor.logs", qos: .utility)
    private var scanning = false
    private var timers: [Timer] = []
    private var started = false

    var menuTitle: String {
        if let pct = limits?.items["five_hour"]?.utilization { return "Claude \(Fmt.percent(pct))" }
        return "Claude --"
    }

    func start() {
        guard !started else { return }
        started = true
        Notifier.shared.setUp()
        refreshLoginState()
        scanLogs()
        refreshLimits()
        timers = [
            Timer.scheduledTimer(withTimeInterval: Config.logRefresh, repeats: true) { _ in
                Task { @MainActor in AppModel.shared.scanLogs() }
            },
            Timer.scheduledTimer(withTimeInterval: Config.limitsRefresh, repeats: true) { _ in
                Task { @MainActor in AppModel.shared.refreshLimits() }
            },
        ]
        timers.forEach { RunLoop.main.add($0, forMode: .common) }
        #if DEBUG
        DebugDump.startIfRequested(self)
        #endif
    }

    // MARK: Logs

    func scanLogs() {
        guard !scanning else { return }
        scanning = true
        logQueue.async { [reader] in
            reader.scan()
            let snap = reader.snapshot()
            Task { @MainActor in
                let model = AppModel.shared
                model.scanning = false
                model.tokens = snap
            }
        }
    }

    // MARK: Plan limits

    func refreshLimits() {
        guard !fetching else { return }
        fetching = true
        Task {
            let outcome = await service.fetch { message in
                await MainActor.run { AppModel.shared.limitsError = message }
            }
            fetching = false
            switch outcome {
            case .success(let data, let plan):
                limits = data
                self.plan = plan
                limitsError = nil
                updated = Date()
                checkAlerts(data)
            case .failure(let message, let clearBars):
                if clearBars { limits = nil; updated = nil }
                limitsError = message
            }
        }
    }

    // MARK: Near-limit notifications

    /// Once per threshold per limit window; a window is identified by its reset
    /// time, so the next window can alert again. Survives restarts.
    private func checkAlerts(_ data: LimitsData) {
        let defaults = UserDefaults.standard
        var state = defaults.dictionary(forKey: "alertState") as? [String: Int] ?? [:]
        var changed = false
        for (key, label) in Config.limitKeys {
            guard let item = data.items[key], let pct = item.utilization,
                  let level = Config.alertThresholds.filter({ pct >= Double($0) }).max() else { continue }
            let stateKey = "\(key)|\((item.resetsAt ?? "").prefix(16))"
            if state[stateKey, default: 0] >= level { continue }
            state[stateKey] = level
            changed = true
            let title = level >= Config.alertThresholds.max()!
                ? "Claude: \(label) almost used up (\(Fmt.percent(pct)))"
                : "Claude: \(label) at \(Fmt.percent(pct))"
            let reset = Fmt.reset(item.resetsAt)
            Notifier.shared.post(title: title,
                                 body: reset.isEmpty ? "Approaching your plan limit" : reset.prefix(1).uppercased() + reset.dropFirst())
        }
        if changed {
            // Keep it small: the newest 40 windows (keys end in the reset time).
            if state.count > 40 {
                let keep = state.keys.sorted { $0.split(separator: "|").last ?? "" > $1.split(separator: "|").last ?? "" }.prefix(40)
                state = state.filter { keep.contains($0.key) }
            }
            defaults.set(state, forKey: "alertState")
        }
    }

    func testNotification() {
        let levels = Config.alertThresholds.map { "\($0)%" }.joined(separator: " and ")
        Notifier.shared.post(title: "Claude usage - test",
                             body: "Notifications are working. You'll get one at \(levels) of a limit.") { allowed in
            Task { @MainActor in
                let model = AppModel.shared
                model.notificationNote = allowed ? nil
                    : "Notifications are turned off for Claude Usage Monitor. Turn on Allow Notifications in System Settings › Notifications."
                if !allowed { Notifier.openSettings() }
            }
        }
    }

    // MARK: Start at login

    func refreshLoginState() {
        let status = SMAppService.mainApp.status
        loginEnabled = status == .enabled
        loginNote = status == .requiresApproval
            ? "Allow Claude Usage Monitor in System Settings › General › Login Items." : nil
    }

    func setLogin(_ enabled: Bool) {
        do {
            if enabled { try SMAppService.mainApp.register() } else { try SMAppService.mainApp.unregister() }
        } catch {
            Notifier.shared.post(title: "Claude Usage Monitor",
                                 body: "Couldn't change Start at login: \(error.localizedDescription)")
        }
        refreshLoginState()
        if enabled && SMAppService.mainApp.status == .requiresApproval {
            SMAppService.openSystemSettingsLoginItems()
        }
    }

    // MARK: Window

    func toggleWindow(open: () -> Void) {
        if let w = window, w.isVisible {
            w.close()
        } else {
            showWindow(open: open)
        }
    }

    func showWindow(open: () -> Void) {
        open()
        NSApp.activate(ignoringOtherApps: true)
        window?.makeKeyAndOrderFront(nil)
    }

    private func applyWindowLevel() {
        window?.level = onTop ? .floating : .normal
    }
}

// MARK: - Notifications

final class Notifier: NSObject, UNUserNotificationCenterDelegate {
    static let shared = Notifier()
    private var center: UNUserNotificationCenter { .current() }

    func setUp() {
        center.delegate = self
        center.requestAuthorization(options: [.alert, .sound]) { _, _ in }
    }

    func post(title: String, body: String, delivered: ((Bool) -> Void)? = nil) {
        center.requestAuthorization(options: [.alert, .sound]) { granted, _ in
            delivered?(granted)
            guard granted else { return }
            let content = UNMutableNotificationContent()
            content.title = title
            content.body = body
            content.sound = .default
            let req = UNNotificationRequest(identifier: UUID().uuidString, content: content, trigger: nil)
            UNUserNotificationCenter.current().add(req)
        }
    }

    static func openSettings() {
        let id = Bundle.main.bundleIdentifier ?? ""
        if let url = URL(string: "x-apple.systempreferences:com.apple.Notifications-Settings.extension?id=\(id)") {
            NSWorkspace.shared.open(url)
        }
    }

    // Show banners even while the window is frontmost.
    func userNotificationCenter(_ center: UNUserNotificationCenter, willPresent notification: UNNotification,
                                withCompletionHandler completionHandler: @escaping (UNNotificationPresentationOptions) -> Void) {
        completionHandler([.banner, .sound, .list])
    }
}
