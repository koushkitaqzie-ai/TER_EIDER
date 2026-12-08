import { useEffect, useState } from "react";

import { request } from "../api";

type Exchange = {
  code: string;
  implemented: boolean;
  public_market_data_only: boolean;
  timeframes: string[];
  max_candles_per_request: number | null;
  message: string | null;
};

export default function Exchanges() {
  const [rows, setRows] = useState<Exchange[]>([]);
  const [error, setError] = useState("");

  useEffect(() => {
    request<Exchange[]>("/api/exchanges")
      .then(setRows)
      .catch((caught: Error) => setError(caught.message));
  }, []);

  return (
    <section>
      {error && <p className="error">{error}</p>}
      <div className="grid three">
        {rows.map((row) => (
          <article className="card" key={row.code}>
            <div className="card-title">
              <h3>{row.code}</h3>
              <span
                className={
                  row.implemented ? "badge good" : "badge muted"
                }
              >
                {row.implemented ? "فعال" : "پیاده‌نشده"}
              </span>
            </div>
            <p>
              {row.public_market_data_only
                ? "فقط Endpointهای عمومی داده بازار"
                : "نامشخص"}
            </p>
            <div className="chips">
              {row.timeframes.map((timeframe) => (
                <span key={timeframe}>{timeframe}</span>
              ))}
            </div>
            {row.message && (
              <small className="muted">{row.message}</small>
            )}
          </article>
        ))}
      </div>
    </section>
  );
}
