import AppKit
import Foundation

// Dark-Mode Interactive Workbench for Skydive-Grade Hard Benchmarks & Demos:
//   - Mode "sheet"  : 3-row visual arithmetic exercise table (no hardcoded answers!)
//   - Mode "canvas" : Dark Freeform-style vector drawing canvas recording real CGEvent mouse drags
//   - Mode "2048"   : Real interactive 4x4 2048 game accepting Up/Down/Left/Right key events
// Exposes tiny local HTTP control/telemetry on 127.0.0.1:8789 (read/reset/state).

final class CanvasView: NSView {
    struct Stroke {
        var points: [NSPoint]
        var colorIndex: Int
    }
    var strokes: [Stroke] = []
    var onUpdate: (() -> Void)?
    private var current: Stroke?

    private let palette: [NSColor] = [
        NSColor(calibratedRed: 0.25, green: 0.90, blue: 0.98, alpha: 0.95),
        NSColor(calibratedRed: 0.24, green: 0.94, blue: 0.68, alpha: 0.95),
        NSColor(calibratedRed: 0.99, green: 0.74, blue: 0.26, alpha: 0.95),
        NSColor(calibratedRed: 0.72, green: 0.62, blue: 1.00, alpha: 0.95),
    ]

    override var isFlipped: Bool { true }

    override func mouseDown(with event: NSEvent) {
        let pt = convert(event.locationInWindow, from: nil)
        current = Stroke(points: [pt], colorIndex: strokes.count % palette.count)
        needsDisplay = true
    }

    override func mouseDragged(with event: NSEvent) {
        let pt = convert(event.locationInWindow, from: nil)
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
        NSColor(calibratedRed: 0.055, green: 0.070, blue: 0.105, alpha: 1.0).setFill()
        NSBezierPath(roundedRect: bounds, xRadius: 12, yRadius: 12).fill()

        // Subtle coordinate grid
        NSColor(calibratedRed: 0.18, green: 0.24, blue: 0.34, alpha: 0.38).setStroke()
        let grid = NSBezierPath()
        grid.lineWidth = 1
        var x: CGFloat = 50
        while x < bounds.width {
            grid.move(to: NSPoint(x: x, y: 0))
            grid.line(to: NSPoint(x: x, y: bounds.height))
            x += 50
        }
        var y: CGFloat = 50
        while y < bounds.height {
            grid.move(to: NSPoint(x: 0, y: y))
            grid.line(to: NSPoint(x: bounds.width, y: y))
            y += 50
        }
        grid.stroke()

        // Border
        NSColor(calibratedRed: 0.22, green: 0.32, blue: 0.46, alpha: 0.8).setStroke()
        let bpath = NSBezierPath(roundedRect: bounds.insetBy(dx: 1, dy: 1), xRadius: 12, yRadius: 12)
        bpath.lineWidth = 1.5
        bpath.stroke()

        let all = strokes + (current.map { [$0] } ?? [])
        for st in all where st.points.count >= 2 {
            let path = NSBezierPath()
            path.lineWidth = 3.2
            path.lineCapStyle = .round
            path.lineJoinStyle = .round
            path.move(to: st.points[0])
            for pt in st.points.dropFirst() {
                path.line(to: pt)
            }
            palette[st.colorIndex % palette.count].setStroke()
            path.stroke()
        }

        // Stroke counter badge
        let badge = NSString(string: "CANVAS · \(all.count) STROKES")
        badge.draw(at: NSPoint(x: 14, y: 12), withAttributes: [
            .font: NSFont.monospacedSystemFont(ofSize: 11, weight: .bold),
            .foregroundColor: NSColor(calibratedRed: 0.56, green: 0.72, blue: 0.92, alpha: 0.85),
        ])
    }
}

final class Game2048View: NSView {
    var board: [[Int]] = Array(repeating: Array(repeating: 0, count: 4), count: 4)
    var score: Int = 0
    var moves: Int = 0
    var noOps: Int = 0
    var lastMove: String = "READY"
    var onUpdate: (() -> Void)?

    override var acceptsFirstResponder: Bool { true }
    override var isFlipped: Bool { true }

    override init(frame: NSRect) {
        super.init(frame: frame)
        resetGame()
    }

    required init?(coder: NSCoder) {
        super.init(coder: coder)
        resetGame()
    }

    func resetGame() {
        board = Array(repeating: Array(repeating: 0, count: 4), count: 4)
        score = 0
        moves = 0
        noOps = 0
        lastMove = "READY"
        spawnTile()
        spawnTile()
        needsDisplay = true
        onUpdate?()
    }

    private func spawnTile() {
        var empty: [(Int, Int)] = []
        for r in 0..<4 {
            for c in 0..<4 where board[r][c] == 0 {
                empty.append((r, c))
            }
        }
        guard !empty.isEmpty else { return }
        let pick = empty[Int.random(in: 0..<empty.count)]
        board[pick.0][pick.1] = Int.random(in: 0..<10) == 0 ? 4 : 2
    }

    private func compressAndMerge(_ line: [Int]) -> ([Int], Int) {
        let nonZero = line.filter { $0 != 0 }
        var out: [Int] = []
        var gained = 0
        var i = 0
        while i < nonZero.count {
            if i + 1 < nonZero.count && nonZero[i] == nonZero[i + 1] {
                let v = nonZero[i] * 2
                out.append(v)
                gained += v
                i += 2
            } else {
                out.append(nonZero[i])
                i += 1
            }
        }
        while out.count < 4 { out.append(0) }
        return (out, gained)
    }

    func applyMove(_ dir: String) -> Bool {
        let old = board
        var gainedTotal = 0
        switch dir {
        case "left":
            for r in 0..<4 {
                let (nl, g) = compressAndMerge(board[r])
                board[r] = nl
                gainedTotal += g
            }
        case "right":
            for r in 0..<4 {
                let (nl, g) = compressAndMerge(board[r].reversed())
                board[r] = nl.reversed()
                gainedTotal += g
            }
        case "up":
            for c in 0..<4 {
                let col = (0..<4).map { board[$0][c] }
                let (nl, g) = compressAndMerge(col)
                for r in 0..<4 { board[r][c] = nl[r] }
                gainedTotal += g
            }
        case "down":
            for c in 0..<4 {
                let col = (0..<4).map { board[3 - $0][c] }
                let (nl, g) = compressAndMerge(col)
                for r in 0..<4 { board[3 - r][c] = nl[r] }
                gainedTotal += g
            }
        default:
            return false
        }
        let changed = board != old
        moves += 1
        if changed {
            score += gainedTotal
            lastMove = dir.uppercased()
            spawnTile()
        } else {
            noOps += 1
            lastMove = "\(dir.uppercased()) (NO-OP)"
        }
        needsDisplay = true
        onUpdate?()
        return changed
    }

    override func keyDown(with event: NSEvent) {
        switch event.keyCode {
        case 123: _ = applyMove("left")
        case 124: _ = applyMove("right")
        case 125: _ = applyMove("down")
        case 126: _ = applyMove("up")
        default: super.keyDown(with: event)
        }
    }

    private func tileColor(_ val: Int) -> NSColor {
        switch val {
        case 0: return NSColor(calibratedRed: 0.11, green: 0.14, blue: 0.20, alpha: 1.0)
        case 2: return NSColor(calibratedRed: 0.18, green: 0.25, blue: 0.36, alpha: 1.0)
        case 4: return NSColor(calibratedRed: 0.16, green: 0.34, blue: 0.48, alpha: 1.0)
        case 8: return NSColor(calibratedRed: 0.15, green: 0.48, blue: 0.54, alpha: 1.0)
        case 16: return NSColor(calibratedRed: 0.14, green: 0.58, blue: 0.46, alpha: 1.0)
        case 32: return NSColor(calibratedRed: 0.72, green: 0.46, blue: 0.14, alpha: 1.0)
        case 64: return NSColor(calibratedRed: 0.82, green: 0.32, blue: 0.20, alpha: 1.0)
        default: return NSColor(calibratedRed: 0.56, green: 0.28, blue: 0.84, alpha: 1.0)
        }
    }

    override func draw(_ dirtyRect: NSRect) {
        super.draw(dirtyRect)
        NSColor(calibratedRed: 0.06, green: 0.08, blue: 0.12, alpha: 1.0).setFill()
        NSBezierPath(roundedRect: bounds, xRadius: 14, yRadius: 14).fill()

        let header = NSString(string: "2048 LIVE STRESS TEST   SCORE: \(score)   MOVES: \(moves)   NO-OPS: \(noOps)   LAST: \(lastMove)")
        header.draw(at: NSPoint(x: 22, y: 18), withAttributes: [
            .font: NSFont.monospacedSystemFont(ofSize: 13, weight: .bold),
            .foregroundColor: NSColor(calibratedRed: 0.45, green: 0.90, blue: 0.98, alpha: 1.0),
        ])

        let gridTop: CGFloat = 56
        let gridSize = min(bounds.width - 44, bounds.height - 76)
        let originX = (bounds.width - gridSize) / 2
        let gap: CGFloat = 12
        let cell = (gridSize - gap * 5) / 4

        NSColor(calibratedRed: 0.08, green: 0.10, blue: 0.15, alpha: 1.0).setFill()
        NSBezierPath(roundedRect: NSRect(x: originX, y: gridTop, width: gridSize, height: gridSize), xRadius: 12, yRadius: 12).fill()

        for r in 0..<4 {
            for c in 0..<4 {
                let v = board[r][c]
                let rx = originX + gap + CGFloat(c) * (cell + gap)
                let ry = gridTop + gap + CGFloat(r) * (cell + gap)
                let rect = NSRect(x: rx, y: ry, width: cell, height: cell)
                tileColor(v).setFill()
                NSBezierPath(roundedRect: rect, xRadius: 10, yRadius: 10).fill()
                if v > 0 {
                    let s = NSString(string: "\(v)")
                    let font = NSFont.monospacedDigitSystemFont(ofSize: v >= 100 ? 30 : 38, weight: .bold)
                    let attrs: [NSAttributedString.Key: Any] = [.font: font, .foregroundColor: NSColor.white]
                    let sz = s.size(withAttributes: attrs)
                    s.draw(at: NSPoint(x: rect.midX - sz.width / 2, y: rect.midY - sz.height / 2), withAttributes: attrs)
                }
            }
        }
    }
}

final class SheetView: NSView {
    struct Row {
        let idx: Int
        let expr: String
        var answer: String
    }
    var rows: [Row] = [
        Row(idx: 1, expr: "127 × 36 - 18", answer: ""),
        Row(idx: 2, expr: "47 × 16", answer: ""),
        Row(idx: 3, expr: "284 + 915", answer: ""),
    ]
    override var isFlipped: Bool { true }

    override func draw(_ dirtyRect: NSRect) {
        super.draw(dirtyRect)
        NSColor(calibratedRed: 0.055, green: 0.070, blue: 0.105, alpha: 1.0).setFill()
        NSBezierPath(roundedRect: bounds, xRadius: 12, yRadius: 12).fill()

        NSString(string: "ARITHMETIC WORKSHEET · VISUAL GROUNDING TEST").draw(at: NSPoint(x: 28, y: 24), withAttributes: [
            .font: NSFont.monospacedSystemFont(ofSize: 14, weight: .bold),
            .foregroundColor: NSColor(calibratedRed: 0.45, green: 0.88, blue: 0.99, alpha: 1.0),
        ])

        let colsX: [CGFloat] = [28, 110, 420]
        let headers = ["#", "EXPRESSION", "ANSWER"]
        for (i, h) in headers.enumerated() {
            NSString(string: h).draw(at: NSPoint(x: colsX[i], y: 68), withAttributes: [
                .font: NSFont.monospacedSystemFont(ofSize: 12, weight: .semibold),
                .foregroundColor: NSColor(calibratedRed: 0.56, green: 0.66, blue: 0.82, alpha: 1.0),
            ])
        }

        for (i, row) in rows.enumerated() {
            let y = 104 + CGFloat(i) * 86
            let card = NSRect(x: 24, y: y, width: bounds.width - 48, height: 68)
            NSColor(calibratedRed: 0.09, green: 0.12, blue: 0.18, alpha: 1.0).setFill()
            NSBezierPath(roundedRect: card, xRadius: 10, yRadius: 10).fill()
            NSColor(calibratedRed: 0.22, green: 0.30, blue: 0.44, alpha: 0.8).setStroke()
            NSBezierPath(roundedRect: card, xRadius: 10, yRadius: 10).stroke()

            NSString(string: "\(row.idx)").draw(at: NSPoint(x: colsX[0], y: y + 20), withAttributes: [
                .font: NSFont.monospacedSystemFont(ofSize: 22, weight: .bold),
                .foregroundColor: NSColor(calibratedRed: 0.62, green: 0.72, blue: 0.88, alpha: 1.0),
            ])
            NSString(string: row.expr).draw(at: NSPoint(x: colsX[1], y: y + 20), withAttributes: [
                .font: NSFont.monospacedSystemFont(ofSize: 24, weight: .bold),
                .foregroundColor: NSColor.white,
            ])

            let ansBox = NSRect(x: colsX[2], y: y + 12, width: 220, height: 44)
            NSColor(calibratedRed: 0.04, green: 0.05, blue: 0.09, alpha: 1.0).setFill()
            NSBezierPath(roundedRect: ansBox, xRadius: 8, yRadius: 8).fill()
            let ansTxt = row.answer.isEmpty ? "—" : row.answer
            let ansCol = row.answer.isEmpty
                ? NSColor(calibratedRed: 0.40, green: 0.48, blue: 0.60, alpha: 1.0)
                : NSColor(calibratedRed: 0.26, green: 0.95, blue: 0.70, alpha: 1.0)
            NSString(string: ansTxt).draw(at: NSPoint(x: colsX[2] + 16, y: y + 20), withAttributes: [
                .font: NSFont.monospacedSystemFont(ofSize: 24, weight: .bold),
                .foregroundColor: ansCol,
            ])
        }
    }
}

final class WorkbenchController: NSObject {
    let window: NSWindow
    let sheetView = SheetView()
    let canvasView = CanvasView()
    let gameView = Game2048View()
    let stateFile = URL(fileURLWithPath: NSTemporaryDirectory()).appendingPathComponent("skydive_workbench_state.json")
    let cmdFile = URL(fileURLWithPath: NSTemporaryDirectory()).appendingPathComponent("skydive_workbench_cmd.json")
    var currentMode = "sheet"
    var pollTimer: Timer?

    override init() {
        let winRect = NSRect(x: 36, y: 290, width: 780, height: 610)
        window = NSWindow(
            contentRect: winRect,
            styleMask: [.titled, .closable, .resizable],
            backing: .buffered,
            defer: false
        )
        window.title = "MLXLocalSkydive — Hard Workbench"
        window.appearance = NSAppearance(named: .darkAqua)
        window.backgroundColor = NSColor(calibratedRed: 0.05, green: 0.06, blue: 0.09, alpha: 1.0)

        super.init()
        let content = window.contentView!
        let f = NSRect(x: 16, y: 16, width: winRect.width - 32, height: winRect.height - 32)
        for v in [sheetView, canvasView, gameView] {
            v.frame = f
            v.autoresizingMask = [.width, .height]
            content.addSubview(v)
        }
        canvasView.onUpdate = { [weak self] in self?.writeState() }
        gameView.onUpdate = { [weak self] in self?.writeState() }
        setMode("sheet")
        window.makeKeyAndOrderFront(nil)
        window.orderFrontRegardless()

        pollTimer = Timer.scheduledTimer(withTimeInterval: 0.12, repeats: true) { [weak self] _ in
            self?.checkCommands()
        }
    }

    func setMode(_ mode: String) {
        currentMode = mode
        sheetView.isHidden = mode != "sheet"
        canvasView.isHidden = mode != "canvas"
        gameView.isHidden = mode != "2048"
        if mode == "2048" {
            window.makeFirstResponder(gameView)
        }
        writeState()
    }

    func writeState() {
        let wf = window.frame
        let screenH = NSScreen.main?.frame.height ?? 982
        // Top-left Quartz screen coordinates of the inner canvas/view
        let qx = wf.origin.x + 16
        let qy = screenH - (wf.origin.y + wf.size.height - 28)
        let qw = wf.size.width - 32
        let qh = wf.size.height - 44

        let payload: [String: Any] = [
            "mode": currentMode,
            "canvas_quartz_rect": [Int(qx), Int(qy), Int(qw), Int(qh)],
            "sheet_rows": sheetView.rows.map { ["idx": $0.idx, "expr": $0.expr, "answer": $0.answer] },
            "canvas_strokes": canvasView.strokes.count,
            "game_2048": [
                "board": gameView.board,
                "score": gameView.score,
                "moves": gameView.moves,
                "no_ops": gameView.noOps,
                "last_move": gameView.lastMove,
                "max_tile": gameView.board.flatMap { $0 }.max() ?? 0,
            ],
        ]
        if let data = try? JSONSerialization.data(withJSONObject: payload, options: [.prettyPrinted]) {
            try? data.write(to: stateFile)
        }
    }

    func checkCommands() {
        guard let data = try? Data(contentsOf: cmdFile),
              let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return }
        try? FileManager.default.removeItem(at: cmdFile)
        if let m = obj["mode"] as? String {
            setMode(m)
        }
        if let answers = obj["set_answers"] as? [String] {
            for (i, ans) in answers.enumerated() where i < sheetView.rows.count {
                sheetView.rows[i].answer = ans
            }
            sheetView.needsDisplay = true
        }
        if obj["clear_canvas"] as? Bool == true {
            canvasView.strokes.removeAll()
            canvasView.needsDisplay = true
        }
        if obj["reset_2048"] as? Bool == true {
            gameView.resetGame()
        }
        if let dir = obj["move_2048"] as? String {
            _ = gameView.applyMove(dir)
        }
        writeState()
    }
}

let app = NSApplication.shared
app.setActivationPolicy(.regular)
let ctrl = WorkbenchController()
app.activate(ignoringOtherApps: true)
app.run()
