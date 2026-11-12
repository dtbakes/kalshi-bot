"""Kalshi fees and stake sizing (fractional Kelly with hard caps).

Each contract costs `price` dollars and pays $1 if it wins.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

TAKER_FEE_RATE = 0.07  # check kalshi.com/fee-schedule; a few series use a different rate


def order_fee(contracts: int, price: float, rate: float = TAKER_FEE_RATE) -> float:
    """Kalshi's taker fee for a whole order: rate x contracts x P x (1 - P), rounded UP
    to the next cent once per order (not per contract)."""
    raw = rate * contracts * price * (1 - price)
    return math.ceil(round(raw * 100, 6)) / 100


def fee_per_contract(price: float, rate: float = TAKER_FEE_RATE) -> float:
    """Average fee per contract on a decent-sized order (before the rounding up)."""
    return rate * price * (1 - price)


def kelly_fraction(win_prob: float, cost: float) -> float:
    """Share of bankroll full Kelly would bet on a contract that costs `cost` (price + fee)
    and pays $1: (p - cost) / (1 - cost). Zero or negative means don't bet."""
    if not 0 < cost < 1:
        return 0.0
    return (win_prob - cost) / (1 - cost)


@dataclass
class Sizing:
    contracts: int
    price: float
    fee: float
    cost: float  # what you'd pay in total, fee included (also your max loss)
    profit_if_win: float
    expected_profit: float
    kelly_full: float  # full-Kelly share of bankroll
    limited_by: str  # what set the size: "kelly", "max stake", "game cap", "open-trades cap", "top of book"


def size_bet(win_prob: float, price: float, *, bankroll: float, kelly_mult: float,
             max_stake: float, available: int | None, rate: float = TAKER_FEE_RATE,
             game_room: float | None = None, open_room: float | None = None) -> Sizing | None:
    """How many contracts to buy. Starts from `kelly_mult` x Kelly, then caps at
    `max_stake` dollars, at the money still allowed on this game (`game_room`) and across
    all open trades (`open_room`), and at the contracts offered at the best price
    (`available`; None = unknown, no cap).
    Returns None when the bet isn't worth one contract or has no edge after fees."""
    full = kelly_fraction(win_prob, price + fee_per_contract(price, rate))
    if full <= 0:
        return None
    unit = price + fee_per_contract(price, rate)
    limits = {"kelly": bankroll * kelly_mult * full, "max stake": max_stake}
    if game_room is not None:
        limits["game cap"] = game_room
    if open_room is not None:
        limits["open-trades cap"] = open_room
    budget_reason = min(limits, key=limits.get)
    contracts = math.floor(limits[budget_reason] / unit)
    limited_by = budget_reason
    if available is not None and available < contracts:
        contracts, limited_by = available, "top of book"

    # The fee rounds up per order, so trim a contract if that pushed us over budget.
    while contracts > 0 and contracts * price + order_fee(contracts, price, rate) > limits[budget_reason] + 1e-9:
        contracts -= 1
    if contracts < 1:
        return None
    fee = order_fee(contracts, price, rate)
    cost = round(contracts * price + fee, 2)
    expected = win_prob * contracts - cost
    if expected <= 0:
        return None
    return Sizing(contracts, price, fee, cost, round(contracts - cost, 2), round(expected, 2),
                  full, limited_by)
