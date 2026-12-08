"""Rule 3: the environment is a property of the account row, never a field in a
request body. Nothing here reads user input."""

from app.core.constants import IMPLEMENTED_ENVIRONMENTS, LIVE_TRADING_SUPPORTED, Environment
from app.core.errors import EnvironmentNotSupported

NETWORK_ENVIRONMENTS = frozenset({Environment.PAPER, Environment.TESTNET, Environment.LIVE})
SIMULATED_MONEY = frozenset({Environment.DEMO, Environment.BACKTEST, Environment.PAPER, Environment.TESTNET})


def resolve(raw: str) -> Environment:
    try:
        env = Environment(raw)
    except ValueError as exc:
        raise EnvironmentNotSupported(raw) from exc
    if env is Environment.LIVE and not LIVE_TRADING_SUPPORTED:
        raise EnvironmentNotSupported(raw)
    if env not in IMPLEMENTED_ENVIRONMENTS:
        raise EnvironmentNotSupported(raw)
    return env


def uses_real_money(env: Environment) -> bool:
    return env not in SIMULATED_MONEY


def needs_network(env: Environment) -> bool:
    return env in NETWORK_ENVIRONMENTS


def assert_no_real_money(env: Environment) -> None:
    if uses_real_money(env):
        raise EnvironmentNotSupported(env.value)
