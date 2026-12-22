package io.github.elias8832.animehub;

import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import org.json.JSONArray;
import org.json.JSONObject;

/**
 * Receives local airing alarms and BOOT_COMPLETED broadcasts so scheduled
 * episode pings survive reboots and fire without starting Python.
 */
public class NotifyReceiver extends BroadcastReceiver {
    @Override public void onReceive(Context context, Intent intent) {
        if (context == null || intent == null) return;
        String action = intent.getAction();
        if (Intent.ACTION_BOOT_COMPLETED.equals(action)) {
            Notifier.rescheduleSaved(context);
            return;
        }
        if (!Notifier.ACTION_AIRING.equals(action)) return;
        String raw = intent.getStringExtra("item");
        if (raw == null || raw.isEmpty()) return;
        try {
            JSONObject o = new JSONObject(raw);
            int id = o.optInt("id", intent.getIntExtra("id", 1));
            Notifier.ctx = context.getApplicationContext();
            if (!Notifier.claimAiring(id)) return;
            String title = o.optString("title", "Anime Hub");
            String body = o.optString("body", "New episode is out");
            String route = o.optString("route", "home");
            String icon = o.optString("icon", "");
            int ep = o.optInt("ep", 0);
            int mid = o.optInt("media_id", 0);
            JSONArray acts = new JSONArray();
            if (mid > 0 && ep > 0) {
                acts.put(new JSONObject().put("id", "play").put("label", "Play").put("ep", ep));
                if (o.optBoolean("can_download", false)) {
                    acts.put(new JSONObject().put("id", "download").put("label", "Download").put("ep", ep));
                }
            }
            Notifier.postWithContext(context, Notifier.CH_AIRING, id, title, body, route, icon, acts.toString());
        } catch (Exception ignored) {}
    }
}
