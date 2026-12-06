package io.github.elias8832.animehub;

import android.app.PendingIntent;
import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.content.pm.PackageInstaller;
import android.net.Uri;
import android.provider.Settings;
import android.util.Log;
import java.io.File;
import java.io.FileInputStream;
import java.io.InputStream;
import java.io.OutputStream;

/**
 * Updates (Decision 88): hands the APK the hub downloaded and checked to
 * Android's installer. Android then asks "Do you want to update this app?";
 * nothing installs without that tap.
 */
public class Updater {
    static Context ctx;

    public static void install(String path) throws Exception {
        if (!ctx.getPackageManager().canRequestPackageInstalls()) {
            Intent allow = new Intent(Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES,
                    Uri.parse("package:" + ctx.getPackageName()));
            MainActivity act = MainActivity.active;
            try {
                if (act != null && !act.isFinishing() && !act.isDestroyed()) {
                    act.startActivity(allow);
                } else {
                    allow.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
                    ctx.startActivity(allow);
                }
            } catch (Exception e) {
                Log.e("AnimeHub", "could not open unknown-app-sources settings", e);
            }
            throw new SecurityException("Allow \"Install unknown apps\" for AnimeHub in Android's settings, then tap Update again.");
        }
        File apk = new File(path);
        PackageInstaller pi = ctx.getPackageManager().getPackageInstaller();
        PackageInstaller.SessionParams params = new PackageInstaller.SessionParams(PackageInstaller.SessionParams.MODE_FULL_INSTALL);
        params.setAppPackageName(ctx.getPackageName());
        int id = pi.createSession(params);
        boolean committed = false;
        try {
            try (PackageInstaller.Session s = pi.openSession(id)) {
                try (InputStream in = new FileInputStream(apk); OutputStream out = s.openWrite("AnimeHub.apk", 0, apk.length())) {
                    byte[] buf = new byte[1 << 16];
                    int n;
                    while ((n = in.read(buf)) > 0) out.write(buf, 0, n);
                    s.fsync(out);
                }
                Intent back = new Intent(ctx, Result.class);
                PendingIntent p = PendingIntent.getBroadcast(ctx, id, back,
                        PendingIntent.FLAG_ONE_SHOT | PendingIntent.FLAG_MUTABLE);
                s.commit(p.getIntentSender());
                committed = true;
            }
        } finally {
            if (!committed) {
                try { pi.abandonSession(id); } catch (Exception ignored) {}
            }
        }
    }

    /** Android's answer: show its "Update this app?" screen when it needs the user. */
    public static class Result extends BroadcastReceiver {
        @SuppressWarnings("deprecation")
        @Override public void onReceive(Context context, Intent intent) {
            int status = intent == null ? -99 : intent.getIntExtra(PackageInstaller.EXTRA_STATUS, -99);
            if (status == PackageInstaller.STATUS_PENDING_USER_ACTION) {
                Intent ask = intent.getParcelableExtra(Intent.EXTRA_INTENT);
                if (ask != null) {
                    MainActivity act = MainActivity.active;
                    if (act != null && !act.isFinishing() && !act.isDestroyed()) {
                        try {
                            act.startActivity(ask);
                            return;
                        } catch (Exception e) {
                            Log.w("AnimeHub", "activity start for update failed, falling back", e);
                        }
                    }
                    try {
                        ask.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
                        context.startActivity(ask);
                    } catch (Exception e) {
                        Log.e("AnimeHub", "could not open Android's update prompt", e);
                    }
                }
            } else if (status != PackageInstaller.STATUS_SUCCESS) {
                Log.e("AnimeHub", "update not installed: " + (intent == null ? "" : intent.getStringExtra(PackageInstaller.EXTRA_STATUS_MESSAGE)));
            }
        }
    }
}
