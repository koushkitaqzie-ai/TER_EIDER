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

BASE = "https://api.kraken.com"
INTERVALS = {"1m": 1, "5m": 5, "15m": 15, "30m": 30, "1h": 60, "4h": 240, "1d": 1440}


def _unalias(asset: str) -> str:
    return {"XBT": "BTC", "XDG": "DOGE"}.get(asset, asset)


class KrakenAdapter(ExchangeAdapter):
    code = "kraken"
    capabilities = AdapterCapabilities(frozenset(INTERVALS), 720, False)

    def __init__(self, client) -> None:
        super().__init__(client)
        self._ticker_key_to_external: dict[str, str] = {}

    @staticmethod
    def _unwrap(payload):
        if not isinstance(payload, dict) or payload.get("error"):
            raise ExchangeResponseInvalid("kraken", f"API error: {payload}")
        result = payload.get("result")
        if not isinstance(result, dict):
            raise ExchangeResponseInvalid("kraken", "missing result")
        return result

    async def fetch_instruments(self):
        result = self._unwrap((await self.client.get(f"{BASE}/0/public/AssetPairs", weight=2)).payload)
        output = []
        for external, item in result.items():
            wsname = item.get("wsname")
            if not isinstance(wsname, str) or "/" not in wsname:
                continue
            base, quote = (_unalias(part.upper()) for part in wsname.split("/", 1))
            self._ticker_key_to_external[external] = external
            alt = item.get("altname")
            if isinstance(alt, str):
                self._ticker_key_to_external[alt] = external
            output.append(
                InstrumentInfo(
                    symbol_internal=f"{base}/{quote}",
                    symbol_external=external,
                    base_asset=base,
                    quote_asset=quote,
                    tick_size=decimal_value(f"1e-{int(item.get('pair_decimals', 8))}", "tick", self.code),
                    qty_step=decimal_value(f"1e-{int(item.get('lot_decimals', 8))}", "step", self.code),
                    min_qty=optional_decimal(item.get("ordermin"), "ordermin", self.code),
                    min_notional=optional_decimal(item.get("costmin"), "costmin", self.code),
                    is_tradable=item.get("status", "online") == "online",
                )
            )
        return output

    async def fetch_candles(self, symbol_external, timeframe, start, end):
        params = {"pair": symbol_external, "interval": INTERVALS[timeframe]}
        if start:
            params["since"] = int(start.timestamp())
        result = self._unwrap(
            (await self.client.get(f"{BASE}/0/public/OHLC?{urlencode(params)}", weight=1)).payload
        )
        rows = next((value for key, value in result.items() if key != "last"), None)
        if not isinstance(rows, list):
            raise ExchangeResponseInvalid(self.code, "OHLC rows missing")
        output = []
        for row in rows:
            output.append(
                RawCandle(
                    datetime.fromtimestamp(int(row[0]), tz=UTC),
                    decimal_value(row[1], "open", self.code),
                    decimal_value(row[2], "high", self.code),
                    decimal_value(row[3], "low", self.code),
                    decimal_value(row[4], "close", self.code),
                    decimal_value(row[6], "volume", self.code),
                )
            )
        return output

    async def fetch_quotes(self, symbols_external):
        if not self._ticker_key_to_external:
            await self.fetch_instruments()
        result = self._unwrap(
            (
                await self.client.get(
                    f"{BASE}/0/public/Ticker?{urlencode({'pair': ','.join(symbols_external)})}",
                    weight=1,
                )
            ).payload
        )
        wanted = set(symbols_external)
        now = datetime.now(UTC)
        output = []
        for key, item in result.items():
            external = key if key in wanted else self._ticker_key_to_external.get(key)
            if external not in wanted:
                raise ExchangeResponseInvalid(self.code, f"unrequested ticker pair {key}")
            output.append(
                QuoteTick(
                    external,
                    decimal_value(item["b"][0], "bid", self.code),
                    decimal_value(item["a"][0], "ask", self.code),
                    now,
                )
            )
        return output
