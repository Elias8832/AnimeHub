package io.github.elias8832.animehub;

import android.app.Activity;
import android.content.Intent;
import android.net.Uri;
import android.webkit.JavascriptInterface;
import android.webkit.WebResourceRequest;
import android.content.pm.ActivityInfo;
import android.content.pm.PackageInfo;
import android.content.res.AssetManager;
import android.os.Bundle;
import android.util.Log;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import com.chaquo.python.Python;
import com.chaquo.python.android.AndroidPlatform;
import java.io.File;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;

/** The whole app: start the hub (Python) and show it. Decision 88. */
public class MainActivity extends Activity {
    static final String TAG = "AnimeHub";
    static volatile String hub;  // http://127.0.0.1:<the app's own port>/
    static volatile MainActivity active;
    /** This start's secret: the hub answers only requests that carry it (a cookie only this WebView has). */
    static final String KEY = newKey();

    static String newKey() {
        byte[] b = new byte[32];
        new java.security.SecureRandom().nextBytes(b);
        StringBuilder s = new StringBuilder();
        for (byte x : b) s.append(String.format("%02x", x));
        return s.toString();
    }
    WebView web;
    android.widget.FrameLayout root;
    Bundle pendingWebState;
    boolean fullscreen;
    String lastCutout = "";

    @Override protected void onCreate(Bundle state) {
        super.onCreate(state);
        TermuxBridge.ctx = getApplicationContext();
        NetCheck.ctx = getApplicationContext();
        Updater.ctx = getApplicationContext();
        SyncJobService.ctx = getApplicationContext();
        Notifier.ctx = getApplicationContext();
        web = newWeb();
        if ((getApplicationInfo().flags & android.content.pm.ApplicationInfo.FLAG_DEBUGGABLE) != 0)
            WebView.setWebContentsDebuggingEnabled(true);  // test builds only: chrome://inspect
        setContentView(fitted(web));
        if (state != null && hub != null) {
            web.restoreState(state);
        } else {
            pendingWebState = state;
            web.loadData("<body style='background:#101114'></body>", "text/html", "utf-8");
        }
        if (TermuxBridge.termuxInstalled() && !TermuxBridge.allowed())
            requestPermissions(new String[]{TermuxBridge.PERMISSION}, 1);
        Intent launch = getIntent();
        if (state == null && launch != null
                && (launch.getFlags() & Intent.FLAG_ACTIVITY_LAUNCHED_FROM_HISTORY) == 0) {
            pairLink(launch);
        }
        new Thread(this::startHub, "hub-start").start();
    }

    /** The page's WebView, set up the same way every time (onCreate, renewWeb). */
    WebView newWeb() {
        WebView w = new WebView(this);
        android.webkit.WebSettings ws = w.getSettings();
        ws.setJavaScriptEnabled(true);
        ws.setDomStorageEnabled(true);
        ws.setMediaPlaybackRequiresUserGesture(false);
        ws.setAllowFileAccess(false);
        ws.setAllowContentAccess(false);
        w.setWebViewClient(new Links());
        w.addJavascriptInterface(new Page(), "AnimeHubApp");
        w.setBackgroundColor(0xff101114);
        return w;
    }

    /**
     * The page's renderer died (crashed, or Android took it back for memory):
     * that WebView can't be used again. A new one takes its place and opens
     * the hub, which kept running in this process.
     */
    void renewWeb() {
        WebView old = web;
        web = null;
        if (old != null) {
            if (root != null) root.removeView(old);
            old.destroy();
        }
        if (isDestroyed() || isFinishing() || root == null) return;
        web = newWeb();
        root.addView(web);
        lastCutout = "";  // the new page has none of the old one's cutout values
        if (fullscreen) setFullscreen(false);  // the new page starts outside the player
        setRequestedOrientation(ActivityInfo.SCREEN_ORIENTATION_UNSPECIFIED);
        root.requestApplyInsets();
        String h = hub;
        if (h != null) web.loadUrl(h);  // else startHub opens it once the hub answers
        else web.loadData("<body style='background:#101114'></body>", "text/html", "utf-8");
    }

    /**
     * The PC's QR page, "Open in the app": animehub://pair?a=<address>&c=<code>.
     * The page fills in Settings → PC sync with them; pairing waits for a tap
     * on Pair, so a link from anywhere else can't pair this app on its own.
     */
    String[] pending;
    String[] pendingNotify;

    @Override protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        setIntent(intent);
        pairLink(intent);
    }

    void pairLink(Intent intent) {
        Uri u = intent == null ? null : intent.getData();
        if (u == null || !"animehub".equals(u.getScheme())) return;
        if ("open".equals(u.getHost())) {
            String route = u.getQueryParameter("route");
            String act = u.getQueryParameter("action");
            String ep = u.getQueryParameter("ep");
            intent.setData(null);
            pendingNotify = new String[]{route == null ? "home" : route, act == null ? "" : act, ep == null ? "" : ep};
            if (onHubPage()) handOver();
            return;
        }
        if (!"pair".equals(u.getHost())) return;
        String a = u.getQueryParameter("a"), c = u.getQueryParameter("c");
        intent.setData(null);
        if (a == null || c == null) return;
        pending = new String[]{a, c};
        if (onHubPage()) handOver();
    }

    boolean onHubPage() {
        String h = hub;
        if (isDestroyed() || isFinishing() || h == null || web == null) return false;
        String u = web.getUrl();
        return u != null && u.startsWith(h);
    }

    /** Hand a pending pair link or notification open to the page, once its script is there. */
    void handOver() {
        if (web == null || isDestroyed() || isFinishing()) return;
        if (pending != null) {
            String js = "(function t(n){if(window.hubPairLink)hubPairLink(" + org.json.JSONObject.quote(pending[0]) + ","
                    + org.json.JSONObject.quote(pending[1]) + ");else if(n<100)setTimeout(function(){t(n+1)},100)})(0)";
            pending = null;
            web.evaluateJavascript(js, null);
        }
        if (pendingNotify != null) {
            String js = "(function t(n){if(window.hubNotifyOpen)hubNotifyOpen("
                    + org.json.JSONObject.quote(pendingNotify[0]) + ","
                    + org.json.JSONObject.quote(pendingNotify[1]) + ","
                    + org.json.JSONObject.quote(pendingNotify[2])
                    + ");else if(n<100)setTimeout(function(){t(n+1)},100)})(0)";
            pendingNotify = null;
            web.evaluateJavascript(js, null);
        }
    }

    /** Termux allowed: read its ani-cli now and reload, so the page sees online episodes at once. */
    @Override public void onRequestPermissionsResult(int code, String[] perms, int[] results) {
        if (code == 3) {
            if (web != null && !isDestroyed() && !isFinishing())
                web.evaluateJavascript("window.hubNotifyBack && hubNotifyBack()", null);
            return;
        }
        if (results.length == 0 || results[0] != android.content.pm.PackageManager.PERMISSION_GRANTED) return;
        if (code == 2) {
            if (web != null && !isDestroyed() && !isFinishing())
                web.evaluateJavascript("window.hubFilesBack && hubFilesBack()", null);  // Android 8–10
            return;
        }
        new Thread(() -> {
            try {
                // Give up after 2 min (a first start unpacks the hub first): it didn't start.
                int tries = 0;
                while (hub == null || !up()) {
                    if (++tries > 1200) { Log.e(TAG, "the hub did not start within 2 min"); return; }
                    Thread.sleep(100);
                }
                Python.getInstance().getModule("animehub.android").callAttr("fetch_anicli", true);
            } catch (Exception e) {
                Log.e(TAG, "ani-cli check after the permission failed", e);
            }
            runOnUiThread(() -> {
                if (!isDestroyed() && !isFinishing() && web != null) web.reload();
            });
        }, "termux-allowed").start();
    }

    /**
     * Where a link goes. The hub stays here; so do AniList's and MyAnimeList's
     * sign-in pages. Their way back is registered for the PC's address
     * (localhost:8787), which this app brings to its own hub. Anything else
     * (F-Droid, a show's AniList page) opens in the phone's browser.
     */
    class Links extends WebViewClient {
        /** A sign-in is under way: AniList or MyAnimeList pages stay here until it comes back. */
        boolean signingIn;

        @Override public void onPageStarted(WebView v, String url, android.graphics.Bitmap favicon) {
            // Back from an unfinished sign-in never passes shouldOverrideUrlLoading:
            // once the hub's page loads again, AniList links go to the browser again.
            String h = hub;
            if (h != null && url != null && url.startsWith(h)) signingIn = false;
            if (fullscreen) setFullscreen(false);
            setRequestedOrientation(ActivityInfo.SCREEN_ORIENTATION_UNSPECIFIED);  // a player left turned
        }

        @Override public void onPageFinished(WebView v, String url) {
            String h = hub;
            if (h != null && url != null && url.startsWith(h)) handOver();
        }

        /**
         * Without this, Android kills the whole app when the page's renderer
         * goes, the hub inside it too (S8-1). Returning true keeps the app.
         */
        @Override public boolean onRenderProcessGone(WebView v, android.webkit.RenderProcessGoneDetail d) {
            Log.e(TAG, "the page's renderer " + (d != null && d.didCrash() ? "crashed" : "was stopped")
                    + ": opening the page again");
            if (v == web) {
                renewWeb();
            } else {  // an older WebView, already replaced: only let it go
                if (v.getParent() instanceof android.view.ViewGroup) ((android.view.ViewGroup) v.getParent()).removeView(v);
                v.destroy();
            }
            return true;
        }

        @Override public boolean shouldOverrideUrlLoading(WebView v, WebResourceRequest req) {
            Uri u = req.getUrl();
            String scheme = u.getScheme() == null ? "" : u.getScheme();
            String host = u.getHost() == null ? "" : u.getHost().toLowerCase(java.util.Locale.ROOT);
            String h = hub;
            if (h != null && u.toString().startsWith(h)) {
                signingIn = false;
                return false;
            }
            if ("http".equalsIgnoreCase(scheme)
                    && (host.equals("localhost") || host.equals("127.0.0.1")) && u.getPort() == 8787
                    && u.getPath() != null && u.getPath().startsWith("/auth/") && h != null) {
                String back = h + u.getPath().substring(1)
                        + (u.getEncodedQuery() != null ? "?" + u.getEncodedQuery() : "")
                        + (u.getEncodedFragment() != null ? "#" + u.getEncodedFragment() : "");
                signingIn = false;
                v.loadUrl(back);
                return true;
            }
            // AniList's and MyAnimeList's sign-in stays here until it comes back,
            // including the login page their sign-in address redirects to at once.
            String path = u.getPath() == null ? "" : u.getPath();
            boolean account = "https".equalsIgnoreCase(scheme)
                    && (site(host, "anilist.co") || site(host, "myanimelist.net"));
            if (account && (path.startsWith("/api/v2/oauth") || path.startsWith("/v1/oauth2"))) signingIn = true;
            if (account && signingIn) return false;
            if (!"http".equalsIgnoreCase(scheme) && !"https".equalsIgnoreCase(scheme)) {
                Log.w(TAG, "blocked non-http external link: " + scheme);
                return true;
            }
            try {
                startActivity(new Intent(Intent.ACTION_VIEW, u));
            } catch (Exception e) {
                Log.e(TAG, "no app opens " + u, e);
            }
            return true;
        }
    }

    /** The site itself or one of its subdomains, not a lookalike (evilanilist.co). */
    static boolean site(String host, String domain) {
        return host.equals(domain) || host.endsWith("." + domain);
    }

    /** Back from Android's file-access or notification screen: refresh Settings. */
    boolean askedFiles;
    boolean askedNotify;

    @Override protected void onResume() {
        super.onResume();
        active = this;
        Intent ask = Updater.takeWaiting();
        if (ask != null) {
            try {
                startActivity(ask);
            } catch (Exception e) {
                Log.e(TAG, "could not open Android's update prompt", e);
            }
        }
        if (fullscreen) applyFullscreen();
        if (askedFiles) {
            askedFiles = false;
            if (web != null) web.evaluateJavascript("window.hubFilesBack && hubFilesBack()", null);  // keeps the tour's page
        }
        if (askedNotify) {
            askedNotify = false;
            if (web != null) web.evaluateJavascript("window.hubNotifyBack && hubNotifyBack()", null);
        }
    }

    @Override protected void onPause() {
        if (active == this) active = null;
        super.onPause();
    }

    @Override protected void onDestroy() {
        if (active == this) active = null;
        if (root != null && web != null) root.removeView(web);
        if (web != null) {
            web.stopLoading();
            web.removeJavascriptInterface("AnimeHubApp");
            web.setWebViewClient(new WebViewClient());
            web.destroy();
            web = null;
        }
        root = null;
        super.onDestroy();
    }

    @Override public void onWindowFocusChanged(boolean hasFocus) {
        super.onWindowFocusChanged(hasFocus);
        if (hasFocus && fullscreen) applyFullscreen();
    }

    /** What the page may ask of the app: window.AnimeHubApp. */
    class Page {
        /** Your own anime files: Android's "All files access" screen (11+), or the plain read prompt. */
        @JavascriptInterface public void askFiles() {
            runOnUiThread(() -> {
                if (!onHubPage()) return;
                if (android.os.Build.VERSION.SDK_INT >= 30) {
                    askedFiles = true;
                    try {
                        startActivity(new Intent(android.provider.Settings.ACTION_MANAGE_APP_ALL_FILES_ACCESS_PERMISSION,
                                Uri.parse("package:" + getPackageName())));
                    } catch (Exception e) {
                        try {
                            startActivity(new Intent(android.provider.Settings.ACTION_MANAGE_ALL_FILES_ACCESS_PERMISSION));
                        } catch (Exception e2) {
                            askedFiles = false;
                            Log.e(TAG, "cannot open all-files-access settings", e2);
                        }
                    }
                } else {
                    requestPermissions(new String[]{"android.permission.READ_EXTERNAL_STORAGE"}, 2);
                }
            });
        }

        /** Ask for Android's notification permission (Android 13+), or open notification settings. */
        @JavascriptInterface public void askNotify() {
            runOnUiThread(() -> {
                if (!onHubPage()) return;
                if (android.os.Build.VERSION.SDK_INT >= 33
                        && checkSelfPermission("android.permission.POST_NOTIFICATIONS")
                           != android.content.pm.PackageManager.PERMISSION_GRANTED) {
                    requestPermissions(new String[]{"android.permission.POST_NOTIFICATIONS"}, 3);
                } else {
                    askedNotify = true;
                    try {
                        Intent i = new Intent(android.provider.Settings.ACTION_APP_NOTIFICATION_SETTINGS)
                                .putExtra(android.provider.Settings.EXTRA_APP_PACKAGE, getPackageName());
                        startActivity(i);
                    } catch (Exception e) {
                        askedNotify = false;
                        Log.e(TAG, "cannot open notification settings", e);
                    }
                }
            });
        }

        /** Ask for the Termux permission when it is missing (Settings or the tour's "Check again"). */
        @JavascriptInterface public void askTermux() {
            runOnUiThread(() -> {
                if (!onHubPage()) return;
                if (TermuxBridge.termuxInstalled() && !TermuxBridge.allowed())
                    requestPermissions(new String[]{TermuxBridge.PERMISSION}, 1);
            });
        }

        /** Full-screen player: hide or restore Android's status and navigation bars. */
        @JavascriptInterface public void setFullscreen(boolean on) {
            runOnUiThread(() -> {
                if (!onHubPage()) return;
                MainActivity.this.setFullscreen(on);
            });
        }

        /**
         * The player's Turn button (TODO 302): "landscape" (either side, by the sensor),
         * "portrait", or anything else to follow the phone's own auto-rotate again.
         */
        @JavascriptInterface public void setOrientation(String how) {
            int o = "landscape".equals(how) ? ActivityInfo.SCREEN_ORIENTATION_SENSOR_LANDSCAPE
                    : "portrait".equals(how) ? ActivityInfo.SCREEN_ORIENTATION_PORTRAIT
                    : ActivityInfo.SCREEN_ORIENTATION_UNSPECIFIED;
            runOnUiThread(() -> {
                if (!onHubPage()) return;
                setRequestedOrientation(o);
            });
        }
    }

    void setFullscreen(boolean on) {
        fullscreen = on;
        applyFullscreen();
    }

    @SuppressWarnings("deprecation")
    void applyFullscreen() {
        android.view.Window w = getWindow();
        if (android.os.Build.VERSION.SDK_INT >= 28 && android.os.Build.VERSION.SDK_INT < 35) {
            android.view.WindowManager.LayoutParams lp = w.getAttributes();
            lp.layoutInDisplayCutoutMode = fullscreen
                    ? android.view.WindowManager.LayoutParams.LAYOUT_IN_DISPLAY_CUTOUT_MODE_SHORT_EDGES
                    : android.view.WindowManager.LayoutParams.LAYOUT_IN_DISPLAY_CUTOUT_MODE_DEFAULT;
            w.setAttributes(lp);
        }
        if (android.os.Build.VERSION.SDK_INT >= 30) {
            android.view.WindowInsetsController ctrl = w.getInsetsController();
            if (ctrl != null) {
                if (fullscreen) {
                    ctrl.setSystemBarsBehavior(android.view.WindowInsetsController.BEHAVIOR_SHOW_TRANSIENT_BARS_BY_SWIPE);
                    ctrl.hide(android.view.WindowInsets.Type.systemBars());
                } else {
                    ctrl.show(android.view.WindowInsets.Type.systemBars());
                }
            }
        } else {
            int flags = fullscreen
                    ? (android.view.View.SYSTEM_UI_FLAG_IMMERSIVE_STICKY
                        | android.view.View.SYSTEM_UI_FLAG_FULLSCREEN
                        | android.view.View.SYSTEM_UI_FLAG_HIDE_NAVIGATION
                        | android.view.View.SYSTEM_UI_FLAG_LAYOUT_STABLE
                        | android.view.View.SYSTEM_UI_FLAG_LAYOUT_FULLSCREEN
                        | android.view.View.SYSTEM_UI_FLAG_LAYOUT_HIDE_NAVIGATION)
                    : android.view.View.SYSTEM_UI_FLAG_VISIBLE;
            w.getDecorView().setSystemUiVisibility(flags);
        }
        if (root != null) {
            root.setBackgroundColor(fullscreen ? 0xff000000 : 0xff101114);
            if (fullscreen) root.setPadding(0, 0, 0, 0);
            root.requestApplyInsets();
        }
    }

    /** Pass the display cutout insets to the full-screen player's controls without shrinking the video. */
    void pushCutout(int l, int t, int r, int b) {
        if (web == null || isDestroyed() || isFinishing()) return;
        float d = getResources().getDisplayMetrics().density;
        if (d <= 0) d = 1f;
        int dl = Math.round(l / d), dt = Math.round(t / d), dr = Math.round(r / d), db = Math.round(b / d);
        String key = dl + "," + dt + "," + dr + "," + db;
        if (key.equals(lastCutout)) return;
        lastCutout = key;
        String js = "(function(s){s.setProperty('--pp-sal','" + dl + "px');"
                + "s.setProperty('--pp-sat','" + dt + "px');"
                + "s.setProperty('--pp-sar','" + dr + "px');"
                + "s.setProperty('--pp-sab','" + db + "px');})(document.documentElement.style)";
        web.evaluateJavascript(js, null);
    }

    /**
     * Android 15 draws apps under the status bar, the gesture bar and the
     * keyboard. The page sits inside them instead: padding as big as the
     * bars (and the keyboard, so it never covers the search box), in the
     * page's own background colour. While the video player is full screen
     * the padding clears so the video fills the whole display.
     */
    @SuppressWarnings("deprecation")
    android.view.View fitted(WebView web) {
        root = new android.widget.FrameLayout(this);
        root.setBackgroundColor(0xff101114);
        root.addView(web);
        root.setOnApplyWindowInsetsListener((v, in) -> {
            if (fullscreen) {
                v.setPadding(0, 0, 0, 0);
                if (android.os.Build.VERSION.SDK_INT >= 30) {
                    android.graphics.Insets cut = in.getInsets(android.view.WindowInsets.Type.displayCutout());
                    pushCutout(cut.left, cut.top, cut.right, cut.bottom);
                } else if (android.os.Build.VERSION.SDK_INT >= 28 && in.getDisplayCutout() != null) {
                    android.view.DisplayCutout c = in.getDisplayCutout();
                    pushCutout(c.getSafeInsetLeft(), c.getSafeInsetTop(), c.getSafeInsetRight(), c.getSafeInsetBottom());
                } else {
                    pushCutout(0, 0, 0, 0);
                }
                return in;
            }
            pushCutout(0, 0, 0, 0);
            int l, t, r, b;
            if (android.os.Build.VERSION.SDK_INT >= 30) {
                android.graphics.Insets bars = in.getInsets(android.view.WindowInsets.Type.systemBars()
                        | android.view.WindowInsets.Type.displayCutout());
                android.graphics.Insets ime = in.getInsets(android.view.WindowInsets.Type.ime());
                l = bars.left; t = bars.top; r = bars.right; b = Math.max(bars.bottom, ime.bottom);
                v.setPadding(l, t, r, b);
                return android.view.WindowInsets.CONSUMED;
            }
            l = in.getSystemWindowInsetLeft(); t = in.getSystemWindowInsetTop();
            r = in.getSystemWindowInsetRight(); b = in.getSystemWindowInsetBottom();
            v.setPadding(l, t, r, b);
            return in.consumeSystemWindowInsets();
        });
        return root;
    }

    @Override protected void onSaveInstanceState(Bundle out) {
        super.onSaveInstanceState(out);
        if (pendingWebState != null) out.putAll(pendingWebState);
        else if (web != null) web.saveState(out);
    }

    @Override public void onBackPressed() {
        if (web != null && web.canGoBack()) web.goBack();  // the page keeps its own history (pushNav)
        else super.onBackPressed();
    }

    void showStartError(String detail) {
        String safe = detail == null ? "" : detail
                .replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;");
        String html = "<!doctype html><meta name='viewport' content='width=device-width,initial-scale=1'>"
                + "<body style='margin:0;background:#101114;color:#e6e8ec;font:16px/1.5 sans-serif;"
                + "display:flex;align-items:center;justify-content:center;min-height:100vh;padding:24px;box-sizing:border-box'>"
                + "<div style='max-width:420px'>"
                + "<div style='font-size:20px;font-weight:500;margin-bottom:8px'>AnimeHub couldn't start</div>"
                + "<div style='color:#9aa1ad;margin-bottom:16px'>Close the app and open it again.</div>"
                + (safe.isEmpty() ? "" : "<div style='color:#7d8594;font-size:13px;word-break:break-word'>" + safe + "</div>")
                + "</div></body>";
        runOnUiThread(() -> {
            if (isDestroyed() || isFinishing() || web == null) return;
            web.loadDataWithBaseURL(null, html, "text/html", "utf-8", null);
        });
    }

    void startHub() {
        try {
            boolean startedHere = false;
            synchronized (MainActivity.class) {
                if (hub == null) {
                    File code = unpack(this);
                    if (!Python.isStarted()) Python.start(new AndroidPlatform(this));
                    int port = Python.getInstance().getModule("animehub_start")
                            .callAttr("run", code.getPath(), getFilesDir().getPath(), KEY).toInt();
                    String url = "http://127.0.0.1:" + port + "/";
                    android.webkit.CookieManager cm = android.webkit.CookieManager.getInstance();
                    cm.setCookie(url, "animehub_app=" + KEY + "; Path=/; HttpOnly; SameSite=Strict");
                    cm.flush();
                    hub = url;
                    startedHere = true;
                }
            }
            final String waited = hub;
            for (int i = 0; i < 400; i++) {
                if (up()) {
                    final boolean reload = startedHere;
                    final String target = hub;
                    runOnUiThread(() -> {
                        if (isDestroyed() || isFinishing() || web == null) return;
                        if (pendingWebState != null) {
                            web.restoreState(pendingWebState);
                            pendingWebState = null;
                        }
                        String u = web.getUrl();
                        if (u == null || !u.startsWith(target)) {
                            web.loadUrl(target);
                        } else if (reload) {
                            web.reload();
                        }
                    });
                    return;
                }
                // Its thread ended (a failed bind, a broken database): no use
                // waiting, and the next start in this process starts it again
                // instead of waiting on a dead port.
                if (i % 10 == 9 && !hubAlive()) {
                    synchronized (MainActivity.class) {
                        if (waited != null && waited.equals(hub) && !hubAlive()) hub = null;
                    }
                    Log.e(TAG, "the hub stopped while starting");
                    showStartError("The local hub stopped while starting.");
                    return;
                }
                Thread.sleep(100);
            }
            Log.e(TAG, "the hub did not start within 40 s");
            showStartError("The local hub did not respond within 40 seconds.");
        } catch (Exception e) {
            Log.e(TAG, "the hub could not start", e);
            showStartError(e.getMessage() != null ? e.getMessage() : e.getClass().getSimpleName());
        }
    }

    /** animehub_start's "hub" thread is still there (false only when Python says so). */
    static boolean hubAlive() {
        try {
            for (com.chaquo.python.PyObject t : Python.getInstance().getModule("threading").callAttr("enumerate").asList())
                if ("hub".equals(String.valueOf(t.get("name")))) return true;
            return false;
        } catch (Exception e) {
            return true;  // can't tell: keep waiting as before
        }
    }

    static boolean up() {
        String h = hub;
        if (h == null) return false;
        HttpURLConnection c = null;
        try {
            c = (HttpURLConnection) new URL(h).openConnection();
            c.setConnectTimeout(300);
            c.setReadTimeout(2000);
            c.setRequestProperty("Cookie", "animehub_app=" + KEY);
            return c.getResponseCode() == 200;
        } catch (IOException e) {
            return false;
        } finally {
            if (c != null) c.disconnect();
        }
    }

    /** The hub's code out of the APK, once per installed version. */
    static File unpack(android.content.Context ctx) throws Exception {
        File hub = new File(ctx.getFilesDir(), "hub"), mark = new File(ctx.getFilesDir(), "hub.version");
        PackageInfo p = ctx.getPackageManager().getPackageInfo(ctx.getPackageName(), 0);
        String want = p.versionName + " " + p.lastUpdateTime;
        if (hub.isDirectory() && mark.isFile()
                && want.equals(new String(Files.readAllBytes(mark.toPath()), StandardCharsets.UTF_8))) return hub;
        delete(hub);
        copy(ctx.getAssets(), "hub", hub);
        Files.write(mark.toPath(), want.getBytes(StandardCharsets.UTF_8));
        return hub;
    }

    static void delete(File f) {
        File[] kids = f.listFiles();
        if (kids != null) for (File k : kids) delete(k);
        f.delete();
    }

    static void copy(AssetManager am, String path, File dst) throws IOException {
        String[] kids = am.list(path);
        if (kids != null && kids.length > 0) {
            dst.mkdirs();
            for (String k : kids) copy(am, path + "/" + k, new File(dst, k));
            return;
        }
        try (InputStream in = am.open(path); OutputStream out = new FileOutputStream(dst)) {
            byte[] buf = new byte[65536];
            int n;
            while ((n = in.read(buf)) > 0) out.write(buf, 0, n);
        }
    }
}
