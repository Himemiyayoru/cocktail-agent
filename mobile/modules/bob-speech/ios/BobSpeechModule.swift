import AVFoundation
import ExpoModulesCore
import Speech

public final class BobSpeechModule: Module {
  private var session: String?
  private var recognizer: SFSpeechRecognizer?
  private var request: SFSpeechAudioBufferRecognitionRequest?
  private var task: SFSpeechRecognitionTask?
  private var engine: AVAudioEngine?
  private var tapInstalled = false
  private var previousAudio: (AVAudioSession.Category, AVAudioSession.Mode, AVAudioSession.CategoryOptions)?
  private var timeout: DispatchWorkItem?

  public func definition() -> ModuleDefinition {
    Name("BobSpeech")
    Events("onSpeech")

    AsyncFunction("available") { () -> Bool in
      self.localRecognizer() != nil
    }.runOnQueue(.main)

    AsyncFunction("authorize") { (promise: Promise) in
      AVAudioSession.sharedInstance().requestRecordPermission { granted in
        guard granted else { promise.resolve(false); return }
        DispatchQueue.main.async {
          SFSpeechRecognizer.requestAuthorization { status in
            promise.resolve(status == .authorized)
          }
        }
      }
    }.runOnQueue(.main)

    AsyncFunction("start") { (id: String) in
      self.startDictation(id)
    }.runOnQueue(.main)

    AsyncFunction("stop") { (id: String) in
      if self.session == id {
        self.stopMicrophone()
        self.request?.endAudio()
      }
    }.runOnQueue(.main)

    AsyncFunction("cancel") { (id: String) in
      if self.session == id { self.releaseSession() }
    }.runOnQueue(.main)

    OnAppEntersBackground { DispatchQueue.main.async { self.releaseSession() } }
    OnDestroy { DispatchQueue.main.async { self.releaseSession() } }
  }

  private func localRecognizer() -> SFSpeechRecognizer? {
    let locale = Locale(identifier: Locale.preferredLanguages.first ?? Locale.current.identifier)
    guard let local = SFSpeechRecognizer(locale: locale),
          local.supportsOnDeviceRecognition else { return nil }
    return local
  }

  private func startDictation(_ id: String) {
    releaseSession()
    session = id
    guard let local = localRecognizer() else { finish(id, "unavailable"); return }
    let audio = AVAudioSession.sharedInstance()
    guard audio.recordPermission == .granted,
          SFSpeechRecognizer.authorizationStatus() == .authorized else {
      finish(id, "denied")
      return
    }
    let bufferRequest = SFSpeechAudioBufferRecognitionRequest()
    // This flag must be paired with the per-locale capability check above.
    bufferRequest.requiresOnDeviceRecognition = true
    bufferRequest.shouldReportPartialResults = false
    bufferRequest.taskHint = .dictation
    recognizer = local
    request = bufferRequest
    do {
      previousAudio = (audio.category, audio.mode, audio.categoryOptions)
      try audio.setCategory(.record, mode: .measurement)
      try audio.setActive(true)
      guard audio.isInputAvailable else { finish(id, "failed"); return }
      let capture = AVAudioEngine()
      engine = capture
      let input = capture.inputNode
      let format = input.outputFormat(forBus: 0)
      guard format.sampleRate > 0, format.channelCount > 0 else { finish(id, "failed"); return }
      input.installTap(onBus: 0, bufferSize: 1024, format: format) { buffer, _ in
        bufferRequest.append(buffer)
      }
      tapInstalled = true
      task = local.recognitionTask(with: bufferRequest) { [weak self] result, error in
        DispatchQueue.main.async { [weak self] in
          guard let self = self, self.session == id else { return }
          if let result = result, result.isFinal {
            let text = result.bestTranscription.formattedString
            self.finish(id, text.isEmpty ? "empty" : "result", text)
          } else if error != nil {
            self.finish(id, "failed")
          }
        }
      }
      capture.prepare()
      try capture.start()
      let deadline = DispatchWorkItem { [weak self] in self?.finish(id, "timeout") }
      timeout = deadline
      DispatchQueue.main.asyncAfter(deadline: .now() + 60, execute: deadline)
      sendEvent("onSpeech", ["id": id, "kind": "ready"])
    } catch {
      finish(id, "failed")
    }
  }

  private func stopMicrophone() {
    if let capture = engine {
      if capture.isRunning { capture.stop() }
      if tapInstalled { capture.inputNode.removeTap(onBus: 0) }
    }
    tapInstalled = false
    engine = nil
    if let previous = previousAudio {
      let audio = AVAudioSession.sharedInstance()
      try? audio.setActive(false, options: .notifyOthersOnDeactivation)
      try? audio.setCategory(previous.0, mode: previous.1, options: previous.2)
      previousAudio = nil
    }
  }

  private func finish(_ id: String, _ kind: String, _ text: String = "") {
    guard session == id else { return }
    releaseSession()
    sendEvent("onSpeech", ["id": id, "kind": kind, "text": text])
  }

  private func releaseSession() {
    session = nil
    timeout?.cancel()
    timeout = nil
    stopMicrophone()
    task?.cancel()
    task = nil
    request = nil
    recognizer = nil
  }
}
