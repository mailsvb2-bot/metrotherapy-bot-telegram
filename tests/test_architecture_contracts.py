from __future__ import annotations

import importlib


def test_fsm_states_have_single_identity():
    compat = importlib.import_module('handlers.states')
    canonical = importlib.import_module('handlers.text_input_parts.states')
    assert compat.InputState is canonical.InputState
    assert compat.AdminInputState is canonical.AdminInputState
    assert compat.MarketingCopyState is canonical.MarketingCopyState
    assert compat.RolesInputState is canonical.RolesInputState


def test_db_core_does_not_import_writer_eagerly():
    import services.db.core as core
    assert not hasattr(core, '_enqueue')


def test_architecture_contract_validator_imports():
    mod = importlib.import_module('services.validators.architecture')
    assert callable(mod.validate_architecture_contracts)


def test_engine_job_dispatch_contract_guardrail():
    from services.validators.architecture import validate_engine_job_dispatch_contract

    validate_engine_job_dispatch_contract(strict=True)


def test_engine_demo_send_has_no_unreachable_demo_sent_log():
    from pathlib import Path

    source = Path("core/engine.py").read_text(encoding="utf-8")
    assert 'return\n\n        await asyncio.to_thread(log_event, user_id, "demo_sent"' not in source


def test_decision_core_job_policy_matches_engine_registry():
    from core.ai.decision_core import allowed_engine_job_types
    from core.engine import Engine

    assert set(allowed_engine_job_types()) == set(Engine()._job_handlers())


def test_decision_core_engine_job_policy_allows_registry_jobs_and_denies_unknown():
    from core.ai.decision_core import DecisionCore

    core = DecisionCore.instance()
    allowed = core.decide({"intent": "engine_job_execute", "job_type": "demo_send", "user_id": 0})
    denied = core.decide({"intent": "engine_job_execute", "job_type": "ghost_job", "user_id": 0})

    assert allowed.payload["type"] == "job_execution_allowed"
    assert allowed.meta["policy"] == "engine_job_registry_v1"
    assert denied.payload["type"] == "job_execution_denied"
    assert denied.payload["reason"] == "unknown_job_type"


def test_architecture_contracts_reuses_one_python_file_scan(monkeypatch):
    from pathlib import Path
    from services.validators import architecture as mod

    files = [Path("/tmp/one.py"), Path("/tmp/two.py")]
    calls = {"scan": 0}
    seen: list[object] = []

    def scan():
        calls["scan"] += 1
        return files

    monkeypatch.setattr(mod, "_py_files", scan)
    monkeypatch.setattr(mod, "validate_no_embedded_secrets", lambda **_: None)
    monkeypatch.setattr(mod, "validate_public_payment_base_url", lambda **_: None)
    monkeypatch.setattr(
        mod,
        "validate_single_decision_core",
        lambda **kwargs: seen.append(kwargs["py_files"]),
    )
    monkeypatch.setattr(
        mod,
        "validate_no_duplicate_fsm_states",
        lambda **kwargs: seen.append(kwargs["py_files"]),
    )
    monkeypatch.setattr(
        mod,
        "validate_runtime_has_no_raw_network",
        lambda **kwargs: seen.append(kwargs["py_files"]),
    )
    monkeypatch.setattr(mod, "validate_engine_job_dispatch_contract", lambda **_: None)

    mod.validate_architecture_contracts(strict=True)

    assert calls["scan"] == 1
    assert seen == [files, files, files]


def test_architecture_validators_accept_prepared_python_file_list(tmp_path, monkeypatch):
    from services.validators import architecture as mod

    monkeypatch.setattr(mod, "PROJECT_ROOT", tmp_path)

    decision = tmp_path / "core" / "ai" / "decision_core.py"
    decision.parent.mkdir(parents=True)
    decision.write_text("class DecisionCore:\n    pass\n", encoding="utf-8")

    safe_runtime = tmp_path / "runtime" / "safe.py"
    safe_runtime.parent.mkdir(parents=True)
    safe_runtime.write_text("def run():\n    return 1\n", encoding="utf-8")

    states = tmp_path / "handlers" / "states.py"
    states.parent.mkdir(parents=True)
    states.write_text(
        "class StatesGroup:\n    pass\n\nclass InputState(StatesGroup):\n    pass\n",
        encoding="utf-8",
    )

    files = [decision, safe_runtime, states]
    mod.validate_single_decision_core(strict=True, py_files=files)
    mod.validate_no_duplicate_fsm_states(strict=True, py_files=files)
    mod.validate_runtime_has_no_raw_network(strict=True, py_files=files)
