/**
 * Reminders beyond adhan: morning/evening adhkar, Surah Al-Kahf and Jumu'ah on Fridays,
 * suhoor/iftar in Ramadan, plus the study and gratitude reminders. Pure definitions and maths;
 * scheduling lives in lib/notification-schedule.ts, the UI in components/home/RemindersPanel.
 *
 * In the APK (1.10+) the whole list goes to the native side (bridge setReminders, Reminders.kt),
 * which arms real alarms from the prayer times it fetches itself, so reminders arrive with the
 * app closed. The web can only notify while a tab is open.
 */
// Relative with extension so the module also loads under node --test.
import type { PrayerId } from "./salah.ts";

export type ReminderId = "adhkarMorning" | "adhkarEvening" | "kahf" | "jumuah" | "suhoor" | "iftar";
export type ReminderDays = "all" | "fri" | "ramadan";
export type ReminderGroup = "daily" | "friday" | "ramadan";

export type ReminderDef = {
  id: ReminderId;
  group: ReminderGroup;
  days: ReminderDays;
  path: string;
} & ({ anchor: PrayerId; offset: number } | { anchor: "clock"; hour: number; minute: number });

/** Offsets are part of the message ("Fajr is in 45 minutes"): change both together. */
export const REMINDERS: ReminderDef[] = [
  { id: "adhkarMorning", group: "daily", anchor: "fajr", offset: 30, days: "all", path: "/adhkar?c=morning" },
  { id: "adhkarEvening", group: "daily", anchor: "asr", offset: 30, days: "all", path: "/adhkar?c=evening" },
  { id: "kahf", group: "friday", anchor: "clock", hour: 9, minute: 0, days: "fri", path: "/quran/18" },
  { id: "jumuah", group: "friday", anchor: "dhuhr", offset: -45, days: "fri", path: "/ibadah/jumuah" },
  { id: "suhoor", group: "ramadan", anchor: "fajr", offset: -45, days: "ramadan", path: "/" },
  { id: "iftar", group: "ramadan", anchor: "maghrib", offset: -10, days: "ramadan", path: "/" },
];

export const DEFAULT_REMINDERS: Record<ReminderId, boolean> = {
  adhkarMorning: false,
  adhkarEvening: false,
  kahf: false,
  jumuah: false,
  suhoor: false,
  iftar: false,
};

/** What the native scheduler takes (Reminders.Spec in the APK). */
export type NativeReminderSpec = {
  id: string;
  anchor: "clock" | PrayerId;
  offset: number;
  hour: number;
  minute: number;
  days: ReminderDays;
  title: string;
  body: string;
  path: string;
};

type Texts = (key: string) => string;

/** Every enabled reminder as native specs, with text in the user's language. Learn Quran and
 *  gratitude ride along as clock reminders: before 1.10 they were web timers, which never
 *  fired in the APK unless the app was open. */
export function nativeSpecs(
  enabled: Record<ReminderId, boolean>,
  study: { learn: boolean; learnHour: number; learnMinute: number; gratitude: boolean; gratitudeHour: number; gratitudeMinute: number },
  text: Texts,
): NativeReminderSpec[] {
  const out: NativeReminderSpec[] = REMINDERS.filter((r) => enabled[r.id]).map((r) => ({
    id: r.id,
    anchor: r.anchor,
    offset: r.anchor === "clock" ? 0 : r.offset,
    hour: r.anchor === "clock" ? r.hour : 0,
    minute: r.anchor === "clock" ? r.minute : 0,
    days: r.days,
    title: text(titleKey(r.id)),
    body: text(`${titleKey(r.id)}Body`),
    path: r.path,
  }));
  if (study.learn) {
    out.push({ id: "learn", anchor: "clock", offset: 0, hour: study.learnHour, minute: study.learnMinute, days: "all", title: text("learnNotify"), body: text("reminderLearnBody"), path: "/learn-quran" });
  }
  if (study.gratitude) {
    out.push({ id: "gratitude", anchor: "clock", offset: 0, hour: study.gratitudeHour, minute: study.gratitudeMinute, days: "all", title: text("gratitudeNotify"), body: text("reminderGratitudeBody"), path: "/settings" });
  }
  return out;
}

export function titleKey(id: ReminderId): string {
  return `reminder${id[0].toUpperCase()}${id.slice(1)}`;
}

/** "HH:MM" plus minutes, wrapping round midnight. */
export function shiftTime(hhmm: string, minutes: number): string | null {
  const m = /^(\d{1,2}):(\d{2})/.exec(hhmm.trim());
  if (!m) return null;
  const total = (((Number(m[1]) * 60 + Number(m[2]) + minutes) % 1440) + 1440) % 1440;
  return `${String(Math.floor(total / 60)).padStart(2, "0")}:${String(total % 60).padStart(2, "0")}`;
}

/** The clock time a reminder fires on its day, given that day's prayer starts. */
export function reminderTime(def: ReminderDef, starts: Partial<Record<PrayerId, string>>): string | null {
  if (def.anchor === "clock") return `${String(def.hour).padStart(2, "0")}:${String(def.minute).padStart(2, "0")}`;
  const start = starts[def.anchor];
  return start ? shiftTime(start, def.offset) : null;
}

/** Whether a reminder applies on a day (weekday 0 = Sunday … 5 = Friday; Hijri month 1-12). */
export function appliesOn(days: ReminderDays, weekday: number, hijriMonth: number | undefined): boolean {
  if (days === "fri") return weekday === 5;
  if (days === "ramadan") return hijriMonth === 9;
  return true;
}
