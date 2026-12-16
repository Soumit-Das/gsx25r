package com.gsx25r.app

import android.content.Context
import android.util.Log
import com.chaquo.python.Python
import com.chaquo.python.android.AndroidPlatform
import java.net.HttpURLConnection
import java.net.URL
import kotlin.concurrent.thread

/** Runs the Python backend (gsx package) on a background thread and waits until it answers. */
object Backend {
    // Local port of the Python web server; the WebView loads http://127.0.0.1:8250.
    const val PORT = 8250
    // started: the Python thread is launched only once per process, even if the activity is recreated.
    // lastError: set if Python crashes, so the waiting loop can show it instead of waiting 45 s.
    @Volatile private var started = false
    @Volatile var lastError: String? = null

    /**
     * Start Python (Chaquopy) and gsx_boot.run() on a background thread, then poll /api/state until it answers.
     *
     * @param mode "demo" (Test ride emulator) or "bike" (real ELM327 through BtBridge)
     * @param onReady called once the server answers (from a background thread)
     * @param onError called with a message if Python crashed or nothing answered within 45 s
     */
    fun start(ctx: Context, mode: String, onReady: () -> Unit, onError: (String) -> Unit) {
        if (!started) {
            started = true
            if (!Python.isStarted()) Python.start(AndroidPlatform(ctx))
            thread(name = "gsx-backend", isDaemon = true) {
                try {
                    Python.getInstance().getModule("gsx_boot").callAttr("run", ctx.filesDir.absolutePath, mode, PORT)
                } catch (t: Throwable) {
                    lastError = t.toString()
                    Log.e("GSX", "backend stopped", t)
                }
            }
        }
        thread(name = "gsx-wait", isDaemon = true) {
            val t0 = System.currentTimeMillis()
            while (System.currentTimeMillis() - t0 < 45_000) {
                lastError?.let { onError(it); return@thread }
                if (ping()) { onReady(); return@thread }
                Thread.sleep(250)
            }
            onError(lastError ?: "The engine did not answer within 45 seconds.")
        }
    }

    /** True when the backend answers GET /api/state with HTTP 200. */
    private fun ping(): Boolean = try {
        val c = URL("http://127.0.0.1:$PORT/api/state").openConnection() as HttpURLConnection
        c.connectTimeout = 500; c.readTimeout = 1500
        val ok = c.responseCode == 200
        c.disconnect(); ok
    } catch (e: Exception) { false }
}
