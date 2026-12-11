package ir.hamersal.app.net

import android.content.Context
import ir.hamersal.app.model.*
import kotlinx.coroutines.*
import kotlinx.coroutines.sync.Semaphore
import kotlinx.coroutines.sync.withPermit
import okhttp3.*
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.RequestBody.Companion.toRequestBody
import okio.BufferedSink
import org.json.JSONObject
import java.io.BufferedInputStream
import java.io.BufferedOutputStream
import java.io.FileOutputStream
import java.io.IOException
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.TimeUnit

class PeerClient(
    private val context: Context,
    private val deviceId: String,
    private val deviceName: String,
    private val getPort: () -> Int,
    private val onPairedAsClient: (PeerSession) -> Unit,
    private val onClientWsMessage: (String, String) -> Unit,
    private val onClientWsClosed: (String) -> Unit,
    private val onTransferUpdated: (TransferItem) -> Unit,
    private val onFileReceived: (TransferItem) -> Unit
) {
    private val probeClient = OkHttpClient.Builder()
        .connectTimeout(500, TimeUnit.MILLISECONDS)
        .readTimeout(900, TimeUnit.MILLISECONDS)
        .writeTimeout(900, TimeUnit.MILLISECONDS)
        .build()

    private val transferClient = OkHttpClient.Builder()
        .connectTimeout(10, TimeUnit.SECONDS)
        .readTimeout(0, TimeUnit.SECONDS)
        .writeTimeout(0, TimeUnit.SECONDS)
        .pingInterval(15, TimeUnit.SECONDS)
        .build()

    private val wsMap = ConcurrentHashMap<String, WebSocket>()
    val activeCalls = ConcurrentHashMap<String, Call>()
    val cancelledIds: MutableSet<String> = ConcurrentHashMap.newKeySet()
    val pausedIds: MutableSet<String> = ConcurrentHashMap.newKeySet()

    fun isWsConnected(token: String): Boolean = wsMap.containsKey(token)

    fun closeWs(token: String) {
        try {
            wsMap.remove(token)?.close(1000, "bye")
        } catch (_: Exception) {
        }
    }

    fun closeAllWs() {
        for (tok in wsMap.keys.toList()) closeWs(tok)
    }

    fun sendWsJson(token: String, json: JSONObject): Boolean {
        return wsMap[token]?.send(json.toString()) ?: false
    }

    fun pauseCall(fileId: String) {
        pausedIds.add(fileId)
        activeCalls.remove(fileId)?.cancel()
    }

    fun cancelCall(fileId: String) {
        cancelledIds.add(fileId)
        pausedIds.remove(fileId)
        activeCalls.remove(fileId)?.cancel()
        NetworkHelper.getPartFile(context, fileId).delete()
    }

    suspend fun connectWithCode(
        code: String,
        manualIp: String?,
        manualPort: Int?,
        interfaces: List<LocalIface>,
        discovered: Collection<DiscoveredPeer>
    ): Pair<Boolean, String> = withContext(Dispatchers.IO) {
        val cleanCode = code.trim()
        if (cleanCode.length < 4) {
            return@withContext false to "لطفاً کد ۶ رقمی دستگاه مقابل را وارد کنید."
        }
        if (interfaces.isEmpty() && manualIp.isNullOrBlank()) {
            return@withContext false to "هیچ شبکه وای‌فای یا هات‌اسپاتی یافت نشد. ابتدا به وای‌فای مشترک یا هات‌اسپات وصل شوید."
        }

        val candidates = ArrayList<Pair<String, Int>>()
        if (!manualIp.isNullOrBlank()) {
            if (manualPort != null) candidates.add(manualIp.trim() to manualPort)
            for (p in ProtocolConstants.SERVER_TCP_PORTS.take(3)) {
                val pair = manualIp.trim() to p
                if (pair !in candidates) candidates.add(pair)
            }
        } else {
            val targetHash = ProtocolConstants.hashCode(cleanCode)
            for (p in discovered) {
                if (p.codeHash == targetHash) candidates.add(p.ip to p.port)
            }
            for (p in discovered) {
                val pair = p.ip to p.port
                if (pair !in candidates) candidates.add(pair)
            }
        }

        for ((ip, port) in candidates) {
            val res = tryPair(ip, port, cleanCode)
            if (res.first == "paired") return@withContext true to res.second
        }

        val scanIps = NetworkHelper.getScanTargets(interfaces)
        if (scanIps.isEmpty()) {
            return@withContext false to "دستگاهی در شبکه محلی پیدا نشد."
        }

        val sem = Semaphore(80)
        val found = java.util.Collections.synchronizedList(ArrayList<Pair<String, Int>>())

        coroutineScope {
            scanIps.map { ip ->
                async {
                    sem.withPermit {
                        for (p in ProtocolConstants.SERVER_TCP_PORTS.take(2)) {
                            try {
                                val req = Request.Builder().url("http://$ip:$p/api/ping").get().build()
                                probeClient.newCall(req).execute().use { resp ->
                                    if (resp.isSuccessful) {
                                        val body = resp.body?.string() ?: ""
                                        val obj = JSONObject(body)
                                        if (obj.optString("app") == ProtocolConstants.APP_TAG &&
                                            obj.optString("deviceId") != deviceId
                                        ) {
                                            found.add(ip to p)
                                        }
                                        return@withPermit
                                    }
                                }
                            } catch (_: Exception) {
                            }
                        }
                    }
                }
            }.awaitAll()
        }

        if (found.isEmpty()) {
            return@withContext false to "هیچ دستگاهی با برنامه FastDrop روی این وای‌فای/هات‌اسپات پیدا نشد."
        }

        var wrongCode = false
        for ((ip, port) in found) {
            val res = tryPair(ip, port, cleanCode)
            if (res.first == "paired") return@withContext true to res.second
            if (res.first == "wrong_code") wrongCode = true
        }

        return@withContext if (wrongCode) {
            false to "کد وارد شده با کد دستگاه مقابل مطابقت ندارد."
        } else {
            false to "امکان اتصال به دستگاه مقابل برقرار نشد."
        }
    }

    private fun tryPair(ip: String, port: Int, code: String): Pair<String, String> {
        return try {
            val payload = JSONObject().apply {
                put("code", code)
                put("deviceId", deviceId)
                put("name", deviceName)
                put("platform", "android")
                put("port", getPort())
            }.toString()

            val req = Request.Builder()
                .url("http://$ip:$port/api/pair")
                .post(payload.toRequestBody("application/json; charset=utf-8".toMediaType()))
                .build()

            probeClient.newCall(req).execute().use { resp ->
                if (resp.code == 403) return "wrong_code" to "کد اشتباه است"
                if (!resp.isSuccessful) return "error" to "HTTP ${resp.code}"
                val data = JSONObject(resp.body?.string() ?: "{}")
                if (!data.optBoolean("ok", false)) return "wrong_code" to "کد اشتباه است"

                val token = data.getString("sessionToken")
                val peerName = data.optString("name", "دستگاه مقابل")
                val sess = PeerSession(
                    role = "client",
                    token = token,
                    peerIp = ip,
                    peerPort = port,
                    peerName = peerName,
                    peerPlatform = data.optString("platform", "unknown"),
                    peerDeviceId = data.optString("deviceId", "")
                )
                onPairedAsClient(sess)
                openWebSocket(sess)
                "paired" to "متصل شد به $peerName"
            }
        } catch (e: Exception) {
            "error" to (e.message ?: "error")
        }
    }

    private fun openWebSocket(sess: PeerSession) {
        closeWs(sess.token)
        val req = Request.Builder()
            .url("ws://${sess.peerIp}:${sess.peerPort}/api/ws?token=${sess.token}")
            .build()
        val ws = transferClient.newWebSocket(req, object : WebSocketListener() {
            override fun onOpen(webSocket: WebSocket, response: Response) {
                val hello = JSONObject().apply {
                    put("type", "HELLO")
                    put("name", deviceName)
                    put("platform", "android")
                    put("deviceId", deviceId)
                }
                webSocket.send(hello.toString())
            }

            override fun onMessage(webSocket: WebSocket, text: String) {
                onClientWsMessage(sess.token, text)
            }

            override fun onClosed(webSocket: WebSocket, code: Int, reason: String) {
                wsMap.remove(sess.token, webSocket)
                onClientWsClosed(sess.token)
            }

            override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) {
                wsMap.remove(sess.token, webSocket)
                onClientWsClosed(sess.token)
            }
        })
        wsMap[sess.token] = ws
    }

    fun pushFile(sess: PeerSession, file: OutgoingFile) {
        pausedIds.remove(file.fileId)
        var offset = 0L
        try {
            val statusReq = Request.Builder()
                .url("http://${sess.peerIp}:${sess.peerPort}/api/upload-status/${file.fileId}?token=${sess.token}")
                .get()
                .build()
            probeClient.newCall(statusReq).execute().use { sresp ->
                if (sresp.isSuccessful) {
                    val obj = JSONObject(sresp.body?.string() ?: "{}")
                    offset = obj.optLong("offset", 0L).coerceIn(0L, file.size)
                }
            }
        } catch (_: Exception) {
            offset = 0L
        }

        val remaining = file.size - offset
        var item = TransferItem(
            fileId = file.fileId,
            fileName = file.name,
            fileSize = file.size,
            direction = "send",
            status = "transferring",
            transferred = offset,
            sessionToken = sess.token,
            peerName = sess.peerName
        )
        onTransferUpdated(item)

        val startOffset = offset
        val body = object : RequestBody() {
            override fun contentType() = "application/octet-stream".toMediaType()
            override fun contentLength() = remaining

            override fun writeTo(sink: BufferedSink) {
                val t0 = System.nanoTime()
                var lastUi = t0
                var sent = startOffset
                val buf = ByteArray(ProtocolConstants.CHUNK_SIZE)
                context.contentResolver.openInputStream(file.uri)?.use { rawIn ->
                    if (startOffset > 0L) {
                        var toSkip = startOffset
                        while (toSkip > 0L) {
                            val sk = rawIn.skip(toSkip)
                            if (sk <= 0L) {
                                val r = rawIn.read(buf, 0, minOf(buf.size.toLong(), toSkip).toInt())
                                if (r <= 0) break
                                toSkip -= r
                            } else {
                                toSkip -= sk
                            }
                        }
                    }
                    while (true) {
                        if (cancelledIds.contains(file.fileId)) throw IOException("Cancelled")
                        if (pausedIds.contains(file.fileId)) throw IOException("Paused")
                        val n = rawIn.read(buf)
                        if (n <= 0) break
                        sink.write(buf, 0, n)
                        sent += n
                        val now = System.nanoTime()
                        if (now - lastUi >= 120_000_000L) {
                            val sec = maxOf(0.001, (now - t0) / 1_000_000_000.0)
                            item = item.copy(transferred = sent, speedBps = (sent - startOffset) / sec)
                            onTransferUpdated(item)
                            lastUi = now
                        }
                    }
                } ?: throw IOException("Cannot read file")
            }
        }

        val req = Request.Builder()
            .url("http://${sess.peerIp}:${sess.peerPort}/api/upload")
            .header("X-Session-Token", sess.token)
            .header("X-File-Id", file.fileId)
            .header("X-File-Name-B64", ProtocolConstants.encodeFilenameB64(file.name))
            .header("X-File-Size", file.size.toString())
            .header("X-Resume-Offset", offset.toString())
            .post(body)
            .build()

        val t0 = System.nanoTime()
        val call = transferClient.newCall(req)
        activeCalls[file.fileId] = call
        try {
            call.execute().use { resp ->
                if (resp.isSuccessful) {
                    val sec = maxOf(0.001, (System.nanoTime() - t0) / 1_000_000_000.0)
                    onTransferUpdated(
                        item.copy(transferred = file.size, speedBps = remaining / sec, status = "done")
                    )
                } else {
                    when {
                        pausedIds.contains(file.fileId) ->
                            onTransferUpdated(item.copy(status = "paused", error = "متوقف شده"))
                        cancelledIds.contains(file.fileId) ->
                            onTransferUpdated(item.copy(status = "cancelled", error = "لغو شد"))
                        else ->
                            onTransferUpdated(item.copy(status = "error", error = "HTTP ${resp.code}"))
                    }
                }
            }
        } catch (e: Exception) {
            when {
                pausedIds.contains(file.fileId) ->
                    onTransferUpdated(item.copy(status = "paused", error = "متوقف شده"))
                cancelledIds.contains(file.fileId) ->
                    onTransferUpdated(item.copy(status = "cancelled", error = "لغو شد"))
                call.isCanceled() ->
                    onTransferUpdated(item.copy(status = "paused", error = "متوقف شده"))
                else ->
                    onTransferUpdated(item.copy(status = "error", error = e.message ?: "خطا در ارسال"))
            }
        } finally {
            activeCalls.remove(file.fileId)
        }
    }

    fun pullFile(sess: PeerSession, fileId: String, fileName: String, fileSize: Long) {
        pausedIds.remove(fileId)
        val partFile = NetworkHelper.getPartFile(context, fileId)
        var offset = if (partFile.exists()) partFile.length() else 0L
        val safeName = ProtocolConstants.sanitizeFilename(fileName)

        var item = TransferItem(
            fileId = fileId,
            fileName = safeName,
            fileSize = fileSize,
            direction = "receive",
            status = "transferring",
            transferred = offset,
            mimeType = NetworkHelper.guessMime(safeName),
            sessionToken = sess.token,
            peerName = sess.peerName
        )
        onTransferUpdated(item)

        val reqBuilder = Request.Builder()
            .url("http://${sess.peerIp}:${sess.peerPort}/api/download/$fileId?token=${sess.token}")
            .get()
        if (offset > 0L) {
            reqBuilder.header("Range", "bytes=$offset-")
        }

        val t0 = System.nanoTime()
        var lastUi = t0
        var received = offset
        val buf = ByteArray(ProtocolConstants.CHUNK_SIZE)
        val call = transferClient.newCall(reqBuilder.build())
        activeCalls[fileId] = call
        var bufOut: BufferedOutputStream? = null

        try {
            call.execute().use { resp ->
                if (!resp.isSuccessful && resp.code != 206) throw IOException("HTTP ${resp.code}")
                val append = offset > 0L && resp.code == 206
                if (!append) {
                    offset = 0L
                    received = 0L
                }
                bufOut = BufferedOutputStream(FileOutputStream(partFile, append), 1024 * 1024)
                val stream = resp.body?.byteStream() ?: throw IOException("Empty response")
                BufferedInputStream(stream, 1024 * 1024).use { inStream ->
                    while (true) {
                        if (cancelledIds.contains(fileId)) throw IOException("Cancelled")
                        if (pausedIds.contains(fileId)) throw IOException("Paused")
                        val n = inStream.read(buf)
                        if (n <= 0) break
                        bufOut!!.write(buf, 0, n)
                        received += n
                        val now = System.nanoTime()
                        if (now - lastUi >= 120_000_000L) {
                            val sec = maxOf(0.001, (now - t0) / 1_000_000_000.0)
                            item = item.copy(transferred = received, speedBps = (received - offset) / sec)
                            onTransferUpdated(item)
                            lastUi = now
                        }
                    }
                }
            }
            bufOut?.flush()
            bufOut?.close()
            bufOut = null

            if (cancelledIds.contains(fileId)) throw IOException("Cancelled")
            if (pausedIds.contains(fileId)) throw IOException("Paused")

            if (fileSize > 0L && received < fileSize) {
                onTransferUpdated(item.copy(transferred = received, status = "paused", error = "متوقف شده"))
                return
            }

            val saved = NetworkHelper.finalizePartToDownloads(context, partFile, safeName)
            val sec = maxOf(0.001, (System.nanoTime() - t0) / 1_000_000_000.0)
            val doneItem = item.copy(
                fileName = saved.fileName,
                fileSize = if (item.fileSize <= 0L) received else item.fileSize,
                transferred = received,
                speedBps = maxOf(0.0, (received - offset) / sec),
                savedUri = saved.uri,
                mimeType = saved.mimeType,
                status = "done"
            )
            onTransferUpdated(doneItem)
            onFileReceived(doneItem)
        } catch (e: Exception) {
            try { bufOut?.close() } catch (_: Exception) {}
            when {
                pausedIds.contains(fileId) ->
                    onTransferUpdated(item.copy(transferred = received, status = "paused", error = "متوقف شده"))
                cancelledIds.contains(fileId) -> {
                    partFile.delete()
                    onTransferUpdated(item.copy(status = "cancelled", error = "لغو شد"))
                }
                call.isCanceled() || (fileSize > 0L && received < fileSize) ->
                    onTransferUpdated(item.copy(transferred = received, status = "paused", error = "متوقف شد (قابل ادامه)"))
                else -> {
                    partFile.delete()
                    onTransferUpdated(item.copy(status = "error", error = e.message ?: "خطا در دریافت"))
                }
            }
        } finally {
            activeCalls.remove(fileId)
        }
    }
}
