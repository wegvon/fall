"""scripts/eval_tr.py: the Turkish eval suite (Phase 3) runs offline against
benchmarks/tr/eval_cases.json and passes every case, and the Turkish system
prompt stays byte-for-byte the same across turns so the KV cache holds.

No model, key, screen or LAN box is needed: instant.match, the real SafetyGate
and is_stop are the whole run. --live-audio runs here with a stand-in TTS and
ASR only.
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
CASES = ROOT / "benchmarks" / "tr" / "eval_cases.json"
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


@pytest.mark.parametrize("text", [None, "not json", '{"cases": []}', '{"cases": [{"category": "stop_words"}]}'])
def test_a_bad_cases_file_is_one_line_and_exit_one(eval_tr, tmp_path, capsys, text):
    path = tmp_path / "cases.json"
    if text is not None:
        path.write_text(text, encoding="utf-8")
    assert eval_tr.main(["--cases", str(path)]) == 1
    captured = capsys.readouterr()
    assert captured.err.startswith("eval failed: ") and captured.err.count("\n") == 1
    assert captured.out == ""


@pytest.mark.parametrize("fault, code", [(None, 0), ("silent", 1), ("misheard", 1), ("timeout", 1)])
def test_live_audio_exits_zero_only_when_every_phrase_comes_back(eval_tr, monkeypatch, tmp_path, capsys, fault, code):
    from freefall.audio import local_asr, local_tts
    from freefall.audio.sources import write_wav

    write_wav(tmp_path / "a.wav", b"\0\0" * 160, 16000)
    said = []

    class Box:
        async def synthesize(self, text):
            if fault == "timeout":
                raise TimeoutError
            said.append(text)
            return b"" if fault == "silent" else (tmp_path / "a.wav").read_bytes()

        async def transcribe(self, pcm, rate):
            return "yukarı kaydır" if fault == "misheard" else said[-1]

    monkeypatch.setattr(local_tts, "make_local_tts", Box)
    monkeypatch.setattr(local_asr, "make_local_asr", Box)
    assert eval_tr.main(["--live-audio"]) == code
    if fault == "timeout":
        assert "TimeoutError" in capsys.readouterr().err


def test_the_markdown_run_names_every_failure(eval_tr, report):
    text = eval_tr.render_markdown(report)
    stops = report["categories"]["stop_words"]
    assert f"| stop_words | {stops['total']} | {stops['passed']} | {stops['failed']} |" in text
    assert "KV cache" in text and "stable" in text
    assert "FAIL" not in text
