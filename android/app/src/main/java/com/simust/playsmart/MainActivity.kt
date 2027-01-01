package com.simust.playsmart

import android.annotation.SuppressLint
import android.content.Intent
import android.content.pm.ActivityInfo
import android.content.res.Configuration
import android.graphics.Bitmap
import android.net.Uri
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.view.Menu
import android.view.View
import android.view.WindowManager
import android.webkit.CookieManager
import android.webkit.JsPromptResult
import android.webkit.JsResult
import android.webkit.ValueCallback
import android.webkit.WebChromeClient
import android.webkit.WebResourceError
import android.webkit.WebResourceRequest
import android.webkit.WebResourceResponse
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import java.net.HttpURLConnection
import java.net.URL
import android.widget.Button
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.ProgressBar
import android.widget.TextView
import androidx.activity.OnBackPressedCallback
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AlertDialog
import androidx.appcompat.app.AppCompatActivity
import androidx.appcompat.widget.Toolbar
import androidx.core.view.WindowCompat

class MainActivity : AppCompatActivity() {
    private lateinit var webView: WebView
    private lateinit var errorPanel: LinearLayout
    private lateinit var progressBar: ProgressBar
    private var lastUrl: String = ""
    private var lastTextZoom: Int = 0
    private var filePathCallback: ValueCallback<Array<Uri>>? = null
    private val statusHandler = Handler(Looper.getMainLooper())
    private val statusTick = object : Runnable {
        override fun run() {
            refreshLabSubtitle()
            statusHandler.postDelayed(this, 5000)
        }
    }

    private val fileChooserLauncher =
        registerForActivityResult(ActivityResultContracts.StartActivityForResult()) { result ->
            val callback = filePathCallback
            filePathCallback = null
            if (callback == null) return@registerForActivityResult
            if (result.resultCode != RESULT_OK || result.data == null) {
                callback.onReceiveValue(null)
                return@registerForActivityResult
            }
            val data = result.data
            val uris = when {
                data?.clipData != null -> {
                    val clip = data.clipData!!
                    Array(clip.itemCount) { i -> clip.getItemAt(i).uri }
                }
                data?.data != null -> arrayOf(data.data!!)
                else -> emptyArray()
            }
            callback.onReceiveValue(if (uris.isEmpty()) null else uris)
        }

    @SuppressLint("SetJavaScriptEnabled")
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        WindowCompat.setDecorFitsSystemWindows(window, true)
        setContentView(R.layout.activity_main)
        applyDisplayPrefs()
        // Operator console is the app. Player mode stays available only from Settings.
        if (Prefs.getMode(this) == Prefs.MODE_PLAYER) {
            Prefs.setMode(this, Prefs.MODE_OPERATOR)
        }

        val toolbar = findViewById<Toolbar>(R.id.toolbar)
        setSupportActionBar(toolbar)

        webView = findViewById(R.id.webView)
        errorPanel = findViewById(R.id.errorPanel)
        progressBar = findViewById(R.id.progressBar)
        findViewById<Button>(R.id.retryButton).setOnClickListener { loadGui() }
        findViewById<Button>(R.id.openSettingsButton).setOnClickListener { openSettings() }

        val cookies = CookieManager.getInstance()
        cookies.setAcceptCookie(true)
        cookies.setAcceptThirdPartyCookies(webView, true)

        val settings = webView.settings
        settings.javaScriptEnabled = true
        settings.domStorageEnabled = true
        settings.databaseEnabled = true
        // Honor the page viewport meta; do not shrink a desktop-width layout.
        settings.loadWithOverviewMode = false
        settings.useWideViewPort = true
        settings.setSupportZoom(true)
        settings.builtInZoomControls = true
        settings.displayZoomControls = false
        settings.mixedContentMode = WebSettings.MIXED_CONTENT_ALWAYS_ALLOW
        // Always fetch the latest /operator HTML (Pause/Stop, lab-link, remote Stop).
        settings.cacheMode = WebSettings.LOAD_NO_CACHE
        settings.mediaPlaybackRequiresUserGesture = false
        settings.allowContentAccess = true
        settings.allowFileAccess = false
        settings.layoutAlgorithm = WebSettings.LayoutAlgorithm.NORMAL
        settings.userAgentString =
            settings.userAgentString + " SIMUSTAndroid/" + Prefs.APP_VERSION
        webView.isVerticalScrollBarEnabled = true
        webView.isHorizontalScrollBarEnabled = false
        webView.overScrollMode = View.OVER_SCROLL_IF_CONTENT_SCROLLS
        webView.isNestedScrollingEnabled = true
        applyTextZoom()

        webView.webViewClient = object : WebViewClient() {
            override fun onPageStarted(view: WebView?, url: String?, favicon: Bitmap?) {
                progressBar.visibility = View.VISIBLE
                errorPanel.visibility = View.GONE
            }

            override fun onPageFinished(view: WebView?, url: String?) {
                progressBar.visibility = View.GONE
                CookieManager.getInstance().flush()
                injectDeviceId(view)
                ensureAndroidScroll(view)
            }

            override fun onReceivedError(
                view: WebView?,
                request: WebResourceRequest?,
                error: WebResourceError?,
            ) {
                if (request?.isForMainFrame == true) {
                    progressBar.visibility = View.GONE
                    errorPanel.visibility = View.VISIBLE
                    val extra = if (NetworkStatus.isOnline(this@MainActivity)) {
                        Prefs.getLaunchUrl(this@MainActivity)
                    } else {
                        getString(R.string.load_error_offline)
                    }
                    findViewById<TextView>(R.id.errorText).text =
                        getString(R.string.load_error) + "\n" + extra
                }
            }

            override fun shouldOverrideUrlLoading(view: WebView?, request: WebResourceRequest?): Boolean {
                val target = request?.url?.toString().orEmpty()
                val loopback = target.startsWith("http://127.0.0.1:8000/elders") ||
                    target.startsWith("http://localhost:8000/elders")
                if (!loopback) return false
                val host = if (Prefs.getMode(this@MainActivity) == Prefs.MODE_LAB) {
                    Prefs.getLabHost(this@MainActivity)
                } else {
                    Prefs.getPublicHost(this@MainActivity)
                }.trimEnd('/')
                view?.loadUrl(host + "/elders/go")
                return true
            }

            override fun shouldInterceptRequest(
                view: WebView?,
                request: WebResourceRequest?,
            ): WebResourceResponse? {
                val target = request?.url?.toString() ?: return null
                if (!target.contains("/static/") && !target.contains("/docs/")) return null
                return try {
                    val conn = (URL(target).openConnection() as HttpURLConnection).apply {
                        instanceFollowRedirects = true
                        connectTimeout = 12000
                        readTimeout = 20000
                        setRequestProperty("Accept", "*/*")
                    }
                    val code = conn.responseCode
                    if (code !in 200..299) return null
                    val mime = conn.contentType?.substringBefore(";")?.trim().orEmpty()
                        .ifBlank { guessMime(target) }
                    val encoding = if (mime.startsWith("image/") || mime.startsWith("video/")) {
                        null
                    } else {
                        conn.contentEncoding ?: "utf-8"
                    }
                    WebResourceResponse(mime, encoding, conn.inputStream)
                } catch (_: Exception) {
                    null
                }
            }
        }
        webView.webChromeClient = object : WebChromeClient() {
            override fun onProgressChanged(view: WebView?, newProgress: Int) {
                progressBar.visibility = if (newProgress in 1..99) View.VISIBLE else View.GONE
            }

            override fun onShowFileChooser(
                webView: WebView?,
                filePathCallback: ValueCallback<Array<Uri>>?,
                fileChooserParams: FileChooserParams?,
            ): Boolean {
                this@MainActivity.filePathCallback?.onReceiveValue(null)
                this@MainActivity.filePathCallback = filePathCallback
                val intent = try {
                    fileChooserParams?.createIntent() ?: Intent(Intent.ACTION_GET_CONTENT).apply {
                        addCategory(Intent.CATEGORY_OPENABLE)
                        type = "*/*"
                    }
                } catch (_: Exception) {
                    Intent(Intent.ACTION_GET_CONTENT).apply {
                        addCategory(Intent.CATEGORY_OPENABLE)
                        type = "*/*"
                    }
                }
                return try {
                    fileChooserLauncher.launch(intent)
                    true
                } catch (_: Exception) {
                    this@MainActivity.filePathCallback = null
                    filePathCallback?.onReceiveValue(null)
                    false
                }
            }

            override fun onJsAlert(
                view: WebView?,
                url: String?,
                message: String?,
                result: JsResult?,
            ): Boolean {
                AlertDialog.Builder(this@MainActivity)
                    .setMessage(message ?: "")
                    .setPositiveButton(android.R.string.ok) { _, _ -> result?.confirm() }
                    .setOnCancelListener { result?.cancel() }
                    .show()
                return true
            }

            override fun onJsConfirm(
                view: WebView?,
                url: String?,
                message: String?,
                result: JsResult?,
            ): Boolean {
                AlertDialog.Builder(this@MainActivity)
                    .setMessage(message ?: "")
                    .setPositiveButton(android.R.string.ok) { _, _ -> result?.confirm() }
                    .setNegativeButton(android.R.string.cancel) { _, _ -> result?.cancel() }
                    .setOnCancelListener { result?.cancel() }
                    .show()
                return true
            }

            override fun onJsPrompt(
                view: WebView?,
                url: String?,
                message: String?,
                defaultValue: String?,
                result: JsPromptResult?,
            ): Boolean {
                val input = EditText(this@MainActivity).apply {
                    setText(defaultValue ?: "")
                    setSelection(text.length)
                    inputType = android.text.InputType.TYPE_CLASS_TEXT or
                        android.text.InputType.TYPE_TEXT_VARIATION_PASSWORD
                }
                AlertDialog.Builder(this@MainActivity)
                    .setMessage(message ?: "")
                    .setView(input)
                    .setPositiveButton(android.R.string.ok) { _, _ ->
                        result?.confirm(input.text?.toString() ?: "")
                    }
                    .setNegativeButton(android.R.string.cancel) { _, _ -> result?.cancel() }
                    .setOnCancelListener { result?.cancel() }
                    .show()
                return true
            }
        }

        onBackPressedDispatcher.addCallback(
            this,
            object : OnBackPressedCallback(true) {
                override fun handleOnBackPressed() {
                    if (webView.canGoBack()) {
                        webView.goBack()
                    } else {
                        isEnabled = false
                        onBackPressedDispatcher.onBackPressed()
                    }
                }
            },
        )

        loadGui()
        statusHandler.post(statusTick)
    }

    override fun onConfigurationChanged(newConfig: Configuration) {
        super.onConfigurationChanged(newConfig)
        applyDisplayPrefs()
        applyTextZoom()
    }

    override fun onResume() {
        super.onResume()
        webView.onResume()
        applyDisplayPrefs()
        applyTextZoom()
        val url = Prefs.getLaunchUrl(this)
        if (url != lastUrl) {
            loadGui()
        }
        titleForMode()
        statusHandler.removeCallbacks(statusTick)
        statusHandler.post(statusTick)
    }

    override fun onPause() {
        statusHandler.removeCallbacks(statusTick)
        webView.onPause()
        super.onPause()
    }

    override fun onCreateOptionsMenu(menu: Menu): Boolean {
        // No overflow (⋮). Reload/settings stay available from the error panel.
        return false
    }

    private fun openSettings() {
        startActivity(Intent(this, SettingsActivity::class.java))
    }

    private fun applyDisplayPrefs() {
        if (Prefs.getKeepScreenOn(this)) {
            window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        } else {
            window.clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        }
        requestedOrientation = when (Prefs.getOrientation(this)) {
            Prefs.ORIENTATION_LANDSCAPE -> ActivityInfo.SCREEN_ORIENTATION_SENSOR_LANDSCAPE
            Prefs.ORIENTATION_PORTRAIT -> ActivityInfo.SCREEN_ORIENTATION_SENSOR_PORTRAIT
            else -> ActivityInfo.SCREEN_ORIENTATION_FULL_USER
        }
    }

    private fun applyTextZoom() {
        if (!::webView.isInitialized) return
        val zoom = Prefs.getTextZoom(this)
        webView.settings.textZoom = zoom
        lastTextZoom = zoom
    }

    private fun injectDeviceId(view: WebView?) {
        view ?: return
        val deviceId = Prefs.getOrCreateDeviceId(this)
            .replace("\\", "\\\\")
            .replace("'", "\\'")
        view.evaluateJavascript(
            """
            (function(){
              try {
                window.SIMUST_DEVICE_ID = '$deviceId';
                try { localStorage.setItem('simust-device-id', '$deviceId'); } catch (e) {}
              } catch (e) {}
            })();
            """.trimIndent(),
            null,
        )
    }

    private fun ensureAndroidScroll(view: WebView?) {
        view ?: return
        view.evaluateJavascript(
            """
            (function(){
              try {
                document.documentElement.classList.add('simust-android');
                if (document.body) document.body.classList.add('simust-android');
                try {
                  var host = (location.origin && location.origin.indexOf('http') === 0) ? location.origin : '';
                  if (!host && window.SIMUST_ASSET_BASE) host = String(window.SIMUST_ASSET_BASE);
                  window.SIMUST_ASSET_BASE = host;
                } catch (e0) {}
                var s = document.getElementById('simust-android-scroll-fix');
                if (!s) {
                  s = document.createElement('style');
                  s.id = 'simust-android-scroll-fix';
                  s.textContent = 'html,body{height:auto!important;min-height:100%;overflow-x:hidden!important;overflow-y:auto!important;-webkit-overflow-scrolling:touch!important;}';
                  document.head.appendChild(s);
                }
              } catch (e) {}
            })();
            """.trimIndent(),
            null,
        )
    }

    private fun titleForMode() {
        supportActionBar?.title = when (Prefs.getMode(this)) {
            Prefs.MODE_PLAYER -> getString(R.string.title_player)
            Prefs.MODE_LAB -> getString(R.string.title_lab)
            else -> getString(R.string.title_operator)
        }
        // Status is the blinks on the operator page (slow=online, fast=running).
        // No "Lab online/offline" or "SIM / mobile data" subtitle text.
        supportActionBar?.subtitle = null
    }

    private fun refreshLabSubtitle() {
        runOnUiThread { supportActionBar?.subtitle = null }
    }

    private fun loadGui() {
        errorPanel.visibility = View.GONE
        val url = Prefs.getLaunchUrl(this)
        lastUrl = url
        titleForMode()
        applyTextZoom()
        invalidateOptionsMenu()
        webView.clearCache(true)
        // Operator/Lab UI ships inside the APK so phone installs are not stuck on
        // stale VPS HTML. APIs still hit the configured host via base URL.
        val mode = Prefs.getMode(this)
        if (mode == Prefs.MODE_OPERATOR || mode == Prefs.MODE_LAB) {
            val baseHost = if (mode == Prefs.MODE_LAB) {
                Prefs.getLabHost(this)
            } else {
                Prefs.getPublicHost(this)
            }.trimEnd('/') + "/"
            try {
                var html = assets.open("operator.html").bufferedReader(Charsets.UTF_8).use { it.readText() }
                val origin = baseHost.trimEnd('/')
                html = html.replace(
                    "<head>",
                    "<head><script>window.SIMUST_ASSET_BASE='$origin';</script>",
                )
                webView.loadDataWithBaseURL(baseHost, html, "text/html", "UTF-8", url)
                return
            } catch (_: Exception) {
                // Fall through to network load if the bundled page is missing.
            }
        }
        webView.loadUrl(url)
    }

    private fun guessMime(url: String): String {
        val path = url.substringBefore("?").lowercase()
        return when {
            path.endsWith(".png") -> "image/png"
            path.endsWith(".jpg") || path.endsWith(".jpeg") -> "image/jpeg"
            path.endsWith(".gif") -> "image/gif"
            path.endsWith(".webp") -> "image/webp"
            path.endsWith(".svg") -> "image/svg+xml"
            path.endsWith(".css") -> "text/css"
            path.endsWith(".js") -> "application/javascript"
            path.endsWith(".mp4") -> "video/mp4"
            path.endsWith(".json") -> "application/json"
            path.endsWith(".html") || path.contains("/docs/") -> "text/html"
            else -> "application/octet-stream"
        }
    }
}
