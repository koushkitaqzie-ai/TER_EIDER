import { FormEvent, useEffect, useState } from "react";

import { jsonBody, request } from "../api";
import type { Dataset } from "../types";

type Backtest = {
  id: string;
  result_checksum: string;
  final_equity: string;
  metrics: Record<string, string | number>;
  trades: Array<Record<string, unknown>>;
};

export default function Research() {
  const [datasets, setDatasets] = useState<Dataset[]>([]);
  const [runs, setRuns] = useState<Backtest[]>([]);
  const [datasetId, setDatasetId] = useState("");
  const [strategy, setStrategy] = useState("trend_sma_cross");
  const [cash, setCash] = useState("10000");
  const [error, setError] = useState("");

  async function refresh() {
    const [datasetRows, runRows] = await Promise.all([
      request<Dataset[]>("/api/feed/datasets"),
      request<Backtest[]>("/api/research/backtests"),
    ]);
    setDatasets(datasetRows);
    setRuns(runRows);
    if (!datasetId && datasetRows.length) {
      setDatasetId(datasetRows[0].id);
    }
  }

  useEffect(() => {
    refresh().catch((caught: Error) => setError(caught.message));
  }, []);

  async function submit(event: FormEvent) {
    event.preventDefault();
    setError("");
    try {
      await request("/api/research/backtests", {
        method: "POST",
        body: jsonBody({
          dataset_id: datasetId,
          strategy_code: strategy,
          strategy_version: "1.0.0",
          params: {},
          initial_cash: cash,
          fee_bps: "10",
          slippage_bps: "5",
          allocation_pct: "80",
          qty_step: "0.00000001",
        }),
      });
      await refresh();
    } catch (caught) {
      setError((caught as Error).message);
    }
  }

  return (
    <section className="stack">
      <form className="card form-grid" onSubmit={submit}>
        <label>
          Dataset
          <select
            value={datasetId}
            onChange={(event) => setDatasetId(event.target.value)}
            required
          >
            {datasets.map((row) => (
              <option key={row.id} value={row.id}>
                {row.name} · {row.symbol} · {row.timeframe}
              </option>
            ))}
          </select>
        </label>
        <label>
          استراتژی
          <select
            value={strategy}
            onChange={(event) => setStrategy(event.target.value)}
          >
            <option value="trend_sma_cross">
              trend_sma_cross
            </option>
            <option value="mean_reversion_zscore">
              mean_reversion_zscore
            </option>
            <option value="breakout_donchian">
              breakout_donchian
            </option>
          </select>
        </label>
        <label>
          سرمایه اولیه
          <input
            value={cash}
            onChange={(event) => setCash(event.target.value)}
            inputMode="decimal"
          />
        </label>
        <button disabled={!datasetId}>اجرای Backtest</button>
      </form>

      {error && <p className="error">{error}</p>}

      <div className="grid two">
        {runs.map((run) => (
          <article className="card" key={run.id}>
            <div className="card-title">
              <h3>Backtest</h3>
              <span className="badge good">
                {run.metrics.trade_count ?? 0} معامله
              </span>
            </div>
            <dl className="metrics">
              <div>
                <dt>ارزش نهایی</dt>
                <dd>{run.final_equity}</dd>
              </div>
              <div>
                <dt>افت سرمایه</dt>
                <dd>
                  {String(run.metrics.max_drawdown_pct ?? "0")}%
                </dd>
              </div>
              <div>
                <dt>نرخ برد</dt>
                <dd>
                  {String(run.metrics.win_rate_pct ?? "0")}%
                </dd>
              </div>
            </dl>
            <small className="mono">
              {run.result_checksum.slice(0, 20)}…
            </small>
          </article>
        ))}
      </div>
    </section>
  );
}
