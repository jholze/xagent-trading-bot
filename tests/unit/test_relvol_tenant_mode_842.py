"""#842 (KLTB-13): per-tenant gainer_relvol mode via committed ``tenant_modes``.

No network, no Mongo. Fixture configs only; the committed-config test reads config.json read-only.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from core.tenant_context import tenant_context
from services.gainer_signal.bot_http import process_gainer_signal
from services.gainer_universe import relvol_shadow as m

REPO = Path(__file__).resolve().parents[2]


def _cfg(**block):
    base = {"enabled": True, "mode": "trade", "tenant_modes": {"tenant_b": "shadow"}}
    base.update(block)
    return {"gainer_relvol_shadow": base}


@pytest.fixture(autouse=True)
def _no_env(monkeypatch):
    monkeypatch.delenv("GAINER_RELVOL_MODE", raising=False)
    monkeypatch.delenv("GAINER_RELVOL_ENABLED", raising=False)


# AC1 -----------------------------------------------------------------------
def test_ac1_tenant_modes_entry_wins_over_mode():
    assert m.relvol_shadow_config(_cfg(), tenant_id="tenant_b")["mode"] == "shadow"


def test_ac1_unlisted_tenant_keeps_mode():
    out = m.relvol_shadow_config(_cfg(), tenant_id="tenant_a")
    assert out["mode"] == "trade"
    assert out["mode_source"] == "mode"


def test_ac1_tenant_mode_override_wins_over_tenant_modes():
    cfg = _cfg(tenant_mode_override="trade")
    assert m.relvol_shadow_config(cfg, tenant_id="tenant_b")["mode"] == "trade"


def test_ac1_tenant_id_from_active_context():
    with tenant_context("tenant_b"):
        assert m.relvol_shadow_config(_cfg())["mode"] == "shadow"
    with tenant_context("tenant_a"):
        assert m.relvol_shadow_config(_cfg())["mode"] == "trade"


# AC2 -----------------------------------------------------------------------
@pytest.mark.parametrize("bad", ["on", "yes", "1", True, 1, "enforce", "TRADEX"])
def test_ac2_unknown_tenant_value_is_shadow(bad):
    cfg = _cfg(tenant_modes={"tenant_b": bad})
    assert m.relvol_shadow_config(cfg, tenant_id="tenant_b")["mode"] == "shadow"


@pytest.mark.parametrize("blank", [None, "", "  ", "null", "none"])
def test_ac2_blank_tenant_value_falls_through(blank):
    cfg = _cfg(tenant_modes={"tenant_b": blank})
    assert m.relvol_shadow_config(cfg, tenant_id="tenant_b")["mode"] == "trade"


def test_ac2_blank_override_falls_through_to_tenant_modes():
    cfg = _cfg(tenant_mode_override="")
    assert m.relvol_shadow_config(cfg, tenant_id="tenant_b")["mode"] == "shadow"


# AC3 -----------------------------------------------------------------------
def test_ac3_env_cannot_loosen_tenant_mode():
    with patch.dict(os.environ, {"GAINER_RELVOL_MODE": "trade"}):
        assert m.relvol_shadow_config(_cfg(), tenant_id="tenant_b")["mode"] == "shadow"


def test_ac3_env_can_tighten_tenant_mode():
    with patch.dict(os.environ, {"GAINER_RELVOL_MODE": "off"}):
        assert m.relvol_shadow_config(_cfg(), tenant_id="tenant_b")["mode"] == "off"


def test_ac3_env_still_last_word_without_tenant_mode():
    cfg = _cfg(mode="shadow")
    with patch.dict(os.environ, {"GAINER_RELVOL_MODE": "trade"}):
        assert m.relvol_shadow_config(cfg, tenant_id="tenant_a")["mode"] == "trade"


# AC4 -----------------------------------------------------------------------
def test_ac4_committed_config_henry_shadow_default_trade():
    raw = json.loads((REPO / "config.json").read_text())
    assert m.relvol_shadow_config(raw, tenant_id="henry")["mode"] == "shadow"
    assert m.relvol_shadow_config(raw, tenant_id="default")["mode"] == "trade"


def test_ac4_tenant_body_copy_of_mode_trade_does_not_unpin_henry():
    """A tenant body that sets mode=trade (henry's patch script) still yields shadow."""
    raw = json.loads((REPO / "config.json").read_text())
    block = dict(raw["gainer_relvol_shadow"])
    block["mode"] = "trade"
    assert m.relvol_shadow_config({"gainer_relvol_shadow": block}, tenant_id="henry")["mode"] == "shadow"


# AC5 -----------------------------------------------------------------------
def _signal():
    return {"symbol": "AAA/USDT", "last": 1.0, "quote_vol": 2_000_000, "qvol_1h": 200_000,
            "source": "gainer_relvol", "trigger": "relvol_ws", "eligible": True}


def test_ac5_consume_path_rejects_shadow_tenant_without_buy():
    buy = MagicMock()
    with tenant_context("tenant_b"):
        body, status = process_gainer_signal(
            _signal(), config=_cfg(), positions=[], gainer_buys_today=0, execute_buy=buy
        )
    assert status == 409
    assert body["message"] == "relvol_disabled"
    assert "mode=shadow" in body["reject_reason"]
    buy.assert_not_called()


def test_ac5_consume_path_unlisted_tenant_not_rejected_by_mode():
    with tenant_context("tenant_a"):
        body, _ = process_gainer_signal(
            _signal(), config=_cfg(), positions=[], gainer_buys_today=0, execute_buy=MagicMock()
        )
    assert body.get("message") != "relvol_disabled"


# AC6 -----------------------------------------------------------------------
def test_ac6_ohlcv_path_rechecks_mode_per_tenant():
    sig = {"symbol": "AAA/USDT", "price": 1.0, "qvol": 200_000, "abs_vol_24h_est": 2_000_000}
    out = m.try_execute_relvol_buy(sig, _cfg(), tenant_id="tenant_b")
    assert out["executed"] is False
    assert out["message"] == "not_trade_mode"
    assert out["tenant_id"] == "tenant_b"


# N3 (review) ----------------------------------------------------------------
@pytest.mark.parametrize("key", ["Henry", "HENRY", " henry "])
def test_n3_tenant_modes_keys_match_case_insensitive(key):
    cfg = _cfg(tenant_modes={key: "shadow"})
    assert m.relvol_shadow_config(cfg, tenant_id="henry")["mode"] == "shadow"


@pytest.mark.parametrize("bad_shape", ["shadow", ["henry"], 1, True])
def test_n3_non_dict_tenant_modes_is_shadow_for_every_tenant(bad_shape):
    cfg = _cfg(tenant_modes=bad_shape)
    for tid in ("henry", "default", "tenant_a"):
        out = m.relvol_shadow_config(cfg, tenant_id=tid)
        assert out["mode"] == "shadow"
        assert out["mode_source"] == "tenant"


def test_n3_null_tenant_modes_falls_through_to_mode():
    cfg = _cfg(tenant_modes=None)
    assert m.relvol_shadow_config(cfg, tenant_id="henry")["mode"] == "trade"


def test_env_shadow_tightens_tenant_mode_override_trade():
    cfg = _cfg(tenant_mode_override="trade")
    with patch.dict(os.environ, {"GAINER_RELVOL_MODE": "shadow"}):
        assert m.relvol_shadow_config(cfg, tenant_id="tenant_b")["mode"] == "shadow"
