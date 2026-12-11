package ir.hamersal.app

import android.annotation.SuppressLint
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.media.RingtoneManager
import android.net.Uri
import android.net.wifi.WifiManager
import android.os.Binder
import android.os.Build
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import android.os.PowerManager
import android.os.VibrationEffect
import android.os.Vibrator
import android.os.VibratorManager
import androidx.core.app.NotificationCompat
import ir.hamersal.app.model.*
import ir.hamersal.app.net.DiscoveryManager
import ir.hamersal.app.net.LocalHttpServer
import ir.hamersal.app.net.NetworkHelper
import ir.hamersal.app.net.PeerClient
import kotlinx.coroutines.*
import kotlinx.coroutines.channels.Channel
import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.SharedFlow
import kotlinx.coroutines.flow.StateFlow
import org.json.JSONObject
import java.util.UUID
import java.util.concurrent.ConcurrentHashMap

class TransferService : Service() {

    inner class LocalBinder : Binder() {
        fun getService(): TransferService = this@TransferService
    }

    private val binder = LocalBinder()
    private val serviceScope = CoroutineScope(SupervisorJob() + Dispatchers.IO)

    private val deviceId = UUID.randomUUID().toString().replace("-", "")
    private val deviceName: String = listOfNotNull(Build.MANUFACTURER, Build.MODEL)
        .joinToString(" ")
        .trim()
        .ifEmpty { "گوشی اندروید" }

    private val _codeFlow = MutableStateFlow(ProtocolConstants.generatePairCode())
    val codeFlow: StateFlow<String> = _codeFlow

    private val _interfacesFlow = MutableStateFlow<List<LocalIface>>(emptyList())
    val interfacesFlow: StateFlow<List<LocalIface>> = _interfacesFlow

    private val sessionsMap = ConcurrentHashMap<String, PeerSession>()
    private val _sessionsFlow = MutableStateFlow<List<PeerSession>>(emptyList())
    val sessionsFlow: StateFlow<List<PeerSession>> = _sessionsFlow

    private val _transfersFlow = MutableStateFlow<List<TransferItem>>(emptyList())
    val transfersFlow: StateFlow<List<TransferItem>> = _transfersFlow

    private val _incomingRequestsFlow = MutableStateFlow<List<IncomingRequest>>(emptyList())
    val incomingRequestsFlow: StateFlow<List<IncomingRequest>> = _incomingRequestsFlow

    private val _clipboardFlow = MutableSharedFlow<Pair<String, String>>(extraBufferCapacity = 8)
    val clipboardFlow: SharedFlow<Pair<String, String>> = _clipboardFlow

    private val _hotspotFlow = MutableStateFlow<HotspotInfo?>(null)
    val hotspotFlow: StateFlow<HotspotInfo?> = _hotspotFlow

    @Volatile
    var requireApproval: Boolean = true
    @Volatile
    var soundEnabled: Boolean = true

    private val transferMap = LinkedHashMap<String, TransferItem>()
    private val sendSources = ConcurrentHashMap<String, OutgoingFile>()
    private val sendChannel = Channel<OutgoingFile>(Channel.UNLIMITED)

    private val approvalWaiters = ConcurrentHashMap<String, CompletableDeferred<Boolean>>()
    private val pendingIncomingTokens = ConcurrentHashMap<String, String>()

    @Volatile
    var currentSessionSeq: Int = 0
        private set

    private lateinit var server: LocalHttpServer
    private lateinit var client: PeerClient
    private lateinit var discovery: DiscoveryManager

    private var wakeLock: PowerManager.WakeLock? = null
    private var wifiLock: WifiManager.WifiLock? = null
    private var hotspotReservation: WifiManager.LocalOnlyHotspotReservation? = null

    val boundPort: Int
        get() = if (::server.isInitialized) server.boundPort else ProtocolConstants.SERVER_TCP_PORTS.first()

    override fun onCreate() {
        super.onCreate()
        createNotificationChannel()
        startForeground(101, buildNotification("آماده انتقال فایل روی شبکه محلی"))

        val pm = getSystemService(Context.POWER_SERVICE) as? PowerManager
        wakeLock = pm?.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "FastDrop::TransferWake")?.apply {
            setReferenceCounted(false)
            acquire(60 * 60 * 1000L)
        }
        val wm = applicationContext.getSystemService(Context.WIFI_SERVICE) as? WifiManager
        @Suppress("DEPRECATION")
        wifiLock = wm?.createWifiLock(WifiManager.WIFI_MODE_FULL_HIGH_PERF, "FastDrop::WifiLock")?.apply {
            setReferenceCounted(false)
            acquire()
        }

        server = LocalHttpServer(
            context = applicationContext,
            deviceId = deviceId,
            deviceName = deviceName,
            getCode = { _codeFlow.value },
            getSession = { tok -> sessionsMap[tok] },
            onPairedAsHost = { sess ->
                if (sessionsMap.isEmpty()) currentSessionSeq++
                for ((oldTok, oldSess) in sessionsMap.entries.toList()) {
                    if (oldSess.peerDeviceId == sess.peerDeviceId) {
                        disconnect(oldTok, notifyPeer = false)
                    }
                }
                sessionsMap[sess.token] = sess
                publishSessions()
                playNotifyFeedback()
            },
            onHostWsMessage = { tok, raw -> handleWsMessage(tok, raw) },
            onHostWsClosed = { tok ->
                if (sessionsMap.containsKey(tok)) disconnect(tok, notifyPeer = false)
            },
            onTransferUpdated = { item -> upsertTransfer(item) },
            onFileReceived = { _ -> playNotifyFeedback() }
        )
        server.start()

        client = PeerClient(
            context = applicationContext,
            deviceId = deviceId,
            deviceName = deviceName,
            getPort = { server.boundPort },
            onPairedAsClient = { sess ->
                if (sessionsMap.isEmpty()) currentSessionSeq++
                for ((oldTok, oldSess) in sessionsMap.entries.toList()) {
                    if (oldSess.peerDeviceId == sess.peerDeviceId) {
                        disconnect(oldTok, notifyPeer = false)
                    }
                }
                sessionsMap[sess.token] = sess
                publishSessions()
                playNotifyFeedback()
            },
            onClientWsMessage = { tok, raw -> handleWsMessage(tok, raw) },
            onClientWsClosed = { tok ->
                if (sessionsMap.containsKey(tok)) disconnect(tok, notifyPeer = false)
            },
            onTransferUpdated = { item -> upsertTransfer(item) },
            onFileReceived = { _ -> playNotifyFeedback() }
        )

        discovery = DiscoveryManager(
            context = applicationContext,
            deviceId = deviceId,
            deviceName = deviceName,
            getCode = { _codeFlow.value },
            getPort = { server.boundPort },
            getInterfaces = { _interfacesFlow.value }
        )
        discovery.start()

        serviceScope.launch {
            while (isActive) {
                _interfacesFlow.value = NetworkHelper.getLocalInterfaces()
                delay(2500L)
            }
        }

        repeat(2) {
            serviceScope.launch {
                for (file in sendChannel) {
                    if (server.cancelledIds.contains(file.fileId) ||
                        client.cancelledIds.contains(file.fileId) ||
                        server.pausedIds.contains(file.fileId) ||
                        client.pausedIds.contains(file.fileId)
                    ) {
                        continue
                    }
                    val sess = sessionsMap[file.sessionToken]
                    if (sess == null) {
                        upsertTransfer(
                            TransferItem(
                                fileId = file.fileId,
                                fileName = file.name,
                                fileSize = file.size,
                                direction = "send",
                                status = "error",
                                error = "اتصال برقرار نیست",
                                sessionSeq = currentSessionSeq,
                                sessionToken = file.sessionToken,
                                peerName = file.peerName
                            )
                        )
                        continue
                    }

                    // Wait briefly for WS readiness
                    for (i in 0 until 30) {
                        val ready = if (sess.role == "host") server.isWsConnected(sess.token) else client.isWsConnected(sess.token)
                        if (ready) break
                        delay(50L)
                    }

                    val approved = waitForApproval(sess, file)
                    if (server.cancelledIds.contains(file.fileId) ||
                        client.cancelledIds.contains(file.fileId) ||
                        server.pausedIds.contains(file.fileId) ||
                        client.pausedIds.contains(file.fileId)
                    ) {
                        continue
                    }
                    if (!approved) {
                        upsertTransfer(
                            TransferItem(
                                fileId = file.fileId,
                                fileName = file.name,
                                fileSize = file.size,
                                direction = "send",
                                status = "declined",
                                error = "توسط گیرنده رد شد",
                                sessionSeq = currentSessionSeq,
                                sessionToken = sess.token,
                                peerName = sess.peerName
                            )
                        )
                        continue
                    }

                    if (sess.role == "client") {
                        client.pushFile(sess, file)
                    } else {
                        server.outgoingOffers[file.fileId] = file
                        val sent = server.sendWsJson(
                            sess.token,
                            JSONObject().apply {
                                put("type", "FILE_OFFER")
                                put("fileId", file.fileId)
                                put("fileName", file.name)
                                put("fileSize", file.size)
                            }
                        )
                        if (!sent) {
                            server.outgoingOffers.remove(file.fileId)
                            upsertTransfer(
                                TransferItem(
                                    fileId = file.fileId,
                                    fileName = file.name,
                                    fileSize = file.size,
                                    direction = "send",
                                    status = "error",
                                    error = "ارتباط با دستگاه مقابل برقرار نیست",
                                    sessionSeq = currentSessionSeq,
                                    sessionToken = sess.token,
                                    peerName = sess.peerName
                                )
                            )
                        } else {
                            var ticks = 0
                            while (
                                server.outgoingOffers.containsKey(file.fileId) &&
                                sessionsMap.containsKey(sess.token) &&
                                !server.pausedIds.contains(file.fileId) &&
                                !server.cancelledIds.contains(file.fileId) &&
                                ticks < 36000
                            ) {
                                delay(100L)
                                ticks++
                            }
                        }
                    }
                }
            }
        }
    }

    private suspend fun waitForApproval(sess: PeerSession, file: OutgoingFile): Boolean {
        val cur = synchronized(transferMap) { transferMap[file.fileId] }
        if (cur != null && cur.transferred > 0L) return true

        val def = CompletableDeferred<Boolean>()
        approvalWaiters[file.fileId] = def
        upsertTransfer(
            TransferItem(
                fileId = file.fileId,
                fileName = file.name,
                fileSize = file.size,
                direction = "send",
                status = "waiting_accept",
                sessionSeq = currentSessionSeq,
                sessionToken = sess.token,
                peerName = sess.peerName
            )
        )
        val reqJson = JSONObject().apply {
            put("type", "TRANSFER_REQUEST")
            put("fileId", file.fileId)
            put("fileName", file.name)
            put("fileSize", file.size)
        }
        val sent = if (sess.role == "host") server.sendWsJson(sess.token, reqJson) else client.sendWsJson(sess.token, reqJson)
        if (!sent) {
            approvalWaiters.remove(file.fileId)
            return false
        }
        return try {
            withTimeout(300_000L) { def.await() }
        } catch (_: Exception) {
            false
        } finally {
            approvalWaiters.remove(file.fileId)
        }
    }

    override fun onBind(intent: Intent?): IBinder = binder

    override fun onDestroy() {
        stopAppHotspot()
        disconnect(null, notifyPeer = true)
        discovery.stop()
        server.stop()
        serviceScope.cancel()
        try { if (wakeLock?.isHeld == true) wakeLock?.release() } catch (_: Exception) {}
        try { if (wifiLock?.isHeld == true) wifiLock?.release() } catch (_: Exception) {}
        super.onDestroy()
    }

    fun regenerateCode(): String {
        val next = ProtocolConstants.generatePairCode()
        _codeFlow.value = next
        return next
    }

    suspend fun connectWithQrOrCode(rawInput: String): Pair<Boolean, String> {
        val parsed = ProtocolConstants.parseQrInput(rawInput)
            ?: return false to "کد یا QR معتبر نیست."
        if (parsed.code == _codeFlow.value && parsed.ip == null) {
            return false to "این کد متعلق به همین گوشی است! کد دستگاه مقابل را وارد کنید."
        }
        val ifaces = NetworkHelper.getLocalInterfaces()
        _interfacesFlow.value = ifaces
        return client.connectWithCode(parsed.code, parsed.ip, parsed.port, ifaces, discovery.peers.values)
    }

    @SuppressLint("MissingPermission")
    fun startAppHotspot(onResult: (Boolean, String) -> Unit) {
        val wm = applicationContext.getSystemService(Context.WIFI_SERVICE) as? WifiManager
        if (wm == null) {
            onResult(false, "سرویس وای‌فای در دسترس نیست")
            return
        }
        if (hotspotReservation != null && _hotspotFlow.value != null) {
            onResult(true, "هات‌اسپات فعال است")
            return
        }
        try {
            wm.startLocalOnlyHotspot(object : WifiManager.LocalOnlyHotspotCallback() {
                override fun onStarted(reservation: WifiManager.LocalOnlyHotspotReservation?) {
                    hotspotReservation = reservation
                    val cfg = reservation?.wifiConfiguration
                    val softAp = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) reservation?.softApConfiguration else null
                    val ssid = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
                        softAp?.ssid ?: cfg?.SSID ?: "FastDrop"
                    } else {
                        cfg?.SSID ?: "FastDrop"
                    }
                    val pass = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
                        softAp?.passphrase ?: cfg?.preSharedKey ?: ""
                    } else {
                        cfg?.preSharedKey ?: ""
                    }
                    _hotspotFlow.value = HotspotInfo(ssid.trim('"'), pass.trim('"'))
                    onResult(true, "هات‌اسپات FastDrop روشن شد!")
                }

                override fun onFailed(reason: Int) {
                    onResult(false, "امکان ساخت خودکار هات‌اسپات نیست (کد $reason). لطفاً از تنظیمات گوشی روشن کنید.")
                }

                override fun onStopped() {
                    hotspotReservation = null
                    _hotspotFlow.value = null
                }
            }, Handler(Looper.getMainLooper()))
        } catch (e: Exception) {
            onResult(false, "نیاز به مجوز مکان/وای‌فای یا روشن‌کردن دستی هات‌اسپات دارد.")
        }
    }

    fun stopAppHotspot() {
        try {
            hotspotReservation?.close()
        } catch (_: Exception) {
        }
        hotspotReservation = null
        _hotspotFlow.value = null
    }

    fun enqueueUris(uris: List<Uri>) {
        val targets = sessionsMap.values.toList()
        if (targets.isEmpty()) return
        serviceScope.launch {
            for (uri in uris) {
                val meta = NetworkHelper.queryUriMeta(applicationContext, uri)
                for (sess in targets) {
                    val fileId = UUID.randomUUID().toString().replace("-", "")
                    val outgoing = OutgoingFile(fileId, uri, meta.name, meta.size, sess.token, sess.peerName)
                    sendSources[fileId] = outgoing
                    upsertTransfer(
                        TransferItem(
                            fileId = fileId,
                            fileName = meta.name,
                            fileSize = meta.size,
                            direction = "send",
                            status = "queued",
                            sessionSeq = currentSessionSeq,
                            sessionToken = sess.token,
                            peerName = sess.peerName
                        )
                    )
                    sendChannel.send(outgoing)
                }
            }
        }
    }

    fun pauseTransfer(fileId: String) {
        val cur = synchronized(transferMap) { transferMap[fileId] }
        applyLocalPause(fileId)
        val tok = cur?.sessionToken ?: return
        val sess = sessionsMap[tok] ?: return
        val msg = JSONObject().put("type", "FILE_PAUSE").put("fileId", fileId)
        serviceScope.launch {
            if (sess.role == "host") server.sendWsJson(tok, msg) else client.sendWsJson(tok, msg)
        }
    }

    fun resumeTransfer(fileId: String) {
        val cur = synchronized(transferMap) { transferMap[fileId] } ?: return
        if (cur.status != "paused") return
        val sess = sessionsMap[cur.sessionToken] ?: return
        server.pausedIds.remove(fileId)
        client.pausedIds.remove(fileId)
        server.cancelledIds.remove(fileId)
        client.cancelledIds.remove(fileId)

        if (cur.direction == "send") {
            val outgoing = sendSources[fileId] ?: return
            if (sess.role == "host") {
                upsertTransfer(cur.copy(status = "queued", error = ""))
                server.outgoingOffers[outgoing.fileId] = outgoing
                serviceScope.launch {
                    server.sendWsJson(
                        sess.token,
                        JSONObject().apply {
                            put("type", "FILE_OFFER")
                            put("fileId", outgoing.fileId)
                            put("fileName", outgoing.name)
                            put("fileSize", outgoing.size)
                        }
                    )
                }
            } else {
                upsertTransfer(cur.copy(status = "queued", error = ""))
                serviceScope.launch { sendChannel.send(outgoing) }
            }
        } else if (cur.direction == "receive" && sess.role == "client") {
            serviceScope.launch {
                client.pullFile(sess, cur.fileId, cur.fileName, cur.fileSize)
            }
        }
    }

    fun cancelTransfer(fileId: String) {
        val cur = synchronized(transferMap) { transferMap[fileId] }
        applyLocalCancel(fileId)
        val tok = cur?.sessionToken ?: return
        val sess = sessionsMap[tok] ?: return
        val cancelMsg = JSONObject().put("type", "FILE_CANCEL").put("fileId", fileId)
        serviceScope.launch {
            if (sess.role == "host") server.sendWsJson(tok, cancelMsg) else client.sendWsJson(tok, cancelMsg)
        }
    }

    fun respondToRequest(fileId: String, accept: Boolean) {
        val tok = pendingIncomingTokens.remove(fileId)
        _incomingRequestsFlow.value = _incomingRequestsFlow.value.filterNot { it.fileId == fileId }
        if (tok == null) return
        val sess = sessionsMap[tok] ?: return
        val msg = JSONObject().put("type", if (accept) "TRANSFER_ACCEPT" else "TRANSFER_DECLINE").put("fileId", fileId)
        serviceScope.launch {
            if (sess.role == "host") server.sendWsJson(tok, msg) else client.sendWsJson(tok, msg)
        }
    }

    fun sendClipboardText(text: String) {
        if (text.isBlank()) return
        val msg = JSONObject().put("type", "CLIPBOARD_TEXT").put("text", text)
        serviceScope.launch {
            for (sess in sessionsMap.values.toList()) {
                if (sess.role == "host") server.sendWsJson(sess.token, msg) else client.sendWsJson(sess.token, msg)
            }
        }
    }

    private fun applyLocalPause(fileId: String) {
        server.pausedIds.add(fileId)
        client.pauseCall(fileId)
        synchronized(transferMap) {
            val cur = transferMap[fileId]
            if (cur != null && cur.status in listOf("queued", "waiting_accept", "transferring")) {
                transferMap[fileId] = cur.copy(status = "paused", error = "متوقف شده")
                _transfersFlow.value = transferMap.values.toList().reversed()
            }
        }
    }

    private fun applyLocalCancel(fileId: String) {
        server.cancelledIds.add(fileId)
        server.pausedIds.remove(fileId)
        server.outgoingOffers.remove(fileId)
        client.cancelCall(fileId)
        approvalWaiters.remove(fileId)?.complete(false)
        NetworkHelper.getPartFile(applicationContext, fileId).delete()
        synchronized(transferMap) {
            val cur = transferMap[fileId]
            if (cur != null && cur.status in listOf("queued", "waiting_accept", "transferring", "paused")) {
                transferMap[fileId] = cur.copy(status = "cancelled", error = "لغو شد")
                _transfersFlow.value = transferMap.values.toList().reversed()
            }
        }
    }

    fun disconnect(token: String?, notifyPeer: Boolean) {
        val tokens = if (token != null) listOf(token) else sessionsMap.keys.toList()
        for (tok in tokens) {
            val cur = sessionsMap.remove(tok) ?: continue
            if (notifyPeer) {
                val bye = JSONObject().put("type", "BYE")
                if (cur.role == "host") server.sendWsJson(tok, bye) else client.sendWsJson(tok, bye)
            }
            server.closeWs(tok)
            client.closeWs(tok)
            for ((fid, off) in server.outgoingOffers.entries.toList()) {
                if (off.sessionToken == tok) server.outgoingOffers.remove(fid)
            }
        }
        publishSessions()
    }

    private fun publishSessions() {
        val list = sessionsMap.values.toList()
        _sessionsFlow.value = list
        if (list.isEmpty()) {
            updateNotification("آماده انتقال فایل روی شبکه محلی")
        } else if (list.size == 1) {
            updateNotification("متصل به: ${list[0].peerName}")
        } else {
            updateNotification("متصل به ${list.size} دستگاه هم‌زمان")
        }
    }

    private fun handleWsMessage(token: String, raw: String) {
        val sess = sessionsMap[token] ?: return
        try {
            val obj = JSONObject(raw)
            when (obj.optString("type")) {
                "TRANSFER_REQUEST" -> {
                    val fid = obj.optString("fileId", "")
                    val fname = obj.optString("fileName", "file")
                    val fsize = obj.optLong("fileSize", 0L)
                    if (!requireApproval) {
                        val acc = JSONObject().put("type", "TRANSFER_ACCEPT").put("fileId", fid)
                        if (sess.role == "host") server.sendWsJson(token, acc) else client.sendWsJson(token, acc)
                    } else {
                        pendingIncomingTokens[fid] = token
                        _incomingRequestsFlow.value = _incomingRequestsFlow.value + IncomingRequest(
                            fid, token, sess.peerName, fname, fsize
                        )
                        playNotifyFeedback()
                    }
                }
                "TRANSFER_ACCEPT" -> {
                    val fid = obj.optString("fileId", "")
                    approvalWaiters.remove(fid)?.complete(true)
                }
                "TRANSFER_DECLINE" -> {
                    val fid = obj.optString("fileId", "")
                    approvalWaiters.remove(fid)?.complete(false)
                }
                "FILE_OFFER" -> {
                    if (sess.role == "client") {
                        val fid = obj.optString("fileId", UUID.randomUUID().toString())
                        val fname = obj.optString("fileName", "file")
                        val fsize = obj.optLong("fileSize", 0L)
                        serviceScope.launch { client.pullFile(sess, fid, fname, fsize) }
                    }
                }
                "FILE_PAUSE" -> {
                    val fid = obj.optString("fileId", "")
                    if (fid.isNotEmpty()) applyLocalPause(fid)
                }
                "FILE_CANCEL" -> {
                    val fid = obj.optString("fileId", "")
                    if (fid.isNotEmpty()) applyLocalCancel(fid)
                }
                "CLIPBOARD_TEXT" -> {
                    val txt = obj.optString("text", "")
                    if (txt.isNotEmpty()) {
                        _clipboardFlow.tryEmit(sess.peerName to txt)
                        playNotifyFeedback()
                    }
                }
                "BYE" -> disconnect(token, notifyPeer = false)
            }
        } catch (_: Exception) {
        }
    }

    private fun playNotifyFeedback() {
        if (!soundEnabled) return
        try {
            val uri = RingtoneManager.getDefaultUri(RingtoneManager.TYPE_NOTIFICATION)
            RingtoneManager.getRingtone(applicationContext, uri)?.play()
        } catch (_: Exception) {
        }
        try {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
                val vm = getSystemService(Context.VIBRATOR_MANAGER_SERVICE) as? VibratorManager
                vm?.defaultVibrator?.vibrate(VibrationEffect.createOneShot(110L, VibrationEffect.DEFAULT_AMPLITUDE))
            } else {
                @Suppress("DEPRECATION")
                val v = getSystemService(Context.VIBRATOR_SERVICE) as? Vibrator
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                    v?.vibrate(VibrationEffect.createOneShot(110L, VibrationEffect.DEFAULT_AMPLITUDE))
                } else {
                    @Suppress("DEPRECATION")
                    v?.vibrate(110L)
                }
            }
        } catch (_: Exception) {
        }
    }

    private fun upsertTransfer(item: TransferItem) {
        synchronized(transferMap) {
            val prev = transferMap[item.fileId]
            val seq = if (item.sessionSeq != 0) item.sessionSeq else (prev?.sessionSeq ?: currentSessionSeq)
            transferMap[item.fileId] = if (item.sessionSeq == seq) item else item.copy(sessionSeq = seq)
            _transfersFlow.value = transferMap.values.toList().reversed()
        }
    }

    private fun createNotificationChannel() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            val ch = NotificationChannel(
                "hamersal_channel",
                "سرویس انتقال FastDrop",
                NotificationManager.IMPORTANCE_LOW
            )
            getSystemService(NotificationManager::class.java)?.createNotificationChannel(ch)
        }
    }

    private fun buildNotification(text: String): Notification {
        val pi = PendingIntent.getActivity(
            this, 0, Intent(this, MainActivity::class.java),
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT
        )
        return NotificationCompat.Builder(this, "hamersal_channel")
            .setSmallIcon(R.mipmap.ic_launcher)
            .setContentTitle("FastDrop")
            .setContentText(text)
            .setContentIntent(pi)
            .setOngoing(true)
            .build()
    }

    private fun updateNotification(text: String) {
        getSystemService(NotificationManager::class.java)?.notify(101, buildNotification(text))
    }
}
