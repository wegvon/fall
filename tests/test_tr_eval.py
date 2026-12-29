"""scripts/eval_tr.py: the Turkish eval suite (Phase 3) runs offline against
benchmarks/tr_eval_cases.json and passes every case, and the Turkish system
prompt stays byte-for-byte the same across turns so the KV cache holds.

No model, key, screen or LAN box is needed: instant.match, the real SafetyGate
and is_stop are the whole run. --live-audio is not exercised here.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "eval_tr.py"
CASES = ROOT / "benchmarks" / "tr_eval_cases.json"
pytestmark = pytest.mark.skipif(not SCRIPT.exists(), reason="needs scripts/eval_tr.py")


@pytest.fixture(scope="module")
def eval_tr():
    sys.path.insert(0, str(SCRIPT.parent))
    spec = importlib.util.spec_from_file_location("eval_tr", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["eval_tr"] = mod
    spec.loader.exec_module(mod)
    yield mod
    sys.modules.pop("eval_tr", None)
    sys.path.remove(str(SCRIPT.parent))


@pytest.fixture(scope="module")
def report(eval_tr):
    return eval_tr.run_offline_eval(CASES)


def test_every_case_passes(report):
    assert report["total"] >= 35, report["failures"]
    assert report["failed"] == 0, report["failures"]
    assert report["passed"] == report["total"]


def test_the_turkish_prompt_prefix_is_stable_across_turns(report):
    assert report["kv_cache_stable"] is True


@pytest.mark.parametrize("category", ["instant_match", "planner_handoff", "safety_gate", "stop_words"])
def test_all_four_categories_are_present_and_passing(report, category):
    stats = report["categories"][category]
    assert stats["total"] > 0 and stats["failed"] == 0, category
    assert stats["passed"] == stats["total"], category
    assert report["latency_ms"], category


def test_the_case_file_covers_every_category():
    cases = json.loads(CASES.read_text(encoding="utf-8"))["cases"]
    seen = {case["category"] for case in cases}
    assert seen == {"instant_match", "planner_handoff", "safety_gate", "stop_words"}
    ids = [case["id"] for case in cases]
    assert len(ids) == len(set(ids)), "two cases share an id"
    for case in cases:
        assert {"id", "category", "input", "expected"} <= set(case), case["id"]


def test_the_latencies_are_measured_in_ms(report):
    for name in ("instant_match", "safety_gate"):
        lat = report["latency_ms"][name]
        assert lat["n"] > 0 and lat["p50"] <= lat["p95"] < 5000, (name, lat)


def test_the_kv_check_catches_a_moving_prompt(eval_tr, monkeypatch):
    """A prompt that reads the clock would break every cached turn: the check
    must say so, so it is not passing by accident."""
    from freefall.brain import prompt as brain_prompt

    calls = iter(range(100))
    monkeypatch.setattr(brain_prompt, "system_prompt", lambda **kw: f"a prompt that moves {next(calls)}")
    stable, problems = eval_tr.kv_cache_check()
    assert stable is False and problems


def test_the_cli_json_run_exits_zero(tmp_path):
    out = tmp_path / "report.json"
    env = dict(os.environ, PYTHONPATH=str(ROOT / "src"))
    run = subprocess.run(
        [sys.executable, str(SCRIPT), "--offline", "--json", "--out", str(out), "--cases", str(CASES)],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
    )
    assert run.returncode == 0, run.stderr
    printed = json.loads(run.stdout)
    assert printed["failed"] == 0 and printed["total"] >= 35
    assert json.loads(out.read_text(encoding="utf-8")) == printed


def test_the_markdown_run_names_every_failure(eval_tr, report):
    text = eval_tr.render_markdown(report)
    stops = report["categories"]["stop_words"]
    assert f"| stop_words | {stops['total']} | {stops['passed']} | {stops['failed']} |" in text
    assert "KV cache" in text and "stable" in text
    assert "FAIL" not in text
