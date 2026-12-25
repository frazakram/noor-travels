"use client";

import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { Suspense, useState } from "react";
import { useLang } from "@/components/LangProvider";
import { ResetLinkInvalidError, resetPassword } from "@/lib/auth";
import { t } from "@/lib/i18n";
import { MIN_PASSWORD_LENGTH, parseResetToken, validateNewPassword } from "@/lib/password-reset";

function ResetForm() {
  const { lang } = useLang();
  const router = useRouter();
  const token = parseResetToken(useSearchParams().toString());
  const [password, setPassword] = useState("");
  const [confirm, setConfirm] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [linkInvalid, setLinkInvalid] = useState(false);

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    if (busy || !token) return;
    const problem = validateNewPassword(password, confirm);
    if (problem) {
      setError(t(lang, problem === "mismatch" ? "authResetMismatch" : "authResetTooShort"));
      return;
    }
    setBusy(true);
    setError("");
    try {
      await resetPassword(token, password);
      router.replace("/account");
    } catch (err) {
      if (err instanceof ResetLinkInvalidError) setLinkInvalid(true);
      else setError(t(lang, "errorTryAgain"));
      setBusy(false);
    }
  }

  if (!token || linkInvalid) {
    return (
      <div className="mx-auto max-w-md space-y-5">
        <h1 className="text-2xl font-bold text-heading">{t(lang, "authResetTitle")}</h1>
        <p role="alert" className="card text-sm text-body">
          {t(lang, "authResetInvalid")}
        </p>
        <Link href="/account" className="btn-primary inline-block text-sm">
          {t(lang, "authResetRequestNew")}
        </Link>
      </div>
    );
  }

  return (
    <div className="mx-auto max-w-md space-y-5">
      <h1 className="text-2xl font-bold text-heading">{t(lang, "authResetTitle")}</h1>
      <form onSubmit={submit} className="card space-y-3" noValidate>
        <div>
          <label htmlFor="reset-password" className="mb-1 block text-sm text-body">
            {t(lang, "authResetNewPassword")}
          </label>
          <input
            id="reset-password"
            className="input"
            type="password"
            required
            minLength={MIN_PASSWORD_LENGTH}
            autoComplete="new-password"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            aria-describedby="reset-status"
          />
        </div>
        <div>
          <label htmlFor="reset-confirm" className="mb-1 block text-sm text-body">
            {t(lang, "authResetConfirm")}
          </label>
          <input
            id="reset-confirm"
            className="input"
            type="password"
            required
            autoComplete="new-password"
            value={confirm}
            onChange={(e) => setConfirm(e.target.value)}
            aria-describedby="reset-status"
          />
        </div>
        <div id="reset-status" role="status" aria-live="polite">
          {error && <p className="text-sm text-red-600 dark:text-red-400">{error}</p>}
        </div>
        <button type="submit" disabled={busy} className="btn-primary w-full disabled:opacity-60">
          {busy ? "…" : t(lang, "authResetSubmit")}
        </button>
      </form>
    </div>
  );
}

export default function ResetPasswordPage() {
  return (
    <Suspense fallback={null}>
      <ResetForm />
    </Suspense>
  );
}
