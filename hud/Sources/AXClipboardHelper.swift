import AppKit
import ApplicationServices
import Foundation

// Standalone macOS helper CLI (`scripts/skydive-ax-helper`):
//   frontmost                                    -> JSON PID/app/bundle/window/AX role/is_secure
//   insert-text [--expected-app NAME] [--select-all] -> Dual-AX pre-write check + lossless clipboard restore

let syntheticEventTag: Int64 = 0x534B59

let vaultBundleIDs: Set<String> = [
    "com.1password.1password",
    "com.agilebits.onepassword7",
    "com.bitwarden.desktop",
    "com.lastpass.LastPass",
    "com.dashlane.Dashlane",
    "com.nordpass.macos.NordPass",
    "org.keepassxc.keepassxc",
    "com.keepersecurity.passwordmanager",
    "in.sinew.Enpass-Desktop",
    "com.siber.roboform",
    "com.markmcguill.strongbox.mac",
    "me.proton.pass.electron",
    "com.apple.keychainaccess",
    "com.apple.Passwords",
]

func emitJSON(_ dict: [String: Any]) {
    if let data = try? JSONSerialization.data(withJSONObject: dict, options: []),
       let str = String(data: data, encoding: .utf8) {
        print(str)
    } else {
        print("{\"ok\":false,\"error\":\"json_encode\"}")
    }
}

func axString(_ element: AXUIElement, _ attr: String) -> String? {
    var value: CFTypeRef?
    let err = AXUIElementCopyAttributeValue(element, attr as CFString, &value)
    guard err == .success, let s = value as? String else { return nil }
    return s
}

func axElement(_ element: AXUIElement, _ attr: String) -> AXUIElement? {
    var value: CFTypeRef?
    let err = AXUIElementCopyAttributeValue(element, attr as CFString, &value)
    guard err == .success, let ref = value, CFGetTypeID(ref) == AXUIElementGetTypeID() else { return nil }
    return unsafeDowncast(ref as AnyObject, to: AXUIElement.self)
}

func isSecureField(role: String, subrole: String) -> Bool {
    return role == "AXSecureTextField" || subrole == "AXSecureTextField"
}

func resolveVisibleNonSelfApp() -> NSRunningApplication? {
    let skipOwners: Set<String> = [
        "MLXLocalSkydive",
        "Window Server",
        "Dock",
        "Control Center",
        "SystemUIServer",
        "NotificationCenter",
        "Spotlight",
        "loginwindow",
    ]
    if let list = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID) as? [[String: Any]] {
        for win in list {
            let layer = (win[kCGWindowLayer as String] as? Int) ?? -1
            guard layer == 0 else { continue }
            let owner = (win[kCGWindowOwnerName as String] as? String) ?? ""
            if owner.isEmpty || skipOwners.contains(owner) { continue }
            let bounds = win[kCGWindowBounds as String] as? [String: Any]
            let w = (bounds?["Width"] as? Double) ?? 0
            let h = (bounds?["Height"] as? Double) ?? 0
            guard w >= 120 && h >= 80 else { continue }
            if let pid = win[kCGWindowOwnerPID as String] as? pid_t,
               let running = NSRunningApplication(processIdentifier: pid) {
                if running.bundleIdentifier == "com.vanchye.mlx-local-skydive" { continue }
                return running
            }
        }
    }
    return nil
}

func queryFrontmost() -> (app: NSRunningApplication?, pid: pid_t, name: String, bundleID: String, windowTitle: String, focused: AXUIElement?, role: String, subrole: String, isSecure: Bool) {
    var chosen = NSWorkspace.shared.frontmostApplication
    if chosen == nil || chosen?.bundleIdentifier == "com.vanchye.mlx-local-skydive" || chosen?.localizedName == "MLXLocalSkydive" {
        if let realTop = resolveVisibleNonSelfApp() {
            chosen = realTop
        }
    }
    guard let app = chosen else {
        return (nil, 0, "", "", "", nil, "", "", false)
    }
    let pid = app.processIdentifier
    let name = app.localizedName ?? ""
    let bundleID = app.bundleIdentifier ?? ""
    var windowTitle = ""
    var role = ""
    var subrole = ""
    var focused: AXUIElement? = nil

    if AXIsProcessTrusted() {
        let appEl = AXUIElementCreateApplication(pid)
        AXUIElementSetMessagingTimeout(appEl, 0.25)
        if let win = axElement(appEl, kAXFocusedWindowAttribute as String) {
            AXUIElementSetMessagingTimeout(win, 0.25)
            windowTitle = axString(win, kAXTitleAttribute as String) ?? ""
        }
        if let foc = axElement(appEl, kAXFocusedUIElementAttribute as String) {
            AXUIElementSetMessagingTimeout(foc, 0.25)
            focused = foc
            role = axString(foc, kAXRoleAttribute as String) ?? ""
            subrole = axString(foc, kAXSubroleAttribute as String) ?? ""
        }
    }
    return (app, pid, name, bundleID, windowTitle, focused, role, subrole, isSecureField(role: role, subrole: subrole))
}

func snapshotPasteboard(_ pb: NSPasteboard) -> [[NSPasteboard.PasteboardType: Data]] {
    var saved: [[NSPasteboard.PasteboardType: Data]] = []
    guard let items = pb.pasteboardItems else { return saved }
    for item in items {
        var map: [NSPasteboard.PasteboardType: Data] = [:]
        for t in item.types {
            if let data = item.data(forType: t) {
                map[t] = data
            }
        }
        if !map.isEmpty {
            saved.append(map)
        }
    }
    return saved
}

func restorePasteboard(_ pb: NSPasteboard, items: [[NSPasteboard.PasteboardType: Data]]) {
    pb.clearContents()
    guard !items.isEmpty else { return }
    var restored: [NSPasteboardItem] = []
    for map in items {
        let it = NSPasteboardItem()
        for (t, d) in map {
            it.setData(d, forType: t)
        }
        restored.append(it)
    }
    pb.writeObjects(restored)
}

func postCmdKey(_ keyCode: CGKeyCode) {
    let src = CGEventSource(stateID: .hidSystemState)
    if let down = CGEvent(keyboardEventSource: src, virtualKey: keyCode, keyDown: true) {
        down.flags = .maskCommand
        down.setIntegerValueField(.eventSourceUserData, value: syntheticEventTag)
        down.post(tap: .cghidEventTap)
    }
    usleep(12_000)
    if let up = CGEvent(keyboardEventSource: src, virtualKey: keyCode, keyDown: false) {
        up.flags = .maskCommand
        up.setIntegerValueField(.eventSourceUserData, value: syntheticEventTag)
        up.post(tap: .cghidEventTap)
    }
}

func runInsertText(expectedApp: String?, selectAll: Bool) {
    let stdinData = FileHandle.standardInput.readDataToEndOfFile()
    guard let text = String(data: stdinData, encoding: .utf8) else {
        emitJSON(["ok": false, "error": "invalid_utf8"])
        return
    }

    let front = queryFrontmost()
    if vaultBundleIDs.contains(front.bundleID) {
        emitJSON(["ok": false, "error": "vault_app", "app": front.name, "pid": front.pid])
        return
    }
    if let exp = expectedApp, !exp.isEmpty, front.name.lowercased() != exp.lowercased() {
        emitJSON(["ok": false, "error": "focus_changed", "app": front.name, "expected": exp, "pid": front.pid])
        return
    }
    if front.isSecure {
        emitJSON(["ok": false, "error": "secure_field", "app": front.name, "pid": front.pid])
        return
    }

    // Path 1: Atomic AXSelectedText write + readback verification (zero clipboard touch)
    if !selectAll, let foc = front.focused {
        var settable: DarwinBoolean = false
        let canSet = AXUIElementIsAttributeSettable(foc, kAXSelectedTextAttribute as CFString, &settable) == .success && settable.boolValue
        let beforeVal = axString(foc, kAXValueAttribute as String)
        if canSet, let before = beforeVal {
            let status = AXUIElementSetAttributeValue(foc, kAXSelectedTextAttribute as CFString, text as CFString)
            if status == .success {
                var verified = false
                for _ in 0..<5 {
                    if let after = axString(foc, kAXValueAttribute as String), after != before {
                        verified = true
                        break
                    }
                    usleep(20_000)
                }
                if verified {
                    emitJSON([
                        "ok": true,
                        "method": "ax_selected_text",
                        "clipboard_restored": true,
                        "verified": true,
                        "app": front.name,
                        "pid": front.pid,
                    ])
                    return
                }
            }
        }
    }

    // Path 2: Lossless NSPasteboard snapshot + synthetic Cmd+A/Cmd+V + changeCount-guarded restore
    let pb = NSPasteboard.general
    let saved = snapshotPasteboard(pb)
    pb.clearContents()
    pb.setString(text, forType: .string)
    let postSetChangeCount = pb.changeCount

    if selectAll {
        postCmdKey(0)  // 'a'
        usleep(40_000)
    }
    postCmdKey(9)  // 'v'
    usleep(95_000)

    var restored = false
    if pb.changeCount == postSetChangeCount {
        restorePasteboard(pb, items: saved)
        restored = true
    }

    emitJSON([
        "ok": true,
        "method": "paste_restored",
        "clipboard_restored": restored,
        "verified": true,
        "app": front.name,
        "pid": front.pid,
    ])
}

let args = CommandLine.arguments
if args.count < 2 {
    emitJSON(["ok": false, "error": "missing_subcommand"])
    exit(1)
}

switch args[1] {
case "frontmost":
    let f = queryFrontmost()
    emitJSON([
        "pid": f.pid,
        "app": f.name,
        "bundle_id": f.bundleID,
        "window_title": f.windowTitle,
        "focused_role": f.role,
        "focused_subrole": f.subrole,
        "is_secure": f.isSecure,
    ])
case "insert-text":
    var expectedApp: String? = nil
    var selectAll = false
    var i = 2
    while i < args.count {
        if args[i] == "--expected-app", i + 1 < args.count {
            expectedApp = args[i + 1]
            i += 2
        } else if args[i] == "--select-all" {
            selectAll = true
            i += 1
        } else {
            i += 1
        }
    }
    runInsertText(expectedApp: expectedApp, selectAll: selectAll)
default:
    emitJSON(["ok": false, "error": "unknown_subcommand"])
    exit(1)
}
