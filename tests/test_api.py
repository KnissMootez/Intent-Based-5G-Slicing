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


def chat_events(response):
    return [json.loads(line) for line in response.text.splitlines()]


def scripted_turn(monkeypatch, turn):
    fresh = api.WebChat()
    monkeypatch.setattr(api, "web_chat", fresh)
    monkeypatch.setattr(fresh.agent, "turn", turn)
    return fresh


def test_page_is_served(client):
    response = client.get("/")
    assert response.status_code == 200
    assert "Intent-based slicing" in response.text


def test_chat_streams_progress_then_the_answer(client, monkeypatch):
    def turn(message):
        agent.console.print("attempt 1/3")
        return f"answered: {message}"

    scripted_turn(monkeypatch, turn)
    events = chat_events(client.post("/chat", json={"message": "hello"}))
    assert {"type": "progress", "text": "attempt 1/3"} in events
    assert events[-1] == {"type": "answer", "text": "answered: hello"}


def test_chat_output_is_given_back_to_the_terminal_afterwards(client, monkeypatch):
    scripted_turn(monkeypatch, lambda message: "ok")
    before = agent.console.file
    client.post("/chat", json={"message": "hello"})
    assert agent.console.file is before


def test_removal_waits_for_yes_from_the_person(client, monkeypatch):
    web = scripted_turn(monkeypatch, lambda message: "?")
    answers = []

    def turn(message):
        answers.append(web.confirm("Remove slice embb-h5-h6?"))
        return "done"

    web.agent.turn = turn
    original = web.events.put

    def click_yes_when_asked(event):
        original(event)
        if event and event["type"] == "confirm":
            assert client.post("/chat/confirm", json={"yes": True}).status_code == 200

    web.events.put = click_yes_when_asked
    events = chat_events(client.post("/chat", json={"message": "remove it"}))
    assert answers == [True]
    assert {"type": "confirm", "question": "Remove slice embb-h5-h6?"} in events


def test_no_answer_means_no(monkeypatch):
    monkeypatch.setattr(api, "CONFIRM_TIMEOUT_S", 0.01)
    assert api.WebChat().confirm("Remove?") is False


def test_a_stale_click_cannot_answer_a_new_question(monkeypatch):
    monkeypatch.setattr(api, "CONFIRM_TIMEOUT_S", 0.01)
    web = api.WebChat()
    web.answers.put(True)
    assert web.confirm("Remove?") is False


def test_confirm_without_a_question_is_refused(client):
    assert client.post("/chat/confirm", json={"yes": True}).status_code == 409


def test_second_message_while_busy_is_refused(client, monkeypatch):
    web = scripted_turn(monkeypatch, lambda message: "ok")
    web.busy.acquire()
    assert client.post("/chat", json={"message": "hi"}).status_code == 409
    web.busy.release()


def test_llm_outage_ends_the_turn_and_forgets_it(client, monkeypatch):
    import httpx
    import openai

    web = api.WebChat()
    monkeypatch.setattr(api, "web_chat", web)

    def down(*a, **k):
        response = httpx.Response(500, request=httpx.Request("POST", "https://x.invalid"))
        raise openai.InternalServerError("down", response=response, body=None)

    monkeypatch.setattr(api.chat.llm, "client", down)
    events = chat_events(client.post("/chat", json={"message": "hi"}))
    assert events[-1]["type"] == "error" and "LLM unavailable" in events[-1]["text"]
    assert len(web.agent.messages) == 1  # only the system prompt
