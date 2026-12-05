package com.aura.app;

import android.app.Notification;
import android.content.ComponentName;
import android.content.Context;
import android.content.pm.ApplicationInfo;
import android.content.pm.PackageManager;
import android.media.session.MediaController;
import android.media.session.MediaSessionManager;
import android.os.Bundle;
import android.service.notification.NotificationListenerService;
import android.service.notification.StatusBarNotification;
import android.util.Log;

import java.util.List;

/**
 * AURA's notification access (Settings > Notifications > Notification access), used for two things:
 *
 *  1. Media control: Android lists other apps' media sessions (what is playing, pause / next) only to an app whose
 *     notification listener is on.
 *  2. "What did I miss?" (the user's choice, 2026-11-29): notifications are kept ON THE PHONE ONLY for 24 hours so AURA
 *     can read them out when asked. Never sent to AURA's server or any AI model, never logged. Banking, UPI, payment,
 *     password and OTP content is never kept (NotificationLogic.keep). AURA never speaks on its own about them.
 */
public class AuraMediaListener extends NotificationListenerService {

    private static final String TAG = "AuraNotify";

    /** The phone's media sessions, most recently active first, or null when the user hasn't granted the access. */
    static List<MediaController> sessions(Context ctx) {
        try {
            MediaSessionManager manager = (MediaSessionManager) ctx.getSystemService(Context.MEDIA_SESSION_SERVICE);
            return manager.getActiveSessions(new ComponentName(ctx, AuraMediaListener.class));
        } catch (SecurityException e) {
            return null;
        }
    }

    /** Whether the user has turned on AURA's notification access. */
    static boolean enabled(Context ctx) {
        String on = android.provider.Settings.Secure.getString(ctx.getContentResolver(), "enabled_notification_listeners");
        return on != null && on.contains(ctx.getPackageName());
    }

    @Override
    public void onListenerConnected() {
        // what is already in the shade when access is turned on (or the service restarts)
        try {
            StatusBarNotification[] now = getActiveNotifications();
            if (now != null) for (StatusBarNotification sbn : now) keep(sbn);
        } catch (Exception e) {
            Log.w(TAG, "couldn't read current notifications");
        }
    }

    @Override
    public void onNotificationPosted(StatusBarNotification sbn) {
        try {
            keep(sbn);
        } catch (Exception e) {
            Log.w(TAG, "notification skipped");   // never the content
        }
    }

    private void keep(StatusBarNotification sbn) {
        if (sbn == null) return;
        Notification n = sbn.getNotification();
        if (n == null) return;
        Bundle x = n.extras;
        String pkg = sbn.getPackageName();
        String title = str(x.getCharSequence(Notification.EXTRA_TITLE));
        CharSequence big = x.getCharSequence(Notification.EXTRA_BIG_TEXT);
        String text = str(big != null ? big : x.getCharSequence(Notification.EXTRA_TEXT));
        boolean ongoing = (n.flags & Notification.FLAG_ONGOING_EVENT) != 0 || (n.flags & Notification.FLAG_FOREGROUND_SERVICE) != 0;
        boolean summary = (n.flags & Notification.FLAG_GROUP_SUMMARY) != 0;
        if (!NotificationLogic.keep(pkg, getPackageName(), n.category, ongoing, summary, title, text)) return;
        String kind = NotificationLogic.kind(pkg, n.category, title, text);
        NotificationStore.add(this, new NotificationLogic.Entry(sbn.getPostTime(), pkg, label(pkg), title, text, kind));
    }

    private String label(String pkg) {
        try {
            PackageManager pm = getPackageManager();
            ApplicationInfo ai = pm.getApplicationInfo(pkg, 0);
            return String.valueOf(pm.getApplicationLabel(ai));
        } catch (Exception e) {
            return pkg;
        }
    }

    private static String str(CharSequence c) {
        return c == null ? "" : c.toString().trim();
    }
}
