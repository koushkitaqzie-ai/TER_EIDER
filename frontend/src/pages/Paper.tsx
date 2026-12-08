import { FormEvent, useEffect, useState } from "react";

import { jsonBody, request } from "../api";
import type {
  PaperPlan,
  Policy,
  SimulationAccount,
} from "../types";

export default function Paper() {
  const [accounts, setAccounts] = useState<SimulationAccount[]>([]);
  const [policies, setPolicies] = useState<Policy[]>([]);
  const [plans, setPlans] = useState<PaperPlan[]>([]);
  const [name, setName] = useState("Paper USDT");
  const [balance, setBalance] = useState("10000");
  const [error, setError] = useState("");

  async function refresh() {
    const [accountRows, policyRows, planRows] =
      await Promise.all([
        request<SimulationAccount[]>("/api/paper/accounts"),
        request<Policy[]>("/api/portfolio/policies"),
        request<PaperPlan[]>("/api/paper/plans"),
      ]);
    setAccounts(accountRows);
    setPolicies(policyRows);
    setPlans(planRows);
  }

  useEffect(() => {
    refresh().catch((caught: Error) => setError(caught.message));
  }, []);

  async function createAccount(event: FormEvent) {
    event.preventDefault();
    setError("");
    try {
      await request("/api/paper/accounts", {
        method: "POST",
        body: jsonBody({
          name,
          exchange_code: "binance",
          quote_asset: "USDT",
          initial_balance: balance,
          taker_fee_bps: 10,
          slippage_bps: 5,
        }),
      });
      await refresh();
    } catch (caught) {
      setError((caught as Error).message);
    }
  }

  async function changeStatus(
    plan: PaperPlan,
    status: "running" | "paused" | "stopped",
  ) {
    setError("");
    try {
      await request(`/api/paper/plans/${plan.id}/status`, {
        method: "POST",
        body: jsonBody({
          status,
          reason: `operator requested ${status}`,
        }),
      });
      await refresh();
    } catch (caught) {
      setError((caught as Error).message);
    }
  }

  return (
    <section className="stack">
      <div className="warning">
        PAPER از قیمت عمومی واقعی استفاده می‌کند، اما تمام
        موجودی‌ها و سفارش‌ها شبیه‌سازی‌شده‌اند.
      </div>

      <form className="card form-grid" onSubmit={createAccount}>
        <label>
          نام حساب
          <input
            value={name}
            onChange={(event) => setName(event.target.value)}
          />
        </label>
        <label>
          موجودی شبیه‌سازی‌شده
          <input
            value={balance}
            onChange={(event) => setBalance(event.target.value)}
            inputMode="decimal"
          />
        </label>
        <button>ساخت حساب PAPER</button>
      </form>

      {error && <p className="error">{error}</p>}

      <div className="grid three">
        {accounts.map((account) => (
          <article className="card" key={account.id}>
            <h3>{account.name}</h3>
            <strong>
              {account.initial_balance} {account.quote_asset}
            </strong>
            <p className="muted">
              {account.exchange_code} · کارمزد{" "}
              {account.taker_fee_bps} bps
            </p>
          </article>
        ))}
      </div>

      <div className="card">
        <div className="card-title">
          <h3>Planها</h3>
          <span className="muted">
            {policies.length} سیاست ریسک
          </span>
        </div>
        <div className="table-wrap">
          <table>
            <thead>
              <tr>
                <th>نام</th>
                <th>بازه</th>
                <th>وضعیت</th>
                <th>ریسک هر معامله</th>
                <th>کنترل</th>
              </tr>
            </thead>
            <tbody>
              {plans.map((plan) => (
                <tr key={plan.id}>
                  <td>{plan.name}</td>
                  <td>{plan.timeframe}</td>
                  <td>{plan.status}</td>
                  <td>{plan.risk_per_trade_pct}%</td>
                  <td className="actions">
                    {plan.status !== "running" && (
                      <button
                        onClick={() =>
                          changeStatus(plan, "running")
                        }
                      >
                        اجرا
                      </button>
                    )}
                    {plan.status === "running" && (
                      <button
                        className="secondary"
                        onClick={() =>
                          changeStatus(plan, "paused")
                        }
                      >
                        توقف موقت
                      </button>
                    )}
                    {plan.status !== "stopped" && (
                      <button
                        className="danger"
                        onClick={() =>
                          changeStatus(plan, "stopped")
                        }
                      >
                        خاتمه
                      </button>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </div>
    </section>
  );
}
