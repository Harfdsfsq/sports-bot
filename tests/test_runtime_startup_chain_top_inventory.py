from app.services import runtime_startup_chain


def _installed_modules(monkeypatch, tmp_path):
    called = []
    monkeypatch.setattr(runtime_startup_chain, "REPORT_PATH", tmp_path / "chain.json")
    monkeypatch.setattr(runtime_startup_chain, "_install",
                        lambda module: called.append(module) or {"module": module, "status": "ok"})
    runtime_startup_chain.install_all()
    return called


def test_native_inventory_is_not_replaced_by_legacy_topup(monkeypatch, tmp_path):
    modules = _installed_modules(monkeypatch, tmp_path)
    assert 'app.services.top_inventory_runtime_scope_patch' not in modules
    assert modules.index('app.services.day_inventory_runtime_guard') < modules.index('app.services.progressive_coverage_runtime_patch')


def test_legacy_chain_keeps_final_production_guard(monkeypatch, tmp_path):
    modules = _installed_modules(monkeypatch, tmp_path)
    assert 'app.services.main_publish_strict_value_guard' not in modules
    assert modules.index('app.services.bzzoiro_exact_offer_bridge_patch') < modules.index('app.services.candidate_factory_runtime_diagnostics')
    assert modules[-1] == 'app.services.production_contract_runtime_guard'
