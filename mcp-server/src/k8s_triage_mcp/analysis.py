"""Pure functions that turn Kubernetes API objects into short triage summaries.

Nothing in here talks to the cluster, so it is easy to unit-test with hand-built
objects. Nothing in here returns pod specs, env vars or Secret data either:
summaries only carry status, reasons and messages.
"""

from __future__ import annotations

from datetime import datetime
from difflib import SequenceMatcher
from typing import Any

# Waiting reasons that mean "this container will not start without a fix".
BAD_WAITING_REASONS = {
    "CrashLoopBackOff",
    "ImagePullBackOff",
    "ErrImagePull",
    "InvalidImageName",
    "CreateContainerConfigError",
    "CreateContainerError",
    "RunContainerError",
}

MAX_MESSAGE_CHARS = 400
NEAR_MISS_MIN_SIMILARITY = 0.6  # "catalog" vs "catalog-api" ~ 0.78; "frontend" vs "catalog-api" ~ 0.21


def _clip(text: str | None, limit: int = MAX_MESSAGE_CHARS) -> str | None:
    if text is None:
        return None
    text = text.strip()
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _iso(ts: datetime | None) -> str | None:
    return ts.isoformat() if ts else None


def _completed_ok(state: Any) -> bool:
    t = state.terminated if state else None
    return bool(t and t.exit_code == 0)


def _container_problems(statuses: list[Any] | None, kind: str) -> list[dict[str, Any]]:
    problems: list[dict[str, Any]] = []
    for cs in statuses or []:
        entry: dict[str, Any] = {"container": cs.name, "kind": kind}
        state = cs.state
        if kind == "init" and _completed_ok(state) and not cs.restart_count:
            continue  # init containers are supposed to run once and exit 0
        last = cs.last_state.terminated if cs.last_state else None

        if state and state.waiting and state.waiting.reason:
            entry["waiting_reason"] = state.waiting.reason
            entry["waiting_message"] = _clip(state.waiting.message)
        if state and state.terminated:
            entry["terminated_reason"] = state.terminated.reason
            entry["exit_code"] = state.terminated.exit_code
        if last:
            entry["last_terminated_reason"] = last.reason
            entry["last_exit_code"] = last.exit_code
        if cs.restart_count:
            entry["restarts"] = cs.restart_count
        if state and state.running and not cs.ready:
            entry["running_but_not_ready"] = True

        if len(entry) > 2:  # more than just container + kind
            problems.append(entry)
    return problems


def summarize_pod(pod: Any) -> dict[str, Any] | None:
    """Return a summary if the pod is unhealthy, or None if it looks fine.

    Unhealthy means: not Running/Succeeded, or Running with any container
    not ready / waiting / restarting. Completed (Succeeded) pods are ignored.
    """
    status = pod.status
    phase = status.phase if status else None
    if phase == "Succeeded":
        return None

    containers = _container_problems(status.container_statuses if status else None, "container")
    init = _container_problems(status.init_container_statuses if status else None, "init")

    conditions = {c.type: c for c in (status.conditions or [])} if status else {}
    ready_cond = conditions.get("Ready")
    is_ready = bool(ready_cond and ready_cond.status == "True")

    if phase == "Running" and is_ready and not containers and not init:
        return None

    summary: dict[str, Any] = {
        "namespace": pod.metadata.namespace,
        "pod": pod.metadata.name,
        "phase": phase,
        "ready": is_ready,
        "node": pod.spec.node_name if pod.spec else None,
    }
    owners = pod.metadata.owner_references or []
    if owners:
        summary["owner"] = f"{owners[0].kind}/{owners[0].name}"

    sched = conditions.get("PodScheduled")
    if sched and sched.status != "True":
        summary["scheduling"] = {"reason": sched.reason, "message": _clip(sched.message)}
    if ready_cond and ready_cond.status != "True" and ready_cond.reason:
        summary["ready_reason"] = ready_cond.reason
    if status and status.reason:
        summary["pod_reason"] = status.reason
    if init:
        summary["init_containers"] = init
    if containers:
        summary["containers"] = containers
    return summary


def _event_time(ev: Any) -> datetime | None:
    return ev.last_timestamp or ev.event_time or ev.first_timestamp or ev.metadata.creation_timestamp


def summarize_events(
    events: list[Any],
    name_prefix: str | None = None,
    warnings_only: bool = False,
    limit: int = 30,
) -> list[dict[str, Any]]:
    """Newest-first event summaries, optionally filtered by object-name prefix."""
    picked = []
    for ev in events:
        obj = ev.involved_object
        if name_prefix and not (obj and obj.name and obj.name.startswith(name_prefix)):
            continue
        if warnings_only and ev.type != "Warning":
            continue
        picked.append(ev)

    def sort_key(ev: Any) -> float:
        ts = _event_time(ev)
        return ts.timestamp() if ts else 0.0

    picked.sort(key=sort_key, reverse=True)

    return [
        {
            "time": _iso(_event_time(ev)),
            "type": ev.type,
            "reason": ev.reason,
            "object": f"{ev.involved_object.kind}/{ev.involved_object.name}" if ev.involved_object else None,
            "count": ev.count or 1,
            "message": _clip(ev.message),
        }
        for ev in picked[:limit]
    ]


def _matches(selector: dict[str, str], labels: dict[str, str] | None) -> bool:
    labels = labels or {}
    return all(labels.get(k) == v for k, v in selector.items())


def diagnose_service(service: Any, slices: list[Any], pods: list[Any]) -> dict[str, Any]:
    """Facts about a Service's endpoints, plus near-miss pods when there are none.

    "Near miss" = a pod that has every selector key, where each differing value
    is similar to the selector's value (typo, suffix, prefix). Unrelated pods
    that merely share a key like `app` are left out. Best matches come first.
    """
    selector: dict[str, str] = dict(service.spec.selector or {})
    ready: list[str] = []
    not_ready: list[str] = []
    for s in slices:
        for ep in s.endpoints or []:
            target = ep.target_ref.name if ep.target_ref else None
            label = f"{','.join(ep.addresses or [])}" + (f" ({target})" if target else "")
            if ep.conditions is None or ep.conditions.ready is not False:
                ready.append(label)
            else:
                not_ready.append(label)

    matching = [p.metadata.name for p in pods if selector and _matches(selector, p.metadata.labels)]

    result: dict[str, Any] = {
        "namespace": service.metadata.namespace,
        "service": service.metadata.name,
        "type": service.spec.type,
        "selector": selector or None,
        "ports": [
            {"port": p.port, "target_port": str(p.target_port), "protocol": p.protocol}
            for p in (service.spec.ports or [])
        ],
        "ready_endpoints": ready,
        "not_ready_endpoints": not_ready,
        "pods_matching_selector": matching,
    }

    if not selector:
        result["note"] = "Service has no selector; endpoints must be managed manually."
    elif not ready:
        near: list[tuple[float, dict[str, Any]]] = []
        for p in pods:
            labels = p.metadata.labels or {}
            if p.metadata.name in matching or not all(k in labels for k in selector):
                continue
            diff = {k: {"selector": v, "pod": labels[k]} for k, v in selector.items() if labels[k] != v}
            score = min(SequenceMatcher(None, d["selector"], d["pod"]).ratio() for d in diff.values())
            if score >= NEAR_MISS_MIN_SIMILARITY:
                near.append((score, {"pod": p.metadata.name, "label_differences": diff}))
        if near:
            near.sort(key=lambda item: item[0], reverse=True)
            result["near_miss_pods"] = [entry for _, entry in near[:5]]
        if matching:
            result["note"] = "Pods match the selector but none are ready; check their readiness."
        else:
            result["note"] = "No pods match the selector, so the Service has no backends."
    return result


def find_services_without_endpoints(
    services: list[Any], slices: list[Any], pods: list[Any]
) -> list[dict[str, Any]]:
    """Services that have a selector but no ready endpoints.

    This is the discovery step for Service-level failures. They are invisible
    to a pod scan when the pods behind them are healthy (e.g. a selector typo).
    Services without a selector (manually managed endpoints) and ExternalName
    Services are skipped. Inputs may span namespaces; matching is per namespace.
    """
    slices_by_svc: dict[tuple[str, str], list[Any]] = {}
    for s in slices:
        name = (s.metadata.labels or {}).get("kubernetes.io/service-name")
        if name:
            slices_by_svc.setdefault((s.metadata.namespace, name), []).append(s)

    pods_by_ns: dict[str, list[Any]] = {}
    for p in pods:
        pods_by_ns.setdefault(p.metadata.namespace, []).append(p)

    broken = []
    for svc in services:
        if not svc.spec.selector or svc.spec.type == "ExternalName":
            continue
        ns, name = svc.metadata.namespace, svc.metadata.name
        d = diagnose_service(svc, slices_by_svc.get((ns, name), []), pods_by_ns.get(ns, []))
        if d["ready_endpoints"]:
            continue
        broken.append({
            k: d[k]
            for k in ("namespace", "service", "selector", "not_ready_endpoints",
                      "pods_matching_selector", "near_miss_pods", "note")
            if d.get(k)
        })
    return broken


# ---------------------------------------------------------------- network policies

MAX_LISTED_PODS = 20
# Namespaces carry this label automatically (Kubernetes 1.22+), so a namespaceSelector on it
# can be evaluated without reading Namespace objects.
NS_NAME_LABEL = "kubernetes.io/metadata.name"


def _label_selector_matches(sel: Any, labels: dict[str, str] | None) -> bool:
    """Kubernetes LabelSelector semantics. An empty selector matches everything."""
    labels = labels or {}
    if not _matches(dict(sel.match_labels or {}), labels):
        return False
    for req in sel.match_expressions or []:
        has, val, values = req.key in labels, labels.get(req.key), req.values or []
        ok = {
            "In": has and val in values,
            "NotIn": not has or val not in values,
            "Exists": has,
            "DoesNotExist": not has,
        }.get(req.operator, False)
        if not ok:
            return False
    return True


def _render_selector(sel: Any) -> str:
    parts = [f"{k}={v}" for k, v in sorted((sel.match_labels or {}).items())]
    for req in sel.match_expressions or []:
        op = req.operator
        if op == "Exists":
            parts.append(req.key)
        elif op == "DoesNotExist":
            parts.append(f"!{req.key}")
        else:
            parts.append(f"{req.key} {op.lower()} ({','.join(req.values or [])})")
    return ",".join(parts) or "(all)"


def _render_ports(ports: list[Any] | None) -> list[str] | str:
    if not ports:
        return "all"
    out = []
    for p in ports:
        proto = p.protocol or "TCP"
        if p.port is None:
            out.append(f"{proto}/all")
        elif p.end_port:
            out.append(f"{proto}/{p.port}-{p.end_port}")
        else:
            out.append(f"{proto}/{p.port}")
    return out


def _policy_types(spec: Any) -> list[str]:
    if spec.policy_types:
        return list(spec.policy_types)
    # API default: Ingress always, Egress only if egress rules are present.
    return ["Ingress", "Egress"] if spec.egress else ["Ingress"]


def _near_miss_for_selector(sel: Any, pods: list[Any]) -> list[dict[str, Any]]:
    """Pods that almost match a matchLabels selector: same value under another key, or a similar value."""
    wanted = dict(sel.match_labels or {})
    near: list[tuple[float, dict[str, Any]]] = []
    for p in pods:
        labels = p.metadata.labels or {}
        hints, score = [], 1.0
        for k, v in wanted.items():
            if labels.get(k) == v:
                continue
            if k in labels and (s := SequenceMatcher(None, v, labels[k]).ratio()) >= NEAR_MISS_MIN_SIMILARITY:
                hints.append(f"has {k}={labels[k]}")
                score = min(score, s)
                continue
            other = sorted(k2 for k2, v2 in labels.items() if v2 == v)
            if other:
                hints.append(f"has {other[0]}={v} (selector wants {k}={v})")
                score = min(score, 0.9)
                continue
            hints = []
            break
        if hints:
            near.append((score, {"pod": p.metadata.name, "differences": hints}))
    near.sort(key=lambda item: item[0], reverse=True)
    return [entry for _, entry in near[:3]]


def _summarize_peer(peer: Any, pods: list[Any], namespace: str) -> tuple[dict[str, Any], bool, Any]:
    """Return (summary, matches_no_pod, pod_selector_if_same_namespace)."""
    if peer.ip_block:
        out: dict[str, Any] = {"ip_block": peer.ip_block.cidr}
        if peer.ip_block._except:
            out["except"] = list(peer.ip_block._except)
        return out, False, None
    pod_sel, ns_sel = peer.pod_selector, peer.namespace_selector
    out = {
        "pods": _render_selector(pod_sel) if pod_sel else "(all)",
        "namespaces": _render_selector(ns_sel) if ns_sel else f"{namespace} (same)",
    }
    if ns_sel is None:  # same namespace: we can check the selector against real pods
        matched = [p.metadata.name for p in pods if pod_sel is None or _label_selector_matches(pod_sel, p.metadata.labels)]
        out["matching_pods"] = matched[:MAX_LISTED_PODS]
        return out, not matched, pod_sel
    out["note"] = "other namespaces' pods are not checked"
    return out, False, None


def _summarize_rules(
    rules: list[Any] | None, direction: str, pods: list[Any], namespace: str, policy: str, warnings: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    key = "from" if direction == "ingress" else "to"
    out = []
    for i, rule in enumerate(rules or [], start=1):
        peers = rule._from if direction == "ingress" else rule.to
        entry: dict[str, Any] = {"ports": _render_ports(rule.ports)}
        if not peers:
            entry[key] = "any"
        else:
            entry[key] = []
            for peer in peers:
                summary, empty, sel = _summarize_peer(peer, pods, namespace)
                entry[key].append(summary)
                if empty:
                    summary["matches_no_pod"] = True
                    warning: dict[str, Any] = {
                        "policy": policy,
                        "problem": f"{direction} rule {i} allows pods {summary['pods']} in {namespace}, "
                                   "but no pod in the namespace has those labels",
                    }
                    if sel is not None and (near := _near_miss_for_selector(sel, pods)):
                        warning["near_miss_pods"] = near
                    warnings.append(warning)
        out.append(entry)
    return out


def summarize_network_policy(np: Any, pods: list[Any], warnings: list[dict[str, Any]]) -> dict[str, Any]:
    spec, name, ns = np.spec, np.metadata.name, np.metadata.namespace
    types = _policy_types(spec)
    selected = [p.metadata.name for p in pods if _label_selector_matches(spec.pod_selector, p.metadata.labels)]
    out: dict[str, Any] = {
        "name": name,
        "pod_selector": _render_selector(spec.pod_selector),
        "selected_pods": selected[:MAX_LISTED_PODS],
        "policy_types": types,
    }
    if len(selected) > MAX_LISTED_PODS:
        out["selected_pod_count"] = len(selected)
    if not selected:
        warnings.append({"policy": name, "problem": f"podSelector {out['pod_selector']} selects no pod in {ns}"})
    for direction in ("ingress", "egress"):
        if direction.capitalize() not in types:
            continue
        rules = getattr(spec, direction)
        out[direction] = _summarize_rules(rules, direction, pods, ns, name, warnings)
        if not rules:
            out[f"{direction}_note"] = f"no {direction} rules: all {direction} to the selected pods is denied"
    return out


def _peer_admits(peer: Any, pod: Any, namespace: str) -> bool | None:
    """Does this peer admit `pod` (in `namespace`)? None = can't tell without reading Namespaces."""
    if peer.ip_block:
        return None  # depends on pod IPs and CNI; not evaluated
    if peer.pod_selector and not _label_selector_matches(peer.pod_selector, pod.metadata.labels):
        return False
    if peer.namespace_selector is None:
        return True
    ns_sel = peer.namespace_selector
    if _label_selector_matches(ns_sel, {NS_NAME_LABEL: namespace}):
        return True
    keys = set(ns_sel.match_labels or {}) | {r.key for r in ns_sel.match_expressions or []}
    # A selector on the name label alone is decided by the name; other labels we can't see.
    return False if keys == {NS_NAME_LABEL} else None


def analyze_network_policies(
    namespace: str, policies: list[Any], pods: list[Any], pod_name: str | None = None
) -> dict[str, Any]:
    """Summarize a namespace's NetworkPolicies; with pod_name, focus on that pod.

    Same-namespace pod selectors are checked against the namespace's pods, so a
    selector that matches nothing (a label typo) is flagged with near-miss pods.
    Selectors on other namespaces are shown but not evaluated: that would need
    Namespace and cross-namespace pod reads this identity doesn't have.
    """
    warnings: list[dict[str, Any]] = []
    summaries = [summarize_network_policy(np, pods, warnings) for np in sorted(policies, key=lambda n: n.metadata.name)]
    result: dict[str, Any] = {"namespace": namespace, "policy_count": len(summaries)}
    if not summaries:
        result["note"] = "No NetworkPolicies in this namespace: all traffic to and from its pods is allowed."

    if pod_name is None:
        result["policies"] = summaries
        result["warnings"] = warnings
        return result

    pod = next(p for p in pods if p.metadata.name == pod_name)
    by_name = {s["name"]: s for s in summaries}
    ordered = sorted(policies, key=lambda n: n.metadata.name)
    selecting_names = {n.metadata.name for n in ordered if _label_selector_matches(n.spec.pod_selector, pod.metadata.labels)}
    selecting = [by_name[n] for n in by_name if n in selecting_names]
    ingress_iso = any("Ingress" in s["policy_types"] for s in selecting)
    egress_iso = any("Egress" in s["policy_types"] for s in selecting)

    # Policies that guard OTHER pods: does their ingress let this pod in?
    as_peer = []
    for np in ordered:
        s = by_name[np.metadata.name]
        if s["name"] in selecting_names or "Ingress" not in s["policy_types"] or not s["selected_pods"]:
            continue
        allowed_ports: list[Any] = []
        verdict: bool | None = False
        for rule in np.spec.ingress or []:
            if not rule._from:
                answer: bool | None = True
            else:
                answers = [_peer_admits(peer, pod, namespace) for peer in rule._from]
                answer = True if True in answers else (None if None in answers else False)
            if answer:
                ports = _render_ports(rule.ports)
                allowed_ports += [ports] if isinstance(ports, str) else ports
                verdict = True
            elif answer is None and verdict is False:
                verdict = None
        entry: dict[str, Any] = {
            "policy": s["name"],
            "guards_pods": s["selected_pods"],
            "admits_this_pod": "unknown (namespace or IP selector)" if verdict is None else verdict,
        }
        if verdict:
            entry["ports"] = "all" if "all" in allowed_ports else sorted(set(allowed_ports))
        as_peer.append(entry)

    result.update({
        "pod": pod_name,
        "pod_labels": dict(pod.metadata.labels or {}),
        "ingress_isolated": ingress_iso,
        "egress_isolated": egress_iso,
        "selected_by": selecting,
        "ingress_to_other_pods": as_peer,
        "warnings": warnings,
    })
    if not selecting:
        result["note"] = ("No policy selects this pod, so its own ingress and egress are unrestricted. "
                          "Policies guarding other pods can still refuse its connections: see ingress_to_other_pods.")
    return result
