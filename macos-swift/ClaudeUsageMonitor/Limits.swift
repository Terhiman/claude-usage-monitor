import Foundation

// MARK: - Claude Code's saved sign-in

struct OAuth {
    var accessToken: String?
    var expiresAt: Double?              // ms since epoch; 0 = login has ended
    var refreshTokenExpiresAt: Double?  // ms since epoch
    var loginEnded: Bool
    var subscriptionType: String?

    init(_ o: [String: Any]) {
        accessToken = o["accessToken"] as? String
        expiresAt = (o["expiresAt"] as? NSNumber)?.doubleValue
        refreshTokenExpiresAt = (o["refreshTokenExpiresAt"] as? NSNumber)?.doubleValue
        loginEnded = OAuth.truthy(o["loginEnded"])
        subscriptionType = o["subscriptionType"] as? String
    }

    private static func truthy(_ v: Any?) -> Bool {
        switch v {
        case nil, is NSNull: return false
        case let s as String: return !s.isEmpty
        case let n as NSNumber: return n.boolValue
        default: return true
        }
    }

    /// The whole login has ended: only a fresh sign-in by the user fixes it.
    var loggedOut: Bool {
        if loginEnded || expiresAt == 0 { return true }
        if let r = refreshTokenExpiresAt, r != 0, r / 1000 < Date().timeIntervalSince1970 { return true }
        return false
    }

    /// Only the short-lived access token has expired: Claude Code can renew it.
    var expired: Bool {
        guard let e = expiresAt, e != 0 else { return false }
        return e / 1000 < Date().timeIntervalSince1970
    }
}

enum CredentialsError: Error {
    case notFound
    case keychainDenied
    case unreadable(String)
}

enum Credentials {
    /// Keychain item first (read with /usr/bin/security, which Claude Code itself
    /// uses to write the item, so no prompt per rebuild), then the JSON file.
    static func read() throws -> OAuth {
        #if DEBUG
        // Debug builds: `--creds-file <path>` replaces the Keychain and file, to test states.
        let args = CommandLine.arguments
        if let i = args.firstIndex(of: "--creds-file"), i + 1 < args.count {
            guard let data = try? Data(contentsOf: URL(fileURLWithPath: args[i + 1])) else { throw CredentialsError.notFound }
            guard let obj = parse(data) else { throw CredentialsError.unreadable("invalid JSON") }
            return try oauth(from: obj)
        }
        #endif
        var keychainProblem = false
        if let r = Shell.run("/usr/bin/security",
                             ["find-generic-password", "-s", Config.keychainService, "-w"],
                             timeout: 60, captureStdout: true) {
            if r.status == 0, let obj = parse(r.stdout) {
                return try oauth(from: obj)
            }
            // 44 = errSecItemNotFound: fall back to the file without complaint.
            if r.status != 44 { keychainProblem = true }
        }
        let file = Config.claudeDir.appendingPathComponent(".credentials.json")
        if let data = try? Data(contentsOf: file) {
            guard let obj = parse(data) else { throw CredentialsError.unreadable("invalid JSON in \(file.path)") }
            return try oauth(from: obj)
        }
        if keychainProblem { throw CredentialsError.keychainDenied }
        throw CredentialsError.notFound
    }

    private static func oauth(from obj: [String: Any]) throws -> OAuth {
        guard let o = obj["claudeAiOauth"] as? [String: Any] else { throw CredentialsError.notFound }
        return OAuth(o)
    }

    /// `security -w` prints the password as text, or as hex if it isn't printable.
    private static func parse(_ raw: Data) -> [String: Any]? {
        let text = String(decoding: raw, as: UTF8.self).trimmingCharacters(in: .whitespacesAndNewlines)
        if let d = text.data(using: .utf8),
           let obj = try? JSONSerialization.jsonObject(with: d) as? [String: Any] {
            return obj
        }
        guard text.count % 2 == 0, text.allSatisfy(\.isHexDigit) else { return nil }
        var bytes = [UInt8]()
        var i = text.startIndex
        while i < text.endIndex {
            let j = text.index(i, offsetBy: 2)
            guard let b = UInt8(text[i..<j], radix: 16) else { return nil }
            bytes.append(b)
            i = j
        }
        return try? JSONSerialization.jsonObject(with: Data(bytes)) as? [String: Any]
    }
}

// MARK: - Plan limits

struct Limit: Equatable {
    var utilization: Double?
    var resetsAt: String?
}

struct LimitsData: Equatable {
    var items: [String: Limit] = [:]
}

enum LimitsOutcome {
    case success(LimitsData, plan: String?)
    /// `clearBars`: the problem means the old numbers are no longer meaningful.
    case failure(String, clearBars: Bool)
}

enum Messages {
    static let notSignedIn = "Not signed in to Claude Code — run `claude` in Terminal and sign in."
    static let loginEnded = "Claude Code's login has ended. Run `claude` in Terminal and sign in; the bars come back within a minute."
    static let keychainDenied = "macOS didn't allow access to Claude Code's sign-in in the Keychain. Click Refresh and choose 'Always Allow'."
    static let cliNotFound = "Sign-in expired and the `claude` CLI wasn't found — run `claude` once."
    static let renewFailed = "Sign-in expired and auto-renew failed — run `claude` in Terminal once (retrying in 10 min)."
    static let renewing = "Sign-in expired — renewing in the background…"
}

actor LimitsService {
    private var lastRenew = Date.distantPast
    private var lastRenewProblem: String?

    /// One full pass: read the sign-in, renew if needed, fetch.
    func fetch(onStatus: @escaping @Sendable (String) async -> Void) async -> LimitsOutcome {
        var oauth: OAuth
        switch await readCredentials() {
        case .success(let o): oauth = o
        case .failure(let message, let clear): return .failure(message, clearBars: clear)
        }

        if oauth.loggedOut { return .failure(Messages.loginEnded, clearBars: true) }

        if oauth.expired {
            guard await renew(onStatus: onStatus), case .success(let fresh) = await readCredentials(), !fresh.expired else {
                return .failure(lastRenewProblem ?? Messages.renewFailed, clearBars: false)
            }
            oauth = fresh
        }

        var outcome = await request(oauth)
        if case .failure(_, _) = outcome, lastStatus == 401 {
            // Token revoked or rotated early: renew once and retry once.
            if await renew(onStatus: onStatus), case .success(let fresh) = await readCredentials() {
                outcome = await request(fresh)
            }
        }
        return outcome
    }

    private enum CredRead { case success(OAuth), failure(String, Bool) }

    private func readCredentials() async -> CredRead {
        await withCheckedContinuation { cont in
            DispatchQueue.global(qos: .utility).async {
                do {
                    cont.resume(returning: .success(try Credentials.read()))
                } catch CredentialsError.notFound {
                    cont.resume(returning: .failure(Messages.notSignedIn, true))
                } catch CredentialsError.keychainDenied {
                    cont.resume(returning: .failure(Messages.keychainDenied, true))
                } catch CredentialsError.unreadable(let why) {
                    cont.resume(returning: .failure("Couldn't read Claude Code's sign-in (\(why)).", false))
                } catch {
                    cont.resume(returning: .failure("Couldn't read Claude Code's sign-in: \(error.localizedDescription)", false))
                }
            }
        }
    }

    private var lastStatus: Int?

    private func request(_ oauth: OAuth) async -> LimitsOutcome {
        lastStatus = nil
        guard let token = oauth.accessToken, !token.isEmpty else {
            return .failure(Messages.notSignedIn, clearBars: true)
        }
        var req = URLRequest(url: Config.usageURL, cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: 15)
        req.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        req.setValue("oauth-2025-04-20", forHTTPHeaderField: "anthropic-beta")
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.setValue("claude-usage-monitor/1.0", forHTTPHeaderField: "User-Agent")
        do {
            let (data, response) = try await URLSession.shared.data(for: req)
            let code = (response as? HTTPURLResponse)?.statusCode ?? 0
            lastStatus = code
            guard code == 200 else {
                let hint = (code == 401 || code == 403) ? " — run `claude` once to refresh the sign-in" : ""
                return .failure("HTTP \(code)\(hint)", clearBars: false)
            }
            guard let obj = try JSONSerialization.jsonObject(with: data) as? [String: Any] else {
                return .failure("Unexpected reply from the usage API", clearBars: false)
            }
            var result = LimitsData()
            for (key, _) in Config.limitKeys {
                guard let item = obj[key] as? [String: Any] else { continue }
                result.items[key] = Limit(utilization: (item["utilization"] as? NSNumber)?.doubleValue,
                                          resetsAt: item["resets_at"] as? String)
            }
            return .success(result, plan: oauth.subscriptionType)
        } catch {
            return .failure(String(error.localizedDescription.prefix(160)), clearBars: false)
        }
    }

    // MARK: Renewing

    /// Lets Claude Code renew its own sign-in with one tiny Haiku request.
    /// Rate-limited so a persistent failure can't keep spending usage.
    private func renew(onStatus: @escaping @Sendable (String) async -> Void) async -> Bool {
        guard Date().timeIntervalSince(lastRenew) >= Config.renewCooldown else { return false }
        lastRenew = Date()
        guard let exe = await Self.findClaude() else {
            lastRenewProblem = Messages.cliNotFound
            return false
        }
        lastRenewProblem = nil
        await onStatus(Messages.renewing)
        _ = await Shell.runAsync(exe, ["-p", "Reply with just: ok", "--model", "haiku"],
                                 cwd: FileManager.default.homeDirectoryForCurrentUser,
                                 timeout: Config.renewTimeout)
        return true
    }

    static func findClaude() async -> String? {
        let home = FileManager.default.homeDirectoryForCurrentUser.path
        let candidates = ["\(home)/.local/bin/claude", "\(home)/.claude/local/claude",
                          "/opt/homebrew/bin/claude", "/usr/local/bin/claude"]
        if let hit = candidates.first(where: { FileManager.default.isExecutableFile(atPath: $0) }) {
            return hit
        }
        guard let r = await Shell.runAsync("/bin/zsh", ["-lc", "command -v claude"], timeout: 15, captureStdout: true),
              r.status == 0 else { return nil }
        let path = String(decoding: r.stdout, as: UTF8.self).trimmingCharacters(in: .whitespacesAndNewlines)
        return path.hasPrefix("/") && FileManager.default.isExecutableFile(atPath: path) ? path : nil
    }
}
