"""Monitor & Outbox engine for `alert_worker`.

Responsibilities:
1. Idempotent queueing (`sent_alerts` with unique `(chat_id, dedupe_key)`).
2. Resilient delivery: network failures leave rows as `pending` and never crash
   `alert_worker`; on recovery, queued alerts flush without duplication.
3. Instant PAPER trade fill alerts (`fill:{fill_id}:{client_order_id}`).
4. Critical system alerts (`dataset_quarantined`, `stale_quote`, `drawdown_halt`,
   `daily_loss_halt`) with quick-action inline buttons.
5. 5-minute watchlist horizon report (`scan5m:{slot_iso}`).
6. Controlled auto-refresh of active Live Trades Windows respecting rate limits.
"""

import hashlib
import logging
import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.bot import keyboards, reporter
from app.bot.config import redact_secrets
from app.bot.formatting import esc, fmt_decimal, fmt_ts, reason_label
from app.bot.telegram_client import TelegramClient, TelegramTransportError
from app.core.constants import (
    MAX_QUOTE_AGE_SECONDS,
    DatasetStatus,
    Environment,
    PlanStatus,
)
from app.core.decimals import ZERO
from app.models.bot import LiveWindowState, SentAlert
from app.models.feed import LiveQuote
from app.models.live import AccountEquityMark, PaperPlan, PaperPlanLeg
from app.models.market import MarketDataset
from app.models.simulation import DecisionRecord, SimulationAccount
from app.services import equity as equity_service

log = logging.getLogger("cts.alert.monitor")

CRITICAL_REASONS = frozenset(
    {
        "dataset_quarantined",
        "stale_quote",
        "drawdown_halt",
        "daily_loss_halt",
    }
)


async def ensure_chat_state(session: AsyncSession, chat_id: int) -> LiveWindowState:
    state = await session.get(LiveWindowState, chat_id)
    if state is None:
        state = LiveWindowState(
            chat_id=chat_id,
            live_window_active=False,
            instant_trade_alerts=True,
            report_5m_mode="always",
            export_format="csv",
            display_tz="utc",
            pending_payload={},
            last_update_id=0,
        )
        session.add(state)
        await session.flush()
    return state


async def enqueue_alert(
    session: AsyncSession,
    *,
    chat_id: int,
    dedupe_key: str,
    category: str,
    text_body: str,
    reply_markup: dict[str, Any] | None = None,
) -> SentAlert | None:
    """Insert into `sent_alerts` only if `(chat_id, dedupe_key)` has never existed.

    Returns the newly created `SentAlert` row, or `None` if already recorded.
    """
    stmt = (
        pg_insert(SentAlert)
        .values(
            chat_id=chat_id,
            dedupe_key=dedupe_key,
            category=category,
            status="pending",
            text_body=text_body,
            reply_markup=reply_markup,
            attempts=0,
        )
        .on_conflict_do_nothing(index_elements=[SentAlert.chat_id, SentAlert.dedupe_key])
        .returning(SentAlert.id)
    )
    inserted_id = (await session.execute(stmt)).scalar_one_or_none()
    if inserted_id is None:
        return None
    return await session.get(SentAlert, inserted_id)


async def collect_fill_alerts(
    session: AsyncSession,
    admin_ids: frozenset[int],
) -> int:
    trades = await reporter.fetch_trades(session, limit=50)
    if not trades:
        return 0

    accounts = {
        a.name: a
        for a in (
            await session.execute(
                select(SimulationAccount).where(SimulationAccount.environment == Environment.PAPER.value)
            )
        )
        .scalars()
        .all()
    }

    queued = 0
    # Oldest first so chat order matches chronological execution
    for trade in reversed(trades):
        acc = accounts.get(trade.account_name)
        cash_rem = ZERO
        eq_now = ZERO
        quote_asset = "USDT"
        if acc is not None:
            quote_asset = acc.quote_asset
            view = await equity_service.account_equity_view(session, acc)
            eq_now = Decimal(view["equity"])
            for w in view["wallets"]:
                if w["asset"] == acc.quote_asset:
                    cash_rem = Decimal(w["available"])

        dedupe = f"fill:{trade.fill_id}:{trade.client_order_id}"
        markup = keyboards.kb(
            [
                [
                    ("🖥 پنجره زنده", "lv:open"),
                    ("💰 عملکرد کل", "pf:summary"),
                ]
            ]
        )

        for chat_id in sorted(admin_ids):
            state = await ensure_chat_state(session, chat_id)
            if not state.instant_trade_alerts:
                continue
            # Render per chat so the fill timestamp honours that chat's
            # display-only timezone preference (engine time is untouched).
            body = reporter.render_fill_alert(
                trade,
                cash_remaining=cash_rem,
                equity_now=eq_now,
                quote_asset=quote_asset,
                display_tz=state.display_tz,
            )
            row = await enqueue_alert(
                session,
                chat_id=chat_id,
                dedupe_key=dedupe,
                category="fill",
                text_body=body,
                reply_markup=markup,
            )
            if row is not None:
                queued += 1
    return queued


async def collect_critical_alerts(
    session: AsyncSession,
    admin_ids: frozenset[int],
    *,
    now: datetime | None = None,
) -> int:
    now = now or datetime.now(UTC)
    queued = 0

    # 1. Quarantined datasets
    quarantined = list(
        (
            await session.execute(
                select(MarketDataset).where(MarketDataset.status == DatasetStatus.QUARANTINED.value)
            )
        )
        .scalars()
        .all()
    )
    for ds in quarantined:
        linked_plan_id = (
            await session.execute(
                select(PaperPlanLeg.plan_id).where(PaperPlanLeg.dataset_id == ds.id).limit(1)
            )
        ).scalar_one_or_none()
        dedupe = f"crit:quarantined:{ds.id}:{ds.content_revision}"
        for chat_id in sorted(admin_ids):
            # Timestamps render with THIS chat's display preference (display
            # only — stored alert text never feeds back into engine/DB time).
            chat_state = await ensure_chat_state(session, chat_id)
            text_body = (
                "🚨 <b>هشدار بحرانی سیستم: قرنطینه دیتاست</b>\n\n"
                f"دیتاست: <b>{esc(ds.name)}</b> (<code>{esc(ds.symbol)}</code> - {esc(ds.timeframe)})\n"
                f"وضعیت: {reason_label('dataset_quarantined')}\n"
                f"زمان تشخیص: <code>{fmt_ts(now, tz_mode=chat_state.display_tz)}</code>"
            )
            alert = await enqueue_alert(
                session,
                chat_id=chat_id,
                dedupe_key=dedupe,
                category="critical",
                text_body=text_body,
            )
            if alert is not None:
                alert.reply_markup = keyboards.alert_quick_actions_kb(
                    str(alert.id),
                    str(linked_plan_id) if linked_plan_id else None,
                )
                queued += 1

    # 2. Critical DecisionRecord rejections (drawdown_halt, daily_loss_halt, stale_quote, dataset_quarantined)
    crit_records = list(
        (
            await session.execute(
                select(DecisionRecord)
                .where(
                    DecisionRecord.environment == Environment.PAPER.value,
                    DecisionRecord.reason.in_(sorted(CRITICAL_REASONS)),
                )
                .order_by(DecisionRecord.created_at.desc())
                .limit(25)
            )
        )
        .scalars()
        .all()
    )
    for rec in crit_records:
        plan_row = (
            await session.execute(
                select(PaperPlan)
                .where(PaperPlan.account_id == rec.account_id)
                .order_by(PaperPlan.updated_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        sym = rec.payload.get("symbol", "—")
        dedupe = f"crit:decision:{rec.id}"
        for chat_id in sorted(admin_ids):
            chat_state = await ensure_chat_state(session, chat_id)
            text_body = (
                "🚨 <b>هشدار بحرانی سیستم معاملاتی (PAPER)</b>\n\n"
                f"علت: <b>{reason_label(rec.reason)}</b>\n"
                f"نماد مرتبط: <code>{esc(sym)}</code>\n"
                f"پلن مرتبط: <b>{esc(plan_row.name) if plan_row else '—'}</b>\n"
                f"زمان ثبت: <code>{fmt_ts(rec.created_at, tz_mode=chat_state.display_tz)}</code>"
            )
            alert = await enqueue_alert(
                session,
                chat_id=chat_id,
                dedupe_key=dedupe,
                category="critical",
                text_body=text_body,
            )
            if alert is not None:
                alert.reply_markup = keyboards.alert_quick_actions_kb(
                    str(alert.id),
                    str(plan_row.id) if plan_row else None,
                )
                queued += 1

    # 3. Running plan with stale live quote
    running_legs = (
        await session.execute(
            select(PaperPlan, PaperPlanLeg, SimulationAccount)
            .join(PaperPlanLeg, PaperPlanLeg.plan_id == PaperPlan.id)
            .join(SimulationAccount, SimulationAccount.id == PaperPlan.account_id)
            .where(PaperPlan.status == PlanStatus.RUNNING.value)
        )
    ).all()
    slot_15m = now.replace(minute=(now.minute // 15) * 15, second=0, microsecond=0)
    for plan, leg, acc in running_legs:
        quote = await session.get(LiveQuote, (acc.exchange_code, leg.symbol))
        if quote is None:
            continue
        age = int((now - quote.as_of).total_seconds())
        if age > MAX_QUOTE_AGE_SECONDS * 3:
            dedupe = f"crit:stale_quote:{plan.id}:{leg.symbol}:{slot_15m.isoformat()}"
            for chat_id in sorted(admin_ids):
                chat_state = await ensure_chat_state(session, chat_id)
                text_body = (
                    "🚨 <b>هشدار بحرانی: توقف/کهنگی فید قیمت</b>\n\n"
                    f"نماد: <b>{esc(leg.symbol)}</b> ({esc(acc.exchange_code)})\n"
                    f"پلن فعال: <b>{esc(plan.name)}</b>\n"
                    f"تأخیر قیمت: <code>{age}</code> ثانیه\n"
                    f"آخرین قیمت ثبت‌شده: <code>{fmt_ts(quote.as_of, tz_mode=chat_state.display_tz)}</code>"
                )
                alert = await enqueue_alert(
                    session,
                    chat_id=chat_id,
                    dedupe_key=dedupe,
                    category="critical",
                    text_body=text_body,
                )
                if alert is not None:
                    alert.reply_markup = keyboards.alert_quick_actions_kb(
                        str(alert.id),
                        str(plan.id),
                    )
                    queued += 1

    return queued


async def collect_daily_equity_marks(
    session: AsyncSession,
    admin_ids: frozenset[int],
) -> int:
    marks = (
        await session.execute(
            select(AccountEquityMark, SimulationAccount)
            .join(SimulationAccount, SimulationAccount.id == AccountEquityMark.account_id)
            .where(SimulationAccount.environment == Environment.PAPER.value)
            .order_by(AccountEquityMark.day.desc())
            .limit(10)
        )
    ).all()
    queued = 0
    for mark, acc in marks:
        dedupe = f"equity_mark:{acc.id}:{mark.day.isoformat()}"
        diff = mark.last_equity - mark.open_equity
        q = esc(acc.quote_asset)
        body = (
            f"📅 <b>ثبت وضعیت روزانه سرمایه ({esc(acc.name)})</b>\n"
            f"تاریخ: <code>{mark.day.isoformat()}</code>\n"
            f"سرمایه شروع روز: <code>{fmt_decimal(mark.open_equity)}</code> {q}\n"
            f"سقف روزانه: <code>{fmt_decimal(mark.high_equity)}</code> {q}\n"
            f"سرمایه فعلی: <code>{fmt_decimal(mark.last_equity)}</code> {q}\n"
            f"تغییر روزانه: <code>{fmt_decimal(diff, signed=True)}</code> {q}"
        )
        for chat_id in sorted(admin_ids):
            row = await enqueue_alert(
                session,
                chat_id=chat_id,
                dedupe_key=dedupe,
                category="daily_equity",
                text_body=body,
            )
            if row is not None:
                queued += 1
    return queued


def report_slot(now: datetime, interval_minutes: int, start_time: str) -> datetime:
    """Most recent periodic-report boundary at or before `now` (UTC).

    Boundaries = anchor + k * interval where the anchor is the latest
    occurrence of the chat's `start_time` (HH:MM, UTC) not after `now`.
    Defaults (interval=5 minutes, start=00:00) reproduce the historical
    5-minute grid exactly — 00:00 UTC is epoch-aligned — so existing chats
    keep their cadence after this setting ships.

    REPORT-ONLY: this schedules Telegram messages; it never changes engine
    or candle time (UTC by contract), the trading cycle, guards or PAPER
    execution. The menu renders a Tehran conversion per chat preference.
    """
    interval_seconds = max(1, min(int(interval_minutes), 10080)) * 60
    try:
        hour_s, minute_s = str(start_time).split(":")
        hour, minute = int(hour_s), int(minute_s)
    except (ValueError, AttributeError):
        hour, minute = 0, 0
    anchor = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if anchor > now:
        anchor -= timedelta(days=1)
    elapsed = int((now - anchor).total_seconds())
    return anchor + timedelta(seconds=(elapsed // interval_seconds) * interval_seconds)


async def _report_events(
    session: AsyncSession, since: datetime, until: datetime
) -> list[tuple[datetime, str]]:
    """Trade changes / critical alerts / errors in the window `(since, until]`.

    The upper bound is the due slot itself, so an event is reported by
    exactly one window — never twice. Feeds the "events" content: the caller
    enqueues only when the list is non-empty, so silence never produces a
    duplicate message.
    """
    decisions = (
        (
            await session.execute(
                select(DecisionRecord)
                .where(
                    DecisionRecord.created_at > since,
                    DecisionRecord.created_at <= until,
                    or_(
                        DecisionRecord.outcome.in_(("rejected", "blocked")),
                        DecisionRecord.kind.in_(("stop_loss", "take_profit")),
                    ),
                )
                .order_by(DecisionRecord.created_at.desc())
                .limit(8)
            )
        )
        .scalars()
        .all()
    )
    alerts = (
        (
            await session.execute(
                select(SentAlert)
                .where(
                    SentAlert.created_at > since,
                    SentAlert.created_at <= until,
                    SentAlert.category.in_(("critical", "error")),
                )
                .order_by(SentAlert.created_at.desc())
                .limit(8)
            )
        )
        .scalars()
        .all()
    )
    events: list[tuple[datetime, str]] = []
    for d in decisions:
        payload = d.payload or {}
        symbol = str(payload.get("symbol") or "")
        reason = str(payload.get("reason") or payload.get("signal") or "-")
        title = f"تصمیم: {esc(str(d.kind))} → {esc(str(d.outcome))}"
        if symbol:
            title += f" ({esc(symbol)})"
        events.append((d.created_at, f"{title}: <code>{esc(reason)}</code>"))
    for a in alerts:
        plain = re.sub(r"<[^>]+>", " ", a.text_body or "")
        plain = " ".join(plain.split())[:120]
        events.append((a.created_at, f"هشدار {esc(a.category)}: {esc(plain)}"))
    events.sort(key=lambda item: item[0], reverse=True)
    return events[:10]


async def collect_5m_watchlist_report(
    session: AsyncSession,
    admin_ids: frozenset[int],
    *,
    now: datetime | None = None,
) -> int:
    """Enqueue the periodic (default 5-minute, now configurable) watchlist report.

    Per chat the schedule is `report_slot()` (interval + HH:MM loop start),
    the message body is `state.report_content` (all signals / only new BUY-SELL
    signals / trade summary / change-alert-error events with no duplicate in
    silence) and `report_5m_mode == 'signals_only'` filters sends on top.
    `report_paused` freezes the schedule (the resume path re-anchors).

    REPORT-ONLY by contract: writes only `live_window_state` report fields and
    the `sent_alerts` outbox — never the trading cycle, candle ingestion,
    guards or PAPER execution. A gated slot still advances `last_5m_slot`
    (dedupe `scan5m:<slot>`) so it can never re-fire; interval / loop-start /
    pause changes re-anchor (`last_5m_slot=None`) so no burst is ever sent.
    """
    now = now or datetime.now(UTC)
    queued = 0

    # (state, previous slot, due slot): prev_slot is the "since" cutoff for
    # events/new-trades content and where the schedule last fired.
    due: list[tuple[LiveWindowState, datetime, datetime]] = []
    for chat_id in sorted(admin_ids):
        state = await ensure_chat_state(session, chat_id)
        if state.report_paused:
            continue
        slot = report_slot(now, state.report_interval_minutes, state.report_start_time)
        if state.last_5m_slot is None:
            # Clean initial boot: anchor `last_5m_slot` to current slot so the
            # bot starts cleanly and sends on the next boundary (Rule 10).
            state.last_5m_slot = slot
            continue
        if state.last_5m_slot < slot:
            due.append((state, state.last_5m_slot, slot))

    if not due:
        return 0

    # Expensive work (scan / trades / performance) is computed at most once
    # per tick and shared across chats; events are keyed by their cutoff.
    scan_cache: list[tuple[list[reporter.WatchlistScanRow], bool]] = []
    trades_cache: list[reporter.TradeEntry] | None = None
    snap_cache: list[Any] = []
    events_cache: dict[tuple[datetime, datetime], list[tuple[datetime, str]]] = {}

    async def _scan() -> tuple[list[reporter.WatchlistScanRow], bool]:
        if not scan_cache:
            scan_cache.append(await reporter.scan_watchlist(session, now=now))
        return scan_cache[0]

    async def _trades() -> list[reporter.TradeEntry]:
        nonlocal trades_cache
        if trades_cache is None:
            trades_cache = await reporter.fetch_trades(session, limit=10)
        return trades_cache

    async def _events(since: datetime, until: datetime) -> list[tuple[datetime, str]]:
        key = (since, until)
        if key not in events_cache:
            events_cache[key] = await _report_events(session, since, until)
        return events_cache[key]

    markup = keyboards.kb(
        [
            [("👁 مشاهده دیده‌بان", "wl:list"), ("⚡ بررسی مجدد", "wl:scan")],
        ]
    )

    for state, prev_slot, slot in due:
        # Advance FIRST: a content/mode-gated skip still consumes the slot,
        # so it can never re-fire later (Rule 10 preserved per chat).
        state.last_5m_slot = slot
        text: str | None = None
        if state.report_content == "new_signals":
            rows, has_signal = await _scan()
            if has_signal:
                text = reporter.render_5m_scan_report(
                    rows,
                    True,
                    only_actionable=True,
                    now=now,
                    display_tz=state.display_tz,
                )
        elif state.report_content == "trades":
            trades = await _trades()
            # "always" = every boundary while any trade exists; "signals_only"
            # = only when a new trade filled since the previous boundary.
            if trades and (state.report_5m_mode == "always" or any(t.filled_at > prev_slot for t in trades)):
                if not snap_cache:
                    snap_cache.append(await reporter.compute_performance(session))
                text = reporter.render_trade_summary_report(
                    trades,
                    snap_cache[0],
                    now=now,
                    display_tz=state.display_tz,
                )
        elif state.report_content == "events":
            events = await _events(prev_slot, slot)
            if events:
                text = reporter.render_events_report(events, now=now, display_tz=state.display_tz)
        else:
            # all_signals (and any legacy/unknown value): historical behaviour.
            rows, has_signal = await _scan()
            if state.report_5m_mode == "signals_only" and not has_signal:
                continue
            # Render per chat so timestamps follow that chat's display preference.
            text = reporter.render_5m_scan_report(
                rows, has_signal, compact_when_idle=True, now=now, display_tz=state.display_tz
            )
        if text is None:
            # Content/mode gate filtered this slot out: the slot already
            # advanced above, so silence stays silence (no duplicate later).
            continue
        dedupe = f"scan5m:{slot.isoformat()}"
        row = await enqueue_alert(
            session,
            chat_id=state.chat_id,
            dedupe_key=dedupe,
            category="watchlist_5m",
            text_body=text,
            reply_markup=markup,
        )
        if row is not None:
            queued += 1

    return queued


async def flush_outbox(
    session: AsyncSession,
    tg: TelegramClient,
    *,
    bot_token: str = "",
    batch_limit: int = 25,
) -> int:
    pending = list(
        (
            await session.execute(
                select(SentAlert)
                .where(SentAlert.status == "pending")
                .order_by(SentAlert.created_at.asc())
                .limit(batch_limit)
                .with_for_update(skip_locked=True)
            )
        )
        .scalars()
        .all()
    )
    sent_count = 0
    for alert in pending:
        try:
            res = await tg.send_message(
                alert.chat_id,
                alert.text_body,
                reply_markup=alert.reply_markup,
            )
            alert.status = "sent"
            alert.telegram_message_id = res.message_id
            alert.sent_at = datetime.now(UTC)
            alert.last_error = None
            sent_count += 1
        except TelegramTransportError as exc:
            safe_err = redact_secrets(exc.message, (bot_token,) if bot_token else ())[:500]
            alert.attempts += 1
            alert.last_error = safe_err
            log.warning(
                "alert delivery deferred id=%s chat=%s attempts=%d err=%s",
                alert.id,
                alert.chat_id,
                alert.attempts,
                safe_err,
            )
            state = await session.get(LiveWindowState, alert.chat_id)
            if state is not None:
                state.last_error_summary = safe_err
                state.last_error_at = datetime.now(UTC)
            # Stop flushing further messages in this cycle if network is down
            break
    return sent_count


async def refresh_active_live_windows(
    session: AsyncSession,
    tg: TelegramClient,
    *,
    min_interval_seconds: int = 15,
    bot_token: str = "",
    now: datetime | None = None,
) -> int:
    now = now or datetime.now(UTC)
    states = list(
        (
            await session.execute(
                select(LiveWindowState).where(
                    LiveWindowState.live_window_active.is_(True),
                    LiveWindowState.live_message_id.is_not(None),
                )
            )
        )
        .scalars()
        .all()
    )
    if not states:
        return 0

    updated = 0
    for state in states:
        if state.live_message_id is None:
            continue
        if (
            state.last_refreshed_at is not None
            and (now - state.last_refreshed_at).total_seconds() < min_interval_seconds
        ):
            continue
        # Render per chat: display-only timezone is a per-chat preference.
        # Hash excludes the timestamp line so a tz change alone never counts
        # as content churn — but tz:set clears last_rendered_hash so the next
        # refresh re-renders under the new mode.
        rendered = await reporter.render_live_window(session, now=now, display_tz=state.display_tz)
        stable_lines = [line for line in rendered.splitlines() if not line.startswith("🕒 آخرین بروزرسانی:")]
        digest = hashlib.sha256("\n".join(stable_lines).encode("utf-8")).hexdigest()
        if state.last_rendered_hash == digest:
            state.last_refreshed_at = now
            continue

        try:
            await tg.edit_message_text(
                state.chat_id,
                state.live_message_id,
                rendered,
                reply_markup=keyboards.live_window_inline_kb(),
            )
            state.last_rendered_hash = digest
            state.last_refreshed_at = now
            updated += 1
        except TelegramTransportError as exc:
            # The target may be media (an export document) or deleted:
            # fall back to a fresh message and REPOINT live_message_id so
            # the next refresh edits text again instead of failing on the
            # same id forever. last_error only records UNRECOVERED
            # failures, with the offending target id for diagnosis.
            edit_err = redact_secrets(exc.message, (bot_token,) if bot_token else ())
            try:
                res = await tg.send_message(
                    state.chat_id,
                    rendered,
                    reply_markup=keyboards.live_window_inline_kb(),
                )
            except TelegramTransportError as send_exc:
                safe_err = (
                    f"edit: {edit_err} | send: "
                    f"{redact_secrets(send_exc.message, (bot_token,) if bot_token else ())} "
                    f"[target={state.live_message_id}]"
                )[:500]
                log.warning("live window refresh failed chat=%s err=%s", state.chat_id, safe_err)
                state.last_error_summary = safe_err
                state.last_error_at = now
                # Push the unrecovered failure to this chat as well —
                # deduped per distinct error per day so a broken window
                # notifies once, not on every refresh tick.
                await enqueue_alert(
                    session,
                    chat_id=state.chat_id,
                    dedupe_key=(
                        f"worker_error:{now:%Y%m%d}:{hashlib.sha1(safe_err.encode('utf-8')).hexdigest()[:10]}"
                    ),
                    category="error",
                    text_body=f"⚠️ live window refresh failed\n{safe_err[:400]}",
                )
                continue
            log.warning(
                "live window edit of %s failed (%s); sent new message",
                state.live_message_id,
                edit_err,
            )
            state.live_message_id = res.message_id
            state.last_rendered_hash = digest
            state.last_refreshed_at = now
            updated += 1
    return updated
