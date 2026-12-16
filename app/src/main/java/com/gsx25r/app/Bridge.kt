package com.gsx25r.app

import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.os.BatteryManager
import android.os.PowerManager
import android.view.WindowManager
import android.os.Build
import android.os.VibrationEffect
import android.os.Vibrator
import android.os.VibratorManager
import android.Manifest
import android.net.Uri
import android.provider.Settings
import android.webkit.JavascriptInterface
import org.json.JSONArray
import org.json.JSONObject

/** What the dashboard can ask the phone for, as window.Android.* in JavaScript. */
// Every @JavascriptInterface method below can be called from dashboard.html as window.Android.<name>(...).
// They run on a WebView binder thread, so anything that touches the window or views goes through runOnUiThread.
// The dashboard always checks that window.Android exists, so the same HTML also works in a laptop browser.
class Bridge(private val a: MainActivity) {

    /** Say text aloud (helmet headset). urgent = interrupt what is being said; rate/volume as set in the Voice settings. */
    @JavascriptInterface fun speak(text: String, urgent: Boolean, rate: Float, volume: Float) = a.voice.speak(text, urgent, rate, volume)
    /** Stop speaking immediately. */
    @JavascriptInterface fun stopSpeaking() = a.voice.stop()
    /** The logo intro (splash.html) finished; show the dashboard as soon as the backend is ready too. */
    @JavascriptInterface fun splashDone() = a.onSplashDone()
    /** Start push-to-talk speech recognition; the result is sent back to the page's command() function. */
    @JavascriptInterface fun listen() = a.voice.listen()
    /** English voices on this phone for the Settings list (likely-female first), as JSON. */
    @JavascriptInterface fun voices(): String = a.voice.voicesJson()
    /** Use this voice from now on ("" = automatic: a female English voice, Indian English first). */
    @JavascriptInterface fun setVoice(name: String) = a.voice.setVoice(name)

    /**
     * Start the phone's GPS for the map / navigation / journeys (why = e.g. "map,nav"). Asks for location the first
     * time (approximate is enough), and on Android 13+ also for notifications, so the "riding" notification can show.
     */
    @JavascriptInterface fun gpsStart(why: String) {
        a.withPermission(listOf(Manifest.permission.ACCESS_FINE_LOCATION, Manifest.permission.ACCESS_COARSE_LOCATION), anyOk = true) { ok ->
            if (!ok) { a.web.evaluateJavascript("try{toast({kind:'warn',icon:'warn',title:'Location is off',msg:'Allow location for GSX25R to see yourself on the map and navigate.'})}catch(e){}", null); return@withPermission }
            RideService.startGps(a)
            if (Build.VERSION.SDK_INT >= 33) a.withPermission(listOf(Manifest.permission.POST_NOTIFICATIONS)) { }
        }
    }
    /** Stop GPS (the riding service ends unless the floating map is open). */
    @JavascriptInterface fun gpsStop() = a.runOnUiThread { RideService.instance?.stopGps() }

    /**
     * Float the map over other apps now: asks for "Display over other apps" the first time (opens Android's settings
     * page), then shows the floating map and puts the app in the background.
     */
    @JavascriptInterface fun floatMap() = a.runOnUiThread {
        if (!RideService.canFloat(a)) {
            a.web.evaluateJavascript("try{toast({kind:'info',icon:'🗺',title:'One-time permission',msg:'Allow GSX25R to display over other apps, then come back and tap Float again.',ms:6000})}catch(e){}", null)
            a.startActivity(Intent(Settings.ACTION_MANAGE_OVERLAY_PERMISSION, Uri.parse("package:${a.packageName}")))
            return@runOnUiThread
        }
        if (RideService.instance == null) RideService.startGps(a)
        a.web.postDelayed({ RideService.instance?.showFloat(); a.moveTaskToBack(true) }, 300)
    }
    /** Remember whether the map should float automatically when you leave the app during navigation. */
    @JavascriptInterface fun setAutoFloat(on: Boolean) { a.autoFloat = on }
    /** The dashboard tells us whether navigation is running (decides the automatic floating map). */
    @JavascriptInterface fun navState(active: Boolean) { a.navActive = active }

    /** App mode, chosen adapter, Bluetooth link status and app version, as JSON for the Settings / connection card. */
    @JavascriptInterface fun info(): String {
        val p = a.getSharedPreferences(MainActivity.PREFS, Context.MODE_PRIVATE)
        return JSONObject().put("mode", p.getString("mode", "demo")).put("mac", p.getString("mac", ""))
            .put("bt", BtBridge.status).put("btName", BtBridge.deviceName)
            .put("btOn", BtBridge.adapter(a)?.isEnabled == true).put("version", BuildConfig.VERSION_NAME).toString()
    }

    /** Paired Bluetooth devices as JSON [{name, mac}] so the rider can pick the ELM327. Asks for 'Nearby devices' permission first on Android 12+. */
    @JavascriptInterface fun pairedDevices(): String {
        if (Build.VERSION.SDK_INT >= 31 && a.checkSelfPermission(android.Manifest.permission.BLUETOOTH_CONNECT) != android.content.pm.PackageManager.PERMISSION_GRANTED) {
            a.withPermission(listOf(android.Manifest.permission.BLUETOOTH_CONNECT)) { }   // asked when you open the bike connection card
            return "[]"
        }
        val arr = JSONArray()
        BtBridge.pairedDevices(a).forEach { (name, mac) -> arr.put(JSONObject().put("name", name).put("mac", mac)) }
        return arr.toString()
    }

    /** mode "demo" or "bike" (with the adapter's MAC). Restarts the app. */
    @JavascriptInterface fun setMode(mode: String, mac: String) = a.runOnUiThread { a.switchMode(mode, mac) }

    /** Phone battery for the battery saver: level %, charging, the phone's own power saving, battery temperature. */
    @JavascriptInterface fun battery(): String {
        val bm = a.getSystemService(Context.BATTERY_SERVICE) as BatteryManager
        val pct = bm.getIntProperty(BatteryManager.BATTERY_PROPERTY_CAPACITY)
        val temp = try {                                   // sticky system broadcast, read once; no receiver is kept
            (a.registerReceiver(null, IntentFilter(Intent.ACTION_BATTERY_CHANGED))?.getIntExtra(BatteryManager.EXTRA_TEMPERATURE, -1) ?: -1) / 10.0
        } catch (e: Exception) { -1.0 }
        val pm = a.getSystemService(Context.POWER_SERVICE) as PowerManager
        return JSONObject().put("pct", if (pct in 0..100) pct else JSONObject.NULL).put("charging", bm.isCharging)
            .put("phoneSaver", pm.isPowerSaveMode).put("tempC", if (temp > 0) temp else JSONObject.NULL).toString()
    }

    /** Screen brightness for this app only: 0.05..1, or below 0 to follow the phone's setting again. */
    @JavascriptInterface fun setBrightness(level: Float) = a.runOnUiThread {
        a.window.attributes = a.window.attributes.apply { screenBrightness = if (level < 0) WindowManager.LayoutParams.BRIGHTNESS_OVERRIDE_NONE else level.coerceIn(0.05f, 1f) }
    }

    /** Keep the screen on (riding) or let it sleep normally (parked, battery saver). */
    @JavascriptInterface fun keepScreenOn(on: Boolean) = a.runOnUiThread {
        if (on) a.window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON) else a.window.clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
    }

    /** Share text through the phone's share sheet (WhatsApp etc.) - e.g. the group-ride code. */
    @JavascriptInterface fun share(text: String) = a.runOnUiThread {
        val send = Intent(Intent.ACTION_SEND).setType("text/plain").putExtra(Intent.EXTRA_TEXT, text.take(1000))
        a.startActivity(Intent.createChooser(send, "Share").addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
    }

    /** Open the SMS app with a ready message (SOS backup when there's no mobile data). The rider picks who and taps send. */
    @JavascriptInterface fun sms(body: String) = a.runOnUiThread {
        try { a.startActivity(Intent(Intent.ACTION_SENDTO, Uri.parse("smsto:")).putExtra("sms_body", body.take(600)).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)) }
        catch (e: Exception) { android.util.Log.w("GSX", "no SMS app: $e") }
    }

    /** Short vibration for alerts, clamped to 10..2000 ms. */
    @JavascriptInterface fun vibrate(ms: Int) {
        val v = if (Build.VERSION.SDK_INT >= 31) (a.getSystemService(Context.VIBRATOR_MANAGER_SERVICE) as VibratorManager).defaultVibrator
                else @Suppress("DEPRECATION") (a.getSystemService(Context.VIBRATOR_SERVICE) as Vibrator)
        v.vibrate(VibrationEffect.createOneShot(ms.toLong().coerceIn(10, 2000), VibrationEffect.DEFAULT_AMPLITUDE))
    }
}
