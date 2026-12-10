import Foundation
import SwiftUI

// MARK: - Constants

enum Config {
    static let usageURL = URL(string: "https://api.anthropic.com/api/oauth/usage")!
    static let keychainService = "Claude Code-credentials"
    static let logRefresh: TimeInterval = 3          // local logs: every 3 s
    static let limitsRefresh: TimeInterval = 60      // plan limits: every 60 s
    static let renewCooldown: TimeInterval = 600     // at most one sign-in renewal per 10 min
    static let renewTimeout: TimeInterval = 180
    static let alertThresholds = [80, 95]
    static let blockHours: Double = 5

    /// `$CLAUDE_CONFIG_DIR`, else `~/.claude`.
    static var claudeDir: URL {
        if let dir = ProcessInfo.processInfo.environment["CLAUDE_CONFIG_DIR"], !dir.isEmpty {
            return URL(fileURLWithPath: (dir as NSString).expandingTildeInPath, isDirectory: true)
        }
        return FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent(".claude", isDirectory: true)
    }

    static let limitKeys: [(key: String, label: String)] = [
        ("five_hour", "Current session (5h)"),
        ("seven_day", "Weekly - all models"),
        ("seven_day_opus", "Weekly - Opus"),
        ("seven_day_sonnet", "Weekly - Sonnet"),
    ]
    /// Shown as an empty bar when missing; the others are hidden.
    static let alwaysShownKeys: Set<String> = ["five_hour", "seven_day"]
}

enum Theme {
    static let bg = Color(hex: 0x1E1E2E)
    static let panel = Color(hex: 0x2A2B3C)
    static let track = Color(hex: 0x3A3C4E)
    static let fg = Color(hex: 0xE6E6E6)
    static let muted = Color(hex: 0x9AA0A6)
    static let accent = Color(hex: 0xD97757)
    static let amber = Color(hex: 0xF0AD4E)
    static let red = Color(hex: 0xE5534B)

    static func barColor(_ pct: Double) -> Color {
        pct >= 95 ? red : pct >= 80 ? amber : accent
    }
}

extension Color {
    init(hex: UInt32) {
        self.init(.sRGB,
                  red: Double((hex >> 16) & 0xFF) / 255,
                  green: Double((hex >> 8) & 0xFF) / 255,
                  blue: Double(hex & 0xFF) / 255,
                  opacity: 1)
    }
}

// MARK: - Formatting

enum Fmt {
    /// `1.23k`, `4.56M`, `7.89B`.
    static func tokens(_ n: Double) -> String {
        for (unit, div) in [("B", 1e9), ("M", 1e6), ("k", 1e3)] where abs(n) >= div {
            return String(format: "%.2f%@", n / div, unit)
        }
        return String(Int(n))
    }

    static func tokens(_ n: Int) -> String { tokens(Double(n)) }

    static func percent(_ p: Double) -> String { String(format: "%.0f%%", p) }

    private static let isoPlain: ISO8601DateFormatter = {
        let f = ISO8601DateFormatter()
        f.formatOptions = [.withInternetDateTime]
        return f
    }()

    /// ISO 8601 with any number of fractional digits (the API sends
    /// microseconds, the logs milliseconds) and `Z` or `+00:00`.
    static func parseISO(_ s: String) -> Date? {
        guard let t = s.firstIndex(of: "T"), let dot = s[t...].firstIndex(of: ".") else {
            return isoPlain.date(from: s)
        }
        var end = s.index(after: dot)
        while end < s.endIndex, s[end].isNumber { end = s.index(after: end) }
        let fraction = Double("0" + s[dot..<end]) ?? 0
        guard let base = isoPlain.date(from: String(s[..<dot]) + String(s[end...])) else { return nil }
        return base.addingTimeInterval(fraction)
    }

    private static let dayTime: DateFormatter = {
        let f = DateFormatter()
        f.dateFormat = "EEE HH:mm"
        return f
    }()

    static let clock: DateFormatter = {
        let f = DateFormatter()
        f.dateFormat = "HH:mm:ss"
        return f
    }()

    static let hourMinute: DateFormatter = {
        let f = DateFormatter()
        f.dateFormat = "HH:mm"
        return f
    }()

    /// "resets in 2h 14m", or "resets Mon 09:00" when over a day away.
    static func reset(_ iso: String?, now: Date = Date()) -> String {
        guard let iso, let ts = parseISO(iso) else { return "" }
        let secs = max(0, Int(ts.timeIntervalSince(now)))
        if secs >= 86_400 { return "resets \(dayTime.string(from: ts))" }
        let mins = secs / 60
        return String(format: "resets in %dh %02dm", mins / 60, mins % 60)
    }

    /// Lets messages use `code` spans; falls back to plain text.
    static func markdown(_ s: String) -> AttributedString {
        (try? AttributedString(markdown: s)) ?? AttributedString(s)
    }
}

// MARK: - Running helper programs

enum Shell {
    struct Result {
        let status: Int32
        let stdout: Data
        let timedOut: Bool
    }

    /// PATH for child processes: apps opened from Finder get a minimal one.
    static var extendedPath: String {
        let home = FileManager.default.homeDirectoryForCurrentUser.path
        let extra = ["\(home)/.local/bin", "\(home)/.claude/local", "/opt/homebrew/bin", "/usr/local/bin"]
        let current = ProcessInfo.processInfo.environment["PATH"] ?? "/usr/bin:/bin:/usr/sbin:/sbin"
        return (extra + [current]).joined(separator: ":")
    }

    /// Runs a program hidden, blocking the calling thread; use `runAsync` from async code.
    static func run(_ path: String, _ args: [String], cwd: URL? = nil,
                    timeout: TimeInterval, captureStdout: Bool = false) -> Result? {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: path)
        p.arguments = args
        if let cwd { p.currentDirectoryURL = cwd }
        var env = ProcessInfo.processInfo.environment
        env["PATH"] = extendedPath
        p.environment = env
        p.standardInput = FileHandle.nullDevice
        p.standardError = FileHandle.nullDevice
        let pipe = Pipe()
        p.standardOutput = captureStdout ? pipe : FileHandle.nullDevice

        let exited = DispatchSemaphore(value: 0)
        p.terminationHandler = { _ in exited.signal() }
        do { try p.run() } catch { return nil }

        // Drain stdout on another thread so a full pipe can't block the child.
        var output = Data()
        let drained = DispatchSemaphore(value: 0)
        if captureStdout {
            DispatchQueue.global(qos: .utility).async {
                output = pipe.fileHandleForReading.readDataToEndOfFile()
                drained.signal()
            }
        } else {
            drained.signal()
        }

        if exited.wait(timeout: .now() + timeout) == .timedOut {
            p.terminate()
            return Result(status: -1, stdout: Data(), timedOut: true)
        }
        _ = drained.wait(timeout: .now() + 5)
        return Result(status: p.terminationStatus, stdout: output, timedOut: false)
    }

    static func runAsync(_ path: String, _ args: [String], cwd: URL? = nil,
                         timeout: TimeInterval, captureStdout: Bool = false) async -> Result? {
        await withCheckedContinuation { cont in
            DispatchQueue.global(qos: .utility).async {
                cont.resume(returning: run(path, args, cwd: cwd, timeout: timeout, captureStdout: captureStdout))
            }
        }
    }
}
