"""Opt-in Freqtrade hard stop for Binance USDT-M futures, without editing X8.

Upstream ``NostalgiaForInfinityX8.confirm_trade_exit`` refuses ``stop_loss`` and
``trailing_stop_loss`` (backtest liquidation is the only exception). Combined
with ``stoploss = -0.99``, ``stoploss_on_exchange = False``,
``use_custom_stoploss = False``, and ``system_v4_stops_enable = False``, a
futures position is only partially de-risked until liquidation. That refusal is
intentional upstream (iterativv/NostalgiaForInfinity#1626). This subclass is
the opt-in exception so upstream merges stay untouched.

The feature is off unless ``native_hard_stop_enable`` is true. While it is
off, this class does not change the stop, the exchange-stop flag, exit
confirmation, or exit-timeout cancellation.

Config keys (top-level overrides ``nfi_parameters``, same precedence as X8):

- ``native_hard_stop_enable`` (bool, default false)
- ``native_hard_stop`` (required when enabled): Freqtrade stake-risk ratio,
  strictly between -1 and 0. This file never supplies one.
- ``native_hard_stop_maintenance_margin_ratio`` (required when enabled): the
  Binance isolated bracket maintenance-margin ratio the operator is actually
  exposed to. There is no default.

Leverage. Freqtrade 2026.11 stores the stop with
``price * (1 - abs(stoploss) / leverage)`` for longs and the short mirror
(``Trade.adjust_stop_loss``). The ratio is stake risk, not the raw price move.
Isolated liquidation with no extra margin and a zero bracket cumulant is about
``1/leverage - maintenance_margin_ratio`` of price. The stop is armed only when
its price distance is strictly inside that liquidation distance for every
configured futures leverage (direction and mode overrides included). Fees,
funding, and a non-zero cumulant move liquidation closer; a position that
grows into a higher bracket must be covered by the maintenance ratio set here,
because startup does not know the future notional. A ratio that fails the
check aborts startup. Nothing is clamped and nothing is invented.

``stoploss_on_exchange`` stays false, including in the example config.

Binance USDT-M futures can host an exchange stop (``stoploss_blocks_assets``
is false, so the stop does not lock the position the way a spot stop locks
coins). Freqtrade still cancels that order on an entry fill and when the
position amount changes, then places a new one on a later loop. A normal exit
does not cancel it on futures (``allow_nonblocking``), so a partial de-risk
leaves a reduce-only stop sized to the previous amount. X8 grinds and de-risks
constantly, so those gaps and stale sizes are the common case, not an edge.
Dry-run also diverges from live when the flag is on: ``ft_stoploss_reached``
still emits a software ``stop_loss`` in dry-run, while live waits for the
exchange order and records ``stoploss_on_exchange`` without
``confirm_trade_exit``. Leaving the flag off keeps dry-run and live on the
same software path (confirm, then an ``order_types["stoploss"]`` exit). The
remaining shared limit is that neither mode can fire the stop while the bot
process is down. Turning the flag on in ``order_types`` while this feature is
enabled is rejected at startup. Freqtrade's own ``stoploss_or_liquidation``
clamp is not used as a substitute: a stop placed at liquidation is not a stop
that fires before it.

Exit order type. While the feature is on, ``order_types["stoploss"]`` is
``market``. Freqtrade sends ``stop_loss`` and ``trailing_stop_loss`` with that
order type (``execute_trade_exit``). If config does not set the key, this
class sets it. If config sets it to anything other than ``market``, startup
fails instead of replacing the value. While the feature is off, ``order_types``
is left exactly as X8 and Freqtrade left it.

Exit timeout. A software stop exit is an ordinary exit order whose
``ft_order_tag`` is ``stop_loss`` or ``trailing_stop_loss`` (Freqtrade 2026.11
``execute_trade_exit``). X8 ``check_exit_timeout`` cancels exits once the book
has moved 3% through the order, and ``ft_check_timed_out`` applies
``unfilledtimeout`` before that callback. While this feature is on, orders
tagged with those two reasons are not cancelled for age or for price drift.
Other exits keep the parent rules.

Hold-trades and ``exit_profit_only`` do not block this stop. They still apply
to every other exit. ``system_v4_stops_enable`` is not switched on; the v4
ladder remains partial de-risk.
"""

import logging
import math
from datetime import datetime
from typing import Any

from freqtrade.persistence import Order
from freqtrade.persistence import Trade

from NostalgiaForInfinityX8 import NostalgiaForInfinityX8


log = logging.getLogger(__name__)

NATIVE_HARD_STOP_KEYS = (
  "native_hard_stop_enable",
  "native_hard_stop",
  "native_hard_stop_maintenance_margin_ratio",
)
NATIVE_STOP_EXIT_REASONS = frozenset(("stop_loss", "trailing_stop_loss"))
_LEVERAGE_ATTRIBUTES = (
  "futures_mode_leverage",
  "futures_mode_leverage_rebuy_mode",
  "futures_mode_leverage_grind_mode",
  "futures_mode_leverage_long",
  "futures_mode_leverage_long_rebuy_mode",
  "futures_mode_leverage_long_grind_mode",
  "futures_mode_leverage_short",
  "futures_mode_leverage_short_rebuy_mode",
  "futures_mode_leverage_short_grind_mode",
)


def stake_stop_price_distance(stop_ratio: float, leverage: float) -> float:
  """Price move at which Freqtrade fires ``stop_ratio`` under ``leverage``."""
  return abs(stop_ratio) / leverage


def isolated_liquidation_price_distance(leverage: float, maintenance_margin_ratio: float) -> float:
  """Conservative isolated distance: ``1/leverage - maintenance_margin_ratio``.

  This is smaller than the zero-cumulant Binance price
  ``1 - (1 - 1/leverage) / (1 - maintenance_margin_ratio)``, so a stop that
  passes here is still inside that tier-1 price. A higher bracket's cumulant
  is not included.
  """
  return (1.0 / leverage) - maintenance_margin_ratio


def stop_fits_before_liquidation(stop_ratio: float, leverage: float, maintenance_margin_ratio: float) -> bool:
  """True when the leveraged stop price is strictly before isolated liquidation."""
  room = isolated_liquidation_price_distance(leverage, maintenance_margin_ratio)
  if room <= 0:
    return False
  return stake_stop_price_distance(stop_ratio, leverage) < room


def _extract_native_hard_stop_settings(config: dict) -> dict[str, Any]:
  """Read native hard-stop keys. Top-level values override ``nfi_parameters``."""
  found: dict[str, Any] = {}
  nfi_parameters = config.get("nfi_parameters")
  if isinstance(nfi_parameters, dict):
    for key in NATIVE_HARD_STOP_KEYS:
      if key in nfi_parameters:
        found[key] = nfi_parameters[key]
  for key in NATIVE_HARD_STOP_KEYS:
    if key in config:
      found[key] = config[key]
  return found


def _hide_native_hard_stop_keys(config: dict) -> dict[str, Any]:
  """Remove keys X8 would reject as unsafe, so they are not warned or dropped."""
  nfi_parameters = config.get("nfi_parameters")
  if not isinstance(nfi_parameters, dict):
    return {}
  removed: dict[str, Any] = {}
  for key in NATIVE_HARD_STOP_KEYS:
    if key in nfi_parameters:
      removed[key] = nfi_parameters.pop(key)
  return removed


def _restore_native_hard_stop_keys(config: dict, removed: dict[str, Any]) -> None:
  if not removed:
    return
  nfi_parameters = config.get("nfi_parameters")
  if isinstance(nfi_parameters, dict):
    nfi_parameters.update(removed)


def _require_bool(name: str, value: Any) -> bool:
  if not isinstance(value, bool):
    raise ValueError(f"native hard stop: {name} must be true or false, got {value!r}.")
  return value


def _require_finite_number(name: str, value: Any) -> float:
  if isinstance(value, bool) or not isinstance(value, (int, float)):
    raise ValueError(f"native hard stop: {name} must be a real number, got {value!r}.")
  number = float(value)
  if not math.isfinite(number):
    raise ValueError(f"native hard stop: {name} must be finite, got {value!r}.")
  return number


def _require_stop_ratio(value: Any) -> float:
  if value is None:
    raise ValueError(
      "native hard stop: native_hard_stop_enable is true but native_hard_stop is not set. "
      "Set the Freqtrade stake-risk ratio (a number strictly between -1 and 0). "
      "Startup will not guess one."
    )
  ratio = _require_finite_number("native_hard_stop", value)
  if not -1.0 < ratio < 0.0:
    raise ValueError(
      f"native hard stop: native_hard_stop must be strictly between -1 and 0 (stake-risk ratio), got {ratio}."
    )
  return ratio


def _require_maintenance_margin_ratio(value: Any) -> float:
  if value is None:
    raise ValueError(
      "native hard stop: native_hard_stop_enable is true but "
      "native_hard_stop_maintenance_margin_ratio is not set. Set the Binance isolated "
      "maintenance-margin ratio of the bracket this position can reach. Startup will not assume one."
    )
  ratio = _require_finite_number("native_hard_stop_maintenance_margin_ratio", value)
  if not 0.0 < ratio < 1.0:
    raise ValueError(
      f"native hard stop: native_hard_stop_maintenance_margin_ratio must be strictly between 0 and 1, got {ratio}."
    )
  return ratio


def _config_text(config: dict, key: str, default: str = "") -> str:
  value = config.get(key, default)
  return str(value).strip().lower()


class NostalgiaForInfinityX8Native(NostalgiaForInfinityX8):
  """X8 with an opt-in Binance USDT-M futures hard stop. See the module docstring."""

  native_hard_stop_enable = False
  native_hard_stop = None
  native_hard_stop_maintenance_margin_ratio = None

  def __init__(self, config: dict) -> None:
    settings = _extract_native_hard_stop_settings(config)
    removed = _hide_native_hard_stop_keys(config)
    try:
      super().__init__(config)
    finally:
      _restore_native_hard_stop_keys(config, removed)
    self._configure_native_hard_stop(settings)

  def adjust_trade_position(self, trade: Trade, current_time: datetime, *args, **kwargs):
    """JAR-23 M2: never DCA into a position the exchange no longer has (e.g. after the exchange-side
    backup stop fired and Freqtrade has not reconciled yet). Checked only when a positive stake is asked for."""
    result = super().adjust_trade_position(trade, current_time, *args, **kwargs)
    stake = result[0] if isinstance(result, tuple) else result
    if stake is None or stake <= 0 or self.config.get("dry_run", True) or getattr(self, "wallets", None) is None:
      return result
    self.wallets.update()
    if not self.wallets.get_owned(trade.pair, trade.safe_base_currency):
      log.warning(f"JAR23_DCA_GUARD {trade.pair}: no exchange position, skipping adjust {stake}")
      return None
    return result

  def _configure_native_hard_stop(self, settings: dict[str, Any]) -> None:
    enabled = _require_bool(
      "native_hard_stop_enable",
      settings.get("native_hard_stop_enable", False),
    )
    self.native_hard_stop_enable = enabled
    self.native_hard_stop = settings.get("native_hard_stop", None)
    self.native_hard_stop_maintenance_margin_ratio = settings.get("native_hard_stop_maintenance_margin_ratio", None)
    if not enabled:
      return

    ratio = _require_stop_ratio(self.native_hard_stop)
    maintenance_margin_ratio = _require_maintenance_margin_ratio(self.native_hard_stop_maintenance_margin_ratio)
    self.native_hard_stop = ratio
    self.native_hard_stop_maintenance_margin_ratio = maintenance_margin_ratio
    self._reject_unsupported_native_hard_stop_target()
    self._reject_exchange_stoploss()
    self._reject_conflicting_config_stoploss(ratio)
    self._arm_market_stoploss_order()
    widest = self._require_stop_before_liquidation(ratio, maintenance_margin_ratio)
    # Freqtrade copies this onto the trade via adjust_stop_loss. Config `stoploss`
    # is applied by StrategyResolver after __init__; a conflicting value was rejected above.
    self.stoploss = ratio
    self.stoploss_on_exchange = False
    self.use_custom_stoploss = False
    log.info(
      "Native hard stop armed at stake ratio %.6f. Widest leverage %s=%.4f "
      "places it %.4f%% of price away, inside isolated liquidation distance %.4f%% "
      "at maintenance margin ratio %.6f. stoploss_on_exchange remains off and "
      "order_types.stoploss is market.",
      ratio,
      widest[0],
      widest[1],
      stake_stop_price_distance(ratio, widest[1]) * 100.0,
      isolated_liquidation_price_distance(widest[1], maintenance_margin_ratio) * 100.0,
      maintenance_margin_ratio,
    )

  def _reject_unsupported_native_hard_stop_target(self) -> None:
    trading_mode = _config_text(self.config, "trading_mode")
    margin_mode = _config_text(self.config, "margin_mode")
    exchange_name = str(self.config.get("exchange", {}).get("name", "")).strip().lower()
    if trading_mode != "futures" or margin_mode != "isolated" or exchange_name != "binance":
      raise ValueError(
        "native hard stop: enabled only for Binance USDT-M isolated futures "
        f"(exchange={exchange_name!r}, trading_mode={trading_mode!r}, margin_mode={margin_mode!r}). "
        "Other markets are refused so a spot or cross position is not started under this check."
      )

  def _reject_exchange_stoploss(self) -> None:
    order_types = self.config.get("order_types")
    exchange_stop = isinstance(order_types, dict) and bool(order_types.get("stoploss_on_exchange"))
    if exchange_stop or self.config.get("stoploss_on_exchange") is True:
      raise ValueError(
        "native hard stop: stoploss_on_exchange must stay false. On Binance futures Freqtrade "
        "cancels the exchange stop on entry fills and amount changes and replaces it on a later loop, "
        "and a partial exit does not cancel it, so the reduce-only size goes stale. Dry-run still "
        "exits through the software stop while live waits for the exchange order. "
        "This feature uses the software stop in both modes."
      )

  def _arm_market_stoploss_order(self) -> None:
    """Send stop exits as market orders without replacing an explicit other type.

    Freqtrade's resolver copies config ``order_types`` onto the strategy after
    ``__init__``. An omitted ``stoploss`` key is written here as ``market`` so
    that copy stays a market stop. An explicit non-market value aborts startup.
    The mapping is copied onto this instance so the shared class dict is unchanged.
    """
    configured = self.config.get("order_types")
    if isinstance(configured, dict) and "stoploss" in configured and configured["stoploss"] != "market":
      raise ValueError(
        "native hard stop: order_types.stoploss must be 'market' while native_hard_stop_enable is true, "
        f"got {configured['stoploss']!r}. Startup will not replace that order type."
      )
    order_types = dict(self.order_types)
    if isinstance(configured, dict):
      if "stoploss" not in configured:
        configured["stoploss"] = "market"
      order_types.update(configured)
    order_types["stoploss"] = "market"
    self.order_types = order_types

  def _reject_conflicting_config_stoploss(self, ratio: float) -> None:
    if "stoploss" not in self.config:
      return
    configured = _require_finite_number("stoploss", self.config["stoploss"])
    if configured != ratio:
      raise ValueError(
        "native hard stop: config stoploss is "
        f"{configured}, but native_hard_stop is {ratio}. Freqtrade applies config stoploss "
        "after the strategy is constructed and would replace the armed level. "
        "Remove stoploss or set it to the same ratio."
      )

  def _require_stop_before_liquidation(self, ratio: float, maintenance_margin_ratio: float) -> tuple[str, float]:
    leverages = self._configured_native_hard_stop_leverages()
    widest_name, widest = max(leverages, key=lambda item: item[1])
    for name, leverage in leverages:
      if stop_fits_before_liquidation(ratio, leverage, maintenance_margin_ratio):
        continue
      distance = stake_stop_price_distance(ratio, leverage)
      room = isolated_liquidation_price_distance(leverage, maintenance_margin_ratio)
      raise ValueError(
        "native hard stop: ratio "
        f"{ratio} at {name}={leverage} is {distance:.6f} of price, which is not strictly inside "
        f"the isolated liquidation distance {room:.6f} "
        f"(1/leverage - maintenance margin ratio {maintenance_margin_ratio}). "
        "Freqtrade divides the stake-risk ratio by leverage to get the price move. "
        "A tighter ratio or a lower leverage is required. Startup will not pick either."
      )
    return widest_name, widest

  def _configured_native_hard_stop_leverages(self) -> list[tuple[str, float]]:
    found: list[tuple[str, float]] = []
    for name in _LEVERAGE_ATTRIBUTES:
      value = getattr(self, name)
      if value is None:
        continue
      leverage = _require_finite_number(name, value)
      if leverage <= 0:
        raise ValueError(f"native hard stop: {name} must be positive, got {leverage}.")
      found.append((name, leverage))
    if not found:
      raise ValueError("native hard stop: no futures leverage is configured, so liquidation distance is unknown.")
    return found

  def _native_stop_exit_order(self, order: Order) -> bool:
    return bool(self.native_hard_stop_enable) and getattr(order, "ft_order_tag", None) in NATIVE_STOP_EXIT_REASONS

  def confirm_trade_exit(
    self,
    pair: str,
    trade: Trade,
    order_type: str,
    amount: float,
    rate: float,
    time_in_force: str,
    exit_reason: str,
    current_time: datetime,
    **kwargs,
  ) -> bool:
    if self.native_hard_stop_enable and exit_reason in NATIVE_STOP_EXIT_REASONS:
      return True
    return super().confirm_trade_exit(
      pair,
      trade,
      order_type,
      amount,
      rate,
      time_in_force,
      exit_reason,
      current_time,
      **kwargs,
    )

  def check_exit_timeout(self, pair: str, trade: Trade, order: Order, current_time: datetime, **kwargs) -> bool:
    if self._native_stop_exit_order(order):
      return False
    return super().check_exit_timeout(pair, trade, order, current_time, **kwargs)

  def ft_check_timed_out(self, trade: Trade, order: Order, current_time: datetime) -> bool:
    """Keep a triggered stop from being cancelled by ``unfilledtimeout`` or price drift.

    Freqtrade applies ``unfilledtimeout`` before ``check_exit_timeout``. Exempting
    only the callback would still drop an aged stop limit.
    """
    if self._native_stop_exit_order(order):
      return False
    return super().ft_check_timed_out(trade, order, current_time)
