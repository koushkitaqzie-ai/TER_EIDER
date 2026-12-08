from decimal import Decimal

from app.services import indicators as ind

CLUSTER_CORRELATION_THRESHOLD = Decimal("0.70")


def clusters_from_closes(closes_by_symbol: dict[str, list[Decimal]], lookback: int) -> dict[str, str]:
    symbols = sorted(s for s, values in closes_by_symbol.items() if len(values) >= lookback)
    returns = {s: ind.log_returns(closes_by_symbol[s][-lookback:]) for s in symbols}
    parent = {s: s for s in symbols}

    def find(symbol: str) -> str:
        while parent[symbol] != symbol:
            parent[symbol] = parent[parent[symbol]]
            symbol = parent[symbol]
        return symbol

    for i, left in enumerate(symbols):
        for right in symbols[i + 1 :]:
            if ind.correlation(returns[left], returns[right]) >= CLUSTER_CORRELATION_THRESHOLD:
                root_left, root_right = find(left), find(right)
                if root_left != root_right:
                    parent[max(root_left, root_right)] = min(root_left, root_right)

    result = {s: find(s) for s in symbols}
    for symbol in closes_by_symbol:
        result.setdefault(symbol, symbol)
    return result
