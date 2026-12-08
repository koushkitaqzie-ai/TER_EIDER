"""Smart 20-coin universe, default 5-coin seeding, and fuzzy name/symbol lookup."""

import difflib
from dataclasses import dataclass
from typing import Final

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.bot import WatchlistItem
from app.models.feed import ExchangeInstrument
from app.models.market import MarketDataset


@dataclass(frozen=True)
class BaseCoinSpec:
    symbol: str
    base: str
    name_en: str
    name_fa: str
    aliases: tuple[str, ...] = ()


BASE_20_COINS: Final[tuple[BaseCoinSpec, ...]] = (
    BaseCoinSpec("BTC/USDT", "BTC", "bitcoin", "بیت‌کوین", ("xbt", "بیتکوین", "بیت کوین")),
    BaseCoinSpec("ETH/USDT", "ETH", "ethereum", "اتریوم", ("ether",)),
    BaseCoinSpec("SOL/USDT", "SOL", "solana", "سولانا", ()),
    BaseCoinSpec("BNB/USDT", "BNB", "bnb", "بی‌ان‌بی", ("binancecoin", "binance coin", "بی ان بی")),
    BaseCoinSpec("XRP/USDT", "XRP", "ripple", "ریپل", ()),
    BaseCoinSpec("ADA/USDT", "ADA", "cardano", "کاردانو", ()),
    BaseCoinSpec("DOGE/USDT", "DOGE", "dogecoin", "دوج‌کوین", ("دوج", "دوج کوین")),
    BaseCoinSpec("AVAX/USDT", "AVAX", "avalanche", "آوالانچ", ()),
    BaseCoinSpec("LINK/USDT", "LINK", "chainlink", "چین‌لینک", ("چین لینک",)),
    BaseCoinSpec("DOT/USDT", "DOT", "polkadot", "پولکادات", ()),
    BaseCoinSpec("TON/USDT", "TON", "toncoin", "تون‌کوین", ("ton", "تون", "تون کوین")),
    BaseCoinSpec("SUI/USDT", "SUI", "sui", "سویی", ()),
    BaseCoinSpec("TRX/USDT", "TRX", "tron", "ترون", ()),
    BaseCoinSpec("LTC/USDT", "LTC", "litecoin", "لایت‌کوین", ("لایت کوین",)),
    BaseCoinSpec("BCH/USDT", "BCH", "bitcoin cash", "بیت‌کوین کش", ("bitcoincash",)),
    BaseCoinSpec("NEAR/USDT", "NEAR", "near", "نیر", ("near protocol",)),
    BaseCoinSpec("APT/USDT", "APT", "aptos", "آپتوس", ()),
    BaseCoinSpec("UNI/USDT", "UNI", "uniswap", "یونی‌سواپ", ("یونی سواپ",)),
    BaseCoinSpec("ATOM/USDT", "ATOM", "cosmos", "کازماس", ()),
    BaseCoinSpec("FIL/USDT", "FIL", "filecoin", "فایل‌کوین", ("فایل کوین",)),
)

DEFAULT_5_SYMBOLS: Final[tuple[str, ...]] = tuple(c.symbol for c in BASE_20_COINS[:5])
BASE_BY_SYMBOL: Final[dict[str, BaseCoinSpec]] = {c.symbol: c for c in BASE_20_COINS}


@dataclass(frozen=True)
class SymbolResolution:
    matched_symbol: str | None
    suggestions: list[str]
    supported_in_market: bool


def _clean_query(raw: str) -> str:
    cleaned = raw.strip().lower()
    for ch in ("-", "_", " "):
        cleaned = cleaned.replace(ch, " ")
    return " ".join(cleaned.split())


async def ensure_default_watchlist(session: AsyncSession) -> list[WatchlistItem]:
    """Seed the initial 5 default coins only if `watchlist_items` is completely empty."""
    count = (await session.execute(select(func.count()).select_from(WatchlistItem))).scalar_one()
    if count == 0:
        for idx, coin in enumerate(BASE_20_COINS[:5], start=1):
            session.add(
                WatchlistItem(
                    symbol=coin.symbol,
                    base_asset=coin.base,
                    quote_asset="USDT",
                    exchange_code="binance",
                    status="active",
                    is_default=True,
                    display_order=idx,
                )
            )
        await session.flush()

    return list(
        (
            await session.execute(
                select(WatchlistItem).order_by(WatchlistItem.display_order, WatchlistItem.symbol)
            )
        )
        .scalars()
        .all()
    )


async def resolve_symbol_input(session: AsyncSession, raw_input: str) -> SymbolResolution:
    """Normalise user input (`solana`, `SOL`, `SOL/USDT`) against the 20 base
    coins and any synced `ExchangeInstrument` / `MarketDataset` in the database.
    """
    q = _clean_query(raw_input)
    if not q:
        return SymbolResolution(None, [c.symbol for c in BASE_20_COINS[:5]], False)

    upper_compact = raw_input.strip().upper().replace("-", "/").replace("_", "/").replace(" ", "")
    candidate_symbol: str | None = None

    # 1. Direct match against BASE_20_COINS (symbol, base, English/Persian names, aliases)
    for coin in BASE_20_COINS:
        if upper_compact in {coin.symbol, coin.base, coin.symbol.replace("/", "")}:
            candidate_symbol = coin.symbol
            break
        if q in {coin.name_en, coin.name_fa} or q in {a.lower() for a in coin.aliases}:
            candidate_symbol = coin.symbol
            break

    # 2. Check database ExchangeInstrument / MarketDataset symbols
    db_symbols = set(
        (
            await session.execute(
                select(ExchangeInstrument.symbol_internal).where(ExchangeInstrument.is_tradable.is_(True))
            )
        )
        .scalars()
        .all()
    )
    db_symbols.update((await session.execute(select(MarketDataset.symbol).distinct())).scalars().all())

    if candidate_symbol is None:
        if "/" in upper_compact and upper_compact in db_symbols:
            candidate_symbol = upper_compact
        elif f"{upper_compact}/USDT" in db_symbols:
            candidate_symbol = f"{upper_compact}/USDT"
        elif f"{upper_compact}/USD" in db_symbols:
            candidate_symbol = f"{upper_compact}/USD"

    if candidate_symbol is not None:
        in_market = (candidate_symbol in BASE_BY_SYMBOL) or (candidate_symbol in db_symbols)
        return SymbolResolution(candidate_symbol, [], in_market)

    # 3. Ambiguous or misspelled -> suggest closest symbols
    searchable: dict[str, str] = {}
    for coin in BASE_20_COINS:
        searchable[coin.symbol.lower()] = coin.symbol
        searchable[coin.base.lower()] = coin.symbol
        searchable[coin.name_en.lower()] = coin.symbol
        searchable[coin.name_fa] = coin.symbol
        for alias in coin.aliases:
            searchable[alias.lower()] = coin.symbol
    for sym in sorted(db_symbols):
        searchable.setdefault(sym.lower(), sym)
        searchable.setdefault(sym.split("/")[0].lower(), sym)

    close_keys = difflib.get_close_matches(q, list(searchable.keys()), n=6, cutoff=0.45)
    suggestions: list[str] = []
    for key in close_keys:
        sym = searchable[key]
        if sym not in suggestions:
            suggestions.append(sym)
    # Also substring match
    for key, sym in searchable.items():
        if (q in key or key in q) and sym not in suggestions:
            suggestions.append(sym)
        if len(suggestions) >= 5:
            break

    return SymbolResolution(None, suggestions[:5], False)


async def add_or_activate_symbol(
    session: AsyncSession,
    symbol: str,
    exchange_code: str = "binance",
) -> WatchlistItem:
    parts = symbol.upper().split("/")
    base = parts[0]
    quote = parts[1] if len(parts) > 1 else "USDT"
    normalized = f"{base}/{quote}"

    existing = (
        await session.execute(select(WatchlistItem).where(WatchlistItem.symbol == normalized))
    ).scalar_one_or_none()
    if existing is not None:
        existing.status = "active"
        await session.flush()
        return existing

    max_order = (await session.execute(select(func.max(WatchlistItem.display_order)))).scalar_one() or 0
    row = WatchlistItem(
        symbol=normalized,
        base_asset=base,
        quote_asset=quote,
        exchange_code=exchange_code,
        status="active",
        is_default=normalized in DEFAULT_5_SYMBOLS,
        display_order=int(max_order) + 1,
    )
    session.add(row)
    await session.flush()
    return row
