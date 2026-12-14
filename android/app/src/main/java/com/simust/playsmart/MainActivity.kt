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
import android.view.MenuItem
import android.view.View
import android.view.WindowManager
import android.webkit.CookieManager
import android.webkit.JsPromptResult
import android.webkit.JsResult
import android.webkit.ValueCallback
import android.webkit.WebChromeClient
import android.webkit.WebResourceError
import android.webkit.WebResourceRequest
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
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
                return false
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
        menuInflater.inflate(R.menu.main_menu, menu)
        return true
    }

    override fun onPrepareOptionsMenu(menu: Menu): Boolean {
        val mode = Prefs.getMode(this)
        menu.findItem(R.id.action_operator)?.isChecked = mode == Prefs.MODE_OPERATOR
        menu.findItem(R.id.action_player)?.isChecked = mode == Prefs.MODE_PLAYER
        return super.onPrepareOptionsMenu(menu)
    }

    override fun onOptionsItemSelected(item: MenuItem): Boolean {
        return when (item.itemId) {
            R.id.action_reload -> {
                loadGui()
                true
            }
            R.id.action_operator -> {
                Prefs.setMode(this, Prefs.MODE_OPERATOR)
                loadGui()
                true
            }
            R.id.action_player -> {
                Prefs.setMode(this, Prefs.MODE_PLAYER)
                loadGui()
                true
            }
            R.id.action_settings -> {
                openSettings()
                true
            }
            else -> super.onOptionsItemSelected(item)
        }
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
        if (Prefs.getMode(this) == Prefs.MODE_LAB) {
            supportActionBar?.subtitle = getString(R.string.subtitle_lab_lan)
        }
    }

    private fun refreshLabSubtitle() {
        if (Prefs.getMode(this) == Prefs.MODE_LAB) {
            runOnUiThread { supportActionBar?.subtitle = getString(R.string.subtitle_lab_lan) }
            return
        }
        if (!NetworkStatus.isOnline(this)) {
            runOnUiThread { supportActionBar?.subtitle = getString(R.string.subtitle_no_network) }
            return
        }
        val transport = NetworkStatus.transportLabel(this)
        Thread {
            try {
                // Prefer lightweight public /lab-link so an expired WebView login
                // cannot make the native toolbar say Lab offline.
                val host = Prefs.getPublicHost(this)
                val online = readLabOnline(host + "/lab-link")
                    ?: readLabOnline(host + "/app-config")
                    ?: false
                runOnUiThread {
                    supportActionBar?.subtitle = getString(
                        if (online) R.string.subtitle_lab_online_net else R.string.subtitle_lab_offline_net,
                        transport,
                    )
                }
            } catch (_: Exception) {
                runOnUiThread {
                    supportActionBar?.subtitle = getString(R.string.subtitle_host_unreachable, transport)
                }
            }
        }.start()
    }

    private fun readLabOnline(url: String): Boolean? {
        return try {
            val conn = java.net.URL(url).openConnection() as java.net.HttpURLConnection
            conn.connectTimeout = 4000
            conn.readTimeout = 4000
            conn.requestMethod = "GET"
            conn.setRequestProperty("Cache-Control", "no-cache")
            val code = conn.responseCode
            val stream = if (code in 200..299) conn.inputStream else conn.errorStream
            val text = stream?.bufferedReader()?.use { it.readText() } ?: ""
            conn.disconnect()
            if (code !in 200..299) return null
            when {
                text.contains("\"lab_online\": true") || text.contains("\"lab_online\":true") -> true
                text.contains("\"lab_online\": false") || text.contains("\"lab_online\":false") -> false
                else -> null
            }
        } catch (_: Exception) {
            null
        }
    }

    private fun loadGui() {
        errorPanel.visibility = View.GONE
        val url = Prefs.getLaunchUrl(this)
        lastUrl = url
        titleForMode()
        applyTextZoom()
        invalidateOptionsMenu()
        // Always drop stale operator HTML so remote Play/Stop fixes land on tablets.
        webView.clearCache(true)
        webView.loadUrl(url)
    }
}
