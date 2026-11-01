import json
from types import SimpleNamespace

import pytest

from slicing import agent, chat
from slicing.spec import SliceFile, SliceSpec

VIDEO = SliceSpec(
    name="embb-h5-h6",
    src_ip="10.0.0.5",
    dst_ip="10.0.0.6",
    queue_id=1,
    min_bandwidth_mbps=40,
)


@pytest.fixture
def deployed(tmp_path, monkeypatch):
    """A temporary deployed.json holding one video slice."""
    path = tmp_path / "deployed.json"
    path.write_text(SliceFile(slices=[VIDEO]).model_dump_json())
    monkeypatch.setattr(agent, "DEPLOYED_FILE", path)
    monkeypatch.setattr(agent, "LOG_FILE", tmp_path / "log.jsonl")
    return path


def tool_call(name, args, call_id="call-1"):
    function = SimpleNamespace(name=name, arguments=json.dumps(args))
    return SimpleNamespace(
        id=call_id,
        function=function,
        model_dump=lambda: {"id": call_id, "type": "function", "function": vars(function)},
    )


class FakeLLM:
    """Plays back scripted replies: each is a list of tool calls, or a final answer."""

    def __init__(self, replies):
        self.replies = list(replies)
        self.requests = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    def create(self, **kwargs):
        self.requests.append(kwargs["messages"][:])
        reply = self.replies.pop(0)
        calls = reply if isinstance(reply, list) else None
        message = SimpleNamespace(content=None if calls else reply, tool_calls=calls)
        return SimpleNamespace(choices=[SimpleNamespace(message=message)])


def use_fake_llm(monkeypatch, replies):
    fake = FakeLLM(replies)
    monkeypatch.setattr(chat.llm, "client", lambda: fake)
    monkeypatch.setattr(chat.llm, "model", lambda: "fake-model")
    return fake


def test_list_slices_shows_hosts_and_targets(deployed):
    slices = chat.list_slices()["slices"]
    assert slices == [
        {
            "name": "embb-h5-h6",
            "from": "h5",
            "to": "h6",
            "min_bandwidth_mbps": 40,
            "max_bandwidth_mbps": None,
            "max_latency_ms": None,
            "path": "fast",
            "isolated": False,
        }
    ]


def test_removal_needs_the_users_yes(deployed):
    assert chat.remove("embb-h5-h6", confirm=lambda q: False)["removed"] is False
    assert [s.name for s in agent.load_deployed().slices] == ["embb-h5-h6"]
    assert chat.remove("embb-h5-h6", confirm=lambda q: True)["removed"] is True
    assert agent.load_deployed().slices == []


def test_unknown_slice_is_not_removed(deployed):
    asked = []
    result = chat.remove("nope", confirm=lambda q: asked.append(q) or True)
    assert result["removed"] is False
    assert asked == []  # nothing to confirm


def test_stale_live_status_means_the_live_network_is_down(tmp_path, monkeypatch):
    status = tmp_path / "live-status.json"
    status.write_text(json.dumps({"time": 1000, "slices": [], "best_effort_mbps": 90}))
    monkeypatch.setattr(chat, "STATUS_FILE", status)
    assert "slices" in chat.live_status(now=1005)
    assert "not running" in chat.live_status(now=1100)["error"]


def test_turn_runs_tools_then_answers_with_their_results(deployed, monkeypatch):
    fake = use_fake_llm(
        monkeypatch,
        [[tool_call("list_slices", {})], "One slice is deployed: embb-h5-h6, at least 40 Mbit/s."],
    )
    answer = chat.ChatAgent(confirm=lambda q: False).turn("what is deployed?")
    assert "embb-h5-h6" in answer
    tool_message = fake.requests[1][-1]
    assert tool_message["role"] == "tool"
    assert json.loads(tool_message["content"])["slices"][0]["name"] == "embb-h5-h6"


def test_model_cannot_remove_without_confirmation(deployed, monkeypatch):
    use_fake_llm(
        monkeypatch,
        [[tool_call("remove_slice", {"name": "embb-h5-h6"})], "Removal was not confirmed."],
    )
    chat.ChatAgent(confirm=lambda q: False).turn("delete the video slice")
    assert [s.name for s in agent.load_deployed().slices] == ["embb-h5-h6"]


def test_conversation_is_remembered_across_turns(deployed, monkeypatch):
    fake = use_fake_llm(monkeypatch, ["Hello.", "You asked about video earlier."])
    bot = chat.ChatAgent()
    bot.turn("tell me about video")
    bot.turn("what did I ask?")
    contents = [m["content"] for m in fake.requests[1]]
    assert "tell me about video" in contents and "Hello." in contents


def test_change_goes_through_make_before_break(deployed, monkeypatch):
    calls = []

    def fake_run_agent(request, duration, replaces=None):
        calls.append((request, replaces))
        return agent.Outcome(False, "not deployed: targets missed")

    monkeypatch.setattr(agent, "run_agent", fake_run_agent)
    use_fake_llm(
        monkeypatch,
        [
            [tool_call("change_slice", {"name": "embb-h5-h6", "request": "video h5 to h6, 60"})],
            "The change failed verification; the old slice is still running.",
        ],
    )
    chat.ChatAgent().turn("raise the video slice to 60 Mbps")
    assert calls == [("video h5 to h6, 60", "embb-h5-h6")]
    assert [s.name for s in agent.load_deployed().slices] == ["embb-h5-h6"]  # untouched
