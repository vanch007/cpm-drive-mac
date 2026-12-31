import AppKit
import CoreGraphics
import CoreImage
import CoreMedia
import CoreVideo
import Foundation
import ImageIO
import ScreenCaptureKit
import UniformTypeIdentifiers

/// Dual-purpose ScreenCaptureKit stream (v3.3):
/// 1) Channel B computer-audio capture (16 kHz mono float32, excludes self TTS voice)
///    using two-step `bufferListSizeNeededOut` to avoid CoreMedia `-12737`!
/// 2) True 1.0 FPS GPU video frame capture (<=768px wide, JPEG via CIContext) with
///    compositor-level exclusion of all 14 password managers + MLXLocalSkydive HUD.
final class SystemAudioCapture: NSObject, SCStreamOutput, SCStreamDelegate {
    private let lock = NSLock()
    private let queue = DispatchQueue(label: "com.vanchye.skydive.sysaudio", qos: .userInitiated)
    private let ciContext = CIContext(options: [.useSoftwareRenderer: false])

    private let targetSampleRate: Int = 16000
    private let chunkSamples: Int = 64000  // 4.0s window @ 16 kHz (passive co-watch ASR)
    private let liveChunkSamples: Int = 16000  // 1.0s window @ 16 kHz (native direct interpreter mode)
    private var buffer: [Float] = []
    private var liveBuffer: [Float] = []
    private var _liveStreamEnabled: Bool = false

    private var stream: SCStream?
    private var _running = false
    private var _latestRMS: Float = 0.0
    private var _lastAudioAt: TimeInterval = 0.0
    private var _lastHeartbeatAt: TimeInterval = 0.0
    private var _audioCallbacks: Int = 0
    private var _framesCaptured: Int = 0
    private var _latestFrameB64: String? = nil

    private let vaultAndSelfBundleIDs: Set<String> = [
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
        "com.vanchye.mlx-local-skydive",
    ]

    var onSystemAudioChunk: ((String, Float) -> Void)?        // (base64 float32 16kHz mono, chunkRMS)
    var onSystemAudioLiveFrame: ((String, Float) -> Void)?    // (1.0s base64 float32 16kHz mono, rms)
    var onHeartbeat: ((Int, Int, Float) -> Void)?              // (audioCallbacks, framesCaptured, latestRMS)
    var onStatus: ((String) -> Void)?
    var onCaptureStateChanged: ((Bool, String) -> Void)?
    private(set) var lastError: String = ""

    func setLiveStreamEnabled(_ enabled: Bool) {
        lock.lock()
        _liveStreamEnabled = enabled
        liveBuffer.removeAll(keepingCapacity: false)
        lock.unlock()
    }

    var isRunning: Bool {
        lock.lock()
        defer { lock.unlock() }
        return _running
    }

    var latestRMS: Float {
        lock.lock()
        defer { lock.unlock() }
        if ProcessInfo.processInfo.systemUptime - _lastAudioAt > 0.35 {
            return 0.0
        }
        return _latestRMS
    }

    var latestFrameB64: String? {
        lock.lock()
        defer { lock.unlock() }
        return _latestFrameB64
    }

    var framesCaptured: Int {
        lock.lock()
        defer { lock.unlock() }
        return _framesCaptured
    }

    var audioCallbacks: Int {
        lock.lock()
        defer { lock.unlock() }
        return _audioCallbacks
    }

    func start() {
        lock.lock()
        let already = _running
        lock.unlock()
        guard !already else { return }

        guard CGPreflightScreenCaptureAccess() else {
            DispatchQueue.main.async {
                self.onStatus?("System audio & 1fps video waiting for Screen Recording permission")
            }
            return
        }

        Task { [weak self] in
            await self?.startStream()
        }
    }

    private func setRunningState(stream scStream: SCStream) {
        lock.lock()
        stream = scStream
        _running = true
        lastError = ""
        lock.unlock()
    }

    private func setFailedState(errorText: String) {
        lock.lock()
        _running = false
        stream = nil
        lastError = errorText
        lock.unlock()
    }

    private func notifyState(running: Bool, error: String) {
        DispatchQueue.main.async { [weak self] in
            self?.onCaptureStateChanged?(running, error)
            if !running && !error.isEmpty {
                self?.onStatus?("Co-watch capture unavailable: \(error)")
            }
        }
    }

    private func startStream() async {
        do {
            let content = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: false)
            guard let display = content.displays.first else {
                setFailedState(errorText: "No display available for ScreenCaptureKit")
                notifyState(running: false, error: "No display available")
                return
            }

            let excludedWindows = content.windows.filter { win in
                guard let bid = win.owningApplication?.bundleIdentifier else { return false }
                return vaultAndSelfBundleIDs.contains(bid)
            }
            let filter = SCContentFilter(display: display, excludingWindows: excludedWindows)

            let dispW = max(2, display.width)
            let dispH = max(2, display.height)
            let maxW = 768
            let targetW = min(maxW, dispW)
            let rawH = Int(round(Double(dispH) * Double(targetW) / Double(dispW)))
            let evenW = max(2, (targetW / 2) * 2)
            let evenH = max(2, (rawH / 2) * 2)

            let cfg = SCStreamConfiguration()
            cfg.capturesAudio = true
            cfg.excludesCurrentProcessAudio = true
            cfg.sampleRate = targetSampleRate
            cfg.channelCount = 1
            cfg.width = evenW
            cfg.height = evenH
            cfg.minimumFrameInterval = CMTime(value: 1, timescale: 1)  // true 1.0 FPS GPU frames
            cfg.showsCursor = false
            cfg.pixelFormat = kCVPixelFormatType_32BGRA

            let scStream = SCStream(filter: filter, configuration: cfg, delegate: self)
            try scStream.addStreamOutput(self, type: .screen, sampleHandlerQueue: queue)
            try scStream.addStreamOutput(self, type: .audio, sampleHandlerQueue: queue)
            try await scStream.startCapture()

            setRunningState(stream: scStream)
            notifyState(running: true, error: "")
        } catch {
            let msg = error.localizedDescription
            setFailedState(errorText: msg)
            notifyState(running: false, error: msg)
        }
    }

    func stop() {
        lock.lock()
        let sc = stream
        stream = nil
        _running = false
        _latestRMS = 0.0
        _latestFrameB64 = nil
        buffer.removeAll(keepingCapacity: false)
        lock.unlock()

        if let sc = sc {
            Task {
                try? await sc.stopCapture()
            }
        }
    }

    func stream(_ stream: SCStream, didStopWithError error: Error) {
        lock.lock()
        _running = false
        _latestRMS = 0.0
        self.stream = nil
        lastError = error.localizedDescription
        lock.unlock()
    }

    private func handleScreenSample(_ sampleBuffer: CMSampleBuffer) {
        guard CMSampleBufferIsValid(sampleBuffer),
              let pixelBuffer = CMSampleBufferGetImageBuffer(sampleBuffer) else {
            return
        }
        let ciImage = CIImage(cvPixelBuffer: pixelBuffer)
        let extent = ciImage.extent
        guard extent.width > 0, extent.height > 0,
              let cgImage = ciContext.createCGImage(ciImage, from: extent) else {
            return
        }
        let outData = NSMutableData()
        guard let dest = CGImageDestinationCreateWithData(
            outData,
            UTType.jpeg.identifier as CFString,
            1,
            nil
        ) else {
            return
        }
        let opts: CFDictionary = [kCGImageDestinationLossyCompressionQuality: 0.68] as CFDictionary
        CGImageDestinationAddImage(dest, cgImage, opts)
        guard CGImageDestinationFinalize(dest) else { return }
        let b64 = (outData as Data).base64EncodedString()

        lock.lock()
        _latestFrameB64 = b64
        _framesCaptured += 1
        lock.unlock()
    }

    private func handleAudioSample(_ sampleBuffer: CMSampleBuffer) {
        guard CMSampleBufferIsValid(sampleBuffer),
              let fmtDesc = CMSampleBufferGetFormatDescription(sampleBuffer),
              let asbdPtr = CMAudioFormatDescriptionGetStreamBasicDescription(fmtDesc) else {
            return
        }
        let asbd = asbdPtr.pointee
        let numSamples = CMSampleBufferGetNumSamples(sampleBuffer)
        guard numSamples > 0 else { return }

        // Two-step AudioBufferList size query (fixes CoreMedia OSStatus -12737!).
        var ablSize = 0
        let szStatus = CMSampleBufferGetAudioBufferListWithRetainedBlockBuffer(
            sampleBuffer,
            bufferListSizeNeededOut: &ablSize,
            bufferListOut: nil,
            bufferListSize: 0,
            blockBufferAllocator: nil,
            blockBufferMemoryAllocator: nil,
            flags: 0,
            blockBufferOut: nil
        )
        guard szStatus == noErr || ablSize > 0 else { return }

        let allocSize = max(ablSize, MemoryLayout<AudioBufferList>.size)
        let rawList = UnsafeMutableRawPointer.allocate(
            byteCount: allocSize,
            alignment: MemoryLayout<AudioBufferList>.alignment
        )
        defer { rawList.deallocate() }
        let ablPtr = rawList.assumingMemoryBound(to: AudioBufferList.self)

        var blockBuffer: CMBlockBuffer?
        let status = CMSampleBufferGetAudioBufferListWithRetainedBlockBuffer(
            sampleBuffer,
            bufferListSizeNeededOut: nil,
            bufferListOut: ablPtr,
            bufferListSize: allocSize,
            blockBufferAllocator: nil,
            blockBufferMemoryAllocator: nil,
            flags: 0,
            blockBufferOut: &blockBuffer
        )
        guard status == noErr else { return }

        let firstBuf = ablPtr.pointee.mBuffers
        guard let mData = firstBuf.mData, firstBuf.mDataByteSize > 0 else { return }
        let chCount = max(1, Int(firstBuf.mNumberChannels))
        let isFloat = (asbd.mFormatFlags & kAudioFormatFlagIsFloat) != 0
        let bits = Int(asbd.mBitsPerChannel)

        var mono = [Float]()
        mono.reserveCapacity(numSamples)

        if isFloat && bits == 32 {
            let totalFloats = Int(firstBuf.mDataByteSize) / MemoryLayout<Float>.size
            let frames = min(numSamples, totalFloats / chCount)
            let src = mData.assumingMemoryBound(to: Float.self)
            for i in 0..<frames {
                mono.append(max(-1.0, min(1.0, src[i * chCount])))
            }
        } else if !isFloat && bits == 16 {
            let totalInts = Int(firstBuf.mDataByteSize) / MemoryLayout<Int16>.size
            let frames = min(numSamples, totalInts / chCount)
            let src = mData.assumingMemoryBound(to: Int16.self)
            for i in 0..<frames {
                mono.append(max(-1.0, min(1.0, Float(src[i * chCount]) / 32768.0)))
            }
        } else {
            return
        }
        guard !mono.isEmpty else { return }

        var sumSq: Float = 0
        for s in mono { sumSq += s * s }
        let rms = sqrt(sumSq / Float(mono.count))

        var emitB64: String? = nil
        var emitRMS: Float = 0
        var emitLiveB64: String? = nil
        var emitLiveRMS: Float = 0
        var hbTuple: (Int, Int, Float)? = nil
        let now = ProcessInfo.processInfo.systemUptime

        lock.lock()
        _audioCallbacks += 1
        _latestRMS = rms
        _lastAudioAt = now
        if now - _lastHeartbeatAt >= 2.0 {
            _lastHeartbeatAt = now
            hbTuple = (_audioCallbacks, _framesCaptured, rms)
        }
        buffer.append(contentsOf: mono)
        if buffer.count >= chunkSamples {
            let window = Array(buffer.prefix(chunkSamples))
            buffer.removeFirst(chunkSamples)
            var wSumSq: Float = 0
            for s in window { wSumSq += s * s }
            let wRMS = sqrt(wSumSq / Float(window.count))
            if wRMS >= 0.0015 {
                let data = window.withUnsafeBufferPointer { Data(buffer: $0) }
                emitB64 = data.base64EncodedString()
                emitRMS = wRMS
            }
        }
        if _liveStreamEnabled {
            liveBuffer.append(contentsOf: mono)
            if liveBuffer.count >= liveChunkSamples {
                let win = Array(liveBuffer.prefix(liveChunkSamples))
                liveBuffer.removeFirst(liveChunkSamples)
                var lSumSq: Float = 0
                for s in win { lSumSq += s * s }
                emitLiveRMS = sqrt(lSumSq / Float(win.count))
                let data = win.withUnsafeBufferPointer { Data(buffer: $0) }
                emitLiveB64 = data.base64EncodedString()
            }
        }
        lock.unlock()

        if let hb = hbTuple {
            DispatchQueue.main.async {
                self.onHeartbeat?(hb.0, hb.1, hb.2)
            }
        }
        if let b64 = emitB64 {
            DispatchQueue.main.async {
                self.onSystemAudioChunk?(b64, emitRMS)
            }
        }
        if let lb64 = emitLiveB64 {
            DispatchQueue.main.async {
                self.onSystemAudioLiveFrame?(lb64, emitLiveRMS)
            }
        }
    }

    func stream(_ stream: SCStream, didOutputSampleBuffer sampleBuffer: CMSampleBuffer, of outputType: SCStreamOutputType) {
        switch outputType {
        case .audio:
            handleAudioSample(sampleBuffer)
        case .screen:
            handleScreenSample(sampleBuffer)
        @unknown default:
            break
        }
    }
}
