package ir.hamersal.app

import android.Manifest
import android.animation.ObjectAnimator
import android.content.ClipData
import android.content.ClipboardManager
import android.content.ComponentName
import android.content.Context
import android.content.Intent
import android.content.ServiceConnection
import android.content.pm.PackageManager
import android.graphics.Bitmap
import android.graphics.Color
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.IBinder
import android.provider.Settings
import android.text.InputFilter
import android.text.InputType
import android.view.Gravity
import android.view.LayoutInflater
import android.view.MotionEvent
import android.view.View
import android.view.ViewGroup
import android.view.animation.DecelerateInterpolator
import android.view.animation.OvershootInterpolator
import android.widget.EditText
import android.widget.ImageView
import android.widget.LinearLayout
import android.widget.TextView
import android.widget.Toast
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AlertDialog
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.ContextCompat
import androidx.recyclerview.widget.LinearLayoutManager
import androidx.recyclerview.widget.RecyclerView
import com.google.zxing.BarcodeFormat
import com.google.zxing.EncodeHintType
import com.google.zxing.qrcode.QRCodeWriter
import ir.hamersal.app.databinding.ActivityMainBinding
import ir.hamersal.app.databinding.ItemTransferBinding
import ir.hamersal.app.model.IncomingRequest
import ir.hamersal.app.model.ProtocolConstants
import ir.hamersal.app.model.TransferItem
import ir.hamersal.app.net.NetworkHelper
import kotlinx.coroutines.*
import kotlinx.coroutines.flow.collectLatest
import java.util.Locale

class MainActivity : AppCompatActivity() {

    private lateinit var binding: ActivityMainBinding
    private var service: TransferService? = null
    private var bound = false
    private val uiScope = CoroutineScope(SupervisorJob() + Dispatchers.Main)
    private var collectorsJob: Job? = null
    private var splashDone = false
    private var wifiSkipped = false
    private var allTransfers: List<TransferItem> = emptyList()
    private var lastSessionSeq: Int = -1
    private var lastReceivedClip: String = ""
    private var pendingShareUris: MutableList<Uri> = ArrayList()
    private var pendingHotspotRetry = false

    private val adapter = TransferAdapter(
        onOpenClick = { item ->
            val uri = item.savedUri ?: return@TransferAdapter
            try {
                val intent = Intent(Intent.ACTION_VIEW).apply {
                    setDataAndType(uri, item.mimeType)
                    addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
                }
                startActivity(Intent.createChooser(intent, "باز کردن فایل"))
            } catch (_: Exception) {
                Toast.makeText(this, "برنامه‌ای برای باز کردن این فایل یافت نشد.", Toast.LENGTH_SHORT).show()
            }
        },
        onPauseResumeClick = { item ->
            val s = service ?: return@TransferAdapter
            if (item.status == "paused") s.resumeTransfer(item.fileId) else s.pauseTransfer(item.fileId)
        },
        onCancelClick = { item ->
            service?.cancelTransfer(item.fileId)
        }
    )

    private val qrLauncher = registerForActivityResult(ActivityResultContracts.StartActivityForResult()) { res ->
        if (res.resultCode == RESULT_OK) {
            val contents = res.data?.getStringExtra(QrScannerActivity.EXTRA_QR_RESULT) ?: return@registerForActivityResult
            connectUsingInput(contents)
        }
    }

    private val cameraPermLauncher = registerForActivityResult(ActivityResultContracts.RequestPermission()) { granted ->
        if (granted) launchQrScanner()
        else Toast.makeText(this, "برای اسکن QR نیاز به اجازه دوربین است.", Toast.LENGTH_SHORT).show()
    }

    private val hotspotPermLauncher = registerForActivityResult(ActivityResultContracts.RequestMultiplePermissions()) { _ ->
        if (pendingHotspotRetry) {
            pendingHotspotRetry = false
            triggerHotspotStart()
        }
    }

    private val pickAnyFiles = registerForActivityResult(ActivityResultContracts.OpenMultipleDocuments()) { uris ->
        if (uris.isNotEmpty()) service?.enqueueUris(uris)
    }

    private val pickMediaFiles = registerForActivityResult(ActivityResultContracts.OpenMultipleDocuments()) { uris ->
        if (uris.isNotEmpty()) service?.enqueueUris(uris)
    }

    private val permissionLauncher = registerForActivityResult(ActivityResultContracts.RequestMultiplePermissions()) { _ -> }

    private val conn = object : ServiceConnection {
        override fun onServiceConnected(name: ComponentName?, binder: IBinder?) {
            val s = (binder as TransferService.LocalBinder).getService()
            service = s
            bound = true
            observeService(s)
            flushPendingSharesIfConnected()
        }

        override fun onServiceDisconnected(name: ComponentName?) {
            bound = false
            service = null
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        binding = ActivityMainBinding.inflate(layoutInflater)
        setContentView(binding.root)

        binding.rvTransfers.layoutManager = LinearLayoutManager(this)
        binding.rvTransfers.adapter = adapter

        requestHelpfulPermissions()
        extractShareIntent(intent)

        val svcIntent = Intent(this, TransferService::class.java)
        ContextCompat.startForegroundService(this, svcIntent)
        bindService(svcIntent, conn, Context.BIND_AUTO_CREATE)

        attachButtonSpring(
            binding.btnOpenWifiSettings,
            binding.btnWifiPromptHotspot,
            binding.btnRecheckWifi,
            binding.btnSkipWifi,
            binding.btnBottomHotspot,
            binding.btnShowMyQr,
            binding.btnCopyCode,
            binding.btnRegenCode,
            binding.btnConnect,
            binding.btnScanQr,
            binding.btnAddPeer,
            binding.btnDisconnect,
            binding.btnSendClipboard,
            binding.btnPickFiles,
            binding.btnPickMedia
        )

        binding.btnOpenWifiSettings.setOnClickListener {
            try {
                startActivity(Intent(Settings.ACTION_WIFI_SETTINGS))
            } catch (_: Exception) {
                Toast.makeText(this, "لطفاً از نوار اعلان وای‌فای را روشن کنید.", Toast.LENGTH_SHORT).show()
            }
        }

        binding.btnWifiPromptHotspot.setOnClickListener { startHotspotWithPermission() }
        binding.btnBottomHotspot.setOnClickListener { startHotspotWithPermission() }
        binding.btnShowMyQr.setOnClickListener { showMyQrDialog() }
        binding.btnStopHotspot.setOnClickListener { service?.stopAppHotspot() }

        binding.btnRecheckWifi.setOnClickListener {
            if (NetworkHelper.isWifiEnabledOrConnected(this)) {
                binding.tvWifiCheckMsg.text = ""
                transitionScreen(binding.wifiPromptContainer, binding.mainContainer)
            } else {
                binding.tvWifiCheckMsg.text = "وای‌فای هنوز خاموش است! می‌توانید روشن کنید یا Skip بزنید."
            }
        }

        binding.btnSkipWifi.setOnClickListener {
            wifiSkipped = true
            transitionScreen(binding.wifiPromptContainer, binding.mainContainer)
        }

        binding.btnCopyCode.setOnClickListener {
            val code = service?.codeFlow?.value ?: return@setOnClickListener
            val cm = getSystemService(Context.CLIPBOARD_SERVICE) as ClipboardManager
            cm.setPrimaryClip(ClipData.newPlainText("FastDrop Code", code))
            Toast.makeText(this, "کد کپی شد", Toast.LENGTH_SHORT).show()
        }

        binding.btnRegenCode.setOnClickListener { service?.regenerateCode() }

        binding.btnConnect.setOnClickListener {
            val raw = binding.etPeerCode.text?.toString()?.trim().orEmpty()
            val code = normalizeDigits(raw)
            connectUsingInput(code)
        }

        binding.btnScanQr.setOnClickListener {
            if (ContextCompat.checkSelfPermission(this, Manifest.permission.CAMERA) == PackageManager.PERMISSION_GRANTED) {
                launchQrScanner()
            } else {
                cameraPermLauncher.launch(Manifest.permission.CAMERA)
            }
        }

        binding.btnAddPeer.setOnClickListener { showAddPeerDialog() }
        binding.btnDisconnect.setOnClickListener { service?.disconnect(null, notifyPeer = true) }

        binding.btnAcceptReq.setOnClickListener {
            val req = service?.incomingRequestsFlow?.value?.firstOrNull() ?: return@setOnClickListener
            service?.respondToRequest(req.fileId, true)
        }
        binding.btnDeclineReq.setOnClickListener {
            val req = service?.incomingRequestsFlow?.value?.firstOrNull() ?: return@setOnClickListener
            service?.respondToRequest(req.fileId, false)
        }

        binding.btnSendClipboard.setOnClickListener {
            val cm = getSystemService(Context.CLIPBOARD_SERVICE) as ClipboardManager
            val clipText = cm.primaryClip?.getItemAt(0)?.coerceToText(this)?.toString().orEmpty()
            if (clipText.isBlank()) {
                Toast.makeText(this, "متنی در کلیپ‌بورد گوشی کپی نیست!", Toast.LENGTH_SHORT).show()
            } else {
                service?.sendClipboardText(clipText)
                Toast.makeText(this, "کلیپ‌بورد ارسال شد ✓", Toast.LENGTH_SHORT).show()
            }
        }

        binding.btnCopyRecvClip.setOnClickListener {
            if (lastReceivedClip.isNotEmpty()) {
                val cm = getSystemService(Context.CLIPBOARD_SERVICE) as ClipboardManager
                cm.setPrimaryClip(ClipData.newPlainText("FastDrop Clipboard", lastReceivedClip))
                Toast.makeText(this, "کپی شد ✓", Toast.LENGTH_SHORT).show()
            }
        }

        binding.btnPickFiles.setOnClickListener { pickAnyFiles.launch(arrayOf("*/*")) }
        binding.btnPickMedia.setOnClickListener { pickMediaFiles.launch(arrayOf("image/*", "video/*")) }

        binding.chkRequireApproval.setOnCheckedChangeListener { _, isChecked ->
            service?.requireApproval = isChecked
        }
        binding.chkShowHistory.setOnCheckedChangeListener { _, _ -> applyTransferFilter() }

        playSplashAnimation()
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        setIntent(intent)
        extractShareIntent(intent)
        flushPendingSharesIfConnected()
    }

    private fun extractShareIntent(intent: Intent?) {
        if (intent == null) return
        val action = intent.action ?: return
        val extracted = ArrayList<Uri>()
        if (action == Intent.ACTION_SEND) {
            @Suppress("DEPRECATION")
            val uri = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
                intent.getParcelableExtra(Intent.EXTRA_STREAM, Uri::class.java)
            } else {
                intent.getParcelableExtra(Intent.EXTRA_STREAM)
            }
            if (uri != null) extracted.add(uri)
        } else if (action == Intent.ACTION_SEND_MULTIPLE) {
            @Suppress("DEPRECATION")
            val list = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
                intent.getParcelableArrayListExtra(Intent.EXTRA_STREAM, Uri::class.java)
            } else {
                intent.getParcelableArrayListExtra(Intent.EXTRA_STREAM)
            }
            if (list != null) extracted.addAll(list)
        }
        if (extracted.isNotEmpty()) {
            pendingShareUris.addAll(extracted)
            wifiSkipped = true
            updatePendingShareBanner()
        }
    }

    private fun updatePendingShareBanner() {
        if (pendingShareUris.isNotEmpty()) {
            binding.tvPendingShare.text = "📤 ${pendingShareUris.size} فایل از منوی اشتراک‌گذاری آماده است — به محض اتصال ارسال می‌شود."
            binding.tvPendingShare.visibility = View.VISIBLE
        } else {
            binding.tvPendingShare.visibility = View.GONE
        }
    }

    private fun flushPendingSharesIfConnected() {
        val s = service ?: return
        if (pendingShareUris.isNotEmpty() && s.sessionsFlow.value.isNotEmpty()) {
            val copy = pendingShareUris.toList()
            pendingShareUris.clear()
            updatePendingShareBanner()
            s.enqueueUris(copy)
        }
    }

    private fun connectUsingInput(raw: String) {
        val s = service ?: return
        if (raw.length < 4) {
            binding.tvPairStatus.text = "لطفاً کد ۶ رقمی دستگاه مقابل را وارد کنید."
            return
        }
        binding.btnConnect.isEnabled = false
        binding.tvPairStatus.text = "در حال جستجو و اتصال در شبکه محلی..."
        uiScope.launch {
            val (ok, msg) = s.connectWithQrOrCode(raw)
            binding.btnConnect.isEnabled = true
            binding.tvPairStatus.text = if (ok) "" else msg
        }
    }

    private fun launchQrScanner() {
        qrLauncher.launch(Intent(this, QrScannerActivity::class.java))
    }

    private fun showMyQrDialog() {
        val s = service ?: return
        val code = s.codeFlow.value
        val ip = s.interfacesFlow.value.firstOrNull()?.ip ?: "192.168.43.1"
        val payload = ProtocolConstants.buildQrUri(code, ip, s.boundPort)
        val bmp = generateQrBitmap(payload, 520) ?: return

        val wrap = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            gravity = Gravity.CENTER
            setBackgroundColor(0xFF1F1B1C.toInt())
            setPadding(40, 36, 40, 28)
        }
        val qrIv = ImageView(this).apply {
            setImageBitmap(bmp)
            setBackgroundColor(Color.WHITE)
            setPadding(16, 16, 16, 16)
        }
        val codeTv = TextView(this).apply {
            text = "کد اتصال: ${if (code.length == 6) "${code.substring(0, 3)} ${code.substring(3)}" else code}"
            setTextColor(0xFFBED754.toInt())
            textSize = 18f
            gravity = Gravity.CENTER
            setPadding(0, 22, 0, 0)
        }
        wrap.addView(qrIv, LinearLayout.LayoutParams(560, 560))
        wrap.addView(codeTv)

        AlertDialog.Builder(this)
            .setTitle("QR Code اتصال FastDrop")
            .setView(wrap)
            .setPositiveButton("بستن", null)
            .show()
    }

    private fun startHotspotWithPermission() {
        val perm = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            Manifest.permission.NEARBY_WIFI_DEVICES
        } else {
            Manifest.permission.ACCESS_FINE_LOCATION
        }
        if (ContextCompat.checkSelfPermission(this, perm) == PackageManager.PERMISSION_GRANTED) {
            triggerHotspotStart()
        } else {
            pendingHotspotRetry = true
            hotspotPermLauncher.launch(arrayOf(perm))
        }
    }

    private fun triggerHotspotStart() {
        val s = service ?: return
        s.startAppHotspot { ok, msg ->
            Toast.makeText(this, msg, Toast.LENGTH_LONG).show()
            if (ok && binding.wifiPromptContainer.visibility == View.VISIBLE) {
                wifiSkipped = true
                transitionScreen(binding.wifiPromptContainer, binding.mainContainer)
            } else if (!ok) {
                try {
                    startActivity(Intent(Settings.ACTION_WIRELESS_SETTINGS))
                } catch (_: Exception) {
                }
            }
        }
    }

    private fun showAddPeerDialog() {
        val input = EditText(this).apply {
            hint = "کد ۶ رقمی دستگاه جدید"
            inputType = InputType.TYPE_CLASS_NUMBER
            filters = arrayOf(InputFilter.LengthFilter(6))
            gravity = Gravity.CENTER
            setTextColor(Color.WHITE)
            setHintTextColor(0xFF888888.toInt())
        }
        AlertDialog.Builder(this)
            .setTitle("اتصال دستگاه هم‌زمان جدید")
            .setMessage("کد ۶ رقمی دستگاه بعدی را وارد کنید:")
            .setView(input)
            .setPositiveButton("اتصال") { _, _ ->
                val code = normalizeDigits(input.text?.toString().orEmpty())
                if (code.length >= 4) connectUsingInput(code)
            }
            .setNeutralButton("اسکن QR") { _, _ ->
                binding.btnScanQr.performClick()
            }
            .setNegativeButton("انصراف", null)
            .show()
    }

    override fun onResume() {
        super.onResume()
        if (splashDone && binding.wifiPromptContainer.visibility == View.VISIBLE) {
            if (NetworkHelper.isWifiEnabledOrConnected(this)) {
                binding.tvWifiCheckMsg.text = ""
                transitionScreen(binding.wifiPromptContainer, binding.mainContainer)
            }
        }
    }

    override fun onDestroy() {
        collectorsJob?.cancel()
        uiScope.cancel()
        if (bound) {
            unbindService(conn)
            bound = false
        }
        super.onDestroy()
    }

    private fun playSplashAnimation() {
        binding.splashLogoWrap.scaleX = 0.45f
        binding.splashLogoWrap.scaleY = 0.45f
        binding.splashLogoWrap.alpha = 0f
        binding.tvSplashBrand.alpha = 0f
        binding.tvSplashBrand.translationY = 36f
        binding.tvSplashSub.alpha = 0f
        binding.tvSplashSub.translationY = 26f

        binding.splashLogoWrap.animate()
            .scaleX(1f).scaleY(1f).alpha(1f)
            .setDuration(750L).setInterpolator(OvershootInterpolator(1.35f)).start()
        binding.tvSplashBrand.animate()
            .alpha(1f).translationY(0f).setStartDelay(220L).setDuration(600L)
            .setInterpolator(DecelerateInterpolator()).start()
        binding.tvSplashSub.animate()
            .alpha(1f).translationY(0f).setStartDelay(380L).setDuration(600L)
            .setInterpolator(DecelerateInterpolator()).start()

        ObjectAnimator.ofInt(binding.pbSplash, "progress", 0, 100).apply {
            duration = 1550L
            interpolator = DecelerateInterpolator()
            start()
        }

        uiScope.launch {
            delay(1700L)
            splashDone = true
            val wifiReady = NetworkHelper.isWifiEnabledOrConnected(this@MainActivity) ||
                (service?.sessionsFlow?.value?.isNotEmpty() == true)
            if (wifiReady || wifiSkipped) {
                transitionScreen(binding.splashContainer, binding.mainContainer)
            } else {
                transitionScreen(binding.splashContainer, binding.wifiPromptContainer)
            }
        }
    }

    private fun transitionScreen(hideView: View, showView: View) {
        if (showView.visibility == View.VISIBLE && hideView.visibility != View.VISIBLE) return
        hideView.animate().alpha(0f).setDuration(220L).withEndAction {
            hideView.visibility = View.GONE
            hideView.alpha = 1f
        }.start()

        showView.alpha = 0f
        showView.translationY = 36f
        showView.visibility = View.VISIBLE
        showView.animate().alpha(1f).translationY(0f).setDuration(340L)
            .setInterpolator(DecelerateInterpolator()).start()
    }

    private fun attachButtonSpring(vararg views: View) {
        for (v in views) {
            v.setOnTouchListener { view, event ->
                when (event.actionMasked) {
                    MotionEvent.ACTION_DOWN -> view.animate().scaleX(0.96f).scaleY(0.96f).setDuration(90L).start()
                    MotionEvent.ACTION_UP, MotionEvent.ACTION_CANCEL ->
                        view.animate().scaleX(1f).scaleY(1f).setDuration(140L).setInterpolator(OvershootInterpolator()).start()
                }
                false
            }
        }
    }

    private fun requestHelpfulPermissions() {
        val needed = ArrayList<String>()
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            if (ContextCompat.checkSelfPermission(this, Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED) {
                needed.add(Manifest.permission.POST_NOTIFICATIONS)
            }
        }
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.Q) {
            if (ContextCompat.checkSelfPermission(this, Manifest.permission.WRITE_EXTERNAL_STORAGE) != PackageManager.PERMISSION_GRANTED) {
                needed.add(Manifest.permission.WRITE_EXTERNAL_STORAGE)
            }
        }
        if (needed.isNotEmpty()) permissionLauncher.launch(needed.toTypedArray())
    }

    private fun observeService(s: TransferService) {
        collectorsJob?.cancel()
        collectorsJob = uiScope.launch {
            launch {
                s.codeFlow.collectLatest { code ->
                    binding.tvMyCode.text = if (code.length == 6) "${code.substring(0, 3)} ${code.substring(3)}" else code
                    updateMyQr(code, s.interfacesFlow.value.firstOrNull()?.ip ?: "192.168.43.1", s.boundPort)
                }
            }
            launch {
                s.interfacesFlow.collectLatest { ifaces ->
                    if (ifaces.isEmpty()) {
                        binding.tvNetStatus.text = "● وای‌فای یا هات‌اسپات متصل نیست"
                    } else {
                        val first = ifaces.first()
                        val mode = if (first.isHotspot) "هات‌اسپات فعال" else "وای‌فای متصل"
                        binding.tvNetStatus.text = "● $mode • ${first.ip}"
                        updateMyQr(s.codeFlow.value, first.ip, s.boundPort)
                    }
                }
            }
            launch {
                s.hotspotFlow.collectLatest { info ->
                    if (info == null) {
                        binding.hotspotInfoCard.visibility = View.GONE
                    } else {
                        binding.tvHotspotCreds.text = "هات‌اسپات روشن شد ✓\nنام وای‌فای: ${info.ssid}\nرمز: ${info.password}"
                        generateQrBitmap(info.wifiQrPayload(), 220)?.let { binding.ivHotspotQr.setImageBitmap(it) }
                        binding.hotspotInfoCard.visibility = View.VISIBLE
                    }
                }
            }
            launch {
                s.sessionsFlow.collectLatest { list ->
                    if (list.isEmpty()) {
                        if (binding.pairingContainer.visibility != View.VISIBLE) {
                            transitionScreen(binding.transferContainer, binding.pairingContainer)
                        }
                    } else {
                        if (list.size == 1) {
                            val sess = list[0]
                            val plat = if (sess.peerPlatform == "android") "موبایل" else "کامپیوتر"
                            binding.tvConnectedPeer.text = "متصل به: ${sess.peerName} ($plat • ${sess.peerIp})"
                        } else {
                            val names = list.take(2).joinToString("، ") { it.peerName }
                            binding.tvConnectedPeer.text = "متصل به ${list.size} دستگاه: $names"
                        }
                        binding.tvPairStatus.text = ""
                        if (lastSessionSeq != s.currentSessionSeq) {
                            lastSessionSeq = s.currentSessionSeq
                            binding.chkShowHistory.isChecked = false
                            applyTransferFilter()
                        }
                        if (binding.wifiPromptContainer.visibility == View.VISIBLE) {
                            transitionScreen(binding.wifiPromptContainer, binding.mainContainer)
                        }
                        if (binding.transferContainer.visibility != View.VISIBLE) {
                            transitionScreen(binding.pairingContainer, binding.transferContainer)
                        }
                        flushPendingSharesIfConnected()
                    }
                }
            }
            launch {
                s.incomingRequestsFlow.collectLatest { reqs ->
                    renderIncomingApproval(reqs)
                }
            }
            launch {
                s.clipboardFlow.collectLatest { (peerName, text) ->
                    lastReceivedClip = text
                    binding.tvClipboardRecv.text = "📋 از $peerName: ${text.replace("\n", " ")}"
                    binding.btnCopyRecvClip.visibility = View.VISIBLE
                }
            }
            launch {
                s.transfersFlow.collectLatest { items ->
                    allTransfers = items
                    applyTransferFilter()
                }
            }
        }
    }

    private fun renderIncomingApproval(reqs: List<IncomingRequest>) {
        if (reqs.isEmpty()) {
            binding.approvalBar.visibility = View.GONE
            return
        }
        val first = reqs.first()
        val extra = if (reqs.size > 1) " (+${reqs.size - 1} مورد دیگر)" else ""
        binding.tvApprovalPrompt.text = "📥 درخواست فایل از ${first.peerName}: ${first.fileName} (${formatBytesStatic(first.fileSize)})$extra"
        binding.approvalBar.visibility = View.VISIBLE
    }

    private fun updateMyQr(code: String, ip: String, port: Int) {
        // QR bitmap is generated on demand when user taps "نمایش QR من"
    }

    private fun generateQrBitmap(content: String, sizePx: Int): Bitmap? {
        return try {
            val hints = mapOf(EncodeHintType.MARGIN to 4)
            val matrix = QRCodeWriter().encode(content, BarcodeFormat.QR_CODE, sizePx, sizePx, hints)
            val bmp = Bitmap.createBitmap(sizePx, sizePx, Bitmap.Config.ARGB_8888)
            for (x in 0 until sizePx) {
                for (y in 0 until sizePx) {
                    bmp.setPixel(x, y, if (matrix.get(x, y)) Color.BLACK else Color.WHITE)
                }
            }
            bmp
        } catch (_: Exception) {
            null
        }
    }

    private fun applyTransferFilter() {
        val s = service ?: return
        val showPrev = binding.chkShowHistory.isChecked
        val seq = s.currentSessionSeq
        val filtered = if (showPrev) allTransfers else allTransfers.filter { it.sessionSeq == seq }
        adapter.submitList(filtered)
    }

    private fun normalizeDigits(input: String): String {
        val sb = StringBuilder(input.length)
        for (ch in input) {
            when (ch) {
                in '0'..'9' -> sb.append(ch)
                in '۰'..'۹' -> sb.append(('0'.code + (ch.code - '۰'.code)).toChar())
                in '٠'..'٩' -> sb.append(('0'.code + (ch.code - '٠'.code)).toChar())
            }
        }
        return sb.toString()
    }

    private class TransferAdapter(
        private val onOpenClick: (TransferItem) -> Unit,
        private val onPauseResumeClick: (TransferItem) -> Unit,
        private val onCancelClick: (TransferItem) -> Unit
    ) : RecyclerView.Adapter<TransferAdapter.VH>() {

        private var items: List<TransferItem> = emptyList()

        fun submitList(newItems: List<TransferItem>) {
            items = newItems
            notifyDataSetChanged()
        }

        class VH(val b: ItemTransferBinding) : RecyclerView.ViewHolder(b.root)

        override fun onCreateViewHolder(parent: ViewGroup, viewType: Int): VH {
            val b = ItemTransferBinding.inflate(LayoutInflater.from(parent.context), parent, false)
            return VH(b)
        }

        override fun getItemCount(): Int = items.size

        override fun onBindViewHolder(holder: VH, position: Int) {
            val item = items[position]
            val b = holder.b
            if (item.direction == "send") {
                b.tvDirectionBadge.text = "ارسال ↑"
                b.tvDirectionBadge.setBackgroundColor(0xFFE3651D.toInt())
                b.tvDirectionBadge.setTextColor(0xFFFFFFFF.toInt())
            } else {
                b.tvDirectionBadge.text = "دریافت ↓"
                b.tvDirectionBadge.setBackgroundColor(0xFFBED754.toInt())
                b.tvDirectionBadge.setTextColor(0xFF191919.toInt())
            }
            val peerTag = if (item.peerName.isNotEmpty()) " (${item.peerName})" else ""
            b.tvFileName.text = "${item.fileName}$peerTag"

            val total = maxOf(0L, item.fileSize)
            val done = maxOf(0L, item.transferred)
            val pct = when {
                item.status == "done" -> 100
                total > 0 -> ((done * 100) / total).toInt().coerceIn(0, 100)
                else -> 0
            }
            b.pbProgress.progress = pct
            b.tvFileSize.text = if (item.status == "transferring" && total > 0) {
                "${formatBytesStatic(done)} / ${formatBytesStatic(total)}"
            } else {
                formatBytesStatic(total)
            }

            b.btnPauseResume.visibility = if (item.status == "transferring" || item.status == "paused") View.VISIBLE else View.GONE
            b.btnPauseResume.text = if (item.status == "paused") "▶" else "⏸"
            b.btnPauseResume.setOnClickListener { onPauseResumeClick(item) }

            val canCancel = item.status in listOf("queued", "waiting_accept", "transferring", "paused")
            b.btnCancelTransfer.visibility = if (canCancel) View.VISIBLE else View.GONE
            b.btnCancelTransfer.setOnClickListener { onCancelClick(item) }

            when (item.status) {
                "queued" -> {
                    b.tvTransferStatus.text = "در صف ارسال..."
                    b.tvTransferStatus.setTextColor(0xFFE3651D.toInt())
                    b.btnOpenFile.visibility = View.GONE
                }
                "waiting_accept" -> {
                    b.tvTransferStatus.text = "در انتظار تایید گیرنده..."
                    b.tvTransferStatus.setTextColor(0xFFFBBF24.toInt())
                    b.btnOpenFile.visibility = View.GONE
                }
                "transferring" -> {
                    val spd = if (item.speedBps > 0) " • ${formatBytesStatic(item.speedBps.toLong())}/s" else ""
                    b.tvTransferStatus.text = "در حال انتقال... $pct٪$spd"
                    b.tvTransferStatus.setTextColor(0xFFE3651D.toInt())
                    b.btnOpenFile.visibility = View.GONE
                }
                "paused" -> {
                    b.tvTransferStatus.text = "متوقف شد ($pct٪) — برای ادامه ▶ بزنید"
                    b.tvTransferStatus.setTextColor(0xFFFBBF24.toInt())
                    b.btnOpenFile.visibility = View.GONE
                }
                "done" -> {
                    val spd = if (item.speedBps > 0) " • میانگین ${formatBytesStatic(item.speedBps.toLong())}/s" else ""
                    b.tvTransferStatus.text = "تکمیل شد ✓$spd"
                    b.tvTransferStatus.setTextColor(0xFFBED754.toInt())
                    b.btnOpenFile.visibility = if (item.direction == "receive" && item.savedUri != null) View.VISIBLE else View.GONE
                    b.btnOpenFile.setOnClickListener { onOpenClick(item) }
                }
                "declined" -> {
                    b.tvTransferStatus.text = "توسط گیرنده رد شد ✕"
                    b.tvTransferStatus.setTextColor(0xFFF87171.toInt())
                    b.btnOpenFile.visibility = View.GONE
                }
                "cancelled" -> {
                    b.tvTransferStatus.text = "لغو شد ✕"
                    b.tvTransferStatus.setTextColor(0xFFF87171.toInt())
                    b.btnOpenFile.visibility = View.GONE
                }
                else -> {
                    b.tvTransferStatus.text = "خطا: ${item.error.ifEmpty { "ناموفق" }}"
                    b.tvTransferStatus.setTextColor(0xFFF87171.toInt())
                    b.btnOpenFile.visibility = View.GONE
                }
            }
        }
    }

    companion object {
        private fun formatBytesStatic(bytes: Long): String {
            if (bytes < 1024L) return "$bytes B"
            val units = arrayOf("KB", "MB", "GB", "TB")
            var v = bytes.toDouble()
            for (u in units) {
                v /= 1024.0
                if (v < 1024.0) return String.format(Locale.US, "%.1f %s", v, u)
            }
            return String.format(Locale.US, "%.1f PB", v / 1024.0)
        }
    }
}
