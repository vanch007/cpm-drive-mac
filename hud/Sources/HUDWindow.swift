import AppKit
import Foundation
import WebKit

final class HUDPanel: NSPanel {
    override var canBecomeKey: Bool { true }
    override var canBecomeMain: Bool { false }
}

final class WorkspacePanel: NSPanel {
    override var canBecomeKey: Bool { true }
    override var canBecomeMain: Bool { true }
}

final class HUDController: NSObject, NSWindowDelegate, NSMenuDelegate, WKNavigationDelegate, WKScriptMessageHandler {
    private let orbWindow: HUDPanel
    private let workspaceWindow: WorkspacePanel
    private let orbView: OrbView
    private let visualEffect = NSVisualEffectView()
    private let webView: WKWebView
    private let statusItem: NSStatusItem
    private let statusMenu = NSMenu(title: "MLXLocalSkydive")

    var window: NSWindow { isOrbMode ? orbWindow : workspaceWindow }

    private var isHalted = false
    private var isPaused = false
    private var isMicMuted = false
    private var isInterpreting = false
    private var interpretLang = "en"
    private var aecEnabled = false
    private var activeBusCount = 0
    private var queuedBusCount = 0
    private var isOrbMode: Bool = UserDefaults.standard.string(forKey: "skydive.hudMode") == "orb"
    private var autoExpandedForConfirm = false
    private var workspaceLoaded = false
    private var workspaceLoading = false
    private var latestStatusText = "MLXLocalSkydive · Starting…"
    private var targetAudioLevel: CGFloat = 0.08
    private var lastJSAudioPush: CFTimeInterval = 0
    private var animTimer: Timer?
    private let workspaceURL = URL(string: "http://127.0.0.1:8798/?native=1")!

    var onKillOrReset: ((Bool) -> Void)?
    var onToggleMic: (() -> Void)?
    var onToggleInterpreter: ((Bool, String) -> Void)?
    var onSubmitText: ((String) -> Void)?
    var onStopOrResume: ((Bool) -> Void)?
    var onCancelBusTasks: (() -> Void)?
    var onConfirmDecision: ((String, Bool) -> Void)?
    var onQuit: (() -> Void)?

    override init() {
        let sf = NSScreen.main?.visibleFrame ?? NSRect(x: 0, y: 0, width: 1512, height: 940)

        // 1. Floating stealth Liquid Glass Orb window (non-activating)
        let orbSize = NSSize(width: OrbView.windowWidth, height: OrbView.windowHeight)
        let orbOrigin = NSPoint(x: sf.maxX - orbSize.width + 78.0, y: sf.minY + 18.0)
        orbWindow = HUDPanel(
            contentRect: NSRect(origin: orbOrigin, size: orbSize),
            styleMask: [.nonactivatingPanel, .borderless],
            backing: .buffered,
            defer: false
        )
        orbView = OrbView(frame: NSRect(origin: .zero, size: orbSize))

        // 2. Full 3-pane Dark Liquid Glass Workspace window (WKWebView over NSVisualEffectView)
        let wsSize = NSSize(width: min(1260, sf.width - 60), height: min(780, sf.height - 60))
        let wsOrigin = NSPoint(x: sf.midX - wsSize.width / 2.0, y: sf.midY - wsSize.height / 2.0)
        workspaceWindow = WorkspacePanel(
            contentRect: NSRect(origin: wsOrigin, size: wsSize),
            styleMask: [.titled, .closable, .miniaturizable, .resizable, .fullSizeContentView],
            backing: .buffered,
            defer: false
        )

        let cfg = WKWebViewConfiguration()
        cfg.defaultWebpagePreferences.allowsContentJavaScript = true
        let contentController = WKUserContentController()
        cfg.userContentController = contentController
        webView = WKWebView(frame: NSRect(origin: .zero, size: wsSize), configuration: cfg)
        statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.squareLength)

        super.init()

        // Configure Orb panel
        orbWindow.appearance = NSAppearance(named: .darkAqua)
        orbWindow.isOpaque = false
        orbWindow.backgroundColor = .clear
        orbWindow.level = .floating
        orbWindow.hasShadow = false
        orbWindow.sharingType = .none
        orbWindow.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary]
        orbWindow.contentView = orbView

        // Configure Workspace panel
        workspaceWindow.appearance = NSAppearance(named: .darkAqua)
        workspaceWindow.isOpaque = false
        workspaceWindow.backgroundColor = .clear
        workspaceWindow.titlebarAppearsTransparent = true
        workspaceWindow.titleVisibility = .hidden
        workspaceWindow.isMovableByWindowBackground = true
        workspaceWindow.minSize = NSSize(width: 960, height: 600)
        workspaceWindow.sharingType = .none
        workspaceWindow.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary]
        workspaceWindow.delegate = self

        visualEffect.frame = NSRect(origin: .zero, size: wsSize)
        visualEffect.autoresizingMask = [.width, .height]
        visualEffect.material = .underWindowBackground
        visualEffect.blendingMode = .behindWindow
        visualEffect.state = .active

        contentController.add(self, name: "skydive")
        webView.navigationDelegate = self
        webView.autoresizingMask = [.width, .height]
        webView.setValue(false, forKey: "drawsBackground")
        webView.loadHTMLString(Self.splashHTML, baseURL: nil)

        visualEffect.addSubview(webView)
        workspaceWindow.contentView = visualEffect

        configureOrbCallbacks()
        setupStatusItem()
        startAnimationLoop()
    }

    private func setupStatusItem() {
        statusMenu.delegate = self
        statusItem.menu = statusMenu
        if let btn = statusItem.button {
            btn.toolTip = "MLXLocalSkydive v4.1"
        }
        updateStatusIcon()
    }

    private func updateStatusIcon() {
        guard let btn = statusItem.button else { return }
        let symbolName: String
        if isHalted {
            symbolName = "exclamationmark.triangle.fill"
        } else if isInterpreting {
            symbolName = "globe"
        } else if isMicMuted {
            symbolName = "mic.slash.circle"
        } else {
            symbolName = "waveform.circle.fill"
        }
        let img = NSImage(systemSymbolName: symbolName, accessibilityDescription: "MLXLocalSkydive")
        img?.isTemplate = true
        btn.image = img
        btn.toolTip = latestStatusText
    }

    func menuNeedsUpdate(_ menu: NSMenu) {
        if menu === statusMenu {
            populateMenu(menu, includeToggleToOrb: !isOrbMode)
        }
    }

    func showInitialWindow() {
        setOrbMode(isOrbMode, persist: false)
    }

    func openWorkspaceFromDock() {
        autoExpandedForConfirm = false
        setOrbMode(false, persist: true)
    }

    private func configureOrbCallbacks() {
        orbView.toolTip = "Click: Mute · Double-click: Open Workspace (⌥O) · Right-click: Menu"
        orbView.onPrimaryTap = { [weak self] in
            guard let self = self else { return }
            if self.isHalted {
                self.onKillOrReset?(true)
            } else if self.isPaused {
                self.onStopOrResume?(true)
            } else {
                self.onToggleMic?()
            }
        }
        orbView.onExpandHUD = { [weak self] in
            self?.setOrbMode(false, persist: true)
        }
        orbView.onToggleInterpret = { [weak self] in
            guard let self = self else { return }
            self.onToggleInterpreter?(self.isInterpreting, self.interpretLang)
        }
        orbView.onStopOrReset = { [weak self] in
            guard let self = self else { return }
            if self.isHalted {
                self.onKillOrReset?(true)
            } else {
                self.onStopOrResume?(self.isPaused)
            }
        }
        orbView.menuProvider = { [weak self] in
            guard let self = self else { return NSMenu() }
            return self.buildOrbMenu()
        }
    }

    private func buildOrbMenu() -> NSMenu {
        let menu = NSMenu(title: "MLXLocalSkydive")
        populateMenu(menu, includeToggleToOrb: false)
        return menu
    }

    private func populateMenu(_ menu: NSMenu, includeToggleToOrb: Bool) {
        menu.removeAllItems()
        let statusEntry = NSMenuItem(title: latestStatusText, action: nil, keyEquivalent: "")
        statusEntry.isEnabled = false
        menu.addItem(statusEntry)
        menu.addItem(.separator())

        if includeToggleToOrb {
            let orbItem = NSMenuItem(title: "Float Orb (⌥O)", action: #selector(floatOrbClicked), keyEquivalent: "")
            orbItem.target = self
            menu.addItem(orbItem)
        } else {
            let expandItem = NSMenuItem(title: "Open Workspace (⌥O)", action: #selector(expandHUDClicked), keyEquivalent: "")
            expandItem.target = self
            menu.addItem(expandItem)
        }

        let micItem = NSMenuItem(title: isMicMuted ? "Unmute Mic (⌥Space)" : "Mute Mic (⌥Space)", action: #selector(micClicked), keyEquivalent: "")
        micItem.target = self
        menu.addItem(micItem)

        let interpItem = NSMenuItem(title: isInterpreting ? "Stop Live Interpret (⌥T)" : "Start Live Interpret (→ EN · ⌥T)", action: #selector(interpretClicked), keyEquivalent: "")
        interpItem.target = self
        menu.addItem(interpItem)

        let stopItem = NSMenuItem(title: isPaused ? "Resume Automation" : "Stop / Cancel", action: #selector(stopOrResumeClicked), keyEquivalent: "")
        stopItem.target = self
        menu.addItem(stopItem)

        if activeBusCount > 0 || queuedBusCount > 0 {
            let busItem = NSMenuItem(
                title: "Stop All Background Tasks (\(activeBusCount)/\(queuedBusCount))",
                action: #selector(cancelBusTasksClicked),
                keyEquivalent: ""
            )
            busItem.target = self
            menu.addItem(busItem)
        }

        let killItem = NSMenuItem(title: isHalted ? "Reset Kill-Switch" : "Emergency Kill-Switch (Esc)", action: #selector(killClicked), keyEquivalent: "")
        killItem.target = self
        menu.addItem(killItem)

        menu.addItem(.separator())
        let quitItem = NSMenuItem(title: "Quit MLXLocalSkydive", action: #selector(quitClicked), keyEquivalent: "")
        quitItem.target = self
        menu.addItem(quitItem)
    }

    func toggleOrbMode() {
        autoExpandedForConfirm = false
        setOrbMode(!isOrbMode, persist: true)
    }

    func setOrbMode(_ orb: Bool, persist: Bool = true) {
        isOrbMode = orb
        if orb {
            workspaceWindow.orderOut(nil)
            // Switch to .accessory in Orb mode so floating companion never steals frontmostApplication.
            NSApp.setActivationPolicy(.accessory)
            orbWindow.orderFrontRegardless()
            orbView.needsDisplay = true
        } else {
            orbWindow.orderOut(nil)
            // Switch to .regular while Workspace is open so Dock icon & Cmd+Tab are visible.
            NSApp.setActivationPolicy(.regular)
            workspaceWindow.makeKeyAndOrderFront(nil)
            NSApp.activate(ignoringOtherApps: true)
            ensureWorkspaceLoaded()
        }
        updateStatusIcon()
        if persist {
            UserDefaults.standard.set(orb ? "orb" : "workspace", forKey: "skydive.hudMode")
        }
    }

    private func ensureWorkspaceLoaded() {
        if workspaceLoaded || workspaceLoading { return }
        workspaceLoading = true
        let req = URLRequest(url: workspaceURL, cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: 10)
        webView.load(req)
    }

    func windowShouldClose(_ sender: NSWindow) -> Bool {
        if sender === workspaceWindow {
            autoExpandedForConfirm = false
            setOrbMode(true, persist: true)
            return false
        }
        return true
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        if webView.url?.host == "127.0.0.1" {
            workspaceLoaded = true
            workspaceLoading = false
            pushAudioToWeb(force: true)
        }
    }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        workspaceLoading = false
    }

    func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) {
        workspaceLoading = false
    }

    func userContentController(_ userContentController: WKUserContentController, didReceive message: WKScriptMessage) {
        guard message.name == "skydive",
              let body = message.body as? [String: Any],
              let action = body["action"] as? String else { return }
        DispatchQueue.main.async { [weak self] in
            guard let self = self else { return }
            switch action {
            case "toggleMic": self.onToggleMic?()
            case "toggleInterpret":
                let cur = body["current"] as? Bool ?? self.isInterpreting
                let lang = body["lang"] as? String ?? self.interpretLang
                self.interpretLang = lang
                self.onToggleInterpreter?(cur, lang)
            case "minimizeToOrb":
                self.autoExpandedForConfirm = false
                self.setOrbMode(true, persist: true)
            case "killOrReset":
                let halted = body["halted"] as? Bool ?? self.isHalted
                self.onKillOrReset?(halted)
            case "stopOrResume":
                let paused = body["paused"] as? Bool ?? self.isPaused
                self.onStopOrResume?(paused)
            case "cancelBusTasks":
                self.onCancelBusTasks?()
            case "quit":
                self.onQuit?()
            default: break
            }
        }
    }

    func setMicMuted(_ muted: Bool) {
        isMicMuted = muted
        orbView.isMicMuted = muted
        if !isHalted && !isPaused && orbView.visualState != .speaking && orbView.visualState != .executing {
            orbView.visualState = muted ? .muted : .listening
        }
        updateStatusIcon()
        pushAudioToWeb(force: true)
    }

    func setLocalCaption(_ text: String) {
        if !text.isEmpty { orbView.captionText = text }
    }

    func setMicLevel(_ level: CGFloat) {
        targetAudioLevel = level
        pushAudioToWeb(force: false)
    }

    func setAECEnabled(_ enabled: Bool) {
        aecEnabled = enabled
    }

    private func pushAudioToWeb(force: Bool) {
        guard workspaceLoaded, !isOrbMode, workspaceWindow.isVisible else { return }
        let now = CACurrentMediaTime()
        if !force && (now - lastJSAudioPush) < 0.066 { return } // ~15Hz
        lastJSAudioPush = now
        let lvl = Double(isMicMuted ? 0.0 : targetAudioLevel)
        let js = String(format: "window.__skydiveNative&&window.__skydiveNative.setAudio({level:%.3f,muted:%@})", lvl, isMicMuted ? "true" : "false")
        webView.evaluateJavaScript(js, completionHandler: nil)
    }

    private func startAnimationLoop() {
        animTimer = Timer.scheduledTimer(withTimeInterval: 0.05, repeats: true) { [weak self] _ in
            guard let self = self else { return }
            let lvl: CGFloat = self.isHalted ? 0.03 : (self.isMicMuted ? 0.04 : self.targetAudioLevel)
            if self.isOrbMode {
                self.orbView.tick(targetLevel: lvl)
            }
        }
    }

    func applyDisconnected() {
        latestStatusText = "MLXLocalSkydive · Starting bridge…"
        orbView.visualState = .booting
        orbView.captionText = "Starting bridge…"
        orbView.toolTip = latestStatusText
    }

    func applyState(_ s: SkydiveState) {
        if !workspaceLoaded && !workspaceLoading && !isOrbMode {
            ensureWorkspaceLoaded()
        }

        isHalted = s.kill_switch.tripped || s.state == "halted"
        isPaused = s.takeover.paused
        isInterpreting = s.interpreter?.enabled ?? false
        interpretLang = s.interpreter?.target_language ?? "en"
        activeBusCount = s.agent_bus?.active ?? 0
        queuedBusCount = s.agent_bus?.queued ?? 0

        orbView.isInterpreting = isInterpreting
        let msPart = s.decision_ms > 0 ? String(format: " (%.0f ms)", s.decision_ms) : ""

        if isHalted {
            orbView.visualState = .halted
            orbView.captionText = "Kill-Switch Active"
            latestStatusText = "MLXLocalSkydive · Halted"
        } else if isPaused {
            orbView.visualState = .paused
            orbView.captionText = "Paused"
            latestStatusText = "MLXLocalSkydive · Paused"
        } else if let q = s.agent_bus?.pending_question, !q.text.isEmpty {
            orbView.visualState = .asking
            orbView.captionText = q.text
            latestStatusText = "MLXLocalSkydive · Question waiting"
        } else if isInterpreting {
            orbView.visualState = (s.duplex_mode == "SPEAK") ? .speaking : .interpreting
            orbView.captionText = (s.last_ai_text?.isEmpty == false) ? (s.last_ai_text ?? "") : "Live Interpret → \(interpretLang.uppercased())"
            latestStatusText = "MLXLocalSkydive · Live Interpret → \(interpretLang.uppercased())\(msPart)"
        } else if s.duplex_mode == "SPEAK" {
            orbView.visualState = .speaking
            orbView.captionText = s.last_ai_text ?? "Speaking…"
            latestStatusText = "MLXLocalSkydive · Speaking\(msPart)"
        } else if s.state == "executing" || activeBusCount > 0 {
            orbView.visualState = .executing
            orbView.captionText = activeBusCount > 0 ? "\(activeBusCount) background task\(activeBusCount == 1 ? "" : "s")" : "Working…"
            latestStatusText = "MLXLocalSkydive · Working…"
        } else if isMicMuted {
            orbView.visualState = .muted
            orbView.captionText = "Mic Muted"
            latestStatusText = "MLXLocalSkydive · Mic Muted"
        } else if s.idle_sleeping == true {
            orbView.visualState = .standby
            orbView.captionText = "Standby"
            latestStatusText = "MLXLocalSkydive · Standby"
        } else if !s.omni.ready || s.omni.loading {
            orbView.visualState = .booting
            orbView.captionText = "Loading MiniCPM-o…"
            latestStatusText = "MLXLocalSkydive · Loading core…"
        } else {
            orbView.visualState = .listening
            orbView.captionText = ""
            latestStatusText = "MLXLocalSkydive · Listening\(msPart)"
        }
        orbView.toolTip = "\(latestStatusText) — Click: Mute · Double-click: Workspace (⌥O)"
        updateStatusIcon()

        // Safety Auto-Expand when Tier 3 confirmation arrives in Orb Mode
        if s.pending_confirmation != nil {
            if isOrbMode {
                autoExpandedForConfirm = true
                setOrbMode(false, persist: false)
            }
        } else if autoExpandedForConfirm {
            autoExpandedForConfirm = false
            setOrbMode(true, persist: false)
        }
    }

    @objc private func expandHUDClicked() { autoExpandedForConfirm = false; setOrbMode(false, persist: true) }
    @objc private func floatOrbClicked() { autoExpandedForConfirm = false; setOrbMode(true, persist: true) }
    @objc private func killClicked() { onKillOrReset?(isHalted) }
    @objc private func micClicked() { onToggleMic?() }
    @objc private func interpretClicked() { onToggleInterpreter?(isInterpreting, interpretLang) }
    @objc private func stopOrResumeClicked() { onStopOrResume?(isPaused) }
    @objc private func cancelBusTasksClicked() { onCancelBusTasks?() }
    @objc private func quitClicked() { onQuit?() }

    private static let splashHTML = """
    <!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><style>
    body{margin:0;height:100vh;display:grid;place-items:center;background:transparent;
    font-family:-apple-system,BlinkMacSystemFont,sans-serif;color:#e6f0ff;
    -webkit-user-select:none;overflow:hidden;}
    .box{text-align:center;padding:34px 40px;border-radius:20px;
    background:rgba(12,20,38,0.68);border:1px solid rgba(125,211,252,0.18);
    box-shadow:0 20px 60px rgba(0,0,0,0.45);}
    .orb{width:46px;height:46px;margin:0 auto 14px;border-radius:50%;
    background:radial-gradient(circle at 32% 28%,rgba(255,255,255,.55),#22d3ee 42%,#3b82f6 95%);
    box-shadow:0 0 28px rgba(34,211,238,.45);animation:p 1.8s ease-in-out infinite;}
    @keyframes p{50%{transform:scale(1.06);opacity:.82;}}
    h1{margin:0 0 6px;font-size:17px;font-weight:650;letter-spacing:-0.02em;}
    p{margin:0;font-size:12.5px;color:#95a6c2;}
    </style></head><body><div class="box"><div class="orb"></div>
    <h1>MLXLocalSkydive 4.1</h1><p>Connecting to local MiniCPM-o 5.5 core…</p></div></body></html>
    """
}
