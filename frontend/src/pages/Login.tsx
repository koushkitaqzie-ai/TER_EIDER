import { FormEvent, useState } from "react";

import { ApiError, jsonBody, request } from "../api";
import type { User } from "../types";

type Props = {
  onLogin: (user: User) => void;
};

type LoginResponse = {
  user: User;
  csrf_token: string;
  expires_at: string;
};

export default function Login({ onLogin }: Props) {
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  async function submit(event: FormEvent) {
    event.preventDefault();
    setBusy(true);
    setError("");
    try {
      const response = await request<LoginResponse>(
        "/api/auth/login",
        {
          method: "POST",
          body: jsonBody({ email, password }),
        },
      );
      onLogin(response.user);
    } catch (caught) {
      setError(
        caught instanceof ApiError
          ? caught.message
          : "ورود ناموفق بود",
      );
    } finally {
      setBusy(false);
    }
  }

  return (
    <main className="login-layout">
      <section className="login-copy">
        <p className="eyebrow">CTS 4.2</p>
        <h1>
          پژوهش، امتیازدهی و معامله کاغذی
          در یک مسیر قابل ردیابی
        </h1>
        <p>
          در این نسخه هیچ مسیر سفارش واقعی، کلید خصوصی
          صرافی یا برداشت دارایی وجود ندارد.
        </p>
      </section>

      <form className="card login-card" onSubmit={submit}>
        <h2>ورود مالک</h2>
        <label>
          ایمیل
          <input
            type="email"
            autoComplete="username"
            value={email}
            onChange={(event) => setEmail(event.target.value)}
            required
          />
        </label>
        <label>
          رمز عبور
          <input
            type="password"
            autoComplete="current-password"
            minLength={12}
            value={password}
            onChange={(event) => setPassword(event.target.value)}
            required
          />
        </label>
        {error && <p className="error">{error}</p>}
        <button disabled={busy}>
          {busy ? "در حال ورود…" : "ورود"}
        </button>
      </form>
    </main>
  );
}
