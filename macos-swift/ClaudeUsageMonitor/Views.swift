import AppKit
import SwiftUI

struct MainView: View {
    @EnvironmentObject var model: AppModel

    var body: some View {
        VStack(spacing: 0) {
            header
            ScrollView {
                VStack(alignment: .leading, spacing: 4) {
                    PanelSection("Plan limits") { LimitsPanel() }
                    PanelSection("Claude Code tokens (this computer)") { TokensPanel() }
                    PanelSection("Last 60 minutes (tokens/min)") { ActivityChart(perMinute: model.tokens.perMinute) }
                    PanelSection("Today by model") { ModelsPanel() }
                }
                .padding(.horizontal, 12)
                .padding(.bottom, 8)
            }
            footer
        }
        .font(.system(size: 13))
        .foregroundStyle(Theme.fg)
        .background(Theme.bg)
        .frame(minWidth: 400, minHeight: 480)
        .preferredColorScheme(.dark)
        .background(WindowAccessor { model.window = $0 })
    }

    private var header: some View {
        HStack(spacing: 10) {
            Text("Claude Usage").font(.system(size: 18, weight: .bold))
            if let plan = model.plan, !plan.isEmpty {
                Text(plan.capitalized)
                    .font(.system(size: 12, weight: .semibold))
                    .padding(.horizontal, 7).padding(.vertical, 2)
                    .background(Capsule().fill(Theme.accent.opacity(0.25)))
                    .foregroundStyle(Theme.accent)
            }
            Spacer()
            Toggle("On top", isOn: $model.onTop)
                .toggleStyle(.checkbox)
                .foregroundStyle(Theme.muted)
            Button("Refresh") {
                model.refreshLimits()
                model.scanLogs()
            }
            .disabled(model.fetching)
        }
        .padding(.horizontal, 14)
        .padding(.top, 12)
        .padding(.bottom, 4)
    }

    private var footer: some View {
        let t = model.tokens
        let time = t.scannedAt.map { Fmt.clock.string(from: $0) } ?? "--"
        return HStack {
            Text("\(t.recordCount) messages from \(t.fileCount) log files  ·  logs \(time)")
            Spacer()
        }
        .font(.system(size: 12))
        .foregroundStyle(Theme.muted)
        .padding(.horizontal, 14)
        .padding(.vertical, 6)
    }
}

/// A titled panel, like the Windows app's sections.
struct PanelSection<Content: View>: View {
    let title: String
    @ViewBuilder let content: Content

    init(_ title: String, @ViewBuilder content: () -> Content) {
        self.title = title
        self.content = content()
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 5) {
            Text(title.uppercased())
                .font(.system(size: 12, weight: .bold))
                .kerning(0.6)
                .foregroundStyle(Theme.accent)
                .padding(.top, 10)
                .padding(.leading, 2)
            VStack(alignment: .leading, spacing: 8) { content }
                .padding(12)
                .frame(maxWidth: .infinity, alignment: .leading)
                .background(RoundedRectangle(cornerRadius: 8).fill(Theme.panel))
        }
    }
}

// MARK: - Plan limits

struct LimitsPanel: View {
    @EnvironmentObject var model: AppModel

    var body: some View {
        let now = model.tokens.scannedAt ?? Date()   // re-renders every 3 s, so countdowns stay fresh
        ForEach(Config.limitKeys, id: \.key) { key, label in
            let item = model.limits?.items[key]
            if let pct = item?.utilization {
                LimitBar(label: label, pct: pct, sub: Fmt.reset(item?.resetsAt, now: now))
            } else if Config.alwaysShownKeys.contains(key) {
                LimitBar(label: label, pct: nil, sub: "")
            }
        }
        if let err = model.limitsError {
            Text(Fmt.markdown(err))
                .foregroundStyle(Theme.amber)
                .fixedSize(horizontal: false, vertical: true)
                .textSelection(.enabled)
        } else if let updated = model.updated {
            Text("Updated \(Fmt.clock.string(from: updated))").foregroundStyle(Theme.muted)
        } else {
            Text("Loading…").foregroundStyle(Theme.muted)
        }
        if let note = model.notificationNote {
            Text(note).foregroundStyle(Theme.amber).fixedSize(horizontal: false, vertical: true)
        }
        if let note = model.loginNote {
            Text(note).foregroundStyle(Theme.muted).fixedSize(horizontal: false, vertical: true)
        }
    }
}

struct LimitBar: View {
    let label: String
    let pct: Double?
    let sub: String

    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            HStack {
                Text(label).font(.system(size: 14, weight: .semibold))
                Spacer()
                Text(pct.map(Fmt.percent) ?? "--")
                    .font(.system(size: 14, weight: .bold).monospacedDigit())
                    .foregroundStyle(pct.map(Theme.barColor) ?? Theme.muted)
            }
            GeometryReader { geo in
                ZStack(alignment: .leading) {
                    Capsule().fill(Theme.track)
                    if let pct {
                        Capsule()
                            .fill(Theme.barColor(pct))
                            .frame(width: max(pct > 0 ? 6 : 0, geo.size.width * min(max(pct, 0), 100) / 100))
                    }
                }
            }
            .frame(height: 10)
            Text(sub.isEmpty ? " " : sub).foregroundStyle(Theme.muted)
        }
    }
}

// MARK: - Local tokens

struct TokensPanel: View {
    @EnvironmentObject var model: AppModel

    var body: some View {
        let t = model.tokens
        Grid(alignment: .leading, horizontalSpacing: 24, verticalSpacing: 8) {
            GridRow {
                Stat(label: "5h block", value: Fmt.tokens(t.block.total))
                Stat(label: "Today", value: Fmt.tokens(t.today))
            }
            GridRow {
                Stat(label: "7 days", value: Fmt.tokens(t.week))
                Stat(label: "Burn /min", value: Fmt.tokens(t.ratePerMinute),
                     color: t.ratePerMinute > 0 ? Theme.accent : Theme.fg)
            }
        }
        Text(blockLine(t)).foregroundStyle(Theme.muted)
        Grid(alignment: .leading, horizontalSpacing: 10, verticalSpacing: 2) {
            GridRow {
                Text("in").foregroundStyle(Theme.muted)
                Text(Fmt.tokens(t.block.input)).gridColumnAlignment(.trailing)
                Text("out").foregroundStyle(Theme.muted)
                Text(Fmt.tokens(t.block.output)).gridColumnAlignment(.trailing)
            }
            GridRow {
                Text("cache write").foregroundStyle(Theme.muted)
                Text(Fmt.tokens(t.block.cacheWrite))
                Text("read").foregroundStyle(Theme.muted)
                Text(Fmt.tokens(t.block.cacheRead))
            }
        }
        .font(.system(size: 13, design: .monospaced))
    }

    private func blockLine(_ t: TokenSnapshot) -> String {
        if !t.hasLogs { return "No Claude Code logs found in \(Config.claudeDir.path)/projects" }
        guard let start = t.blockStart else { return "No active 5-hour block" }
        let end = start.addingTimeInterval(Config.blockHours * 3600)
        let mins = max(0, Int(end.timeIntervalSince(t.scannedAt ?? Date()) / 60))
        return "Block \(Fmt.hourMinute.string(from: start))–\(Fmt.hourMinute.string(from: end))"
            + "  ·  \(mins / 60)h \(String(format: "%02d", mins % 60))m left  ·  \(t.blockMessages) msgs"
    }
}

struct Stat: View {
    let label: String
    let value: String
    var color: Color = Theme.fg

    var body: some View {
        VStack(alignment: .leading, spacing: 1) {
            Text(label).foregroundStyle(Theme.muted)
            Text(value).font(.system(size: 22, weight: .bold).monospacedDigit()).foregroundStyle(color)
        }
    }
}

struct ActivityChart: View {
    let perMinute: [Int]

    var body: some View {
        let peak = perMinute.max() ?? 0
        VStack(spacing: 3) {
            HStack {
                Text("peak \(Fmt.tokens(peak))")
                Spacer()
                Text("now")
            }
            .font(.system(size: 12))
            .foregroundStyle(Theme.muted)
            Canvas { ctx, size in
                let bw = size.width / 60
                let scale = Double(max(peak, 1))
                for (i, v) in perMinute.enumerated() where v > 0 {
                    let h = max(2, size.height * Double(v) / scale)
                    let rect = CGRect(x: Double(i) * bw + 1, y: size.height - h, width: max(1, bw - 2), height: h)
                    ctx.fill(Path(roundedRect: rect, cornerRadius: 1.5), with: .color(Theme.accent))
                }
                ctx.fill(Path(CGRect(x: 0, y: size.height - 1, width: size.width, height: 1)), with: .color(Theme.track))
            }
            .frame(height: 64)
        }
    }
}

struct ModelsPanel: View {
    @EnvironmentObject var model: AppModel

    var body: some View {
        let rows = model.tokens.models
        if rows.isEmpty {
            Text("No Claude Code activity today").foregroundStyle(Theme.muted)
        } else {
            Grid(alignment: .leading, horizontalSpacing: 14, verticalSpacing: 3) {
                ForEach(rows) { row in
                    GridRow {
                        Text(row.name).lineLimit(1).truncationMode(.tail)
                        Text(Fmt.tokens(row.tokens)).gridColumnAlignment(.trailing)
                        Text("\(row.messages) msg").foregroundStyle(Theme.muted).gridColumnAlignment(.trailing)
                    }
                }
            }
            .font(.system(size: 13, design: .monospaced))
        }
    }
}

// MARK: - Menu bar

struct MenuContent: View {
    @EnvironmentObject var model: AppModel
    @Environment(\.openWindow) private var openWindow

    var body: some View {
        Button("Show/Hide window") { model.toggleWindow { openWindow(id: "main") } }
        Button("Refresh") { model.refreshLimits(); model.scanLogs() }
        Divider()
        Button("Test notification") { model.testNotification() }
        Toggle("Start at login", isOn: Binding(get: { model.loginEnabled }, set: { model.setLogin($0) }))
        Divider()
        Button("Quit") { NSApp.terminate(nil) }.keyboardShortcut("q")
    }
}

/// Hands the hosting NSWindow to the model (for Show/Hide and "On top").
struct WindowAccessor: NSViewRepresentable {
    let onWindow: (NSWindow) -> Void

    func makeNSView(context: Context) -> NSView {
        let view = AccessorView()
        view.onWindow = onWindow
        return view
    }

    func updateNSView(_ nsView: NSView, context: Context) {}

    final class AccessorView: NSView {
        var onWindow: ((NSWindow) -> Void)?
        override func viewDidMoveToWindow() {
            super.viewDidMoveToWindow()
            if let window { onWindow?(window) }
        }
    }
}
