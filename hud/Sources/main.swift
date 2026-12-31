import AppKit
import Foundation

final class AppDelegate: NSObject, NSApplicationDelegate {
    private let client = BackendClient(port: 8798)
    private let audio = DuplexAudioEngine()
    private let sysAudio = SystemAudioCapture()
    private var hud: HUDController!
    private var overlay: OverlayController!
    private var comet: SessionCometController!
    private var pollTimer: Timer?
    private var globalKeyMonitor: Any?
    private var globalMouseMonitor: Any?
    private var localKeyMonitor: Any?
    private var lastState: SkydiveState?

    private let syntheticTag: Int64 = 0x534B59  // matches ptc_executor.py & AXClipboardHelper.swift

    func applicationDidFinishLaunching(_ notification: Notification) {
        NSApp.appearance = NSAppearance(named: .darkAqua)
        installEditMenu()
        overlay = OverlayController()
        comet = SessionCometController()
        hud = HUDController()

        audio.onLevel = { [weak self] level in
            self?.hud.setMicLevel(level)
        }
        audio.onStatus = { [weak self] msg in
            self?.hud.setLocalCaption(msg)
        }
        audio.onMuteChanged = { [weak self] muted in
            self?.hud.setMicMuted(muted)
        }
        audio.onAECChanged = { [weak self] enabled in
            self?.hud.setAECEnabled(enabled)
        }
        audio.onSpeechActivity = { [weak self] speaking, bargeIn in
            guard let self = self else { return }
            self.client.sendWSJSON([
                "type": "speech_activity",
                "speaking": speaking,
                "barge_in": bargeIn,
            ])
        }
        audio.systemAudioRMSProvider = { [weak sysAudio] in
            sysAudio?.latestRMS ?? 0.0
        }
        sysAudio.onCaptureStateChanged = { [weak self] running, err in
            self?.client.sendWSJSON([
                "type": "sys_audio_status",
                "running": running,
                "error": err,
            ])
        }
        sysAudio.onHeartbeat = { [weak self] cb, frames, rms in
            self?.client.sendWSJSON([
                "type": "sys_audio_heartbeat",
                "audio_callbacks": cb,
                "frames_captured": frames,
                "sys_rms": Double(rms),
            ])
        }
        sysAudio.onSystemAudioChunk = { [weak self] b64, rms in
            guard let self = self else { return }
            self.client.sendWSJSON([
                "type": "system_audio_chunk",
                "pcm_f32_b64": b64,
                "rms": Double(rms),
            ])
        }
        sysAudio.onSystemAudioLiveFrame = { [weak self] b64, rms in
            guard let self = self else { return }
            guard self.lastState?.interpreter?.enabled == true,
                  self.lastState?.omni.ready == true,
                  self.lastState?.kill_switch.tripped != true,
                  self.lastState?.takeover.paused != true else { return }
            var payload: [String: Any] = [
                "type": "sys_audio_live_frame",
                "pcm_f32_b64": b64,
                "rms": Double(rms),
            ]
            if let jpg = self.sysAudio.latestFrameB64, !jpg.isEmpty {
                payload["jpeg_b64"] = jpg
            }
            self.client.sendWSJSON(payload)
        }
        audio.onAudioFrame = { [weak self] b64 in
            guard let self = self else { return }
            guard self.lastState?.omni.ready == true,
                  self.lastState?.kill_switch.tripped != true,
                  self.lastState?.takeover.paused != true else { return }
            var payload: [String: Any] = ["type": "audio_frame", "pcm_f32_b64": b64]
            if let jpg = self.sysAudio.latestFrameB64, !jpg.isEmpty {
                payload["jpeg_b64"] = jpg
            }
            self.client.sendWSJSON(payload)
        }

        client.onWSMessage = { [weak self] msg in
            guard let self = self else { return }
            let type = msg["type"] as? String ?? ""
            if type == "hello" {
                let interpOn = msg["interpreter_mode"] as? Bool ?? false
                self.sysAudio.setLiveStreamEnabled(interpOn)
                self.audio.setInterpreterMode(interpOn)
                self.client.sendWSJSON([
                    "type": "sys_audio_status",
                    "running": self.sysAudio.isRunning,
                    "error": self.sysAudio.lastError,
                ])
            } else if type == "interpreter_mode" {
                let interpOn = msg["enabled"] as? Bool ?? false
                self.sysAudio.setLiveStreamEnabled(interpOn)
                self.audio.setInterpreterMode(interpOn)
                self.audio.clearPlaybackQueue()
            } else if type == "audio_delta", let ab = msg["audio_f32_b64"] as? String, !ab.isEmpty {
                let serverGen = msg["generation"] as? Int ?? 0
                self.audio.playStreamingChunk(float32Base64: ab, serverGeneration: serverGen)
            } else if type == "duplex_state" {
                let mode = msg["mode"] as? String ?? "LISTEN"
                let bargeIn = msg["barge_in"] as? Bool ?? false
                if mode == "LISTEN" && bargeIn {
                    self.audio.interruptPlayback()
                }
            } else if type == "comet_action" {
                let kind = msg["kind"] as? String ?? "move"
                let x = msg["x"] as? Double ?? 0
                let y = msg["y"] as? Double ?? 0
                let label = msg["label"] as? String ?? ""
                let accent = msg["accent"] as? String ?? "cyan"
                self.comet.pushAction(kind: kind, x: x, y: y, label: label, accent: accent)
            } else if type == "idle_sleep" {
                self.audio.interruptPlayback()
            } else if type == "mic_control", let muted = msg["muted"] as? Bool {
                self.audio.setMuted(muted)
            }
        }

        hud.onKillOrReset = { [weak self] currentlyHalted in
            guard let self = self else { return }
            self.audio.interruptPlayback()
            if currentlyHalted {
                self.client.postJSON(path: "api/reset", payload: [:])
            } else {
                self.client.postJSON(path: "api/kill", payload: ["reason": "HUD Safety Kill Button"])
            }
        }
        hud.onToggleMic = { [weak self] in
            self?.audio.toggleMute()
        }
        hud.onToggleInterpreter = { [weak self] currentlyInterpreting, lang in
            let next = !currentlyInterpreting
            self?.sysAudio.setLiveStreamEnabled(next)
            self?.audio.setInterpreterMode(next)
            self?.audio.clearPlaybackQueue()
            self?.client.postJSON(path: "api/interpreter", payload: ["enabled": next, "target_language": lang])
        }
        hud.onSubmitText = { [weak self] text in
            self?.client.postJSON(path: "api/task", payload: ["goal": text])
        }
        hud.onStopOrResume = { [weak self] currentlyPaused in
            guard let self = self else { return }
            self.audio.interruptPlayback()
            if currentlyPaused {
                self.client.postJSON(path: "api/resume", payload: [:])
            } else {
                self.client.postJSON(path: "api/cancel", payload: ["reason": "HUD Stop button"])
            }
        }
        hud.onCancelBusTasks = { [weak self] in
            self?.client.postJSON(path: "api/bus/delegate", payload: ["action": "cancel"])
        }
        hud.onConfirmDecision = { [weak self] cid, approve in
            self?.client.postJSON(path: "api/confirm", payload: ["confirm_id": cid, "approve": approve])
        }
        hud.onQuit = { [weak self] in
            self?.audio.stop()
            self?.sysAudio.stop()
            self?.comet.shutdown()
            self?.client.terminateOwnedBridge()
            NSApp.terminate(nil)
        }

        let projectRoot = Bundle.main.bundleURL.deletingLastPathComponent()
        client.ensureBridgeRunning(projectRoot: projectRoot)

        installHotkeysAndTakeoverGuard()
        hud.showInitialWindow()
        audio.start()
        sysAudio.start()
        hud.setAECEnabled(audio.aecEnabled)

        pollTimer = Timer.scheduledTimer(withTimeInterval: 0.35, repeats: true) { [weak self] _ in
            guard let self = self else { return }
            self.client.fetchState { st in
                self.lastState = st
                if let st = st {
                    self.hud.applyState(st)
                    self.client.connectDuplexWS()
                } else {
                    self.hud.applyDisconnected()
                }
            }
        }
    }

    private func installEditMenu() {
        let mainMenu = NSMenu()
        let appItem = NSMenuItem()
        mainMenu.addItem(appItem)
        let appMenu = NSMenu()
        appMenu.addItem(withTitle: "Quit MLXLocalSkydive", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        appItem.submenu = appMenu

        let editItem = NSMenuItem()
        mainMenu.addItem(editItem)
        let editMenu = NSMenu(title: "Edit")
        editMenu.addItem(withTitle: "Undo", action: Selector(("undo:")), keyEquivalent: "z")
        editMenu.addItem(withTitle: "Redo", action: Selector(("redo:")), keyEquivalent: "Z")
        editMenu.addItem(.separator())
        editMenu.addItem(withTitle: "Cut", action: #selector(NSText.cut(_:)), keyEquivalent: "x")
        editMenu.addItem(withTitle: "Copy", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        editMenu.addItem(withTitle: "Paste", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        editMenu.addItem(withTitle: "Select All", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")
        editItem.submenu = editMenu
        NSApp.mainMenu = mainMenu
    }

    private func handleHotkeyEvent(_ event: NSEvent) -> Bool {
        let isEsc = event.keyCode == 53
        let mods = event.modifierFlags.intersection(.deviceIndependentFlagsMask)
        let isCmdShiftDot = event.keyCode == 47 && mods.contains(.command) && mods.contains(.shift)
        let isOptSpace = event.keyCode == 49 && mods.contains(.option) && !mods.contains(.command)
        let isOptO = event.keyCode == 31 && mods.contains(.option) && !mods.contains(.command)
        let isOptT = event.keyCode == 17 && mods.contains(.option) && !mods.contains(.command)

        if isEsc || isCmdShiftDot {
            let reason = isEsc ? "Global Escape key kill-switch" : "Cmd+Shift+. kill-switch"
            audio.interruptPlayback()
            client.postJSON(path: "api/kill", payload: ["reason": reason])
            return true
        }
        if isOptSpace {
            DispatchQueue.main.async { [weak self] in
                self?.audio.toggleMute()
            }
            return true
        }
        if isOptO {
            DispatchQueue.main.async { [weak self] in
                self?.hud.toggleOrbMode()
            }
            return true
        }
        if isOptT {
            DispatchQueue.main.async { [weak self] in
                guard let self = self else { return }
                let next = !(self.lastState?.interpreter?.enabled ?? false)
                let lang = self.lastState?.interpreter?.target_language ?? "en"
                self.sysAudio.setLiveStreamEnabled(next)
                self.audio.setInterpreterMode(next)
                self.audio.clearPlaybackQueue()
                self.client.postJSON(path: "api/interpreter", payload: ["enabled": next, "target_language": lang])
            }
            return true
        }
        return false
    }

    private func installHotkeysAndTakeoverGuard() {
        localKeyMonitor = NSEvent.addLocalMonitorForEvents(matching: .keyDown) { [weak self] event in
            if self?.handleHotkeyEvent(event) == true { return nil }
            return event
        }
        globalKeyMonitor = NSEvent.addGlobalMonitorForEvents(matching: .keyDown) { [weak self] event in
            guard let self = self else { return }
            if self.handleHotkeyEvent(event) { return }
            // Hardware takeover: physical non-hotkey keyDown while executing pauses automation immediately.
            guard self.lastState?.state == "executing" else { return }
            let userData = event.cgEvent?.getIntegerValueField(.eventSourceUserData) ?? 0
            if userData == self.syntheticTag { return }
            self.audio.interruptPlayback()
            self.client.sendWSJSON(["type": "user_takeover"])
        }
        // Hardware takeover: left or right physical click while executing pauses automation immediately.
        globalMouseMonitor = NSEvent.addGlobalMonitorForEvents(matching: [.leftMouseDown, .rightMouseDown]) { [weak self] event in
            guard let self = self else { return }
            guard self.lastState?.state == "executing" else { return }
            let userData = event.cgEvent?.getIntegerValueField(.eventSourceUserData) ?? 0
            if userData == self.syntheticTag { return }
            self.audio.interruptPlayback()
            self.client.sendWSJSON(["type": "user_takeover"])
        }
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        hud?.openWorkspaceFromDock()
        return true
    }

    func applicationWillTerminate(_ notification: Notification) {
        pollTimer?.invalidate()
        audio.stop()
        sysAudio.stop()
        comet?.shutdown()
        overlay?.shutdown()
        if let g = globalKeyMonitor { NSEvent.removeMonitor(g) }
        if let m = globalMouseMonitor { NSEvent.removeMonitor(m) }
        if let l = localKeyMonitor { NSEvent.removeMonitor(l) }
        client.terminateOwnedBridge()
    }
}

let app = NSApplication.shared
let delegate = AppDelegate()
// .accessory keeps floating HUD non-activating so it NEVER steals frontmostApplication from Chrome/WeChat/etc.
app.setActivationPolicy(.accessory)
app.delegate = delegate
app.run()
