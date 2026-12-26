package expo.modules.bobspeech

import android.Manifest
import android.content.Intent
import android.content.pm.PackageManager
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.speech.RecognitionListener
import android.speech.RecognizerIntent
import android.speech.SpeechRecognizer
import expo.modules.kotlin.functions.Queues
import expo.modules.kotlin.modules.Module
import expo.modules.kotlin.modules.ModuleDefinition
import java.util.Locale

class BobSpeechModule : Module() {
  private val main = Handler(Looper.getMainLooper())
  private var recognizer: SpeechRecognizer? = null
  private var session: String? = null
  private val timeout = Runnable { session?.let { finish(it, "timeout") } }

  override fun definition() = ModuleDefinition {
    Name("BobSpeech")
    Events("onSpeech")

    AsyncFunction<Boolean>("available") {
      val context = appContext.reactContext
      context != null && Build.VERSION.SDK_INT >= Build.VERSION_CODES.S &&
        SpeechRecognizer.isOnDeviceRecognitionAvailable(context)
    }.runOnQueue(Queues.MAIN)

    AsyncFunction("start") { id: String ->
      startDictation(id)
    }.runOnQueue(Queues.MAIN)

    AsyncFunction("stop") { id: String ->
      if (session == id) {
        runCatching { recognizer?.stopListening() }
          .onFailure { finish(id, "failed") }
      }
      Unit
    }.runOnQueue(Queues.MAIN)

    AsyncFunction("cancel") { id: String ->
      if (session == id) release()
      Unit
    }.runOnQueue(Queues.MAIN)

    OnActivityEntersBackground { main.post { release() } }
    OnDestroy { main.post { release() } }
  }

  private fun startDictation(id: String) {
    release()
    session = id
    try {
      val context = appContext.reactContext
      if (context == null || Build.VERSION.SDK_INT < Build.VERSION_CODES.S ||
        !SpeechRecognizer.isOnDeviceRecognitionAvailable(context)) {
        return finish(id, "unavailable")
      }
      if (context.checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
        return finish(id, "denied")
      }
      // Never choose the default recognizer. The offline preference alone is not a guarantee.
      val local = SpeechRecognizer.createOnDeviceSpeechRecognizer(context)
      recognizer = local
      local.setRecognitionListener(Listener(id))
      main.postDelayed(timeout, 60_000L)
      local.startListening(Intent(RecognizerIntent.ACTION_RECOGNIZE_SPEECH).apply {
        putExtra(RecognizerIntent.EXTRA_LANGUAGE_MODEL, RecognizerIntent.LANGUAGE_MODEL_FREE_FORM)
        putExtra(RecognizerIntent.EXTRA_LANGUAGE, Locale.getDefault().toLanguageTag())
        putExtra(RecognizerIntent.EXTRA_PREFER_OFFLINE, true)
        putExtra(RecognizerIntent.EXTRA_MAX_RESULTS, 1)
      })
    } catch (_: SecurityException) {
      finish(id, "denied")
    } catch (_: RuntimeException) {
      finish(id, "unavailable")
    }
  }

  private inner class Listener(val id: String) : RecognitionListener {
    override fun onReadyForSpeech(params: Bundle?) {
      if (id == session) sendEvent("onSpeech", mapOf("id" to id, "kind" to "ready"))
    }

    override fun onResults(results: Bundle?) {
      val text = results?.getStringArrayList(SpeechRecognizer.RESULTS_RECOGNITION)?.firstOrNull()
      if (text.isNullOrBlank()) finish(id, "empty") else finish(id, "result", text)
    }

    override fun onError(error: Int) {
      val reason = when (error) {
        SpeechRecognizer.ERROR_INSUFFICIENT_PERMISSIONS -> "denied"
        SpeechRecognizer.ERROR_SPEECH_TIMEOUT, SpeechRecognizer.ERROR_NO_MATCH -> "empty"
        SpeechRecognizer.ERROR_LANGUAGE_UNAVAILABLE, SpeechRecognizer.ERROR_LANGUAGE_NOT_SUPPORTED,
        SpeechRecognizer.ERROR_NETWORK, SpeechRecognizer.ERROR_NETWORK_TIMEOUT -> "unavailable"
        else -> "failed"
      }
      finish(id, reason)
    }

    override fun onBeginningOfSpeech() {}
    override fun onRmsChanged(rmsdB: Float) {}
    override fun onBufferReceived(buffer: ByteArray?) {}
    override fun onEndOfSpeech() {}
    override fun onPartialResults(partialResults: Bundle?) {}
    override fun onEvent(eventType: Int, params: Bundle?) {}
  }

  private fun finish(id: String, kind: String, text: String = "") {
    if (id != session) return
    release()
    sendEvent("onSpeech", mapOf("id" to id, "kind" to kind, "text" to text))
  }

  private fun release() {
    session = null
    main.removeCallbacks(timeout)
    val local = recognizer
    recognizer = null
    runCatching { local?.cancel() }
    runCatching { local?.destroy() }
  }
}
