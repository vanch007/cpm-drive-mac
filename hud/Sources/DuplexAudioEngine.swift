import AVFoundation
import Foundation

/// Bidirectional full-duplex AVAudioEngine (v3.1 — CPM-DIVE audio architecture):
/// - Hardware VoiceProcessing AEC on shared input+output engine (with 120s cooldown fallback)
/// - Adaptive noise-floor barge-in detection -> instant cutoff + suspectedBargeIn signaling
/// - Single-track generation-tagged 24 kHz playback (zero dual-track overlap, drops stale chunks)
final class DuplexAudioEngine {
    private var engine = AVAudioEngine()
    private var playerNode = AVAudioPlayerNode()
    private var interpreterMode: Bool = false
    private let lock = NSLock()

    private let inRate: Double = 16000
    private let outRate: Double = 24000
    private let chunkSamples: Int = 16000  // 1.0s cadence for llama-omni-server fc_duplex

    private var outFormat: AVAudioFormat?
    private var inBuffer: [Float] = []
    private var running = false
    private var muted = false

    // AEC state
    private(set) var aecEnabled = false
    private var voiceProcessingFailedAt: Date?
    private let voiceProcessingRetryDelay: TimeInterval = 120.0

    // Single-track generation-tagged playback state
    private var playbackGeneration: UInt64 = 0
    private var activeServerGeneration: Int = -1
    private var interruptedUntilNextGeneration: Bool = false
    private var interruptedAt: Date?
    private var scheduledBuffers: Int = 0
    private(set) var droppedStaleChunks: Int = 0

    // Adaptive noise-floor barge-in & speaker-leakage isolation state (v3.2 co-watching)
    private var ambientNoiseFloor: Float?
    private let speechThreshold: Float = 0.015
    private var voiceChunks: Int = 0
    private var voiceSamples: Int = 0
    private var userSpeaking: Bool = false
    private var acousticLeakGain: Float = 0.25
    private var preRollSamples: [Float] = []
    private let maxPreRollSamples: Int = 4000  // 250ms @ 16 kHz
    private var speechHangoverUntil: TimeInterval = 0.0
    private var wasPassingMicOverMedia: Bool = false
    private(set) var gatingSpeakerEcho: Bool = false

    var systemAudioRMSProvider: (() -> Float)?
    var onLevel: ((CGFloat) -> Void)?
    var onStatus: ((String) -> Void)?
    var onAudioFrame: ((String) -> Void)?          // base64 float32 16kHz mono (1.0s chunk)
    var onMuteChanged: ((Bool) -> Void)?
    var onSpeechActivity: ((Bool, Bool) -> Void)?   // (speaking, bargeIn)
    var onAECChanged: ((Bool) -> Void)?

    var isRunning: Bool { running }
    var isMuted: Bool { muted }

    func start() {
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

    func setMuted(_ newMuted: Bool) {
        var wasSpeaking = false
        lock.lock()
        muted = newMuted
        if newMuted {
            inBuffer.removeAll(keepingCapacity: false)
            wasSpeaking = userSpeaking
            userSpeaking = false
            voiceChunks = 0
            voiceSamples = 0
        }
        lock.unlock()
        DispatchQueue.main.async {
            if wasSpeaking {
                self.onSpeechActivity?(false, false)
            }
            self.onMuteChanged?(newMuted)
            self.onStatus?(newMuted ? "Mic muted — press ⌥Space to resume" : "Full-duplex mic live — just speak naturally")
        }
    }

    func toggleMute() {
        if !running && !muted {
            start()
            return
        }
        setMuted(!muted)
    }

    func setInterpreterMode(_ enabled: Bool) {
        lock.lock()
        interpreterMode = enabled
        lock.unlock()
    }

    private func configureEngineWithAEC() -> Bool {
        engine = AVAudioEngine()
        playerNode = AVAudioPlayerNode()

        let inCooldown: Bool
        if let failedAt = voiceProcessingFailedAt {
            inCooldown = Date().timeIntervalSince(failedAt) < voiceProcessingRetryDelay
        } else {
            inCooldown = false
        }
        guard !inCooldown else { return false }

        do {
            try engine.inputNode.setVoiceProcessingEnabled(true)
            if #available(macOS 14.0, *) {
                engine.inputNode.voiceProcessingOtherAudioDuckingConfiguration =
                    AVAudioVoiceProcessingOtherAudioDuckingConfiguration(
                        enableAdvancedDucking: false,
                        duckingLevel: .min
                    )
            }
            return true
        } catch {
            voiceProcessingFailedAt = Date()
            engine = AVAudioEngine()
            playerNode = AVAudioPlayerNode()
            return false
        }
    }

    private func beginEngine() {
        // 1. Enable hardware VoiceProcessing AEC FIRST so input & output share the echo reference.
        aecEnabled = configureEngineWithAEC()
        let currentAEC = aecEnabled

        // 2. Attach 24 kHz mono float32 streaming player node on the same engine.
        guard let playFmt = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: outRate, channels: 1, interleaved: false) else {
            onStatus?("Output audio format setup failed")
            return
        }
        outFormat = playFmt
        engine.attach(playerNode)
        engine.connect(playerNode, to: engine.mainMixerNode, format: playFmt)

        // 3. Query input format AFTER enabling VoiceProcessing and install microphone tap.
        let inputNode = engine.inputNode
        let hwFormat = inputNode.outputFormat(forBus: 0)
        guard hwFormat.sampleRate > 0 else {
            onStatus?("No microphone input detected")
            return
        }
        guard let targetFmt = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: inRate, channels: 1, interleaved: true),
              let converter = AVAudioConverter(from: hwFormat, to: targetFmt) else {
            onStatus?("Input audio converter unavailable")
            return
        }
        // CoreAudio discrete 9ch (VP) / 3ch mic arrays default channelMap to [-1] (pure silence!).
        // Map channel 0 (processed voice channel) explicitly to mono output.
        if hwFormat.channelCount > 1 {
            converter.channelMap = [0]
        }

        lock.lock()
        inBuffer.removeAll(keepingCapacity: true)
        preRollSamples.removeAll(keepingCapacity: true)
        ambientNoiseFloor = nil
        voiceChunks = 0
        voiceSamples = 0
        userSpeaking = false
        speechHangoverUntil = 0.0
        wasPassingMicOverMedia = false
        gatingSpeakerEcho = false
        scheduledBuffers = 0
        interruptedUntilNextGeneration = false
        activeServerGeneration = -1
        lock.unlock()

        inputNode.removeTap(onBus: 0)
        inputNode.installTap(onBus: 0, bufferSize: 1024, format: hwFormat) { [weak self] buffer, _ in
            guard let self = self else { return }
            let ratio = targetFmt.sampleRate / hwFormat.sampleRate
            let outFrames = max(1, AVAudioFrameCount(Double(buffer.frameLength) * ratio) + 64)
            guard let outBuf = AVAudioPCMBuffer(pcmFormat: targetFmt, frameCapacity: outFrames) else { return }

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

            guard error == nil, let ch = outBuf.floatChannelData else { return }
            let count = Int(outBuf.frameLength)
            if count <= 0 { return }
            let ptr = ch[0]
            var sumSq: Float = 0
            var chunk = [Float](repeating: 0, count: count)
            for i in 0..<count {
                let s = max(-1.0, min(1.0, ptr[i]))
                chunk[i] = s
                sumSq += s * s
            }
            let rms = sqrt(sumSq / Float(count))
            let sysRMS = self.systemAudioRMSProvider?() ?? 0.0
            let mediaPlaying = sysRMS >= 0.002
            let nowUptime = ProcessInfo.processInfo.systemUptime
            let uiLevel = CGFloat(min(1.0, max(0.06, Double(rms) * 14.0)))

            var emitB64: String? = nil
            var speechChange: (Bool, Bool)? = nil
            var needInterrupt = false

            self.lock.lock()
            if !self.muted {
                // Keep 250ms rolling pre-roll so speaking over video never clips the first syllable.
                self.preRollSamples.append(contentsOf: chunk)
                if self.preRollSamples.count > self.maxPreRollSamples {
                    self.preRollSamples.removeFirst(self.preRollSamples.count - self.maxPreRollSamples)
                }

                // Adaptive noise-floor + speaker-leakage + AI playback-aware barge-in detector
                let aiPlaying = self.scheduledBuffers > 0
                let baseFloor = self.ambientNoiseFloor ?? min(rms, 0.06)
                let estimatedLeak = mediaPlaying ? (sysRMS * self.acousticLeakGain) : 0.0
                var dynamicThreshold = max(self.speechThreshold, baseFloor * 2.5 + 0.008)
                if mediaPlaying {
                    dynamicThreshold = max(dynamicThreshold, estimatedLeak * 1.80 + 0.012)
                }
                if aiPlaying {
                    // Higher threshold while AI TTS is playing (even over playing media) so speaker output never self-triggers barge-in.
                    dynamicThreshold = max(dynamicThreshold, 0.036, baseFloor * 4.0 + 0.018)
                }

                if self.ambientNoiseFloor == nil {
                    self.ambientNoiseFloor = min(rms, 0.06)
                }

                let reqChunks = aiPlaying ? 3 : 2
                let reqSamples = aiPlaying ? 4800 : 2400
                if rms >= dynamicThreshold {
                    self.voiceChunks += 1
                    self.voiceSamples += count
                    if self.voiceChunks >= reqChunks && self.voiceSamples >= reqSamples {
                        let newlySpeaking = !self.userSpeaking
                        self.userSpeaking = true
                        self.speechHangoverUntil = nowUptime + 0.85
                        self.voiceChunks = 0
                        self.voiceSamples = 0
                        if newlySpeaking {
                            let didBargeIn = aiPlaying
                            needInterrupt = didBargeIn
                            speechChange = (true, didBargeIn)
                        }
                    }
                } else {
                    self.voiceChunks = 0
                    self.voiceSamples = 0
                    if self.userSpeaking {
                        self.userSpeaking = false
                        self.speechHangoverUntil = nowUptime + 0.85
                        speechChange = (false, false)
                    }
                    if mediaPlaying && sysRMS > 0.005 {
                        // Learn real MacBook speaker-to-mic acoustic coupling (tiny on headphones!)
                        let obsGain = rms / sysRMS
                        self.acousticLeakGain = max(0.04, min(0.70, self.acousticLeakGain * 0.96 + obsGain * 0.04))
                    } else if let floor = self.ambientNoiseFloor {
                        self.ambientNoiseFloor = floor * 0.85 + rms * 0.15
                    }
                }

                // Channel separation: when computer media plays and user is silent, mute ONLY mic-echo
                // sent to MiniCPM-o 5.5 so video soundtrack NEVER masquerades as user commands.
                if !mediaPlaying {
                    self.gatingSpeakerEcho = false
                    self.wasPassingMicOverMedia = false
                    self.inBuffer.append(contentsOf: chunk)
                } else {
                    let passThrough = self.userSpeaking || rms >= dynamicThreshold || nowUptime < self.speechHangoverUntil
                    if passThrough {
                        if !self.wasPassingMicOverMedia && !self.preRollSamples.isEmpty {
                            // Splice pre-roll right before the current chunk
                            let leadCount = max(0, self.preRollSamples.count - chunk.count)
                            if leadCount > 0 {
                                self.inBuffer.append(contentsOf: self.preRollSamples.prefix(leadCount))
                            }
                        }
                        self.wasPassingMicOverMedia = true
                        self.gatingSpeakerEcho = false
                        self.inBuffer.append(contentsOf: chunk)
                    } else {
                        self.wasPassingMicOverMedia = false
                        self.gatingSpeakerEcho = true
                        self.inBuffer.append(contentsOf: [Float](repeating: 0, count: chunk.count))
                    }
                }

                if self.inBuffer.count >= self.chunkSamples {
                    let frame = Array(self.inBuffer.prefix(self.chunkSamples))
                    self.inBuffer.removeFirst(self.chunkSamples)
                    let data = frame.withUnsafeBufferPointer { Data(buffer: $0) }
                    emitB64 = data.base64EncodedString()
                }
            }
            self.lock.unlock()

            DispatchQueue.main.async {
                if needInterrupt {
                    self.interruptPlayback()
                }
                if let sc = speechChange {
                    self.onSpeechActivity?(sc.0, sc.1)
                }
                self.onLevel?(uiLevel)
                if let b64 = emitB64 {
                    self.onAudioFrame?(b64)
                }
            }
        }

        do {
            engine.prepare()
            try engine.start()
            playerNode.play()
            running = true
            onAECChanged?(currentAEC)
            onMuteChanged?(muted)
            onStatus?(currentAEC ? "Full-duplex mic live (AEC ON) — waiting for MiniCPM-o 5.5…" : "Full-duplex mic live — waiting for MiniCPM-o 5.5…")
        } catch {
            inputNode.removeTap(onBus: 0)
            running = false
            // Retry once without VoiceProcessing AEC if hardware VP failed at start time.
            if currentAEC {
                voiceProcessingFailedAt = Date()
                aecEnabled = false
                onAECChanged?(false)
                beginEngine()
                return
            }
            onStatus?("AudioEngine start failed: \(error.localizedDescription)")
        }
    }

    func playStreamingChunk(float32Base64: String, serverGeneration: Int = 0) {
        guard running, let fmt = outFormat, !float32Base64.isEmpty,
              let data = Data(base64Encoded: float32Base64), data.count >= 4 else { return }

        var shouldResetPlayer = false
        var needJitterLeadIn = false
        var localGen: UInt64 = 0
        lock.lock()
        let now = Date()
        if interruptedUntilNextGeneration {
            if serverGeneration > activeServerGeneration {
                interruptedUntilNextGeneration = false
                interruptedAt = nil
                activeServerGeneration = serverGeneration
                shouldResetPlayer = true
            } else if let t = interruptedAt, now.timeIntervalSince(t) >= 0.65 {
                // Fail-open after 650ms so an unbumped fc_duplex generation can never permanently mute TTS.
                interruptedUntilNextGeneration = false
                interruptedAt = nil
                activeServerGeneration = serverGeneration
                shouldResetPlayer = (scheduledBuffers > 0)
            } else {
                droppedStaleChunks += 1
                lock.unlock()
                return
            }
        } else if serverGeneration > activeServerGeneration {
            // Queue smoothly behind any finishing utterance tail (NEVER stop/reset on normal turn advance).
            activeServerGeneration = serverGeneration
        } else if serverGeneration < activeServerGeneration {
            if let t = interruptedAt, now.timeIntervalSince(t) < 1.0 {
                droppedStaleChunks += 1
                lock.unlock()
                return
            }
            // Bridge reconnect reset server generation — re-sync instead of muting forever.
            activeServerGeneration = serverGeneration
            shouldResetPlayer = (scheduledBuffers > 0)
        }
        if shouldResetPlayer || (interpreterMode && scheduledBuffers >= 3) {
            shouldResetPlayer = true
            playbackGeneration &+= 1
            scheduledBuffers = 0
        }
        needJitterLeadIn = !interpreterMode && ((scheduledBuffers == 0) || shouldResetPlayer)
        localGen = playbackGeneration
        scheduledBuffers += 1
        lock.unlock()

        if shouldResetPlayer {
            playerNode.stop()
            playerNode.reset()
        }

        let frameCount = data.count / MemoryLayout<Float>.size
        guard frameCount > 0,
              let pcmBuf = AVAudioPCMBuffer(pcmFormat: fmt, frameCapacity: AVAudioFrameCount(frameCount)),
              let dst = pcmBuf.floatChannelData else {
            lock.lock()
            if playbackGeneration == localGen && scheduledBuffers > 0 { scheduledBuffers -= 1 }
            lock.unlock()
            return
        }
        pcmBuf.frameLength = AVAudioFrameCount(frameCount)
        data.withUnsafeBytes { raw in
            guard let src = raw.bindMemory(to: Float.self).baseAddress else { return }
            dst[0].update(from: src, count: frameCount)
        }
        if !playerNode.isPlaying {
            playerNode.play()
        }
        if needJitterLeadIn {
            // 60 ms silent pre-buffer absorbs 20-30 ms inter-chunk T2W arrival jitter at 1.0x native rate.
            let leadInFrames: AVAudioFrameCount = 1440
            if let leadInBuf = AVAudioPCMBuffer(pcmFormat: fmt, frameCapacity: leadInFrames),
               let leadDst = leadInBuf.floatChannelData {
                leadInBuf.frameLength = leadInFrames
                leadDst[0].initialize(repeating: 0, count: Int(leadInFrames))
                playerNode.scheduleBuffer(leadInBuf)
            }
        }
        playerNode.scheduleBuffer(pcmBuf, completionCallbackType: .dataPlayedBack) { [weak self] _ in
            guard let self = self else { return }
            self.lock.lock()
            if self.playbackGeneration == localGen && self.scheduledBuffers > 0 {
                self.scheduledBuffers -= 1
            }
            self.lock.unlock()
        }
    }

    /// Immediately flush any queued playback tail without arming the 650ms barge-in drop gate.
    func clearPlaybackQueue() {
        lock.lock()
        playbackGeneration &+= 1
        scheduledBuffers = 0
        interruptedUntilNextGeneration = false
        interruptedAt = nil
        lock.unlock()

        guard running else { return }
        playerNode.stop()
        playerNode.reset()
        playerNode.play()
    }

    func interruptPlayback() {
        lock.lock()
        playbackGeneration &+= 1
        interruptedUntilNextGeneration = true
        interruptedAt = Date()
        scheduledBuffers = 0
        lock.unlock()

        guard running else { return }
        playerNode.stop()
        playerNode.reset()
        playerNode.play()
    }

    func stop() {
        guard running else { return }
        playerNode.stop()
        engine.inputNode.removeTap(onBus: 0)
        engine.stop()
        running = false
        lock.lock()
        inBuffer.removeAll(keepingCapacity: false)
        scheduledBuffers = 0
        userSpeaking = false
        lock.unlock()
    }
}
