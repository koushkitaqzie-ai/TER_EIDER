import { FormEvent, useEffect, useState } from "react";

import { jsonBody, request } from "../api";
import type { Policy } from "../types";

export default function Portfolio() {
  const [rows, setRows] = useState<Policy[]>([]);
  const [name, setName] = useState("Default 20-10-30-20");
  const [error, setError] = useState("");

  async function refresh() {
    setRows(
      await request<Policy[]>("/api/portfolio/policies"),
    );
  }

  useEffect(() => {
    refresh().catch((caught: Error) => setError(caught.message));
  }, []);

  async function submit(event: FormEvent) {
    event.preventDefault();
    setError("");
    try {
      await request("/api/portfolio/policies", {
        method: "POST",
        body: jsonBody({
          name,
          horizon_share_pct: {
            long: "20",
            mid: "10",
            short: "30",
            ultra_short: "20",
          },
          cash_reserve_pct: "20",
          max_positions: 8,
          max_asset_exposure_pct: "20",
          max_cluster_exposure_pct: "35",
          max_heat_pct: "6",
          max_drawdown_pct: "20",
          max_daily_loss_pct: "5",
          min_trade_count: 20,
          min_net_edge_bps: "10",
          max_calibration_age_days: 90,
        }),
      });
      await refresh();
    } catch (caught) {
      setError((caught as Error).message);
    }
  }

  return (
    <section className="stack">
      <form className="card toolbar" onSubmit={submit}>
        <label>
          نام سیاست
          <input
            value={name}
            onChange={(event) => setName(event.target.value)}
          />
        </label>
        <button>ساخت سیاست پیش‌فرض</button>
      </form>

      {error && <p className="error">{error}</p>}

      <div className="grid two">
        {rows.map((row) => (
          <article className="card" key={row.id}>
            <div className="card-title">
              <h3>{row.name}</h3>
              <span className="badge reserve">
                {row.cash_reserve_pct}% ذخیره نقد
              </span>
            </div>
            <dl className="metrics">
              <div>
                <dt>موقعیت هم‌زمان</dt>
                <dd>{row.max_positions}</dd>
              </div>
              <div>
                <dt>سقف هر دارایی</dt>
                <dd>{row.max_asset_exposure_pct}%</dd>
              </div>
              <div>
                <dt>سقف خوشه</dt>
                <dd>{row.max_cluster_exposure_pct}%</dd>
              </div>
              <div>
                <dt>Portfolio Heat</dt>
                <dd>{row.max_heat_pct}%</dd>
              </div>
              <div>
                <dt>حد افت</dt>
                <dd>{row.max_drawdown_pct}%</dd>
              </div>
              <div>
                <dt>حد زیان روزانه</dt>
                <dd>{row.max_daily_loss_pct}%</dd>
              </div>
            </dl>
            <div className="allocation">
              {Object.entries(row.horizon_share_pct).map(
                ([horizon, share]) => (
                  <span key={horizon}>
                    {horizon}: {String(share)}%
                  </span>
                ),
              )}
            </div>
          </article>
        ))}
      </div>
    </section>
  );
}
