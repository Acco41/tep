package it.tep.mappa;

import android.Manifest;
import android.app.Activity;
import android.content.pm.PackageManager;
import android.os.Bundle;
import android.text.Html;
import android.webkit.GeolocationPermissions;
import android.webkit.WebChromeClient;
import android.webkit.WebSettings;
import android.webkit.WebView;

import com.chaquo.python.Python;
import com.chaquo.python.android.AndroidPlatform;

import java.io.File;
import java.io.InputStream;
import java.nio.file.Files;
import java.nio.file.StandardCopyOption;

public class MainActivity extends Activity {
    static final int PORT = 8765;  // fixed so localStorage (selected lines etc.) survives restarts
    WebView web;

    @Override
    protected void onCreate(Bundle saved) {
        super.onCreate(saved);
        web = new WebView(this);
        setContentView(web);
        WebSettings s = web.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);
        s.setGeolocationEnabled(true);
        web.setWebChromeClient(new WebChromeClient() {
            @Override
            public void onGeolocationPermissionsShowPrompt(String origin, GeolocationPermissions.Callback cb) {
                cb.invoke(origin, true, false);
            }
        });
        if (checkSelfPermission(Manifest.permission.ACCESS_FINE_LOCATION) != PackageManager.PERMISSION_GRANTED)
            requestPermissions(new String[]{Manifest.permission.ACCESS_FINE_LOCATION, Manifest.permission.ACCESS_COARSE_LOCATION}, 0);

        show("Caricamento dati TEP…<br><small>Il primo avvio scarica ~90 MB e può richiedere qualche minuto.</small>");
        new Thread(() -> {
            try {
                for (String name : new String[]{"index.html", "stations_it.json"})
                    try (InputStream in = getAssets().open(name)) {
                        Files.copy(in, new File(getFilesDir(), name).toPath(), StandardCopyOption.REPLACE_EXISTING);
                    }
                if (!Python.isStarted()) Python.start(new AndroidPlatform(this));
                Python.getInstance().getModule("main").callAttr("start", getFilesDir().getPath(), PORT);
                runOnUiThread(() -> web.loadUrl("http://127.0.0.1:" + PORT + "/"));
            } catch (Exception e) {
                runOnUiThread(() -> show("Errore: " + Html.escapeHtml(String.valueOf(e)) + "<br><small>Controlla la connessione e riapri l'app.</small>"));
            }
        }).start();
    }

    void show(String html) {
        web.loadDataWithBaseURL(null, "<body style='font:16px system-ui;padding:24px'>" + html, "text/html", "utf-8", null);
    }

}
