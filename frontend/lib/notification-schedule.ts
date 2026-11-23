"use client";

import { t, type Lang } from "@/lib/i18n";
import {
  isNativeApp,
  nativeRemindersSupported,
  nativeScheduleHadithNotification,
  nativeSchedulePrayerAlarm,
  nativeSchedulePrayerAlarmTz,
  nativeSetReminders,
} from "@/lib/native-bridge";
import { loadNotificationPrefs, saveNotificationPrefs, type NotificationPrefs } from "@/lib/notification-prefs";
import { REMINDERS, appliesOn, nativeSpecs, reminderTime, titleKey } from "@/lib/reminders";
import { msUntilTime, type PrayerId } from "@/lib/salah";

const NATIVE_PRAYER: Record<PrayerId, string> = {
  fajr: "Fajr",
  dhuhr: "Dhuhr",
  asr: "Asr",
  maghrib: "Maghrib",
  isha: "Isha",
};

export async function ensureNotificationPermission(): Promise<boolean> {
  if (typeof window === "undefined" || !("Notification" in window)) return false;
  if (Notification.permission === "granted") return true;
  if (Notification.permission === "denied") return false;
  const result = await Notification.requestPermission();
  return result === "granted";
}

export function scheduleAdhan(prayer: PrayerId, startTime: string, enabled: boolean, timezone?: string): void {
  const [h, m] = startTime.split(":").map(Number);
  if (!Number.isFinite(h) || !Number.isFinite(m)) return;
  // Prayer times come in the selected city's timezone; only honor it when the pref is on.
  const tz = timezone && loadNotificationPrefs().useCityTimezone ? timezone : undefined;
  if (isNativeApp()) {
    if (!tz || !nativeSchedulePrayerAlarmTz(NATIVE_PRAYER[prayer], h, m, tz, enabled)) {
      nativeSchedulePrayerAlarm(NATIVE_PRAYER[prayer], h, m, enabled);
    }
    return;
  }
  // Web fallback: only works while tab is open (native APK recommended for real adhan)
  if (typeof window === "undefined") return;
  const key = `noor-adhan-timer-${prayer}`;
  const existing = (window as unknown as Record<string, number>)[key];
  if (existing) window.clearTimeout(existing);
  if (!enabled) return;

  let ms: number;
  if (tz) {
    ms = msUntilTime(startTime, tz);
  } else {
    const now = new Date();
    const target = new Date();
    target.setHours(h, m, 0, 0);
    if (target <= now) target.setDate(target.getDate() + 1);
    ms = target.getTime() - now.getTime();
  }
  if (ms > 2_147_000_000) return;

  (window as unknown as Record<string, number>)[key] = window.setTimeout(() => {
    if (Notification.permission === "granted") {
      new Notification(`${NATIVE_PRAYER[prayer]} — Adhan`, {
        body: "It is time for salah. Open Noor Safar for prayer times.",
        icon: "/logo-sm.png",
        tag: `adhan-${prayer}`,
      });
    }
    scheduleAdhan(prayer, startTime, loadNotificationPrefs().adhan[prayer], timezone);
  }, ms);
}

export function scheduleHadithDaily(enabled: boolean, hour: number, minute: number): void {
  if (isNativeApp()) {
    nativeScheduleHadithNotification(hour, minute, enabled);
    return;
  }
  const key = "noor-hadith-timer";
  if (typeof window !== "undefined") {
    const existing = (window as unknown as Record<string, number>)[key];
    if (existing) window.clearTimeout(existing);
  }
  if (!enabled || typeof window === "undefined") return;

  const target = new Date();
  target.setHours(hour, minute, 0, 0);
  if (target <= new Date()) target.setDate(target.getDate() + 1);
  const ms = target.getTime() - Date.now();
  if (ms > 2_147_000_000) return;

  (window as unknown as Record<string, number>)[key] = window.setTimeout(async () => {
    if (Notification.permission === "granted") {
      try {
        const topic =
          typeof localStorage !== "undefined"
            ? localStorage.getItem("noor-hotd-topic") || "all"
            : "all";
        const q = topic && topic !== "all" ? `?topic=${encodeURIComponent(topic)}` : "";
        const res = await fetch(`${process.env.NEXT_PUBLIC_API_URL || ""}/api/hadith/daily${q}`);
        const row = await res.json();
        const snippet = String(row.english || "").slice(0, 180);
        new Notification("Hadith of the day — Noor Safar", {
          body: snippet,
          icon: "/logo-sm.png",
          tag: "hadith-daily",
        });
      } catch {
        new Notification("Hadith of the day — Noor Safar", {
          body: "Open Noor Safar to read today's hadith.",
          icon: "/logo-sm.png",
        });
      }
    }
    const latest = loadNotificationPrefs();
    scheduleHadithDaily(latest.hadithDaily, latest.hadithHour, latest.hadithMinute);
  }, ms);
}

function scheduleNamedDaily(
  timerKey: string,
  enabled: boolean,
  hour: number,
  minute: number,
  title: string,
  body: string,
  tag: string,
  reschedule: () => void
): void {
  if (typeof window === "undefined") return;
  const existing = (window as unknown as Record<string, number>)[timerKey];
  if (existing) window.clearTimeout(existing);
  if (!enabled) return;

  const target = new Date();
  target.setHours(hour, minute, 0, 0);
  if (target <= new Date()) target.setDate(target.getDate() + 1);
  const ms = target.getTime() - Date.now();
  if (ms > 2_147_000_000) return;

  (window as unknown as Record<string, number>)[timerKey] = window.setTimeout(() => {
    if (Notification.permission === "granted") {
      new Notification(title, { body, icon: "/logo-sm.png", tag });
    }
    reschedule();
  }, ms);
}

export function scheduleLearnReminder(enabled: boolean, hour: number, minute: number): void {
  if (nativeRemindersSupported()) return; // armed natively with the other reminders
  scheduleNamedDaily(
    "noor-learn-timer",
    enabled,
    hour,
    minute,
    "Learn Quran — Noor Safar",
    "A short lesson keeps your streak alive.",
    "learn-quran-daily",
    () => {
      const p = loadNotificationPrefs();
      scheduleLearnReminder(p.learnQuranDaily, p.learnHour, p.learnMinute);
    }
  );
}

export function scheduleGratitudeReminder(enabled: boolean, hour: number, minute: number): void {
  if (nativeRemindersSupported()) return; // armed natively with the other reminders
  scheduleNamedDaily(
    "noor-gratitude-timer",
    enabled,
    hour,
    minute,
    "Gratitude journal — Noor Safar",
    "Write one blessing from today.",
    "gratitude-daily",
    () => {
      const p = loadNotificationPrefs();
      scheduleGratitudeReminder(p.gratitudeDaily, p.gratitudeHour, p.gratitudeMinute);
    }
  );
}

export function applyAllNotificationSchedules(
  prefs: NotificationPrefs,
  prayerStarts: Partial<Record<PrayerId, string>>,
  timezone?: string,
  hijriMonth?: number,
): void {
  (Object.keys(prefs.adhan) as PrayerId[]).forEach((id) => {
    const start = prayerStarts[id];
    if (start) scheduleAdhan(id, start, prefs.adhan[id], timezone);
  });
  scheduleHadithDaily(prefs.hadithDaily, prefs.hadithHour, prefs.hadithMinute);
  scheduleLearnReminder(prefs.learnQuranDaily, prefs.learnHour, prefs.learnMinute);
  scheduleGratitudeReminder(prefs.gratitudeDaily, prefs.gratitudeHour, prefs.gratitudeMinute);
  applyReminders(prefs, { starts: prayerStarts, timezone, hijriMonth });
}

function currentLang(): Lang {
  try {
    const saved = localStorage.getItem("noor-lang");
    return saved === "ur" || saved === "hi" ? saved : "en";
  } catch {
    return "en";
  }
}

type ReminderDay = { starts: Partial<Record<PrayerId, string>>; timezone?: string; hijriMonth?: number };

/**
 * Hands the reminders to the APK (1.10+), which arms real alarms from its own prayer times; on
 * the website, arms tab timers for the next occurrence (they only fire while a tab is open).
 * Older APKs can't schedule them: the panel says so instead.
 */
export function applyReminders(prefs: NotificationPrefs, day: ReminderDay, lang: Lang = currentLang()): void {
  if (typeof window === "undefined") return;
  if (isNativeApp()) {
    nativeSetReminders(
      nativeSpecs(
        prefs.reminders,
        {
          learn: prefs.learnQuranDaily,
          learnHour: prefs.learnHour,
          learnMinute: prefs.learnMinute,
          gratitude: prefs.gratitudeDaily,
          gratitudeHour: prefs.gratitudeHour,
          gratitudeMinute: prefs.gratitudeMinute,
        },
        (key) => t(lang, key as Parameters<typeof t>[1]),
      ),
    );
    return;
  }
  const timers = window as unknown as Record<string, number>;
  for (const def of REMINDERS) {
    const key = `noor-reminder-timer-${def.id}`;
    if (timers[key]) window.clearTimeout(timers[key]);
    delete timers[key];
    if (!prefs.reminders[def.id]) continue;
    const at = reminderTime(def, day.starts);
    if (!at) continue;
    const tz = day.timezone || Intl.DateTimeFormat().resolvedOptions().timeZone;
    const ms = msUntilTime(at, tz);
    const fireDay = new Intl.DateTimeFormat("en-US", { timeZone: tz, weekday: "short" }).format(new Date(Date.now() + ms));
    const weekday = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"].indexOf(fireDay);
    if (!appliesOn(def.days, weekday, day.hijriMonth)) continue;
    timers[key] = window.setTimeout(() => {
      delete timers[key];
      if ("Notification" in window && Notification.permission === "granted" && loadNotificationPrefs().reminders[def.id]) {
        new Notification(t(lang, titleKey(def.id) as Parameters<typeof t>[1]), {
          body: t(lang, `${titleKey(def.id)}Body` as Parameters<typeof t>[1]),
          icon: "/logo-sm.png",
          tag: `reminder-${def.id}`,
        });
      }
    }, ms);
  }
}

export function updateNotificationPrefs(
  patch: Partial<NotificationPrefs>,
  prayerStarts?: Partial<Record<PrayerId, string>>,
  timezone?: string,
): NotificationPrefs {
  const next = { ...loadNotificationPrefs(), ...patch };
  if (patch.adhan) next.adhan = { ...loadNotificationPrefs().adhan, ...patch.adhan };
  saveNotificationPrefs(next);
  if (prayerStarts) applyAllNotificationSchedules(next, prayerStarts, timezone);
  return next;
}
