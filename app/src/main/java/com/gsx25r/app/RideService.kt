package com.gsx25r.app

import android.annotation.SuppressLint
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.graphics.Color
import android.graphics.PixelFormat
import android.graphics.drawable.GradientDrawable
import android.location.Location
import android.location.LocationListener
import android.location.LocationManager
import android.os.Build
import android.os.Bundle
import android.os.IBinder
import android.os.Looper
import android.provider.Settings
import android.view.Gravity
import android.view.MotionEvent
import android.view.View
import android.view.WindowManager
import android.webkit.WebView
import android.widget.FrameLayout
import android.widget.LinearLayout
import android.widget.TextView
import org.json.JSONObject
import java.net.HttpURLConnection
import java.net.URL
import java.util.concurrent.Executors

/**
 * Keeps riding features alive when the screen is off or another app is in front:
 *
 *  1. GPS: the phone's own location (GPS + network) sent once a second to the backend (POST /api/gps), for the map,
 *     turn-by-turn navigation and journeys. Runs as a foreground service with a "riding" notification, which is how
 *     Android allows location in the background.
 *  2. Floating map: a small window on top of other apps showing /float (map + next turn). Drag it by its top bar,
 *     resize from the bottom-right corner; ⤢ opens the app, ✕ closes it. Needs "Display over other apps".
 *
 * Started by the dashboard (Bridge.gpsStart / floatMap) while the app is on screen. The service stops itself when
 * neither GPS nor the floating map is needed.
 */
class RideService : Service(), LocationListener {
    companion object {
        /** The running service, if any (the activity talks to it directly; no intents needed once it runs). */
        @Volatile var instance: RideService? = null
        private const val CHANNEL = "ride"
        private const val NOTE_ID = 42

        /** Start (or keep) GPS. Call only while the app is on screen: Android forbids starting it from the background. */
        fun startGps(ctx: Context) {
            ctx.startForegroundService(Intent(ctx, RideService::class.java).setAction("gps"))
        }

        /** True if the user allowed this app to draw over other apps. */
        fun canFloat(ctx: Context) = Settings.canDrawOverlays(ctx)
    }

    private val io = Executors.newSingleThreadExecutor()       // posts fixes to the backend off the main thread
    private var gpsOn = false
    private var lastGpsFix = 0L
    private var floatView: View? = null
    private var floatWeb: WebView? = null
    private val wm by lazy { getSystemService(Context.WINDOW_SERVICE) as WindowManager }
    private val prefs by lazy { getSharedPreferences(MainActivity.PREFS, Context.MODE_PRIVATE) }

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onCreate() {
        super.onCreate()
        instance = this
        val nm = getSystemService(NotificationManager::class.java)
        nm.createNotificationChannel(NotificationChannel(CHANNEL, "Riding (GPS and navigation)", NotificationManager.IMPORTANCE_LOW))
    }

    /** "gps" starts location updates; "stop" (from the notification) ends everything. */
    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        when (intent?.action) {
            "stop" -> { stopAll(); return START_NOT_STICKY }
            else -> {
                goForeground()
                startLocation()
            }
        }
        return START_NOT_STICKY
    }

    /** Show the ongoing "riding" notification (required for background location). */
    private fun goForeground() {
        val open = PendingIntent.getActivity(this, 1, Intent(this, MainActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP),
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT)
        val stop = PendingIntent.getService(this, 2, Intent(this, RideService::class.java).setAction("stop"), PendingIntent.FLAG_IMMUTABLE)
        val n = Notification.Builder(this, CHANNEL)
            .setSmallIcon(android.R.drawable.ic_menu_mylocation)
            .setContentTitle("GSX25R is riding with you")
            .setContentText("GPS on for the map, navigation and journeys")
            .setContentIntent(open)
            .addAction(Notification.Action.Builder(null, "Stop GPS", stop).build())
            .setOngoing(true)
            .build()
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) startForeground(NOTE_ID, n, ServiceInfo.FOREGROUND_SERVICE_TYPE_LOCATION)
        else startForeground(NOTE_ID, n)
    }

    // ------------------------------------------------------------------------------------------------ GPS
    /** Ask Android for fixes: satellite GPS every second, plus network location (quick rough fix indoors). */
    @SuppressLint("MissingPermission")
    private fun startLocation() {
        if (gpsOn) return
        val lm = getSystemService(Context.LOCATION_SERVICE) as LocationManager
        try {
            if (lm.isProviderEnabled(LocationManager.GPS_PROVIDER)) lm.requestLocationUpdates(LocationManager.GPS_PROVIDER, 1000L, 0f, this, Looper.getMainLooper())
            if (lm.isProviderEnabled(LocationManager.NETWORK_PROVIDER)) lm.requestLocationUpdates(LocationManager.NETWORK_PROVIDER, 5000L, 0f, this, Looper.getMainLooper())
            gpsOn = true
        } catch (e: SecurityException) {
            stopAll()                                              // location permission was taken away
        }
    }

    /** Stop GPS; the whole service ends too unless the floating map is showing. */
    fun stopGps() {
        if (gpsOn) (getSystemService(Context.LOCATION_SERVICE) as LocationManager).removeUpdates(this)
        gpsOn = false
        if (floatView == null) stopAll()
    }

    /** One fix from Android: send it to the backend. Network fixes are ignored while satellite GPS is working. */
    override fun onLocationChanged(loc: Location) {
        val now = System.currentTimeMillis()
        if (loc.provider == LocationManager.GPS_PROVIDER) lastGpsFix = now
        else if (now - lastGpsFix < 10_000) return
        val js = JSONObject().put("lat", loc.latitude).put("lon", loc.longitude).put("acc", loc.accuracy.toDouble()).put("t", loc.time / 1000.0)
        if (loc.hasSpeed()) js.put("speed", loc.speed.toDouble())
        if (loc.hasBearing() && loc.speed > 1.5f) js.put("heading", loc.bearing.toDouble())
        io.execute {
            try {
                val c = URL("http://127.0.0.1:${Backend.PORT}/api/gps").openConnection() as HttpURLConnection
                c.requestMethod = "POST"; c.doOutput = true; c.connectTimeout = 2000; c.readTimeout = 3000
                c.setRequestProperty("Content-Type", "application/json")
                c.outputStream.use { it.write(js.toString().toByteArray()) }
                c.inputStream.use { it.readBytes() }
                c.disconnect()
            } catch (_: Exception) { /* backend still starting: the next fix will get through */ }
        }
    }

    @Deprecated("Deprecated in Android") override fun onStatusChanged(p: String?, s: Int, b: Bundle?) {}
    override fun onProviderEnabled(provider: String) {}
    override fun onProviderDisabled(provider: String) {}

    // ------------------------------------------------------------------------------------------------ floating map
    private fun dp(v: Int) = (v * resources.displayMetrics.density).toInt()

    /** Show the floating map over other apps (no-op without the overlay permission or if already shown). */
    @SuppressLint("SetJavaScriptEnabled", "ClickableViewAccessibility")
    fun showFloat() {
        if (floatView != null || !canFloat(this)) return
        val lp = WindowManager.LayoutParams(
            prefs.getInt("float_w", dp(250)), prefs.getInt("float_h", dp(230)),
            WindowManager.LayoutParams.TYPE_APPLICATION_OVERLAY,
            WindowManager.LayoutParams.FLAG_NOT_FOCUSABLE or WindowManager.LayoutParams.FLAG_LAYOUT_NO_LIMITS,
            PixelFormat.TRANSLUCENT)
        lp.gravity = Gravity.TOP or Gravity.START
        lp.x = prefs.getInt("float_x", dp(12)); lp.y = prefs.getInt("float_y", dp(60))

        val root = FrameLayout(this).apply {
            background = GradientDrawable().apply { cornerRadius = dp(14).toFloat(); setColor(Color.BLACK); setStroke(dp(1), Color.parseColor("#334155")) }
            clipToOutline = true; elevation = dp(10).toFloat()
        }
        val web = WebView(this).apply {
            settings.javaScriptEnabled = true; settings.domStorageEnabled = true
            setBackgroundColor(Color.BLACK)
            loadUrl("http://127.0.0.1:${Backend.PORT}/float")
        }
        root.addView(web, FrameLayout.LayoutParams(-1, -1).apply { topMargin = dp(26) })

        // top bar: drag to move; ⤢ opens the app; ✕ closes the window
        val bar = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL; setBackgroundColor(Color.parseColor("#111827")); gravity = Gravity.CENTER_VERTICAL
            setPadding(dp(10), 0, dp(4), 0)
        }
        val title = TextView(this).apply { text = "GSX25R map"; setTextColor(Color.parseColor("#94A3B8")); textSize = 12f }
        fun btn(t: String, onTap: () -> Unit) = TextView(this).apply {
            text = t; setTextColor(Color.WHITE); textSize = 16f; gravity = Gravity.CENTER; setOnClickListener { onTap() }
        }
        bar.addView(title, LinearLayout.LayoutParams(0, -1, 1f))
        bar.addView(btn("⤢") { openApp() }, LinearLayout.LayoutParams(dp(36), -1))
        bar.addView(btn("✕") { hideFloat() }, LinearLayout.LayoutParams(dp(36), -1))
        root.addView(bar, FrameLayout.LayoutParams(-1, dp(26)))

        var sx = 0f; var sy = 0f; var ox = 0; var oy = 0
        bar.setOnTouchListener { _, e ->
            when (e.action) {
                MotionEvent.ACTION_DOWN -> { sx = e.rawX; sy = e.rawY; ox = lp.x; oy = lp.y }
                MotionEvent.ACTION_MOVE -> { lp.x = ox + (e.rawX - sx).toInt(); lp.y = oy + (e.rawY - sy).toInt(); wm.updateViewLayout(root, lp) }
                MotionEvent.ACTION_UP -> savePlace(lp)
            }
            false                                                     // let the ⤢ / ✕ taps through
        }
        // resize handle (bottom-right corner)
        val grip = View(this).apply { background = GradientDrawable().apply { cornerRadius = dp(4).toFloat(); setColor(Color.parseColor("#66FFFFFF")) } }
        var sw = 0; var sh = 0
        grip.setOnTouchListener { _, e ->
            when (e.action) {
                MotionEvent.ACTION_DOWN -> { sx = e.rawX; sy = e.rawY; sw = lp.width; sh = lp.height }
                MotionEvent.ACTION_MOVE -> {
                    lp.width = (sw + (e.rawX - sx).toInt()).coerceIn(dp(160), resources.displayMetrics.widthPixels)
                    lp.height = (sh + (e.rawY - sy).toInt()).coerceIn(dp(140), resources.displayMetrics.heightPixels)
                    wm.updateViewLayout(root, lp)
                }
                MotionEvent.ACTION_UP -> savePlace(lp)
            }
            true
        }
        root.addView(grip, FrameLayout.LayoutParams(dp(22), dp(22), Gravity.BOTTOM or Gravity.END).apply { setMargins(0, 0, dp(3), dp(3)) })

        wm.addView(root, lp)
        floatView = root; floatWeb = web
    }

    /** Remember where and how big the floating map was, for next time. */
    private fun savePlace(lp: WindowManager.LayoutParams) {
        prefs.edit().putInt("float_x", lp.x).putInt("float_y", lp.y).putInt("float_w", lp.width).putInt("float_h", lp.height).apply()
    }

    /** Remove the floating map (and stop the service if GPS isn't needed either). */
    fun hideFloat() {
        floatView?.let { try { wm.removeView(it) } catch (_: Exception) {} }
        floatWeb?.destroy()
        floatView = null; floatWeb = null
        if (!gpsOn) stopAll()
    }

    /** Bring the app back to the front (allowed from the overlay window). */
    private fun openApp() {
        startActivity(Intent(this, MainActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_REORDER_TO_FRONT))
    }

    /** End GPS, the floating map and the service. */
    private fun stopAll() {
        if (gpsOn) (getSystemService(Context.LOCATION_SERVICE) as LocationManager).removeUpdates(this)
        gpsOn = false
        floatView?.let { try { wm.removeView(it) } catch (_: Exception) {} }
        floatWeb?.destroy(); floatView = null; floatWeb = null
        stopForeground(STOP_FOREGROUND_REMOVE)
        stopSelf()
    }

    /** App swiped away from recents: stop riding services too. */
    override fun onTaskRemoved(rootIntent: Intent?) { stopAll(); super.onTaskRemoved(rootIntent) }

    override fun onDestroy() { instance = null; io.shutdown(); super.onDestroy() }
}
