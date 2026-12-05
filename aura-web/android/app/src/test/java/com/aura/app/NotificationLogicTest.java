package com.aura.app;

import static org.junit.Assert.*;

import java.util.ArrayList;
import java.util.List;

import org.junit.Test;

public class NotificationLogicTest {

    private static final String OWN = "com.aura.app";
    private static final String WA = "com.whatsapp";

    private static boolean keep(String pkg, String cat, String title, String text) {
        return NotificationLogic.keep(pkg, OWN, cat, false, false, title, text);
    }

    @Test public void keepsOrdinaryMessages() {
        assertTrue(keep(WA, "msg", "Rahul", "See you at 6"));
        assertTrue(keep("com.google.android.gm", "email", "Amazon", "Your parcel is on the way"));
    }

    @Test public void neverKeepsCodesPaymentsOrBankingApps() {
        assertFalse(keep("com.google.android.apps.messaging", "msg", "VM-HDFCBK", "Your OTP is 482913. Do not share"));
        assertFalse(keep("com.google.android.apps.messaging", "msg", "AD-SBIINB", "Rs 500 debited from A/c XX1234"));
        assertFalse(keep("com.google.android.apps.messaging", "msg", "Swiggy", "Use code 4821 to log in"));
        assertFalse(keep("com.google.android.apps.nbu.paisa.user", "msg", "Google Pay", "You received money"));
        assertFalse(keep("com.phonepe.app", null, "PhonePe", "Payment successful"));
        assertFalse(keep("com.x8bit.bitwarden", null, "Bitwarden", "New login"));
    }

    @Test public void skipsOwnOngoingSummariesAndRollups() {
        assertFalse(keep(OWN, "msg", "AURA", "listening"));
        assertFalse(NotificationLogic.keep(WA, OWN, "msg", true, false, "Rahul", "hi"));
        assertFalse(NotificationLogic.keep(WA, OWN, "msg", false, true, "Rahul", "hi"));
        assertFalse(keep(WA, "msg", "WhatsApp", "5 new messages"));
        assertFalse(keep("com.android.systemui", "sys", "USB debugging connected", ""));
        assertFalse(keep("com.spotify.music", "transport", "Kesariya", "Arijit Singh"));
    }

    @Test public void recognisesMissedCalls() {
        assertEquals("call", NotificationLogic.kind("com.google.android.dialer", "missed_call", "Missed call", "Rahul"));
        assertEquals("call", NotificationLogic.kind("com.android.dialer", "call", "Rahul", "Missed call"));
        assertEquals("message", NotificationLogic.kind(WA, null, "Rahul", "hi"));
        NotificationLogic.Entry e = new NotificationLogic.Entry(0, "x", "Phone", "Missed call", "Mom", "call");
        assertEquals("Mom", NotificationLogic.caller(e));
        e = new NotificationLogic.Entry(0, "x", "Phone", "Missed call from Rahul", "", "call");
        assertEquals("Rahul", NotificationLogic.caller(e));
    }

    @Test public void parsesWhatWasAsked() {
        assertEquals(NotificationLogic.Ask.SUMMARY, NotificationLogic.parse("what did I miss?").ask);
        assertEquals(NotificationLogic.Ask.SUMMARY, NotificationLogic.parse("hey aura any new notifications").ask);
        assertEquals(NotificationLogic.Ask.SUMMARY, NotificationLogic.parse("kya miss hua").ask);
        assertEquals(NotificationLogic.Ask.CALLS, NotificationLogic.parse("who called me").ask);
        assertEquals(NotificationLogic.Ask.CALLS, NotificationLogic.parse("kisne call kiya").ask);
        NotificationLogic.Query q = NotificationLogic.parse("what did Rahul say");
        assertEquals(NotificationLogic.Ask.FROM, q.ask);
        assertEquals("Rahul", q.arg);
        q = NotificationLogic.parse("any messages from mom");
        assertEquals(NotificationLogic.Ask.FROM, q.ask);
        assertEquals("mom", q.arg);
        q = NotificationLogic.parse("read my whatsapp messages");
        assertEquals(NotificationLogic.Ask.APP, q.ask);
        assertEquals("whatsapp", q.arg);
        assertEquals(NotificationLogic.Ask.APP, NotificationLogic.parse("any new emails").ask);
        assertEquals(NotificationLogic.Ask.ALL, NotificationLogic.parse("read all my notifications").ask);
        assertEquals(NotificationLogic.Ask.CLEAR, NotificationLogic.parse("clear my notifications").ask);
        // not ours
        assertEquals(NotificationLogic.Ask.NONE, NotificationLogic.parse("play kesariya on youtube").ask);
        assertEquals(NotificationLogic.Ask.NONE, NotificationLogic.parse("send a message to Rahul").ask);
        assertEquals(NotificationLogic.Ask.NONE, NotificationLogic.parse("call Rahul").ask);
        assertEquals(NotificationLogic.Ask.NONE, NotificationLogic.parse("what did you say").ask);
    }

    private static List<NotificationLogic.Entry> sample(long now) {
        List<NotificationLogic.Entry> l = new ArrayList<>();
        NotificationLogic.add(l, new NotificationLogic.Entry(now - 3_600_000, WA, "WhatsApp", "Rahul", "Are we meeting today?", "message"));
        NotificationLogic.add(l, new NotificationLogic.Entry(now - 1_800_000, WA, "WhatsApp", "Rahul", "See you at 6", "message"));
        NotificationLogic.add(l, new NotificationLogic.Entry(now - 1_700_000, WA, "WhatsApp", "Rahul", "See you at 6", "message"));
        NotificationLogic.add(l, new NotificationLogic.Entry(now - 900_000, "com.google.android.dialer", "Phone", "Missed call", "Mom", "call"));
        NotificationLogic.add(l, new NotificationLogic.Entry(now - 600_000, "com.google.android.gm", "Gmail", "Amazon", "Your parcel is out for delivery", "email"));
        l.add(new NotificationLogic.Entry(now - 25 * 3_600_000L, WA, "WhatsApp", "Old", "yesterday", "message"));
        return l;
    }

    @Test public void dropsRepostsAndAnythingOlderThanADay() {
        long now = 1_800_000_000_000L;
        List<NotificationLogic.Entry> l = sample(now);
        NotificationLogic.prune(l, now);
        assertEquals(4, l.size());
    }

    @Test public void summaryGroupsByAppAndSenderAndCallsFirst() {
        long now = 1_800_000_000_000L;
        List<NotificationLogic.Entry> l = sample(now);
        NotificationLogic.prune(l, now);
        String s = NotificationLogic.summary(l, true);
        assertTrue(s, s.startsWith("You have 4 notifications."));
        assertTrue(s, s.contains("Missed calls: Mom at"));
        assertTrue(s, s.contains("WhatsApp: Rahul, 2 messages, latest \"See you at 6\""));
        assertTrue(s, s.contains("Gmail: Amazon, \"Your parcel is out for delivery\""));
        assertTrue(s, s.indexOf("Missed calls") < s.indexOf("WhatsApp"));
        for (NotificationLogic.Entry e : l) e.heard = true;
        assertTrue(NotificationLogic.summary(l, true).startsWith("Nothing new"));
        assertTrue(NotificationLogic.summary(l, false).startsWith("You have 4"));
    }

    @Test public void fromAppAndCalls() {
        long now = 1_800_000_000_000L;
        List<NotificationLogic.Entry> l = sample(now);
        NotificationLogic.prune(l, now);
        String r = NotificationLogic.from(l, "rahul");
        assertTrue(r, r.contains("\"Are we meeting today?\"") && r.contains("\"See you at 6\""));
        assertTrue(NotificationLogic.from(l, "Priya").startsWith("No messages from Priya"));
        String wa = NotificationLogic.app(l, "whatsapp");
        assertTrue(wa, wa.startsWith("2 Whatsapp notifications."));
        String mail = NotificationLogic.app(l, "emails");
        assertTrue(mail, mail.startsWith("1 emails."));
        assertTrue(NotificationLogic.missedCalls(l).startsWith("Missed calls: Mom at"));
        assertEquals("No missed calls in the last 24 hours.", NotificationLogic.missedCalls(new ArrayList<>()));
    }
}
