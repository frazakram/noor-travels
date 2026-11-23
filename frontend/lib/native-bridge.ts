"use client";

import type { NativePlaybackSession } from "@/lib/playback-session";

export type NativeQueueItem = {
  url: string;
  title: string;
  ayahIndex: number;
  kind: "arabic" | "translation" | "tafsir";
};

type NoorAndroidBridge = {
  setQuranPlaying?: (playing: boolean) => void;
  /** 1.9+ returns false when Android refused to start playback (app in background); older APKs return undefined. */
  playQuranQueue?: (playlistJson: string) => boolean | void;
  stopQuranPlayback?: () => void;
  schedulePrayerAlarm?: (prayerName: string, hour: number, minute: number, enabled: boolean) => void;
  schedulePrayerAlarmTz?: (
    prayerName: string,
    hour: number,
    minute: number,
    timeZoneId: string,
    enabled: boolean,
  ) => void;
  scheduleHadithNotification?: (hour: number, minute: number, enabled: boolean) => void;
  share?: (title: string, text: string) => void;
  /** 1.8+: share a card rendered by the web app (lib/share-card), so its design ships without
   * an APK release. Older APKs fall back to share(), which draws their built-in native card. */
  shareImage?: (title: string, caption: string, base64Jpeg: string) => void;
  /** Added for khutba PDF export; absent on APKs built before that shipped. */
  savePdf?: (filename: string, base64: string) => boolean;
  /** "1.2 (3)" — versionName and versionCode of the installed APK. */
  appVersion?: () => string;
  /** 1.7+: lets the APK refresh adhan times itself when the app isn't opened. */
  setPrayerLocation?: (json: string) => void;
  /** 1.9+: JSON of the native playback session (lib/playback-session.ts), or "null". */
  getQuranPlaybackSession?: () => string;
  /** 1.10+: the reminders list (JSON array, lib/reminders.ts NativeReminderSpec); the APK arms
   *  real alarms for them. An unchanged list is a no-op. */
  setReminders?: (json: string) => void;
  /** 1.10+: JSON array of crash reports saved since the last call (deleted once taken). */
  takeCrashReports?: () => string;
  /** 1.9+: pause/resume the native queue in place; false when no queue is loaded. */
  setQuranQueuePlaying?: (play: boolean) => boolean;
  /** 1.8+: offline surah audio. The native queue plays the saved copy of any URL it has. */
  downloadQuranAudio?: (key: string, urlsJson: string) => void;
  cancelQuranAudioDownload?: (key: string) => void;
  deleteQuranAudio?: (key: string) => void;
  /** JSON {key: {state, done, total, bytes, error}} — see lib/offline-audio.ts. */
  quranAudioStatus?: () => string;
};

function bridge(): NoorAndroidBridge | null {
  if (typeof window === "undefined") return null;
  const b = (window as unknown as { NoorAndroid?: NoorAndroidBridge }).NoorAndroid;
  return b ?? null;
}

export function isNativeApp(): boolean {
  if (typeof window === "undefined") return false;
  // window.isNativeApp is injected on page finish; the NoorAndroid bridge object
  // exists from document start, so check both to avoid a pre-injection race.
  return !!(window as unknown as { isNativeApp?: boolean }).isNativeApp || bridge() !== null;
}

export function nativeSetQuranPlaying(playing: boolean): void {
  try {
    bridge()?.setQuranPlaying?.(playing);
  } catch {
    /* bridge not ready */
  }
}

export function nativePlayQuranQueue(
  surahName: string,
  items: NativeQueueItem[],
  /** Identifies the session so a reloaded reader can re-attach (ignored by APKs before 1.9). */
  meta?: { surah: number; sessionId: string },
): boolean {
  try {
    const b = bridge();
    if (!b?.playQuranQueue || !items.length) return false;
    // false = the native player could not start; the caller falls back to web playback.
    return b.playQuranQueue(JSON.stringify({ surahName, items, ...meta })) !== false;
  } catch {
    return false;
  }
}

export function nativeStopQuranPlayback(): void {
  try {
    bridge()?.stopQuranPlayback?.();
  } catch {
    /* ignore */
  }
}

export function nativeUpdateQuranNotification(title: string, artist: string): void {
  try {
    const b = bridge() as NoorAndroidBridge & { updateQuranNotification?: (t: string, a: string) => void };
    b?.updateQuranNotification?.(title, artist);
  } catch {
    /* ignore */
  }
}

export function nativeSchedulePrayerAlarm(
  prayerName: string,
  hour: number,
  minute: number,
  enabled: boolean,
): void {
  try {
    bridge()?.schedulePrayerAlarm?.(prayerName, hour, minute, enabled);
  } catch {
    /* ignore */
  }
}

/** Returns false when the installed APK does not expose the timezone-aware method. */
export function nativeSchedulePrayerAlarmTz(
  prayerName: string,
  hour: number,
  minute: number,
  timeZoneId: string,
  enabled: boolean,
): boolean {
  try {
    const b = bridge();
    if (!b?.schedulePrayerAlarmTz) return false;
    b.schedulePrayerAlarmTz(prayerName, hour, minute, timeZoneId, enabled);
    return true;
  } catch {
    return false;
  }
}

export type NativePrayerLocation = {
  lat: number;
  lng: number;
  method: number;
  school: number;
  latitudeAdjustment: number;
  offsets: Record<string, number>;
  timezone: string;
};

export function nativeSetPrayerLocation(location: NativePrayerLocation): void {
  try {
    bridge()?.setPrayerLocation?.(JSON.stringify(location));
  } catch {
    /* older APKs lack the method; alarms then rely on the page re-scheduling them */
  }
}

/** True when the APK schedules reminders itself (1.10+). */
export function nativeRemindersSupported(): boolean {
  return typeof bridge()?.setReminders === "function";
}

export function nativeSetReminders(specs: unknown[]): boolean {
  const b = bridge();
  if (typeof b?.setReminders !== "function") return false;
  try {
    b.setReminders(JSON.stringify(specs));
    return true;
  } catch {
    return false;
  }
}

export function nativeScheduleHadithNotification(hour: number, minute: number, enabled: boolean): void {
  try {
    bridge()?.scheduleHadithNotification?.(hour, minute, enabled);
  } catch {
    /* ignore */
  }
}

/** Installed APK version, or "" on the web and on APKs predating the method. */
export function nativeAppVersion(): string {
  try {
    return bridge()?.appVersion?.() || "";
  } catch {
    return "";
  }
}

/** Hand PDF bytes to Android to write and open. False on older APKs and on the
 *  web, so callers fall back to a normal blob download. */
export function nativeSavePdf(filename: string, base64: string): boolean {
  try {
    const b = bridge();
    if (!b?.savePdf) return false;
    return b.savePdf(filename, base64) !== false;
  } catch {
    return false;
  }
}

/** True when the APK can share a web-rendered card image (1.8+). */
export function nativeCanShareImage(): boolean {
  try {
    return typeof bridge()?.shareImage === "function";
  } catch {
    return false;
  }
}

export function nativeShareImage(title: string, caption: string, base64Jpeg: string): boolean {
  try {
    const b = bridge();
    if (!b?.shareImage) return false;
    b.shareImage(title, caption, base64Jpeg);
    return true;
  } catch {
    return false;
  }
}

/** Native Android share sheet (image card via FileProvider + Instagram Stories intent,
 * unlike the WebView's missing Web Share API). Returns false when the bridge isn't available. */
export function nativeShare(title: string, text: string): boolean {
  try {
    const b = bridge();
    if (!b?.share) return false;
    b.share(title, text);
    return true;
  } catch {
    return false;
  }
}

/** True only on APKs that can save surah audio (1.8+); older ones lack the methods. */
export function nativeSupportsOfflineAudio(): boolean {
  const b = bridge();
  return !!(b?.downloadQuranAudio && b.quranAudioStatus);
}

export function nativeDownloadQuranAudio(key: string, urls: string[]): boolean {
  try {
    const b = bridge();
    if (!b?.downloadQuranAudio) return false;
    b.downloadQuranAudio(key, JSON.stringify(urls));
    return true;
  } catch {
    return false;
  }
}

export function nativeCancelQuranAudio(key: string): void {
  try {
    bridge()?.cancelQuranAudioDownload?.(key);
  } catch {
    /* ignore */
  }
}

export function nativeDeleteQuranAudio(key: string): void {
  try {
    bridge()?.deleteQuranAudio?.(key);
  } catch {
    /* ignore */
  }
}

export function nativeQuranAudioStatus(): Record<
  string,
  { state: "saved" | "downloading" | "failed"; done: number; total: number; bytes: number; error?: string | null }
> | null {
  try {
    const raw = bridge()?.quranAudioStatus?.();
    return raw ? JSON.parse(raw) : null;
  } catch {
    return null;
  }
}

/** Pause or resume the loaded native queue. False on older APKs or when nothing is loaded. */
export function nativeSetQueuePlaying(play: boolean): boolean {
  try {
    return bridge()?.setQuranQueuePlaying?.(play) === true;
  } catch {
    return false;
  }
}

/** APK 1.9+ exposes the playback session (older APKs must keep the push-only behaviour). */
export function nativeSupportsPlaybackSession(): boolean {
  return typeof bridge()?.getQuranPlaybackSession === "function";
}

/** The native playback session, or null on APKs before 1.9 / when nothing has played. */
export function nativeGetPlaybackSession(): NativePlaybackSession | null {
  try {
    const raw = bridge()?.getQuranPlaybackSession?.();
    if (!raw || raw === "null") return null;
    return JSON.parse(raw) as NativePlaybackSession;
  } catch {
    return null;
  }
}

export type NativeCrashReport = { kind: string; message: string; stack?: string; app_version?: string; path?: string };

/** Crash reports the APK saved before Android closed it; [] on older APKs or in a browser. */
export function nativeTakeCrashReports(): NativeCrashReport[] {
  try {
    const raw = bridge()?.takeCrashReports?.();
    const parsed = raw ? JSON.parse(raw) : [];
    return Array.isArray(parsed) ? parsed.filter((r) => r && typeof r.message === "string") : [];
  } catch {
    return [];
  }
}
