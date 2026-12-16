package com.gsx25r.app

import android.annotation.SuppressLint
import android.bluetooth.BluetoothAdapter
import android.bluetooth.BluetoothDevice
import android.bluetooth.BluetoothManager
import android.bluetooth.BluetoothSocket
import android.content.Context
import android.util.Log
import java.io.InputStream
import java.io.OutputStream
import java.net.InetAddress
import java.net.ServerSocket
import java.net.Socket
import java.util.UUID
import kotlin.concurrent.thread

/**
 * Bluetooth Classic (SPP) link to the ELM327, exposed to the backend as a local TCP port.
 * The backend already speaks to "socket://127.0.0.1:35000", so the laptop code runs unchanged.
 * Each time the backend connects, the bridge opens the Bluetooth link; when either side drops, both close
 * and the backend's normal reconnect / Connection Doctor logic takes over.
 */
object BtBridge {
    const val PORT = 35000
    // Standard Serial Port Profile id: the ELM327 shows up as a Bluetooth serial port.
    private val SPP: UUID = UUID.fromString("00001101-0000-1000-8000-00805F9B34FB")
    // Human-readable link state shown in the app (read by Bridge.info()). Written only by the bridge thread.
    @Volatile var status = "not started"
    @Volatile var deviceName = ""
    @Volatile private var running = false

    /** The phone's Bluetooth adapter, or null on a device without Bluetooth. */
    fun adapter(ctx: Context): BluetoothAdapter? =
        (ctx.getSystemService(Context.BLUETOOTH_SERVICE) as? BluetoothManager)?.adapter

    @SuppressLint("MissingPermission")
    /**
     * Start the bridge once: listen on 127.0.0.1:35000 and, for every backend connection, open Bluetooth to the
     * adapter with this MAC address and copy bytes both ways until either side closes. Errors only update [status];
     * the loop keeps waiting for the next backend connection (the backend retries on its own).
     */
    fun start(ctx: Context, mac: String) {
        if (running) return
        running = true
        thread(name = "bt-bridge", isDaemon = true) {
            val server = try {
                ServerSocket(PORT, 1, InetAddress.getByName("127.0.0.1"))
            } catch (e: Exception) { status = "local port busy: ${e.message}"; return@thread }
            status = "waiting"
            while (true) {
                val client = server.accept()
                val ad = adapter(ctx)
                if (ad == null || !ad.isEnabled) { status = "Bluetooth is off"; client.close(); Thread.sleep(1000); continue }
                val dev = try { ad.getRemoteDevice(mac) } catch (e: Exception) { status = "bad adapter address $mac"; client.close(); continue }
                try {
                    deviceName = try { dev.name ?: mac } catch (e: SecurityException) { mac }
                    status = "connecting to $deviceName"
                    ad.cancelDiscovery()
                    val bt = connect(dev)
                    status = "connected to $deviceName"
                    Log.i("GSX-bt", status)
                    pipe(client, bt)
                    status = "link closed, waiting"
                } catch (e: SecurityException) {
                    status = "Bluetooth permission missing: allow 'Nearby devices' for GSX25R"; client.close()
                } catch (e: Exception) {
                    status = "can't reach $deviceName: ${e.message}"; Log.w("GSX-bt", status); client.close()
                    Thread.sleep(800)
                }
            }
        }
    }

    @SuppressLint("MissingPermission")
    /**
     * Open an RFCOMM socket to the adapter, trying in turn: secure SPP, insecure SPP, then raw channel 1 (cheap clones).
     * Throws the last error if none worked.
     */
    private fun connect(dev: BluetoothDevice): BluetoothSocket {
        val tries = listOf<() -> BluetoothSocket>(
            { dev.createRfcommSocketToServiceRecord(SPP) },
            { dev.createInsecureRfcommSocketToServiceRecord(SPP) },
            {   // many cheap clones only answer on channel 1
                dev.javaClass.getMethod("createRfcommSocket", Int::class.javaPrimitiveType).invoke(dev, 1) as BluetoothSocket
            })
        var last: Exception? = null
        for (make in tries) {
            try { val s = make(); s.connect(); return s } catch (e: Exception) { last = e }
        }
        throw last ?: IllegalStateException("no connection method worked")
    }

    /** Copy bytes backend -> adapter and adapter -> backend on two threads; when either direction ends, close both. */
    private fun pipe(client: Socket, bt: BluetoothSocket) {
        val done = Object()
        var finished = false
        fun copy(src: InputStream, dst: OutputStream, name: String) = thread(name = name, isDaemon = true) {
            val buf = ByteArray(1024)
            try { while (true) { val n = src.read(buf); if (n < 0) break; dst.write(buf, 0, n); dst.flush() } } catch (_: Exception) {}
            synchronized(done) { finished = true; done.notifyAll() }
        }
        copy(client.getInputStream(), bt.outputStream, "bt-tx")
        copy(bt.inputStream, client.getOutputStream(), "bt-rx")
        synchronized(done) { while (!finished) done.wait() }
        try { bt.close() } catch (_: Exception) {}
        try { client.close() } catch (_: Exception) {}
    }

    @SuppressLint("MissingPermission")
    /** (name, MAC) of every paired device, sorted by name. Empty if Bluetooth permission is missing. */
    fun pairedDevices(ctx: Context): List<Pair<String, String>> = try {
        adapter(ctx)?.bondedDevices?.map { (it.name ?: it.address) to it.address }?.sortedBy { it.first } ?: emptyList()
    } catch (e: SecurityException) { emptyList() }
}
