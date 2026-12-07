"""Load the B60 paper preset and check the armed hard stop.

The class default stays off. Only this config file turns the stop on.
"""

import copy
from pathlib import Path

import pytest
import rapidjson
from freqtrade.enums import RunMode

from NostalgiaForInfinityX8 import NostalgiaForInfinityX8
from NostalgiaForInfinityX8Native import NostalgiaForInfinityX8Native


REPO_ROOT = Path(__file__).resolve().parents[2]
PRESET = REPO_ROOT / "configs" / "exampleconfig-binance-futures-b60.json"

B60_PAIRS = [
  "BTC/USDT:USDT",
  "ETH/USDT:USDT",
  "SOL/USDT:USDT",
  "XRP/USDT:USDT",
  "BNB/USDT:USDT",
  "DOGE/USDT:USDT",
  "ADA/USDT:USDT",
  "LINK/USDT:USDT",
  "AVAX/USDT:USDT",
  "LTC/USDT:USDT",
  "DOT/USDT:USDT",
  "TRX/USDT:USDT",
  "ZEC/USDT:USDT",
  "1000PEPE/USDT:USDT",
  "NEAR/USDT:USDT",
  "CKB/USDT:USDT",
  "ALGO/USDT:USDT",
  "SUI/USDT:USDT",
  "BCH/USDT:USDT",
  "UNI/USDT:USDT",
  "WLD/USDT:USDT",
  "AAVE/USDT:USDT",
  "1000XEC/USDT:USDT",
  "XMR/USDT:USDT",
  "HBAR/USDT:USDT",
  "ARB/USDT:USDT",
  "INJ/USDT:USDT",
  "XLM/USDT:USDT",
  "FIL/USDT:USDT",
  "APT/USDT:USDT",
  "FET/USDT:USDT",
  "WOO/USDT:USDT",
  "1000SHIB/USDT:USDT",
  "QNT/USDT:USDT",
  "CRV/USDT:USDT",
  "XVG/USDT:USDT",
]

LEVERAGE_KEYS = (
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

DEPLOYMENT_KEYS = ("bot_name", "db_url", "logfile", "dataformat_ohlcv")


def load_preset():
  with PRESET.open(encoding="utf-8") as handle:
    return rapidjson.load(
      handle,
      parse_mode=rapidjson.PM_COMMENTS | rapidjson.PM_TRAILING_COMMAS,
    )


def test_b60_preset_arms_hard_stop_for_paper(tmp_path):
  config = load_preset()

  assert config["dry_run"] is True
  assert config["exchange"]["name"] == "binance"
  assert config["exchange"]["key"] == ""
  assert config["exchange"]["secret"] == ""
  assert "password" not in config["exchange"]
  assert "privateKey" not in config["exchange"]
  assert "api_server" not in config
  assert "telegram" not in config
  for key in DEPLOYMENT_KEYS:
    assert key not in config

  assert config["trading_mode"] == "futures"
  assert config["margin_mode"] == "isolated"
  assert config["strategy"] == "NostalgiaForInfinityX8Native"
  assert config["native_hard_stop_enable"] is True
  assert config["native_hard_stop"] == -0.60
  assert config["native_hard_stop_maintenance_margin_ratio"] == 0.01
  assert config["order_types"]["stoploss"] == "market"
  assert config["order_types"]["stoploss_on_exchange"] is False
  assert config["exchange"]["pair_whitelist"] == B60_PAIRS
  assert len(config["exchange"]["pair_whitelist"]) == 36
  assert "nfi_parameters" not in config
  for key in LEVERAGE_KEYS:
    assert key not in config

  # X8's default stop stays off. This file is what arms B60.
  assert NostalgiaForInfinityX8.stoploss == -0.99
  assert NostalgiaForInfinityX8Native.native_hard_stop_enable is False

  runtime = copy.deepcopy(config)
  runtime["runmode"] = RunMode.BACKTEST
  runtime["user_data_dir"] = tmp_path
  strategy = NostalgiaForInfinityX8Native(runtime)

  assert strategy.native_hard_stop_enable is True
  assert strategy.native_hard_stop == pytest.approx(-0.60)
  assert strategy.native_hard_stop_maintenance_margin_ratio == pytest.approx(0.01)
  assert strategy.stoploss == pytest.approx(-0.60)
  assert strategy.stoploss_on_exchange is False
  assert strategy.order_types["stoploss"] == "market"
  assert strategy.config["dry_run"] is True
  assert strategy.config["margin_mode"] == "isolated"
  assert strategy.config["trading_mode"] == "futures"
  assert strategy.config["exchange"]["key"] == ""
  assert strategy.config["exchange"]["secret"] == ""
  assert strategy.futures_mode_leverage == 3.0
  assert strategy.futures_mode_leverage_rebuy_mode == 3.0
  assert strategy.futures_mode_leverage_grind_mode == 3.0
  assert strategy.futures_mode_leverage_long is None
  assert strategy.futures_mode_leverage_short is None

  assert NostalgiaForInfinityX8.stoploss == -0.99
  assert NostalgiaForInfinityX8Native.native_hard_stop_enable is False
