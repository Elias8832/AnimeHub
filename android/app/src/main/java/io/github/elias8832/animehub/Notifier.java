package io.github.elias8832.animehub;

import android.app.AlarmManager;
import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.PackageManager;
import android.graphics.Bitmap;
import android.graphics.BitmapFactory;
import android.net.Uri;
import android.os.Build;
import android.util.Log;
import java.io.File;
import org.json.JSONArray;
import org.json.JSONObject;

/**
 * Native Android notifications for airing episodes, downloads and updates.
 * Upcoming airings are scheduled locally with AlarmManager from schedule.json,
 * so pings arrive even when the app is closed and the PC is off.
 */
public class Notifier {
    static final String TAG = "AnimeHub";
    static final String PREFS = "animehub_notify";
    static final String KEY_AIRINGS = "scheduled_airings";
    static final String KEY_SHOWN = "shown_airings";
    static final long SHOWN_KEEP_MS = 14L * 24 * 3600 * 1000;
    static final String ACTION_AIRING = "io.github.elias8832.animehub.ACTION_AIRING_NOTIFY";
    static final String CH_AIRING = "airing";
    static final String CH_DOWNLOADS = "downloads";
    static final String CH_UPDATES = "updates";
    static volatile Context ctx;

    static void ensureChannels(Context c) {
        if (Build.VERSION.SDK_INT < 26 || c == null) return;
        NotificationManager nm = c.getSystemService(NotificationManager.class);
        if (nm == null) return;
        nm.createNotificationChannel(new NotificationChannel(
                CH_AIRING, "New episodes", NotificationManager.IMPORTANCE_DEFAULT));
        nm.createNotificationChannel(new NotificationChannel(
                CH_DOWNLOADS, "Downloads", NotificationManager.IMPORTANCE_DEFAULT));
        nm.createNotificationChannel(new NotificationChannel(
                CH_UPDATES, "Updates", NotificationManager.IMPORTANCE_LOW));
    }

    /** True when Android allows this app to post notifications. */
    public static boolean hasPermission() {
        Context c = ctx;
        if (c == null) return false;
        NotificationManager nm = c.getSystemService(NotificationManager.class);
        if (nm == null || !nm.areNotificationsEnabled()) return false;
        if (Build.VERSION.SDK_INT >= 33) {
            return c.checkSelfPermission("android.permission.POST_NOTIFICATIONS")
                    == PackageManager.PERMISSION_GRANTED;
        }
        return true;
    }

    /**
     * True for the first caller per episode. The alarm and the open app both
     * see an episode air; only the one that claims it posts.
     */
    public static synchronized boolean claimAiring(int id) {
        Context c = ctx;
        if (c == null) return true;
        SharedPreferences sp = c.getSharedPreferences(PREFS, Context.MODE_PRIVATE);
        long now = System.currentTimeMillis();
        JSONObject keep = new JSONObject();
        try {
            JSONObject old = new JSONObject(sp.getString(KEY_SHOWN, "{}"));
            for (java.util.Iterator<String> it = old.keys(); it.hasNext(); ) {
                String k = it.next();
                if (now - old.optLong(k) < SHOWN_KEEP_MS) keep.put(k, old.optLong(k));
            }
            if (keep.has(String.valueOf(id))) return false;
            keep.put(String.valueOf(id), now);
        } catch (org.json.JSONException e) {
            Log.w(TAG, "could not read shown airings", e);
        }
        sp.edit().putString(KEY_SHOWN, keep.toString()).commit();
        return true;
    }

    static String channelFor(String raw) {
        if (CH_DOWNLOADS.equals(raw)) return CH_DOWNLOADS;
        if (CH_UPDATES.equals(raw)) return CH_UPDATES;
        return CH_AIRING;
    }

    static Bitmap loadIcon(String path) {
        if (path == null || path.isEmpty()) return null;
        File f = new File(path);
        if (!f.isFile()) return null;
        try {
            BitmapFactory.Options opts = new BitmapFactory.Options();
            opts.inJustDecodeBounds = true;
            BitmapFactory.decodeFile(path, opts);
            int maxDim = Math.max(opts.outWidth, opts.outHeight);
            int sample = 1;
            while (maxDim / sample > 256) sample *= 2;
            BitmapFactory.Options dec = new BitmapFactory.Options();
            dec.inSampleSize = sample;
            return BitmapFactory.decodeFile(path, dec);
        } catch (Exception e) {
            return null;
        }
    }

    static PendingIntent openIntent(Context c, int reqCode, String route, String action, String ep) {
        Uri.Builder ub = new Uri.Builder()
                .scheme("animehub")
                .authority("open")
                .appendQueryParameter("route", route == null || route.isEmpty() ? "home" : route);
        if (action != null && !action.isEmpty()) ub.appendQueryParameter("action", action);
        if (ep != null && !ep.isEmpty()) ub.appendQueryParameter("ep", ep);
        Intent i = new Intent(Intent.ACTION_VIEW, ub.build(), c, MainActivity.class);
        i.setFlags(Intent.FLAG_ACTIVITY_NEW_TASK | Intent.FLAG_ACTIVITY_SINGLE_TOP | Intent.FLAG_ACTIVITY_CLEAR_TOP);
        return PendingIntent.getActivity(
                c, reqCode, i, PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);
    }

    /** Post a notification immediately (called from Python or NotifyReceiver). */
    public static boolean post(String channel, int id, String title, String body,
                               String route, String iconPath, String actionsJson) {
        return postWithContext(ctx, channel, id, title, body, route, iconPath, actionsJson);
    }

    @SuppressWarnings("deprecation")
    static boolean postWithContext(Context c, String channel, int id, String title, String body,
                                   String route, String iconPath, String actionsJson) {
        if (c == null) return false;
        ctx = c.getApplicationContext();
        if (!hasPermission()) return false;
        ensureChannels(c);
        NotificationManager nm = c.getSystemService(NotificationManager.class);
        if (nm == null) return false;

        String ch = channelFor(channel);
        Notification.Builder b = Build.VERSION.SDK_INT >= 26
                ? new Notification.Builder(c, ch)
                : new Notification.Builder(c);
        b.setSmallIcon(R.drawable.ic_notify)
                .setContentTitle(title == null ? "Anime Hub" : title)
                .setContentText(body == null ? "" : body)
                .setAutoCancel(true)
                .setContentIntent(openIntent(c, id * 10, route, null, null));
        Bitmap large = loadIcon(iconPath);
        if (large != null) b.setLargeIcon(large);

        if (actionsJson != null && !actionsJson.isEmpty()) {
            try {
                JSONArray arr = new JSONArray(actionsJson);
                for (int i = 0; i < Math.min(arr.length(), 3); i++) {
                    JSONObject o = arr.getJSONObject(i);
                    String aid = o.optString("id", "");
                    String lbl = o.optString("label", "");
                    String ep = o.isNull("ep") ? "" : String.valueOf(o.opt("ep"));
                    if (!aid.isEmpty() && !lbl.isEmpty()) {
                        PendingIntent pi = openIntent(c, id * 10 + i + 1, route, aid, ep);
                        b.addAction(new Notification.Action.Builder(null, lbl, pi).build());
                    }
                }
            } catch (Exception e) {
                Log.w(TAG, "could not parse notification actions", e);
            }
        }
        try {
            nm.notify(id, b.build());
            return true;
        } catch (SecurityException e) {
            Log.w(TAG, "notification permission denied", e);
            return false;
        }
    }

    static PendingIntent alarmIntent(Context c, int id, JSONObject item) {
        Intent i = new Intent(c, NotifyReceiver.class);
        i.setAction(ACTION_AIRING);
        i.putExtra("id", id);
        if (item != null) i.putExtra("item", item.toString());
        return PendingIntent.getBroadcast(
                c, id, i, PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);
    }

    /** An alarm that is due but still on its way (Android may hold it back) stays, or its episode would get lost. */
    static void cancelOld(Context c, AlarmManager am, String oldJson) {
        if (oldJson == null || oldJson.isEmpty()) return;
        try {
            long now = System.currentTimeMillis();
            JSONArray prev = new JSONArray(oldJson);
            for (int i = 0; i < prev.length(); i++) {
                JSONObject o = prev.getJSONObject(i);
                int id = o.optInt("id", 0);
                if (id != 0 && o.optLong("fire_at_ms", 0L) > now) am.cancel(alarmIntent(c, id, null));
            }
        } catch (Exception ignored) {}
    }

    /** Replace all locally scheduled airing alarms with the latest upcoming list. */
    public static void scheduleAirings(String itemsJson) {
        Context c = ctx;
        if (c == null) return;
        AlarmManager am = c.getSystemService(AlarmManager.class);
        if (am == null) return;
        SharedPreferences sp = c.getSharedPreferences(PREFS, Context.MODE_PRIVATE);
        cancelOld(c, am, sp.getString(KEY_AIRINGS, "[]"));
        String clean = itemsJson == null || itemsJson.isEmpty() ? "[]" : itemsJson;
        sp.edit().putString(KEY_AIRINGS, clean).apply();
        armList(c, am, clean);
    }

    /** Re-arm saved airing alarms after device reboot (zero Python startup). */
    static void rescheduleSaved(Context c) {
        if (c == null) return;
        ctx = c.getApplicationContext();
        AlarmManager am = c.getSystemService(AlarmManager.class);
        if (am == null) return;
        SharedPreferences sp = c.getSharedPreferences(PREFS, Context.MODE_PRIVATE);
        armList(c, am, sp.getString(KEY_AIRINGS, "[]"));
    }

    static void armList(Context c, AlarmManager am, String json) {
        long now = System.currentTimeMillis();
        try {
            JSONArray arr = new JSONArray(json);
            for (int i = 0; i < arr.length(); i++) {
                JSONObject o = arr.getJSONObject(i);
                int id = o.optInt("id", 0);
                long fireAt = o.optLong("fire_at_ms", 0L);
                if (id == 0 || fireAt <= now) continue;
                PendingIntent pi = alarmIntent(c, id, o);
                am.setAndAllowWhileIdle(AlarmManager.RTC_WAKEUP, fireAt, pi);
            }
        } catch (Exception e) {
            Log.w(TAG, "could not schedule airing alarms", e);
        }
    }
}
