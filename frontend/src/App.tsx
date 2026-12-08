import { useEffect, useState } from "react";

import { request } from "./api";
import type { User } from "./types";
import Login from "./pages/Login";
import Exchanges from "./pages/Exchanges";
import Feed from "./pages/Feed";
import Research from "./pages/Research";
import Portfolio from "./pages/Portfolio";
import Paper from "./pages/Paper";

type Page =
  | "exchanges"
  | "feed"
  | "research"
  | "portfolio"
  | "paper";

const labels: Record<Page, string> = {
  exchanges: "صرافی‌ها",
  feed: "داده بازار",
  research: "پژوهش",
  portfolio: "سبد و ریسک",
  paper: "معامله کاغذی",
};

export default function App() {
  const [user, setUser] = useState<User | null>(null);
  const [loading, setLoading] = useState(true);
  const [page, setPage] = useState<Page>("feed");

  useEffect(() => {
    request<User>("/api/auth/me")
      .then(setUser)
      .catch(() => setUser(null))
      .finally(() => setLoading(false));
  }, []);

  async function logout() {
    await request("/api/auth/logout", {
      method: "POST",
    });
    setUser(null);
  }

  if (loading) {
    return <main className="center">در حال بررسی نشست…</main>;
  }

  if (!user) {
    return <Login onLogin={setUser} />;
  }

  return (
    <div className="shell">
      <aside className="sidebar">
        <div>
          <p className="eyebrow">Crypto Trading System</p>
          <h1>CTS</h1>
          <div className="safety">
            LIVE خاموش است
          </div>
        </div>

        <nav>
          {(Object.keys(labels) as Page[]).map((key) => (
            <button
              key={key}
              className={page === key ? "active" : ""}
              onClick={() => setPage(key)}
            >
              {labels[key]}
            </button>
          ))}
        </nav>

        <div className="profile">
          <small>{user.email}</small>
          <button className="ghost" onClick={logout}>
            خروج
          </button>
        </div>
      </aside>

      <main className="content">
        <header className="page-header">
          <div>
            <p className="eyebrow">محیط کنترل‌شده</p>
            <h2>{labels[page]}</h2>
          </div>
          <span className="status-dot">
            DEMO · BACKTEST · PAPER
          </span>
        </header>

        {page === "exchanges" && <Exchanges />}
        {page === "feed" && <Feed />}
        {page === "research" && <Research />}
        {page === "portfolio" && <Portfolio />}
        {page === "paper" && <Paper />}
      </main>
    </div>
  );
}
