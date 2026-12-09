package app.outreach.agent;

import android.app.Activity;
import android.content.Intent;
import android.content.SharedPreferences;
import android.graphics.Color;
import android.hardware.biometrics.BiometricManager;
import android.hardware.biometrics.BiometricPrompt;
import android.os.Bundle;
import android.os.CancellationSignal;
import android.security.keystore.KeyGenParameterSpec;
import android.security.keystore.KeyProperties;
import android.util.Base64;
import android.view.View;
import android.webkit.JavascriptInterface;
import android.webkit.WebChromeClient;
import android.net.Uri;
import android.webkit.ValueCallback;
import android.webkit.WebResourceRequest;
import android.webkit.WebResourceResponse;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;

import java.nio.charset.StandardCharsets;
import java.security.KeyStore;

import javax.crypto.Cipher;
import javax.crypto.KeyGenerator;
import javax.crypto.SecretKey;
import javax.crypto.spec.GCMParameterSpec;

/** Shell for the outreach panel: fingerprint / screen-lock unlock, GitHub token encrypted with the Android Keystore,
 *  and a WebView running assets/index.html, which talks to the private GitHub repo directly. */
public class MainActivity extends Activity {
    private static final String KEY_ALIAS = "outreach_token_key";
    private static final long RELOCK_MS = 2 * 60 * 1000;
    private WebView web;
    private boolean unlocked = false, loaded = false;
    private long pausedAt = 0;
    private ValueCallback<Uri[]> fileCb;
    private static final int PICK = 41;

    @Override protected void onCreate(Bundle b) {
        super.onCreate(b);
        int dark = Color.parseColor("#0c0c0b");
        getWindow().setStatusBarColor(dark);
        getWindow().setNavigationBarColor(dark);
        web = new WebView(this);
        web.setBackgroundColor(dark);
        web.setVisibility(View.INVISIBLE);
        setContentView(web);
        WebSettings s = web.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);
        s.setAllowFileAccess(false);
        s.setAllowContentAccess(false);
        web.addJavascriptInterface(new Bridge(), "Native");
        web.setWebChromeClient(new WebChromeClient() {
            @Override public boolean onShowFileChooser(WebView v, ValueCallback<Uri[]> cb, FileChooserParams params) {
                if (fileCb != null) fileCb.onReceiveValue(null);
                fileCb = cb;
                Intent i = new Intent(Intent.ACTION_GET_CONTENT).addCategory(Intent.CATEGORY_OPENABLE).setType("*/*")
                        .putExtra(Intent.EXTRA_MIME_TYPES, new String[]{"image/*", "application/pdf", "text/*"})
                        .putExtra(Intent.EXTRA_ALLOW_MULTIPLE, true);
                try { startActivityForResult(Intent.createChooser(i, "Attach"), PICK); } catch (Exception e) { fileCb = null; return false; }
                return true;
            }
        });
        web.setWebViewClient(new WebViewClient() {
            @Override public boolean shouldOverrideUrlLoading(WebView v, WebResourceRequest r) {
                if ("outreach.app".equals(r.getUrl().getHost())) return false;
                startActivity(new Intent(Intent.ACTION_VIEW, r.getUrl()));   // links open in the browser
                return true;
            }
            @Override public WebResourceResponse shouldInterceptRequest(WebView v, WebResourceRequest r) {
                Uri u = r.getUrl();
                if (!"outreach.app".equals(u.getHost())) return null;           // GitHub / Claude API calls go to the network
                String path = u.getPath() == null || u.getPath().equals("/") ? "index.html" : u.getPath().substring(1);
                if (path.contains("..")) return null;
                String mime = path.endsWith(".js") ? "text/javascript" : path.endsWith(".png") ? "image/png" : "text/html";
                try { return new WebResourceResponse(mime, "UTF-8", getAssets().open(path)); } catch (Exception e) { return null; }
            }
        });
        unlock();
    }

    private void unlock() {
        BiometricPrompt p = new BiometricPrompt.Builder(this)
                .setTitle("Unlock Outreach")
                .setSubtitle("Fingerprint, face or screen lock")
                .setAllowedAuthenticators(BiometricManager.Authenticators.BIOMETRIC_WEAK
                        | BiometricManager.Authenticators.DEVICE_CREDENTIAL)
                .build();
        p.authenticate(new CancellationSignal(), getMainExecutor(), new BiometricPrompt.AuthenticationCallback() {
            @Override public void onAuthenticationSucceeded(BiometricPrompt.AuthenticationResult r) { open(); }
            @Override public void onAuthenticationError(int code, CharSequence msg) {
                // No screen lock set up on this phone: let the user in, the app will ask them to add one.
                if (code == BiometricPrompt.BIOMETRIC_ERROR_NO_DEVICE_CREDENTIAL || code == BiometricPrompt.BIOMETRIC_ERROR_HW_NOT_PRESENT) open();
                else finish();
            }
        });
    }

    private void open() {
        unlocked = true;
        if (!loaded) { loaded = true; web.loadUrl("https://outreach.app/index.html"); }
        web.setVisibility(View.VISIBLE);
    }

    @Override protected void onActivityResult(int req, int res, Intent data) {
        super.onActivityResult(req, res, data);
        if (req != PICK || fileCb == null) return;
        Uri[] out = null;
        if (res == RESULT_OK && data != null) {
            if (data.getClipData() != null) {
                out = new Uri[data.getClipData().getItemCount()];
                for (int i = 0; i < out.length; i++) out[i] = data.getClipData().getItemAt(i).getUri();
            } else if (data.getData() != null) out = new Uri[]{data.getData()};
        }
        fileCb.onReceiveValue(out); fileCb = null;
        pausedAt = 0;                                  // coming back from the picker should not re-lock
    }

    @Override protected void onPause() { super.onPause(); pausedAt = System.currentTimeMillis(); }

    @Override protected void onResume() {
        super.onResume();
        if (unlocked && pausedAt > 0 && System.currentTimeMillis() - pausedAt > RELOCK_MS) {
            unlocked = false; web.setVisibility(View.INVISIBLE); unlock();
        }
    }

    @Override public void onBackPressed() {
        web.evaluateJavascript("window.back && window.back()", v -> { if (!"true".equals(v)) MainActivity.super.onBackPressed(); });
    }

    // ---------- encrypted storage ----------
    private SecretKey key() throws Exception {
        KeyStore ks = KeyStore.getInstance("AndroidKeyStore"); ks.load(null);
        if (!ks.containsAlias(KEY_ALIAS)) {
            KeyGenerator g = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, "AndroidKeyStore");
            g.init(new KeyGenParameterSpec.Builder(KEY_ALIAS, KeyProperties.PURPOSE_ENCRYPT | KeyProperties.PURPOSE_DECRYPT)
                    .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
                    .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE).build());
            g.generateKey();
        }
        return (SecretKey) ks.getKey(KEY_ALIAS, null);
    }
    private SharedPreferences prefs() { return getSharedPreferences("outreach", MODE_PRIVATE); }

    private String enc(String plain) throws Exception {
        Cipher c = Cipher.getInstance("AES/GCM/NoPadding"); c.init(Cipher.ENCRYPT_MODE, key());
        return Base64.encodeToString(c.getIV(), Base64.NO_WRAP) + ":" + Base64.encodeToString(c.doFinal(plain.getBytes(StandardCharsets.UTF_8)), Base64.NO_WRAP);
    }
    private String dec(String s) throws Exception {
        String[] p = s.split(":", 2);
        Cipher c = Cipher.getInstance("AES/GCM/NoPadding");
        c.init(Cipher.DECRYPT_MODE, key(), new GCMParameterSpec(128, Base64.decode(p[0], Base64.NO_WRAP)));
        return new String(c.doFinal(Base64.decode(p[1], Base64.NO_WRAP)), StandardCharsets.UTF_8);
    }

    private class Bridge {
        @JavascriptInterface public String getSecret(String name) {
            try {
                String v = prefs().getString("sec_" + name, null);
                if (v != null) return dec(v);
                if ("github".equals(name)) {                       // version 1.0 stored the GitHub token here
                    String t = prefs().getString("tok", null), iv = prefs().getString("iv", null);
                    if (t != null && iv != null) return dec(iv + ":" + t);
                }
                return "";
            } catch (Exception e) { return ""; }
        }
        @JavascriptInterface public boolean setSecret(String name, String value) {
            try { prefs().edit().putString("sec_" + name, enc(value)).apply(); return true; } catch (Exception e) { return false; }
        }
        @JavascriptInterface public void clearSecret(String name) {
            SharedPreferences.Editor e = prefs().edit().remove("sec_" + name);
            if ("github".equals(name)) e.remove("tok").remove("iv");
            e.apply();
        }
        @JavascriptInterface public String get(String k) { return prefs().getString("p_" + k, ""); }
        @JavascriptInterface public void set(String k, String v) { prefs().edit().putString("p_" + k, v).apply(); }
        @JavascriptInterface public void lock() { runOnUiThread(() -> { unlocked = false; web.setVisibility(View.INVISIBLE); unlock(); }); }
    }
}
