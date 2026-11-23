import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { DEFAULT_REMINDERS, REMINDERS, appliesOn, nativeSpecs, reminderTime, shiftTime, titleKey } from "../lib/reminders.ts";

const starts = { fajr: "05:20", dhuhr: "12:10", asr: "15:30", maghrib: "17:45", isha: "19:05" };
const def = (id: string) => REMINDERS.find((r) => r.id === id)!;

describe("reminder times", () => {
  it("are offsets from the day's prayer, wrapping round midnight", () => {
    assert.equal(reminderTime(def("adhkarMorning"), starts), "05:50");
    assert.equal(reminderTime(def("suhoor"), starts), "04:35");
    assert.equal(reminderTime(def("iftar"), starts), "17:35");
    assert.equal(reminderTime(def("jumuah"), starts), "11:25");
    assert.equal(reminderTime(def("kahf"), {}), "09:00");
    assert.equal(reminderTime(def("adhkarEvening"), {}), null);
    assert.equal(shiftTime("00:20", -45), "23:35");
    assert.equal(shiftTime("23:50", 30), "00:20");
    assert.equal(shiftTime("bad", 5), null);
  });

  it("apply on the right days", () => {
    assert.equal(appliesOn("fri", 5, 3), true);
    assert.equal(appliesOn("fri", 4, 3), false);
    assert.equal(appliesOn("ramadan", 2, 9), true);
    assert.equal(appliesOn("ramadan", 2, 8), false);
    assert.equal(appliesOn("ramadan", 2, undefined), false);
    assert.equal(appliesOn("all", 0, undefined), true);
  });

  it("message offsets match the schedule (the texts name 45 and 10 minutes)", () => {
    assert.equal((def("suhoor") as { offset: number }).offset, -45);
    assert.equal((def("iftar") as { offset: number }).offset, -10);
  });
});

describe("native specs", () => {
  const text = (k: string) => `T:${k}`;
  const study = { learn: false, learnHour: 9, learnMinute: 0, gratitude: false, gratitudeHour: 20, gratitudeMinute: 30 };

  it("carry only enabled reminders, localized, plus learn and gratitude", () => {
    assert.deepEqual(nativeSpecs(DEFAULT_REMINDERS, study, text), []);
    const specs = nativeSpecs({ ...DEFAULT_REMINDERS, kahf: true, iftar: true }, { ...study, gratitude: true }, text);
    assert.deepEqual(
      specs.map((s) => [s.id, s.anchor, s.offset, s.hour, s.minute, s.days]),
      [
        ["kahf", "clock", 0, 9, 0, "fri"],
        ["iftar", "maghrib", -10, 0, 0, "ramadan"],
        ["gratitude", "clock", 0, 20, 30, "all"],
      ],
    );
    assert.equal(specs[0].title, "T:reminderKahf");
    assert.equal(specs[0].body, "T:reminderKahfBody");
    assert.equal(specs[0].path, "/quran/18");
  });

  it("every reminder has a title and body in all three languages", async () => {
    const { translations } = await import("../lib/i18n.ts");
    for (const lang of ["en", "ur", "hi"] as const) {
      const strings = translations[lang] as Record<string, string>;
      for (const r of REMINDERS) {
        assert.ok(strings[titleKey(r.id)], `${lang} ${titleKey(r.id)}`);
        assert.ok(strings[`${titleKey(r.id)}Body`], `${lang} ${titleKey(r.id)}Body`);
      }
      for (const k of ["reminderLearnBody", "reminderGratitudeBody", "learnNotify", "gratitudeNotify"]) assert.ok(strings[k], `${lang} ${k}`);
    }
  });
});
