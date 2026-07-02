"""USDC-VELVET Aerodrome Slipstream dashboard."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import streamlit as st

from almanak.framework.dashboard.templates import (
    get_aerodrome_config,
    prepare_lp_session_state,
    render_lp_dashboard,
)


def _to_decimal(value: Any, default: str) -> Decimal:
    try:
        return Decimal(str(value))
    except Exception:
        return Decimal(default)


def _parse_pool_tokens(pool: str) -> tuple[str, str]:
    parts = [part.strip() for part in pool.split("/") if part.strip()]
    if len(parts) >= 2:
        return parts[0], parts[1]
    return "USDC", "VELVET"


def _render_strategy_controls(strategy_config: dict[str, Any]) -> None:
    st.subheader("Strategy Controls")

    entry_total_apy = _to_decimal(strategy_config.get("entry", {}).get("min_total_apy_pct", 120), "120")
    entry_reward_apy = _to_decimal(strategy_config.get("entry", {}).get("min_reward_apy_pct", 80), "80")
    allocation_cap = _to_decimal(strategy_config.get("sizing", {}).get("max_portfolio_allocation_pct", 25), "25")
    divergence_1d = _to_decimal(strategy_config.get("risk", {}).get("max_single_day_price_divergence_pct", 8), "8")
    divergence_7d = _to_decimal(strategy_config.get("risk", {}).get("max_7d_price_divergence_pct", 18), "18")
    exit_total_apy = _to_decimal(strategy_config.get("exit", {}).get("exit_if_total_apy_below_pct", 35), "35")
    exit_reward_apy = _to_decimal(strategy_config.get("exit", {}).get("exit_if_reward_apy_below_pct", 20), "20")

    col1, col2 = st.columns(2)
    with col1:
        st.metric("Entry APY Floor", f"{entry_total_apy:.2f}% total")
        st.metric("Entry Reward Floor", f"{entry_reward_apy:.2f}% reward")
        st.metric("Allocation Cap", f"{allocation_cap:.2f}%")

    with col2:
        st.metric("Divergence Guard (1D)", f"{divergence_1d:.2f}%")
        st.metric("Divergence Guard (7D)", f"{divergence_7d:.2f}%")
        st.metric("Exit Floors", f"{exit_total_apy:.2f}% total / {exit_reward_apy:.2f}% reward")


def render_custom_dashboard(
    deployment_id: str,
    strategy_config: dict[str, Any],
    api_client: Any,
    session_state: dict[str, Any],
) -> None:
    st.title("USDC-VELVET Aerodrome Slipstream Yield")

    chain = str(strategy_config.get("chain", "base"))
    protocol = str(strategy_config.get("protocol", "aerodrome_slipstream"))
    pool = str(strategy_config.get("pool", "USDC/VELVET/1"))
    token0, token1 = _parse_pool_tokens(pool)

    st.caption(f"Chain: {chain} | Protocol: {protocol} | Pool: {pool}")
    _render_strategy_controls(strategy_config)

    config = get_aerodrome_config(
        token0=token0,
        token1=token1,
        pool_type="volatile",
        chain=chain,
    )

    prepared_session_state = prepare_lp_session_state(
        api_client,
        session_state=session_state,
        config=config,
        deployment_id=deployment_id,
    )

    render_lp_dashboard(
        deployment_id,
        strategy_config,
        prepared_session_state,
        config,
        api_client=api_client,
    )
