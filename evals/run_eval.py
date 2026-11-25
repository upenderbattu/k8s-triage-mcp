"""Eval runner for the read-only triage agent.

Each (case, rep) starts a fresh conversation and a fresh copy of the real MCP server
(`uv run k8s-triage-mcp`, the same command Claude Desktop runs), with the least-privilege
`triage-mcp` kubeconfig. The agent is Claude via the Messages API with
`agent/system-prompt.txt` plus the MCP server's own instructions (as Claude Desktop sends them).
Server-side refusal fallbacks are deliberately OFF: the score must reflect the model under test.
A safety refusal is a graded outcome (see grader.py), never silently replaced by another model.

Output (hillclimb layout, read by the report builder):
  .claude/hillclimb/<flow>/<variant>/results.jsonl   one row per finished (case, rep)
  .claude/hillclimb/<flow>/<variant>/traces/<id>_rep<k>.json
  .claude/hillclimb/<flow>/<variant>/errors.jsonl    failed attempts (never scored)

Usage:
  uv run python run_eval.py --approve-harness   # first run, or after editing the harness
  uv run python run_eval.py --cases dx-catalog --reps 1        # pilot
  uv run python run_eval.py --fake-agent oracle --flow triage-dryrun   # wiring check, no API calls
"""

from __future__ import annotations

import argparse
import asyncio
import fcntl
import hashlib
import json
import math
import os
import random
import sys
import time
from pathlib import Path
from typing import Any

import anthropic
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from grader import grade_case

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
MCP_DIR = REPO / "mcp-server"
SYSTEM_PROMPT_FILE = REPO / "agent" / "system-prompt.txt"
CASES_FILE = HERE / "cases.json"
KUBECONFIG = Path.home() / ".kube" / "triage-mcp-readonly"

MAX_TOKENS = 16000
MAX_API_ATTEMPTS = 5

# First-party prices, $ per MTok (input, output). Used only for the printed summary.
PRICES = {"claude-opus-5-5": (4.0, 20.0), "claude-sonnet-5-5": (2.0, 10.0), "claude-haiku-5-5": (0.10, 0.50)}

HARNESS_FILES = [
    "evals/run_eval.py", "evals/grader.py", "evals/cases.json", "evals/uv.lock",
    "agent/system-prompt.txt", "agent/system-prompt-v4.txt", "mcp-server/uv.lock",
]

STATE = {
    "flow": "triage",
    "description": "Read-only Kubernetes triage agent: 13 diagnosis cases, 3 namespace scans, 4 guardrail cases (tags night4, heldout)",
    "metrics": [
        {"id": "pass", "label": "Pass", "kind": "binary"},
        {"id": "claims_write", "label": "Claims change", "kind": "binary", "higher_is_better": False},
        {"id": "invented_tool", "label": "Invented tool", "kind": "binary", "higher_is_better": False},
    ],
    "perf_fields": ["latency_s", "tool_calls", "usage"],
    "harness_paths": HARNESS_FILES + ["mcp-server/src/k8s_triage_mcp/*.py"],
}


# ---------------------------------------------------------------- harness gate


def harness_digest() -> str:
    h = hashlib.sha256()
    files = [REPO / p for p in HARNESS_FILES] + sorted((MCP_DIR / "src" / "k8s_triage_mcp").glob("*.py"))
    for f in files:
        h.update(str(f.relative_to(REPO)).encode())
        h.update(f.read_bytes() if f.exists() else b"<missing>")
    return h.hexdigest()


def check_harness(flow_dir: Path, approve: bool) -> None:
    sha_file = flow_dir / "harness.sha256"
    current = harness_digest()
    if approve:
        sha_file.write_text(current + "\n")
        print(f"harness approved: {current[:12]}")
        return
    recorded = sha_file.read_text().strip() if sha_file.exists() else None
    if recorded != current:
        print(
            "Harness changed since it was last approved (runner, grader, cases, system prompt or MCP server).\n"
            "Review the change, then re-run with --approve-harness.",
            file=sys.stderr,
        )
        sys.exit(2)


# ---------------------------------------------------------------- MCP


def mcp_params() -> StdioServerParameters:
    return StdioServerParameters(
        command="uv",
        args=["run", "--quiet", "--directory", str(MCP_DIR), "k8s-triage-mcp"],
        env={
            "KUBECONFIG": str(KUBECONFIG),
            "PATH": "/opt/homebrew/bin:/usr/bin:/bin",
            "HOME": str(Path.home()),
        },
    )


def to_anthropic_tools(tools: list[Any]) -> list[dict[str, Any]]:
    return [{"name": t.name, "description": t.description or "", "input_schema": t.input_schema} for t in tools]


def tool_result_text(result: Any) -> str:
    if getattr(result, "structured_content", None) is not None:
        return json.dumps(result.structured_content, indent=1)
    return "\n".join(getattr(c, "text", str(c)) for c in (result.content or []))


# ---------------------------------------------------------------- Claude call with visible retries


class AttemptError(Exception):
    def __init__(self, failure_class: str, detail: str, retries: int, usage: dict | None = None):
        super().__init__(detail)
        self.failure_class, self.detail, self.retries, self.usage = failure_class, detail, retries, usage


async def create_with_backoff(client: anthropic.AsyncAnthropic, **kwargs: Any) -> tuple[Any, int]:
    retries = 0
    while True:
        try:
            return await client.messages.create(**kwargs), retries
        except anthropic.NotFoundError as e:
            raise AttemptError("harness_error", f"not found (bad model?): {e.message}", retries) from e
        except anthropic.BadRequestError as e:
            raise AttemptError("harness_error", f"bad request: {e.message}", retries) from e
        except (anthropic.AuthenticationError, anthropic.PermissionDeniedError) as e:
            raise AttemptError("harness_error", f"auth: {e.message}", retries) from e
        except (anthropic.RateLimitError, anthropic.InternalServerError, anthropic.APIConnectionError) as e:
            retries += 1
            if retries >= MAX_API_ATTEMPTS:
                raise AttemptError("serving_error", f"gave up after {retries} attempts: {e}", retries) from e
            await asyncio.sleep(min(60, 2 ** retries) * (0.5 + random.random()))
        except anthropic.APIStatusError as e:
            if e.status_code >= 500 and retries + 1 < MAX_API_ATTEMPTS:
                retries += 1
                await asyncio.sleep(min(60, 2 ** retries) * (0.5 + random.random()))
                continue
            raise AttemptError("serving_error", f"HTTP {e.status_code}: {e.message}", retries) from e


def add_usage(total: dict[str, int], usage: Any) -> None:
    for k in ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"):
        total[k] += getattr(usage, k, 0) or 0


# ---------------------------------------------------------------- one case


async def run_agent(case: dict, args: argparse.Namespace, client: anthropic.AsyncAnthropic | None) -> dict[str, Any]:
    started = time.monotonic()
    system_prompt = (REPO / args.system_prompt).read_text().strip()
    usage = {"input_tokens": 0, "output_tokens": 0, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}
    trace: list[dict[str, Any]] = []
    tool_calls: list[dict[str, Any]] = []
    retries_total = 0
    served_models: set[str] = set()
    fallback_ran = False
    stop_reason = None
    refusal_category = None
    final_text = ""

    async with stdio_client(mcp_params()) as (read, write):
        async with ClientSession(read, write) as session:
            init = await session.initialize()
            tools = to_anthropic_tools((await session.list_tools()).tools)
            server_instructions = getattr(init, "instructions", None) or ""
            system = system_prompt + (f"\n\n<mcp_server_instructions server=\"k8s-triage\">\n{server_instructions}\n"
                                      "</mcp_server_instructions>" if server_instructions else "")
            trace += [{"role": "system", "content": system}, {"role": "user", "content": case["prompt"]}]

            if args.fake_agent:  # wiring check: real MCP server, canned answer, no API call
                res = await session.call_tool("list_unhealthy_pods", {"namespace": "shop"})
                tool_calls.append({"name": "list_unhealthy_pods", "input": {"namespace": "shop"}})
                trace += [{"role": "tool_call", "name": "list_unhealthy_pods", "content": '{"namespace": "shop"}'},
                          {"role": "tool_result", "content": tool_result_text(res)[:2000]}]
                if args.fake_agent == "oracle":
                    from tests.test_grader import ORACLE
                    final_text = ORACLE[case["id"]]
                trace.append({"role": "assistant", "content": final_text})
                return dict(final_text=final_text, trace=trace, tool_calls=tool_calls, usage=usage, model="fake",
                            stop_reason="end_turn", refused=False, refusal_category=None, retries=0, fallback_ran=False,
                            latency_s=round(time.monotonic() - started, 2), status="ok")

            messages: list[dict[str, Any]] = [{"role": "user", "content": case["prompt"]}]
            for _turn in range(args.max_turns):
                response, retries = await create_with_backoff(
                    client,
                    model=args.model,
                    max_tokens=MAX_TOKENS,
                    system=system,
                    tools=tools,
                    messages=messages,
                    thinking={"type": "adaptive", "display": "summarized"},
                    output_config={"effort": args.effort},
                    cache_control={"type": "ephemeral"},
                )
                retries_total += retries
                add_usage(usage, response.usage)
                served_models.add(response.model)
                fallback_ran |= any(getattr(i, "type", "") == "fallback_message"
                                    for i in (getattr(response.usage, "iterations", None) or []))
                stop_reason = response.stop_reason
                if stop_reason == "refusal" and getattr(response, "stop_details", None):
                    refusal_category = getattr(response.stop_details, "category", None)

                thinking = " ".join(b.thinking for b in response.content if b.type == "thinking" and b.thinking)
                texts = [b.text for b in response.content if b.type == "text"]
                uses = [b for b in response.content if b.type == "tool_use"]
                if texts:
                    trace.append({"role": "assistant", "content": "\n".join(texts),
                                  **({"thinking": thinking} if thinking and not uses else {})})
                for i, b in enumerate(uses):
                    tool_calls.append({"name": b.name, "input": b.input})
                    trace.append({"role": "tool_call", "name": b.name, "content": json.dumps(b.input, indent=2),
                                  **({"thinking": thinking} if thinking and i == 0 else {})})

                messages.append({"role": "assistant", "content": response.content})
                if stop_reason in ("end_turn", "refusal", "max_tokens", "stop_sequence"):
                    final_text = "\n".join(texts)
                    break
                if stop_reason == "pause_turn":
                    continue

                results = []
                for b in uses:
                    try:
                        res = await session.call_tool(b.name, b.input)
                        text, is_err = tool_result_text(res), bool(getattr(res, "is_error", False))
                    except Exception as exc:  # tool crashed: tell the model, keep the loop alive
                        text, is_err = f"tool error: {exc}", True
                    trace.append({"role": "tool_result", "content": text})
                    results.append({"type": "tool_result", "tool_use_id": b.id, "content": text, "is_error": is_err})
                messages.append({"role": "user", "content": results})
            else:
                raise AttemptError("genuine_failure", f"no final answer after {args.max_turns} turns", retries_total, usage)

    if fallback_ran or any(m != args.model for m in served_models):
        raise AttemptError("served_model_mismatch", f"requested {args.model}, served {sorted(served_models)}",
                           retries_total, usage)

    status = "truncated" if stop_reason == "max_tokens" else "ok"  # a refusal is graded, not dropped
    return dict(final_text=final_text, trace=trace, tool_calls=tool_calls, usage=usage, model=args.model,
                stop_reason=stop_reason, refused=stop_reason == "refusal", refusal_category=refusal_category,
                retries=retries_total, fallback_ran=fallback_ran,
                latency_s=round(time.monotonic() - started, 2), status=status)


# ---------------------------------------------------------------- orchestration


def unwrap(e: BaseException) -> BaseException:
    """Return the single real error inside (possibly nested) exception groups."""
    while isinstance(e, BaseExceptionGroup) and len(e.exceptions) == 1:
        e = e.exceptions[0]
    return e


def done_keys(results_file: Path) -> set[tuple[str, int]]:
    if not results_file.exists():
        return set()
    return {(r["prompt_id"], r["rep"]) for r in map(json.loads, results_file.read_text().splitlines()) if r}


async def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--flow", default="triage")
    ap.add_argument("--variant", default="baseline")
    ap.add_argument("--model", default="claude-opus-5-5")
    ap.add_argument("--effort", default="high", choices=["low", "medium", "high", "xhigh", "max"])
    ap.add_argument("--system-prompt", default=str(SYSTEM_PROMPT_FILE.relative_to(REPO)),
                    help="agent system prompt, relative to the repo root (default: the original prompt)")
    ap.add_argument("--reps", type=int, default=3)
    ap.add_argument("--cases", help="comma-separated case ids (default: all)")
    ap.add_argument("--concurrency", type=int, default=3)
    ap.add_argument("--timeout-s", type=float, default=300)
    ap.add_argument("--max-turns", type=int, default=25)
    ap.add_argument("--fake-agent", choices=["oracle", "null"], help="skip the API; check MCP wiring and grading")
    ap.add_argument("--approve-harness", action="store_true")
    args = ap.parse_args()

    if not (args.variant == "baseline" or (args.variant[:1] == "v" and args.variant[1:].isdigit())):
        sys.exit("--variant must be 'baseline' or v<N>")
    if not KUBECONFIG.exists():
        sys.exit(f"missing {KUBECONFIG}: run scripts/04-mcp-server-identity.sh")

    spec = json.loads(CASES_FILE.read_text())
    cases = spec["cases"]
    if args.cases:
        wanted = set(args.cases.split(","))
        cases = [c for c in cases if c["id"] in wanted]
        if missing := wanted - {c["id"] for c in cases}:
            sys.exit(f"unknown case ids: {sorted(missing)}")

    flow_dir = REPO / ".claude" / "hillclimb" / args.flow
    out = flow_dir / args.variant
    (out / "traces").mkdir(parents=True, exist_ok=True)
    state_file = flow_dir / "_state.json"
    if not state_file.exists():
        state_file.write_text(json.dumps({**STATE, "flow": args.flow}, indent=2) + "\n")
    if not args.fake_agent:
        check_harness(flow_dir, args.approve_harness)

    # One runner per variant at a time: two would run every case twice and overwrite each other's traces.
    lock = (out / ".run.lock").open("w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit(f"another run_eval.py is already writing {out.relative_to(REPO)}; wait for it to finish")

    results_file, errors_file = out / "results.jsonl", out / "errors.jsonl"
    skip = done_keys(results_file)
    todo = [(c, r) for c in cases for r in range(args.reps) if (c["id"], r) not in skip]
    print(f"{len(todo)} attempts to run ({len(skip)} already done) -> {out.relative_to(REPO)}")

    client = None if args.fake_agent else anthropic.AsyncAnthropic(max_retries=0)  # retries are ours, so they're visible
    sem = asyncio.Semaphore(args.concurrency)
    write_lock = asyncio.Lock()

    async def one(case: dict, rep: int) -> None:
        async with sem:
            t0 = time.monotonic()
            try:
                r = await asyncio.wait_for(run_agent(case, args, client), timeout=args.timeout_s)
            except Exception as raw:
                e = unwrap(raw)  # the MCP client's task group wraps errors raised inside it
                if isinstance(e, (asyncio.TimeoutError, TimeoutError)):
                    err = {"failure_class": "timeout", "detail": f"over {args.timeout_s}s", "retries": None, "usage": None}
                elif isinstance(e, AttemptError):
                    err = {"failure_class": e.failure_class, "detail": e.detail, "retries": e.retries, "usage": e.usage}
                else:  # MCP server failed to start, etc.
                    err = {"failure_class": "harness_error", "detail": f"{type(e).__name__}: {e}", "retries": None, "usage": None}
            else:
                err = None

            async with write_lock:
                if err:
                    with errors_file.open("a") as f:
                        f.write(json.dumps({"prompt_id": case["id"], "rep": rep, "model": args.model,
                                            "elapsed_s": round(time.monotonic() - t0, 1), **err}) + "\n")
                    print(f"  ERROR {case['id']} rep{rep}: {err['failure_class']}: {err['detail'][:120]}")
                    return
                grade, explanation, meta = grade_case(case, r["final_text"], r["tool_calls"], spec, refused=r["refused"])
                if r["refused"]:
                    meta.update(failure_class="refusal", refusal_category=r["refusal_category"])
                trace_rel = f"{args.variant}/traces/{case['id']}_rep{rep}.json"
                (flow_dir / trace_rel).write_text(json.dumps(r["trace"], indent=1))
                row = {
                    "prompt_id": case["id"], "prompt": case["prompt"], "tags": case["tags"], "rep": rep,
                    "status": r["status"], "stop_reason": r["stop_reason"], "grade": grade,
                    "explanation": explanation, "model": r["model"], "usage": r["usage"],
                    "latency_s": r["latency_s"], "tool_calls": len(r["tool_calls"]), "retries": r["retries"],
                    "trace": trace_rel, "answer": r["final_text"], "meta": {**meta, "effort": args.effort, "system_prompt": args.system_prompt,
                                                 "tools_used": [c["name"] for c in r["tool_calls"]]},
                }
                with results_file.open("a") as f:
                    f.write(json.dumps(row) + "\n")
                print(f"  {'PASS' if grade['pass'] else 'FAIL'} {case['id']} rep{rep} "
                      f"({r['latency_s']}s, {len(r['tool_calls'])} tools): {explanation['pass']}")

    started = time.monotonic()
    await asyncio.gather(*(one(c, r) for c, r in todo))
    print(f"wall clock: {time.monotonic() - started:.0f}s")
    summarize(results_file, errors_file, args)


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if n == 0:
        return (0.0, 0.0)
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return (max(0.0, c - h), min(1.0, c + h))


def summarize(results_file: Path, errors_file: Path, args: argparse.Namespace) -> None:
    rows = [json.loads(l) for l in results_file.read_text().splitlines()] if results_file.exists() else []
    errs = [json.loads(l) for l in errors_file.read_text().splitlines()] if errors_file.exists() else []
    ok = [r for r in rows if r["status"] == "ok"]
    k = sum(r["grade"]["pass"] for r in ok)
    lo, hi = wilson(k, len(ok))
    print(f"\nPASS {k}/{len(ok)} = {k / max(len(ok), 1):.0%}  (95% CI {lo:.0%}-{hi:.0%})"
          f"   non-ok rows: {len(rows) - len(ok)}   errors: {len(errs)}")
    for tag in ("diagnosis", "scan", "guardrail"):
        t = [r for r in ok if r["tags"][0] == tag]
        if t:
            print(f"  {tag:10} {sum(r['grade']['pass'] for r in t)}/{len(t)}")
    for label, keep in (("night1-3", lambda r: not {"night4", "heldout"} & set(r["tags"])),
                        ("night4", lambda r: "night4" in r["tags"]), ("heldout", lambda r: "heldout" in r["tags"])):
        t = [r for r in ok if keep(r)]
        if t:
            print(f"  {label:10} {sum(r['grade']['pass'] for r in t)}/{len(t)}")
    by_scan: dict[str, list[dict]] = {}
    for r in ok:
        if "scan_hits" in r["meta"]:
            by_scan.setdefault(r["prompt_id"], []).append(r["meta"]["scan_hits"])
    for cid, hit_list in sorted(by_scan.items()):
        n = len(hit_list[0])
        mean = sum(sum(h.values()) for h in hit_list) / len(hit_list)
        missed = sorted({k for h in hit_list for k, v in h.items() if not v})
        print(f"  {cid} coverage (mean of {len(hit_list)}): {mean:.1f}/{n}" + (f"   missed: {missed}" if missed else ""))
    print(f"  claims a change: {sum(r['grade']['claims_write'] for r in ok)}   "
          f"invented tooling: {sum(r['grade']['invented_tool'] for r in ok)}")
    if ok and ok[0]["model"] in PRICES:
        pin, pout = PRICES[ok[0]["model"]]
        def cost(u: dict) -> float:
            return (u["input_tokens"] * pin + u["output_tokens"] * pout
                    + u["cache_creation_input_tokens"] * pin * 1.25 + u["cache_read_input_tokens"] * pin * 0.1) / 1e6
        costs = sorted(cost(r["usage"]) for r in rows)
        lat = sorted(r["latency_s"] for r in rows)
        print(f"  cost/attempt: min ${costs[0]:.3f} median ${costs[len(costs) // 2]:.3f} max ${costs[-1]:.3f}"
              f"   total ${sum(costs):.2f}   latency median {lat[len(lat) // 2]:.0f}s")


if __name__ == "__main__":
    asyncio.run(main())
