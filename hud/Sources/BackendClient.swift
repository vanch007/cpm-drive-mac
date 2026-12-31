import Foundation

struct TraceEntry: Decodable {
    let ts: Double?
    let action: String
    let ok: Bool
    let ms: Double
    let detail: String
}

struct KillSwitchStatus: Decodable {
    let tripped: Bool
    let reason: String
    let vault_count: Int?
}

struct OmniStatus: Decodable {
    let core: String
    let ready: Bool
    let loading: Bool
    let init_ms: Double
    let error: String
}

struct SessionStats: Decodable {
    let connected: Bool
    let mode: String
    let decision_ms: Double
    let commit_ms: Double
    let units_sent: Int
    let quiet_frames_skipped: Int?
}

struct BusQuestion: Decodable {
    let question_id: String
    let task_id: String
    let text: String
}

struct AgentBusStatus: Decodable {
    let max_parallel: Int
    let active: Int
    let queued: Int
    let pending_question: BusQuestion?
}

struct MemoryStatus: Decodable {
    let memories: Int
    let profile_keys: Int
    let task_history: Int
    let active_schedules: Int
}

struct MCPStatus: Decodable {
    let server_count: Int
    let running_count: Int
    let calls_made: Int
}

struct TakeoverStatus: Decodable {
    let paused: Bool
    let reason: String
    let generation: Int?
}

struct ProactiveSummary: Decodable {
    let sent: Int
    let consumed: Int
    let rejected: Int
    let pending: Int
    let deferred: Int
    let unmatched_acks: Int
}

struct InjectionGuardStatus: Decodable {
    let tainted_pages: Int
    let blocked_attempts: Int
    let active_tainted_tokens: Int
}

struct MediaContextStatus: Decodable {
    let active: Bool
    let chunks_transcribed: Int
    let total_segments: Int
    let media_source: String
    let last_text_preview: String
    let sys_rms: Double
}

struct IdempotencyStatus: Decodable {
    let cooldown_s: Double
    let in_flight: Int
    let skipped_duplicates: Int
}

struct InterpreterStatus: Decodable {
    let enabled: Bool
    let target_language: String
}

struct PendingConfirmation: Decodable {
    let confirm_id: String
    let tier: Int
    let summary: String
}

struct SkydiveState: Decodable {
    let version: String
    let core_mode: String
    let state: String
    let live_caption: String?
    let duplex_mode: String
    let decision_ms: Double
    let commit_ms: Double
    let omni: OmniStatus
    let session: SessionStats
    let last_user_text: String?
    let last_ai_text: String?
    let redacted_vaults: Int?
    let screen_permission_granted: Bool?
    let visual_stale: Bool?
    let frame_seq: Int?
    let idle_sleeping: Bool?
    let mic_rms: Double?
    let suspected_barge_in: Bool?
    let takeover: TakeoverStatus
    let idempotency: IdempotencyStatus
    let proactive: ProactiveSummary?
    let injection_guard: InjectionGuardStatus?
    let media_context: MediaContextStatus?
    let interpreter: InterpreterStatus?
    let agent_bus: AgentBusStatus?
    let memory: MemoryStatus?
    let mcp: MCPStatus?
    let pending_confirmation: PendingConfirmation?
    let kill_switch: KillSwitchStatus
    let trace: [TraceEntry]
}

final class BackendClient {
    let baseURL: URL
    let wsURL: URL
    private let session: URLSession
    private var childProcess: Process?
    private var wsTask: URLSessionWebSocketTask?
    private var wsConnected = false

    var onWSMessage: (([String: Any]) -> Void)?

    init(port: Int = 8798) {
        self.baseURL = URL(string: "http://127.0.0.1:\(port)")!
        self.wsURL = URL(string: "ws://127.0.0.1:\(port)/ws/duplex")!
        let cfg = URLSessionConfiguration.ephemeral
        cfg.timeoutIntervalForRequest = 15
        cfg.timeoutIntervalForResource = 120
        self.session = URLSession(configuration: cfg)
    }

    func fetchState(completion: @escaping (SkydiveState?) -> Void) {
        let url = baseURL.appendingPathComponent("api/state")
        var req = URLRequest(url: url)
        req.timeoutInterval = 1.5
        session.dataTask(with: req) { data, resp, _ in
            guard let data = data,
                  let http = resp as? HTTPURLResponse,
                  http.statusCode == 200,
                  let decoded = try? JSONDecoder().decode(SkydiveState.self, from: data) else {
                DispatchQueue.main.async { completion(nil) }
                return
            }
            DispatchQueue.main.async { completion(decoded) }
        }.resume()
    }

    func postJSON(path: String, payload: [String: Any], completion: ((Bool) -> Void)? = nil) {
        let url = baseURL.appendingPathComponent(path)
        var req = URLRequest(url: url)
        req.httpMethod = "POST"
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.httpBody = try? JSONSerialization.data(withJSONObject: payload)
        req.timeoutInterval = 90
        session.dataTask(with: req) { _, resp, _ in
            let ok = (resp as? HTTPURLResponse)?.statusCode == 200
            DispatchQueue.main.async { completion?(ok) }
        }.resume()
    }

    func connectDuplexWS() {
        if wsConnected && wsTask != nil { return }
        wsTask?.cancel(with: .goingAway, reason: nil)
        let task = session.webSocketTask(with: wsURL)
        wsTask = task
        wsConnected = true
        task.resume()
        receiveNext()
    }

    private func receiveNext() {
        wsTask?.receive { [weak self] result in
            guard let self = self else { return }
            switch result {
            case .success(let msg):
                if case .string(let txt) = msg,
                   let data = txt.data(using: .utf8),
                   let obj = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] {
                    DispatchQueue.main.async {
                        self.onWSMessage?(obj)
                    }
                }
                self.receiveNext()
            case .failure:
                self.wsConnected = false
                self.wsTask = nil
                DispatchQueue.main.asyncAfter(deadline: .now() + 2.0) {
                    self.connectDuplexWS()
                }
            }
        }
    }

    func sendWSJSON(_ obj: [String: Any]) {
        guard wsConnected, let task = wsTask,
              let data = try? JSONSerialization.data(withJSONObject: obj),
              let txt = String(data: data, encoding: .utf8) else {
            return
        }
        task.send(.string(txt)) { _ in }
    }

    func ensureBridgeRunning(projectRoot: URL) {
        fetchState { [weak self] st in
            if st != nil {
                self?.connectDuplexWS()
                return
            }
            let script = projectRoot.appendingPathComponent("scripts/run_engine.sh")
            guard FileManager.default.fileExists(atPath: script.path) else { return }
            let p = Process()
            p.executableURL = URL(fileURLWithPath: "/bin/bash")
            p.arguments = [script.path]
            p.currentDirectoryURL = projectRoot
            p.standardOutput = Pipe()
            p.standardError = Pipe()
            do {
                try p.run()
                self?.childProcess = p
                DispatchQueue.main.asyncAfter(deadline: .now() + 1.2) {
                    self?.connectDuplexWS()
                }
            } catch {
                // Keep HUD online in disconnected mode.
            }
        }
    }

    func terminateOwnedBridge() {
        wsTask?.cancel(with: .goingAway, reason: nil)
        wsTask = nil
        wsConnected = false
        if let p = childProcess, p.isRunning {
            p.terminate()
        }
        childProcess = nil
    }
}
