import logging
import math
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Optional

from almanak.framework.data import DataSourceUnavailable
from almanak.framework.intents import Intent
from almanak.framework.market import (
    MarketSnapshot,
    MarketSnapshotError,
    PoolAnalyticsUnavailableError,
    PoolHistoryUnavailableError,
    PriceUnavailableError,
)
from almanak.framework.strategies import IntentStrategy, almanak_strategy

logger = logging.getLogger(__name__)


@almanak_strategy(
    name="usdc_velvet_slipstream_yield",
    description="USDC-VELVET Aerodrome Slipstream yield strategy with APY/divergence risk guards",
    version="1.0.0",
    author="Almanak",
    tags=["yield", "lp", "aerodrome_slipstream", "base"],
    supported_chains=["base"],
    supported_protocols=["aerodrome_slipstream"],
    intent_types=["LP_OPEN", "LP_CLOSE", "LP_COLLECT_FEES", "SWAP", "HOLD"],
    default_chain="base",
    quote_asset="USD",
)
class UsdcVelvetSlipstreamYieldStrategy(IntentStrategy):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        def cfg(path: str, default: Any) -> Any:
            cursor: Any = self.config
            for key in path.split("."):
                if isinstance(cursor, dict):
                    cursor = cursor.get(key)
                else:
                    if not hasattr(cursor, key):
                        return default
                    cursor = getattr(cursor, key)
                if cursor is None:
                    return default
            return cursor

        self.protocol = str(cfg("protocol", "aerodrome_slipstream"))
        self.pool = str(cfg("pool", "USDC/VELVET/1"))
        self.pool_address = str(cfg("pool_address", "0x6b0f53cbd9272d8117e9535fe25371dedf39a1be"))
        self.base_token = str(cfg("base_token", "USDC"))
        self.quote_token = str(cfg("quote_token", "VELVET"))
        self.base_token_decimals = int(cfg("base_token_decimals", 6))
        self.quote_token_decimals = int(cfg("quote_token_decimals", 18))

        pool_parts = self.pool.split("/")
        self.tick_spacing = int(pool_parts[2]) if len(pool_parts) >= 3 and pool_parts[2].isdigit() else 1

        self.min_total_apy_pct = Decimal(str(cfg("entry.min_total_apy_pct", 120)))
        self.min_reward_apy_pct = Decimal(str(cfg("entry.min_reward_apy_pct", 80)))
        self.min_pool_tvl_usd = Decimal(str(cfg("entry.min_pool_tvl_usd", 1_000_000)))
        self.max_pool_tvl_usd = Decimal(str(cfg("entry.max_pool_tvl_usd", 20_000_000)))
        self.open_on_redeploy_if_no_position = bool(cfg("entry.open_on_redeploy_if_no_position", True))
        self.top_up_on_redeploy_with_active_position = bool(
            cfg("entry.top_up_on_redeploy_with_active_position", True)
        )

        self.max_portfolio_allocation_pct = Decimal(str(cfg("sizing.max_portfolio_allocation_pct", 25)))
        self.target_initial_allocation_pct = Decimal(str(cfg("sizing.target_initial_allocation_pct", 15)))
        self.rebalance_band_pct = Decimal(str(cfg("sizing.rebalance_band_pct", 5)))

        self.max_single_day_price_divergence_pct = Decimal(str(cfg("risk.max_single_day_price_divergence_pct", 8)))
        self.max_7d_price_divergence_pct = Decimal(str(cfg("risk.max_7d_price_divergence_pct", 18)))
        self.max_apy_drawdown_pct = Decimal(str(cfg("risk.max_apy_drawdown_pct", 70)))
        self.max_safety_score_for_entry = Decimal(str(cfg("risk.max_safety_score_for_entry", 50)))
        self.emergency_exit_on_reward_drop_hours = int(cfg("risk.emergency_exit_on_reward_drop_hours", 24))

        self.take_profit_reward_harvest_interval_hours = int(cfg("exit.take_profit_reward_harvest_interval_hours", 12))
        self.exit_if_total_apy_below_pct = Decimal(str(cfg("exit.exit_if_total_apy_below_pct", 35)))
        self.exit_if_reward_apy_below_pct = Decimal(str(cfg("exit.exit_if_reward_apy_below_pct", 20)))
        self.cooldown_after_exit_hours = int(cfg("exit.cooldown_after_exit_hours", 24))

        self.range_width_pct = Decimal(str(cfg("range_width_pct", 10)))
        self.max_swap_slippage = Decimal(str(cfg("max_swap_slippage", "0.01")))
        self.min_trade_usd = Decimal(str(cfg("min_trade_usd", 25)))

        raw_total_apy = cfg("observed_total_apy_pct", None)
        raw_reward_apy = cfg("observed_reward_apy_pct", None)
        raw_safety_score = cfg("observed_safety_score", None)
        self.observed_total_apy_pct = Decimal(str(raw_total_apy)) if raw_total_apy is not None else None
        self.observed_reward_apy_pct = Decimal(str(raw_reward_apy)) if raw_reward_apy is not None else None
        self.observed_safety_score = Decimal(str(raw_safety_score)) if raw_safety_score is not None else None

        self.force_action = str(cfg("force_action", "") or "").strip().lower()
        self.force_position_id = str(cfg("force_position_id", "") or "").strip() or None
        self.force_swap_from_token = str(cfg("force_swap_from_token", self.base_token))
        self.force_swap_to_token = str(cfg("force_swap_to_token", self.quote_token))
        self.force_swap_amount_usd = Decimal(str(cfg("force_swap_amount_usd", "50")))

        self._position_id: str | None = None
        self._range_lower: Decimal | None = None
        self._startup_open_attempted = False
        self._startup_top_up_attempted = False
        self._range_upper: Decimal | None = None
        self._last_harvest_at: datetime | None = None
        self._last_exit_at: datetime | None = None
        self._apy_peak_pct: Decimal | None = None
        self._reward_below_since: datetime | None = None
        self._price_ratio_history: list[dict[str, str]] = []

    def decide(self, market: MarketSnapshot) -> Optional[Intent]:
        now = datetime.now(UTC)
        if self.force_action:
            return self._forced_intent(market)

        try:
            base_price = Decimal(str(market.price(self.base_token)))
            base_balance = market.balance(self.base_token)
            quote_balance = market.balance(self.quote_token)
            analytics = market.pool_analytics(
                self.pool_address,
                chain=self.chain,
                protocol=self.protocol,
            )
            current_tick = int(getattr(analytics.value, "current_tick", 0) or 0)
            lp_ratio = self._tick_to_price_ratio(current_tick)
            if lp_ratio <= 0:
                return Intent.hold(reason="Pool price unavailable from current_tick")
            quote_price = base_price / lp_ratio
        except (
            PriceUnavailableError,
            PoolAnalyticsUnavailableError,
            PoolHistoryUnavailableError,
            DataSourceUnavailable,
            MarketSnapshotError,
            ValueError,
            KeyError,
        ) as exc:
            return Intent.hold(reason=f"Market data unavailable: {exc}")

        divergence_ratio = quote_price / base_price if base_price > 0 else Decimal("0")
        self._record_ratio(now, divergence_ratio)
        single_day_div, seven_day_div = self._divergence_metrics(now)

        total_apy = self._effective_total_apy(analytics)
        reward_apy = self._effective_reward_apy(analytics)
        safety_score = self._effective_safety_score()
        tvl_usd = Decimal(str(getattr(analytics.value, "tvl_usd", 0)))

        total_wallet_usd = Decimal(str(base_balance.balance_usd)) + Decimal(str(quote_balance.balance_usd))

        startup_top_up_override = (
            self.top_up_on_redeploy_with_active_position
            and not self._startup_top_up_attempted
            and bool(self._position_id)
        )

        if self._position_id:
            if startup_top_up_override:
                self._startup_top_up_attempted = True
                logger.info("Startup LP top-up override active: opening one additional LP position on redeploy")
                top_up_intent = self._build_lp_open_intent(
                    base_balance=base_balance,
                    quote_balance=quote_balance,
                    base_price=base_price,
                    quote_price=quote_price,
                    divergence_ratio=divergence_ratio,
                    lp_ratio=lp_ratio,
                    total_wallet_usd=total_wallet_usd,
                    analytics=analytics,
                )
                if top_up_intent is not None:
                    return top_up_intent

            harvest_due = self._last_harvest_at is None or (
                now - self._last_harvest_at >= timedelta(hours=self.take_profit_reward_harvest_interval_hours)
            )
            if harvest_due:
                position_id = self.force_position_id or self._position_id or "0"
                return Intent.collect_fees(
                    pool=self.pool,
                    protocol=self.protocol,
                    chain=self.chain,
                    protocol_params={"position_id": position_id},
                )

            self._apy_peak_pct = total_apy if self._apy_peak_pct is None else max(self._apy_peak_pct, total_apy)
            drawdown_pct = Decimal("0")
            if self._apy_peak_pct and self._apy_peak_pct > 0:
                drawdown_pct = (self._apy_peak_pct - total_apy) / self._apy_peak_pct * Decimal("100")

            if reward_apy < self.min_reward_apy_pct:
                if self._reward_below_since is None:
                    self._reward_below_since = now
            else:
                self._reward_below_since = None

            reward_drop_too_long = (
                self._reward_below_since is not None
                and now - self._reward_below_since >= timedelta(hours=self.emergency_exit_on_reward_drop_hours)
            )

            should_exit = any(
                [
                    total_apy < self.exit_if_total_apy_below_pct,
                    reward_apy < self.exit_if_reward_apy_below_pct,
                    single_day_div > self.max_single_day_price_divergence_pct,
                    seven_day_div > self.max_7d_price_divergence_pct,
                    drawdown_pct > self.max_apy_drawdown_pct,
                    reward_drop_too_long,
                ]
            )
            if should_exit:
                return Intent.lp_close(
                    position_id=self._position_id,
                    pool=self.pool,
                    collect_fees=True,
                    protocol=self.protocol,
                    chain=self.chain,
                )

            return Intent.hold(reason="Position active; risk/exit guards not triggered")

        startup_open_override = (
            self.open_on_redeploy_if_no_position and not self._startup_open_attempted and not self._position_id
        )
        if startup_open_override:
            self._startup_open_attempted = True
            logger.info("Startup LP open override active: bypassing cooldown and entry gates for one opening attempt")
        elif self._last_exit_at is not None:
            cooldown_end = self._last_exit_at + timedelta(hours=self.cooldown_after_exit_hours)
            if now < cooldown_end:
                return Intent.hold(reason="Cooldown after exit active")

        entry_gates_ok = all(
            [
                total_apy >= self.min_total_apy_pct,
                reward_apy >= self.min_reward_apy_pct,
                self.min_pool_tvl_usd <= tvl_usd <= self.max_pool_tvl_usd,
                safety_score <= self.max_safety_score_for_entry,
                single_day_div <= self.max_single_day_price_divergence_pct,
                seven_day_div <= self.max_7d_price_divergence_pct,
            ]
        )
        if not entry_gates_ok and not startup_open_override:
            return Intent.hold(reason="Entry gates not satisfied")

        if total_wallet_usd < self.min_trade_usd * Decimal("2"):
            return Intent.hold(reason="Insufficient capital for LP deployment")

        open_intent = self._build_lp_open_intent(
            base_balance=base_balance,
            quote_balance=quote_balance,
            base_price=base_price,
            quote_price=quote_price,
            divergence_ratio=divergence_ratio,
            lp_ratio=lp_ratio,
            total_wallet_usd=total_wallet_usd,
            analytics=analytics,
        )
        if open_intent is None:
            return Intent.hold(reason="Deployment size below min_trade_usd threshold")

        return open_intent

    def _build_lp_open_intent(
        self,
        *,
        base_balance: Any,
        quote_balance: Any,
        base_price: Decimal,
        quote_price: Decimal,
        divergence_ratio: Decimal,
        lp_ratio: Decimal,
        total_wallet_usd: Decimal,
        analytics: Any,
    ) -> Intent | None:
        target_alloc_usd = total_wallet_usd * self.target_initial_allocation_pct / Decimal("100")
        cap_alloc_usd = total_wallet_usd * self.max_portfolio_allocation_pct / Decimal("100")
        deploy_usd = min(target_alloc_usd, cap_alloc_usd, total_wallet_usd)
        if deploy_usd < self.min_trade_usd * Decimal("2"):
            return None

        base_usd = Decimal(str(base_balance.balance_usd))
        quote_usd = Decimal(str(quote_balance.balance_usd))
        portfolio_mid = total_wallet_usd / Decimal("2")
        rebalance_band_usd = total_wallet_usd * self.rebalance_band_pct / Decimal("100")

        if base_usd - portfolio_mid > rebalance_band_usd and (base_usd - portfolio_mid) >= self.min_trade_usd:
            return Intent.swap(
                from_token=self.base_token,
                to_token=self.quote_token,
                amount_usd=base_usd - portfolio_mid,
                max_slippage=self.max_swap_slippage,
                protocol=self.protocol,
                chain=self.chain,
            )

        if quote_usd - portfolio_mid > rebalance_band_usd and (quote_usd - portfolio_mid) >= self.min_trade_usd:
            return Intent.swap(
                from_token=self.quote_token,
                to_token=self.base_token,
                amount_usd=quote_usd - portfolio_mid,
                max_slippage=self.max_swap_slippage,
                protocol=self.protocol,
                chain=self.chain,
            )

        half_deploy_usd = deploy_usd / Decimal("2")
        amount0 = half_deploy_usd / base_price if base_price > 0 else Decimal("0")
        amount1 = half_deploy_usd / quote_price if quote_price > 0 else Decimal("0")

        if amount0 <= 0 or amount1 <= 0:
            return None

        lower, upper = self._range_from_ratio(lp_ratio)
        try:
            current_tick = int(getattr(analytics.value, "current_tick", 0) or 0)
        except (TypeError, ValueError):
            current_tick = 0
        target_tick = self._price_ratio_to_tick(lp_ratio) if lp_ratio > 0 else 0

        logger.info(
            "LP sizing snapshot: base_balance_usd=%s quote_balance_usd=%s total_wallet_usd=%s deploy_usd=%s target_alloc_usd=%s cap_alloc_usd=%s",
            str(base_usd),
            str(quote_usd),
            str(total_wallet_usd),
            str(deploy_usd),
            str(target_alloc_usd),
            str(cap_alloc_usd),
        )
        logger.info(
            "LP range snapshot: ratio_basis=base_over_quote divergence_ratio=%s lp_ratio=%s target_tick=%s current_tick=%s range_lower=%s range_upper=%s",
            str(divergence_ratio),
            str(lp_ratio),
            target_tick,
            current_tick,
            str(lower),
            str(upper),
        )

        return Intent.lp_open(
            pool=self.pool,
            amount0=amount0,
            amount1=amount1,
            range_lower=lower,
            range_upper=upper,
            protocol=self.protocol,
            chain=self.chain,
        )

    def _forced_intent(self, market: MarketSnapshot) -> Intent:
        action = self.force_action
        if action == "open":
            base_price = Decimal(str(market.price(self.base_token)))
            analytics = market.pool_analytics(
                self.pool_address,
                chain=self.chain,
                protocol=self.protocol,
            )
            current_tick = int(getattr(analytics.value, "current_tick", 0) or 0)
            lp_ratio = self._tick_to_price_ratio(current_tick)
            if lp_ratio <= 0:
                raise ValueError("Pool price unavailable from current_tick")
            quote_price = base_price / lp_ratio
            base_balance = market.balance(self.base_token)
            quote_balance = market.balance(self.quote_token)
            total_wallet_usd = Decimal(str(base_balance.balance_usd)) + Decimal(str(quote_balance.balance_usd))
            deploy_usd = total_wallet_usd * self.target_initial_allocation_pct / Decimal("100")
            half = deploy_usd / Decimal("2")
            amount0 = half / base_price if base_price > 0 else Decimal("0")
            amount1 = half / quote_price if quote_price > 0 else Decimal("0")
            divergence_ratio = quote_price / base_price if base_price > 0 else Decimal("0")
            lower, upper = self._range_from_ratio(lp_ratio)
            logger.info(
                "Forced LP sizing snapshot: base_balance_usd=%s quote_balance_usd=%s total_wallet_usd=%s deploy_usd=%s divergence_ratio=%s lp_ratio=%s",
                str(base_balance.balance_usd),
                str(quote_balance.balance_usd),
                str(total_wallet_usd),
                str(deploy_usd),
                str(divergence_ratio),
                str(lp_ratio),
            )
            return Intent.lp_open(
                pool=self.pool,
                amount0=amount0,
                amount1=amount1,
                range_lower=lower,
                range_upper=upper,
                protocol=self.protocol,
                chain=self.chain,
            )
        if action == "harvest":
            position_id = self.force_position_id or self._position_id or "0"
            return Intent.collect_fees(
                pool=self.pool,
                protocol=self.protocol,
                chain=self.chain,
                protocol_params={"position_id": position_id},
            )
        if action == "rebalance_swap":
            return Intent.swap(
                from_token=self.force_swap_from_token,
                to_token=self.force_swap_to_token,
                amount_usd=self.force_swap_amount_usd,
                max_slippage=self.max_swap_slippage,
                protocol=self.protocol,
                chain=self.chain,
            )
        if action == "close":
            position_id = self.force_position_id or self._position_id or "0"
            return Intent.lp_close(
                position_id=position_id,
                pool=self.pool,
                collect_fees=True,
                protocol=self.protocol,
                chain=self.chain,
            )
        raise ValueError(f"Unknown force_action: {action}")

    def _range_from_ratio(self, ratio: Decimal) -> tuple[Decimal, Decimal]:
        half_width = self.range_width_pct / Decimal("200")
        lower = ratio * (Decimal("1") - half_width)
        upper = ratio * (Decimal("1") + half_width)

        if self.protocol != "aerodrome_slipstream":
            return lower, upper

        lower_tick = self._price_ratio_to_tick(lower)
        upper_tick = self._price_ratio_to_tick(upper)

        spacing = max(self.tick_spacing, 1)
        lower_tick = (lower_tick // spacing) * spacing
        upper_tick = ((upper_tick + spacing - 1) // spacing) * spacing
        if upper_tick <= lower_tick:
            upper_tick = lower_tick + spacing

        return Decimal(lower_tick), Decimal(upper_tick)

    def _price_ratio_to_tick(self, ratio: Decimal) -> int:
        if ratio <= 0:
            return 0

        decimal_adjust = self.quote_token_decimals - self.base_token_decimals
        raw_ratio = ratio * (Decimal(10) ** decimal_adjust)
        raw_ratio_float = max(float(raw_ratio), 1e-18)
        return int(math.log(raw_ratio_float) / math.log(1.0001))

    def _tick_to_price_ratio(self, tick: int) -> Decimal:
        decimal_adjust = self.quote_token_decimals - self.base_token_decimals
        raw_ratio = Decimal(str(pow(1.0001, tick)))
        scale = Decimal(10) ** decimal_adjust
        if scale <= 0:
            return Decimal("0")
        return raw_ratio / scale

    def _record_ratio(self, now: datetime, ratio: Decimal) -> None:
        self._price_ratio_history.append({"ts": now.isoformat(), "ratio": str(ratio)})
        cutoff = now - timedelta(days=7)
        self._price_ratio_history = [
            row for row in self._price_ratio_history if datetime.fromisoformat(row["ts"]) >= cutoff
        ]

    def _divergence_metrics(self, now: datetime) -> tuple[Decimal, Decimal]:
        if not self._price_ratio_history:
            return Decimal("0"), Decimal("0")

        current = Decimal(self._price_ratio_history[-1]["ratio"])
        day_ref = self._reference_ratio(now - timedelta(days=1))
        week_ref = self._reference_ratio(now - timedelta(days=7))

        day_div = self._pct_change(day_ref, current)
        week_div = self._pct_change(week_ref, current)
        return day_div, week_div

    def _reference_ratio(self, cutoff: datetime) -> Decimal:
        candidate: Decimal | None = None
        for row in self._price_ratio_history:
            ts = datetime.fromisoformat(row["ts"])
            if ts <= cutoff:
                candidate = Decimal(row["ratio"])
        if candidate is not None:
            return candidate
        return Decimal(self._price_ratio_history[0]["ratio"])

    @staticmethod
    def _pct_change(old: Decimal, new: Decimal) -> Decimal:
        if old <= 0:
            return Decimal("0")
        return abs((new - old) / old * Decimal("100"))

    def _effective_total_apy(self, analytics: Any) -> Decimal:
        fee_apy = Decimal(str(getattr(analytics.value, "fee_apy", 0)))
        if self.observed_total_apy_pct is not None:
            return self.observed_total_apy_pct
        return fee_apy

    def _effective_reward_apy(self, analytics: Any) -> Decimal:
        fee_apy = Decimal(str(getattr(analytics.value, "fee_apy", 0)))
        if self.observed_reward_apy_pct is not None:
            return self.observed_reward_apy_pct
        return fee_apy

    def _effective_safety_score(self) -> Decimal:
        if self.observed_safety_score is not None:
            return self.observed_safety_score
        return Decimal("100")

    def on_intent_executed(self, intent, success: bool, result):
        if not success:
            return
        intent_type = getattr(getattr(intent, "intent_type", None), "value", "")
        if intent_type == "LP_OPEN":
            position_id = getattr(result, "position_id", None)
            self._position_id = str(position_id) if position_id is not None else self._position_id
            lower = getattr(intent, "range_lower", None)
            upper = getattr(intent, "range_upper", None)
            self._range_lower = Decimal(str(lower)) if lower is not None else None
            self._range_upper = Decimal(str(upper)) if upper is not None else None
            self._apy_peak_pct = None
            self._reward_below_since = None
        elif intent_type == "LP_COLLECT_FEES":
            self._last_harvest_at = datetime.now(UTC)
        elif intent_type == "LP_CLOSE":
            self._position_id = None
            self._range_lower = None
            self._range_upper = None
            self._last_exit_at = datetime.now(UTC)
            self._apy_peak_pct = None
            self._reward_below_since = None

    def get_persistent_state(self):
        return {
            "position_id": self._position_id,
            "range_lower": str(self._range_lower) if self._range_lower is not None else None,
            "range_upper": str(self._range_upper) if self._range_upper is not None else None,
            "last_harvest_at": self._last_harvest_at.isoformat() if self._last_harvest_at else None,
            "last_exit_at": self._last_exit_at.isoformat() if self._last_exit_at else None,
            "apy_peak_pct": str(self._apy_peak_pct) if self._apy_peak_pct is not None else None,
            "reward_below_since": self._reward_below_since.isoformat() if self._reward_below_since else None,
            "price_ratio_history": self._price_ratio_history,
            "startup_open_attempted": self._startup_open_attempted,
            "startup_top_up_attempted": self._startup_top_up_attempted,
        }

    def load_persistent_state(self, state):
        if not state:
            return
        self._position_id = state.get("position_id")
        range_lower = state.get("range_lower")
        range_upper = state.get("range_upper")
        self._range_lower = Decimal(range_lower) if range_lower else None
        self._range_upper = Decimal(range_upper) if range_upper else None

        last_harvest = state.get("last_harvest_at")
        last_exit = state.get("last_exit_at")
        apy_peak = state.get("apy_peak_pct")
        reward_below = state.get("reward_below_since")
        self._last_harvest_at = datetime.fromisoformat(last_harvest) if last_harvest else None
        self._last_exit_at = datetime.fromisoformat(last_exit) if last_exit else None
        self._apy_peak_pct = Decimal(apy_peak) if apy_peak is not None else None
        self._reward_below_since = datetime.fromisoformat(reward_below) if reward_below else None
        self._price_ratio_history = list(state.get("price_ratio_history") or [])
        self._startup_open_attempted = bool(state.get("startup_open_attempted", False))
        self._startup_top_up_attempted = bool(state.get("startup_top_up_attempted", False))

    def get_open_positions(self):
        from almanak.framework.teardown import PositionInfo, PositionType, TeardownPositionSummary

        positions = []
        if self._position_id:
            positions.append(
                PositionInfo(
                    position_type=PositionType.LP,
                    position_id=str(self._position_id),
                    chain=self.chain,
                    protocol=self.protocol,
                    value_usd=Decimal("0"),
                    details={
                        "pool": self.pool,
                        "range_lower": str(self._range_lower) if self._range_lower is not None else None,
                        "range_upper": str(self._range_upper) if self._range_upper is not None else None,
                    },
                )
            )
        return TeardownPositionSummary(
            deployment_id=getattr(self, "deployment_id", "usdc_velvet_slipstream_yield"),
            timestamp=datetime.now(UTC),
            positions=positions,
        )

    def generate_teardown_intents(self, mode=None, market=None) -> list[Intent]:
        from almanak.framework.teardown import TeardownMode

        if not self._position_id:
            return []

        swap_slippage = Decimal("0.03") if mode == TeardownMode.HARD else Decimal("0.01")
        return [
            Intent.lp_close(
                position_id=self._position_id,
                pool=self.pool,
                collect_fees=True,
                protocol=self.protocol,
                chain=self.chain,
            ),
            Intent.swap(
                from_token=self.quote_token,
                to_token=self.base_token,
                amount="all",
                max_slippage=swap_slippage,
                protocol=self.protocol,
                chain=self.chain,
            ),
        ]

    def get_status(self) -> dict[str, Any]:
        return {
            "strategy": "usdc_velvet_slipstream_yield",
            "chain": self.chain,
            "pool": self.pool,
            "protocol": self.protocol,
            "position_id": self._position_id,
            "range_lower": str(self._range_lower) if self._range_lower is not None else None,
            "range_upper": str(self._range_upper) if self._range_upper is not None else None,
            "last_harvest_at": self._last_harvest_at.isoformat() if self._last_harvest_at else None,
            "last_exit_at": self._last_exit_at.isoformat() if self._last_exit_at else None,
            "force_action": self.force_action,
        }
