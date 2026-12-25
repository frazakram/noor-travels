import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { looksLikeEmail, parseResetToken, validateNewPassword } from "../lib/password-reset.ts";

const TOKEN = "abcDEF123456_-.~ghijkl7890";

describe("parseResetToken", () => {
  it("reads the token with or without the leading ?", () => {
    assert.equal(parseResetToken(`?token=${TOKEN}`), TOKEN);
    assert.equal(parseResetToken(`token=${TOKEN}&x=1`), TOKEN);
  });
  it("rejects missing, empty, short or unsafe tokens", () => {
    assert.equal(parseResetToken(""), null);
    assert.equal(parseResetToken(null), null);
    assert.equal(parseResetToken("?token="), null);
    assert.equal(parseResetToken("?token=short"), null);
    assert.equal(parseResetToken(`?token=${TOKEN}<script>`), null);
    assert.equal(parseResetToken("?other=1"), null);
  });
});

describe("validateNewPassword", () => {
  it("flags short, mismatched and over-long passwords", () => {
    assert.equal(validateNewPassword("short", "short"), "tooShort");
    assert.equal(validateNewPassword("longenough1", "longenough2"), "mismatch");
    assert.equal(validateNewPassword("x".repeat(129), "x".repeat(129)), "tooLong");
  });
  it("accepts a matching password of 8+ characters", () => {
    assert.equal(validateNewPassword("12345678", "12345678"), null);
  });
});

describe("looksLikeEmail", () => {
  it("accepts normal addresses and rejects junk", () => {
    assert.equal(looksLikeEmail(" a@b.co "), true);
    assert.equal(looksLikeEmail("a@b"), false);
    assert.equal(looksLikeEmail("no spaces@x.com"), false);
  });
});
