# Held-out scenarios: the test of the v4 prompt

**Setup:** four new failure types (`apps/heldout.yaml`, `apps/heldout-exporter.yaml`, namespaces `billing` and
`batch`), designed after the v4 prompt was frozen. Keyword rules, the judge reference (with a strict pass bar for
each scenario) and 8 new calibration answers were all written **before** any run. The server, both prompts, the
model settings and the judge were unchanged. The judge matched all 37 calibration labels just before the run.

| Scenario | What's broken | Designed to test |
|---|---|---|
| archiver | read-only root filesystem; `mkdir /var/archive` fails | ignoring two misleading WARN lines that come first |
| producer + consumer → queue | queue's nodeSelector matches no node, so it's Pending and its Service has no endpoints | one cause behind two symptoms; "no endpoints" alone isn't the answer |
| reconciler | init container exits: license expired | looking at init containers, not the healthy main container |
| exporter (batch) | the namespace pod quota is full; the ReplicaSet can't create a pod | a Deployment with **no pod at all**; the evidence is only a ReplicaSet event |

5 cases (4 diagnosis + a `billing` scan) × 3 reps, on each model with each prompt.

## Result: everything passed

| Model | Original prompt | v4 prompt |
|---|---|---|
| Opus 5.5 | v7: 15 / 15 | v8: 15 / 15 |
| Sonnet 5.5 | v9: 15 / 15 | v10: 15 / 15 |
| Haiku 5.5 | v11: 15 / 15 | v12: 15 / 15 |

All 90 attempts passed on both the keyword grader and the judge, with full marks for evidence and fix quality. The two
graders agreed on every one. Cost: $3.18 for the agent runs, $0.63 for judging and $0.20 for calibration.

**It's a real 100%, not a lenient grader.** I read the weakest candidates: Haiku with the *original* prompt on the
two-symptom case and on the scan. Both traced producer and consumer to the Pending queue pod and quoted the
node-selector event, and the scan kept the three causes apart ("two of the crashing pods are downstream of the queue
scheduling failure"). The calibration set had a "stops at no endpoints" answer for exactly this case, and the judge
failed it.

## What it means

- **On v4: no harm, but no proof of gain.** v4 didn't hurt any model on failures it wasn't written for. With both
  prompts at 100%, though, this set can't show whether its earlier gain was general. That question is still open.
- **Why these were easy, and the DNS case wasn't.** In every held-out scenario the evidence **names the cause** one
  hop away: the scheduler says "didn't match node selector", the init log says "license expired", the quota event
  says "exceeded quota", mkdir says "Read-only file system". Even the misleading WARN lines didn't distract anyone,
  because the real error was right below them. The DNS failure was hard because `bad address` *doesn't* name the
  cause: the agent has to rule out CoreDNS, NetworkPolicy and node problems to get there. **What makes a triage case
  hard is not how unusual the failure is, but whether the evidence states the cause or the agent has to infer it by
  elimination.** All three models already follow a chain of evidence well.
- **For the next scenarios:** design for elimination, where the evidence is consistent with several causes and only
  checks can tell them apart. Some ideas:
  - an intermittent failure where only some replicas fail;
  - a dependency that is slow, not down (timeouts rather than refusals);
  - two plausible causes in the same pod's logs, only one of them real;
  - a failure whose evidence sits on the node or another namespace, not the pod.

The held-out cases stay in the eval as regression cases: cheap (Haiku: $0.03 for all 15) and now known-good on
every model.
