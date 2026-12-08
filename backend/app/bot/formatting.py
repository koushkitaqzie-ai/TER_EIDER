"""Persian HTML-escaped formatting and strict Decimal-only number presentation.

Rule 13: Never use `float` anywhere in financial display. Prices, quantities,
fees, PnL, and drawdown are formatted strictly from `Decimal` values using
`tick_size` / `qty_step` or fixed `Decimal` quantisation.
Rule 19: All dynamic text is escaped with `html.escape` before Telegram HTML send.
"""

import html
from datetime import UTC, datetime
from decimal import ROUND_DOWN, Decimal

from app.core.decimals import ZERO


def esc(value: object) -> str:
    """HTML-escape any user or DB value for safe Telegram `parse_mode='HTML'`."""
    return html.escape(str(value), quote=True)


def _step_decimals(step: Decimal) -> Decimal:
    normalized = step.normalize()
    exponent = normalized.as_tuple().exponent
    if isinstance(exponent, int) and exponent < 0:
        return Decimal(10) ** exponent
    return Decimal("1")


def fmt_decimal(
    value: Decimal,
    step: Decimal | None = None,
    *,
    default_places: str = "0.01",
    signed: bool = False,
) -> str:
    if isinstance(value, float):  # defensive runtime guard
        raise TypeError("float is forbidden in financial formatting")
    quantum = _step_decimals(step) if step is not None and step > ZERO else Decimal(default_places)
    quantized = value.quantize(quantum, rounding=ROUND_DOWN)
    # Strip trailing zeros only past 2 decimal places when no explicit step is given,
    # while keeping exact step precision when `step` is provided.
    text = format(quantized, "f")
    if signed and quantized > ZERO:
        return f"+{text}"
    return text


def fmt_pct(value: Decimal, *, signed: bool = False) -> str:
    if isinstance(value, float):
        raise TypeError("float is forbidden in percentage formatting")
    quantized = value.quantize(Decimal("0.01"), rounding=ROUND_DOWN)
    prefix = "+" if signed and quantized > ZERO else ""
    return f"{prefix}{format(quantized, 'f')}%"


def fmt_ts(ts: datetime | None) -> str:
    if ts is None:
        return "—"
    aware = ts if ts.tzinfo is not None else ts.replace(tzinfo=UTC)
    return aware.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S UTC")


REJECT_REASON_FA: dict[str, str] = {
    "stale_quote": "کهنگی قیمت لحظه‌ای (stale_quote)",
    "dataset_quarantined": "قرنطینه شدن دیتاست (dataset_quarantined)",
    "drawdown_halt": "توقف به دلیل عبور از سقف افت سرمایه (drawdown_halt)",
    "daily_loss_halt": "توقف به دلیل عبور از سقف زیان روزانه (daily_loss_halt)",
    "below_min_notional": "کمتر از حداقل ارزش سفارش صرافی (below_min_notional)",
    "below_min_qty": "کمتر از حداقل حجم سفارش صرافی (below_min_qty)",
    "insufficient_cash": "موجودی نقد کافی نیست (insufficient_cash)",
    "insufficient_base": "موجودی دارایی پایه کافی نیست (insufficient_base)",
    "insufficient_history": "تعداد کندل‌های تاریخی کافی نیست (insufficient_history)",
    "bar_not_ingested": "کندل بسته‌شده هنوز دریافت نشده (bar_not_ingested)",
    "insufficient_trades": "تعداد معاملات کالیبراسیون کمتر از حد مجاز (insufficient_trades)",
    "stale_calibration": "کالیبراسیون منقضی/نامعتبر شده (stale_calibration)",
    "calibration_too_old": "قدمت کالیبراسیون بیش از حد مجاز (calibration_too_old)",
    "no_calibration": "فاقد رکورد کالیبراسیون (no_calibration)",
    "negative_net_edge": "لبه‌ی سود خالص پس از کارمزد منفی/ناکافی (negative_net_edge)",
    "max_positions": "تکمیل سقف تعداد پوزیشن‌های باز (max_positions)",
    "asset_exposure": "عبور از سقف تمرکز روی یک ارز (asset_exposure)",
    "cluster_exposure": "عبور از سقف تمرکز خوشه‌ی همبسته (cluster_exposure)",
    "portfolio_heat": "عبور از سقف گرمای کل پرتفوی (portfolio_heat)",
    "regime_mismatch": "عدم تطابق با رژیم فعلی بازار (regime_mismatch)",
    "vol_out_of_band": "نوسان خارج از بازه‌ی مجاز (vol_out_of_band)",
}

HORIZON_FA: dict[str, str] = {
    "ultra_short": "فوق‌کوتاه‌مدت (ultra_short)",
    "short": "کوتاه‌مدت (short)",
    "mid": "میان‌مدت (mid)",
    "long": "بلندمدت (long)",
}

PLAN_STATUS_FA: dict[str, str] = {
    "draft": "پیش‌نویس (draft)",
    "running": "در حال اجرا (running)",
    "paused": "متوقف موقت (paused)",
    "halted": "متوقف سیستمی (halted)",
    "stopped": "پایان‌یافته (stopped)",
}


def reason_label(code: str | None) -> str:
    if not code:
        return "بدون خطا"
    return REJECT_REASON_FA.get(code, esc(code))


def horizon_label(code: str | None) -> str:
    if not code:
        return "نامشخص"
    return HORIZON_FA.get(code, esc(code))


def plan_status_label(status: str) -> str:
    return PLAN_STATUS_FA.get(status, esc(status))
