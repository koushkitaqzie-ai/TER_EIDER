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

BASE = "https://api.binance.com"


class BinanceAdapter(ExchangeAdapter):
    code = "binance"
    capabilities = AdapterCapabilities(frozenset({"1m", "5m", "15m", "30m", "1h", "4h", "1d"}), 1000, True)

    async def fetch_instruments(self) -> list[InstrumentInfo]:
        payload = (await self.client.get(f"{BASE}/api/v3/exchangeInfo", weight=20)).payload
        if not isinstance(payload, dict) or not isinstance(payload.get("symbols"), list):
            raise ExchangeResponseInvalid(self.code, "exchangeInfo shape")
        output = []
        for item in payload["symbols"]:
            filters = {row["filterType"]: row for row in item.get("filters", [])}
            price = filters.get("PRICE_FILTER", {})
            lot = filters.get("LOT_SIZE", {})
            notional = filters.get("NOTIONAL", filters.get("MIN_NOTIONAL", {}))
            output.append(
                InstrumentInfo(
                    symbol_internal=f"{item['baseAsset']}/{item['quoteAsset']}",
                    symbol_external=item["symbol"],
                    base_asset=item["baseAsset"],
                    quote_asset=item["quoteAsset"],
                    tick_size=decimal_value(price.get("tickSize"), "tickSize", self.code),
                    qty_step=decimal_value(lot.get("stepSize"), "stepSize", self.code),
                    min_qty=optional_decimal(lot.get("minQty"), "minQty", self.code),
                    min_notional=optional_decimal(notional.get("minNotional"), "minNotional", self.code),
                    is_tradable=item.get("status") == "TRADING",
                )
            )
        return output

    async def fetch_candles(self, symbol_external, timeframe, start, end):
        if timeframe not in self.capabilities.timeframes:
            raise ExchangeResponseInvalid(self.code, f"unsupported timeframe {timeframe}")
        params = {
            "symbol": symbol_external,
            "interval": timeframe,
            "limit": self.capabilities.max_candles_per_request,
        }
        if start:
            params["startTime"] = int(start.timestamp() * 1000)
        if end:
            params["endTime"] = int(end.timestamp() * 1000) - 1
        payload = (await self.client.get(f"{BASE}/api/v3/klines?{urlencode(params)}", weight=2)).payload
        if not isinstance(payload, list):
            raise ExchangeResponseInvalid(self.code, "klines is not a list")
        output = []
        for row in payload:
            if not isinstance(row, list) or len(row) < 6:
                raise ExchangeResponseInvalid(self.code, "invalid kline row")
            output.append(
                RawCandle(
                    datetime.fromtimestamp(int(row[0]) / 1000, tz=UTC),
                    decimal_value(row[1], "open", self.code),
                    decimal_value(row[2], "high", self.code),
                    decimal_value(row[3], "low", self.code),
                    decimal_value(row[4], "close", self.code),
                    decimal_value(row[5], "volume", self.code),
                )
            )
        return output

    async def fetch_quotes(self, symbols_external):
        now = datetime.now(UTC)
        output = []
        for symbol in symbols_external:
            payload = (
                await self.client.get(
                    f"{BASE}/api/v3/ticker/bookTicker?{urlencode({'symbol': symbol})}",
                    weight=2,
                )
            ).payload
            if not isinstance(payload, dict) or payload.get("symbol") != symbol:
                raise ExchangeResponseInvalid(self.code, f"wrong ticker for {symbol}")
            output.append(
                QuoteTick(
                    symbol,
                    decimal_value(payload["bidPrice"], "bid", self.code),
                    decimal_value(payload["askPrice"], "ask", self.code),
                    now,
                )
            )
        return output
