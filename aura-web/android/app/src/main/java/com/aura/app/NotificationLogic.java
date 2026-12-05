package com.aura.app;

import java.text.SimpleDateFormat;
import java.util.ArrayList;
import java.util.Date;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

/**
 * What AURA keeps from notifications, what the user asked about them, and what it says back. Plain Java (unit tested).
 *
 * The user's rules (2026-11-29): processed on the phone only, never sent to AURA's server or any AI model; banking,
 * UPI, payment, OTP and password content is never kept or spoken; kept for 24 hours; spoken only when asked.
 */
final class NotificationLogic {

    static final long KEEP_MS = 24L * 60 * 60 * 1000;
    static final int MAX_ENTRIES = 400;

    /** One notification as AURA keeps it (only what is needed to answer). */
    static final class Entry {
        long time;
        String pkg;
        String app;      // "WhatsApp"
        String title;    // sender, group or subject
        String text;     // the message line
        String kind;     // message | call | email | other
        boolean heard;

        Entry(long time, String pkg, String app, String title, String text, String kind) {
            this.time = time;
            this.pkg = pkg;
            this.app = app;
            this.title = title;
            this.text = text;
            this.kind = kind;
        }
    }

    private NotificationLogic() { }

    // ------------------------------------------------------------------------------------------------ what to keep
    /** One-time codes and anything that reads like a bank / UPI / card message: the whole notification is dropped. */
    private static final Pattern SECRET = Pattern.compile(
            "(?i)\\b(otp|one[- ]time|verification code|security code|login code|auth(?:entication)? code|passcode|password|"
                    + "\\bpin\\b|cvv|debited|credited|a/c|acct|account no|upi|txn|transaction|neft|imps|rtgs|card ending|"
                    + "available bal|avl bal|balance is|statement)\\b"
                    + "|\\b\\d{4,8}\\b.{0,40}\\b(code|otp)\\b|\\b(code|otp)\\b.{0,40}\\b\\d{4,8}\\b");
    /** Silent, ongoing or system chatter, not something to tell the user. */
    private static final Pattern NOISE_CATEGORY = Pattern.compile(
            "^(progress|service|sys|transport|status|navigation|stopwatch|location_sharing|recommendation|workout)$");
    /** Messaging apps' own roll-ups ("3 new messages", "2 messages from 2 chats"): the messages themselves are kept. */
    private static final Pattern ROLLUP = Pattern.compile(
            "(?i)^\\s*\\d+\\s+(new\\s+)?messages?(\\s+from\\s+\\d+\\s+chats?)?\\s*$|checking for new messages|^\\s*whatsapp web is currently active");
    private static final Pattern DIALER = Pattern.compile("(?i)(dialer|\\.phone\\b|incallui|telecom|\\.contacts\\b|truecaller|eyecon)");
    private static final Pattern MISSED = Pattern.compile("(?i)\\bmissed (voice |video )?call|\\bmissed\\b.*\\bcalls?\\b");

    /**
     * Whether to keep a notification at all. Banking / payment / password apps (ScreenPolicy), AURA's own, ongoing
     * and group-summary notifications, system chatter, and anything with a code or payment details are not kept.
     */
    static boolean keep(String pkg, String ownPkg, String category, boolean ongoing, boolean groupSummary,
                        String title, String text) {
        if (pkg == null || pkg.equals(ownPkg) || ScreenPolicy.blocked(pkg) || ScreenPolicy.noise(pkg)) return false;
        if (ongoing || groupSummary) return false;
        if (category != null && NOISE_CATEGORY.matcher(category).matches()) return false;
        String t = title == null ? "" : title.trim();
        String x = text == null ? "" : text.trim();
        if (t.isEmpty() && x.isEmpty()) return false;
        if (ROLLUP.matcher(x).find() || ROLLUP.matcher(t).find()) return false;
        return !SECRET.matcher(t + " " + x).find();
    }

    static String kind(String pkg, String category, String title, String text) {
        String all = (title == null ? "" : title) + " " + (text == null ? "" : text);
        if ("missed_call".equals(category) || ("call".equals(category) && MISSED.matcher(all).find())
                || (DIALER.matcher(pkg == null ? "" : pkg).find() && MISSED.matcher(all).find())) return "call";
        if ("msg".equals(category)) return "message";
        if ("email".equals(category) || (pkg != null && pkg.matches("(?i).*(gmail|outlook|mail).*"))) return "email";
        if (pkg != null && pkg.matches("(?i).*(whatsapp|telegram|messaging|\\.mms|signal|instagram|messenger|sms).*")) return "message";
        return "other";
    }

    /** A missed-call notification's caller ("Missed call from Rahul" / title "Rahul" with text "Missed call"). */
    static String caller(Entry e) {
        for (String s : new String[]{e.text, e.title}) {
            if (s == null) continue;
            Matcher m = Pattern.compile("(?i)missed (?:voice |video )?calls? from (.+)$").matcher(s.trim());
            if (m.find()) return m.group(1).trim();
        }
        if (e.title != null && !MISSED.matcher(e.title).find()) return e.title.trim();
        return e.text == null || MISSED.matcher(e.text).find() ? "an unknown number" : e.text.trim();
    }

    /** Adds `e`, dropping exact repeats (apps re-post the same notification) and anything older than 24 hours. */
    static void add(List<Entry> list, Entry e) {
        prune(list, e.time);
        for (Entry o : list) {
            if (eq(o.pkg, e.pkg) && eq(o.title, e.title) && eq(o.text, e.text)) {
                o.time = Math.max(o.time, e.time);
                return;
            }
        }
        list.add(e);
        while (list.size() > MAX_ENTRIES) list.remove(0);
    }

    static void prune(List<Entry> list, long now) {
        list.removeIf(o -> now - o.time > KEEP_MS);
    }

    private static boolean eq(String a, String b) {
        return a == null ? b == null : a.equals(b);
    }

    // ------------------------------------------------------------------------------------------------ what was asked
    enum Ask { NONE, SUMMARY, ALL, CALLS, FROM, APP, CLEAR }

    static final class Query {
        final Ask ask;
        final String arg;   // a person ("Rahul") or an app ("whatsapp")

        Query(Ask ask, String arg) {
            this.ask = ask;
            this.arg = arg;
        }
    }

    private static final Pattern CLEAR_Q = Pattern.compile(
            "(?i)^(?:please )?(?:clear|delete|forget|erase)(?: all)?(?: my)? notifications?\\b");
    private static final Pattern CALLS_Q = Pattern.compile(
            "(?i)\\b(who (?:all )?(?:called|tried to call|rang)(?: me)?|any(?: missed)? calls?|missed calls?|did (?:anyone|somebody|someone) call|"
                    + "kisne (?:call|phone) kiya|kis ka call aaya|koi call aaya)\\b");
    private static final Pattern FROM_Q = Pattern.compile(
            "(?i)^(?:what did|what has|what's|whats) (.+?) (?:say|said|send|sent|message|messaged|text|texted)(?: me)?\\??$"
                    + "|^(?:any |read |show |read me |tell me )?(?:new )?(?:messages?|texts?|notifications?) from (.+?)\\??$"
                    + "|^read (.+?)'s messages?\\??$"
                    + "|^(.+?) (?:ne )?kya (?:bola|likha|bheja|kaha)\\??$");
    private static final Pattern APP_Q = Pattern.compile(
            "(?i)^(?:read|show|any|check|tell me|read me)(?: my| me)?(?: new| latest| unread)? "
                    + "(whatsapp|telegram|instagram|gmail|email|emails|mail|sms|text|swiggy|zomato|blinkit|amazon|flipkart|linkedin|youtube)"
                    + "(?: messages?| notifications?| mails?| updates?)?\\??$"
                    + "|^(?:any )?(?:new )?(emails?|mails?)\\??$");
    private static final Pattern ALL_Q = Pattern.compile(
            "(?i)\\b(all (?:my )?notifications|read (?:out )?all|everything again|all again)\\b");
    private static final Pattern SUMMARY_Q = Pattern.compile(
            "(?i)\\b(what did i miss|what have i missed|did i miss anything|what'?s new|any (?:new )?(?:notifications?|updates|messages)|"
                    + "read (?:out )?(?:my )?(?:notifications?|messages)|(?:check|show|tell me) (?:my )?(?:notifications?|messages)|"
                    + "my notifications|catch me up|brief me|kya miss (?:hua|kiya)|koi message aaya|notifications? (?:padho|sunao|batao)|"
                    + "messages? (?:padho|sunao|batao))\\b");

    static Query parse(String raw) {
        String t = raw == null ? "" : raw.trim().replaceAll("[.!]+$", "").replaceAll("^(?i)(hey aura|aura)[, ]+", "");
        if (t.isEmpty()) return new Query(Ask.NONE, null);
        if (CLEAR_Q.matcher(t).find()) return new Query(Ask.CLEAR, null);
        if (CALLS_Q.matcher(t).find()) return new Query(Ask.CALLS, null);
        Matcher a = APP_Q.matcher(t);
        if (a.find()) {
            String app = a.group(1) != null ? a.group(1) : a.group(2);
            return new Query(Ask.APP, app.toLowerCase(Locale.ROOT));
        }
        Matcher f = FROM_Q.matcher(t);
        if (f.find()) {
            for (int i = 1; i <= f.groupCount(); i++) {
                String who = f.group(i);
                if (who != null && !who.matches("(?i)(i|you|it|that|this|he|she|they|we|everyone|anyone|people|my notifications?)")) {
                    return new Query(Ask.FROM, who.replaceAll("(?i)^(my|the) ", "").trim());
                }
            }
        }
        if (ALL_Q.matcher(t).find()) return new Query(Ask.ALL, null);
        if (SUMMARY_Q.matcher(t).find()) return new Query(Ask.SUMMARY, null);
        return new Query(Ask.NONE, null);
    }

    // ------------------------------------------------------------------------------------------------ what to say
    private static String clock(long t) {
        return new SimpleDateFormat("h:mm a", Locale.ENGLISH).format(new Date(t));
    }

    private static String clip(String s, int n) {
        if (s == null) return "";
        s = s.replaceAll("\\s+", " ").trim();
        return s.length() <= n ? s : s.substring(0, n).replaceAll("\\s+\\S*$", "") + "…";
    }

    static String missedCalls(List<Entry> list) {
        Map<String, List<Long>> by = new LinkedHashMap<>();
        for (Entry e : list) if ("call".equals(e.kind)) by.computeIfAbsent(caller(e), k -> new ArrayList<>()).add(e.time);
        if (by.isEmpty()) return "No missed calls in the last 24 hours.";
        StringBuilder sb = new StringBuilder("Missed calls: ");
        int i = 0;
        for (Map.Entry<String, List<Long>> c : by.entrySet()) {
            if (i++ > 0) sb.append("; ");
            List<Long> ts = c.getValue();
            sb.append(c.getKey()).append(" at ").append(clock(ts.get(ts.size() - 1)));
            if (ts.size() > 1) sb.append(", ").append(ts.size()).append(" times");
            if (i >= 6) break;
        }
        return sb.append('.').toString();
    }

    /** "What did I miss": what hasn't been read out yet (or all of the last 24 hours), grouped by app and sender. */
    static String summary(List<Entry> list, boolean onlyUnheard) {
        List<Entry> pick = new ArrayList<>();
        for (Entry e : list) if (!onlyUnheard || !e.heard) pick.add(e);
        if (pick.isEmpty()) {
            return onlyUnheard ? "Nothing new since I last told you. Say \"read all my notifications\" to hear the last 24 hours again."
                    : "No notifications in the last 24 hours.";
        }
        StringBuilder sb = new StringBuilder();
        int calls = 0;
        for (Entry e : pick) if ("call".equals(e.kind)) calls++;
        sb.append("You have ").append(pick.size()).append(pick.size() == 1 ? " notification. " : " notifications. ");
        if (calls > 0) {
            List<Entry> cl = new ArrayList<>();
            for (Entry e : pick) if ("call".equals(e.kind)) cl.add(e);
            sb.append(missedCalls(cl)).append(' ');
        }
        // app -> sender -> messages, newest last; messaging apps first
        Map<String, Map<String, List<Entry>>> apps = new LinkedHashMap<>();
        for (String k : new String[]{"message", "email", "other"}) {
            for (Entry e : pick) {
                if (!k.equals(e.kind)) continue;
                apps.computeIfAbsent(e.app, a -> new LinkedHashMap<>())
                        .computeIfAbsent(e.title == null || e.title.isEmpty() ? e.app : e.title, s -> new ArrayList<>()).add(e);
            }
        }
        int appsSaid = 0;
        for (Map.Entry<String, Map<String, List<Entry>>> app : apps.entrySet()) {
            if (appsSaid++ >= 5) {
                sb.append("And ").append(apps.size() - 5).append(" more apps. ");
                break;
            }
            sb.append(app.getKey()).append(": ");
            int senders = 0;
            for (Map.Entry<String, List<Entry>> s : app.getValue().entrySet()) {
                if (senders++ >= 3) {
                    sb.append("and ").append(app.getValue().size() - 3).append(" more; ");
                    break;
                }
                List<Entry> msgs = s.getValue();
                Entry last = msgs.get(msgs.size() - 1);
                sb.append(s.getKey().equals(app.getKey()) ? "" : s.getKey() + ", ");
                if (msgs.size() > 1) sb.append(msgs.size()).append(" messages, latest ");
                sb.append('"').append(clip(last.text, 90)).append("\"; ");
            }
            sb.setLength(sb.length() - 2);
            sb.append(". ");
        }
        return sb.toString().trim();
    }

    static String from(List<Entry> list, String who) {
        String w = who.toLowerCase(Locale.ROOT).trim();
        List<Entry> hits = new ArrayList<>();
        for (Entry e : list) {
            if ("call".equals(e.kind)) continue;
            String t = e.title == null ? "" : e.title.toLowerCase(Locale.ROOT);
            if (t.contains(w) || w.contains(t) && !t.isEmpty()) hits.add(e);
        }
        if (hits.isEmpty()) return "No messages from " + who + " in the last 24 hours.";
        StringBuilder sb = new StringBuilder();
        int from = Math.max(0, hits.size() - 4);
        if (hits.size() > 4) sb.append(hits.size()).append(" messages from ").append(hits.get(0).title).append(". The latest: ");
        for (int i = from; i < hits.size(); i++) {
            Entry e = hits.get(i);
            sb.append(i == from && hits.size() <= 4 ? e.title + " on " + e.app + ": " : "")
                    .append('"').append(clip(e.text, 120)).append("\" at ").append(clock(e.time)).append(". ");
        }
        return sb.toString().trim();
    }

    static String app(List<Entry> list, String appWord) {
        String w = appWord.toLowerCase(Locale.ROOT);
        boolean mail = w.matches("emails?|mails?");
        boolean sms = w.matches("sms|text");
        List<Entry> hits = new ArrayList<>();
        for (Entry e : list) {
            String a = (e.app + " " + e.pkg).toLowerCase(Locale.ROOT);
            if (mail ? "email".equals(e.kind) : sms ? a.matches(".*(messaging|\\.mms|sms|messages).*") : a.contains(w)) hits.add(e);
        }
        String name = mail ? "emails" : sms ? "text messages" : (w.substring(0, 1).toUpperCase(Locale.ROOT) + w.substring(1) + " notifications");
        if (hits.isEmpty()) return "No " + name + " in the last 24 hours.";
        return summary(hits, false).replaceFirst("^You have \\d+ notifications?\\. ", "")
                .replaceFirst("^", hits.size() + " " + name + ". ");
    }
}
