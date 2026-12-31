import AVFoundation
import Foundation

/// Continuous hands-free microphone listener with lightweight RMS VAD + echo-safe barge-in.
final class MicRecorder {
    private let engine = AVAudioEngine()
    private let lock = NSLock()
    private let sampleRate: Int = 16000
    private let preRollMaxSamples: Int = 5600      // 0.35 s @ 16 kHz
    private let minUtteranceSamples: Int = 7200    // 0.45 s minimum speech
    private let maxUtteranceSamples: Int = 192000  // 12.0 s safety cap

    private var running = false
    private var muted = false
    private var ttsSpeaking = false

    // VAD state (guarded by lock)
    private var inSpeech = false
    private var voicedSamples = 0
    private var silenceSamples = 0
    private var preRoll: [Int16] = []
    private var utterance: [Int16] = []

    var onLevel: ((CGFloat) -> Void)?
    var onStatus: ((String) -> Void)?
    var onSpeechStart: ((Bool) -> Void)?     // passes isBargeIn
    var onUtterance: ((String) -> Void)?     // base64 16kHz mono Int16 PCM
    var onMuteChanged: ((Bool) -> Void)?

    var isRunning: Bool { running }
    var isMuted: Bool { muted }
    var isHearingSpeech: Bool {
        lock.lock()
        let v = inSpeech
        lock.unlock()
        return v
    }

    func setTTSSpeaking(_ speaking: Bool) {
        lock.lock()
        ttsSpeaking = speaking
        lock.unlock()
    }

    func setMuted(_ newMuted: Bool) {
        lock.lock()
        muted = newMuted
        if newMuted {
            inSpeech = false
            voicedSamples = 0
            silenceSamples = 0
            utterance.removeAll(keepingCapacity: false)
            preRoll.removeAll(keepingCapacity: false)
        }
        lock.unlock()
        DispatchQueue.main.async {
            self.onMuteChanged?(newMuted)
            self.onStatus?(newMuted ? "Microphone muted — press ⌥Space to resume" : "Mic live — just speak naturally")
        }
    }

    func toggleMute() {
        if !running && !muted {
            startContinuous()
            return
        }
        setMuted(!muted)
    }

    func startContinuous() {
        guard !running else { return }
        switch AVCaptureDevice.authorizationStatus(for: .audio) {
        case .authorized:
            beginEngine()
        case .notDetermined:
            AVCaptureDevice.requestAccess(for: .audio) { [weak self] granted in
                DispatchQueue.main.async {
                    if granted {
                        self?.beginEngine()
                    } else {
                        self?.onStatus?("Mic permission required — enable in System Settings")
                    }
                }
            }
        default:
            onStatus?("Mic permission required — enable in System Settings")
        }
    }

    func stopContinuous() {
        guard running else { return }
        engine.inputNode.removeTap(onBus: 0)
        engine.stop()
        running = false
        lock.lock()
        inSpeech = false
        voicedSamples = 0
        silenceSamples = 0
        preRoll.removeAll(keepingCapacity: false)
        utterance.removeAll(keepingCapacity: false)
        lock.unlock()
    }

    private func beginEngine() {
        let inputNode = engine.inputNode
        let hwFormat = inputNode.outputFormat(forBus: 0)
        guard hwFormat.sampleRate > 0 else {
            onStatus?("No microphone input detected")
            return
        }
        guard let targetFormat = AVAudioFormat(
            commonFormat: .pcmFormatInt16,
            sampleRate: Double(sampleRate),
            channels: 1,
            interleaved: true
        ) else {
            onStatus?("Audio format setup failed")
            return
        }
        guard let converter = AVAudioConverter(from: hwFormat, to: targetFormat) else {
            onStatus?("Audio converter unavailable")
            return
        }

        lock.lock()
        preRoll.removeAll(keepingCapacity: true)
        utterance.removeAll(keepingCapacity: true)
        inSpeech = false
        voicedSamples = 0
        silenceSamples = 0
        lock.unlock()

        inputNode.removeTap(onBus: 0)
        inputNode.installTap(onBus: 0, bufferSize: 1024, format: hwFormat) { [weak self] buffer, _ in
            guard let self = self else { return }
            let ratio = targetFormat.sampleRate / hwFormat.sampleRate
            let outFrames = max(1, AVAudioFrameCount(Double(buffer.frameLength) * ratio))
            guard let outBuf = AVAudioPCMBuffer(pcmFormat: targetFormat, frameCapacity: outFrames) else { return }

            var error: NSError?
            var consumed = false
            converter.convert(to: outBuf, error: &error) { _, outStatus in
                if consumed {
                    outStatus.pointee = .noDataNow
                    return nil
                }
                consumed = true
                outStatus.pointee = .haveData
                return buffer
            }

            guard error == nil, let ch = outBuf.int16ChannelData else { return }
            let count = Int(outBuf.frameLength)
            if count <= 0 { return }
            let ptr = ch[0]
            var sumSq: Double = 0
            var chunk = [Int16](repeating: 0, count: count)
            for i in 0..<count {
                let s = ptr[i]
                chunk[i] = s
                let f = Double(s) / 32768.0
                sumSq += f * f
            }
            let rms = sqrt(sumSq / Double(count))
            self.processVADChunk(chunk: chunk, rms: rms)
        }

        do {
            engine.prepare()
            try engine.start()
            running = true
            onMuteChanged?(muted)
            onStatus?("Mic live — listening continuously")
        } catch {
            inputNode.removeTap(onBus: 0)
            running = false
            onStatus?("Mic start failed: \(error.localizedDescription)")
        }
    }

    private func processVADChunk(chunk: [Int16], rms: Double) {
        var emitSpeechStart: Bool? = nil
        var emitUtterance: String? = nil
        let uiLevel: CGFloat

        lock.lock()
        let isMutedNow = muted
        if isMutedNow {
            lock.unlock()
            DispatchQueue.main.async { self.onLevel?(0.05) }
            return
        }

        let isTTS = ttsSpeaking
        let onsetThreshold = isTTS ? 0.070 : 0.022
        let onsetMinSamples = isTTS ? 2880 : 1920   // 180 ms barge-in / 120 ms normal
        let silenceThreshold = 0.015
        let silenceEndSamples = 14400               // 0.90 s trailing silence

        uiLevel = CGFloat(min(1.0, max(0.06, rms * 8.0)))

        if !inSpeech {
            // Maintain rolling pre-roll buffer so initial consonant is never clipped.
            preRoll.append(contentsOf: chunk)
            if preRoll.count > preRollMaxSamples {
                preRoll.removeFirst(preRoll.count - preRollMaxSamples)
            }
            if rms >= onsetThreshold {
                voicedSamples += chunk.count
                if voicedSamples >= onsetMinSamples {
                    inSpeech = true
                    silenceSamples = 0
                    utterance.removeAll(keepingCapacity: true)
                    utterance.append(contentsOf: preRoll)
                    preRoll.removeAll(keepingCapacity: true)
                    emitSpeechStart = isTTS
                }
            } else {
                voicedSamples = max(0, voicedSamples - chunk.count / 2)
            }
        } else {
            utterance.append(contentsOf: chunk)
            if rms < silenceThreshold {
                silenceSamples += chunk.count
            } else {
                silenceSamples = 0
            }

            if silenceSamples >= silenceEndSamples || utterance.count >= maxUtteranceSamples {
                let captured = utterance
                utterance.removeAll(keepingCapacity: false)
                inSpeech = false
                voicedSamples = 0
                silenceSamples = 0
                if captured.count >= minUtteranceSamples {
                    let data = captured.withUnsafeBufferPointer { Data(buffer: $0) }
                    emitUtterance = data.base64EncodedString()
                }
            }
        }
        lock.unlock()

        DispatchQueue.main.async {
            self.onLevel?(uiLevel)
            if let bargeIn = emitSpeechStart {
                self.onSpeechStart?(bargeIn)
            }
            if let b64 = emitUtterance {
                self.onUtterance?(b64)
            }
        }
    }
}
