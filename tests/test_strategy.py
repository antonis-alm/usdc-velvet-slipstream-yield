import math
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from almanak.framework.cli._strategy_config import DictConfigWrapper
from almanak.framework.data import DataSourceUnavailable
from almanak.framework.teardown import TeardownMode
from strategy import UsdcVelvetSlipstreamYieldStrategy


@pytest.fixture
def config() -> dict:
    return {
        "chain": "base",
        "protocol": "aerodrome_slipstream",
        "pool": "USDC/VELVET/1",
        "pool_address": "0x6b0f53cbd9272d8117e9535fe25371dedf39a1be",
        "base_token": "USDC",
        "quote_token": "VELVET",
        "entry": {
            "min_total_apy_pct": 120,
            "min_reward_apy_pct": 80,
            "max_pool_tvl_usd": 20_000_000,
            "min_pool_tvl_usd": 1_000_000,
            "open_on_redeploy_if_no_position": True,
            "top_up_on_redeploy_with_active_position": True,
        },
        "sizing": {
            "max_portfolio_allocation_pct": 25,
            "target_initial_allocation_pct": 15,
            "rebalance_band_pct": 5,
        },
        "risk": {
            "max_single_day_price_divergence_pct": 8,
            "max_7d_price_divergence_pct": 18,
            "max_apy_drawdown_pct": 70,
            "max_safety_score_for_entry": 50,
            "emergency_exit_on_reward_drop_hours": 24,
        },
        "exit": {
            "take_profit_reward_harvest_interval_hours": 12,
            "exit_if_total_apy_below_pct": 35,
            "exit_if_reward_apy_below_pct": 20,
            "cooldown_after_exit_hours": 1,
        },
        "range_width_pct": 10,
        "max_swap_slippage": "0.01",
        "min_trade_usd": 25,
        "observed_total_apy_pct": 582161.07,
        "observed_reward_apy_pct": 582159.17,
        "observed_safety_score": 35,
        "force_action": "",
        "force_position_id": None,
        "force_swap_from_token": "USDC",
        "force_swap_to_token": "VELVET",
        "force_swap_amount_usd": "50",
    }


@pytest.fixture
def strategy(config: dict) -> UsdcVelvetSlipstreamYieldStrategy:
    return UsdcVelvetSlipstreamYieldStrategy(
        config=config,
        chain="base",
        wallet_address="0x" + "1" * 40,
    )


def _market(
    *,
    usdc_price: Decimal = Decimal("1"),
    velvet_price: Decimal = Decimal("0.53"),
    usdc_balance: Decimal = Decimal("10000"),
    velvet_balance: Decimal = Decimal("18000"),
    usdc_balance_usd: Decimal = Decimal("10000"),
    velvet_balance_usd: Decimal = Decimal("9540"),
    fee_apy: Decimal = Decimal("150"),
    tvl_usd: Decimal = Decimal("8500000"),
) -> MagicMock:
    market = MagicMock()
    market.price.side_effect = lambda token: usdc_price if token == "USDC" else velvet_price

    usdc_tb = SimpleNamespace(balance=usdc_balance, balance_usd=usdc_balance_usd)
    velvet_tb = SimpleNamespace(balance=velvet_balance, balance_usd=velvet_balance_usd)
    market.balance.side_effect = lambda token: usdc_tb if token == "USDC" else velvet_tb

    ratio = usdc_price / velvet_price if velvet_price > 0 else Decimal("0")
    raw_ratio = ratio * (Decimal(10) ** 12)
    tick = int(math.log(max(float(raw_ratio), 1e-18)) / math.log(1.0001))

    envelope = SimpleNamespace(value=SimpleNamespace(fee_apy=fee_apy, tvl_usd=tvl_usd, current_tick=tick))
    market.pool_analytics.return_value = envelope
    return market


def test_entry_opens_lp_when_gates_pass(strategy: UsdcVelvetSlipstreamYieldStrategy) -> None:
    market = _market(usdc_balance_usd=Decimal("10000"), velvet_balance_usd=Decimal("10000"))

    intent = strategy.decide(market)

    assert intent.intent_type.value == "LP_OPEN"
    assert intent.protocol == "aerodrome_slipstream"
    assert intent.pool == "USDC/VELVET/1"


def test_entry_holds_on_apy_gate_fail(strategy: UsdcVelvetSlipstreamYieldStrategy) -> None:
    strategy.observed_total_apy_pct = Decimal("20")
    strategy._startup_open_attempted = True
    market = _market()

    intent = strategy.decide(market)

    assert intent.intent_type.value == "HOLD"


def test_redeploy_bootstrap_bypasses_entry_gates_once(strategy: UsdcVelvetSlipstreamYieldStrategy) -> None:
    strategy.observed_total_apy_pct = Decimal("20")
    strategy.observed_reward_apy_pct = Decimal("20")
    market = _market(usdc_balance_usd=Decimal("10000"), velvet_balance_usd=Decimal("10000"))

    first_intent = strategy.decide(market)
    second_intent = strategy.decide(market)

    assert first_intent.intent_type.value == "LP_OPEN"
    assert second_intent.intent_type.value == "HOLD"


def test_redeploy_bootstrap_bypasses_cooldown_once(strategy: UsdcVelvetSlipstreamYieldStrategy) -> None:
    strategy._last_exit_at = datetime.now(UTC)
    strategy.observed_total_apy_pct = Decimal("20")
    strategy.observed_reward_apy_pct = Decimal("20")
    market = _market(usdc_balance_usd=Decimal("10000"), velvet_balance_usd=Decimal("10000"))

    first_intent = strategy.decide(market)
    second_intent = strategy.decide(market)

    assert first_intent.intent_type.value == "LP_OPEN"
    assert second_intent.intent_type.value == "HOLD"


def test_entry_holds_on_cooldown(strategy: UsdcVelvetSlipstreamYieldStrategy) -> None:
    strategy._startup_open_attempted = True
    strategy._last_exit_at = datetime.now(UTC)
    market = _market()

    intent = strategy.decide(market)

    assert intent.intent_type.value == "HOLD"


def test_entry_rebalances_with_swap_when_inventory_skewed(strategy: UsdcVelvetSlipstreamYieldStrategy) -> None:
    market = _market(usdc_balance_usd=Decimal("19000"), velvet_balance_usd=Decimal("1000"))

    intent = strategy.decide(market)

    assert intent.intent_type.value == "SWAP"
    assert intent.from_token == "USDC"
    assert intent.to_token == "VELVET"


def test_redeploy_top_up_with_active_position_opens_once(strategy: UsdcVelvetSlipstreamYieldStrategy) -> None:
    strategy._position_id = "12345"
    strategy._last_harvest_at = datetime.now(UTC)
    market = _market(usdc_balance_usd=Decimal("10000"), velvet_balance_usd=Decimal("10000"))

    first_intent = strategy.decide(market)
    second_intent = strategy.decide(market)

    assert first_intent.intent_type.value == "LP_OPEN"
    assert second_intent.intent_type.value == "HOLD"


def test_open_position_harvests_on_interval(strategy: UsdcVelvetSlipstreamYieldStrategy) -> None:
    strategy._position_id = "12345"
    strategy._startup_top_up_attempted = True
    strategy._last_harvest_at = datetime.now(UTC) - timedelta(hours=13)
    market = _market()

    intent = strategy.decide(market)

    assert intent.intent_type.value == "LP_COLLECT_FEES"
    assert intent.protocol_params["position_id"] == "12345"


def test_open_position_exits_on_reward_floor(strategy: UsdcVelvetSlipstreamYieldStrategy) -> None:
    strategy._position_id = "12345"
    strategy._startup_top_up_attempted = True
    strategy._last_harvest_at = datetime.now(UTC)
    strategy.observed_reward_apy_pct = Decimal("10")
    strategy.observed_total_apy_pct = Decimal("100")
    market = _market()

    intent = strategy.decide(market)

    assert intent.intent_type.value == "LP_CLOSE"


def test_open_position_exits_on_apy_drawdown(strategy: UsdcVelvetSlipstreamYieldStrategy) -> None:
    strategy._position_id = "12345"
    strategy._startup_top_up_attempted = True
    strategy._last_harvest_at = datetime.now(UTC)
    strategy._apy_peak_pct = Decimal("100")
    strategy.observed_total_apy_pct = Decimal("20")
    strategy.observed_reward_apy_pct = Decimal("100")
    market = _market()

    intent = strategy.decide(market)

    assert intent.intent_type.value == "LP_CLOSE"


def test_open_position_exits_on_divergence_guard(strategy: UsdcVelvetSlipstreamYieldStrategy) -> None:
    strategy._position_id = "12345"
    strategy._startup_top_up_attempted = True
    strategy._last_harvest_at = datetime.now(UTC)
    strategy.observed_total_apy_pct = Decimal("200")
    strategy.observed_reward_apy_pct = Decimal("200")
    now = datetime.now(UTC)
    strategy._price_ratio_history = [{"ts": (now - timedelta(days=2)).isoformat(), "ratio": "1"}]
    market = _market(velvet_price=Decimal("2"), usdc_price=Decimal("1"))

    intent = strategy.decide(market)

    assert intent.intent_type.value == "LP_CLOSE"


def test_open_position_exits_on_emergency_reward_drop_duration(strategy: UsdcVelvetSlipstreamYieldStrategy) -> None:
    strategy._position_id = "12345"
    strategy._startup_top_up_attempted = True
    strategy._last_harvest_at = datetime.now(UTC)
    strategy.observed_total_apy_pct = Decimal("200")
    strategy.observed_reward_apy_pct = Decimal("50")
    strategy._reward_below_since = datetime.now(UTC) - timedelta(hours=25)
    market = _market()

    intent = strategy.decide(market)

    assert intent.intent_type.value == "LP_CLOSE"


def test_open_position_holds_when_guards_not_triggered(strategy: UsdcVelvetSlipstreamYieldStrategy) -> None:
    strategy._position_id = "12345"
    strategy._startup_top_up_attempted = True
    strategy._last_harvest_at = datetime.now(UTC)
    strategy.observed_total_apy_pct = Decimal("200")
    strategy.observed_reward_apy_pct = Decimal("200")
    market = _market()

    intent = strategy.decide(market)

    assert intent.intent_type.value == "HOLD"


def test_market_data_unavailable_returns_hold(strategy: UsdcVelvetSlipstreamYieldStrategy) -> None:
    market = _market()
    market.pool_analytics.side_effect = DataSourceUnavailable("pool_analytics", "backtest")

    intent = strategy.decide(market)

    assert intent.intent_type.value == "HOLD"


@pytest.mark.parametrize(
    "action,expected",
    [
        ("open", "LP_OPEN"),
        ("harvest", "LP_COLLECT_FEES"),
        ("rebalance_swap", "SWAP"),
        ("close", "LP_CLOSE"),
    ],
)
def test_force_action_branches(
    strategy: UsdcVelvetSlipstreamYieldStrategy,
    action: str,
    expected: str,
) -> None:
    strategy.force_action = action
    strategy.force_position_id = "777"
    market = _market()

    intent = strategy.decide(market)

    assert intent.intent_type.value == expected


def test_on_intent_executed_tracks_position_and_timestamps(strategy: UsdcVelvetSlipstreamYieldStrategy) -> None:
    open_intent = SimpleNamespace(
        intent_type=SimpleNamespace(value="LP_OPEN"),
        range_lower=Decimal("1.7"),
        range_upper=Decimal("1.9"),
    )
    result = SimpleNamespace(position_id=987)

    strategy.on_intent_executed(open_intent, success=True, result=result)
    assert strategy._position_id == "987"

    collect_intent = SimpleNamespace(intent_type=SimpleNamespace(value="LP_COLLECT_FEES"))
    strategy.on_intent_executed(collect_intent, success=True, result=SimpleNamespace())
    assert strategy._last_harvest_at is not None

    close_intent = SimpleNamespace(intent_type=SimpleNamespace(value="LP_CLOSE"))
    strategy.on_intent_executed(close_intent, success=True, result=SimpleNamespace())
    assert strategy._position_id is None
    assert strategy._last_exit_at is not None


def test_reads_nested_config_from_dict_config_wrapper(config: dict) -> None:
    custom = dict(config)
    custom["sizing"] = {
        "max_portfolio_allocation_pct": 77,
        "target_initial_allocation_pct": 66,
        "rebalance_band_pct": 9,
    }
    custom["exit"] = {
        "take_profit_reward_harvest_interval_hours": 12,
        "exit_if_total_apy_below_pct": 35,
        "exit_if_reward_apy_below_pct": 20,
        "cooldown_after_exit_hours": 3,
    }

    wrapped = DictConfigWrapper(custom)
    strategy = UsdcVelvetSlipstreamYieldStrategy(
        config=wrapped,
        chain="base",
        wallet_address="0x" + "3" * 40,
    )

    assert strategy.target_initial_allocation_pct == Decimal("66")
    assert strategy.max_portfolio_allocation_pct == Decimal("77")
    assert strategy.rebalance_band_pct == Decimal("9")
    assert strategy.cooldown_after_exit_hours == 3


def test_persistent_state_round_trip(config: dict) -> None:
    strategy = UsdcVelvetSlipstreamYieldStrategy(
        config=config,
        chain="base",
        wallet_address="0x" + "2" * 40,
    )
    strategy._position_id = "1"
    strategy._range_lower = Decimal("1.5")
    strategy._range_upper = Decimal("2.0")
    strategy._last_harvest_at = datetime.now(UTC)
    strategy._last_exit_at = datetime.now(UTC)
    strategy._apy_peak_pct = Decimal("120")
    strategy._reward_below_since = datetime.now(UTC)
    strategy._price_ratio_history = [{"ts": datetime.now(UTC).isoformat(), "ratio": "1.8"}]

    state = strategy.get_persistent_state()

    fresh = UsdcVelvetSlipstreamYieldStrategy(
        config=config,
        chain="base",
        wallet_address="0x" + "2" * 40,
    )
    fresh.load_persistent_state(state)

    assert fresh.get_persistent_state() == state


def test_teardown_with_position_returns_close_and_swap(strategy: UsdcVelvetSlipstreamYieldStrategy) -> None:
    strategy._position_id = "123"

    intents = strategy.generate_teardown_intents(mode=TeardownMode.SOFT)

    assert isinstance(intents, list)
    assert len(intents) == 2
    assert intents[0].intent_type.value == "LP_CLOSE"
    assert intents[1].intent_type.value == "SWAP"


def test_teardown_without_position_returns_empty(strategy: UsdcVelvetSlipstreamYieldStrategy) -> None:
    intents = strategy.generate_teardown_intents(mode=TeardownMode.SOFT)
    assert intents == []
