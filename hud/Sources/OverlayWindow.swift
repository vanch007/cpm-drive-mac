import AppKit
import Foundation

// Transparent, click-through, always-on-top Skydive Screen Overlay:
// Draws glowing corner-bracket highlight boxes, live cursor comet trail,
// floating intent pills, and human-takeover status right on the macOS desktop.

struct OverlayBox: Decodable {
    let x: Double
    let y: Double
    let w: Double
    let h: Double
    let label: String?
    let color: String?
}

struct OverlayPayload: Decodable {
    let active: Bool?
    let accent: String?
    let caption: String?
    let caption_pos: [Double]?
    let status_pill: String?
    let boxes: [OverlayBox]?
    let trail: [[Double]]?
}

final class OverlayCanvasView: NSView {
    var payload: OverlayPayload?
    override var isFlipped: Bool { true }

    private func colorFor(_ name: String?) -> NSColor {
        switch (name ?? "cyan").lowercased() {
        case "red": return NSColor(calibratedRed: 1.0, green: 0.28, blue: 0.34, alpha: 1.0)
        case "amber": return NSColor(calibratedRed: 1.0, green: 0.74, blue: 0.20, alpha: 1.0)
        case "emerald", "green": return NSColor(calibratedRed: 0.20, green: 0.94, blue: 0.66, alpha: 1.0)
        default: return NSColor(calibratedRed: 0.18, green: 0.89, blue: 1.0, alpha: 1.0)
        }
    }

    override func draw(_ dirtyRect: NSRect) {
        super.draw(dirtyRect)
        NSColor.clear.setFill()
        bounds.fill()

        guard let p = payload, p.active != false else { return }

        // 1. Cursor comet trail
        if let trail = p.trail, trail.count >= 2 {
            let base = colorFor(p.accent)
            for i in 1..<trail.count {
                guard trail[i - 1].count >= 2, trail[i].count >= 2 else { continue }
                let frac = CGFloat(i) / CGFloat(trail.count)
                let path = NSBezierPath()
                path.lineCapStyle = .round
                path.lineWidth = 2.0 + 4.5 * frac
                path.move(to: NSPoint(x: trail[i - 1][0], y: trail[i - 1][1]))
                path.line(to: NSPoint(x: trail[i][0], y: trail[i][1]))
                base.withAlphaComponent(0.12 + 0.68 * frac).setStroke()
                path.stroke()
            }
            if let last = trail.last, last.count >= 2 {
                let cx = CGFloat(last[0]), cy = CGFloat(last[1])
                base.withAlphaComponent(0.28).setFill()
                NSBezierPath(ovalIn: NSRect(x: cx - 14, y: cy - 14, width: 28, height: 28)).fill()
                base.withAlphaComponent(0.95).setStroke()
                let ring = NSBezierPath(ovalIn: NSRect(x: cx - 8, y: cy - 8, width: 16, height: 16))
                ring.lineWidth = 2.0
                ring.stroke()
            }
        }

        // 2. Corner-bracket reticle highlight boxes + floating labels
        if let boxes = p.boxes {
            for b in boxes {
                let c = colorFor(b.color)
                let r = NSRect(x: b.x, y: b.y, width: b.w, height: b.h)

                // Soft glow fill
                c.withAlphaComponent(0.12).setFill()
                NSBezierPath(roundedRect: r, xRadius: 8, yRadius: 8).fill()

                // Thin perimeter
                c.withAlphaComponent(0.55).setStroke()
                let outline = NSBezierPath(roundedRect: r, xRadius: 8, yRadius: 8)
                outline.lineWidth = 1.6
                outline.stroke()

                // Bold corner brackets
                let len = min(18.0, min(r.width, r.height) * 0.35)
                let br = NSBezierPath()
                br.lineWidth = 3.2
                br.lineCapStyle = .round
                // top-left
                br.move(to: NSPoint(x: r.minX, y: r.minY + len)); br.line(to: NSPoint(x: r.minX, y: r.minY)); br.line(to: NSPoint(x: r.minX + len, y: r.minY))
                // top-right
                br.move(to: NSPoint(x: r.maxX - len, y: r.minY)); br.line(to: NSPoint(x: r.maxX, y: r.minY)); br.line(to: NSPoint(x: r.maxX, y: r.minY + len))
                // bottom-left
                br.move(to: NSPoint(x: r.minX, y: r.maxY - len)); br.line(to: NSPoint(x: r.minX, y: r.maxY)); br.line(to: NSPoint(x: r.minX + len, y: r.maxY))
                // bottom-right
                br.move(to: NSPoint(x: r.maxX - len, y: r.maxY)); br.line(to: NSPoint(x: r.maxX, y: r.maxY)); br.line(to: NSPoint(x: r.maxX, y: r.maxY - len))
                c.setStroke()
                br.stroke()

                // Floating micro-label pill (right-aligned so vendor names on left stay 100% unobstructed)
                if let lbl = b.label, !lbl.isEmpty {
                    let s = NSString(string: lbl)
                    let attrs: [NSAttributedString.Key: Any] = [
                        .font: NSFont.monospacedSystemFont(ofSize: 10.0, weight: .bold),
                        .foregroundColor: NSColor.white,
                    ]
                    let sz = s.size(withAttributes: attrs)
                    let py = r.minY > 30 ? r.minY - 19 : r.maxY + 4
                    let px = max(r.minX, r.maxX - sz.width - 18)
                    let pillRect = NSRect(x: px, y: py, width: sz.width + 14, height: 17)
                    NSColor(calibratedRed: 0.04, green: 0.05, blue: 0.08, alpha: 0.94).setFill()
                    NSBezierPath(roundedRect: pillRect, xRadius: 5, yRadius: 5).fill()
                    c.withAlphaComponent(0.95).setStroke()
                    let pBorder = NSBezierPath(roundedRect: pillRect, xRadius: 5, yRadius: 5)
                    pBorder.lineWidth = 1.2
                    pBorder.stroke()
                    s.draw(at: NSPoint(x: pillRect.minX + 7, y: pillRect.minY + 2), withAttributes: attrs)
                }
            }
        }

        // 3. Floating action caption pill
        if let cap = p.caption, !cap.isEmpty, let pos = p.caption_pos, pos.count >= 2 {
            let c = colorFor(p.accent)
            let s = NSString(string: "◈  \(cap)")
            let attrs: [NSAttributedString.Key: Any] = [
                .font: NSFont.systemFont(ofSize: 12.5, weight: .semibold),
                .foregroundColor: NSColor.white,
            ]
            let sz = s.size(withAttributes: attrs)
            let pill = NSRect(x: max(14, min(bounds.width - sz.width - 42, CGFloat(pos[0]))), y: max(30, CGFloat(pos[1])), width: sz.width + 24, height: 28)
            NSColor(calibratedRed: 0.05, green: 0.07, blue: 0.11, alpha: 0.92).setFill()
            NSBezierPath(roundedRect: pill, xRadius: 14, yRadius: 14).fill()
            c.withAlphaComponent(0.9).setStroke()
            let pb = NSBezierPath(roundedRect: pill, xRadius: 14, yRadius: 14)
            pb.lineWidth = 1.5
            pb.stroke()
            s.draw(at: NSPoint(x: pill.minX + 12, y: pill.minY + 6), withAttributes: attrs)
        }

        // 4. Human takeover top-center pill
        if let sp = p.status_pill, !sp.isEmpty {
            let c = colorFor(p.accent)
            let s = NSString(string: "  \(sp)  ")
            let attrs: [NSAttributedString.Key: Any] = [
                .font: NSFont.monospacedSystemFont(ofSize: 11.5, weight: .bold),
                .foregroundColor: NSColor.white,
            ]
            let sz = s.size(withAttributes: attrs)
            let pill = NSRect(x: (bounds.width - sz.width - 20) / 2, y: 36, width: sz.width + 20, height: 26)
            NSColor(calibratedRed: 0.16, green: 0.10, blue: 0.03, alpha: 0.94).setFill()
            NSBezierPath(roundedRect: pill, xRadius: 13, yRadius: 13).fill()
            c.setStroke()
            let pb = NSBezierPath(roundedRect: pill, xRadius: 13, yRadius: 13)
            pb.lineWidth = 1.6
            pb.stroke()
            s.draw(at: NSPoint(x: pill.minX + 10, y: pill.minY + 6), withAttributes: attrs)
        }
    }
}

final class OverlayController {
    let window: NSWindow
    let view: OverlayCanvasView
    let stateURL = URL(fileURLWithPath: NSTemporaryDirectory()).appendingPathComponent("skydive_overlay.json")
    private var timer: Timer?
    private var lastModDate: Date?

    init() {
        let frame = NSScreen.main?.frame ?? NSRect(x: 0, y: 0, width: 1512, height: 982)
        window = NSWindow(
            contentRect: frame,
            styleMask: [.borderless],
            backing: .buffered,
            defer: false
        )
        window.isOpaque = false
        window.backgroundColor = .clear
        window.hasShadow = false
        window.ignoresMouseEvents = true
        window.level = .screenSaver
        // OS-level HUD invisibility (Skyfall + DeskDive pattern): screencapture never sees our overlay.
        window.sharingType = .none
        window.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .stationary, .ignoresCycle]
        view = OverlayCanvasView(frame: frame)
        window.contentView = view
        window.orderFrontRegardless()

        timer = Timer.scheduledTimer(withTimeInterval: 0.06, repeats: true) { [weak self] _ in
            self?.reload()
        }
    }

    private func reload() {
        guard let attrs = try? FileManager.default.attributesOfItem(atPath: stateURL.path),
              let modDate = attrs[.modificationDate] as? Date else {
            return
        }
        if let prev = lastModDate, prev == modDate {
            return
        }
        lastModDate = modDate
        guard let data = try? Data(contentsOf: stateURL),
              let p = try? JSONDecoder().decode(OverlayPayload.self, from: data) else {
            return
        }
        view.payload = p
        view.needsDisplay = true
    }

    func shutdown() {
        timer?.invalidate()
        window.orderOut(nil)
    }
}
