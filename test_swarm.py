"""Tests for the subagents and the parts of the agent they depend on. No network needed."""
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

import dumbo
import swarm
import tools


def call(name, arguments, id="c1"):
    if not isinstance(arguments, str):
        arguments = json.dumps(arguments)
    return {"id": id, "type": "function", "function": {"name": name, "arguments": arguments}}


def reply(content="", *calls):
    message = {"role": "assistant", "content": content}
    return ({**message, "tool_calls": list(calls)} if calls else message), None


@pytest.fixture
def agent(tmp_path, monkeypatch):
    monkeypatch.setattr(tools, "ROOT", tmp_path.resolve())
    agent = dumbo.Agent("key")
    agent.always_edit = True
    return agent


def start(agent, ask, tasks=("task",)):
    agent.swarm.ask = ask
    names = agent.swarm.start(list(tasks), "model")
    agent.swarm.wait()
    return [agent.swarm.agents[name] for name in names]


def test_planner_splits_with_a_server_that_only_streams_on_request(agent, monkeypatch):
    """Like Sarvam: without "stream": true the answer is one JSON body, not data: lines."""
    class Server(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            text = "- Fix a.py\n2. Fix src/*"
            self.send_response(200)
            self.end_headers()
            if body.get("stream"):
                data = json.dumps({"choices": [{"delta": {"content": text}}]})
                self.wfile.write(f"data: {data}\n\ndata: [DONE]\n\n".encode())
            else:
                self.wfile.write(json.dumps({"choices": [{"message": {"content": text}}]}).encode())

    server = HTTPServer(("127.0.0.1", 0), Server)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(dumbo, "BASE_URL", f"http://127.0.0.1:{server.server_port}")
    try:
        assert agent.plan_swarm("fix both") == ["Fix a.py", "Fix src/*"]
    finally:
        server.shutdown()


def test_empty_reply_is_an_error(agent, monkeypatch):
    monkeypatch.setattr(dumbo, "stream_events", lambda *_: iter(
        [{"choices": [{"delta": {}, "finish_reason": "length"}]}]))
    with pytest.raises(dumbo.ApiError, match="length limit"):
        agent.ask_quiet({"model": "m", "messages": []})


def test_subagent_edits_and_repairs_broken_json(agent, tmp_path):
    seen = []
    replies = iter([reply("", call("write_file", '{"path": "a')),
                    reply("", call("write_file", {"path": "a.txt", "content": "hi"})),
                    reply("wrote it")])

    def ask(payload):
        seen.append(json.loads(json.dumps(payload["messages"])))
        return next(replies)

    sub, = start(agent, ask)
    assert (sub.status, sub.summary) == ("done", "wrote it")
    assert (tmp_path / "a.txt").read_text() == "hi"
    assert seen[1][2]["tool_calls"][0]["function"]["arguments"] == "{}"


def test_failed_subagent_releases_its_locks(agent):
    replies = iter([reply("", call("lock_file", {"path": "a.txt"}))])
    sub, = start(agent, lambda _: next(replies))  # the second call raises StopIteration
    assert sub.status == "failed"
    assert agent.swarm.locks.held() == {}


def test_stop_skips_remaining_calls_and_leaves_finished_agents_alone(agent, tmp_path):
    def ask(_):
        agent.swarm.agents["Ada"].stop.set()
        return reply("", call("write_file", {"path": "a.txt", "content": "x"}))

    sub, = start(agent, ask)
    assert sub.status == "stopped" and not (tmp_path / "a.txt").exists()
    assert "Nothing to stop" in agent.swarm.stop()
    assert sub.status == "stopped"


def test_suggest_mode_cannot_start_subagents(agent):
    agent.mode = "suggest"
    names = [schema["function"]["name"] for schema in tools.schemas(False)]
    assert "swarm_start" not in names
    assert "not available" in agent.run_tool("swarm_start", '{"tasks": ["x"]}')
    agent.command("/swarm change everything")
    assert not agent.swarm.agents


def test_task_starting_with_a_subcommand_word_is_planned(agent, monkeypatch):
    planned = []
    monkeypatch.setattr(agent, "plan_swarm", lambda task: planned.append(task) or [])
    agent.command("/swarm stop the crash in a.py")
    agent.command("/swarm logs Ada 20")
    assert planned == ["stop the crash in a.py"]


def test_output_that_looks_like_markup_does_not_crash(agent):
    sub = agent.swarm.agents["Ada"] = swarm.Subagent(agent.swarm, "Ada", "t", "m")
    sub.note("x[/foo]")
    agent.command("/swarm logs Ada")


def test_main_agent_respects_locks_and_newer_content(agent, tmp_path):
    file = tmp_path / "a.txt"
    file.write_text("one")
    agent.swarm.locks.acquire("a.txt", "Ada")
    edit = json.dumps({"path": "a.txt", "old_text": "one", "new_text": "two"})
    assert "locked" in agent.run_tool("edit_file", edit)
    agent.swarm.locks.release("a.txt", "Ada")
    assert "changed" in agent.apply_edit(file.resolve(), "stale", "two")
    assert file.read_text() == "one"
    assert agent.run_tool("edit_file", edit) == "Saved a.txt"


def test_compact_tool_keeps_history_valid(agent, monkeypatch):
    monkeypatch.setattr(dumbo, "stream_events",
                        lambda *_: iter([{"choices": [{"delta": {"content": "summary"}}]}]))
    roles, replies = [], iter([(reply("", call("compact", {}))[0], False), (reply("ok")[0], False)])

    def ask_model():
        roles.append([message["role"] for message in agent.messages])
        return next(replies)

    monkeypatch.setattr(agent, "ask_model", ask_model)
    agent.run_turn("hello")
    assert roles == [["user"], ["user"]]  # no tool answer without the call it belongs to


def test_without_a_terminal_edits_are_declined(agent, tmp_path):
    agent.always_edit = False
    result = agent.run_tool("write_file", '{"path": "a.txt", "content": "x"}')
    assert "declined" in result and not (tmp_path / "a.txt").exists()


def test_memory_write_refuses_the_session_file(agent):
    with pytest.raises(tools.ToolError, match="notes.md"):
        tools.memory_write("session.md", "summary")


def test_command_timeout_stops_child_programs(agent):
    started = time.monotonic()
    slow = "ping -n 15 127.0.0.1" if dumbo.os.name == "nt" else "sleep 15 & sleep 15"
    assert "did not finish in 1s" in tools.run_command(slow + " && echo x", 1)
    assert time.monotonic() - started < 8


def test_slow_command_reports_that_it_is_running(agent, monkeypatch):
    monkeypatch.setattr(tools, "CHECK_SECONDS", 1)
    checks = []
    slow = "ping -n 4 127.0.0.1 >nul" if dumbo.os.name == "nt" else "sleep 3"
    result = tools.run_command(f"echo working&& {slow}&& echo end", 20, lambda *a: checks.append(a))
    assert result.startswith("exit code 0") and "end" in result
    assert len(checks) in (2, 3) and checks[0] == (1, 20, "working")


def test_search_returns_the_first_answer_without_waiting(monkeypatch):
    def slow(*_):
        time.sleep(3)
        return "slow"

    monkeypatch.setattr(tools, "SEARCH_GROUPS", ((("Slow", slow), ("Fast", lambda *_: "fast")),))
    monkeypatch.setattr(tools, "search_cache", {})
    started = time.monotonic()
    assert tools.web_search("q") == "fast"
    assert time.monotonic() - started < 2


@pytest.mark.parametrize("answer, times, saved", [("always", 1, True), ("y", 2, True),
                                                  ("n", 2, False), ("use tabs", 2, False)])
def test_edit_approval(agent, tmp_path, monkeypatch, answer, times, saved):
    agent.always_edit, asked = False, []
    monkeypatch.setattr(agent, "ask_user", lambda question: asked.append(question) or answer)
    for name in ("a.txt", "b.txt"):
        result = agent.run_tool("write_file", json.dumps({"path": name, "content": "x"}))
    assert len(asked) == times and (tmp_path / "b.txt").exists() == saved
    assert saved or "declined" in result
    assert not agent.always_run  # edits and commands are approved separately


def test_command_approval(agent, monkeypatch):
    monkeypatch.setattr(agent, "ask_user", lambda _: "n")
    assert "not run" in agent.run_tool("run_command", '{"command": "echo hi"}')
    monkeypatch.setattr(agent, "ask_user", lambda _: "a")
    assert "exit code 0" in agent.run_tool("run_command", '{"command": "echo hi"}')
    assert agent.always_run


def test_restarts_do_not_pile_up_prefixes(agent, tmp_path):
    file = tmp_path / ".dumbo" / "session.md"
    file.parent.mkdir()
    prefix = dumbo.SUMMARY_PREFIX
    file.write_text(f"USER: {prefix}USER: {prefix}we fixed a.py\n", encoding="utf-8")
    for _ in range(3):
        agent.messages = []
        agent.restore_session()
        assert agent.messages == [{"role": "user", "content": prefix + "we fixed a.py"}]
        agent.save_session()
    assert file.read_text(encoding="utf-8") == "we fixed a.py\n"


def test_one_shot_leaves_the_saved_conversation_alone(tmp_path, monkeypatch):
    monkeypatch.setattr(tools, "ROOT", tools.ROOT)  # main changes these, so put them back after
    monkeypatch.setattr(tools, "API_KEY", "")
    file = tmp_path / ".dumbo" / "session.md"
    file.parent.mkdir()
    file.write_text("earlier chat", encoding="utf-8")
    seen = []
    monkeypatch.setattr(dumbo, "load_key", lambda: "key")
    monkeypatch.setattr(dumbo.Agent, "ask_model",
                        lambda self: seen.extend(self.messages) or (reply("ok")[0], False))
    monkeypatch.setattr(dumbo.sys, "argv", ["dumbo.py", "-p", "hi", str(tmp_path)])
    dumbo.main()
    assert seen == [{"role": "user", "content": "hi"}]
    assert file.read_text(encoding="utf-8") == "earlier chat"


@pytest.mark.parametrize("model, compacts", [("sarvam-105b-conversations", True),
                                             ("sarvam-105b", False), ("glm5.3", False)])
def test_context_limits_follow_the_model(agent, monkeypatch, model, compacts):
    called = []
    monkeypatch.setattr(agent, "compact", lambda: called.append(1))
    agent.model = model
    agent.messages = [{"role": "user", "content": "x" * 75000}]  # about 25,000 tokens
    agent.fit_context()
    assert bool(called) == compacts


def test_trimming_makes_room_before_compacting(agent, monkeypatch):
    monkeypatch.setattr(agent, "compact", lambda: pytest.fail("trimming was enough"))
    agent.model = "sarvam-105b-conversations"
    agent.messages = [{"role": "tool", "content": "x" * 75000}] + [
        {"role": "user", "content": "hi"}] * 6
    agent.fit_context()
    assert "dropped" in agent.messages[0]["content"]
