import AppKit
import Foundation

// Clean Dark Studio Backdrop window for uncut desktop demo recording (covers private background apps without touching them).
final class BackdropView: NSView {
    override func draw(_ dirtyRect: NSRect) {
        super.draw(dirtyRect)
        let grad = NSGradient(colors: [
            NSColor(calibratedRed: 0.032, green: 0.039, blue: 0.062, alpha: 1.0),
            NSColor(calibratedRed: 0.048, green: 0.062, blue: 0.098, alpha: 1.0),
            NSColor(calibratedRed: 0.028, green: 0.034, blue: 0.055, alpha: 1.0),
        ])!
        grad.draw(in: bounds, angle: -35)

        // Subtle cyan/emerald ambient dual-brain glow behind the HUD
        let ctx = NSGraphicsContext.current?.cgContext
        ctx?.saveGState()
        NSColor(calibratedRed: 0.08, green: 0.34, blue: 0.50, alpha: 0.14).setFill()
        NSBezierPath(ovalIn: NSRect(x: bounds.width * 0.08, y: bounds.height * 0.10, width: 520, height: 340)).fill()
        NSColor(calibratedRed: 0.07, green: 0.42, blue: 0.30, alpha: 0.12).setFill()
        NSBezierPath(ovalIn: NSRect(x: bounds.width * 0.56, y: bounds.height * 0.12, width: 540, height: 360)).fill()
        ctx?.restoreGState()

        // Subtle precision dot grid
        NSColor(calibratedRed: 0.28, green: 0.38, blue: 0.54, alpha: 0.14).setFill()
        let step: CGFloat = 42
        var x: CGFloat = 24
        while x < bounds.width {
            var y: CGFloat = 24
            while y < bounds.height {
                NSBezierPath(ovalIn: NSRect(x: x, y: y, width: 1.6, height: 1.6)).fill()
                y += step
            }
            x += step
        }

        // Subtle top-right watermark tag
        let attrs: [NSAttributedString.Key: Any] = [
            .font: NSFont.monospacedSystemFont(ofSize: 11, weight: .semibold),
            .foregroundColor: NSColor(calibratedRed: 0.52, green: 0.64, blue: 0.82, alpha: 0.62),
        ]
        let tag = NSString(string: "UNCUT MACOS DEMO · M3 MAX 128 GB · 100% LOCAL · $0/MO")
        tag.draw(at: NSPoint(x: bounds.width - 420, y: bounds.height - 52), withAttributes: attrs)
    }
}

let app = NSApplication.shared
app.setActivationPolicy(.regular)
let frame = NSScreen.main?.frame ?? NSRect(x: 0, y: 0, width: 1512, height: 982)
let win = NSWindow(
    contentRect: frame,
    styleMask: [.borderless],
    backing: .buffered,
    defer: false
)
win.level = .normal
win.collectionBehavior = [.canJoinAllSpaces, .stationary, .ignoresCycle]
win.isOpaque = true
win.contentView = BackdropView(frame: frame)
win.makeKeyAndOrderFront(nil)
win.orderFrontRegardless()
app.activate(ignoringOtherApps: true)
app.run()
