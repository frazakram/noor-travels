/** Pure helpers for the password-reset flow (no browser APIs, so they run under node --test). */

export const MIN_PASSWORD_LENGTH = 8;
const MAX_PASSWORD_LENGTH = 128; // matches the backend limit
const TOKEN_RE = /^[A-Za-z0-9_\-.~]{16,512}$/;

/** The reset token from a query string ("?token=…" or "token=…"), or null if absent or malformed. */
export function parseResetToken(search: string | null | undefined): string | null {
  if (!search) return null;
  const token = new URLSearchParams(search.startsWith("?") ? search.slice(1) : search).get("token")?.trim();
  return token && TOKEN_RE.test(token) ? token : null;
}

export type PasswordProblem = "tooShort" | "tooLong" | "mismatch";

/** The first problem with a new password and its confirmation, or null when it can be submitted. */
export function validateNewPassword(password: string, confirm: string): PasswordProblem | null {
  if (password.length < MIN_PASSWORD_LENGTH) return "tooShort";
  if (password.length > MAX_PASSWORD_LENGTH) return "tooLong";
  if (password !== confirm) return "mismatch";
  return null;
}

/** Same loose shape check the sign-in form relies on, so an obviously wrong email never hits the API. */
export function looksLikeEmail(value: string): boolean {
  return /^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(value.trim());
}
