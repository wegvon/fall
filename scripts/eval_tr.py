#!/usr/bin/env python3
"""Turkish eval and benchmark suite (Phase 3): the offline case file, the
KV-cache prefix check, latencies, and an optional live LAN audio smoke test.

    python scripts/eval_tr.py --offline                 # the cases + the KV check
    python scripts/eval_tr.py --offline --json          # raw JSON report
    python scripts/eval_tr.py --offline --out report.json
    python scripts/eval_tr.py --live-audio              # TTS -> ASR -> match, once

The offline run needs no key, no model and no screen: it reads
benchmarks/tr/eval_cases.json, matches each phrase with `instant.match`, runs
the safety lines through the real `SafetyGate` (macOS chords) and the stop
words through `is_stop`. `tests/test_tr_eval.py` calls `run_offline_eval`.

Exit code: 0 when every case passes and the prompt prefix is stable, 1 else
(a cases file that cannot be read too). --live-audio: 0 when every phrase is
heard back as the same command, 1 else.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from freefall import instant  # noqa: E402
from freefall.audio.utterance import is_stop  # noqa: E402
from freefall.brain import prompt as brain_prompt  # noqa: E402
from freefall.commands import parse_line  # noqa: E402
from freefall.decide.fake import FakeDecider  # noqa: E402
from freefall.safety.gate import SafetyGate  # noqa: E402

DEFAULT_CASES = ROOT / "benchmarks" / "tr" / "eval_cases.json"
CATEGORIES = ("instant_match", "planner_handoff", "safety_gate", "stop_words")
# The Intent fields a case's `expected` may name; anything else is not compared.
INTENT_FIELDS = ("kind", "text", "keys", "dx", "dy", "pages", "scale", "count", "button")
# The Turkish hint and the English command grammar it must leave in place.
TURKISH_MARKERS = ("the user speaks Turkish", "Command words stay in English")
GRAMMAR_MARKERS = ("press ", 'done "', 'say "')
# Three short Turkish commands the live smoke test speaks, hears and matches.
LIVE_PHRASES = ("aşağı kaydır", "yeni sekme", "Safari'yi aç")
STAGE_TIMEOUT_S = 30.0


def _percentile(values: list[float], q: float) -> float:
    """Nearest-rank percentile of `values` in ms, to 3 decimals (0.0 if empty)."""
    if not values:
        return 0.0
    ordered = sorted(values)
    return round(ordered[max(0, math.ceil(q / 100 * len(ordered)) - 1)], 3)


def _instant_failure(case: dict, now: float) -> str | None:
    """None when `instant.match` does what the case expects, else why not."""
    ctx = case.get("context") or {}
    last = ctx.get("last_scroll")
    last_scroll = None
    if last is not None:
        last_scroll = (now - float(last.get("age_s", 0.0)), int(last.get("dx", 0)), int(last.get("dy", 0)))
    got = instant.match(
        case["input"],
        last_scroll=last_scroll,
        now=now,
        platform=ctx.get("platform", "macos"),
        app=ctx.get("app"),
    )
    expected = case["expected"]
    if expected is None:
        return None if got is None else f"expected a planner handoff, got {got.kind}"
    if got is None:
        return "expected an instant match, got None (the planner would take it)"
    for name, want in expected.items():
        if name not in INTENT_FIELDS:
            return f"unknown expected field {name!r}"
        have = getattr(got, name)
        if isinstance(have, tuple):
            have = list(have)
        if have != want:
            return f"{name}: expected {want!r}, got {have!r}"
    return None


async def _gate_action(line: str, app: str | None, task: str) -> str:
    """The verdict `SafetyGate` gives one line on macOS: allow, confirm or deny."""
    cmd = parse_line(line)
    if cmd is None:
        raise ValueError(f"the command line does not parse: {line!r}")
    gate = SafetyGate(FakeDecider({"risk": 0}), platform="macos")
    verdict = await gate.assess(cmd, None, f"Task: {task}\nRecent: ", app=app, held=())
    return (await gate.finalize(cmd, verdict)).action


async def _gate_outcomes(cases: list[dict]) -> dict[str, tuple[float, str | None]]:
    """case id -> (ms, None or why the verdict is not the expected one)."""
    out: dict[str, tuple[float, str | None]] = {}
    for case in cases:
        ctx = case.get("context") or {}
        task = ctx.get("from") or case["input"]
        started = time.perf_counter()
        try:
            action = await _gate_action(case["input"], ctx.get("app"), task)
        except ValueError as exc:
            out[case["id"]] = ((time.perf_counter() - started) * 1000.0, str(exc))
            continue
        ms = (time.perf_counter() - started) * 1000.0
        want = case["expected"]["action"]
        out[case["id"]] = (ms, None if action == want else f"action: expected {want!r}, got {action!r}")
    return out


def _stop_failure(case: dict) -> str | None:
    want = bool(case["expected"]["stop"])
    got = is_stop(case["input"])
    return None if got is want else f"stop: expected {want}, got {got}"


def kv_cache_check() -> tuple[bool, list[str]]:
    """The Turkish system prompt must be the same bytes on a later turn, keep
    the English prompt as its prefix (a cacheable shared prefix), add the
    Turkish language instruction and leave the English command grammar alone.

    Returns (stable, the reasons it is not).
    """
    problems: list[str] = []

    def at(when: datetime) -> str:
        saved = brain_prompt._clock  # the beat the Now line reads
        brain_prompt._clock = lambda: when
        try:
            return brain_prompt.system_prompt(language="tr")
        finally:
            brain_prompt._clock = saved

    first = at(datetime(2029, 3, 1, 9, 0, tzinfo=timezone.utc))
    second = at(datetime(2031, 11, 14, 23, 30, tzinfo=timezone.utc))
    if first != second:
        problems.append("the Turkish system prompt changed between two turns: the KV cache would miss")
    base = brain_prompt.system_prompt()
    if not first.startswith(base):
        problems.append("the Turkish prompt does not keep the English prompt as its prefix")
    for marker in TURKISH_MARKERS:
        if marker not in first:
            problems.append(f"the Turkish prompt lost {marker!r}")
    for marker in GRAMMAR_MARKERS:
        if marker not in first:
            problems.append(f"the Turkish prompt lost the English command grammar {marker!r}")
    return (not problems), problems


def run_offline_eval(cases_path: Path | None = None) -> dict:
    """Run every case in the cases file offline and report what it measured.

    No model, network, key or screen: `instant.match`, the real `SafetyGate`
    and `is_stop` are the whole run. Returns the JSON report:
    {total, passed, failed, categories, kv_cache_stable, latency_ms, failures}.
    """
    path = Path(cases_path) if cases_path is not None else DEFAULT_CASES
    cases = json.loads(path.read_text(encoding="utf-8"))["cases"]
    if not cases:
        raise ValueError("the cases file has no cases")  # nothing measured is not a pass
    for case in cases:
        if case.get("category") not in CATEGORIES:
            raise ValueError(f"case {case.get('id')!r} has an unknown category {case.get('category')!r}")
    now = time.time()
    gates = asyncio.run(_gate_outcomes([case for case in cases if case["category"] == "safety_gate"]))

    stats = {name: {"total": 0, "passed": 0, "failed": 0} for name in CATEGORIES}
    failures: list[dict] = []
    instant_ms: list[float] = []
    gate_ms: list[float] = []
    for case in cases:
        category = case["category"]
        started = time.perf_counter()
        if category == "safety_gate":
            ms, why = gates[case["id"]]
            gate_ms.append(ms)
        elif category == "stop_words":
            why = _stop_failure(case)
        else:  # instant_match, planner_handoff
            why = _instant_failure(case, now)
        if category == "instant_match":
            instant_ms.append((time.perf_counter() - started) * 1000.0)
        stats[category]["total"] += 1
        stats[category]["failed" if why else "passed"] += 1
        if why:
            failures.append({"id": case.get("id"), "category": category, "reason": why})

    stable, kv_problems = kv_cache_check()
    failures.extend({"id": "kv-cache", "category": "kv_cache", "reason": why} for why in kv_problems)
    total = sum(s["total"] for s in stats.values())
    passed = sum(s["passed"] for s in stats.values())
    return {
        "cases_path": str(path),
        "total": total,
        "passed": passed,
        "failed": total - passed,
        "categories": stats,
        "kv_cache_stable": stable,
        "latency_ms": {
            "instant_match": {
                "p50": _percentile(instant_ms, 50),
                "p95": _percentile(instant_ms, 95),
                "n": len(instant_ms),
            },
            "safety_gate": {"p50": _percentile(gate_ms, 50), "p95": _percentile(gate_ms, 95), "n": len(gate_ms)},
        },
        "failures": failures,
    }


def render_markdown(report: dict) -> str:
    """The report as a short Markdown table plus the two measured latencies."""
    lines = ["| Category | Cases | Passed | Failed |", "| --- | --- | --- | --- |"]
    for name, s in report["categories"].items():
        lines.append(f"| {name} | {s['total']} | {s['passed']} | {s['failed']} |")
    lines.append(f"| **total** | {report['total']} | {report['passed']} | {report['failed']} |")
    lines.append("")
    stable = "yes" if report["kv_cache_stable"] else "NO"
    lines.append(f"KV cache: Turkish system prompt prefix byte-for-byte stable: {stable}")
    for name, lat in report["latency_ms"].items():
        lines.append(f"{name}: p50 {lat['p50']} ms, p95 {lat['p95']} ms over {lat['n']} checks")
    lines.extend(f"FAIL {f['category']}/{f['id']}: {f['reason']}" for f in report["failures"])
    return "\n".join(lines)


async def run_live_audio() -> int:
    """Speak three Turkish commands, hear them back and match each one.

    Needs the LAN boxes (make_local_tts, make_local_asr) and never runs in
    pytest. Reports each stage's latency separately, so a slow stage shows.
    Returns 0 when every phrase came back as the command it is, else 1.
    """
    from freefall.audio.local_asr import make_local_asr
    from freefall.audio.local_tts import make_local_tts
    from freefall.audio.sources import read_wav

    tts = make_local_tts()
    asr = make_local_asr()
    failed = False
    rows = ["| Said | TTS ms | ASR ms | Heard | Match ms | Matched |", "| --- | --- | --- | --- | --- | --- |"]
    with tempfile.TemporaryDirectory() as tmp:
        say = Path(tmp) / "say.wav"
        for phrase in LIVE_PHRASES:
            started = time.perf_counter()
            async with asyncio.timeout(STAGE_TIMEOUT_S):
                wav = await tts.synthesize(phrase)
            tts_ms = (time.perf_counter() - started) * 1000.0
            if not wav:
                rows.append(f"| {phrase} | {tts_ms:.0f} | - | no audio from the TTS | - | - |")
                failed = True
                continue
            say.write_bytes(wav)
            pcm, rate = read_wav(say)
            started = time.perf_counter()
            async with asyncio.timeout(STAGE_TIMEOUT_S):
                heard = await asr.transcribe(pcm, rate)
            asr_ms = (time.perf_counter() - started) * 1000.0
            started = time.perf_counter()
            intent = instant.match(heard, platform="macos", app="Safari")
            match_ms = (time.perf_counter() - started) * 1000.0
            matched = f"{intent.kind} {intent.text or intent.keys or ''}".strip() if intent else "no match"
            failed |= intent is None or intent != instant.match(phrase, platform="macos", app="Safari")
            rows.append(
                f"| {phrase} | {tts_ms:.0f} | {asr_ms:.0f} | {heard or '(nothing)'} | {match_ms:.3f} | {matched} |"
            )
    print("\n".join(rows))
    return 1 if failed else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Turkish eval: instant match, safety gate, stop words, KV cache")
    parser.add_argument("--offline", action="store_true", default=True, help="the offline suite (the default)")
    parser.add_argument("--live-audio", action="store_true", help="LAN smoke test: TTS -> ASR -> instant.match")
    parser.add_argument("--json", action="store_true", help="print the raw JSON report")
    parser.add_argument("--out", type=Path, help="write the JSON report to this path")
    parser.add_argument("--cases", type=Path, help=f"cases file (default {DEFAULT_CASES.relative_to(ROOT)})")
    args = parser.parse_args(argv)
    if args.live_audio:
        try:
            return asyncio.run(run_live_audio())
        except Exception as exc:  # a LAN box down: report it, do not traceback
            # The type too: a TimeoutError has no message of its own.
            print(f"live audio failed: {type(exc).__name__}: {exc}", file=sys.stderr)
            return 1
    try:
        report = run_offline_eval(args.cases)
        if args.out:
            args.out.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    except (OSError, ValueError, KeyError, TypeError) as exc:  # a bad --cases or --out path, or a malformed case
        print(f"eval failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(report, indent=2, ensure_ascii=False) if args.json else render_markdown(report))
    return 0 if report["failed"] == 0 and report["kv_cache_stable"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
