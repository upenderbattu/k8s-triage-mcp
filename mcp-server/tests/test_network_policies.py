"""Unit tests for NetworkPolicy analysis. No cluster needed."""

from kubernetes import client as k

from k8s_triage_mcp.analysis import analyze_network_policies

NS = "plan"


def pod(name, labels):
    return k.V1Pod(metadata=k.V1ObjectMeta(name=name, namespace=NS, labels=labels))


def sel(match_labels=None, exprs=None):
    return k.V1LabelSelector(
        match_labels=match_labels,
        match_expressions=[k.V1LabelSelectorRequirement(key=a, operator=b, values=c) for a, b, c in (exprs or [])],
    )


def peer(pods=None, namespaces=None, cidr=None):
    return k.V1NetworkPolicyPeer(
        pod_selector=pods, namespace_selector=namespaces,
        ip_block=k.V1IPBlock(cidr=cidr) if cidr else None,
    )


def port(n, protocol=None):
    return k.V1NetworkPolicyPort(port=n, protocol=protocol)


def policy(name, selector, ingress=None, egress=None, types=None):
    return k.V1NetworkPolicy(
        metadata=k.V1ObjectMeta(name=name, namespace=NS),
        spec=k.V1NetworkPolicySpec(
            pod_selector=selector, policy_types=types,
            ingress=[k.V1NetworkPolicyIngressRule(_from=f, ports=p) for f, p in ingress] if ingress is not None else None,
            egress=[k.V1NetworkPolicyEgressRule(to=t, ports=p) for t, p in egress] if egress is not None else None,
        ),
    )


APP = pod("plan-tracker-7d9-abc", {"app.kubernetes.io/name": "plan-tracker"})
DB = pod("plan-db-1", {"cnpg.io/cluster": "plan-db"})
PODS = [APP, DB]


def db_policy(app_labels):
    """The plan-tracker database policy; the 2026-12-07 drill typo'd the app label."""
    return policy("plan-db", sel({"cnpg.io/cluster": "plan-db"}), types=["Ingress"], ingress=[
        ([peer(pods=sel(app_labels))], [port(5432)]),
        ([peer(namespaces=sel({"kubernetes.io/metadata.name": "cnpg-system"}))], None),
        ([peer(namespaces=sel({"kubernetes.io/metadata.name": "monitoring"}))], [port(9187)]),
    ])


# ---------------------------------------------------------------- namespace view

def test_drill_label_typo_is_flagged_with_near_miss():
    out = analyze_network_policies(NS, [db_policy({"app": "plan-tracker"})], PODS)
    p = out["policies"][0]
    assert p["selected_pods"] == ["plan-db-1"]
    assert p["policy_types"] == ["Ingress"]
    first = p["ingress"][0]
    assert first["ports"] == ["TCP/5432"]
    assert first["from"][0]["pods"] == "app=plan-tracker"
    assert first["from"][0]["matches_no_pod"] is True
    [w] = out["warnings"]
    assert w["policy"] == "plan-db" and "ingress rule 1" in w["problem"]
    assert w["near_miss_pods"][0]["pod"] == APP.metadata.name
    assert "app.kubernetes.io/name=plan-tracker" in w["near_miss_pods"][0]["differences"][0]


def test_correct_policy_has_no_warnings():
    out = analyze_network_policies(NS, [db_policy({"app.kubernetes.io/name": "plan-tracker"})], PODS)
    assert out["warnings"] == []
    rule = out["policies"][0]["ingress"][0]
    assert rule["from"][0]["matching_pods"] == [APP.metadata.name]
    assert "matches_no_pod" not in rule["from"][0]


def test_other_namespace_peers_are_shown_not_evaluated():
    out = analyze_network_policies(NS, [db_policy({"app.kubernetes.io/name": "plan-tracker"})], PODS)
    peer_ = out["policies"][0]["ingress"][1]["from"][0]
    assert peer_["namespaces"] == "kubernetes.io/metadata.name=cnpg-system"
    assert peer_["pods"] == "(all)"
    assert "matching_pods" not in peer_
    assert out["policies"][0]["ingress"][1]["ports"] == "all"


def test_policy_selecting_no_pod_is_flagged():
    out = analyze_network_policies(NS, [policy("old", sel({"app": "gone"}), ingress=[])], PODS)
    assert out["warnings"][0]["problem"].startswith("podSelector app=gone selects no pod")


def test_default_deny_and_policy_type_defaults():
    deny_all = policy("default-deny", sel(), ingress=[])                      # no policyTypes -> Ingress only
    egress = policy("egress", sel(), egress=[([peer(cidr="10.0.0.0/8")], [port(53, "UDP")])])  # -> Ingress+Egress
    out = analyze_network_policies(NS, [deny_all, egress], PODS)
    d, e = {p["name"]: p for p in out["policies"]}["default-deny"], {p["name"]: p for p in out["policies"]}["egress"]
    assert d["pod_selector"] == "(all)" and d["policy_types"] == ["Ingress"]
    assert "denied" in d["ingress_note"]
    assert e["policy_types"] == ["Ingress", "Egress"]
    assert e["egress"] == [{"ports": ["UDP/53"], "to": [{"ip_block": "10.0.0.0/8"}]}]


def test_match_expressions():
    p = policy("expr", sel(exprs=[("cnpg.io/cluster", "In", ["plan-db", "other"]), ("tier", "DoesNotExist", None)]),
               ingress=[([peer(pods=sel(exprs=[("app.kubernetes.io/name", "Exists", None)]))], None)])
    out = analyze_network_policies(NS, [p], PODS)
    s = out["policies"][0]
    assert s["selected_pods"] == ["plan-db-1"]
    assert s["pod_selector"] == "cnpg.io/cluster in (plan-db,other),!tier"
    assert s["ingress"][0]["from"][0]["matching_pods"] == [APP.metadata.name]


def test_no_policies():
    out = analyze_network_policies(NS, [], PODS)
    assert out["policy_count"] == 0 and "all traffic" in out["note"]


# ---------------------------------------------------------------- pod view

def test_pod_view_shows_db_policy_refuses_app_after_typo():
    out = analyze_network_policies(NS, [db_policy({"app": "plan-tracker"})], PODS, pod_name=APP.metadata.name)
    assert out["selected_by"] == [] and out["ingress_isolated"] is False
    assert "No policy selects this pod" in out["note"]
    [g] = out["ingress_to_other_pods"]
    assert g == {"policy": "plan-db", "guards_pods": ["plan-db-1"], "admits_this_pod": False}
    assert out["warnings"]  # the typo is still reported


def test_pod_view_admits_app_with_correct_label():
    out = analyze_network_policies(NS, [db_policy({"app.kubernetes.io/name": "plan-tracker"})], PODS,
                                   pod_name=APP.metadata.name)
    [g] = out["ingress_to_other_pods"]
    assert g["admits_this_pod"] is True and g["ports"] == ["TCP/5432"]


def test_pod_view_selected_by_and_same_namespace_selector():
    same_ns = policy("from-plan", sel({"cnpg.io/cluster": "plan-db"}), types=["Ingress", "Egress"], egress=[],
                     ingress=[([peer(namespaces=sel({"kubernetes.io/metadata.name": NS}))], [port(5432)])])
    out = analyze_network_policies(NS, [same_ns], PODS, pod_name="plan-db-1")
    assert [s["name"] for s in out["selected_by"]] == ["from-plan"]
    assert out["ingress_isolated"] is True and out["egress_isolated"] is True
    # From the app's side the namespace selector names its own namespace, so it is admitted.
    app_view = analyze_network_policies(NS, [same_ns], PODS, pod_name=APP.metadata.name)
    assert app_view["ingress_to_other_pods"][0]["admits_this_pod"] is True


def test_pod_view_unknown_for_other_namespace_labels():
    p = policy("by-team", sel({"cnpg.io/cluster": "plan-db"}),
               ingress=[([peer(namespaces=sel({"team": "data"}))], None)])
    out = analyze_network_policies(NS, [p], PODS, pod_name=APP.metadata.name)
    assert out["ingress_to_other_pods"][0]["admits_this_pod"].startswith("unknown")
