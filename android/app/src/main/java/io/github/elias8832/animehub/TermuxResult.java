package io.github.elias8832.animehub;

import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;

/** Where Termux sends a job's answer. */
public class TermuxResult extends BroadcastReceiver {
    @Override public void onReceive(Context context, Intent intent) {
        if (intent != null && TermuxBridge.ours(intent)) TermuxBridge.answer(intent.getIntExtra("id", 0), intent.getBundleExtra("result"));
    }
}
