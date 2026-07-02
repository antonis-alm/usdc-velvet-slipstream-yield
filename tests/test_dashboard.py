from __future__ import annotations

import importlib
import sys
import types
from unittest.mock import patch


def _import_dashboard_ui_module():
    sys.modules["streamlit"] = types.SimpleNamespace(
        title=lambda *args, **kwargs: None,
        caption=lambda *args, **kwargs: None,
        subheader=lambda *args, **kwargs: None,
        columns=lambda *args, **kwargs: [],
        metric=lambda *args, **kwargs: None,
    )

    templates_module = types.ModuleType("almanak.framework.dashboard.templates")
    templates_module.get_aerodrome_config = lambda **kwargs: {"config": kwargs}
    templates_module.prepare_lp_session_state = lambda *args, **kwargs: kwargs.get("session_state", {})
    templates_module.render_lp_dashboard = lambda *args, **kwargs: None
    sys.modules["almanak.framework.dashboard.templates"] = templates_module

    sys.modules.pop("dashboard.ui", None)
    module = importlib.import_module("dashboard.ui")
    return importlib.reload(module)


class _DummyColumn:
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


def test_dashboard_imports() -> None:
    ui_module = _import_dashboard_ui_module()
    assert callable(ui_module.render_custom_dashboard)


def test_render_custom_dashboard_uses_aerodrome_template() -> None:
    ui_module = _import_dashboard_ui_module()
    strategy_config = {
        "chain": "base",
        "protocol": "aerodrome_slipstream",
        "pool": "USDC/VELVET/1",
    }
    api_client = object()
    session_state = {"existing": True}
    template_config = object()
    prepared_state = {"prepared": True}

    with (
        patch("dashboard.ui.st.title") as mock_title,
        patch("dashboard.ui.st.caption") as mock_caption,
        patch("dashboard.ui._render_strategy_controls") as mock_controls,
        patch("dashboard.ui.get_aerodrome_config", return_value=template_config) as mock_get_config,
        patch("dashboard.ui.prepare_lp_session_state", return_value=prepared_state) as mock_prepare,
        patch("dashboard.ui.render_lp_dashboard") as mock_render,
    ):
        ui_module.render_custom_dashboard("dep-1", strategy_config, api_client, session_state)

    mock_title.assert_called_once_with("USDC-VELVET Aerodrome Slipstream Yield")
    mock_caption.assert_called_once_with(
        "Chain: base | Protocol: aerodrome_slipstream | Pool: USDC/VELVET/1"
    )
    mock_controls.assert_called_once_with(strategy_config)
    mock_get_config.assert_called_once_with(
        token0="USDC",
        token1="VELVET",
        pool_type="volatile",
        chain="base",
    )
    mock_prepare.assert_called_once_with(
        api_client,
        session_state=session_state,
        config=template_config,
        deployment_id="dep-1",
    )
    mock_render.assert_called_once_with(
        "dep-1",
        strategy_config,
        prepared_state,
        template_config,
        api_client=api_client,
    )


def test_render_strategy_controls_shows_required_controls() -> None:
    ui_module = _import_dashboard_ui_module()
    strategy_config = {
        "entry": {
            "min_total_apy_pct": 120,
            "min_reward_apy_pct": 80,
        },
        "sizing": {
            "max_portfolio_allocation_pct": 25,
        },
        "risk": {
            "max_single_day_price_divergence_pct": 8,
            "max_7d_price_divergence_pct": 18,
        },
        "exit": {
            "exit_if_total_apy_below_pct": 35,
            "exit_if_reward_apy_below_pct": 20,
        },
    }

    with (
        patch("dashboard.ui.st.subheader") as mock_subheader,
        patch("dashboard.ui.st.columns", return_value=[_DummyColumn(), _DummyColumn()]),
        patch("dashboard.ui.st.metric") as mock_metric,
    ):
        ui_module._render_strategy_controls(strategy_config)

    mock_subheader.assert_called_once_with("Strategy Controls")
    metric_labels = [call.args[0] for call in mock_metric.call_args_list]
    assert "Entry APY Floor" in metric_labels
    assert "Allocation Cap" in metric_labels
    assert "Divergence Guard (1D)" in metric_labels
    assert "Divergence Guard (7D)" in metric_labels
    assert "Exit Floors" in metric_labels
