"""Offline checks for the opt-in Binance futures hard stop.

Parent X8 is constructed directly so a refusal or a price-drift cancel is the
upstream behaviour. The subclass is only allowed to differ once
``native_hard_stop_enable`` is true.
"""

from datetime import datetime
from datetime import timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from freqtrade.enums import RunMode

from NostalgiaForInfinityX8 import NostalgiaForInfinityX8
from NostalgiaForInfinityX8Native import isolated_liquidation_price_distance
from NostalgiaForInfinityX8Native import stake_stop_price_distance
from NostalgiaForInfinityX8Native import stop_fits_before_liquidation
from NostalgiaForInfinityX8Native import NostalgiaForInfinityX8Native


NOW = datetime(2026, 12, 6, tzinfo=timezone.utc)
STOP_REASONS = ("stop_loss", "trailing_stop_loss")


def base_config(tmp_path, **overrides):
  config = {
    "exchange": {"name": "binance"},
    "runmode": RunMode.BACKTEST,
    "user_data_dir": tmp_path,
    "stake_currency": "USDT",
    "trading_mode": "futures",
    "margin_mode": "isolated",
    "unfilledtimeout": {"entry": 3, "exit": 2, "exit_timeout_count": 0, "unit": "minutes"},
  }
  config.update(overrides)
  return config


def make_strategy(tmp_path, cls=NostalgiaForInfinityX8Native, **overrides):
  strategy = cls(base_config(tmp_path, **overrides))
  strategy.dp = MagicMock()
  strategy.dp.runmode = RunMode.BACKTEST
  strategy.dp.orderbook.return_value = {"bids": [[100.0, 1.0]], "asks": [[90.0, 1.0]]}
  return strategy


def trade(**overrides):
  values = {
    "id": 1,
    "pair": "BTC/USDT:USDT",
    "realized_profit": 0.0,
    "stake_amount": 100.0,
    "is_short": False,
    "liquidation_price": 50.0,
    "entry_side": "buy",
    "exit_side": "sell",
  }
  values.update(overrides)
  return SimpleNamespace(**values)


def exit_order(tag="exit_signal", price=100.0):
  return SimpleNamespace(
    ft_order_tag=tag,
    ft_order_side="sell",
    price=price,
    status="open",
    order_date_utc=datetime(2020, 1, 1, tzinfo=timezone.utc),
  )


def confirm(strategy, reason, rate=100.0, position=None):
  return strategy.confirm_trade_exit(
    "BTC/USDT:USDT",
    position or trade(),
    "limit",
    1.0,
    rate,
    "GTC",
    reason,
    NOW,
  )


def armed_config(**overrides):
  settings = {
    "native_hard_stop_enable": True,
    "native_hard_stop": -0.25,
    "native_hard_stop_maintenance_margin_ratio": 0.01,
  }
  settings.update(overrides)
  return settings


def test_price_distance_is_stake_ratio_divided_by_leverage():
  # 30% of stake at 3x is a 10% price move. Liquidation distance is 1/leverage minus MMR.
  assert stake_stop_price_distance(-0.30, 3) == pytest.approx(0.10)
  assert isolated_liquidation_price_distance(3, 0.01) == pytest.approx((1.0 / 3.0) - 0.01)
  assert stop_fits_before_liquidation(-0.30, 3, 0.01)
  # Upstream -0.99 at 3x is 0.33 of price, past a 1% maintenance bracket.
  assert stake_stop_price_distance(-0.99, 3) == pytest.approx(0.33)
  assert not stop_fits_before_liquidation(-0.99, 3, 0.01)
  assert not stop_fits_before_liquidation(-0.25, 3, 0.40)


def test_parent_refuses_stop_exits_and_cancels_drifted_stop_orders(tmp_path):
  strategy = make_strategy(tmp_path, cls=NostalgiaForInfinityX8)
  assert strategy.stoploss == -0.99
  assert strategy.stoploss_on_exchange is False
  assert strategy.use_custom_stoploss is False
  assert strategy.system_v4_stops_enable is False
  for reason in STOP_REASONS:
    assert confirm(strategy, reason) is False
  assert confirm(strategy, "stop_loss", rate=70.0, position=trade(liquidation_price=80.0)) is True
  assert strategy.check_exit_timeout("BTC/USDT:USDT", trade(), exit_order("stop_loss"), NOW) is True
  assert strategy.ft_check_timed_out(trade(), exit_order("stop_loss"), NOW) is True


@pytest.mark.parametrize("reason", ["stop_loss", "trailing_stop_loss", "exit_signal", "force_exit", "roi"])
def test_disabled_subclass_matches_parent_exit_confirmation(tmp_path, reason):
  parent = make_strategy(tmp_path, cls=NostalgiaForInfinityX8)
  disabled = make_strategy(
    tmp_path,
    native_hard_stop=-0.25,
    native_hard_stop_maintenance_margin_ratio=0.01,
  )
  position = trade()
  assert disabled.native_hard_stop_enable is False
  assert disabled.stoploss == parent.stoploss == -0.99
  assert disabled.stoploss_on_exchange is parent.stoploss_on_exchange
  assert disabled.system_v4_stops_enable is False
  assert confirm(disabled, reason, position=position) is confirm(parent, reason, position=position)
  order = exit_order("stop_loss" if reason in STOP_REASONS else "exit_signal")
  assert disabled.check_exit_timeout("BTC/USDT:USDT", position, order, NOW) is parent.check_exit_timeout(
    "BTC/USDT:USDT", position, order, NOW
  )


def test_disabled_does_not_validate_or_apply_an_unused_level(tmp_path):
  strategy = make_strategy(tmp_path, native_hard_stop="not-a-ratio", native_hard_stop_enable=False)
  assert strategy.stoploss == -0.99
  assert strategy.native_hard_stop == "not-a-ratio"


def test_enabled_accepts_stop_exits_and_arms_the_configured_ratio(tmp_path):
  strategy = make_strategy(tmp_path, **armed_config())
  assert strategy.stoploss == -0.25
  assert strategy.native_hard_stop_enable is True
  assert strategy.stoploss_on_exchange is False
  assert strategy.use_custom_stoploss is False
  assert strategy.system_v4_stops_enable is False
  assert NostalgiaForInfinityX8.stoploss == -0.99
  assert NostalgiaForInfinityX8Native.stoploss == -0.99
  for reason in STOP_REASONS:
    assert confirm(strategy, reason) is True
  plain = make_strategy(tmp_path)
  assert plain.stoploss == -0.99


def test_enabled_stop_bypasses_hold_and_profit_only_without_changing_other_exits(tmp_path):
  strategy = make_strategy(tmp_path, **armed_config())
  strategy.exit_profit_only = True
  strategy.exit_profit_offset = 0.0
  position = trade(calc_profit_ratio=lambda rate: -0.2)
  strategy._should_hold_trade = lambda *args, **kwargs: False
  assert confirm(strategy, "exit_signal", position=position) is False
  strategy._should_hold_trade = lambda *args, **kwargs: True
  assert confirm(strategy, "exit_signal", position=position) is False
  for reason in STOP_REASONS:
    assert confirm(strategy, reason, position=position) is True
  assert confirm(strategy, "force_exit", position=position) is True


def test_enabled_stop_orders_are_exempt_from_price_drift_and_unfilled_timeout(tmp_path):
  strategy = make_strategy(tmp_path, **armed_config())
  strategy.dp.orderbook.side_effect = AssertionError("stop exit must not be priced for cancellation")
  position = trade()
  for reason in STOP_REASONS:
    order = exit_order(reason)
    assert strategy.check_exit_timeout("BTC/USDT:USDT", position, order, NOW) is False
    assert strategy.ft_check_timed_out(position, order, NOW) is False


def test_enabled_non_stop_orders_still_follow_parent_timeout(tmp_path):
  parent = make_strategy(tmp_path, cls=NostalgiaForInfinityX8)
  strategy = make_strategy(tmp_path, **armed_config())
  position = trade()
  order = exit_order("exit_signal")
  assert strategy.check_exit_timeout("BTC/USDT:USDT", position, order, NOW) is True
  assert strategy.check_exit_timeout("BTC/USDT:USDT", position, order, NOW) is parent.check_exit_timeout(
    "BTC/USDT:USDT", position, order, NOW
  )
  assert strategy.ft_check_timed_out(position, order, NOW) is True
  assert strategy.check_exit_timeout("BTC/USDT:USDT", position, exit_order("force_exit"), NOW) is False


@pytest.mark.parametrize(
  "overrides,match",
  [
    ({"native_hard_stop_enable": True}, "native_hard_stop is not set"),
    (
      {"native_hard_stop_enable": True, "native_hard_stop": -0.25},
      "native_hard_stop_maintenance_margin_ratio is not set",
    ),
    (
      {"native_hard_stop_enable": True, "native_hard_stop": -0.99, "native_hard_stop_maintenance_margin_ratio": 0.01},
      "not strictly inside",
    ),
    (
      {"native_hard_stop_enable": True, "native_hard_stop": -1, "native_hard_stop_maintenance_margin_ratio": 0.01},
      "strictly between -1 and 0",
    ),
    (
      {"native_hard_stop_enable": True, "native_hard_stop": 0, "native_hard_stop_maintenance_margin_ratio": 0.01},
      "strictly between -1 and 0",
    ),
    (
      {"native_hard_stop_enable": True, "native_hard_stop": True, "native_hard_stop_maintenance_margin_ratio": 0.01},
      "real number",
    ),
    (
      {
        "native_hard_stop_enable": True,
        "native_hard_stop": -0.25,
        "native_hard_stop_maintenance_margin_ratio": 0,
      },
      "strictly between 0 and 1",
    ),
    ({"native_hard_stop_enable": "true"}, "true or false"),
    (
      {
        "native_hard_stop_enable": True,
        "native_hard_stop": -0.25,
        "native_hard_stop_maintenance_margin_ratio": 0.01,
        "trading_mode": "spot",
      },
      "isolated futures",
    ),
    (
      {
        "native_hard_stop_enable": True,
        "native_hard_stop": -0.25,
        "native_hard_stop_maintenance_margin_ratio": 0.01,
        "margin_mode": "cross",
      },
      "isolated futures",
    ),
    (
      {
        "native_hard_stop_enable": True,
        "native_hard_stop": -0.25,
        "native_hard_stop_maintenance_margin_ratio": 0.01,
        "exchange": {"name": "okx"},
      },
      "isolated futures",
    ),
  ],
)
def test_enabled_fails_closed(tmp_path, overrides, match):
  with pytest.raises(ValueError, match=match):
    make_strategy(tmp_path, **overrides)


def test_higher_configured_leverage_can_make_a_ratio_fail_closed(tmp_path):
  # -0.90 at 3x is 0.30 of price, inside 1/3 - 0.01. At the long override of 20x it is not.
  assert stop_fits_before_liquidation(-0.90, 3, 0.01)
  assert not stop_fits_before_liquidation(-0.90, 20, 0.01)
  with pytest.raises(ValueError, match="futures_mode_leverage_long"):
    make_strategy(
      tmp_path,
      **armed_config(native_hard_stop=-0.90, futures_mode_leverage_long=20),
    )


def test_enabled_uses_a_market_stoploss_order_without_changing_the_parent(tmp_path):
  parent = make_strategy(tmp_path, cls=NostalgiaForInfinityX8)
  strategy = make_strategy(tmp_path, **armed_config())
  assert strategy.order_types["stoploss"] == "market"
  assert strategy.order_types["entry"] == parent.order_types["entry"]
  assert strategy.order_types["exit"] == parent.order_types["exit"]
  assert strategy.order_types is not parent.order_types
  assert "order_types" not in parent.__dict__
  assert parent.order_types["stoploss"] == "limit"
  assert NostalgiaForInfinityX8.order_types["stoploss"] == "limit"


def test_enabled_keeps_an_explicit_market_stoploss_order(tmp_path):
  strategy = make_strategy(
    tmp_path,
    **armed_config(
      order_types={
        "entry": "limit",
        "exit": "limit",
        "stoploss": "market",
        "stoploss_on_exchange": False,
      }
    ),
  )
  assert strategy.order_types["stoploss"] == "market"
  assert strategy.order_types["entry"] == "limit"


def test_enabled_sets_market_when_the_stoploss_order_key_is_absent(tmp_path):
  order_types = {"entry": "limit", "exit": "market", "stoploss_on_exchange": False}
  strategy = make_strategy(tmp_path, **armed_config(order_types=order_types))
  assert order_types["stoploss"] == "market"
  assert strategy.order_types["stoploss"] == "market"
  assert strategy.order_types["exit"] == "market"
  assert NostalgiaForInfinityX8.order_types["stoploss"] == "limit"


@pytest.mark.parametrize("stoploss_order", ["limit", "stop_loss_limit", "market ", ""])
def test_enabled_rejects_an_explicit_non_market_stoploss_order(tmp_path, stoploss_order):
  order_types = {
    "entry": "limit",
    "exit": "limit",
    "stoploss": stoploss_order,
    "stoploss_on_exchange": False,
  }
  with pytest.raises(ValueError, match="order_types.stoploss must be 'market'"):
    make_strategy(tmp_path, **armed_config(order_types=order_types))
  assert order_types["stoploss"] == stoploss_order
  assert NostalgiaForInfinityX8.order_types["stoploss"] == "limit"


def test_disabled_does_not_force_a_market_stoploss_order(tmp_path):
  order_types = {"entry": "limit", "exit": "limit", "stoploss": "limit", "stoploss_on_exchange": False}
  parent = make_strategy(tmp_path, cls=NostalgiaForInfinityX8, order_types=dict(order_types))
  disabled = make_strategy(tmp_path, native_hard_stop_enable=False, order_types=order_types)
  assert order_types["stoploss"] == "limit"
  assert "order_types" not in disabled.__dict__
  assert "order_types" not in parent.__dict__
  assert disabled.order_types["stoploss"] == parent.order_types["stoploss"] == "limit"


def test_enabled_rejects_exchange_stop_and_a_conflicting_config_stoploss(tmp_path):
  with pytest.raises(ValueError, match="stoploss_on_exchange must stay false"):
    make_strategy(tmp_path, **armed_config(order_types={"stoploss_on_exchange": True}))
  with pytest.raises(ValueError, match="stoploss_on_exchange must stay false"):
    make_strategy(tmp_path, **armed_config(stoploss_on_exchange=True))
  with pytest.raises(ValueError, match="config stoploss"):
    make_strategy(tmp_path, **armed_config(stoploss=-0.50))
  strategy = make_strategy(tmp_path, **armed_config(stoploss=-0.25))
  assert strategy.stoploss == -0.25


def test_top_level_overrides_nfi_parameters_and_keys_are_restored(tmp_path, caplog):
  config = base_config(tmp_path)
  config["nfi_parameters"] = {
    "native_hard_stop_enable": True,
    "native_hard_stop": -0.20,
    "native_hard_stop_maintenance_margin_ratio": 0.01,
    "futures_mode_leverage": 3.0,
  }
  config["native_hard_stop_enable"] = False
  with caplog.at_level("WARNING"):
    disabled = NostalgiaForInfinityX8Native(config)
  assert disabled.native_hard_stop_enable is False
  assert disabled.stoploss == -0.99
  assert config["nfi_parameters"]["native_hard_stop"] == -0.20
  assert config["nfi_parameters"]["futures_mode_leverage"] == 3.0
  for key in ("native_hard_stop_enable", "native_hard_stop", "native_hard_stop_maintenance_margin_ratio"):
    assert f"Invalid or unsafe parameter: {key}." not in caplog.text

  nested = base_config(tmp_path)
  nested["nfi_parameters"] = dict(armed_config(native_hard_stop=-0.20))
  nested["native_hard_stop"] = -0.40
  armed = NostalgiaForInfinityX8Native(nested)
  assert armed.stoploss == -0.40
  assert nested["nfi_parameters"]["native_hard_stop_enable"] is True
