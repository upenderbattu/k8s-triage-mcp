"""get_logs fallback behaviour, with the Kubernetes API faked out."""

from kubernetes.client.rest import ApiException

from k8s_triage_mcp import server


class FakeCore:
    def __init__(self, previous_result, current="ERROR: DATABASE_URL not set\n"):
        self.previous_result, self.current, self.calls = previous_result, current, []

    def read_namespaced_pod_log(self, pod, namespace, previous=False, **_):
        self.calls.append(previous)
        if not previous:
            return self.current
        if isinstance(self.previous_result, Exception):
            raise self.previous_result
        return self.previous_result


def run(monkeypatch, fake, previous=True):
    monkeypatch.setattr(server, "_core", lambda: fake)
    monkeypatch.delenv("TRIAGE_ALLOWED_NAMESPACES", raising=False)
    return server.get_logs("shop", "payments-1", previous=previous)


def test_previous_logs_returned_when_available(monkeypatch):
    out = run(monkeypatch, FakeCore("boom\n"))
    assert (out["lines"], out["previous"], out["note"]) == (["boom"], True, None)


def test_falls_back_when_kubelet_returns_error_text(monkeypatch):
    fake = FakeCore("unable to retrieve container logs for containerd://abc")
    out = run(monkeypatch, fake)
    assert out["lines"] == ["ERROR: DATABASE_URL not set"]
    assert out["previous"] is False and "unavailable" in out["note"]
    assert fake.calls == [True, False]


def test_falls_back_on_400(monkeypatch):
    out = run(monkeypatch, FakeCore(ApiException(status=400, reason="Bad Request")))
    assert out["previous"] is False and out["lines"] == ["ERROR: DATABASE_URL not set"]


def test_current_logs_error_text_is_not_returned_as_a_log_line(monkeypatch):
    out = run(monkeypatch, FakeCore(None, current="unable to retrieve container logs for containerd://x"), previous=False)
    assert out["lines"] == [] and "retry" in out["note"]


def test_forbidden_is_a_clear_tool_error(monkeypatch):
    import pytest
    from mcp.server.mcpserver.exceptions import ToolError
    with pytest.raises(ToolError, match="Forbidden"):
        run(monkeypatch, FakeCore(ApiException(status=403, reason="Forbidden")))
