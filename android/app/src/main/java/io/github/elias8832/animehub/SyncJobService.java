package io.github.elias8832.animehub;

import android.app.job.JobInfo;
import android.app.job.JobParameters;
import android.app.job.JobScheduler;
import android.app.job.JobService;
import android.content.ComponentName;
import android.content.Context;
import android.util.Log;
import com.chaquo.python.Python;
import com.chaquo.python.android.AndroidPlatform;
import java.io.File;

/**
 * Quiet periodic Wi-Fi sync with the paired PC while the app is closed
 * (Decision 121). Uses Android's JobScheduler (no permanent notification, no
 * Android 15 dataSync 6-hour cap) to run peersync.sync_once(background=True)
 * every ~15 minutes on unmetered Wi-Fi.
 *
 * The job asks only for some network (NETWORK_TYPE_ANY): JobScheduler judges
 * its network constraint on the default network, which is the VPN when one
 * is up, and Android counts most VPNs as metered, so NETWORK_TYPE_UNMETERED
 * never started the job behind a VPN. "Unmetered Wi-Fi only" is checked on
 * the real Wi-Fi instead (Lan.unmeteredHome), here and in
 * animehub_start.sync_once.
 */
public class SyncJobService extends JobService {
    static final String TAG = "AnimeHub";
    static final int JOB_ID = 4101;
    static final long INTERVAL_MS = 15L * 60L * 1000L;
    static volatile Context ctx;
    private volatile boolean stopped;

    /** Schedule (on=true) or cancel (on=false) the periodic Wi-Fi sync job. */
    public static void schedule(boolean on) {
        Context c = ctx;
        if (c == null) return;
        JobScheduler js = c.getSystemService(JobScheduler.class);
        if (js == null) return;
        if (!on) {
            js.cancel(JOB_ID);
            return;
        }
        JobInfo old = js.getPendingJob(JOB_ID);
        // A job an older version scheduled with the old Wi-Fi-only constraint
        // is replaced; scheduling the same id again replaces it.
        if (old != null && networkType(old) == JobInfo.NETWORK_TYPE_ANY) return;
        ComponentName cn = new ComponentName(c, SyncJobService.class);
        try {
            JobInfo job = new JobInfo.Builder(JOB_ID, cn)
                    .setPeriodic(INTERVAL_MS)
                    .setRequiredNetworkType(JobInfo.NETWORK_TYPE_ANY)
                    .setPersisted(true)
                    .build();
            js.schedule(job);
        } catch (IllegalArgumentException e) {
            // Fallback if a device denies RECEIVE_BOOT_COMPLETED persistence.
            try {
                JobInfo job = new JobInfo.Builder(JOB_ID, cn)
                        .setPeriodic(INTERVAL_MS)
                        .setRequiredNetworkType(JobInfo.NETWORK_TYPE_ANY)
                        .build();
                js.schedule(job);
            } catch (Exception e2) {
                Log.w(TAG, "could not schedule background sync", e2);
            }
        } catch (Exception e) {
            Log.w(TAG, "could not schedule background sync", e);
        }
    }

    @SuppressWarnings("deprecation")
    static int networkType(JobInfo job) {
        return job.getNetworkType();
    }

    @Override public boolean onStartJob(JobParameters params) {
        stopped = false;
        Context app = getApplicationContext();
        ctx = app;
        NetCheck.ctx = app;
        TermuxBridge.ctx = app;
        Notifier.ctx = app;
        // Mobile data (or no Wi-Fi under the VPN): skip before Python starts.
        if (!Lan.unmeteredHome()) return false;
        new Thread(() -> {
            try {
                File code;
                synchronized (MainActivity.class) {
                    if (stopped) return;
                    code = MainActivity.unpack(app);
                    if (!Python.isStarted()) Python.start(new AndroidPlatform(app));
                }
                if (stopped) return;
                Python.getInstance().getModule("animehub_start")
                        .callAttr("sync_once", code.getPath(), app.getFilesDir().getPath());
            } catch (Exception e) {
                Log.w(TAG, "background sync failed", e);
            } finally {
                // Periodic jobs reschedule automatically; avoid backoff loops when the PC is off.
                jobFinished(params, false);
            }
        }, "sync-job").start();
        return true;
    }

    @Override public boolean onStopJob(JobParameters params) {
        stopped = true;
        return false;
    }
}
