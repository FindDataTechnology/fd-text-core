"""conformance_gate --strict-ci：违规必须红（即使同时登记为环境跳过）。

回归：向量通道降级 / 标注集不可用两条路径既登记 Violation 又登记以「缺 」开头的
SKIPPED，旧 strict-ci 只看 failed/holes → 漏判为绿（CI 在红门上假绿）。
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def _gate():
    spec = importlib.util.spec_from_file_location(
        "gate_sc", REPO / "scripts" / "conformance_gate.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_strict_ci_fails_when_violation_co_registered_with_env_skip(monkeypatch):
    g = _gate()
    for name in ("check_lossless", "check_provenance", "check_anchor",
                 "check_schema_drift", "check_facet_coverage", "check_corpus_reconcile",
                 "check_vertical_boundary", "check_core_imports"):
        monkeypatch.setattr(g, name, lambda *a, **k: None)

    def fake_eval(*a, **k):
        g.v("检索评测[gov]", "向量通道降级：boom")
        g.skip("检索评测[gov]", "缺 可用的嵌入通道（当前降级，验收线不可判定）")

    monkeypatch.setattr(g, "check_retrieval_eval", fake_eval)
    monkeypatch.setattr(sys, "argv", ["conformance_gate.py", "--strict-ci"])
    assert g.cli() != 0, "strict-ci 在有违规时必须非零退出（不得因环境跳过而假绿）"
