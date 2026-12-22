# app/tests/test_relay_gas_fee.py — patch_relay_gas_fee
"""
The relay's gas-indexed fee: one formula, one knob, no floor, no percentage;
the submission rule (never more than displayed; stale quote refused); the
collector's state machine (collect after confirmation, waive on failure,
retry then fail). Pure unit: config via monkeypatch, prices stubbed, sqlite
for the bookkeeping, no chain.
"""
import sys
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text as sql_text
from sqlalchemy.orm import sessionmaker

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import fee_calculator as fc  # noqa: E402


@pytest.fixture(autouse=True)
def knobs(monkeypatch):
    import config
    monkeypatch.setattr(config, "RELAY_FEE_ENABLED", True)
    monkeypatch.setattr(config, "RELAY_FEE_MARKUP", 0.25)
    monkeypatch.setattr(config, "RELAY_FEE_CAP_VSP", 5.0)
    monkeypatch.setattr(config, "RELAY_FEE_PRICE_MAX_AGE_SEC", 3600)
    monkeypatch.setattr(fc, "_get_avax_price_usd", lambda: 10.47)
    monkeypatch.setattr(fc, "_get_vsp_price_usd", lambda db=None: 0.2012)
    fc._last_good["avax"] = (None, 0.0); fc._last_good["vsp"] = (None, 0.0)


GAS = 260_000          # execute 200k + collect 60k
GWEI = 25 * 10**9


class TestFormula:
    def test_gas_times_markup_only(self):
        q = fc.quote_relay_fee(GAS, GWEI)
        cost_vsp = GAS * GWEI / 1e18 * 10.47 / 0.2012
        assert q["fee_total_vsp"] == pytest.approx(cost_vsp * 1.25, abs=1e-6)   # values are rounded to 6 dp
        assert q["fee_vsp"] == q["fee_total_vsp"]            # nothing on-chain -> relay collects all
        assert q["gas_cost_vsp"] == pytest.approx(cost_vsp, abs=1e-6)
        assert q["markup"] == 0.25 and q["capped"] is False and q["enabled"] is True

    def test_no_floor_small_gas_small_fee(self):
        q = fc.quote_relay_fee(1_000, GWEI)
        assert 0 < q["fee_total_vsp"] < 0.01                 # 1k gas quotes ~0.0016 VSP: no 0.1 VSP floor anywhere

    def test_independent_of_action_value(self):
        # the function has no value argument at all: a 1 VSP and a 1,000 VSP action quote alike
        import inspect
        assert "value" not in inspect.signature(fc.quote_relay_fee).parameters

    def test_knob_moves_fee_linearly(self, monkeypatch):
        import config
        base = fc.quote_relay_fee(GAS, GWEI)["fee_total_vsp"]
        monkeypatch.setattr(config, "RELAY_FEE_MARKUP", 0.0)
        assert fc.quote_relay_fee(GAS, GWEI)["fee_total_vsp"] == pytest.approx(base / 1.25, abs=2e-6)

    def test_cap_is_a_ceiling_not_a_price(self, monkeypatch):
        import config
        monkeypatch.setattr(config, "RELAY_FEE_CAP_VSP", 0.01)
        q = fc.quote_relay_fee(GAS, GWEI)
        assert q["fee_total_vsp"] == 0.01 and q["capped"] is True

    def test_onchain_part_subtracted_during_transition(self):
        q = fc.quote_relay_fee(GAS, GWEI, onchain_fee_vsp=0.1)
        assert q["fee_vsp"] == pytest.approx(q["fee_total_vsp"] - 0.1, abs=1e-6)
        q2 = fc.quote_relay_fee(GAS, GWEI, onchain_fee_vsp=99.0)
        assert q2["fee_vsp"] == 0.0                           # never negative

    def test_disabled_means_zero(self, monkeypatch):
        import config
        monkeypatch.setattr(config, "RELAY_FEE_ENABLED", False)
        assert fc.quote_relay_fee(GAS, GWEI)["fee_total_vsp"] == 0.0

    def test_old_knobs_are_gone(self):
        import config
        for name in ("RELAY_FEE_MARGIN_PCT", "RELAY_FEE_MIN_VSP", "RELAY_FEE_TXN_PCT"):
            assert not hasattr(config, name), name
        assert not hasattr(fc, "compute_relay_fee")


class TestBilledGas:
    # patch_relay_gas_fee_4: Avalanche bills max(used, limit / 2)
    def test_half_limit_floor(self):
        assert fc.billed_gas(1_000_000, 21_000) == 500_000       # the self-transfer that proved the rule
        assert fc.billed_gas(1_600_000, 330_000) == 800_000      # tonight's stakes
        assert fc.billed_gas(45_758, 45_376) == 45_376           # a tightly sized tx bills what it used

    def test_relay_sizes_outer_limit_from_signed_gas(self):
        src = (ROOT / "relay.py").read_text()
        assert '"gas":   req.gas + 800_000' not in src
        assert '"gas":   outer_limit' in src and "outer_limit = int(req.gas) + RELAY_OUTER_GAS_OVERHEAD" in src
        assert "_billed_gas(outer_limit, exec_gas)" in src and '"gas_suggest": gas_suggest' in src
        cfg = (ROOT / "config.py").read_text()
        assert 'RELAY_OUTER_GAS_OVERHEAD' in cfg and 'RELAY_REQUEST_GAS_MARGIN' in cfg


class TestOracle:
    def test_refuses_without_vsp_price(self, monkeypatch):
        def boom(db=None):
            raise fc.FeeOracleUnavailable("no pool")
        monkeypatch.setattr(fc, "_get_vsp_price_usd", boom)
        with pytest.raises(fc.FeeOracleUnavailable):
            fc.quote_relay_fee(GAS, GWEI)

    def test_last_good_vsp_price_within_window(self, monkeypatch):
        # the real reader: pool read fails, but a price was remembered 10 minutes ago
        monkeypatch.delattr(fc, "_get_vsp_price_usd")
        import importlib; importlib.reload(fc)
        import time
        fc._last_good["vsp"] = (0.25, time.time() - 600)
        monkeypatch.setattr("chain.pool_price.read_pool_state", lambda: (_ for _ in ()).throw(RuntimeError("rpc")), raising=False)
        assert fc._get_vsp_price_usd() == 0.25
        fc._last_good["vsp"] = (0.25, time.time() - 7200)   # too old
        with pytest.raises(fc.FeeOracleUnavailable):
            fc._get_vsp_price_usd()


# ── submission rule (the relay module needs a chain; test the rule in isolation) ──

def charge_rule(recomputed: float, displayed, onchain: float, stale_factor=1.5, exempt=False):
    """The rule the relay applies (fee_calculator.relay_charge, called by relay._relay_async_sync): never more than
    displayed; stale if recomputed > displayed x factor; exempt pays nothing; the on-chain part is subtracted from what
    the relay collects. patch_relay_fee_quote_floor: this used to be a copy of the handler's lines kept in the test,
    which is how the two drifted apart (the copy never had the clause that let a negative quote through)."""
    from fee_calculator import relay_charge
    # patch_relay_quote_book: these cases describe a client that displays the quote the relay issued
    return relay_charge(recomputed, onchain, displayed, exempt, stale_factor, quote_is_ours=True)


class TestSubmissionRule:
    def test_never_more_than_displayed(self):
        assert charge_rule(0.40, 0.35, 0.0) == (0.35, 0.35)

    def test_recomputed_lower_wins(self):
        assert charge_rule(0.30, 0.35, 0.0) == (0.30, 0.30)

    def test_stale_quote_refused(self):
        with pytest.raises(ValueError):
            charge_rule(0.60, 0.35, 0.0)

    def test_no_display_means_recomputed(self):
        assert charge_rule(0.33, None, 0.0) == (0.33, 0.33)

    def test_transition_onchain_subtracted(self):
        total, relay_part = charge_rule(0.35, 0.35, 0.10)
        assert total == 0.35 and relay_part == pytest.approx(0.25)

    def test_exempt_pays_nothing(self):
        assert charge_rule(0.35, 0.35, 0.0, exempt=True) == (0.0, 0.0)

    def test_quote_uses_the_price_the_relay_pays(self):
        # patch_relay_gas_fee_2: EIP-1559 figure (baseFee + 1.5 x priority), as tx_signer sends; eth_gasPrice x 1.2 fallback
        src = (ROOT / "relay.py").read_text()
        i = src.index("def _gas_price_wei")
        body = src[i:src.index("def _quote_or_503")]
        # patch_relay_permit_means: the same figure now includes tx_signer's priority floor (relay_permits)
        assert "baseFeePerGas" in body and "quoted_gas_price_wei(" in body and "quoted_legacy_gas_price_wei(" in body
        assert "TX_PRIORITY_FLOOR_WEI" in body
        gw = (ROOT / "relay_gateway.py").read_text()
        assert '"feeCollector": _fee_collector()' in gw and '"basis": "gas"' in gw

    def test_gas_price_override_is_testnet_only(self):
        # patch_relay_gas_fee_3: the override replaces the read, and config refuses it on 43114
        src = (ROOT / "relay.py").read_text()
        i = src.index("def _gas_price_wei"); body = src[i:i + 1500]
        assert "RELAY_FEE_GAS_PRICE_OVERRIDE_WEI" in body and body.index("OVERRIDE_WEI") < body.index("baseFeePerGas")
        cfg = (ROOT / "config.py").read_text()
        assert 'int(CHAIN_ID) == 43114' in cfg and "must not be set on mainnet" in cfg

    def test_relay_source_contains_the_rule(self):
        src = (ROOT / "relay.py").read_text()
        assert "relay_charge(quote[\"fee_total_vsp\"], onchain_fee_vsp, body.fee_quote_vsp," in src  # patch_relay_fee_quote_floor
        assert "RELAY_FEE_QUOTE_STALE_FACTOR" in src
        assert "fee_quote_vsp=fee_total_vsp" in src
        assert 'collector' in src and '"basis": "gas"' in src


# ── collector state machine (sqlite) ──

SCHEMA = """
CREATE TABLE tx_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT, tx_hash TEXT NOT NULL UNIQUE, user_address TEXT NOT NULL,
  to_address TEXT NOT NULL, calldata TEXT NOT NULL, action_type TEXT NOT NULL, action_value REAL,
  status TEXT NOT NULL DEFAULT 'pending', block_number INTEGER, gas_used INTEGER, post_id INTEGER,
  error_message TEXT, submitted_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, resolved_at TEXT,
  fee_quote_vsp REAL, fee_charge_vsp REAL, fee_status TEXT NOT NULL DEFAULT 'none',
  fee_tx_hash TEXT, fee_attempts INTEGER NOT NULL DEFAULT 0, fee_error TEXT
);
"""
FEE_LOG = "CREATE TABLE relay_fee_log (id INTEGER PRIMARY KEY AUTOINCREMENT, tx_hash TEXT, user_address TEXT, fee_charged_vsp REAL, tx_type TEXT, gas_cost_avax REAL);"


@pytest.fixture
def db():
    engine = create_engine("sqlite:///:memory:", future=True)
    with engine.begin() as conn:
        conn.execute(sql_text(SCHEMA)); conn.execute(sql_text(FEE_LOG))
    s = sessionmaker(bind=engine, future=True)()
    yield s
    s.close()


def _row(db, h, status, charge, attempts=0):
    import tx_log
    rid = tx_log.record_pending(db, h, "0xUser", "0xTarget", "0x00", action_type="stake", action_value=1.0,
                                fee_quote_vsp=charge, fee_charge_vsp=charge)
    db.execute(sql_text("UPDATE tx_log SET status=:s, fee_attempts=:a WHERE id=:id"), {"s": status, "a": attempts, "id": rid})
    db.execute(sql_text("INSERT INTO relay_fee_log (tx_hash, user_address, tx_type) VALUES (:h, 'u', 'stake')"), {"h": h})
    db.commit()
    return rid


def _status(db, rid):
    return db.execute(sql_text("SELECT fee_status, fee_tx_hash, fee_attempts, fee_error FROM tx_log WHERE id=:id"), {"id": rid}).fetchone()


class TestCollector:
    def test_record_pending_sets_fee_status(self, db):
        import tx_log
        a = tx_log.record_pending(db, "0x01", "0xU", "0xT", "0x", "stake", 1.0, fee_quote_vsp=0.3, fee_charge_vsp=0.3)
        b = tx_log.record_pending(db, "0x02", "0xU", "0xT", "0x", "stake", 1.0, fee_quote_vsp=0.3, fee_charge_vsp=0.0)
        c = tx_log.record_pending(db, "0x03", "0xU", "0xT", "0x", "stake", 1.0)
        assert _status(db, a)[0] == "pending" and _status(db, b)[0] == "none" and _status(db, c)[0] == "none"

    def test_collects_confirmed_only_and_fills_fee_log(self, db):
        from fee_collector import collect_due_fees
        confirmed = _row(db, "0xaa", "confirmed", 0.3)
        pending = _row(db, "0xbb", "pending", 0.3)
        sent = []
        out = collect_due_fees(db, send=lambda user, wei: sent.append((user, wei)) or "0xfee1")
        assert out["collected"] == 1 and sent == [("0xuser", int(0.3e18))]
        assert _status(db, confirmed)[:2] == ("collected", "0xfee1")
        assert _status(db, pending)[0] == "pending"
        charged = db.execute(sql_text("SELECT fee_charged_vsp FROM relay_fee_log WHERE tx_hash='0xaa'")).scalar()
        assert charged == pytest.approx(0.3)
        # second pass: nothing to do, nothing double-charged
        out2 = collect_due_fees(db, send=lambda u, w: "0xdup")
        assert out2["collected"] == 0 and _status(db, confirmed)[1] == "0xfee1"

    def test_reverted_and_dropped_are_waived(self, db):
        from fee_collector import collect_due_fees
        r = _row(db, "0xcc", "reverted", 0.3); d = _row(db, "0xdd", "dropped", 0.3)
        out = collect_due_fees(db, send=lambda u, w: pytest.fail("must not send"))
        assert out["waived"] == 2 and _status(db, r)[0] == "waived" and _status(db, d)[0] == "waived"

    def test_retry_then_fail(self, db, monkeypatch):
        import fee_collector
        monkeypatch.setattr(fee_collector, "MAX_ATTEMPTS", 2)
        rid = _row(db, "0xee", "confirmed", 0.3)
        def boom(u, w): raise RuntimeError("nonce too low")
        out1 = collect_due_fees = fee_collector.collect_due_fees(db, send=boom)
        assert out1["retried"] == 1 and _status(db, rid)[0] == "pending" and _status(db, rid)[2] == 1
        out2 = fee_collector.collect_due_fees(db, send=boom)
        assert out2["failed"] == 1 and _status(db, rid)[0] == "failed" and "nonce too low" in _status(db, rid)[3]
        out3 = fee_collector.collect_due_fees(db, send=boom)   # final: not retried again
        assert out3["failed"] == 0 and out3["retried"] == 0

    def test_disabled_collects_nothing(self, db, monkeypatch):
        import config
        from fee_collector import collect_due_fees
        monkeypatch.setattr(config, "RELAY_FEE_ENABLED", False)
        rid = _row(db, "0xff", "confirmed", 0.3)
        out = collect_due_fees(db, send=lambda u, w: pytest.fail("disabled"))
        assert out["collected"] == 0 and _status(db, rid)[0] == "pending"
