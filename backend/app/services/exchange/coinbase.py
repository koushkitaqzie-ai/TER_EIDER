from datetime import UTC, datetime
from urllib.parse import urlencode

from app.core.errors import ExchangeResponseInvalid
from app.services.exchange.base import (
    AdapterCapabilities,
    ExchangeAdapter,
    InstrumentInfo,
    QuoteTick,
    RawCandle,
    decimal_value,
    optional_decimal,
)

BASE = "https://api.exchange.coinbase.com"
GRANULARITY = {"1m": 60, "5m": 300, "15m": 900, "1h": 3600, "4h": 14400, "1d": 86400}


class CoinbaseAdapter(ExchangeAdapter):
    code = "coinbase"
    capabilities = AdapterCapabilities(frozenset(GRANULARITY), 300, True)

    async def fetch_instruments(self):
        payload = (await self.client.get(f"{BASE}/products", weight=1)).payload
        if not isinstance(payload, list):
            raise ExchangeResponseInvalid(self.code, "products is not a list")
        output = []
        for item in payload:
            output.append(
                InstrumentInfo(
                    symbol_internal=f"{item['base_currency']}/{item['quote_currency']}",
                    symbol_external=item["id"],
                    base_asset=item["base_currency"],
                    quote_asset=item["quote_currency"],
                    tick_size=decimal_value(item["quote_increment"], "quote_increment", self.code),
                    qty_step=decimal_value(item["base_increment"], "base_increment", self.code),
                    min_qty=optional_decimal(item.get("base_min_size"), "base_min_size", self.code),
                    min_notional=optional_decimal(
                        item.get("min_market_funds"), "min_market_funds", self.code
                    ),
                    is_tradable=not bool(item.get("trading_disabled", False)),
                )
            )
        return output

    async def fetch_candles(self, symbol_external, timeframe, start, end):
        params = {"granularity": GRANULARITY[timeframe]}
        if start:
            params["start"] = start.isoformat()
        if end:
            params["end"] = end.isoformat()
        payload = (
            await self.client.get(
                f"{BASE}/products/{symbol_external}/candles?{urlencode(params)}",
                weight=1,
            )
        ).payload
        if not isinstance(payload, list):
            raise ExchangeResponseInvalid(self.code, "candles is not a list")
        output = []
        for row in payload:
            if not isinstance(row, list) or len(row) < 6:
                raise ExchangeResponseInvalid(self.code, "invalid candle row")
            output.append(
                RawCandle(
                    datetime.fromtimestamp(int(row[0]), tz=UTC),
                    decimal_value(row[3], "open", self.code),
                    decimal_value(row[2], "high", self.code),
                    decimal_value(row[1], "low", self.code),
                    decimal_value(row[4], "close", self.code),
                    decimal_value(row[5], "volume", self.code),
                )
            )
        return sorted(output, key=lambda row: row.ts)

    async def fetch_quotes(self, symbols_external):
        now = datetime.now(UTC)
        output = []
        for symbol in symbols_external:
            payload = (await self.client.get(f"{BASE}/products/{symbol}/book?level=1", weight=1)).payload
            if not isinstance(payload, dict):
                raise ExchangeResponseInvalid(self.code, f"book missing for {symbol}")
            output.append(
                QuoteTick(
                    symbol,
                    decimal_value(payload["bids"][0][0], "bid", self.code),
                    decimal_value(payload["asks"][0][0], "ask", self.code),
                    now,
                )
            )
        return output
