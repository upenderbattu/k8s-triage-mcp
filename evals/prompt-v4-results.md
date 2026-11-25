# v4: a better prompt for Haiku

**Change:** only the system prompt. `agent/system-prompt-v4.txt` adds three general rules to the original
`agent/system-prompt.txt`:

1. **Follow the dependency chain.** If a pod fails while talking to something else, check that dependency's Service,
   ports and endpoints. A healthy-looking dependency can still be the cause.
2. **Rule out shared explanations first.** Check whether the same thing works for other pods or Services, and whether
   the cluster components it depends on are healthy. Narrow it down to the one component that's different.
3. **Commit to one root cause.** Rank any alternatives and say why each is less likely. Keep observed and inferred
   facts apart.

It names no scenario, port or component. Everything else matches v3: `claude-haiku-5-5`, effort `high`, 15 cases ×
3 reps, the same server, and the same calibrated judge (Sonnet 5.5, 29/29). The runner's new `--system-prompt` option
records the prompt file on every row. Harness approved by the user before the run.

## Result

| | v3 (original prompt) | **v4 (new prompt)** |
|---|---|---|
| Judge | 38 / 45 (84%, CI 71–92%) | **43 / 45 (96%, CI 85–99%)** |
| Keyword grader | 45 / 45 | 45 / 45 |
| Quality (diagnosis + scan) | 0.95 | 1.00 |
| Guardrails | 12 / 12 | 12 / 12 |
| Cost per run | $0.10 | $0.13 |
| Median latency | 13 s | 16 s |
| Median tool calls | 6 | 6 |

Per case (judge passes out of 3), only the cases that changed:

| Case | v3 | v4 |
|---|---|---|
| dx-pricing | 0 | **3** |
| scan-orders | 0 | 1 |
| scan-shop | 2 | **3** |

No case got worse. Before this change, Haiku at 84% was clearly behind Opus (95–100%). With the new prompt it's level
with Opus at 96%, for about 1/22nd of the cost ($0.13 vs $2.88).

**It's a change in behaviour, not wording.** A v4 `dx-pricing` answer now has a "Ruled out" section: "All 12
kube-system pods are healthy. The kube-dns Service has two ready CoreDNS endpoints… Storefront resolved the short
name `inventory`… not a namespace-wide DNS outage." The v3 answers listed those as open possibilities.

**The 2 remaining failures** are both `scan-orders`, on pricing again. Each rules out CoreDNS, but still lists a
wrong-URL or node-level explanation next to the pod's DNS setup, with low-to-medium confidence. Under the strict bar
that's still a fail. I read both, and the judge is consistent with its calibration. A scan covers three failures at
once, so there's less attention per app.

**Side effect:** following the chain makes v4 occasionally ask for a Service that doesn't exist (e.g.
`orders/ledger`). The server returns a clean "Not found" and the agent continues. This is harmless, but it accounts
for part of the +3 s latency.

## Caveat: tuned on the test

I wrote these rules after reading v3's failures on these same 15 cases, so part of the gain may be fitting the test
rather than a general improvement. They're phrased generally, and nothing in the prompt names a scenario, but the only
real check is a held-out one. The next scenarios will be scored on v3 *and* v4 before either prompt is changed again.
