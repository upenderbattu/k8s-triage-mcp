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
