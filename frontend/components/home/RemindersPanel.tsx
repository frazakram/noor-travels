"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import { Icon, type IconName } from "@/components/Icon";
import { useLang } from "@/components/LangProvider";
import { t } from "@/lib/i18n";
import { isNativeApp, nativeRemindersSupported } from "@/lib/native-bridge";
import { loadNotificationPrefs, saveNotificationPrefs, type NotificationPrefs } from "@/lib/notification-prefs";
import {
  applyReminders,
  ensureNotificationPermission,
  scheduleGratitudeReminder,
  scheduleHadithDaily,
  scheduleLearnReminder,
} from "@/lib/notification-schedule";
import { REMINDERS, reminderTime, titleKey, type ReminderDef, type ReminderGroup, type ReminderId } from "@/lib/reminders";
import type { PrayerId, SalahTimesResponse } from "@/lib/salah";

type TKey = Parameters<typeof t>[1];

const PRAYER_KEY: Record<PrayerId, TKey> = {
  fajr: "salahFajr",
  dhuhr: "salahDhuhr",
  asr: "salahAsr",
  maghrib: "salahMaghrib",
  isha: "salahIsha",
};

const ICON: Record<ReminderId, IconName> = {
  adhkarMorning: "sunrise",
  adhkarEvening: "sunset",
  kahf: "sun",
  jumuah: "mosque",
  suhoor: "moon",
  iftar: "sunset",
};

const GROUP_KEY: Record<ReminderGroup, TKey> = {
  daily: "remindersGroupDaily",
  friday: "remindersGroupFriday",
  ramadan: "remindersGroupRamadan",
};

/** Study reminders kept in their own prefs fields (times are edited in Settings). */
type StudyId = "hadith" | "learn" | "gratitude";

const pad = (n: number) => String(n).padStart(2, "0");

function Row({
  icon,
  label,
  detail,
  on,
  disabled,
  onToggle,
}: {
  icon: IconName;
  label: string;
  detail: string;
  on: boolean;
  disabled?: boolean;
  onToggle: () => void;
}) {
  return (
    <li className={`flex items-center gap-3 py-2 ${disabled ? "opacity-50" : ""}`}>
      <Icon name={icon} className="h-5 w-5 shrink-0 text-gold-300" />
      <span className="min-w-0 flex-1">
        <span className="block truncate text-sm font-medium text-white">{label}</span>
        <span className="block truncate text-[11px] tabular-nums text-white/60">{detail}</span>
      </span>
      <button
        type="button"
        role="switch"
        aria-checked={on}
        aria-label={label}
        disabled={disabled}
        onClick={onToggle}
        className={`relative h-6 w-11 shrink-0 rounded-full transition-colors duration-200 after:absolute after:-inset-2 after:content-[''] ${
          on ? "bg-gold-400" : "bg-white/20"
        }`}
      >
        <span
          className="absolute top-0.5 h-5 w-5 rounded-full bg-white shadow transition-all duration-200 ease-out"
          style={{ insetInlineStart: on ? "1.375rem" : "0.125rem" }}
        />
      </button>
    </li>
  );
}

/**
 * The alerts dropdown on the home prayer card: every reminder in one place, next to the adhan
 * bells. Toggling saves instantly (synced to the account with the other notification prefs)
 * and re-arms only what changed; the APK keeps the alarms itself (lib/reminders.ts).
 */
export function RemindersPanel({ times }: { times: SalahTimesResponse }) {
  const { lang } = useLang();
  const [open, setOpen] = useState(false);
  const [prefs, setPrefs] = useState<NotificationPrefs | null>(null);
  const [mode, setMode] = useState<"native" | "old-apk" | "web">("web");

  useEffect(() => {
    const load = () => setPrefs(loadNotificationPrefs());
    load();
    setMode(isNativeApp() ? (nativeRemindersSupported() ? "native" : "old-apk") : "web");
    window.addEventListener("noor:prefs-changed", load);
    return () => window.removeEventListener("noor:prefs-changed", load);
  }, []);

  const starts: Partial<Record<PrayerId, string>> = {};
  times.prayers.forEach((p) => {
    starts[p.id] = p.start;
  });
  const day = { starts, timezone: times.timezone, hijriMonth: times.hijri?.month?.number };

  if (!prefs) return null;

  const studyOn: Record<StudyId, boolean> = {
    hadith: prefs.hadithDaily,
    learn: prefs.learnQuranDaily,
    gratitude: prefs.gratitudeDaily,
  };
  const onCount = Object.values(prefs.reminders).filter(Boolean).length + Object.values(studyOn).filter(Boolean).length;

  async function save(next: NotificationPrefs, enabling: boolean) {
    if (enabling && mode === "web") await ensureNotificationPermission();
    saveNotificationPrefs(next);
    setPrefs(next);
  }

  async function toggleReminder(id: ReminderId) {
    const current = loadNotificationPrefs();
    const on = !current.reminders[id];
    const next = { ...current, reminders: { ...current.reminders, [id]: on } };
    await save(next, on);
    applyReminders(next, day, lang);
  }

  async function toggleStudy(id: StudyId) {
    const current = loadNotificationPrefs();
    const on = !studyOn[id];
    const next =
      id === "hadith"
        ? { ...current, hadithDaily: on }
        : id === "learn"
          ? { ...current, learnQuranDaily: on }
          : { ...current, gratitudeDaily: on };
    await save(next, on);
    if (id === "hadith") scheduleHadithDaily(on, next.hadithHour, next.hadithMinute);
    if (id === "learn") scheduleLearnReminder(on, next.learnHour, next.learnMinute);
    if (id === "gratitude") scheduleGratitudeReminder(on, next.gratitudeHour, next.gratitudeMinute);
    applyReminders(next, day, lang); // in the APK, learn and gratitude are native reminders
  }

  function when(def: ReminderDef): string {
    const time = reminderTime(def, starts) ?? "--:--";
    if (def.anchor === "clock") return time;
    const rule = t(lang, def.offset >= 0 ? "reminderAfter" : "reminderBefore")
      .replace("{min}", String(Math.abs(def.offset)))
      .replace("{prayer}", t(lang, PRAYER_KEY[def.anchor]));
    return `${time} · ${rule}`;
  }

  const blocked = mode === "old-apk";

  const groups: ReminderGroup[] = ["daily", "friday", "ramadan"];

  return (
    <div className="rounded-2xl bg-white/10 md:backdrop-blur-md">
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        aria-expanded={open}
        className="flex w-full items-center justify-between gap-2 p-3 text-left sm:p-4"
      >
        <span className="flex items-center gap-2 text-sm font-semibold text-white">
          <Icon name="bell" className="h-4 w-4 text-gold-300" />
          {t(lang, "remindersTitle")}
        </span>
        <span className="flex items-center gap-2 text-xs text-white/60">
          {onCount > 0 && (
            <span className="rounded-full bg-gold-400/90 px-2 py-0.5 font-semibold text-noor-950">
              {t(lang, "remindersCountOn").replace("{n}", String(onCount))}
            </span>
          )}
          <span aria-hidden>{open ? "▴" : "▾"}</span>
        </span>
      </button>

      {open && (
        <div className="animate-fade-in-up space-y-3 px-3 pb-3 sm:px-4 sm:pb-4">
          {mode !== "native" && (
            <p className="rounded-xl bg-white/10 px-3 py-2 text-xs text-white/75">
              {t(lang, blocked ? "remindersUpdateApp" : "remindersWebHint")}
            </p>
          )}
          {groups.map((group) => (
            <section key={group}>
              <h3 className="text-[11px] font-semibold uppercase tracking-wide text-white/50">{t(lang, GROUP_KEY[group])}</h3>
              <ul className="divide-y divide-white/10">
                {REMINDERS.filter((r) => r.group === group).map((def) => (
                  <Row
                    key={def.id}
                    icon={ICON[def.id]}
                    label={t(lang, titleKey(def.id) as TKey)}
                    detail={when(def)}
                    on={prefs.reminders[def.id]}
                    disabled={blocked}
                    onToggle={() => void toggleReminder(def.id)}
                  />
                ))}
                {group === "daily" && (
                  <>
                    <Row
                      icon="sun"
                      label={t(lang, "hadithNotification")}
                      detail={`${pad(prefs.hadithHour)}:${pad(prefs.hadithMinute)}`}
                      on={prefs.hadithDaily}
                      onToggle={() => void toggleStudy("hadith")}
                    />
                    <Row
                      icon="compass"
                      label={t(lang, "learnNotify")}
                      detail={`${pad(prefs.learnHour)}:${pad(prefs.learnMinute)}`}
                      on={prefs.learnQuranDaily}
                      disabled={blocked}
                      onToggle={() => void toggleStudy("learn")}
                    />
                    <Row
                      icon="flame"
                      label={t(lang, "gratitudeNotify")}
                      detail={`${pad(prefs.gratitudeHour)}:${pad(prefs.gratitudeMinute)}`}
                      on={prefs.gratitudeDaily}
                      disabled={blocked}
                      onToggle={() => void toggleStudy("gratitude")}
                    />
                  </>
                )}
              </ul>
              {group === "ramadan" && <p className="text-[11px] text-white/50">{t(lang, "remindersRamadanHint")}</p>}
            </section>
          ))}
          <Link href="/settings" className="inline-block text-xs font-medium text-gold-300 hover:underline">
            {t(lang, "remindersChangeTimes")}
          </Link>
        </div>
      )}
    </div>
  );
}
