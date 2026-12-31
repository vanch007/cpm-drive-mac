import AppKit
import QuartzCore

/// 120Hz CADisplayLink click-through trajectory cursor (CPM-DIVE SessionComet pattern).
/// - Zero timers while idle/listening
/// - OS-level HUD invisibility (`sharingType = .none`)
/// - Multi-display negative-origin coordinate union + Retina
/// - Respects macOS Reduce Motion
final class SessionCometView: NSView {
    struct TrailSample {
        let time: CFTimeInterval
        let point: CGPoint
        let accent: NSColor
    }

    struct ClickRipple {
        let time: CFTimeInterval
        let point: CGPoint
        let accent: NSColor
    }

    override var isFlipped: Bool { true }

    var samples: [TrailSample] = []
    var ripples: [ClickRipple] = []
    var tip: CGPoint?
    var tipAccent: NSColor = NSColor(calibratedRed: 0.18, green: 0.89, blue: 1.0, alpha: 1.0)
    var actionLabel: String = ""
    var labelExpireAt: CFTimeInterval = 0
    var reducedMotion: Bool = false

    override func draw(_ dirtyRect: NSRect) {
        super.draw(dirtyRect)
        NSColor.clear.setFill()
        bounds.fill()

        let now = CACurrentMediaTime()

        // 1. 320ms glowing comet trail
        if !reducedMotion && samples.count >= 2 {
            for i in 1..<samples.count {
                let s0 = samples[i - 1]
                let s1 = samples[i]
                let age = now - s1.time
                if age > 0.34 { continue }
                let life = max(0.0, 1.0 - age / 0.34)
                let path = NSBezierPath()
                path.lineCapStyle = .round
                path.lineWidth = CGFloat(1.5 + 5.0 * life)
                path.move(to: s0.point)
                path.line(to: s1.point)
                s1.accent.withAlphaComponent(CGFloat(0.68 * life)).setStroke()
                path.stroke()
            }
        }

        // 2. Concentric expanding click ripples (380ms decay)
        for rp in ripples {
            let age = now - rp.time
            if age < 0 || age > 0.40 { continue }
            let u = CGFloat(age / 0.40)
            let radius = 8.0 + 34.0 * u
            let alpha = max(0.0, 1.0 - u)
            let rect = NSRect(x: rp.point.x - radius, y: rp.point.y - radius, width: radius * 2, height: radius * 2)
            let ring = NSBezierPath(ovalIn: rect)
            ring.lineWidth = 2.6 * (1.0 - u * 0.6)
            rp.accent.withAlphaComponent(0.92 * alpha).setStroke()
            ring.stroke()

            let innerR = 5.0 + 16.0 * u
            let innerRect = NSRect(x: rp.point.x - innerR, y: rp.point.y - innerR, width: innerR * 2, height: innerR * 2)
            rp.accent.withAlphaComponent(0.26 * alpha).setFill()
            NSBezierPath(ovalIn: innerRect).fill()
        }

        // 3. Comet head reticle + micro action pill
        if let pt = tip {
            let halo = NSRect(x: pt.x - 11, y: pt.y - 11, width: 22, height: 22)
            tipAccent.withAlphaComponent(0.26).setFill()
            NSBezierPath(ovalIn: halo).fill()

            let core = NSRect(x: pt.x - 4.5, y: pt.y - 4.5, width: 9, height: 9)
            NSColor.white.withAlphaComponent(0.96).setFill()
            NSBezierPath(ovalIn: core).fill()
            tipAccent.withAlphaComponent(0.95).setStroke()
            let stroke = NSBezierPath(ovalIn: core)
            stroke.lineWidth = 1.6
            stroke.stroke()

            if !actionLabel.isEmpty && now < labelExpireAt {
                let s = NSString(string: actionLabel)
                let attrs: [NSAttributedString.Key: Any] = [
                    .font: NSFont.monospacedSystemFont(ofSize: 9.8, weight: .bold),
                    .foregroundColor: NSColor.white,
                ]
                let sz = s.size(withAttributes: attrs)
                let pill = NSRect(x: pt.x + 14, y: pt.y - 10, width: sz.width + 12, height: 18)
                NSColor(calibratedRed: 0.04, green: 0.06, blue: 0.10, alpha: 0.90).setFill()
                NSBezierPath(roundedRect: pill, xRadius: 5, yRadius: 5).fill()
                tipAccent.withAlphaComponent(0.85).setStroke()
                let pb = NSBezierPath(roundedRect: pill, xRadius: 5, yRadius: 5)
                pb.lineWidth = 1.1
                pb.stroke()
                s.draw(at: NSPoint(x: pill.minX + 6, y: pill.minY + 3), withAttributes: attrs)
            }
        }
    }
}

final class SessionCometController: NSObject {
    private final class DisplayLinkProxy: NSObject {
        weak var owner: SessionCometController?
        init(owner: SessionCometController) { self.owner = owner }
        @objc func tick(_ link: CADisplayLink) {
            owner?.stepFrame()
        }
    }

    private let panel: NSPanel
    private let view: SessionCometView
    private var displayLink: CADisplayLink?
    private var screenUnion: NSRect = .zero
    private var primaryHeight: CGFloat = 982

    private var animStart: CGPoint = .zero
    private var animTarget: CGPoint = .zero
    private var animBegan: CFTimeInterval = 0
    private var animDuration: CFTimeInterval = 0
    private var animActive: Bool = false
    private var lastActivityAt: CFTimeInterval = 0

    override init() {
        let initialFrame = Self.computeScreenUnion().union
        panel = NSPanel(
            contentRect: initialFrame,
            styleMask: [.borderless, .nonactivatingPanel],
            backing: .buffered,
            defer: false
        )
        view = SessionCometView(frame: NSRect(origin: .zero, size: initialFrame.size))
        super.init()

        panel.isOpaque = false
        panel.backgroundColor = .clear
        panel.hasShadow = false
        panel.ignoresMouseEvents = true
        panel.level = .screenSaver
        panel.sharingType = .none
        panel.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .stationary, .ignoresCycle]
        panel.contentView = view

        updateScreenGeometry()
        NotificationCenter.default.addObserver(
            self,
            selector: #selector(screenChanged),
            name: NSApplication.didChangeScreenParametersNotification,
            object: nil
        )
    }

    private static func computeScreenUnion() -> (union: NSRect, primaryHeight: CGFloat) {
        let screens = NSScreen.screens
        guard let first = screens.first else {
            return (NSRect(x: 0, y: 0, width: 1512, height: 982), 982)
        }
        var u = first.frame
        for s in screens.dropFirst() {
            u = u.union(s.frame)
        }
        return (u, first.frame.maxY)
    }

    @objc private func screenChanged() {
        updateScreenGeometry()
    }

    private func updateScreenGeometry() {
        let geom = Self.computeScreenUnion()
        screenUnion = geom.union
        primaryHeight = geom.primaryHeight
        panel.setFrame(screenUnion, display: false)
        view.frame = NSRect(origin: .zero, size: screenUnion.size)
    }

    private func colorFor(_ name: String) -> NSColor {
        switch name.lowercased() {
        case "emerald", "green": return NSColor(calibratedRed: 0.20, green: 0.94, blue: 0.66, alpha: 1.0)
        case "amber": return NSColor(calibratedRed: 1.0, green: 0.74, blue: 0.20, alpha: 1.0)
        case "red": return NSColor(calibratedRed: 1.0, green: 0.28, blue: 0.34, alpha: 1.0)
        default: return NSColor(calibratedRed: 0.18, green: 0.89, blue: 1.0, alpha: 1.0)
        }
    }

    /// Convert Quartz top-left global coords to flipped local view coords across multi-display union.
    private func quartzToView(_ qx: CGFloat, _ qy: CGFloat) -> CGPoint {
        let appKitY = primaryHeight - qy
        let localX = qx - screenUnion.minX
        let localY = screenUnion.maxY - appKitY
        return CGPoint(x: localX, y: localY)
    }

    func pushAction(kind: String, x: Double, y: Double, label: String = "", accent: String = "cyan") {
        let now = CACurrentMediaTime()
        let target = quartzToView(CGFloat(x), CGFloat(y))
        let col = colorFor(accent)
        let reduced = NSWorkspace.shared.accessibilityDisplayShouldReduceMotion

        view.reducedMotion = reduced
        view.tipAccent = col
        view.actionLabel = label
        view.labelExpireAt = now + 0.85

        if let cur = view.tip, !reduced {
            animStart = cur
            animTarget = target
            let dist = hypot(target.x - cur.x, target.y - cur.y)
            animDuration = dist < 1 ? 0.0 : min(0.45, 0.18 + Double(dist) / 3000.0)
            animBegan = now
            animActive = animDuration > 0
            if !animActive {
                view.tip = target
            }
        } else {
            view.tip = target
            animStart = target
            animTarget = target
            animDuration = 0
            animActive = false
        }

        if kind.lowercased() == "click" {
            view.ripples.append(SessionCometView.ClickRipple(time: now, point: target, accent: col))
        }
        lastActivityAt = now

        if !panel.isVisible {
            panel.orderFrontRegardless()
        }
        ensureDisplayLink()
        view.needsDisplay = true
    }

    private func ensureDisplayLink() {
        guard displayLink == nil else { return }
        let proxy = DisplayLinkProxy(owner: self)
        let link = panel.displayLink(target: proxy, selector: #selector(DisplayLinkProxy.tick(_:)))
        link.add(to: .main, forMode: .common)
        displayLink = link
    }

    private func stopDisplayLink() {
        displayLink?.invalidate()
        displayLink = nil
    }

    private func stepFrame() {
        let now = CACurrentMediaTime()

        if animActive {
            let elapsed = max(0.0, now - animBegan)
            if elapsed < animDuration {
                let u = CGFloat(elapsed / animDuration)
                let t = u * u * (3 - 2 * u)
                let dx = animTarget.x - animStart.x
                let dy = animTarget.y - animStart.y
                let dist = max(1, hypot(dx, dy))
                let bend = 4 * t * (1 - t) * min(0.10, 55 / dist)
                let pt = CGPoint(
                    x: animStart.x + dx * t - dy * bend,
                    y: animStart.y + dy * t + dx * bend
                )
                view.tip = pt
                view.samples.append(SessionCometView.TrailSample(time: now, point: pt, accent: view.tipAccent))
            } else {
                view.tip = animTarget
                view.samples.append(SessionCometView.TrailSample(time: now, point: animTarget, accent: view.tipAccent))
                animActive = false
            }
        }

        // Prune expired samples & ripples
        view.samples.removeAll { now - $0.time > 0.34 }
        view.ripples.removeAll { now - $0.time > 0.40 }

        // Zero timers when idle: tear down CADisplayLink and hide window cleanly after 0.45s idle.
        if !animActive && view.samples.isEmpty && view.ripples.isEmpty && (now - lastActivityAt) > 0.45 {
            stopDisplayLink()
            view.tip = nil
            view.actionLabel = ""
            panel.orderOut(nil)
            return
        }
        view.needsDisplay = true
    }

    func shutdown() {
        stopDisplayLink()
        NotificationCenter.default.removeObserver(self)
        panel.orderOut(nil)
    }
}
