package com.gsx25r.app

import android.app.Activity
import android.content.Context
import android.content.Intent
import android.os.Bundle
import android.speech.RecognitionListener
import android.speech.RecognizerIntent
import android.speech.SpeechRecognizer
import android.speech.tts.TextToSpeech
import android.speech.tts.Voice as TtsVoice
import android.webkit.WebView
import org.json.JSONArray
import org.json.JSONObject
import java.util.Locale

/**
 * Spoken alerts (Android text-to-speech, plays through the helmet headset) and push-to-talk
 * (Android speech recognition). Recognised text goes to the dashboard's command() function.
 */
class Voice(private val act: Activity, private val web: WebView) : TextToSpeech.OnInitListener {
    // prefs: remembers the voice you picked ("" = automatic). tts: Android text-to-speech engine (ready after onInit),
    // Google's engine when the phone has it (clearer voices with known names), else the phone's default engine.
    // recog: current speech recognizer, recreated per listen. n: counter that gives every utterance a unique id.
    private val prefs = act.getSharedPreferences(MainActivity.PREFS, Context.MODE_PRIVATE)
    private val tts = TextToSpeech(act, this, googleEngine(act))
    @Volatile private var ready = false
    private var recog: SpeechRecognizer? = null
    private var n = 0

    /** Text-to-speech is ready: use Indian English if the phone has it, otherwise plain English. */
    override fun onInit(status: Int) {
        if (status != TextToSpeech.SUCCESS) return
        val r = tts.setLanguage(Locale("en", "IN"))
        if (r == TextToSpeech.LANG_MISSING_DATA || r == TextToSpeech.LANG_NOT_SUPPORTED) tts.setLanguage(Locale.ENGLISH)
        ready = true
        applyVoice()
    }

    /** English voices that are installed on this phone (voices still to be downloaded are left out). */
    private fun usable(): List<TtsVoice> = try {
        tts.voices?.filter { it.locale.language == "en" && TextToSpeech.Engine.KEY_FEATURE_NOT_INSTALLED !in it.features } ?: emptyList()
    } catch (e: Exception) { emptyList() }

    /**
     * The automatic choice: a female English voice that works offline, Indian English first.
     * Android does not say whether a voice is female, so this uses the known names of Google's and Samsung's voices.
     */
    private fun autoVoice(all: List<TtsVoice>): TtsVoice? =
        all.filter { !it.isNetworkConnectionRequired }.ifEmpty { all }.maxByOrNull { v ->
            val g = gender(v.name)
            val pref = FEMALE.indexOfFirst { v.name.lowercase().startsWith(it) }
            (if (g == "f") 1000 else if (g == "m") -1000 else 0) + (if (pref >= 0) 100 - pref else 0) +
                (if (v.locale.country == "IN") 50 else 0) + v.quality / 100
        }

    /** Use the voice you picked in Settings, or the automatic choice when none is picked (or it was uninstalled). */
    private fun applyVoice() {
        if (!ready) return
        val all = usable()
        val want = prefs.getString("tts_voice", "") ?: ""
        (all.find { it.name == want } ?: autoVoice(all))?.let { try { tts.voice = it } catch (_: Exception) {} }
    }

    /** Pick a voice by name ("" = automatic) and remember it. */
    fun setVoice(name: String) { prefs.edit().putString("tts_voice", name).apply(); applyVoice() }

    /**
     * Voices for the Settings list, as JSON: {chosen, current, list: [{name, label, g, net}]}. Likely-female voices come
     * first, then Indian English. g = "f" / "m" / "" (unknown), net = needs internet.
     */
    fun voicesJson(): String {
        val all = usable()
        val sorted = all.sortedWith(compareBy<TtsVoice>({ if (gender(it.name) == "f") 0 else if (gender(it.name) == "m") 2 else 1 },
            { if (it.locale.country == "IN") 0 else 1 }, { it.isNetworkConnectionRequired }, { it.name }))
        val count = HashMap<String, Int>()
        val arr = JSONArray()
        for (v in sorted) {
            val g = gender(v.name) ?: ""
            val country = v.locale.getDisplayCountry(Locale.ENGLISH).ifEmpty { v.locale.toLanguageTag() }
            val kind = when (g) { "f" -> "Female"; "m" -> "Male"; else -> "Voice" }
            val k = "$country $kind"; val i = (count[k] ?: 0) + 1; count[k] = i
            arr.put(JSONObject().put("name", v.name).put("g", g).put("net", v.isNetworkConnectionRequired)
                .put("label", "$kind $i · English ($country)" + if (v.isNetworkConnectionRequired) " · needs internet" else ""))
        }
        return JSONObject().put("chosen", prefs.getString("tts_voice", "")).put("current", try { tts.voice?.name } catch (_: Exception) { null } ?: "")
            .put("list", arr).toString()
    }

    /** Speak text. urgent = QUEUE_FLUSH (cut off whatever is playing), otherwise it is queued after it. */
    fun speak(text: String, urgent: Boolean, rate: Float, volume: Float) {
        if (!ready) return
        tts.setSpeechRate(rate)
        val p = Bundle().apply { putFloat(TextToSpeech.Engine.KEY_PARAM_VOLUME, volume) }
        tts.speak(text, if (urgent) TextToSpeech.QUEUE_FLUSH else TextToSpeech.QUEUE_ADD, p, "gsx${n++}")
    }

    /** Stop speaking now. */
    fun stop() { if (ready) tts.stop() }

    /**
     * Push-to-talk: ask for the microphone the first time, stop any speech, then listen once in Indian English.
     * Progress goes to the page's voiceNative('listening' | 'done' | 'error', message); the recognised text goes
     * to the page's command(text), which decides what to do with it.
     */
    fun listen(): Unit = act.runOnUiThread {
        val main = act as? MainActivity
        if (main != null && act.checkSelfPermission(android.Manifest.permission.RECORD_AUDIO) != android.content.pm.PackageManager.PERMISSION_GRANTED) {
            main.withPermission(listOf(android.Manifest.permission.RECORD_AUDIO)) { ok ->        // asked on the first voice command only
                if (ok) listen() else js("voiceNative('error','Microphone permission is off. Turn it on in Android Settings > Apps > GSX25R to use voice.')")
            }
            return@runOnUiThread
        }
        if (!SpeechRecognizer.isRecognitionAvailable(act)) { js("voiceNative('error','Speech recognition is not available on this phone.')"); return@runOnUiThread }
        stop()
        recog?.destroy()
        recog = SpeechRecognizer.createSpeechRecognizer(act).apply {
            setRecognitionListener(object : RecognitionListener {
                override fun onReadyForSpeech(p: Bundle?) = js("voiceNative('listening')")
                override fun onResults(r: Bundle) {
                    val text = r.getStringArrayList(SpeechRecognizer.RESULTS_RECOGNITION)?.firstOrNull() ?: ""
                    js("voiceNative('done'); command(${JSONObject.quote(text)})")
                }
                override fun onError(e: Int) = js("voiceNative('error', ${JSONObject.quote(errorText(e))})")
                override fun onEndOfSpeech() = js("voiceNative('done')")
                override fun onBeginningOfSpeech() {}
                override fun onRmsChanged(v: Float) {}
                override fun onBufferReceived(b: ByteArray?) {}
                override fun onPartialResults(b: Bundle?) {}
                override fun onEvent(t: Int, b: Bundle?) {}
            })
            startListening(Intent(RecognizerIntent.ACTION_RECOGNIZE_SPEECH).apply {
                putExtra(RecognizerIntent.EXTRA_LANGUAGE_MODEL, RecognizerIntent.LANGUAGE_MODEL_FREE_FORM)
                putExtra(RecognizerIntent.EXTRA_LANGUAGE, "en-IN")
                putExtra(RecognizerIntent.EXTRA_MAX_RESULTS, 3)
            })
        }
    }

    /** Short message for a speech recognition error code ('no-speech' is handled quietly by the page). */
    private fun errorText(e: Int) = when (e) {
        SpeechRecognizer.ERROR_NO_MATCH, SpeechRecognizer.ERROR_SPEECH_TIMEOUT -> "no-speech"
        SpeechRecognizer.ERROR_NETWORK, SpeechRecognizer.ERROR_NETWORK_TIMEOUT -> "Voice recognition needs internet."
        SpeechRecognizer.ERROR_INSUFFICIENT_PERMISSIONS -> "Allow the microphone for GSX25R."
        else -> "voice error $e"
    }

    /** Run a snippet of JavaScript in the dashboard on the UI thread; errors in the page are swallowed. */
    private fun js(code: String) = act.runOnUiThread { web.evaluateJavascript("try{$code}catch(e){}", null) }

    /** Release the recognizer and the text-to-speech engine (activity destroyed). */
    fun shutdown() { recog?.destroy(); tts.shutdown() }

    companion object {
        /** Google's on-device voices known to be female, best first (names start with these). */
        private val FEMALE = listOf("en-in-x-ahp", "en-in-x-cxx", "en-in-x-ena", "en-us-x-sfg", "en-us-x-tpc", "en-us-x-tpf",
            "en-us-x-iob", "en-gb-x-gba", "en-gb-x-gbc", "en-gb-x-gbg", "en-au-x-afh", "en-au-x-aua")
        /** Google's on-device voices known to be male. */
        private val MALE = listOf("en-in-x-end", "en-us-x-iol", "en-us-x-iom", "en-us-x-tpd", "en-gb-x-gbb", "en-gb-x-gbd",
            "en-gb-x-rjs", "en-au-x-aub", "en-au-x-auc", "en-au-x-aud")

        /** "f", "m" or null (unknown) from a voice name: Google ids above, Samsung's SMTf / SMTm names, or the words female/male. */
        fun gender(name: String): String? {
            val n = name.lowercase()
            return when {
                FEMALE.any { n.startsWith(it) } || Regex("smtf\\d|female").containsMatchIn(n) -> "f"
                MALE.any { n.startsWith(it) } || Regex("smtm\\d|(^|[^e])male").containsMatchIn(n) -> "m"
                else -> null
            }
        }

        /** Google's text-to-speech engine if it is installed (it is on most phones, Samsung included), else null = phone default. */
        fun googleEngine(ctx: Context): String? = try {
            ctx.packageManager.getPackageInfo("com.google.android.tts", 0); "com.google.android.tts"
        } catch (e: Exception) { null }
    }
}
