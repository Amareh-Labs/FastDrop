package ir.hamersal.app.net

import android.content.Context
import android.util.Base64
import ir.hamersal.app.model.OutgoingFile
import ir.hamersal.app.model.PeerSession
import ir.hamersal.app.model.ProtocolConstants
import ir.hamersal.app.model.TransferItem
import org.json.JSONObject
import java.io.BufferedOutputStream
import java.io.ByteArrayOutputStream
import java.io.EOFException
import java.io.FileOutputStream
import java.io.InputStream
import java.io.OutputStream
import java.io.RandomAccessFile
import java.net.InetSocketAddress
import java.net.ServerSocket
import java.net.Socket
import java.security.MessageDigest
import java.util.UUID
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.Executors

class LocalHttpServer(
    private val context: Context,
    private val deviceId: String,
    private val deviceName: String,
    private val getCode: () -> String,
    private val getSession: (String) -> PeerSession?,
    private val onPairedAsHost: (PeerSession) -> Unit,
    private val onHostWsMessage: (String, String) -> Unit,
    private val onHostWsClosed: (String) -> Unit,
    private val onTransferUpdated: (TransferItem) -> Unit,
    private val onFileReceived: (TransferItem) -> Unit
) {
    private val executor = Executors.newCachedThreadPool()
    private var serverSocket: ServerSocket? = null
    @Volatile
    private var running = false

    var boundPort: Int = ProtocolConstants.SERVER_TCP_PORTS.first()
        private set

    val outgoingOffers = ConcurrentHashMap<String, OutgoingFile>()
    val cancelledIds: MutableSet<String> = ConcurrentHashMap.newKeySet()
    val pausedIds: MutableSet<String> = ConcurrentHashMap.newKeySet()

    private val wsMap = ConcurrentHashMap<String, OutputStream>()
    private val wsLocks = ConcurrentHashMap<String, Any>()

    fun start(): Int {
        if (running) return boundPort
        var ss: ServerSocket? = null
        for (p in ProtocolConstants.SERVER_TCP_PORTS) {
            try {
                ss = ServerSocket().apply {
                    reuseAddress = true
                    bind(InetSocketAddress(p))
                }
                boundPort = p
                break
            } catch (_: Exception) {
            }
        }
        val socket = ss ?: throw IllegalStateException("No free port available")
        serverSocket = socket
        running = true

        executor.execute {
            while (running) {
                try {
                    val client = socket.accept()
                    executor.execute { handleConnection(client) }
                } catch (_: Exception) {
                    if (!running) break
                }
            }
        }
        return boundPort
    }

    fun stop() {
        running = false
        for (tok in wsMap.keys.toList()) closeWs(tok)
        try {
            serverSocket?.close()
        } catch (_: Exception) {
        }
        serverSocket = null
    }

    fun closeWs(token: String) {
        val lock = wsLocks[token] ?: Any()
        synchronized(lock) {
            try {
                wsMap.remove(token)?.close()
            } catch (_: Exception) {
            }
        }
        wsLocks.remove(token)
    }

    fun isWsConnected(token: String): Boolean = wsMap.containsKey(token)

    fun sendWsJson(token: String, json: JSONObject): Boolean {
        val lock = wsLocks[token] ?: return false
        val data = json.toString().toByteArray(Charsets.UTF_8)
        synchronized(lock) {
            val out = wsMap[token] ?: return false
            return try {
                writeWsFrame(out, 0x1, data)
                true
            } catch (_: Exception) {
                false
            }
        }
    }

    private fun handleConnection(socket: Socket) {
        var keepOpen = false
        try {
            socket.tcpNoDelay = true
            socket.receiveBufferSize = 2 * 1024 * 1024
            socket.sendBufferSize = 2 * 1024 * 1024
            socket.soTimeout = 120_000
            val input = socket.getInputStream()
            val output = socket.getOutputStream()

            val requestLine = readLineCrlf(input) ?: return
            val parts = requestLine.split(" ")
            if (parts.size < 2) return
            val method = parts[0].uppercase()
            val rawTarget = parts[1]
            val path = rawTarget.substringBefore('?')
            val query = parseQuery(rawTarget.substringAfter('?', ""))

            val headers = HashMap<String, String>()
            while (true) {
                val line = readLineCrlf(input) ?: break
                if (line.isEmpty()) break
                val colon = line.indexOf(':')
                if (colon > 0) {
                    headers[line.substring(0, colon).trim().lowercase()] = line.substring(colon + 1).trim()
                }
            }

            val remoteIp = socket.inetAddress?.hostAddress ?: ""

            when {
                method == "GET" && path == "/api/ping" -> {
                    val resp = JSONObject().apply {
                        put("app", ProtocolConstants.APP_TAG)
                        put("v", ProtocolConstants.PROTOCOL_VERSION)
                        put("deviceId", deviceId)
                        put("name", deviceName)
                        put("platform", "android")
                        put("port", boundPort)
                    }
                    sendJson(output, 200, "OK", resp)
                }

                method == "POST" && path == "/api/pair" -> {
                    val len = headers["content-length"]?.toIntOrNull() ?: 0
                    val bodyBytes = readExact(input, len)
                    val body = JSONObject(String(bodyBytes, Charsets.UTF_8))
                    val entered = body.optString("code", "").trim()
                    if (entered != getCode()) {
                        sendJson(output, 403, "Forbidden", JSONObject().apply {
                            put("ok", false)
                            put("error", "INVALID_CODE")
                        })
                        return
                    }
                    val token = UUID.randomUUID().toString().replace("-", "")
                    val newSession = PeerSession(
                        role = "host",
                        token = token,
                        peerIp = remoteIp,
                        peerPort = body.optInt("port", ProtocolConstants.SERVER_TCP_PORTS.first()),
                        peerName = body.optString("name", "دستگاه مقابل"),
                        peerPlatform = body.optString("platform", "unknown"),
                        peerDeviceId = body.optString("deviceId", UUID.randomUUID().toString())
                    )
                    onPairedAsHost(newSession)
                    sendJson(output, 200, "OK", JSONObject().apply {
                        put("ok", true)
                        put("sessionToken", token)
                        put("deviceId", deviceId)
                        put("name", deviceName)
                        put("platform", "android")
                    })
                }

                method == "GET" && path == "/api/ws" -> {
                    val token = query["token"] ?: ""
                    val sess = getSession(token)
                    if (sess == null || sess.role != "host") {
                        sendText(output, 401, "Unauthorized", "Unauthorized")
                        return
                    }
                    val wsKey = headers["sec-websocket-key"] ?: ""
                    if (wsKey.isEmpty()) {
                        sendText(output, 400, "Bad Request", "Missing Sec-WebSocket-Key")
                        return
                    }
                    val accept = computeWsAccept(wsKey)
                    val hs = ("HTTP/1.1 101 Switching Protocols\r\n" +
                        "Upgrade: websocket\r\n" +
                        "Connection: Upgrade\r\n" +
                        "Sec-WebSocket-Accept: $accept\r\n\r\n").toByteArray(Charsets.US_ASCII)
                    output.write(hs)
                    output.flush()

                    socket.soTimeout = 0
                    wsLocks[token] = Any()
                    wsMap[token] = output
                    keepOpen = true
                    wsReadLoop(input, output, token)
                }

                method == "GET" && path.startsWith("/api/upload-status/") -> {
                    val token = query["token"] ?: headers["x-session-token"] ?: ""
                    val sess = getSession(token)
                    if (sess == null || sess.role != "host") {
                        sendJson(output, 401, "Unauthorized", JSONObject().put("ok", false))
                        return
                    }
                    val fileId = path.removePrefix("/api/upload-status/")
                    val part = NetworkHelper.getPartFile(context, fileId)
                    val offset = if (part.exists()) part.length() else 0L
                    sendJson(output, 200, "OK", JSONObject().apply {
                        put("ok", true)
                        put("offset", offset)
                    })
                }

                method == "POST" && path == "/api/upload" -> {
                    val token = headers["x-session-token"] ?: ""
                    val sess = getSession(token)
                    if (sess == null || sess.role != "host") {
                        sendJson(output, 401, "Unauthorized", JSONObject().put("ok", false))
                        return
                    }
                    handleUpload(input, output, headers, sess)
                }

                method == "GET" && path.startsWith("/api/download/") -> {
                    val token = query["token"] ?: ""
                    val sess = getSession(token)
                    if (sess == null) {
                        sendText(output, 401, "Unauthorized", "Unauthorized")
                        return
                    }
                    val fileId = path.removePrefix("/api/download/")
                    handleDownload(output, fileId, token, headers["range"])
                }

                else -> {
                    sendText(output, 404, "Not Found", "Not Found")
                }
            }
        } catch (_: Exception) {
        } finally {
            if (!keepOpen) {
                try {
                    socket.close()
                } catch (_: Exception) {
                }
            }
        }
    }

    private fun handleUpload(input: InputStream, output: OutputStream, headers: Map<String, String>, sess: PeerSession) {
        val fileId = headers["x-file-id"] ?: UUID.randomUUID().toString()
        val b64 = headers["x-file-name-b64"] ?: ""
        val rawName = if (b64.isNotEmpty()) ProtocolConstants.decodeFilenameB64(b64)
        else headers["x-file-name"] ?: "file"
        val declaredSize = headers["x-file-size"]?.toLongOrNull() ?: (headers["content-length"]?.toLongOrNull() ?: 0L)
        val contentLength = headers["content-length"]?.toLongOrNull()
        val isChunked = headers["transfer-encoding"]?.contains("chunked", ignoreCase = true) == true
        var resumeOffset = maxOf(0L, headers["x-resume-offset"]?.toLongOrNull() ?: 0L)

        pausedIds.remove(fileId)
        val partFile = NetworkHelper.getPartFile(context, fileId)
        if (resumeOffset > 0L && partFile.exists()) {
            val len = partFile.length()
            if (len > resumeOffset) {
                RandomAccessFile(partFile, "rw").use { it.setLength(resumeOffset) }
            } else if (len < resumeOffset) {
                resumeOffset = len
            }
        } else {
            resumeOffset = 0L
            if (partFile.exists()) partFile.delete()
        }

        val safeName = ProtocolConstants.sanitizeFilename(rawName)
        var item = TransferItem(
            fileId = fileId,
            fileName = safeName,
            fileSize = declaredSize,
            direction = "receive",
            status = "transferring",
            transferred = resumeOffset,
            mimeType = NetworkHelper.guessMime(safeName),
            sessionToken = sess.token,
            peerName = sess.peerName
        )
        onTransferUpdated(item)

        val t0 = System.nanoTime()
        var lastUi = t0
        var received = resumeOffset
        val buf = ByteArray(ProtocolConstants.CHUNK_SIZE)
        val fos = FileOutputStream(partFile, resumeOffset > 0L)
        val bufOut = BufferedOutputStream(fos, 1024 * 1024)

        try {
            if (isChunked) {
                while (true) {
                    val sizeLine = readLineCrlf(input) ?: break
                    val chunkLen = sizeLine.substringBefore(';').trim().toIntOrNull(16) ?: 0
                    if (chunkLen == 0) {
                        readLineCrlf(input)
                        break
                    }
                    var rem = chunkLen
                    while (rem > 0) {
                        if (cancelledIds.contains(fileId)) throw InterruptedException("cancelled")
                        if (pausedIds.contains(fileId)) throw InterruptedException("paused")
                        val n = input.read(buf, 0, minOf(buf.size, rem))
                        if (n <= 0) throw EOFException("Unexpected EOF")
                        bufOut.write(buf, 0, n)
                        rem -= n
                        received += n
                        val now = System.nanoTime()
                        if (now - lastUi >= 120_000_000L) {
                            val sec = maxOf(0.001, (now - t0) / 1_000_000_000.0)
                            item = item.copy(transferred = received, speedBps = (received - resumeOffset) / sec)
                            onTransferUpdated(item)
                            lastUi = now
                        }
                    }
                    readLineCrlf(input)
                }
            } else {
                var remaining = contentLength ?: Long.MAX_VALUE
                while (remaining > 0) {
                    if (cancelledIds.contains(fileId)) throw InterruptedException("cancelled")
                    if (pausedIds.contains(fileId)) throw InterruptedException("paused")
                    val toRead = minOf(buf.size.toLong(), remaining).toInt()
                    val n = input.read(buf, 0, toRead)
                    if (n <= 0) break
                    bufOut.write(buf, 0, n)
                    remaining -= n
                    received += n
                    val now = System.nanoTime()
                    if (now - lastUi >= 120_000_000L) {
                        val sec = maxOf(0.001, (now - t0) / 1_000_000_000.0)
                        item = item.copy(transferred = received, speedBps = (received - resumeOffset) / sec)
                        onTransferUpdated(item)
                        lastUi = now
                    }
                }
            }
            bufOut.flush()
            bufOut.close()

            if (cancelledIds.contains(fileId)) throw InterruptedException("cancelled")
            if (pausedIds.contains(fileId)) throw InterruptedException("paused")

            if (declaredSize > 0L && received < declaredSize) {
                onTransferUpdated(item.copy(transferred = received, status = "paused", error = "متوقف شده"))
                sendJson(output, 499, "Paused", JSONObject().put("ok", false).put("paused", true))
                return
            }

            val saved = NetworkHelper.finalizePartToDownloads(context, partFile, safeName)
            val sec = maxOf(0.001, (System.nanoTime() - t0) / 1_000_000_000.0)
            val doneItem = item.copy(
                fileName = saved.fileName,
                fileSize = if (item.fileSize <= 0L) received else item.fileSize,
                transferred = received,
                speedBps = maxOf(0.0, (received - resumeOffset) / sec),
                savedUri = saved.uri,
                mimeType = saved.mimeType,
                status = "done"
            )
            onTransferUpdated(doneItem)
            onFileReceived(doneItem)
            sendJson(output, 200, "OK", JSONObject().apply {
                put("ok", true)
                put("savedName", saved.fileName)
                put("bytes", received)
            })
        } catch (e: InterruptedException) {
            try { bufOut.close() } catch (_: Exception) {}
            if (pausedIds.contains(fileId) || e.message == "paused") {
                onTransferUpdated(item.copy(transferred = received, status = "paused", error = "متوقف شده"))
                sendJson(output, 499, "Paused", JSONObject().put("ok", false))
            } else {
                partFile.delete()
                onTransferUpdated(item.copy(status = "cancelled", error = "لغو شد"))
                sendJson(output, 499, "Cancelled", JSONObject().put("ok", false))
            }
        } catch (e: Exception) {
            try { bufOut.close() } catch (_: Exception) {}
            if (pausedIds.contains(fileId)) {
                onTransferUpdated(item.copy(transferred = received, status = "paused", error = "متوقف شده"))
            } else if (declaredSize > 0L && received < declaredSize) {
                onTransferUpdated(item.copy(transferred = received, status = "paused", error = "ارتباط قطع شد (قابل ادامه)"))
            } else {
                partFile.delete()
                onTransferUpdated(item.copy(status = "error", error = e.message ?: "خطا در دریافت"))
            }
            sendJson(output, 500, "Error", JSONObject().put("ok", false))
        }
    }

    private fun handleDownload(output: OutputStream, fileId: String, token: String, rangeHeader: String?) {
        val offer = outgoingOffers[fileId]
        if (offer == null || offer.sessionToken != token) {
            sendText(output, 404, "Not Found", "Not Found")
            return
        }
        pausedIds.remove(fileId)

        var offset = 0L
        if (rangeHeader != null && rangeHeader.startsWith("bytes=")) {
            val startS = rangeHeader.substring(6).substringBefore('-').trim()
            offset = startS.toLongOrNull()?.coerceIn(0L, offer.size) ?: 0L
        }
        val remaining = offer.size - offset

        var item = TransferItem(
            fileId = fileId,
            fileName = offer.name,
            fileSize = offer.size,
            direction = "send",
            status = "transferring",
            transferred = offset,
            sessionToken = token,
            peerName = offer.peerName
        )
        onTransferUpdated(item)

        val t0 = System.nanoTime()
        var lastUi = t0
        var sent = offset
        val buf = ByteArray(ProtocolConstants.CHUNK_SIZE)
        var completed = false

        try {
            val hdr = if (offset > 0L) {
                ("HTTP/1.1 206 Partial Content\r\n" +
                    "Content-Type: application/octet-stream\r\n" +
                    "Content-Length: $remaining\r\n" +
                    "Content-Range: bytes $offset-${maxOf(offset, offer.size - 1)}/${offer.size}\r\n" +
                    "Accept-Ranges: bytes\r\n" +
                    "Connection: close\r\n\r\n")
            } else {
                ("HTTP/1.1 200 OK\r\n" +
                    "Content-Type: application/octet-stream\r\n" +
                    "Content-Length: $remaining\r\n" +
                    "Accept-Ranges: bytes\r\n" +
                    "Connection: close\r\n\r\n")
            }
            output.write(hdr.toByteArray(Charsets.US_ASCII))

            context.contentResolver.openInputStream(offer.uri)?.use { rawIn ->
                if (offset > 0L) {
                    var toSkip = offset
                    while (toSkip > 0L) {
                        val skipped = rawIn.skip(toSkip)
                        if (skipped <= 0L) {
                            val r = rawIn.read(buf, 0, minOf(buf.size.toLong(), toSkip).toInt())
                            if (r <= 0) break
                            toSkip -= r
                        } else {
                            toSkip -= skipped
                        }
                    }
                }
                while (true) {
                    if (cancelledIds.contains(fileId)) throw InterruptedException("cancelled")
                    if (pausedIds.contains(fileId)) throw InterruptedException("paused")
                    val n = rawIn.read(buf)
                    if (n <= 0) break
                    output.write(buf, 0, n)
                    sent += n
                    val now = System.nanoTime()
                    if (now - lastUi >= 120_000_000L) {
                        val sec = maxOf(0.001, (now - t0) / 1_000_000_000.0)
                        item = item.copy(transferred = sent, speedBps = (sent - offset) / sec)
                        onTransferUpdated(item)
                        lastUi = now
                    }
                }
            } ?: throw IllegalStateException("Cannot open file")
            output.flush()
            completed = (sent >= offer.size)
            if (completed) {
                val sec = maxOf(0.001, (System.nanoTime() - t0) / 1_000_000_000.0)
                onTransferUpdated(item.copy(transferred = sent, speedBps = (sent - offset) / sec, status = "done"))
            }
        } catch (e: InterruptedException) {
            if (pausedIds.contains(fileId) || e.message == "paused") {
                onTransferUpdated(item.copy(transferred = sent, status = "paused", error = "متوقف شده"))
            } else {
                onTransferUpdated(item.copy(status = "cancelled", error = "لغو شد"))
            }
        } catch (e: Exception) {
            when {
                cancelledIds.contains(fileId) -> onTransferUpdated(item.copy(status = "cancelled", error = "لغو شد"))
                pausedIds.contains(fileId) || sent < offer.size ->
                    onTransferUpdated(item.copy(transferred = sent, status = "paused", error = "متوقف شده"))
                else -> onTransferUpdated(item.copy(status = "error", error = e.message ?: "خطا در ارسال"))
            }
        } finally {
            if (completed || cancelledIds.contains(fileId)) {
                outgoingOffers.remove(fileId)
            }
        }
    }

    private fun wsReadLoop(input: InputStream, output: OutputStream, token: String) {
        val lock = wsLocks[token] ?: Any()
        try {
            while (running) {
                val b0 = input.read()
                if (b0 < 0) break
                val b1 = input.read()
                if (b1 < 0) break
                val opcode = b0 and 0x0F
                val masked = (b1 and 0x80) != 0
                var len = (b1 and 0x7F).toLong()
                if (len == 126L) {
                    val h = input.read()
                    val l = input.read()
                    if (h < 0 || l < 0) break
                    len = ((h shl 8) or l).toLong()
                } else if (len == 127L) {
                    val b = readExact(input, 8)
                    len = 0L
                    for (i in 0 until 8) len = (len shl 8) or (b[i].toLong() and 0xFFL)
                }
                val mask = if (masked) readExact(input, 4) else null
                if (len > 4 * 1024 * 1024) break
                val payload = readExact(input, len.toInt())
                if (mask != null) {
                    for (i in payload.indices) {
                        payload[i] = (payload[i].toInt() xor (mask[i % 4].toInt() and 0xFF)).toByte()
                    }
                }
                when (opcode) {
                    0x1 -> onHostWsMessage(token, String(payload, Charsets.UTF_8))
                    0x8 -> break
                    0x9 -> synchronized(lock) { writeWsFrame(output, 0xA, payload) }
                }
            }
        } catch (_: Exception) {
        } finally {
            closeWs(token)
            onHostWsClosed(token)
        }
    }

    private fun writeWsFrame(out: OutputStream, opcode: Int, payload: ByteArray) {
        out.write(0x80 or (opcode and 0x0F))
        val len = payload.size
        when {
            len <= 125 -> out.write(len)
            len <= 65535 -> {
                out.write(126)
                out.write((len ushr 8) and 0xFF)
                out.write(len and 0xFF)
            }
            else -> {
                out.write(127)
                val l = len.toLong()
                for (shift in 56 downTo 0 step 8) {
                    out.write(((l ushr shift) and 0xFF).toInt())
                }
            }
        }
        out.write(payload)
        out.flush()
    }

    private fun computeWsAccept(key: String): String {
        val md = MessageDigest.getInstance("SHA-1")
        val digest = md.digest((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").toByteArray(Charsets.US_ASCII))
        return Base64.encodeToString(digest, Base64.NO_WRAP)
    }

    private fun readLineCrlf(input: InputStream): String? {
        val baos = ByteArrayOutputStream()
        var prev = -1
        while (true) {
            val b = input.read()
            if (b == -1) return if (baos.size() == 0) null else baos.toString("UTF-8")
            if (b == '\n'.code) {
                val bytes = baos.toByteArray()
                val end = if (prev == '\r'.code && bytes.isNotEmpty()) bytes.size - 1 else bytes.size
                return String(bytes, 0, end, Charsets.UTF_8)
            }
            baos.write(b)
            prev = b
        }
    }

    private fun readExact(input: InputStream, count: Int): ByteArray {
        val out = ByteArray(count)
        var off = 0
        while (off < count) {
            val n = input.read(out, off, count - off)
            if (n <= 0) throw EOFException("Unexpected EOF")
            off += n
        }
        return out
    }

    private fun parseQuery(q: String): Map<String, String> {
        if (q.isEmpty()) return emptyMap()
        val map = HashMap<String, String>()
        for (pair in q.split('&')) {
            val eq = pair.indexOf('=')
            if (eq > 0) map[pair.substring(0, eq)] = pair.substring(eq + 1)
        }
        return map
    }

    private fun sendJson(out: OutputStream, status: Int, reason: String, json: JSONObject) {
        val bytes = json.toString().toByteArray(Charsets.UTF_8)
        val hdr = ("HTTP/1.1 $status $reason\r\n" +
            "Content-Type: application/json; charset=utf-8\r\n" +
            "Content-Length: ${bytes.size}\r\n" +
            "Connection: close\r\n\r\n").toByteArray(Charsets.US_ASCII)
        out.write(hdr)
        out.write(bytes)
        out.flush()
    }

    private fun sendText(out: OutputStream, status: Int, reason: String, text: String) {
        val bytes = text.toByteArray(Charsets.UTF_8)
        val hdr = ("HTTP/1.1 $status $reason\r\n" +
            "Content-Type: text/plain; charset=utf-8\r\n" +
            "Content-Length: ${bytes.size}\r\n" +
            "Connection: close\r\n\r\n").toByteArray(Charsets.US_ASCII)
        out.write(hdr)
        out.write(bytes)
        out.flush()
    }
}
