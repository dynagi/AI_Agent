package com.aura.app;

import android.content.Context;
import android.util.Log;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.List;

/**
 * The notifications AURA has kept, on the phone only: a small file in the app's no-backup folder (Android's backup to
 * Google Drive never copies it), trimmed to the last 24 hours on every read and write. Nothing here is logged or sent
 * anywhere; only counts appear in the log.
 */
final class NotificationStore {

    private static final String TAG = "AuraNotify";
    private static final String FILE = "notifications.json";
    private static final Object lock = new Object();
    private static List<NotificationLogic.Entry> cache;

    private NotificationStore() { }

    private static File file(Context ctx) {
        return new File(ctx.getNoBackupFilesDir(), FILE);
    }

    private static List<NotificationLogic.Entry> load(Context ctx) {
        if (cache != null) return cache;
        List<NotificationLogic.Entry> list = new ArrayList<>();
        File f = file(ctx);
        if (f.exists()) {
            try (FileInputStream in = new FileInputStream(f)) {
                byte[] buf = new byte[(int) f.length()];
                int n = 0;
                while (n < buf.length) {
                    int r = in.read(buf, n, buf.length - n);
                    if (r < 0) break;
                    n += r;
                }
                JSONArray arr = new JSONArray(new String(buf, 0, n, StandardCharsets.UTF_8));
                for (int i = 0; i < arr.length(); i++) {
                    JSONObject o = arr.getJSONObject(i);
                    NotificationLogic.Entry e = new NotificationLogic.Entry(o.optLong("time"), o.optString("pkg"),
                            o.optString("app"), o.optString("title"), o.optString("text"), o.optString("kind", "other"));
                    e.heard = o.optBoolean("heard");
                    list.add(e);
                }
            } catch (Exception e) {
                Log.w(TAG, "store unreadable; starting empty");
            }
        }
        cache = list;
        return list;
    }

    private static void save(Context ctx, List<NotificationLogic.Entry> list) {
        try {
            JSONArray arr = new JSONArray();
            for (NotificationLogic.Entry e : list) {
                arr.put(new JSONObject().put("time", e.time).put("pkg", e.pkg).put("app", e.app).put("title", e.title)
                        .put("text", e.text).put("kind", e.kind).put("heard", e.heard));
            }
            File tmp = new File(ctx.getNoBackupFilesDir(), FILE + ".tmp");
            try (FileOutputStream out = new FileOutputStream(tmp)) {
                out.write(arr.toString().getBytes(StandardCharsets.UTF_8));
            }
            if (!tmp.renameTo(file(ctx))) Log.w(TAG, "store not saved");
        } catch (Exception e) {
            Log.w(TAG, "store not saved");
        }
    }

    static void add(Context ctx, NotificationLogic.Entry e) {
        synchronized (lock) {
            List<NotificationLogic.Entry> list = load(ctx);
            NotificationLogic.add(list, e);
            save(ctx, list);
        }
    }

    /** A copy of the last 24 hours, oldest first. */
    static List<NotificationLogic.Entry> recent(Context ctx) {
        synchronized (lock) {
            List<NotificationLogic.Entry> list = load(ctx);
            int before = list.size();
            NotificationLogic.prune(list, System.currentTimeMillis());
            if (list.size() != before) save(ctx, list);
            return new ArrayList<>(list);
        }
    }

    /** After a summary was read out: "what did I miss" next time covers only what came after. */
    static void markHeard(Context ctx) {
        synchronized (lock) {
            List<NotificationLogic.Entry> list = load(ctx);
            for (NotificationLogic.Entry e : list) e.heard = true;
            save(ctx, list);
        }
    }

    static void clear(Context ctx) {
        synchronized (lock) {
            cache = new ArrayList<>();
            //noinspection ResultOfMethodCallIgnored
            file(ctx).delete();
        }
    }
}
