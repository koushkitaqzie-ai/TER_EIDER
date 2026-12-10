import hashlib
import uuid
from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, OperationalError

from app.core.constants import (
    REGIME_LOOKBACK_BARS,
    TIMEFRAME_SECONDS,
    VOL_LOOKBACK_BARS,
    DatasetStatus,
    Environment,
    OrderSide,
    OrderType,
    PlanStatus,
)
from app.core.errors import CycleBusy, StaleQuote
from app.models.live import PaperPlan, PaperPlanLeg, PlanCycle
from app.models.market import MarketDataset
from app.models.portfolio import PortfolioPolicy
from app.models.simulation import DecisionRecord, Instrument, SimulationAccount
from app.services import (
    allocator,
    backtest_service,
    clustering,
    equity,
    paper_service,
    portfolio_service,
    positions,
    protections,
    quotes,
    scoring,
    strategies,
)
from app.services import (
    indicators as ind,
)
from app.services.backtest_engine import BarWindow
from app.services.calibration import family_of
from app.services.regime import RegimeDetector
from app.services.simulation_broker import OrderRequest, quantize_down
from app.services.strategies import Signal

ZERO = Decimal("0")

# Re-entry gate after a hard stop: block ENTER signals for this many bars
# so a persistently-triggering signal cannot churn stop -> re-enter ->
# stop (measured from the stop bar recorded in the DecisionRecord).
STOP_REENTRY_COOLDOWN_BARS = 6


def client_order_id(plan_id: uuid.UUID, symbol: str, bar_ts: datetime, signal: Signal) -> str:
    raw = f"{plan_id}|{symbol}|{bar_ts.isoformat()}|{signal.value}".encode()
    return "pp-" + hashlib.sha256(raw).hexdigest()[:40]


def last_closed_bar_ts(timeframe: str, now: datetime) -> datetime:
    step = TIMEFRAME_SECONDS[timeframe]
    epoch = int(now.timestamp())
    return datetime.fromtimestamp(epoch - epoch % step - step, tz=UTC)


def _record(session, plan, kind, outcome, reason, payload) -> None:
    session.add(
        DecisionRecord(
            account_id=plan.account_id,
            environment=Environment.PAPER.value,
            kind=kind,
            outcome=outcome,
            reason=reason,
            payload=payload,
        )
    )


async def _claim_cycle(session, plan, bar_ts, now):
    try:
        existing = (
            await session.execute(
                select(PlanCycle)
                .where(
                    PlanCycle.plan_id == plan.id,
                    PlanCycle.bar_ts == bar_ts,
                )
                .with_for_update(nowait=True)
            )
        ).scalar_one_or_none()
    except OperationalError as exc:
        raise CycleBusy(str(plan.id), bar_ts.isoformat()) from exc
    if existing:
        return existing
    cycle = PlanCycle(
        plan_id=plan.id,
        bar_ts=bar_ts,
        status="running",
        started_at=now,
        summary={},
    )
    session.add(cycle)
    try:
        await session.flush()
    except IntegrityError as exc:
        raise CycleBusy(str(plan.id), bar_ts.isoformat()) from exc
    return cycle


async def run_cycle(session, plan: PaperPlan, now: datetime | None = None):
    now = now or datetime.now(UTC)
    bar_ts = last_closed_bar_ts(plan.timeframe, now)
    cycle = await _claim_cycle(session, plan, bar_ts, now)
    if cycle.status == "completed":
        return cycle
    if plan.status != PlanStatus.RUNNING.value:
        cycle.status = "skipped"
        cycle.note = f"plan is {plan.status}"
        cycle.finished_at = datetime.now(UTC)
        return cycle

    policy = await session.get(PortfolioPolicy, plan.policy_id)
    account = await session.get(SimulationAccount, plan.account_id)
    legs = list(
        (
            await session.execute(
                select(PaperPlanLeg)
                .where(PaperPlanLeg.plan_id == plan.id)
                .order_by(PaperPlanLeg.symbol, PaperPlanLeg.strategy_code)
            )
        )
        .scalars()
        .all()
    )
    view = await paper_service.account_equity_live(session, account)
    held = {
        row["asset"]
        for row in view["wallets"]
        if row["asset"] != account.quote_asset and Decimal(row["total"]) > ZERO
    }
    # Average entry price per open long (derived from fills) — used by the
    # plan's hard stop-loss below. Skipped entirely while flat.
    avg_entries = await positions.open_avg_entries(session, account.id) if held else {}
    # Entry-fill timestamps bound the trailing-stop high-water window; the
    # entry order's plan_id tells us WHO owns each open position (shared
    # account — see positions.strategy_exit_block).
    entry_infos = await positions.open_entry_info(session, account.id) if held else {}
    entry_ts_by_symbol = {symbol: info[0] for symbol, info in entry_infos.items()}
    # Latest hard-stop bar per symbol, for the re-entry cooldown below.
    recent_stops: dict[str, datetime] = {}
    # Losing hard stops per symbol as (age_bars, return_pct) — feeds the
    # loss-streak entry guard (StoplossGuard concept) further down. Both
    # come from the same stop_loss DecisionRecord query.
    stop_ages_by_symbol: dict[str, list[tuple[int, Decimal]]] = {}
    timeframe_seconds = TIMEFRAME_SECONDS[plan.timeframe]
    stop_records = (
        await session.execute(
            select(DecisionRecord)
            .where(DecisionRecord.account_id == account.id, DecisionRecord.kind == "stop_loss")
            .order_by(DecisionRecord.created_at.desc())
            .limit(50)
        )
    ).scalars()
    for record in stop_records:
        symbol = record.payload.get("symbol")
        bar_ts_raw = record.payload.get("bar_ts")
        if not symbol or not bar_ts_raw:
            continue
        stop_ts = datetime.fromisoformat(bar_ts_raw)
        if symbol not in recent_stops:
            recent_stops[symbol] = stop_ts
        close_raw = record.payload.get("close")
        avg_raw = record.payload.get("avg_entry")
        if close_raw is None or avg_raw is None:
            continue
        try:
            stop_return_pct = (
                (Decimal(str(close_raw)) - Decimal(str(avg_raw))) / Decimal(str(avg_raw)) * Decimal("100")
            )
        except Exception:
            # Malformed payload — never count a stop we cannot price.
            continue
        age_bars = int((bar_ts - stop_ts).total_seconds() // timeframe_seconds)
        stop_ages_by_symbol.setdefault(symbol, []).append((age_bars, stop_return_pct))
    counts = {
        "legs": len(legs),
        "skipped": 0,
        "signals": 0,
        "rejected": 0,
        "orders": 0,
    }

    history: dict[str, list] = {}
    usable: list[PaperPlanLeg] = []
    for leg in legs:
        dataset = await session.get(MarketDataset, leg.dataset_id)
        if dataset.status == DatasetStatus.QUARANTINED.value:
            counts["skipped"] += 1
            _record(
                session,
                plan,
                "plan_leg",
                "skipped",
                "dataset_quarantined",
                {"symbol": leg.symbol, "bar_ts": bar_ts.isoformat()},
            )
            continue
        if dataset.last_ts is None or dataset.last_ts < bar_ts:
            counts["skipped"] += 1
            _record(
                session,
                plan,
                "plan_leg",
                "skipped",
                "bar_not_ingested",
                {"symbol": leg.symbol, "bar_ts": bar_ts.isoformat()},
            )
            continue
        strategy = strategies.build(leg.strategy_code, leg.strategy_version, leg.params)
        required = max(strategy.warmup(), REGIME_LOOKBACK_BARS, VOL_LOOKBACK_BARS + 1)
        bars = await backtest_service.load_recent_bars(session, dataset.id, bar_ts, required)
        if len(bars) < required or bars[-1].ts != bar_ts:
            counts["skipped"] += 1
            _record(
                session,
                plan,
                "plan_leg",
                "skipped",
                "insufficient_history",
                {"symbol": leg.symbol, "bar_ts": bar_ts.isoformat(), "have": len(bars), "need": required},
            )
            continue
        history[leg.symbol] = bars
        usable.append(leg)

    cluster_of = clustering.clusters_from_closes(
        {symbol: [bar.close for bar in bars] for symbol, bars in history.items()},
        REGIME_LOOKBACK_BARS,
    )
    state = await equity.portfolio_state(session, account, view)
    state = equity.with_clusters(state, cluster_of, account.quote_asset)

    candidates: list[scoring.ScoredOpportunity] = []
    leg_by_key: dict[tuple[str, str], PaperPlanLeg] = {}
    exits: list[PaperPlanLeg] = []

    for leg in usable:
        bars = history[leg.symbol]
        strategy = strategies.build(leg.strategy_code, leg.strategy_version, leg.params)
        closes = [bar.close for bar in bars]
        regime = RegimeDetector().replay(closes[-REGIME_LOOKBACK_BARS:]).regime.value
        in_position = leg.symbol.split("/")[0] in held
        avg_entry = avg_entries.get(leg.symbol) if in_position else None
        if in_position and avg_entry is not None:
            close = bars[-1].close
            if plan.stop_loss_pct > ZERO:
                # High-water close since this position's entry fill; only
                # post-entry closes may ratchet a trailing stop (freqtrade
                # concept: stop trails the peak once armed).
                entry_ts = entry_ts_by_symbol.get(leg.symbol)
                price_peak = max(
                    (b.close for b in bars if entry_ts is None or b.ts >= entry_ts),
                    default=avg_entry,
                )
                price_peak = max(price_peak, avg_entry)
                trailing_on = positions.param_bool(leg.params, "trailing_stop")
                activation = positions.param_pct(leg.params, "trailing_activation_pct")
                armed = trailing_on and price_peak >= avg_entry * (Decimal("1") + activation / Decimal("100"))
                if positions.stop_hit(
                    close, avg_entry, plan.stop_loss_pct, peak=price_peak, trailing_active=armed
                ):
                    # Hard stop breached: force the exit regardless of the
                    # strategy signal. The plan's stop_loss_pct was already
                    # priced into scoring as stop_distance_bps — this pulls
                    # the trigger that scoring assumed existed.
                    counts["signals"] += 1
                    exits.append(leg)
                    _record(
                        session,
                        plan,
                        "stop_loss",
                        "triggered",
                        None,
                        {
                            "symbol": leg.symbol,
                            "close": str(close),
                            "avg_entry": str(avg_entry),
                            "stop_loss_pct": str(plan.stop_loss_pct),
                            "peak": str(price_peak),
                            "trailing_armed": armed,
                            "bar_ts": bar_ts.isoformat(),
                        },
                    )
                    continue
            take_profit = positions.param_pct(leg.params, "take_profit_pct")
            if positions.take_profit_hit(close, avg_entry, take_profit):
                # Fixed take-profit reached: lock the winner regardless of
                # the strategy signal (freqtrade minimal_roi concept).
                counts["signals"] += 1
                exits.append(leg)
                _record(
                    session,
                    plan,
                    "take_profit",
                    "triggered",
                    None,
                    {
                        "symbol": leg.symbol,
                        "close": str(close),
                        "avg_entry": str(avg_entry),
                        "take_profit_pct": str(take_profit),
                        "bar_ts": bar_ts.isoformat(),
                    },
                )
                continue
        signal = strategy.decide(BarWindow.at_end(bars), in_position)
        if signal is Signal.HOLD:
            continue
        counts["signals"] += 1
        if signal is Signal.EXIT and in_position:
            # Horizon-aligned exit guard: a strategy exit may only fire for
            # the plan that OPENED the position, and never on the very bar
            # whose close produced the entry (14-second ATOM/USDT incident:
            # another plan strategy-exited a fresh position 14s after the
            # buy). Hard stop / take-profit bypass this — valid price
            # conditions must always work.
            entry_fill_ts, entry_plan_id = entry_infos.get(leg.symbol, (None, None))
            entry_bar_ts = last_closed_bar_ts(plan.timeframe, entry_fill_ts) if entry_fill_ts else None
            block = positions.strategy_exit_block(
                entry_fill_ts=entry_fill_ts,
                entry_plan_id=entry_plan_id,
                current_plan_id=plan.id,
                entry_bar_ts=entry_bar_ts,
                evaluation_bar_ts=bar_ts,
            )
            if block is not None:
                _record(
                    session,
                    plan,
                    "exit",
                    "blocked",
                    block,
                    {
                        "symbol": leg.symbol,
                        "bar_ts": bar_ts.isoformat(),
                        "entry_fill": entry_fill_ts.isoformat() if entry_fill_ts else None,
                        "entry_plan_id": str(entry_plan_id) if entry_plan_id else None,
                    },
                )
                continue
            exits.append(leg)
            continue
        if signal is not Signal.ENTER_LONG or in_position:
            continue
        if positions.cooldown_active(
            recent_stops.get(leg.symbol),
            bar_ts,
            STOP_REENTRY_COOLDOWN_BARS,
            TIMEFRAME_SECONDS[plan.timeframe],
        ):
            _record(
                session,
                plan,
                "entry",
                "blocked",
                "stop_cooldown",
                {
                    "symbol": leg.symbol,
                    "bar_ts": bar_ts.isoformat(),
                    "cooldown_bars": STOP_REENTRY_COOLDOWN_BARS,
                },
            )
            continue

        # Loss-streak guard (StoplossGuard concept): a per-stop cooldown
        # breaks one churn cycle, but a symbol that keeps stopping out
        # slips through cycle after cycle. Enough losing stops inside the
        # rolling lookback blocks NEW entries on this symbol until the
        # window ages them out — same predicate the backtest can opt into.
        guard_events = stop_ages_by_symbol.get(leg.symbol) or []
        if protections.stoploss_guard_blocks(guard_events):
            _record(
                session,
                plan,
                "entry",
                "blocked",
                "stoploss_guard",
                {
                    "symbol": leg.symbol,
                    "bar_ts": bar_ts.isoformat(),
                    "lookback_bars": protections.DEFAULT_STOPLOSS_GUARD.lookback_bars,
                    "stop_limit": protections.DEFAULT_STOPLOSS_GUARD.stop_limit,
                    "stops_in_window": sum(
                        1
                        for age_bars, _ in guard_events
                        if age_bars <= protections.DEFAULT_STOPLOSS_GUARD.lookback_bars
                    ),
                },
            )
            continue

        calibration = await portfolio_service.latest_calibration(
            session,
            plan.user_id,
            leg.symbol,
            strategy.code,
            strategy.version,
            leg.params,
        )
        candidate = scoring.Candidate(
            symbol=leg.symbol,
            strategy_code=strategy.code,
            strategy_version=strategy.version,
            family=family_of(strategy.code),
            horizon=strategy.horizon,
            timeframe=plan.timeframe,
            regime=regime,
            trade_count=calibration.trade_count if calibration else 0,
            avg_trade_return_pct=(calibration.avg_trade_return_pct if calibration else ZERO),
            avg_bars_held=calibration.avg_bars_held if calibration else ZERO,
            calibration_checksum=calibration.data_checksum if calibration else None,
            calibration_is_stale=(
                calibration.is_stale or portfolio_service.calibration_too_old(calibration, policy, now)
            )
            if calibration
            else False,
            realized_vol_bps=ind.realized_vol_bps(closes[-(VOL_LOOKBACK_BARS + 1) :]),
            spread_bps=leg.spread_bps,
            fee_bps=Decimal(account.taker_fee_bps),
            slippage_bps=Decimal(account.slippage_bps),
            stop_distance_bps=plan.stop_loss_pct * Decimal("100"),
        )
        scored = scoring.score_candidate(candidate, portfolio_service.scoring_policy_of(policy))
        payload = scored.as_dict() | {
            "bar_ts": bar_ts.isoformat(),
            "cluster": cluster_of.get(leg.symbol, leg.symbol),
        }
        _record(
            session,
            plan,
            "opportunity_score",
            "accepted" if scored.accepted else "rejected",
            scored.reject_code.value if scored.reject_code else None,
            payload,
        )
        if scored.accepted:
            candidates.append(scored)
            leg_by_key[(leg.symbol, strategy.code)] = leg
        else:
            counts["rejected"] += 1

    for leg in exits:
        if await _submit(session, plan, account, leg, Signal.EXIT, None, bar_ts, policy, cluster_of):
            counts["orders"] += 1

    allocations = allocator.allocate(
        state.equity,
        state,
        scoring.rank(candidates),
        portfolio_service.risk_policy_of(policy),
        cluster_of,
        plan.risk_per_trade_pct,
    )
    for allocation in allocations:
        candidate = allocation.opportunity.candidate
        if allocation.approved_quote <= ZERO:
            counts["rejected"] += 1
            _record(
                session,
                plan,
                "allocation",
                "rejected",
                allocation.reject_code.value if allocation.reject_code else None,
                {
                    "symbol": candidate.symbol,
                    "bar_ts": bar_ts.isoformat(),
                    "requested": str(allocation.requested_quote),
                    "checks": allocation.checks,
                },
            )
            continue
        leg = leg_by_key[(candidate.symbol, candidate.strategy_code)]
        if await _submit(
            session,
            plan,
            account,
            leg,
            Signal.ENTER_LONG,
            allocation.approved_quote,
            bar_ts,
            policy,
            cluster_of,
        ):
            counts["orders"] += 1

    cycle.status = "completed"
    cycle.summary = counts
    cycle.finished_at = datetime.now(UTC)
    await equity.mark_equity(session, account)
    return cycle


async def _submit(
    session,
    plan,
    account,
    leg,
    signal,
    approved_quote,
    bar_ts,
    policy,
    cluster_of,
):
    instrument = await session.get(Instrument, leg.instrument_id)
    try:
        quote = await quotes.fresh_quote(session, account.exchange_code, leg.symbol)
    except StaleQuote as exc:
        _record(
            session,
            plan,
            "order_request",
            "rejected",
            "stale_quote",
            {"symbol": leg.symbol, "bar_ts": bar_ts.isoformat(), "message": exc.message},
        )
        return None

    cid = client_order_id(plan.id, leg.symbol, bar_ts, signal)
    if signal is Signal.ENTER_LONG:
        quantity = quantize_down(approved_quote / quote.ask, instrument.qty_step)
        side = OrderSide.BUY
    else:
        quantity = quantize_down(
            await paper_service.free_base_balance(session, account, leg.symbol.split("/")[0]),
            instrument.qty_step,
        )
        side = OrderSide.SELL
    if quantity <= ZERO:
        return None
    request = OrderRequest(
        client_order_id=cid,
        side=side,
        order_type=OrderType.MARKET,
        quantity=quantity,
    )
    order = await paper_service.place_paper_order(
        session,
        account,
        instrument,
        request,
        policy=policy if side is OrderSide.BUY else None,
        horizon=leg.horizon,
        stop_distance_pct=plan.stop_loss_pct,
        cluster_of=cluster_of,
    )
    if order is not None:
        # Attribution: which plan submitted this order. Entries use it to
        # own their position (strategy-exit guard); sells record the seller.
        order.plan_id = plan.id
    return order
