"""Submenu back buttons: every submenu returns to its parent menu, and the
return trip always travels through the resilient `_reply_or_edit` layer
(edit first, fresh send on failure) so a non-text or stale target message
can never swallow the press.
"""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.bot import handlers, keyboards
from app.bot.telegram_client import TelegramTransportError
from app.models.live import PaperPlan

ADMIN_ID = 900000042


class _Result:
    def __init__(self, message_id: int) -> None:
        self.message_id = message_id


class BackPressTg:
    """Telegram surface for dispatch tests; edits can be forced to fail."""

    def __init__(self, *, edit_fails: bool = False) -> None:
        self.edit_fails = edit_fails
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def answer_callback_query(self, callback_query_id: str, text: str | None = None) -> None:
        self.calls.append(("ack", {"id": callback_query_id, "text": text}))

    async def edit_message_text(self, chat_id: int, message_id: int, text: str, reply_markup=None):
        if self.edit_fails:
            raise TelegramTransportError("message can't be edited")
        self.calls.append(("edit", {"text": text, "reply_markup": reply_markup}))
        return _Result(message_id)

    async def send_message(self, chat_id: int, text: str, reply_markup=None):
        self.calls.append(("send", {"text": text, "reply_markup": reply_markup}))
        return _Result(9001)


def _buttons(markup: dict[str, Any]) -> list[tuple[str, str]]:
    return [(btn["text"], btn["callback_data"]) for row in markup["inline_keyboard"] for btn in row]


def _dummy_plan() -> PaperPlan:
    return PaperPlan(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        account_id=uuid.uuid4(),
        policy_id=uuid.uuid4(),
        name="PlanA",
        timeframe="1h",
        hypothesis="test hypothesis",
        stop_loss_pct=Decimal("2"),
        risk_per_trade_pct=Decimal("1"),
        status="running",
    )


def test_every_submenu_has_back_button_to_parent() -> None:
    """Each submenu keyboard exposes an explicit back to its parent menu."""
    router = handlers.build_router(frozenset({ADMIN_ID}))
    plan = _dummy_plan()
    cases: list[tuple[dict[str, Any], str]] = [
        # top-level menus -> main menu
        (keyboards.watch_menu_kb(), "nav:main"),
        (keyboards.live_menu_kb(True), "nav:main"),
        (keyboards.export_menu_kb("csv"), "nav:main"),
        (keyboards.perf_menu_kb(), "nav:main"),
        (keyboards.settings_menu_kb("always"), "nav:main"),
        # submenus -> the menu that opened them
        (keyboards.base20_kb({}, 0), "nav:watch"),
        (keyboards.watchlist_manage_kb([]), "nav:watch"),
        (keyboards.live_window_inline_kb(), "nav:live"),
        (keyboards.export_range_kb(), "nav:export"),
        (keyboards.export_format_kb("csv"), "nav:export"),
        (keyboards.plans_control_kb([plan]), "nav:perf"),
        # confirmation dialogs: the single decline path doubles as back
        (keyboards.confirm_plan_action_kb("pause", str(plan.id)), "pl:cancel"),
        (keyboards.wallet_reset_confirm_kb(), "wal:cancel"),
    ]
    for markup, parent_cb in cases:
        buttons = _buttons(markup)
        back = [(label, cb) for label, cb in buttons if cb == parent_cb]
        assert back, f"no back button to {parent_cb} in keyboard: {buttons}"
        assert "بازگشت" in back[0][0], f"back button to {parent_cb} not labelled بازگشت: {back[0][0]}"
        assert router.resolve_callback(parent_cb) is not None, f"back callback not routed: {parent_cb}"

    # The add-symbol prompt's secondary back (suggestions) also routes.
    assert router.resolve_callback("nav:watch") is not None


@pytest.mark.asyncio
async def test_prompt_screens_render_parent_back_button(test_engine) -> None:
    """Input prompts opened from a menu carry a back to THAT menu."""
    factory = async_sessionmaker(test_engine, expire_on_commit=False)
    router = handlers.build_router(frozenset({ADMIN_ID}))
    tg = BackPressTg()
    cases = [
        ("wl:add_prompt", "nav:watch"),
        ("ex:custom_prompt", "nav:export"),
        ("wal:ask", "nav:settings"),
    ]
    for index, (data, parent_cb) in enumerate(cases):
        async with factory() as session:
            async with session.begin():
                await router.dispatch(
                    session,
                    tg,
                    {
                        "update_id": 500 + index,
                        "callback_query": {
                            "id": f"cq-prompt-{index}",
                            "from": {"id": ADMIN_ID},
                            "message": {
                                "message_id": 70 + index,
                                "chat": {"id": ADMIN_ID, "type": "private"},
                            },
                            "data": data,
                        },
                    },
                )
        kind, payload = tg.calls[-1]
        assert kind == "edit", f"{data} should render via edit, got {kind}"
        buttons = _buttons(payload["reply_markup"])
        back = [(label, cb) for label, cb in buttons if cb == parent_cb]
        assert back, f"{data} missing back button to {parent_cb}: {buttons}"
        assert "بازگشت" in back[0][0]
        assert router.resolve_callback(parent_cb) is not None


@pytest.mark.asyncio
async def test_back_press_survives_edit_failure_via_fallback_send(test_engine) -> None:
    """A back press on an uneditable (non-text/old) message still lands."""
    factory = async_sessionmaker(test_engine, expire_on_commit=False)
    router = handlers.build_router(frozenset({ADMIN_ID}))
    tg = BackPressTg(edit_fails=True)

    # 1) The live window's new back button (nav:live) must fall back to a
    #    fresh send carrying the parent live menu.
    async with factory() as session:
        async with session.begin():
            await router.dispatch(
                session,
                tg,
                {
                    "update_id": 600,
                    "callback_query": {
                        "id": "cq-back-live",
                        "from": {"id": ADMIN_ID},
                        "message": {
                            "message_id": 77,
                            "chat": {"id": ADMIN_ID, "type": "private"},
                        },
                        "data": "nav:live",
                    },
                },
            )
    sends = [payload for kind, payload in tg.calls if kind == "send"]
    assert sends, "nav:live back press died without a fallback send"
    assert "بخش ۲" in sends[-1]["text"]
    live_buttons = _buttons(sends[-1]["reply_markup"])
    assert ("🖥 باز کردن پنجره زنده معاملات", "lv:open") in live_buttons
    assert any(cb == "nav:main" for _, cb in live_buttons)
    assert any(kind == "ack" for kind, _ in tg.calls)

    # 2) The relabelled confirm-dialog back (pl:cancel -> plans control)
    #    must take the same resilient path.
    async with factory() as session:
        async with session.begin():
            await router.dispatch(
                session,
                tg,
                {
                    "update_id": 601,
                    "callback_query": {
                        "id": "cq-back-plan",
                        "from": {"id": ADMIN_ID},
                        "message": {
                            "message_id": 78,
                            "chat": {"id": ADMIN_ID, "type": "private"},
                        },
                        "data": "pl:cancel",
                    },
                },
            )
    sends = [payload for kind, payload in tg.calls if kind == "send"]
    assert len(sends) >= 2, "pl:cancel back press died without a fallback send"
    assert "لغو شد" in sends[-1]["text"]
    plan_buttons = _buttons(sends[-1]["reply_markup"])
    assert any(cb == "nav:perf" for _, cb in plan_buttons)
