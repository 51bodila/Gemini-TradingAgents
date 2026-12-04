"""Walk-forward backtests for a defined set of daily-bar strategies."""

from datetime import date
from math import isfinite, prod, sqrt
from random import Random
from statistics import mean, pstdev

from .data import _atr

HOLD_BARS = 20
STRATEGIES = {
    "long": ("SMA", 1, ((10, 40), (20, 50), (30, 60))),
    "short": ("SMA", -1, ((10, 40), (20, 50), (30, 60))),
    "momentum_long": ("momentum", 1, ((15,), (25,), (40,))),
    "momentum_short": ("momentum", -1, ((15,), (25,), (40,))),
    "breakout_long": ("breakout", 1, ((10,), (20,), (40,))),
    "breakout_short": ("breakout", -1, ((10,), (20,), (40,))),
}
DESCRIPTIONS = {
    name: f"{'Long' if side == 1 else 'Short'} {kind} with a {HOLD_BARS}-bar holding cap"
    for name, (kind, side, _) in STRATEGIES.items()
}


def _signals(closes, kind, params):
    lookback = max(params) + (kind == "breakout")
    signals = [0] * lookback
    for i in range(lookback, len(closes)):
        prior = closes[i - 1]
        if kind == "SMA":
            fast, slow = params
            a = mean(closes[i - fast:i])
            b = mean(closes[i - slow:i])
            signal = (a > b) - (a < b)
        elif kind == "momentum":
            previous = closes[i - lookback]
            signal = (prior > previous) - (prior < previous)
        else:
            history = closes[i - lookback:i - 1]
            signal = (prior > max(history)) - (prior < min(history))
        signals.append(signal)
    return signals


def _simulate(bars, signals, start, end, side, fee, slippage):
    """Fill signals at the next open and liquidate on each window's last close."""
    equity, entry, entered = 1.0, None, 0
    curve, trades = [], []

    def mark(price, slip):
        change = max(0, price - side * slip) / entry
        return max(0.0, 1 + (side * (change - 1) - fee * (1 + change)) / (1 + fee))

    for i in range(start, end):
        _, opening, _, _, close, _ = bars[i]
        active = signals is None or signals[i] == side
        if entry is not None and (not active or (signals is not None and i - entered >= HOLD_BARS)):
            trade = mark(opening, slippage[i])
            equity *= trade
            trades.append(trade)
            entry = None
        elif entry is None and active and equity > 0:
            fill = opening + side * slippage[i]
            if fill > 0:
                entry, entered = fill, i
        value = mark(close, slippage[i]) if entry is not None else 1
        curve.append(equity * value)
        if entry is not None and (i == end - 1 or value == 0):
            equity *= value
            trades.append(value)
            entry = None
    return curve, trades


def _summary(curve, annualization):
    peak, drawdown = 1.0, 0.0
    for value in curve:
        peak = max(peak, value)
        drawdown = min(drawdown, value / peak - 1)
    daily = [b / a - 1 if a else 0 for a, b in zip([1, *curve], curve)]
    vol = pstdev(daily)
    mid = curve[len(curve) // 2 - 1]
    return {"net_return": curve[-1] - 1, "max_drawdown": drawdown, "older_return": mid - 1,
            "recent_return": curve[-1] / mid - 1 if mid else None,
            "cagr": curve[-1] ** (annualization / len(curve)) - 1,
            "sharpe": mean(daily) / vol * sqrt(annualization) if vol > 1e-12 else None}


def _bootstrap(trades):
    if not trades:
        return None
    rng = Random(47)
    draws = sorted(prod(rng.choices(trades, k=len(trades))) - 1 for _ in range(300))
    return {"samples": len(draws), "p05_net_return": draws[15],
            "loss_probability": sum(value < 0 for value in draws) / len(draws)}


def compare(bars, fee_bps, names=("long", "short"), *, slippage_atr=0.0, windows=3, annualization=252):
    """Select parameters on an expanding training interval and test beyond a purge gap."""
    if any(not isfinite(value) or value < 0 for value in (fee_bps, slippage_atr)):
        raise ValueError("GD_FEE_BPS and GD_SLIPPAGE_ATR must be non-negative finite numbers.")
    names = tuple(dict.fromkeys(names))
    lookback = max((max(grid[-1]) + (kind == "breakout") for kind, _, grid in
                    (STRATEGIES[name] for name in names)), default=20)
    embargo = max(lookback, HOLD_BARS, 15)
    first = embargo * 2 + 40
    report = {
        "status": "insufficient history", "round_trip_fee_bps": fee_bps, "round_trip_atr_slippage": slippage_atr,
        "method": "Expanding training windows select parameters by net return. Every test follows an embargo. "
                  "Signals and slippage use completed prior bars. Each test starts flat. Annualized Sharpe uses zero cash return. "
                  "Monte Carlo resamples net closed trades independently. Borrow, funding and dividends are excluded.",
        "strategies": {},
    }
    if len(bars) < first + windows * 20:
        return report
    fee = fee_bps / 20_000
    slippage = [0.0] * 15 + [_atr(bars[i - 15:i]) * slippage_atr / 2 for i in range(15, len(bars))]
    closes = [bar[4] for bar in bars]
    bounds = [first + (len(bars) - first) * i // windows for i in range(windows + 1)]
    report.update(status="ok", test_end=bars[-1][0], embargo_bars=embargo)
    for name in ("buy_and_hold", *names):
        kind, side, grid = STRATEGIES.get(name, ("benchmark", 1, ((),)))
        signals = {params: _signals(closes, kind, params) if params else None for params in grid}
        slices, equity_curve, completed = [], [], []
        equity = 1.0
        for start, end in zip(bounds, bounds[1:]):
            train_end = start - embargo
            if kind == "benchmark":
                params = ()
            else:
                params = max(grid, key=lambda p: _simulate(bars, signals[p], embargo, train_end, side, fee, slippage)[0][-1])
            curve, trades = _simulate(bars, signals[params], start, end, side, fee, slippage)
            slices.append({"start": bars[start][0], "end": bars[end - 1][0], "train_end": bars[train_end - 1][0],
                           "parameters": params, "trades": len(trades), "net_return": curve[-1] - 1})
            equity_curve.extend(equity * value for value in curve)
            completed.extend(trades)
            equity = equity_curve[-1]
        report["strategies"][name] = {
            **_summary(equity_curve, annualization), "direction": "long" if side == 1 else "short",
            "trades": len(completed), "windows": slices, "monte_carlo": _bootstrap(completed),
        }
        if kind != "benchmark":
            report["strategies"][name].update(max_lookback_bars=max(max(p) for p in grid) + (kind == "breakout"),
                                               horizon_bars=HOLD_BARS)
    return report


def investor_replay(bars, filings, fee_bps, slippage_atr, annualization):
    """Replay fixed investor factors using only EPS disclosed before each trade date."""
    if len(bars) <= HOLD_BARS:
        return {"status": "insufficient history"}
    start = max(HOLD_BARS, len(bars) - annualization)
    closes = [bar[4] for bar in bars]
    slips = [0.0] * 15 + [_atr(bars[i - 15:i]) * slippage_atr / 2 for i in range(15, len(bars))]
    value, earnings = [0] * start, [0] * start
    filings = sorted(filings, key=lambda row: row["available"])
    eps_by_period, filing_index, drift_observed, value_observed = {}, 0, False, False
    for i in range(start, len(bars)):
        bar_date = bars[i][0]
        while filing_index < len(filings) and filings[filing_index]["available"] < bar_date:
            filing = filings[filing_index]
            eps_by_period[filing["period_end"]] = filing
            filing_index += 1
        periods = sorted(eps_by_period, reverse=True)
        total = sum(eps_by_period[period]["eps"] for period in periods[:4])
        span = (date.fromisoformat(periods[0]) - date.fromisoformat(periods[3])).days if len(periods) >= 4 else 0
        has_trailing_year = 240 <= span <= 320
        value_observed |= has_trailing_year
        value.append(int(has_trailing_year and total / closes[i - 1] > 0.05))
        drift = 0
        if periods:
            latest = eps_by_period[periods[0]]
            period_end = date.fromisoformat(latest["period_end"])
            previous = next((eps_by_period[p] for p in periods[1:] if abs((period_end - date.fromisoformat(p)).days - 365) < 30),
                            None)
            age = (date.fromisoformat(bar_date) - date.fromisoformat(latest["available"])).days
            if previous:
                drift_observed = True
                if age <= 28:
                    drift = (latest["eps"] > previous["eps"]) - (latest["eps"] < previous["eps"])
        earnings.append(drift)

    benchmark = [("buy_and_hold", 1, None), ("price_momentum_20", 1, _signals(closes, "momentum", (20,)))]
    factors = [("earnings_yield_long", 1, value)] if value_observed else []
    if drift_observed:
        factors += [("reported_eps_drift_long", 1, earnings), ("reported_eps_drift_short", -1, earnings)]
    results = {}
    for name, side, signals in [*benchmark, *factors]:
        curve, trades = _simulate(bars, signals, start, len(bars), side, fee_bps / 20_000, slips)
        results[name] = {**_summary(curve, annualization), "trades": len(trades)}
    return {"status": "ok", "start": bars[start][0], "end": bars[-1][0], "results": results,
            "point_in_time_factors": "Available when dated SEC filings cover the needed quarters.",
            "method": "Fixed 20-bar momentum baseline, EPS yield above 5% and recent reported EPS growth versus the prior year. "
                      "Daily next-open fills with fees and slippage. EPS drift uses prior-year growth as a proxy. "
                      "Missing dated EPS restricts the replay to price evidence."}
