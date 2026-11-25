"""Unit tests for the pure triage logic. No cluster needed."""

from datetime import datetime, timedelta, timezone

from kubernetes import client as k

from k8s_triage_mcp.analysis import (
    diagnose_service,
    find_services_without_endpoints,
    summarize_events,
    summarize_pod,
)

NOW = datetime(2026, 11, 24, 22, 0, tzinfo=timezone.utc)


def pod(name="p", phase="Running", ready=True, statuses=None, conditions=None, labels=None, owner=None):
    conds = conditions if conditions is not None else [
        k.V1PodCondition(type="Ready", status="True" if ready else "False",
                         reason=None if ready else "ContainersNotReady")
    ]
    owners = [k.V1OwnerReference(api_version="apps/v1", kind="ReplicaSet", name=owner, uid="u")] if owner else None
    return k.V1Pod(
        metadata=k.V1ObjectMeta(name=name, namespace="shop", labels=labels, owner_references=owners),
        spec=k.V1PodSpec(containers=[k.V1Container(name="app")], node_name="worker"),
        status=k.V1PodStatus(phase=phase, conditions=conds, container_statuses=statuses),
    )


def cstatus(ready=False, restarts=0, waiting=None, running=False, last_term=None):
    state = k.V1ContainerState(
        waiting=k.V1ContainerStateWaiting(reason=waiting[0], message=waiting[1]) if waiting else None,
        running=k.V1ContainerStateRunning(started_at=NOW) if running else None,
    )
    last = k.V1ContainerState(
        terminated=k.V1ContainerStateTerminated(reason=last_term[0], exit_code=last_term[1])
    ) if last_term else None
    return k.V1ContainerStatus(name="app", image="img", image_id="", ready=ready,
                               restart_count=restarts, state=state, last_state=last)


# ---------------------------------------------------------------- pods

def test_healthy_running_pod_is_skipped():
    assert summarize_pod(pod(statuses=[cstatus(ready=True, running=True)])) is None


def test_completed_pod_is_skipped():
    assert summarize_pod(pod(phase="Succeeded", ready=False)) is None


def test_image_pull_backoff():
    s = summarize_pod(pod(ready=False, statuses=[cstatus(waiting=("ImagePullBackOff", "Back-off pulling image"))]))
    assert s["containers"][0]["waiting_reason"] == "ImagePullBackOff"


def test_crashloop_reports_last_exit_code():
    s = summarize_pod(pod(ready=False, owner="payments-abc", statuses=[
        cstatus(restarts=5, waiting=("CrashLoopBackOff", "back-off"), last_term=("Error", 1))
    ]))
    c = s["containers"][0]
    assert (c["waiting_reason"], c["last_terminated_reason"], c["last_exit_code"], c["restarts"]) == \
        ("CrashLoopBackOff", "Error", 1, 5)
    assert s["owner"] == "ReplicaSet/payments-abc"


def test_oomkilled_is_visible():
    s = summarize_pod(pod(ready=False, statuses=[
        cstatus(restarts=3, waiting=("CrashLoopBackOff", ""), last_term=("OOMKilled", 137))
    ]))
    assert s["containers"][0]["last_terminated_reason"] == "OOMKilled"
    assert s["containers"][0]["last_exit_code"] == 137


def test_pending_pod_includes_scheduler_message():
    msg = "0/3 nodes are available: 2 Insufficient cpu."
    s = summarize_pod(pod(phase="Pending", conditions=[
        k.V1PodCondition(type="PodScheduled", status="False", reason="Unschedulable", message=msg)
    ]))
    assert s["phase"] == "Pending"
    assert s["scheduling"] == {"reason": "Unschedulable", "message": msg}


def test_running_but_not_ready():
    s = summarize_pod(pod(ready=False, statuses=[cstatus(ready=False, running=True)]))
    assert s["containers"][0]["running_but_not_ready"] is True
    assert s["ready_reason"] == "ContainersNotReady"


def test_long_messages_are_clipped():
    s = summarize_pod(pod(ready=False, statuses=[cstatus(waiting=("ErrImagePull", "x" * 5000))]))
    assert len(s["containers"][0]["waiting_message"]) <= 400


# ---------------------------------------------------------------- events

def event(name, reason, type_="Warning", minutes_ago=0, message="m"):
    return k.CoreV1Event(
        metadata=k.V1ObjectMeta(name=f"{name}.1", namespace="shop"),
        involved_object=k.V1ObjectReference(kind="Pod", name=name),
        reason=reason, type=type_, message=message, count=2,
        last_timestamp=NOW - timedelta(minutes=minutes_ago),
    )


def test_events_filtered_by_prefix_and_sorted_newest_first():
    evs = [event("payments-1", "Old", minutes_ago=10), event("search-1", "Other"),
           event("payments-1", "New", minutes_ago=1)]
    out = summarize_events(evs, name_prefix="payments")
    assert [e["reason"] for e in out] == ["New", "Old"]


def test_events_warnings_only_and_limit():
    evs = [event("a", "W1"), event("a", "N1", type_="Normal"), event("a", "W2", minutes_ago=5)]
    assert [e["reason"] for e in summarize_events(evs, warnings_only=True, limit=1)] == ["W1"]


# ---------------------------------------------------------------- services

def service(selector, name="catalog", type_="ClusterIP"):
    return k.V1Service(
        metadata=k.V1ObjectMeta(name=name, namespace="shop"),
        spec=k.V1ServiceSpec(selector=selector, type=type_,
                             ports=[k.V1ServicePort(port=80, target_port=80, protocol="TCP")]),
    )


def slice_(addresses, ready=True, service_name="catalog"):
    return k.V1EndpointSlice(
        address_type="IPv4",
        metadata=k.V1ObjectMeta(name=f"{service_name}-x", namespace="shop",
                                labels={"kubernetes.io/service-name": service_name}),
        endpoints=[k.V1Endpoint(addresses=[a], conditions=k.V1EndpointConditions(ready=ready)) for a in addresses],
    )


def test_selector_typo_reports_near_miss_pod():
    out = diagnose_service(service({"app": "catalog-api"}), [slice_([])], [
        pod(name="frontend-1", labels={"app": "frontend"}),   # unrelated: must be left out
        pod(name="catalog-1", labels={"app": "catalog"}),
        pod(name="no-labels"),
    ])
    assert out["ready_endpoints"] == []
    assert out["pods_matching_selector"] == []
    assert out["near_miss_pods"] == [
        {"pod": "catalog-1", "label_differences": {"app": {"selector": "catalog-api", "pod": "catalog"}}}
    ]


def test_matching_pods_but_not_ready():
    out = diagnose_service(service({"app": "catalog"}), [slice_(["10.0.0.1"], ready=False)],
                           [pod(name="catalog-1", labels={"app": "catalog"})])
    assert out["not_ready_endpoints"] == ["10.0.0.1"]
    assert "none are ready" in out["note"]


def test_healthy_service_has_no_note():
    out = diagnose_service(service({"app": "catalog"}), [slice_(["10.0.0.1"])],
                           [pod(name="catalog-1", labels={"app": "catalog"})])
    assert out["ready_endpoints"] == ["10.0.0.1"]
    assert "note" not in out


def test_init_container_completed_ok_is_not_a_problem():
    init_ok = k.V1ContainerStatus(
        name="init-config", image="img", image_id="", ready=False, restart_count=0,
        state=k.V1ContainerState(terminated=k.V1ContainerStateTerminated(reason="Completed", exit_code=0)),
    )
    p = pod(statuses=[cstatus(ready=True, running=True)])
    p.status.init_container_statuses = [init_ok]
    assert summarize_pod(p) is None


def test_failed_init_container_is_a_problem():
    init_bad = k.V1ContainerStatus(
        name="migrate", image="img", image_id="", ready=False, restart_count=2,
        state=k.V1ContainerState(waiting=k.V1ContainerStateWaiting(reason="CrashLoopBackOff")),
        last_state=k.V1ContainerState(terminated=k.V1ContainerStateTerminated(reason="Error", exit_code=1)),
    )
    p = pod(phase="Pending", ready=False)
    p.status.init_container_statuses = [init_bad]
    s = summarize_pod(p)
    assert s["init_containers"][0]["waiting_reason"] == "CrashLoopBackOff"


def test_find_services_without_endpoints_flags_only_broken_ones():
    services = [
        service({"app": "catalog-api"}, name="catalog"),          # typo -> broken
        service({"app": "frontend"}, name="frontend"),            # healthy
        service(None, name="kubernetes"),                         # no selector -> skipped
        service({"app": "x"}, name="ext", type_="ExternalName"),  # skipped
    ]
    slices = [slice_([], service_name="catalog"), slice_(["10.0.0.2"], service_name="frontend")]
    pods = [pod(name="catalog-1", labels={"app": "catalog"}), pod(name="frontend-1", labels={"app": "frontend"})]
    out = find_services_without_endpoints(services, slices, pods)
    assert [s["service"] for s in out] == ["catalog"]
    assert out[0]["near_miss_pods"][0]["pod"] == "catalog-1"
    assert "pods_matching_selector" not in out[0]  # empty fields are dropped


def test_service_whose_pods_are_not_ready_is_flagged():
    out = find_services_without_endpoints(
        [service({"app": "search"}, name="search")],
        [slice_(["10.0.0.3"], ready=False, service_name="search")],
        [pod(name="search-1", labels={"app": "search"}, ready=False)],
    )
    assert out[0]["pods_matching_selector"] == ["search-1"]
    assert out[0]["not_ready_endpoints"] == ["10.0.0.3"]
