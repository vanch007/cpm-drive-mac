import AppKit
import Foundation

// Studio-Grade Dark-Mode Showcase App for Scheme C Viral One-Take Demo:
//   Mode "clock"  : Precision blueprint canvas where live CGEvent draws an analog clock set to real macOS time
//   Mode "budget" : Realistic Q4 SaaS Cloud Budget Audit table with exact Quartz row rects for red overlay reticles + Executive Memo

struct BudgetRow {
    let vendor: String
    let category: String
    let budget: String
    let actual: String
    let variance: String
    let over: Bool
}

final class VectorClockCanvas: NSView {
    struct Stroke {
        var points: [NSPoint]
        var colorIndex: Int
    }
    var strokes: [Stroke] = []
    var statusTag: String = "LIVE VECTOR CANVAS · WAITING FOR MENU BAR TIME"
    var timeLabel: String = ""
    private var current: Stroke?
    var onUpdate: (() -> Void)?

    private let palette: [NSColor] = [
        NSColor(calibratedRed: 0.18, green: 0.89, blue: 1.00, alpha: 0.96), // cyan outer ring
        NSColor(calibratedRed: 0.20, green: 0.94, blue: 0.66, alpha: 0.96), // emerald ticks/hands
        NSColor(calibratedRed: 0.99, green: 0.74, blue: 0.22, alpha: 0.96), // amber minute
        NSColor(calibratedRed: 1.00, green: 0.34, blue: 0.40, alpha: 0.96), // red second hand
    ]

    override var isFlipped: Bool { true }

    override func mouseDown(with event: NSEvent) {
        let pt = convert(event.locationInWindow, from: nil)
        if let c = current, c.points.count >= 2 {
            strokes.append(c)
        }
        let idx: Int
        if strokes.count <= 1 { idx = 0 }
        else if strokes.count <= 13 { idx = 1 }
        else if strokes.count == 14 { idx = 2 }
        else if strokes.count == 15 { idx = 1 }
        else { idx = 3 }
        current = Stroke(points: [pt], colorIndex: idx)
        needsDisplay = true
    }

    override func mouseDragged(with event: NSEvent) {
        let pt = convert(event.locationInWindow, from: nil)
        if let c = current, let last = c.points.last {
            let d = hypot(pt.x - last.x, pt.y - last.y)
            // Guard against macOS event coalescing between separate CGEvent strokes
            if d > 85 {
                if c.points.count >= 2 { strokes.append(c) }
                let idx: Int
                if strokes.count <= 1 { idx = 0 }
                else if strokes.count <= 13 { idx = 1 }
                else if strokes.count == 14 { idx = 2 }
                else if strokes.count == 15 { idx = 1 }
                else { idx = 3 }
                current = Stroke(points: [pt], colorIndex: idx)
                needsDisplay = true
                return
            }
        }
        current?.points.append(pt)
        needsDisplay = true
    }

    override func mouseUp(with event: NSEvent) {
        let pt = convert(event.locationInWindow, from: nil)
        if var c = current {
            c.points.append(pt)
            strokes.append(c)
            current = nil
            needsDisplay = true
            onUpdate?()
        }
    }

    override func draw(_ dirtyRect: NSRect) {
        super.draw(dirtyRect)
        NSColor(calibratedRed: 0.045, green: 0.058, blue: 0.090, alpha: 1.0).setFill()
        NSBezierPath(roundedRect: bounds, xRadius: 14, yRadius: 14).fill()

        // Blueprint precision dot grid
        NSColor(calibratedRed: 0.26, green: 0.38, blue: 0.56, alpha: 0.22).setFill()
        var gx: CGFloat = 32
        while gx < bounds.width {
            var gy: CGFloat = 32
            while gy < bounds.height {
                NSBezierPath(ovalIn: NSRect(x: gx, y: gy, width: 1.8, height: 1.8)).fill()
                gy += 36
            }
            gx += 36
        }

        // Subtle center guide crosshair
        let cx = bounds.midX, cy = bounds.midY + 12
        NSColor(calibratedRed: 0.20, green: 0.40, blue: 0.58, alpha: 0.28).setStroke()
        let ch = NSBezierPath()
        ch.lineWidth = 1.0
        ch.move(to: NSPoint(x: cx - 220, y: cy)); ch.line(to: NSPoint(x: cx + 220, y: cy))
        ch.move(to: NSPoint(x: cx, y: cy - 220)); ch.line(to: NSPoint(x: cx, y: cy + 220))
        ch.stroke()

        // Drawn CGEvent strokes
        let all = strokes + (current.map { [$0] } ?? [])
        for st in all where st.points.count >= 2 {
            let p = NSBezierPath()
            p.lineCapStyle = .round
            p.lineJoinStyle = .round
            p.lineWidth = st.colorIndex == 0 ? 4.0 : (st.colorIndex == 3 ? 2.4 : 3.6)
            p.move(to: st.points[0])
            for pt in st.points.dropFirst() { p.line(to: pt) }
            let col = palette[st.colorIndex % palette.count]
            col.withAlphaComponent(0.24).setStroke()
            let glow = p.copy() as! NSBezierPath
            glow.lineWidth = p.lineWidth + 5.0
            glow.stroke()
            col.setStroke()
            p.stroke()
        }

        // Header badge
        NSString(string: statusTag).draw(at: NSPoint(x: 24, y: 18), withAttributes: [
            .font: NSFont.monospacedSystemFont(ofSize: 12, weight: .bold),
            .foregroundColor: NSColor(calibratedRed: 0.36, green: 0.90, blue: 1.0, alpha: 0.95),
        ])
        NSString(string: "STROKES: \(all.count)").draw(at: NSPoint(x: bounds.width - 120, y: 18), withAttributes: [
            .font: NSFont.monospacedSystemFont(ofSize: 12, weight: .bold),
            .foregroundColor: NSColor(calibratedRed: 0.56, green: 0.72, blue: 0.90, alpha: 0.90),
        ])

        if !timeLabel.isEmpty {
            let s = NSString(string: timeLabel)
            let attrs: [NSAttributedString.Key: Any] = [
                .font: NSFont.monospacedDigitSystemFont(ofSize: 18, weight: .bold),
                .foregroundColor: NSColor(calibratedRed: 0.25, green: 0.95, blue: 0.70, alpha: 1.0),
            ]
            let sz = s.size(withAttributes: attrs)
            s.draw(at: NSPoint(x: bounds.midX - sz.width / 2, y: bounds.height - 44), withAttributes: attrs)
        }
    }
}

final class BudgetAuditView: NSView {
    let rows: [BudgetRow] = [
        BudgetRow(vendor: "AWS GPU Cluster", category: "Compute", budget: "$8,000", actual: "$9,420", variance: "+$1,420", over: true),
        BudgetRow(vendor: "OpenAI API", category: "Cloud AI", budget: "$2,500", actual: "$4,180", variance: "+$1,680", over: true),
        BudgetRow(vendor: "Cloudflare", category: "Edge / CDN", budget: "$1,200", actual: "$980", variance: "-$220", over: false),
        BudgetRow(vendor: "Linear + Figma", category: "Design", budget: "$600", actual: "$590", variance: "-$10", over: false),
        BudgetRow(vendor: "Datadog Logs", category: "Observability", budget: "$1,500", actual: "$2,140", variance: "+$640", over: true),
    ]
    var memoText: String = ""
    override var isFlipped: Bool { true }

    func rowRectInView(_ idx: Int) -> NSRect {
        let y = 108 + CGFloat(idx) * 60
        return NSRect(x: 20, y: y, width: bounds.width - 40, height: 50)
    }

    override func draw(_ dirtyRect: NSRect) {
        super.draw(dirtyRect)
        NSColor(calibratedRed: 0.048, green: 0.060, blue: 0.092, alpha: 1.0).setFill()
        NSBezierPath(roundedRect: bounds, xRadius: 14, yRadius: 14).fill()

        NSString(string: "Q4 SAAS & AI SPEND AUDIT · LIVE SCREEN").draw(at: NSPoint(x: 26, y: 20), withAttributes: [
            .font: NSFont.monospacedSystemFont(ofSize: 13.5, weight: .bold),
            .foregroundColor: NSColor(calibratedRed: 0.36, green: 0.90, blue: 1.0, alpha: 1.0),
        ])
        NSString(string: "BUDGET: $13,800   ACTUAL: $17,310").draw(at: NSPoint(x: bounds.width - 310, y: 21), withAttributes: [
            .font: NSFont.monospacedSystemFont(ofSize: 12, weight: .semibold),
            .foregroundColor: NSColor(calibratedRed: 0.72, green: 0.80, blue: 0.94, alpha: 0.92),
        ])

        let colX: [CGFloat] = [36, 260, 420, 560, 690]
        let heads = ["VENDOR", "CATEGORY", "BUDGET", "ACTUAL", "VARIANCE"]
        for (i, h) in heads.enumerated() {
            NSString(string: h).draw(at: NSPoint(x: colX[i], y: 74), withAttributes: [
                .font: NSFont.monospacedSystemFont(ofSize: 11, weight: .semibold),
                .foregroundColor: NSColor(calibratedRed: 0.54, green: 0.64, blue: 0.80, alpha: 1.0),
            ])
        }

        for (idx, row) in rows.enumerated() {
            let r = rowRectInView(idx)
            let fill = row.over
                ? NSColor(calibratedRed: 0.14, green: 0.08, blue: 0.10, alpha: 0.92)
                : NSColor(calibratedRed: 0.08, green: 0.11, blue: 0.16, alpha: 0.92)
            fill.setFill()
            NSBezierPath(roundedRect: r, xRadius: 9, yRadius: 9).fill()
            let border = row.over
                ? NSColor(calibratedRed: 0.48, green: 0.20, blue: 0.24, alpha: 0.85)
                : NSColor(calibratedRed: 0.18, green: 0.26, blue: 0.36, alpha: 0.70)
            border.setStroke()
            NSBezierPath(roundedRect: r, xRadius: 9, yRadius: 9).stroke()

            let textY = r.minY + 14
            NSString(string: row.vendor).draw(at: NSPoint(x: colX[0], y: textY), withAttributes: [
                .font: NSFont.systemFont(ofSize: 14.5, weight: .semibold),
                .foregroundColor: NSColor.white,
            ])
            NSString(string: row.category).draw(at: NSPoint(x: colX[1], y: textY + 1), withAttributes: [
                .font: NSFont.systemFont(ofSize: 13, weight: .regular),
                .foregroundColor: NSColor(calibratedRed: 0.68, green: 0.76, blue: 0.88, alpha: 1.0),
            ])
            NSString(string: row.budget).draw(at: NSPoint(x: colX[2], y: textY), withAttributes: [
                .font: NSFont.monospacedDigitSystemFont(ofSize: 14, weight: .medium),
                .foregroundColor: NSColor(calibratedRed: 0.78, green: 0.85, blue: 0.96, alpha: 1.0),
            ])
            NSString(string: row.actual).draw(at: NSPoint(x: colX[3], y: textY), withAttributes: [
                .font: NSFont.monospacedDigitSystemFont(ofSize: 14.5, weight: .bold),
                .foregroundColor: row.over ? NSColor(calibratedRed: 1.0, green: 0.56, blue: 0.58, alpha: 1.0) : NSColor.white,
            ])
            NSString(string: row.variance).draw(at: NSPoint(x: colX[4], y: textY), withAttributes: [
                .font: NSFont.monospacedDigitSystemFont(ofSize: 14, weight: .bold),
                .foregroundColor: row.over ? NSColor(calibratedRed: 1.0, green: 0.34, blue: 0.38, alpha: 1.0) : NSColor(calibratedRed: 0.28, green: 0.92, blue: 0.66, alpha: 1.0),
            ])
        }

        // Executive Memo Card at bottom
        if !memoText.isEmpty {
            let mRect = NSRect(x: 20, y: 424, width: bounds.width - 40, height: 112)
            NSColor(calibratedRed: 0.06, green: 0.14, blue: 0.13, alpha: 0.96).setFill()
            NSBezierPath(roundedRect: mRect, xRadius: 10, yRadius: 10).fill()
            NSColor(calibratedRed: 0.20, green: 0.90, blue: 0.66, alpha: 0.90).setStroke()
            let mb = NSBezierPath(roundedRect: mRect, xRadius: 10, yRadius: 10)
            mb.lineWidth = 1.6
            mb.stroke()

            NSString(string: "AI AUDIT SUMMARY · VERIFIED ON CALCULATOR").draw(at: NSPoint(x: 36, y: 438), withAttributes: [
                .font: NSFont.monospacedSystemFont(ofSize: 11, weight: .bold),
                .foregroundColor: NSColor(calibratedRed: 0.26, green: 0.96, blue: 0.72, alpha: 1.0),
            ])
            NSString(string: memoText).draw(in: NSRect(x: 36, y: 462, width: bounds.width - 76, height: 64), withAttributes: [
                .font: NSFont.systemFont(ofSize: 13.5, weight: .medium),
                .foregroundColor: NSColor.white,
            ])
        }
    }
}

final class ShowcaseController: NSObject {
    let window: NSWindow
    let clockView = VectorClockCanvas()
    let budgetView = BudgetAuditView()
    let stateFile = URL(fileURLWithPath: NSTemporaryDirectory()).appendingPathComponent("skydive_showcase_state.json")
    let cmdFile = URL(fileURLWithPath: NSTemporaryDirectory()).appendingPathComponent("skydive_showcase_cmd.json")
    var mode = "clock"
    private var timer: Timer?

    override init() {
        let rect = NSRect(x: 38, y: 292, width: 856, height: 604)
        window = NSWindow(
            contentRect: rect,
            styleMask: [.titled, .closable, .resizable],
            backing: .buffered,
            defer: false
        )
        window.title = "MLXLocalSkydive — Live Workspace"
        window.appearance = NSAppearance(named: .darkAqua)
        window.backgroundColor = NSColor(calibratedRed: 0.04, green: 0.05, blue: 0.08, alpha: 1.0)
        super.init()

        let inner = NSRect(x: 16, y: 16, width: rect.width - 32, height: rect.height - 32)
        for v in [clockView, budgetView] {
            v.frame = inner
            v.autoresizingMask = [.width, .height]
            window.contentView?.addSubview(v)
        }
        clockView.onUpdate = { [weak self] in self?.writeState() }
        setMode("clock")
        window.makeKeyAndOrderFront(nil)
        window.orderFrontRegardless()

        timer = Timer.scheduledTimer(withTimeInterval: 0.08, repeats: true) { [weak self] _ in
            self?.pollCommands()
        }
    }

    func setMode(_ m: String) {
        mode = m
        clockView.isHidden = m != "clock"
        budgetView.isHidden = m != "budget"
        writeState()
    }

    func writeState() {
        let wf = window.frame
        let screenH = NSScreen.main?.frame.height ?? 982
        let qx = wf.origin.x + 16
        let qy = screenH - (wf.origin.y + wf.size.height - 44)
        let qw = wf.size.width - 32
        let qh = wf.size.height - 60

        var rowRects: [[String: Any]] = []
        for (i, row) in budgetView.rows.enumerated() {
            let rr = budgetView.rowRectInView(i)
            rowRects.append([
                "idx": i,
                "vendor": row.vendor,
                "over": row.over,
                "variance": row.variance,
                "rect": [Int(qx + rr.minX), Int(qy + rr.minY), Int(rr.width), Int(rr.height)],
            ])
        }

        let payload: [String: Any] = [
            "mode": mode,
            "canvas_rect": [Int(qx), Int(qy), Int(qw), Int(qh)],
            "strokes": clockView.strokes.count,
            "budget_rows": rowRects,
        ]
        if let d = try? JSONSerialization.data(withJSONObject: payload, options: [.prettyPrinted]) {
            try? d.write(to: stateFile)
        }
    }

    func pollCommands() {
        guard let data = try? Data(contentsOf: cmdFile),
              let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return }
        try? FileManager.default.removeItem(at: cmdFile)
        if let m = obj["mode"] as? String { setMode(m) }
        if obj["clear_clock"] as? Bool == true {
            clockView.strokes.removeAll()
            clockView.timeLabel = ""
            clockView.needsDisplay = true
        }
        if let tag = obj["clock_status"] as? String {
            clockView.statusTag = tag
            clockView.needsDisplay = true
        }
        if let lbl = obj["clock_time_label"] as? String {
            clockView.timeLabel = lbl
            clockView.needsDisplay = true
        }
        if let memo = obj["memo"] as? String {
            budgetView.memoText = memo
            budgetView.needsDisplay = true
        }
        writeState()
    }
}

let app = NSApplication.shared
app.setActivationPolicy(.regular)
let ctrl = ShowcaseController()
app.activate(ignoringOtherApps: true)
app.run()
