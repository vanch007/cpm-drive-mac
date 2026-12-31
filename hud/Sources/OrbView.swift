import AppKit
import Foundation

enum OrbVisualState: Equatable {
    case booting
    case listening
    case speaking
    case interpreting
    case executing
    case asking
    case paused
    case halted
    case standby
    case muted
}

final class OrbView: NSView {
    static let windowWidth: CGFloat = 300.0
    static let windowHeight: CGFloat = 160.0
    static let sphereDiameter: CGFloat = 68.0
    static let sphereCenterY: CGFloat = 48.0

    var visualState: OrbVisualState = .booting {
        didSet {
            if visualState != oldValue { needsDisplay = true }
        }
    }

    var captionText: String = "" {
        didSet {
            if captionText != oldValue { needsDisplay = true }
        }
    }

    var isMicMuted: Bool = false {
        didSet { if isMicMuted != oldValue { needsDisplay = true } }
    }

    var isInterpreting: Bool = false {
        didSet { if isInterpreting != oldValue { needsDisplay = true } }
    }

    var onPrimaryTap: (() -> Void)?
    var onExpandHUD: (() -> Void)?
    var onToggleInterpret: (() -> Void)?
    var onStopOrReset: (() -> Void)?
    var menuProvider: (() -> NSMenu)?

    private var phase: CGFloat = 0
    private var level: CGFloat = 0.08
    private var hoverAlpha: CGFloat = 0.0
    private var captionAlpha: CGFloat = 0.0
    private var isHovered = false
    private var hoveredButtonIndex: Int = -1
    private var trackingAreaRef: NSTrackingArea?

    private var dragStartScreen: NSPoint = .zero
    private var windowStartOrigin: NSPoint = .zero
    private var didDrag = false
    private var pendingSingleTap: DispatchWorkItem?

    private var sphereCenter: CGPoint {
        CGPoint(x: bounds.midX, y: Self.sphereCenterY)
    }

    private func captionRect() -> NSRect {
        let text = effectiveCaption()
        let attrs: [NSAttributedString.Key: Any] = [
            .font: NSFont.systemFont(ofSize: 11.2, weight: .medium),
        ]
        let rawW = (text as NSString).size(withAttributes: attrs).width
        let w = max(96.0, min(276.0, rawW + 34.0))
        return NSRect(x: bounds.midX - w / 2.0, y: 95.0, width: w, height: 28.0)
    }

    private func quickButtonRects() -> [NSRect] {
        let size: CGFloat = 26.0
        let gap: CGFloat = 8.0
        let count = 4
        let totalW = CGFloat(count) * size + CGFloat(count - 1) * gap
        let startX = bounds.midX - totalW / 2.0
        let y: CGFloat = 129.0
        return (0..<count).map { i in
            NSRect(x: startX + CGFloat(i) * (size + gap), y: y, width: size, height: size)
        }
    }

    private func effectiveCaption() -> String {
        if !captionText.isEmpty { return captionText }
        switch visualState {
        case .listening: return "Listening"
        case .speaking: return "Speaking…"
        case .interpreting: return "Live Interpret → EN"
        case .executing: return "Working…"
        case .asking: return "Question waiting"
        case .paused: return "Paused"
        case .halted: return "Kill-Switch Active"
        case .standby: return "Standby"
        case .muted: return "Mic Muted"
        case .booting: return "Starting core…"
        }
    }

    private func shouldAutoShowCaption() -> Bool {
        switch visualState {
        case .speaking, .interpreting, .executing, .asking, .paused, .halted:
            return true
        default:
            return false
        }
    }

    override init(frame frameRect: NSRect) {
        super.init(frame: frameRect)
        wantsLayer = true
    }

    required init?(coder: NSCoder) {
        super.init(coder: coder)
        wantsLayer = true
    }

    override var isOpaque: Bool { false }

    override func updateTrackingAreas() {
        super.updateTrackingAreas()
        if let old = trackingAreaRef { removeTrackingArea(old) }
        let area = NSTrackingArea(
            rect: bounds,
            options: [.mouseEnteredAndExited, .mouseMoved, .activeAlways, .inVisibleRect],
            owner: self,
            userInfo: nil
        )
        addTrackingArea(area)
        trackingAreaRef = area
    }

    override func hitTest(_ point: NSPoint) -> NSView? {
        let local = convert(point, from: superview)
        let c = sphereCenter
        if hypot(local.x - c.x, local.y - c.y) <= (Self.sphereDiameter / 2.0 + 10.0) {
            return self
        }
        if captionAlpha > 0.15 && captionRect().insetBy(dx: -4, dy: -4).contains(local) {
            return self
        }
        if hoverAlpha > 0.15 {
            for r in quickButtonRects() where r.insetBy(dx: -3, dy: -3).contains(local) {
                return self
            }
        }
        return nil
    }

    func tick(targetLevel: CGFloat) {
        let speed: CGFloat
        switch visualState {
        case .executing: speed = 0.15
        case .speaking: speed = 0.125
        case .interpreting: speed = 0.135
        case .asking: speed = 0.09
        case .booting: speed = 0.08
        case .listening: speed = 0.06
        case .standby: speed = 0.028
        case .paused, .halted, .muted: speed = 0.022
        }
        phase += speed
        level = level * 0.72 + max(0.04, min(1.0, targetLevel)) * 0.28

        let targetHover: CGFloat = isHovered ? 1.0 : 0.0
        hoverAlpha = hoverAlpha * 0.78 + targetHover * 0.22
        let targetCap: CGFloat = (isHovered || shouldAutoShowCaption()) ? 1.0 : 0.0
        captionAlpha = captionAlpha * 0.80 + targetCap * 0.20
        needsDisplay = true
    }

    func forcePreview(level previewLevel: CGFloat, phase previewPhase: CGFloat, showChrome: Bool) {
        self.level = previewLevel
        self.phase = previewPhase
        self.hoverAlpha = showChrome ? 1.0 : 0.0
        self.captionAlpha = showChrome ? 1.0 : (shouldAutoShowCaption() ? 1.0 : 0.0)
        needsDisplay = true
    }

    private func accentColors() -> (primary: NSColor, secondary: NSColor) {
        switch visualState {
        case .listening:
            return (
                NSColor(calibratedRed: 0.13, green: 0.83, blue: 0.93, alpha: 1.0),
                NSColor(calibratedRed: 0.23, green: 0.51, blue: 0.96, alpha: 1.0)
            )
        case .speaking:
            return (
                NSColor(calibratedRed: 0.20, green: 0.92, blue: 0.68, alpha: 1.0),
                NSColor(calibratedRed: 0.13, green: 0.83, blue: 0.93, alpha: 1.0)
            )
        case .interpreting:
            return (
                NSColor(calibratedRed: 0.18, green: 0.83, blue: 0.75, alpha: 1.0),
                NSColor(calibratedRed: 0.98, green: 0.75, blue: 0.14, alpha: 1.0)
            )
        case .executing:
            return (
                NSColor(calibratedRed: 0.68, green: 0.54, blue: 0.99, alpha: 1.0),
                NSColor(calibratedRed: 0.22, green: 0.74, blue: 0.97, alpha: 1.0)
            )
        case .asking:
            return (
                NSColor(calibratedRed: 0.45, green: 0.65, blue: 1.0, alpha: 1.0),
                NSColor(calibratedRed: 0.76, green: 0.52, blue: 0.99, alpha: 1.0)
            )
        case .booting, .paused:
            return (
                NSColor(calibratedRed: 0.98, green: 0.75, blue: 0.14, alpha: 1.0),
                NSColor(calibratedRed: 0.99, green: 0.56, blue: 0.22, alpha: 1.0)
            )
        case .halted:
            return (
                NSColor(calibratedRed: 0.98, green: 0.36, blue: 0.42, alpha: 1.0),
                NSColor(calibratedRed: 0.88, green: 0.16, blue: 0.24, alpha: 1.0)
            )
        case .standby:
            return (
                NSColor(calibratedRed: 0.42, green: 0.53, blue: 0.75, alpha: 0.92),
                NSColor(calibratedRed: 0.30, green: 0.40, blue: 0.60, alpha: 0.86)
            )
        case .muted:
            return (
                NSColor(calibratedRed: 0.45, green: 0.51, blue: 0.61, alpha: 0.95),
                NSColor(calibratedRed: 0.30, green: 0.35, blue: 0.44, alpha: 0.9)
            )
        }
    }

    override func draw(_ dirtyRect: NSRect) {
        NSColor.clear.setFill()
        bounds.fill()

        guard let ctx = NSGraphicsContext.current?.cgContext else { return }
        let center = sphereCenter
        let r = Self.sphereDiameter / 2.0
        let sphereRect = CGRect(x: center.x - r, y: center.y - r, width: r * 2, height: r * 2)
        let (primary, secondary) = accentColors()
        let pulse = sin(phase * 1.1) * 0.5 + 0.5

        // 1. Multi-stop soft ambient glow halo
        let haloAlpha: CGFloat
        switch visualState {
        case .speaking: haloAlpha = 0.30 + 0.28 * level
        case .interpreting: haloAlpha = 0.28 + 0.22 * pulse
        case .executing: haloAlpha = 0.28 + 0.20 * pulse
        case .asking: haloAlpha = 0.26 + 0.18 * pulse
        case .listening: haloAlpha = 0.16 + 0.22 * level + 0.05 * pulse
        case .halted: haloAlpha = 0.30 + 0.16 * pulse
        case .booting, .paused: haloAlpha = 0.20 + 0.10 * pulse
        case .standby: haloAlpha = 0.10 + 0.04 * pulse
        case .muted: haloAlpha = 0.06
        }
        let haloR = r + 11.0 + min(6.0, level * 6.0)
        if let grad = CGGradient(
            colorsSpace: CGColorSpaceCreateDeviceRGB(),
            colors: [
                primary.withAlphaComponent(haloAlpha).cgColor,
                secondary.withAlphaComponent(haloAlpha * 0.32).cgColor,
                NSColor.clear.cgColor,
            ] as CFArray,
            locations: [0.35, 0.72, 1.0]
        ) {
            ctx.drawRadialGradient(
                grad,
                startCenter: center,
                startRadius: r * 0.45,
                endCenter: center,
                endRadius: haloR,
                options: []
            )
        }

        // 2. Optical Liquid Glass sphere body
        ctx.saveGState()
        ctx.addPath(CGPath(ellipseIn: sphereRect, transform: nil))
        ctx.clip()

        let obsidian = [
            NSColor(calibratedRed: 0.09, green: 0.14, blue: 0.23, alpha: 0.94).cgColor,
            NSColor(calibratedRed: 0.03, green: 0.05, blue: 0.10, alpha: 0.97).cgColor,
        ] as CFArray
        if let bg = CGGradient(colorsSpace: CGColorSpaceCreateDeviceRGB(), colors: obsidian, locations: [0.0, 1.0]) {
            ctx.drawRadialGradient(
                bg,
                startCenter: CGPoint(x: center.x - 10, y: center.y + 13),
                startRadius: 2,
                endCenter: center,
                endRadius: r * 1.22,
                options: []
            )
        }

        // Dual chromatic nebula blobs inside the glass
        let orbOffset = sin(phase * 0.85) * 6.0
        let bloomA = visualState == .muted ? 0.05 : (0.24 + 0.20 * level)
        if let b1 = CGGradient(
            colorsSpace: CGColorSpaceCreateDeviceRGB(),
            colors: [primary.withAlphaComponent(bloomA).cgColor, NSColor.clear.cgColor] as CFArray,
            locations: [0.0, 1.0]
        ) {
            ctx.drawRadialGradient(
                b1,
                startCenter: CGPoint(x: center.x - 10 + orbOffset, y: center.y - 8),
                startRadius: 1,
                endCenter: CGPoint(x: center.x - 10 + orbOffset, y: center.y - 8),
                endRadius: r * 0.92,
                options: []
            )
        }
        if let b2 = CGGradient(
            colorsSpace: CGColorSpaceCreateDeviceRGB(),
            colors: [secondary.withAlphaComponent(bloomA * 0.9).cgColor, NSColor.clear.cgColor] as CFArray,
            locations: [0.0, 1.0]
        ) {
            ctx.drawRadialGradient(
                b2,
                startCenter: CGPoint(x: center.x + 12 - orbOffset, y: center.y + 8),
                startRadius: 1,
                endCenter: CGPoint(x: center.x + 12 - orbOffset, y: center.y + 8),
                endRadius: r * 0.88,
                options: []
            )
        }

        // Bottom caustic inner rim glow
        let causticRect = CGRect(x: center.x - r * 0.65, y: center.y - r * 0.95, width: r * 1.30, height: r * 0.56)
        if let cGrad = CGGradient(
            colorsSpace: CGColorSpaceCreateDeviceRGB(),
            colors: [
                primary.withAlphaComponent(visualState == .muted ? 0.08 : 0.26).cgColor,
                NSColor.clear.cgColor,
            ] as CFArray,
            locations: [0.0, 1.0]
        ) {
            ctx.saveGState()
            ctx.addPath(CGPath(ellipseIn: causticRect, transform: nil))
            ctx.clip()
            ctx.drawLinearGradient(
                cGrad,
                start: CGPoint(x: center.x, y: causticRect.minY),
                end: CGPoint(x: center.x, y: causticRect.maxY),
                options: []
            )
            ctx.restoreGState()
        }

        // Top-left specular glass crescent highlight
        let hiRect = CGRect(x: center.x - r * 0.62, y: center.y + r * 0.14, width: r * 1.24, height: r * 0.68)
        if let hiGrad = CGGradient(
            colorsSpace: CGColorSpaceCreateDeviceRGB(),
            colors: [
                NSColor.white.withAlphaComponent(0.28).cgColor,
                NSColor.white.withAlphaComponent(0.0).cgColor,
            ] as CFArray,
            locations: [0.0, 1.0]
        ) {
            ctx.saveGState()
            ctx.addPath(CGPath(ellipseIn: hiRect, transform: nil))
            ctx.clip()
            ctx.drawLinearGradient(
                hiGrad,
                start: CGPoint(x: center.x - 4, y: hiRect.maxY),
                end: CGPoint(x: center.x + 2, y: hiRect.minY),
                options: []
            )
            ctx.restoreGState()
        }
        ctx.restoreGState()

        // Crisp double glass rim
        ctx.setStrokeColor(NSColor.white.withAlphaComponent(0.18).cgColor)
        ctx.setLineWidth(1.0)
        ctx.strokeEllipse(in: sphereRect.insetBy(dx: 1.4, dy: 1.4))

        ctx.setStrokeColor(primary.withAlphaComponent(visualState == .muted ? 0.36 : 0.72).cgColor)
        ctx.setLineWidth(1.2)
        ctx.strokeEllipse(in: sphereRect.insetBy(dx: 0.6, dy: 0.6))

        // 3. Orbiting comet ring when executing or interpreting
        if visualState == .executing || visualState == .interpreting || visualState == .booting {
            let orbitR = r + 3.8
            let spin = phase * (visualState == .executing ? 2.1 : 1.1)
            ctx.setLineCap(.round)
            ctx.setLineWidth(2.1)
            ctx.setStrokeColor(primary.withAlphaComponent(0.95).cgColor)
            ctx.addArc(center: center, radius: orbitR, startAngle: spin, endAngle: spin + .pi * 0.45, clockwise: false)
            ctx.strokePath()
            ctx.setStrokeColor(secondary.withAlphaComponent(0.80).cgColor)
            ctx.addArc(center: center, radius: orbitR, startAngle: spin + .pi, endAngle: spin + .pi * 1.32, clockwise: false)
            ctx.strokePath()
        }

        // 4. Center waveform ribbon or status glyph
        drawCenterGlyph(ctx: ctx, center: center, primary: primary, secondary: secondary)

        // 5. Floating frosted caption pill
        if captionAlpha > 0.03 {
            drawCaptionPill(ctx: ctx, primary: primary)
        }

        // 6. Hover quick-action pill bar (Mic / Interpret / Workspace / Stop)
        if hoverAlpha > 0.03 {
            drawQuickButtons(ctx: ctx, primary: primary)
        }
    }

    private func drawCenterGlyph(ctx: CGContext, center: CGPoint, primary: NSColor, secondary: NSColor) {
        ctx.saveGState()
        ctx.setLineCap(.round)
        ctx.setLineJoin(.round)

        switch visualState {
        case .muted:
            ctx.setStrokeColor(primary.withAlphaComponent(0.95).cgColor)
            ctx.setLineWidth(1.9)
            let mic = CGRect(x: center.x - 4.0, y: center.y - 2.5, width: 8.0, height: 12.0)
            ctx.addPath(CGPath(roundedRect: mic, cornerWidth: 4.0, cornerHeight: 4.0, transform: nil))
            ctx.strokePath()
            ctx.move(to: CGPoint(x: center.x - 7.5, y: center.y + 1.5))
            ctx.addArc(center: CGPoint(x: center.x, y: center.y + 1.5), radius: 7.5, startAngle: .pi, endAngle: 0, clockwise: true)
            ctx.strokePath()
            ctx.move(to: CGPoint(x: center.x, y: center.y - 6.0))
            ctx.addLine(to: CGPoint(x: center.x, y: center.y - 9.5))
            ctx.strokePath()
            ctx.setStrokeColor(NSColor(calibratedRed: 0.98, green: 0.44, blue: 0.52, alpha: 0.96).cgColor)
            ctx.move(to: CGPoint(x: center.x - 8.5, y: center.y - 8.5))
            ctx.addLine(to: CGPoint(x: center.x + 8.5, y: center.y + 8.5))
            ctx.strokePath()

        case .paused:
            primary.withAlphaComponent(0.96).setFill()
            NSBezierPath(roundedRect: NSRect(x: center.x - 6.4, y: center.y - 8.0, width: 4.4, height: 16.0), xRadius: 2.2, yRadius: 2.2).fill()
            NSBezierPath(roundedRect: NSRect(x: center.x + 2.0, y: center.y - 8.0, width: 4.4, height: 16.0), xRadius: 2.2, yRadius: 2.2).fill()

        case .halted:
            ctx.setStrokeColor(primary.withAlphaComponent(0.98).cgColor)
            ctx.setLineWidth(2.6)
            let d: CGFloat = 7.0
            ctx.move(to: CGPoint(x: center.x - d, y: center.y - d))
            ctx.addLine(to: CGPoint(x: center.x + d, y: center.y + d))
            ctx.move(to: CGPoint(x: center.x + d, y: center.y - d))
            ctx.addLine(to: CGPoint(x: center.x - d, y: center.y + d))
            ctx.strokePath()

        case .asking:
            let qAttr: [NSAttributedString.Key: Any] = [
                .font: NSFont.systemFont(ofSize: 26, weight: .bold),
                .foregroundColor: NSColor.white.withAlphaComponent(0.96),
            ]
            let s = "?" as NSString
            let sz = s.size(withAttributes: qAttr)
            s.draw(at: NSPoint(x: center.x - sz.width / 2, y: center.y - sz.height / 2 + 1), withAttributes: qAttr)

        default:
            // Smooth dual-strand harmonic waveform ribbon
            let width: CGFloat = 36.0
            let ampBase: CGFloat = visualState == .standby ? 3.5 : (visualState == .speaking ? 7.0 + 11.0 * level : 4.5 + 9.5 * level)
            let steps = 28
            for strand in 0..<2 {
                let p = CGMutablePath()
                let phaseShift: CGFloat = strand == 0 ? 0.0 : 1.75
                let amp = strand == 0 ? ampBase : ampBase * 0.68
                for i in 0...steps {
                    let u = CGFloat(i) / CGFloat(steps)
                    let env = sin(u * .pi)
                    let x = center.x - width / 2.0 + width * u
                    let y = center.y + sin(u * .pi * 2.6 + phase * 1.9 + phaseShift) * amp * env
                    if i == 0 { p.move(to: CGPoint(x: x, y: y)) } else { p.addLine(to: CGPoint(x: x, y: y)) }
                }
                ctx.addPath(p)
                ctx.setStrokeColor((strand == 0 ? primary : secondary).withAlphaComponent(strand == 0 ? 0.96 : 0.72).cgColor)
                ctx.setLineWidth(strand == 0 ? 2.4 : 1.7)
                ctx.strokePath()
            }
        }
        ctx.restoreGState()
    }

    private func drawCaptionPill(ctx: CGContext, primary: NSColor) {
        let r = captionRect()
        ctx.saveGState()
        ctx.setAlpha(captionAlpha)

        let pillPath = CGPath(roundedRect: r, cornerWidth: r.height / 2.0, cornerHeight: r.height / 2.0, transform: nil)
        ctx.addPath(pillPath)
        ctx.setFillColor(NSColor(calibratedRed: 0.05, green: 0.08, blue: 0.14, alpha: 0.88).cgColor)
        ctx.fillPath()

        ctx.addPath(pillPath)
        ctx.setStrokeColor(primary.withAlphaComponent(0.36).cgColor)
        ctx.setLineWidth(1.0)
        ctx.strokePath()

        // Leading status dot
        let dotR: CGFloat = 3.5
        ctx.setFillColor(primary.cgColor)
        ctx.fillEllipse(in: CGRect(x: r.minX + 11.0, y: r.midY - dotR, width: dotR * 2, height: dotR * 2))

        // Concise text
        let pStyle = NSMutableParagraphStyle()
        pStyle.lineBreakMode = .byTruncatingTail
        let attrs: [NSAttributedString.Key: Any] = [
            .font: NSFont.systemFont(ofSize: 11.2, weight: .medium),
            .foregroundColor: NSColor(calibratedRed: 0.91, green: 0.95, blue: 1.0, alpha: 0.96),
            .paragraphStyle: pStyle,
        ]
        let textRect = NSRect(x: r.minX + 23.0, y: r.midY - 7.5, width: r.width - 33.0, height: 15.0)
        (effectiveCaption() as NSString).draw(in: textRect, withAttributes: attrs)
        ctx.restoreGState()
    }

    private func drawQuickButtons(ctx: CGContext, primary: NSColor) {
        let rects = quickButtonRects()
        let symbols = [
            isMicMuted ? "mic.slash.fill" : "mic.fill",
            "globe",
            "macwindow",
            (visualState == .halted || visualState == .paused) ? "play.fill" : "stop.circle",
        ]
        ctx.saveGState()
        ctx.setAlpha(hoverAlpha)
        for (i, br) in rects.enumerated() {
            let isHot = hoveredButtonIndex == i
            let bg = CGPath(ellipseIn: br, transform: nil)
            ctx.addPath(bg)
            let fill: NSColor
            if i == 1 && isInterpreting {
                fill = NSColor(calibratedRed: 0.98, green: 0.75, blue: 0.14, alpha: 0.30)
            } else if i == 3 && visualState == .halted {
                fill = NSColor(calibratedRed: 0.96, green: 0.32, blue: 0.38, alpha: 0.38)
            } else if isHot {
                fill = primary.withAlphaComponent(0.28)
            } else {
                fill = NSColor(calibratedRed: 0.07, green: 0.11, blue: 0.18, alpha: 0.90)
            }
            ctx.setFillColor(fill.cgColor)
            ctx.fillPath()
            ctx.addPath(bg)
            ctx.setStrokeColor((isHot ? primary : NSColor.white.withAlphaComponent(0.22)).cgColor)
            ctx.setLineWidth(1.0)
            ctx.strokePath()

            if let img = NSImage(systemSymbolName: symbols[i], accessibilityDescription: nil) {
                let tintCol: NSColor = (i == 0 && isMicMuted)
                    ? NSColor(calibratedRed: 0.98, green: 0.44, blue: 0.52, alpha: 1.0)
                    : (i == 1 && isInterpreting ? NSColor(calibratedRed: 1.0, green: 0.86, blue: 0.42, alpha: 1.0) : NSColor(calibratedWhite: 0.94, alpha: 1.0))
                let cfg = NSImage.SymbolConfiguration(pointSize: 10.5, weight: .semibold)
                    .applying(NSImage.SymbolConfiguration(paletteColors: [tintCol]))
                let tinted = img.withSymbolConfiguration(cfg) ?? img
                let sz = tinted.size
                let drawW = min(13.0, sz.width)
                let drawH = min(13.0, sz.height)
                let scale = min(drawW / max(1, sz.width), drawH / max(1, sz.height))
                let w = sz.width * scale
                let h = sz.height * scale
                let dest = NSRect(x: br.midX - w / 2, y: br.midY - h / 2, width: w, height: h)
                tinted.draw(in: dest, from: .zero, operation: .sourceOver, fraction: 1.0)
            }
        }
        ctx.restoreGState()
    }

    // MARK: - Pointer & Hover

    override func mouseEntered(with event: NSEvent) {
        isHovered = true
        needsDisplay = true
    }

    override func mouseExited(with event: NSEvent) {
        isHovered = false
        hoveredButtonIndex = -1
        needsDisplay = true
    }

    override func mouseMoved(with event: NSEvent) {
        let local = convert(event.locationInWindow, from: nil)
        var hit = -1
        if hoverAlpha > 0.15 {
            for (i, r) in quickButtonRects().enumerated() where r.contains(local) {
                hit = i
                break
            }
        }
        if hit != hoveredButtonIndex {
            hoveredButtonIndex = hit
            needsDisplay = true
        }
    }

    override func mouseDown(with event: NSEvent) {
        dragStartScreen = NSEvent.mouseLocation
        windowStartOrigin = window?.frame.origin ?? .zero
        didDrag = false
    }

    override func mouseDragged(with event: NSEvent) {
        guard let win = window else { return }
        let cur = NSEvent.mouseLocation
        let dx = cur.x - dragStartScreen.x
        let dy = cur.y - dragStartScreen.y
        if hypot(dx, dy) >= 4.0 {
            didDrag = true
            pendingSingleTap?.cancel()
            pendingSingleTap = nil
        }
        guard didDrag else { return }
        var nx = windowStartOrigin.x + dx
        var ny = windowStartOrigin.y + dy
        if let sf = (win.screen ?? NSScreen.main)?.visibleFrame {
            nx = max(sf.minX - 96, min(sf.maxX - win.frame.width + 96, nx))
            ny = max(sf.minY - 8, min(sf.maxY - win.frame.height + 64, ny))
        }
        win.setFrameOrigin(NSPoint(x: nx, y: ny))
    }

    override func mouseUp(with event: NSEvent) {
        guard !didDrag else { return }
        let local = convert(event.locationInWindow, from: nil)
        if hoverAlpha > 0.15 {
            for (i, r) in quickButtonRects().enumerated() where r.contains(local) {
                switch i {
                case 0: onPrimaryTap?()
                case 1: onToggleInterpret?()
                case 2: onExpandHUD?()
                case 3: onStopOrReset?()
                default: break
                }
                return
            }
        }
        if event.clickCount >= 2 {
            pendingSingleTap?.cancel()
            pendingSingleTap = nil
            onExpandHUD?()
            return
        }
        pendingSingleTap?.cancel()
        let work = DispatchWorkItem { [weak self] in
            self?.onPrimaryTap?()
        }
        pendingSingleTap = work
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.22, execute: work)
    }

    override func menu(for event: NSEvent) -> NSMenu? {
        return menuProvider?()
    }
}
