export type User = {
  id: string;
  email: string;
  role: string;
};

export type Dataset = {
  id: string;
  name: string;
  exchange_code: string;
  symbol: string;
  timeframe: string;
  status: string;
  row_count: number;
  gap_count: number;
  checksum: string;
  last_ts: string | null;
};

export type IngestJob = {
  id: string;
  kind: string;
  exchange_code: string;
  dataset_id: string | null;
  status: string;
  batches_done: number;
  candles_written: number;
  attempts: number;
  last_error: string | null;
  note: string | null;
  created_at: string;
};

export type Policy = {
  id: string;
  name: string;
  horizon_share_pct: Record<string, string>;
  cash_reserve_pct: string;
  max_positions: number;
  max_asset_exposure_pct: string;
  max_cluster_exposure_pct: string;
  max_heat_pct: string;
  max_drawdown_pct: string;
  max_daily_loss_pct: string;
  min_trade_count: number;
  min_net_edge_bps: string;
  max_calibration_age_days: number;
  is_active: boolean;
};

export type SimulationAccount = {
  id: string;
  name: string;
  environment: string;
  exchange_code: string;
  quote_asset: string;
  initial_balance: string;
  taker_fee_bps: number;
  slippage_bps: number;
  is_active: boolean;
};

export type PaperPlan = {
  id: string;
  account_id: string;
  policy_id: string;
  name: string;
  timeframe: string;
  hypothesis: string;
  stop_loss_pct: string;
  risk_per_trade_pct: string;
  status: string;
  halt_reason: string | null;
  created_at: string;
  updated_at: string;
};

export type Equity = {
  equity: string;
  quote_asset: string;
  wallets: Array<{
    asset: string;
    available: string;
    locked: string;
    total: string;
    value_in_quote: string;
    valuation: string;
    as_of: string | null;
  }>;
};
