import json
import math

import pytest
from fastapi.testclient import TestClient

from slicing import agent, api, remote
from slicing.spec import SliceFile, SliceSpec
from slicing.verify import MachineBusy, Result, result_json

VIDEO = SliceSpec(
    name="embb-h5-h6",
    src_ip="10.0.0.5",
    dst_ip="10.0.0.6",
    queue_id=1,
    min_bandwidth_mbps=40,
    path="slow",
)


@pytest.fixture
def client(tmp_path, monkeypatch):
    path = tmp_path / "deployed.json"
    path.write_text(SliceFile(slices=[VIDEO]).model_dump_json())
    monkeypatch.setattr(agent, "DEPLOYED_FILE", path)
    monkeypatch.setattr(agent, "LOG_FILE", tmp_path / "log.jsonl")
    return TestClient(api.app)


def test_list_and_remove(client):
    assert client.get("/slices").json()["slices"][0]["name"] == "embb-h5-h6"
    assert client.delete("/slices/nope").status_code == 404
    assert client.delete("/slices/embb-h5-h6").json() == {"removed": "embb-h5-h6"}
    assert client.get("/slices").json()["slices"] == []


def test_deploy_passes_the_request_on_and_returns_the_outcome(client, monkeypatch):
    seen = []

    def fake(request, duration, replaces):
        seen.append((request, replaces))
        attempt = {"latency_p95_ms": math.inf}  # lost pings must not break the JSON
        return agent.Outcome(False, "not deployed", attempts=[attempt])

    monkeypatch.setattr(agent, "run_agent", fake)
    response = client.post("/slices", json={"request": "more video", "replaces": "embb-h5-h6"})
    assert response.status_code == 200
    assert response.json()["attempts"] == [{"latency_p95_ms": None}]
    assert seen == [("more video", "embb-h5-h6")]


def test_empty_request_is_rejected(client):
    assert client.post("/slices", json={"request": ""}).status_code == 422


def test_results_survive_the_trip_between_containers():
    lost_pings = Result(VIDEO, 41.5, math.inf)
    results, floods = remote.parse_result(result_json([lost_pings], {"slow": 50.0}), [VIDEO])
    assert results[0].spec == VIDEO
    assert results[0].measured_mbps == 41.5
    assert results[0].latency_ms == math.inf
    assert floods == {"slow": 50.0}


def test_busy_machine_reaches_the_agent_as_the_same_error():
    with pytest.raises(MachineBusy, match="too busy"):
        remote.parse_result(json.dumps({"busy": "machine too busy"}), [VIDEO])


def test_agent_uses_the_network_container_when_configured(monkeypatch):
    monkeypatch.setattr(remote, "run", lambda *a: "remote")
    monkeypatch.setattr(agent.verify, "run", lambda *a: "local")
    monkeypatch.delenv("VERIFIER_URL", raising=False)
    assert agent.run_verification(None, [], 1, None) == "local"
    monkeypatch.setenv("VERIFIER_URL", "http://network:8001")
    assert agent.run_verification(None, [], 1, None) == "remote"
    assert not agent.needs_root()
