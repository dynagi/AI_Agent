package com.aura.app;

import android.content.Context;
import android.util.Log;

import java.util.List;

/**
 * "What did I miss?", "who called me?", "what did Rahul say?", "read my WhatsApp messages", "clear my notifications".
 * Answered on the phone from NotificationStore; nothing is sent to AURA's server. Replies are private (never logged).
 */
final class NotificationCommands {

    private static final String TAG = "AuraNotify";

    static final String NEED_ACCESS = "To read your notifications I need notification access. Open Settings, then "
            + "Notifications, then Device and app notifications, and turn on AURA. They stay on your phone.";

    private NotificationCommands() { }

    /** Whether `text` asks about notifications (plain check, nothing is read). */
    static boolean isCommand(String text) {
        return NotificationLogic.parse(text).ask != NotificationLogic.Ask.NONE;
    }

    /** The spoken answer, or null when `text` isn't about notifications. */
    static String answer(Context ctx, String text) {
        NotificationLogic.Query q = NotificationLogic.parse(text);
        if (q.ask == NotificationLogic.Ask.NONE) return null;
        if (q.ask == NotificationLogic.Ask.CLEAR) {
            NotificationStore.clear(ctx);
            Log.i(TAG, "cleared");
            return "Done. I've deleted the notifications I was keeping.";
        }
        if (!AuraMediaListener.enabled(ctx)) return NEED_ACCESS;
        List<NotificationLogic.Entry> all = NotificationStore.recent(ctx);
        Log.i(TAG, "answer " + q.ask + " over " + all.size() + " kept");   // counts only
        switch (q.ask) {
            case CALLS: return NotificationLogic.missedCalls(all);
            case FROM: return NotificationLogic.from(all, q.arg);
            case APP: return NotificationLogic.app(all, q.arg);
            case ALL: return NotificationLogic.summary(all, false);
            default: {
                String say = NotificationLogic.summary(all, true);
                NotificationStore.markHeard(ctx);
                return say;
            }
        }
    }
}
