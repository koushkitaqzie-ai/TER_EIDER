import { useEffect, useState } from "react";

import { jsonBody, request } from "../api";
import type { Dataset, IngestJob } from "../types";

export default function Feed() {
  const [datasets, setDatasets] = useState<Dataset[]>([]);
  const [jobs, setJobs] = useState<IngestJob[]>([]);
  const [error, setError] = useState("");
  const [exchange, setExchange] = useState("binance");

  async function refresh() {
    const [datasetRows, jobRows] = await Promise.all([
      request<Dataset[]>("/api/feed/datasets"),
      request<IngestJob[]>("/api/feed/jobs"),
    ]);
    setDatasets(datasetRows);
    setJobs(jobRows);
  }

  useEffect(() => {
    refresh().catch((caught: Error) => setError(caught.message));
  }, []);

  async function sync() {
    setError("");
    try {
      await request("/api/feed/instrument-sync", {
        method: "POST",
        body: jsonBody({ exchange_code: exchange }),
      });
      await refresh();
    } catch (caught) {
      setError((caught as Error).message);
    }
  }

  return (
    <section className="stack">
      <div className="card toolbar">
        <label>
          همگام‌سازی ابزارهای عمومی
          <select
            value={exchange}
            onChange={(event) => setExchange(event.target.value)}
          >
            <option value="binance">Binance</option>
            <option value="kraken">Kraken</option>
            <option value="coinbase">Coinbase</option>
          </select>
        </label>
        <button onClick={sync}>افزودن Job همگام‌سازی</button>
      </div>

      {error && <p className="error">{error}</p>}

      <div className="card">
        <h3>Datasetها</h3>
        <div className="table-wrap">
          <table>
            <thead>
              <tr>
                <th>نام</th>
                <th>نماد</th>
                <th>بازه</th>
                <th>وضعیت</th>
                <th>کندل</th>
                <th>شکاف</th>
              </tr>
            </thead>
            <tbody>
              {datasets.map((row) => (
                <tr key={row.id}>
                  <td>{row.name}</td>
                  <td>{row.symbol}</td>
                  <td>{row.timeframe}</td>
                  <td>{row.status}</td>
                  <td>{row.row_count}</td>
                  <td>{row.gap_count}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </div>

      <div className="card">
        <h3>صف دریافت داده</h3>
        <div className="table-wrap">
          <table>
            <thead>
              <tr>
                <th>نوع</th>
                <th>صرافی</th>
                <th>وضعیت</th>
                <th>Batch</th>
                <th>کندل ثبت‌شده</th>
                <th>خطا</th>
              </tr>
            </thead>
            <tbody>
              {jobs.map((row) => (
                <tr key={row.id}>
                  <td>{row.kind}</td>
                  <td>{row.exchange_code}</td>
                  <td>{row.status}</td>
                  <td>{row.batches_done}</td>
                  <td>{row.candles_written}</td>
                  <td>{row.last_error ?? "—"}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </div>
    </section>
  );
}
