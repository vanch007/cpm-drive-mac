import AppKit
import Foundation

// Generates a crisp Dark-Mode Retina app iconset for MLXLocalSkydive.app
let outDir = CommandLine.arguments.count > 1 ? CommandLine.arguments[1] : "AppIcon.iconset"
try? FileManager.default.createDirectory(atPath: outDir, withIntermediateDirectories: true)

func renderIcon(px: Int) -> Data? {
    let rep = NSBitmapImageRep(
        bitmapDataPlanes: nil,
        pixelsWide: px,
        pixelsHigh: px,
        bitsPerSample: 8,
        samplesPerPixel: 4,
        hasAlpha: true,
        isPlanar: false,
        colorSpaceName: .calibratedRGB,
        bytesPerRow: 0,
        bitsPerPixel: 0
    )!
    NSGraphicsContext.saveGraphicsState()
    NSGraphicsContext.current = NSGraphicsContext(bitmapImageRep: rep)

    let s = CGFloat(px)
    let rect = NSRect(x: s * 0.04, y: s * 0.04, width: s * 0.92, height: s * 0.92)
    let bgPath = NSBezierPath(roundedRect: rect, xRadius: s * 0.22, yRadius: s * 0.22)
    let grad = NSGradient(colors: [
        NSColor(calibratedRed: 0.05, green: 0.07, blue: 0.12, alpha: 1.0),
        NSColor(calibratedRed: 0.08, green: 0.12, blue: 0.21, alpha: 1.0),
    ])!
    grad.draw(in: bgPath, angle: -55)

    // Subtle border ring
    NSColor(calibratedRed: 0.24, green: 0.78, blue: 0.94, alpha: 0.65).setStroke()
    bgPath.lineWidth = max(1.5, s * 0.018)
    bgPath.stroke()

    // Dual-brain orbital rings (Audio cyan + Vision emerald)
    let center = NSPoint(x: s * 0.5, y: s * 0.5)
    let r = s * 0.26
    let leftOrbit = NSBezierPath(ovalIn: NSRect(x: center.x - r * 1.15, y: center.y - r * 0.85, width: r * 1.65, height: r * 1.65))
    NSColor(calibratedRed: 0.22, green: 0.85, blue: 0.98, alpha: 0.92).setStroke()
    leftOrbit.lineWidth = max(2.0, s * 0.045)
    leftOrbit.stroke()

    let rightOrbit = NSBezierPath(ovalIn: NSRect(x: center.x - r * 0.5, y: center.y - r * 0.85, width: r * 1.65, height: r * 1.65))
    NSColor(calibratedRed: 0.22, green: 0.94, blue: 0.68, alpha: 0.92).setStroke()
    rightOrbit.lineWidth = max(2.0, s * 0.045)
    rightOrbit.stroke()

    // Center downward chevron ("Skydive")
    let chev = NSBezierPath()
    chev.move(to: NSPoint(x: s * 0.36, y: s * 0.54))
    chev.line(to: NSPoint(x: s * 0.50, y: s * 0.39))
    chev.line(to: NSPoint(x: s * 0.64, y: s * 0.54))
    chev.lineCapStyle = .round
    chev.lineJoinStyle = .round
    chev.lineWidth = max(2.0, s * 0.055)
    NSColor.white.setStroke()
    chev.stroke()

    NSGraphicsContext.restoreGraphicsState()
    return rep.representation(using: .png, properties: [:])
}

let sizes: [(String, Int)] = [
    ("icon_16x16.png", 16),
    ("icon_16x16@2x.png", 32),
    ("icon_32x32.png", 32),
    ("icon_32x32@2x.png", 64),
    ("icon_128x128.png", 128),
    ("icon_128x128@2x.png", 256),
    ("icon_256x256.png", 256),
    ("icon_256x256@2x.png", 512),
    ("icon_512x512.png", 512),
    ("icon_512x512@2x.png", 1024),
]

for (name, px) in sizes {
    if let data = renderIcon(px: px) {
        let path = (outDir as NSString).appendingPathComponent(name)
        try? data.write(to: URL(fileURLWithPath: path))
    }
}
