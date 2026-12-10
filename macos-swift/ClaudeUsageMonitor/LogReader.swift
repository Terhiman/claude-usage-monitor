import Foundation

struct UsageRecord {
    let time: Date
    let model: String
    let input: Int
    let output: Int
    let cacheWrite: Int
    let cacheRead: Int
    var total: Int { input + output + cacheWrite + cacheRead }
}

struct TokenSplit: Equatable {
    var input = 0, output = 0, cacheWrite = 0, cacheRead = 0
    var total: Int { input + output + cacheWrite + cacheRead }
    mutating func add(_ r: UsageRecord) {
        input += r.input; output += r.output; cacheWrite += r.cacheWrite; cacheRead += r.cacheRead
    }
}

struct ModelRow: Equatable, Identifiable {
    let name: String
    let tokens: Int
    let messages: Int
    var id: String { name }
}

/// Everything the window shows about local token usage, computed off the main thread.
struct TokenSnapshot: Equatable {
    var block = TokenSplit()
    var blockStart: Date?
    var blockMessages = 0
    var today = 0
    var week = 0
    var ratePerMinute = 0.0
    var models: [ModelRow] = []
    var perMinute: [Int] = Array(repeating: 0, count: 60)
    var recordCount = 0
    var fileCount = 0
    var scannedAt: Date?
    var hasLogs = false
}

/// Reads `~/.claude/projects/**/*.jsonl` incrementally. Not thread-safe: use from one queue.
final class LogReader: @unchecked Sendable {
    private var offsets: [String: UInt64] = [:]
    private var seen = Set<String>()
    private var records: [UsageRecord] = []
    private let usageMarker = Data("\"usage\"".utf8)

    private var projectsDir: URL { Config.claudeDir.appendingPathComponent("projects", isDirectory: true) }

    func scan() {
        let fm = FileManager.default
        guard let walker = fm.enumerator(at: projectsDir,
                                         includingPropertiesForKeys: [.fileSizeKey, .isRegularFileKey],
                                         options: [],
                                         errorHandler: { _, _ in true }) else { return }
        var added = false
        for case let url as URL in walker where url.pathExtension == "jsonl" {
            guard let values = try? url.resourceValues(forKeys: [.fileSizeKey, .isRegularFileKey]),
                  values.isRegularFile == true, let size = values.fileSize.map(UInt64.init) else { continue }
            let path = url.path
            var offset = offsets[path] ?? 0
            if size < offset { offset = 0 }          // file rewritten
            if size == offset { offsets[path] = offset; continue }
            guard let fh = try? FileHandle(forReadingFrom: url) else { continue }
            defer { try? fh.close() }
            guard (try? fh.seek(toOffset: offset)) != nil,
                  let chunk = try? fh.readToEnd(), !chunk.isEmpty else { continue }
            // Only complete lines; a half-written last line waits for the next scan.
            guard let lastNL = chunk.lastIndex(of: 0x0A) else { continue }
            offsets[path] = offset + UInt64(lastNL - chunk.startIndex + 1)
            for line in chunk[chunk.startIndex...lastNL].split(separator: 0x0A) where ingest(Data(line)) {
                added = true
            }
        }
        if added { records.sort { $0.time < $1.time } }
    }

    private func ingest(_ line: Data) -> Bool {
        guard line.range(of: usageMarker) != nil,
              let obj = try? JSONSerialization.jsonObject(with: line) as? [String: Any],
              let msg = obj["message"] as? [String: Any],
              let usage = msg["usage"] as? [String: Any] else { return false }
        let id = msg["id"] as? String
        let requestId = obj["requestId"] as? String
        if id != nil || requestId != nil {
            let key = "\(id ?? "")|\(requestId ?? "")"
            if seen.contains(key) { return false }
            seen.insert(key)
        }
        guard let tsText = obj["timestamp"] as? String, let ts = Fmt.parseISO(tsText) else { return false }
        let model = (msg["model"] as? String).flatMap { $0.isEmpty ? nil : $0 } ?? "unknown"
        if model.hasPrefix("<") { return false }   // synthetic messages
        func n(_ k: String) -> Int { (usage[k] as? NSNumber)?.intValue ?? 0 }
        records.append(UsageRecord(time: ts, model: model,
                                   input: n("input_tokens"), output: n("output_tokens"),
                                   cacheWrite: n("cache_creation_input_tokens"),
                                   cacheRead: n("cache_read_input_tokens")))
        return true
    }

    /// Index of the first record at or after `start` (records are sorted).
    private func firstIndex(since start: Date) -> Int {
        var lo = 0, hi = records.count
        while lo < hi {
            let mid = (lo + hi) / 2
            if records[mid].time < start { lo = mid + 1 } else { hi = mid }
        }
        return lo
    }

    private func since(_ start: Date) -> ArraySlice<UsageRecord> { records[firstIndex(since: start)...] }

    /// Claude Code-style 5-hour blocks: a block starts at the hour-floored first
    /// message after a gap of 5 h, or after the previous block has ended.
    private func currentBlockStart(now: Date) -> Date? {
        let span = Config.blockHours * 3600
        var start: Date?
        var last: Date?
        for r in records {
            if start == nil || r.time >= start!.addingTimeInterval(span)
                || (last != nil && r.time.timeIntervalSince(last!) >= span) {
                start = Date(timeIntervalSince1970: (r.time.timeIntervalSince1970 / 3600).rounded(.down) * 3600)
            }
            last = r.time
        }
        guard let s = start, now < s.addingTimeInterval(span) else { return nil }
        return s
    }

    func snapshot(now: Date = Date()) -> TokenSnapshot {
        var s = TokenSnapshot()
        s.hasLogs = FileManager.default.fileExists(atPath: projectsDir.path)
        if let start = currentBlockStart(now: now) {
            s.blockStart = start
            let recs = since(start)
            s.blockMessages = recs.count
            for r in recs { s.block.add(r) }
        }
        let midnight = Calendar.current.startOfDay(for: now)
        var perModel: [String: (tokens: Int, msgs: Int)] = [:]
        for r in since(midnight) {
            s.today += r.total
            let name = String(r.model.replacingOccurrences(of: "claude-", with: "").prefix(24))
            perModel[name, default: (0, 0)].tokens += r.total
            perModel[name, default: (0, 0)].msgs += 1
        }
        s.models = perModel.map { ModelRow(name: $0.key, tokens: $0.value.tokens, messages: $0.value.msgs) }
            .sorted { $0.tokens != $1.tokens ? $0.tokens > $1.tokens : $0.name < $1.name }
        s.week = since(now.addingTimeInterval(-7 * 86_400)).reduce(0) { $0 + $1.total }
        s.ratePerMinute = Double(since(now.addingTimeInterval(-600)).reduce(0) { $0 + $1.total }) / 10

        let chartStart = now.addingTimeInterval(-3600)
        for r in since(chartStart) {
            let i = Int(r.time.timeIntervalSince(chartStart) / 60)
            if (0..<60).contains(i) { s.perMinute[i] += r.total }
        }
        s.recordCount = records.count
        s.fileCount = offsets.count
        s.scannedAt = now
        return s
    }
}
