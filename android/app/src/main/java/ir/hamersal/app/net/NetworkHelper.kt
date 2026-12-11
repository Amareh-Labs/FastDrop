package ir.hamersal.app.net

import android.content.ContentValues
import android.content.Context
import android.net.ConnectivityManager
import android.net.NetworkCapabilities
import android.net.Uri
import android.net.wifi.WifiManager
import android.os.Build
import android.os.Environment
import android.provider.MediaStore
import android.provider.OpenableColumns
import android.webkit.MimeTypeMap
import ir.hamersal.app.model.LocalIface
import ir.hamersal.app.model.ProtocolConstants
import java.io.BufferedInputStream
import java.io.BufferedOutputStream
import java.io.File
import java.io.FileInputStream
import java.io.FileOutputStream
import java.io.OutputStream
import java.net.Inet4Address
import java.net.NetworkInterface

object NetworkHelper {

    fun isWifiEnabledOrConnected(context: Context): Boolean {
        try {
            val wm = context.applicationContext.getSystemService(Context.WIFI_SERVICE) as? WifiManager
            if (wm != null && wm.isWifiEnabled) return true
        } catch (_: Exception) {
        }
        try {
            val cm = context.getSystemService(Context.CONNECTIVITY_SERVICE) as? ConnectivityManager
            val net = cm?.activeNetwork ?: return false
            val caps = cm.getNetworkCapabilities(net) ?: return false
            return caps.hasTransport(NetworkCapabilities.TRANSPORT_WIFI)
        } catch (_: Exception) {
        }
        return false
    }

    fun getLocalInterfaces(): List<LocalIface> {
        val list = mutableListOf<LocalIface>()
        val seen = HashSet<String>()
        try {
            val ifaces = NetworkInterface.getNetworkInterfaces() ?: return emptyList()
            while (ifaces.hasMoreElements()) {
                val nif = ifaces.nextElement()
                if (!nif.isUp || nif.isLoopback) continue
                val nifName = nif.name ?: ""
                val lower = nifName.lowercase()
                if (lower.startsWith("tun") || lower.startsWith("ppp") || lower.startsWith("rmnet") || lower.startsWith("ccmni")) {
                    continue
                }
                for (ia in nif.interfaceAddresses) {
                    val addr = ia.address
                    if (addr is Inet4Address && !addr.isLoopbackAddress && !addr.isLinkLocalAddress && addr.isSiteLocalAddress) {
                        val ip = addr.hostAddress ?: continue
                        if (!seen.add(ip)) continue
                        val prefix = ia.networkPrefixLength.toInt().coerceIn(8, 30)
                        val bcast = ia.broadcast?.hostAddress ?: computeBroadcast(ip, prefix)
                        val isHotspot = lower.contains("ap") || lower.contains("swlan") || lower.contains("rndis") ||
                            ip.startsWith("192.168.43.") || ip.startsWith("192.168.137.")
                        list.add(
                            LocalIface(
                                ip = ip,
                                broadcast = bcast,
                                prefixLength = prefix,
                                name = nifName,
                                isHotspot = isHotspot
                            )
                        )
                    }
                }
            }
        } catch (_: Exception) {
        }
        list.sortBy { if (it.isHotspot || it.name.lowercase().startsWith("wlan")) 0 else 1 }
        return list
    }

    private fun computeBroadcast(ip: String, prefix: Int): String {
        val parts = ip.split(".").map { it.toIntOrNull() ?: 0 }
        if (parts.size != 4) return "255.255.255.255"
        val ipInt = (parts[0] shl 24) or (parts[1] shl 16) or (parts[2] shl 8) or parts[3]
        val mask = if (prefix == 0) 0 else (-1 shl (32 - prefix))
        val bcast = ipInt or mask.inv()
        return "${(bcast ushr 24) and 0xFF}.${(bcast ushr 16) and 0xFF}.${(bcast ushr 8) and 0xFF}.${bcast and 0xFF}"
    }

    fun getScanTargets(interfaces: List<LocalIface>): List<String> {
        val ownIps = interfaces.map { it.ip }.toSet()
        val targets = LinkedHashSet<String>()
        for (iface in interfaces) {
            val parts = iface.ip.split(".")
            if (parts.size != 4) continue
            val prefix = "${parts[0]}.${parts[1]}.${parts[2]}."
            for (host in 1..254) {
                val candidate = "$prefix$host"
                if (candidate !in ownIps) {
                    targets.add(candidate)
                }
            }
        }
        return targets.toList()
    }

    data class UriMeta(val name: String, val size: Long, val mimeType: String)

    fun queryUriMeta(context: Context, uri: Uri): UriMeta {
        var name = "file_${System.currentTimeMillis()}"
        var size = -1L
        context.contentResolver.query(uri, null, null, null, null)?.use { cursor ->
            if (cursor.moveToFirst()) {
                val nameIdx = cursor.getColumnIndex(OpenableColumns.DISPLAY_NAME)
                val sizeIdx = cursor.getColumnIndex(OpenableColumns.SIZE)
                if (nameIdx >= 0) {
                    cursor.getString(nameIdx)?.let { if (it.isNotBlank()) name = it }
                }
                if (sizeIdx >= 0 && !cursor.isNull(sizeIdx)) {
                    size = cursor.getLong(sizeIdx)
                }
            }
        }
        if (size < 0L) {
            try {
                context.contentResolver.openAssetFileDescriptor(uri, "r")?.use { afd ->
                    if (afd.length >= 0) size = afd.length
                }
            } catch (_: Exception) {
            }
        }
        val mime = context.contentResolver.getType(uri) ?: guessMime(name)
        return UriMeta(ProtocolConstants.sanitizeFilename(name), maxOf(0L, size), mime)
    }

    fun guessMime(filename: String): String {
        val ext = filename.substringAfterLast('.', "").lowercase()
        if (ext.isNotEmpty()) {
            MimeTypeMap.getSingleton().getMimeTypeFromExtension(ext)?.let { return it }
        }
        return "application/octet-stream"
    }

    fun getPartFile(context: Context, fileId: String): File {
        val dir = File(context.filesDir, "fdpart")
        if (!dir.exists()) dir.mkdirs()
        return File(dir, "$fileId.part")
    }

    data class SavedFile(val uri: Uri?, val fileName: String, val mimeType: String)

    fun finalizePartToDownloads(context: Context, partFile: File, rawFileName: String): SavedFile {
        val safeName = ProtocolConstants.sanitizeFilename(rawFileName)
        val mime = guessMime(safeName)

        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            val resolver = context.contentResolver
            val values = ContentValues().apply {
                put(MediaStore.Downloads.DISPLAY_NAME, safeName)
                put(MediaStore.Downloads.MIME_TYPE, mime)
                put(MediaStore.Downloads.RELATIVE_PATH, Environment.DIRECTORY_DOWNLOADS + "/FastDrop")
                put(MediaStore.Downloads.IS_PENDING, 1)
            }
            val itemUri = resolver.insert(MediaStore.Downloads.EXTERNAL_CONTENT_URI, values)
                ?: throw IllegalStateException("Cannot create download entry")
            try {
                resolver.openOutputStream(itemUri)?.use { out ->
                    BufferedOutputStream(out, 1024 * 1024).use { bos ->
                        BufferedInputStream(FileInputStream(partFile), 1024 * 1024).use { bis ->
                            val buf = ByteArray(ProtocolConstants.CHUNK_SIZE)
                            while (true) {
                                val n = bis.read(buf)
                                if (n <= 0) break
                                bos.write(buf, 0, n)
                            }
                            bos.flush()
                        }
                    }
                } ?: throw IllegalStateException("Cannot open output stream")

                val doneValues = ContentValues().apply {
                    put(MediaStore.Downloads.IS_PENDING, 0)
                }
                resolver.update(itemUri, doneValues, null, null)

                var finalName = safeName
                resolver.query(itemUri, arrayOf(OpenableColumns.DISPLAY_NAME), null, null, null)?.use { c ->
                    if (c.moveToFirst()) c.getString(0)?.let { finalName = it }
                }
                partFile.delete()
                return SavedFile(itemUri, finalName, mime)
            } catch (e: Exception) {
                try {
                    resolver.delete(itemUri, null, null)
                } catch (_: Exception) {
                }
                throw e
            }
        } else {
            @Suppress("DEPRECATION")
            val dir = File(
                Environment.getExternalStoragePublicDirectory(Environment.DIRECTORY_DOWNLOADS),
                "FastDrop"
            )
            dir.mkdirs()
            var dest = File(dir, safeName)
            if (dest.exists()) {
                val stem = dest.nameWithoutExtension
                val ext = if (dest.extension.isNotEmpty()) ".${dest.extension}" else ""
                var idx = 1
                while (dest.exists()) {
                    dest = File(dir, "$stem ($idx)$ext")
                    idx++
                }
            }
            BufferedOutputStream(FileOutputStream(dest), 1024 * 1024).use { bos ->
                BufferedInputStream(FileInputStream(partFile), 1024 * 1024).use { bis ->
                    val buf = ByteArray(ProtocolConstants.CHUNK_SIZE)
                    while (true) {
                        val n = bis.read(buf)
                        if (n <= 0) break
                        bos.write(buf, 0, n)
                    }
                    bos.flush()
                }
            }
            partFile.delete()
            return SavedFile(Uri.fromFile(dest), dest.name, mime)
        }
    }
}
