"""Unique, deterministic inline keyboards and callback paths for CTS v4.2.

Rule 6: Every button and `callback_data` has exactly one route and one action;
no duplicate or parallel callback paths exist for the same operation.
Rule 12: Internal DB identifiers (`plan_id`, `symbol`, `alert_id`) are used in
callback payloads — never mutable display labels.
"""

from typing import Any
from urllib.parse import quote, unquote

from app.bot.watchlist import BASE_20_COINS
from app.models.bot import WatchlistItem
from app.models.live import PaperPlan


def encode_sym(symbol: str) -> str:
    return quote(symbol, safe="")


def decode_sym(token: str) -> str:
    return unquote(token)


def kb(rows: list[list[tuple[str, str]]]) -> dict[str, Any]:
    return {
        "inline_keyboard": [
            [{"text": label, "callback_data": data} for label, data in row] for row in rows if row
        ]
    }


def main_menu_kb() -> dict[str, Any]:
    return kb(
        [
            [("📡 ۱. دیده‌بان و سیگنال‌ها", "nav:watch")],
            [("📊 ۲. معاملات زنده و پنجره زنده", "nav:live")],
            [("📁 ۳. خروجی و گزارش‌ها", "nav:export")],
            [("💰 ۴. سوددهی و وضعیت پلن‌ها", "nav:perf")],
            [("⚙️ ۵. تنظیمات و هشدارها", "nav:settings")],
        ]
    )


def watch_menu_kb() -> dict[str, Any]:
    return kb(
        [
            [("👁 نمایش دیده‌بان فعلی", "wl:list"), ("⚡ بررسی آنی همین لحظه", "wl:scan")],
            [("➕ افزودن ارز با نام", "wl:add_prompt"), ("📋 فهرست ۲۰ ارز مبنا", "wl:base20:0")],
            [("⏸ حذف یا مکث ارز", "wl:manage")],
            [("🏠 بازگشت به منوی اصلی", "nav:main")],
        ]
    )


def base20_kb(existing_by_symbol: dict[str, str], page: int = 0) -> dict[str, Any]:
    per_page = 10
    start = page * per_page
    subset = BASE_20_COINS[start : start + per_page]
    rows: list[list[tuple[str, str]]] = []
    pair_row: list[tuple[str, str]] = []
    for coin in subset:
        st = existing_by_symbol.get(coin.symbol)
        badge = "✅" if st == "active" else ("⏸" if st == "paused" else "➕")
        pair_row.append((f"{badge} {coin.symbol}", f"wl:pick:{encode_sym(coin.symbol)}"))
        if len(pair_row) == 2:
            rows.append(pair_row)
            pair_row = []
    if pair_row:
        rows.append(pair_row)

    pager: list[tuple[str, str]] = []
    if page > 0:
        pager.append(("◀️ ۱۰ ارز قبلی", f"wl:base20:{page - 1}"))
    if start + per_page < len(BASE_20_COINS):
        pager.append(("۱۰ ارز بعدی ▶️", f"wl:base20:{page + 1}"))
    if pager:
        rows.append(pager)

    rows.append([("🔙 بازگشت به دیده‌بان", "nav:watch")])
    return kb(rows)


def watchlist_manage_kb(items: list[WatchlistItem]) -> dict[str, Any]:
    rows: list[list[tuple[str, str]]] = []
    for item in items:
        sym_tok = encode_sym(item.symbol)
        toggle_lbl = (
            f"⏸ مکث {item.base_asset}" if item.status == "active" else f"▶️ فعال‌سازی {item.base_asset}"
        )
        rows.append(
            [
                (toggle_lbl, f"wl:toggle:{sym_tok}"),
                (f"🗑 حذف {item.base_asset}", f"wl:remove:{sym_tok}"),
            ]
        )
    rows.append([("🔙 بازگشت به دیده‌بان", "nav:watch")])
    return kb(rows)


def suggestions_kb(suggestions: list[str]) -> dict[str, Any]:
    rows: list[list[tuple[str, str]]] = [
        [(f"➕ افزودن {sym}", f"wl:pick:{encode_sym(sym)}")] for sym in suggestions
    ]
    rows.append([("❌ انصراف", "input:cancel"), ("🔙 دیده‌بان", "nav:watch")])
    return kb(rows)


def live_menu_kb(instant_enabled: bool) -> dict[str, Any]:
    toggle_text = "🔕 خاموش کردن پیام‌های لحظه‌ای" if instant_enabled else "🔔 روشن کردن پیام‌های لحظه‌ای"
    return kb(
        [
            [("🖥 باز کردن پنجره زنده معاملات", "lv:open")],
            [("🔄 به‌روزرسانی لحظه‌ای پنجره", "lv:refresh")],
            [("🧾 آخرین معاملات ثبت‌شده", "lv:recent")],
            [(toggle_text, "lv:toggle_instant")],
            [("🏠 بازگشت به منوی اصلی", "nav:main")],
        ]
    )


def live_window_inline_kb() -> dict[str, Any]:
    return kb(
        [
            [("🔄 به‌روزرسانی آنی", "lv:refresh"), ("📤 خروجی زنده", "ex:live")],
            [("💰 وضعیت پلن‌ها", "pf:plans"), ("🏠 منوی اصلی", "nav:main")],
            # Back to the parent menu of this window (Menu 2). Rendered by
            # both cb_lv_open and the monitor refresh, so the button stays
            # consistent; navigation travels via nav:live -> _reply_or_edit.
            [("⬅️ بازگشت به منوی معاملات", "nav:live")],
        ]
    )


def export_menu_kb(current_format: str) -> dict[str, Any]:
    fmt_badge = {"csv": "CSV", "json": "JSON", "text": "متن"}.get(current_format, "CSV")
    return kb(
        [
            [("⚡ خروجی معاملات زنده", "ex:live")],
            [("🕒 خروجی بازه زمانی دلخواه", "ex:range_menu")],
            [(f"📄 انتخاب فرمت (فعلی: {fmt_badge})", "ex:fmt_menu")],
            [("🚫 گزارش دلایل رد شدن سیگنال‌ها", "ex:rejects")],
            [("🏠 بازگشت به منوی اصلی", "nav:main")],
        ]
    )


def export_range_kb() -> dict[str, Any]:
    return kb(
        [
            [("⏱ ۱ ساعت اخیر", "ex:preset:1h"), ("🕓 ۲۴ ساعت اخیر", "ex:preset:24h")],
            [("📅 امروز (UTC)", "ex:preset:today"), ("🗓 ۷ روز اخیر", "ex:preset:7d")],
            [("✍️ بازه دستی (تاریخ و ساعت دلخواه)", "ex:custom_prompt")],
            [("🔙 بازگشت به خروجی‌ها", "nav:export")],
        ]
    )


def export_format_kb(current_format: str) -> dict[str, Any]:
    def mark(code: str, title: str) -> tuple[str, str]:
        prefix = "✅ " if current_format == code else ""
        return (f"{prefix}{title}", f"ex:set_fmt:{code}")

    return kb(
        [
            [mark("csv", "CSV"), mark("json", "JSON"), mark("text", "خلاصه متنی")],
            [("🔙 بازگشت به خروجی‌ها", "nav:export")],
        ]
    )


def perf_menu_kb() -> dict[str, Any]:
    return kb(
        [
            [("📈 خلاصه سود و زیان (Net PnL)", "pf:summary")],
            [("🧭 عملکرد به تفکیک افق و ارز", "pf:breakdown")],
            [("📋 وضعیت پلن‌های آزمایشی", "pf:plans")],
            [("🛡 کنترل ایمن پلن (با تأیید)", "pf:control")],
            [("🏠 بازگشت به منوی اصلی", "nav:main")],
        ]
    )


def plans_control_kb(plans: list[PaperPlan]) -> dict[str, Any]:
    rows: list[list[tuple[str, str]]] = []
    for plan in plans:
        pid = str(plan.id)
        plan_buttons: list[tuple[str, str]] = []
        if plan.status in {"draft", "paused"}:
            plan_buttons.append((f"▶️ شروع {plan.name[:16]}", f"pl:ask:run:{pid}"))
        if plan.status in {"running", "halted"}:
            plan_buttons.append((f"⏸ توقف موقت {plan.name[:14]}", f"pl:ask:pause:{pid}"))
        if plan.status != "stopped":
            plan_buttons.append((f"⏹ توقف کامل {plan.name[:14]}", f"pl:ask:stop:{pid}"))
        if plan_buttons:
            rows.append(plan_buttons[:2])
            if len(plan_buttons) > 2:
                rows.append(plan_buttons[2:])
        rows.append([(f"📊 گزارش عملکرد {plan.name[:20]}", f"pl:perf:{pid}")])
    rows.append([("🔙 بازگشت به سوددهی و پلن‌ها", "nav:perf")])
    return kb(rows)


def confirm_plan_action_kb(action: str, plan_id: str) -> dict[str, Any]:
    # pl:cancel is the single path for declining AND returning: it renders
    # the parent plans-control menu through _reply_or_edit (Rule 6: one
    # button, one route — the label now says "back" explicitly).
    return kb(
        [
            [
                ("✅ تأیید نهایی", f"pl:do:{action}:{plan_id}"),
                ("⬅️ بازگشت (انصراف)", "pl:cancel"),
            ]
        ]
    )


def alert_quick_actions_kb(alert_id: str, plan_id: str | None = None) -> dict[str, Any]:
    row1: list[tuple[str, str]] = [("🔍 مشاهده جزئیات", f"al:detail:{alert_id}")]
    if plan_id:
        row1.append(("⏸ توقف موقت پلن", f"pl:ask:pause:{plan_id}"))
    row2: list[tuple[str, str]] = [("🔕 نادیده گرفتن این هشدار", f"al:ack:{alert_id}")]
    if plan_id:
        row2.append(("📊 عملکرد پلن", f"pl:perf:{plan_id}"))
    return kb([row1, row2])


def settings_menu_kb(_report_5m_mode: str) -> dict[str, Any]:
    return kb(
        [
            [("⏱️ تنظیمات گزارش دوره‌ای / ۵ دقیقه‌ای", "st:report")],
            [("🕐 تاریخ / منطقه زمانی نمایش", "tz:menu")],
            [("🚨 وضعیت هشدارهای بحرانی", "st:alerts")],
            [("🔄 ریست کیف پول آزمایشی", "wal:ask")],
            [("🩺 سلامت اتصال و وضعیت ایمنی", "st:health")],
            [("🏠 بازگشت به منوی اصلی", "nav:main")],
        ]
    )


def settings_datetime_kb(display_tz: str) -> dict[str, Any]:
    """Date/timezone display submenu: three RENDER-only modes + back.

    The active mode carries a ✅; every option is an explicit callback and the
    back row returns to the parent settings menu via nav:settings
    (rendered through the resilient _reply_or_edit layer).
    """

    def opt(label: str, mode: str) -> tuple[str, str]:
        mark = "✅ " if display_tz == mode else ""
        return (f"{mark}{label}", f"tz:set:{mode}")

    return kb(
        [
            [opt("فقط UTC", "utc")],
            [opt("فقط تهران (Asia/Tehran)", "tehran")],
            [opt("هر دو (UTC و تهران کنار هم)", "both")],
            [("⬅️ بازگشت به تنظیمات", "nav:settings")],
        ]
    )


def settings_report_kb(state: Any) -> dict[str, Any]:
    """Periodic-report submenu: send mode, pause/resume, interval, loop start,
    four content options (✅ on the active one), reset and back to settings.

    Every control is an explicit callback (Rule 6); the back row returns to
    the parent settings menu via nav:settings through _reply_or_edit.
    """

    def opt(label: str, mode: str) -> tuple[str, str]:
        mark = "✅ " if state.report_content == mode else ""
        return (f"{mark}{label}", f"st:report:content:{mode}")

    mode_lbl = "ارسال دوره‌ای" if state.report_5m_mode == "always" else "فقط هنگام سیگنال/تغییر"
    pause_lbl = "▶️ ادامه ارسال گزارش" if state.report_paused else "⏸ توقف گزارش"
    return kb(
        [
            [(f"🔄 حالت ارسال: {mode_lbl}", "st:report:mode")],
            [(pause_lbl, "st:report:pause")],
            [(f"⏱ بازه: {state.report_interval_minutes} دقیقه", "st:report:interval")],
            [(f"🕐 ساعت شروع حلقه: {state.report_start_time} UTC", "st:report:start")],
            [opt("همهٔ سیگنال‌ها (وضعیت فعلی)", "all_signals")],
            [opt("فقط سیگنال‌های جدید", "new_signals")],
            [opt("فقط گزارش خلاصهٔ ترید", "trades")],
            [opt("تغییرات/هشدارها/خطاها", "events")],
            [("♻️ بازنشانی پیش‌فرض", "st:report:reset")],
            [("⬅️ بازگشت به تنظیمات", "nav:settings")],
        ]
    )


def wallet_reset_confirm_kb() -> dict[str, Any]:
    # wal:cancel returns to the parent settings menu via _reply_or_edit;
    # one button, one route (Rule 6), labelled as an explicit back.
    return kb(
        [
            [("✅ تأیید نهایی ریست", "wal:do"), ("⬅️ بازگشت (انصراف)", "wal:cancel")],
        ]
    )
