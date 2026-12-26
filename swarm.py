"""Subagents that work in the background while the main agent keeps talking.

Each subagent is a thread with its own conversation, a shared message channel and a
lock table so two agents never write the same file at once. Their output goes to a
per-agent log, not the console; the user reads it with /swarm logs.
"""

import json
import threading
import time

import tools

MAX_STEPS = 20
LOCK_TIMEOUT = 60
LOG_LINES = 400
MAX_TOKENS = 8192
MAX_RESULT_CHARS = 20000  # longer tool output is cut, it would only crowd the context
LOG_ARG_CHARS = 300  # how much of a tool call goes into the log
SUMMARY_CHARS = 300  # how much of the summary goes to the channel
NOTICE_CHARS = 120  # how much of the summary goes to the orchestrator

NAMES = ("Ada", "Bram", "Cleo", "Dijkstra", "Euler", "Fermat", "Gauss", "Hopper",
         "Iris", "Juno", "Knuth", "Lovelace", "Mira", "Noor", "Orwell", "Pascal",
         "Quinn", "Raman", "Sagan", "Turing", "Ulam", "Volta", "Wren", "Yao")

SUBAGENT_PROMPT = """You are {name}, a subagent working for Dumbo in the project folder {root}.
Your task: {task}

- Work only on your task. Other agents are working on other tasks at the same time.
- Files are locked while you write them. If a file is locked by another agent, wait or
  pick a different file; never edit a file you do not own.
- Use channel_post to tell the others what you found or what you need, and channel_read
  to see what they said. The orchestrator reads the same channel.
- You cannot run shell commands and nobody will approve an edit for you, so make the
  change yourself with edit_file or write_file.
- When you are done, reply with a short summary of what you changed and anything left
  open. Do not ask questions you can answer yourself.
"""


def _path(args):
    """The project-relative path a tool call is about."""
    return tools.rel(tools.resolve(args["path"]))


def _parse_arguments(arguments):
    """The model sends arguments as JSON text; anything else is a mistake to report."""
    args = json.loads(arguments or "{}")
    if not isinstance(args, dict):
        raise ValueError("arguments must be an object")
    return args


def _valid_arguments(arguments):
    """Broken JSON makes the next request fail, so replace it with an empty object."""
    try:
        json.loads(arguments)
    except (TypeError, ValueError):
        return "{}"
    return arguments


def _truncate(result):
    if len(result) > MAX_RESULT_CHARS:
        return result[:MAX_RESULT_CHARS] + "\n... truncated"
    return result


class Channel:
    """A shared message board every agent can post to and read."""

    def __init__(self):
        self._lock = threading.Lock()
        self._messages = []  # (number, sender, text), numbered from 0 in order

    def post(self, sender, text):
        with self._lock:
            self._messages.append((len(self._messages), sender, text.strip()))

    def since(self, index=0):
        with self._lock:
            return self._messages[max(int(index), 0):]

    def render(self, index=0):
        messages = self.since(index)
        if not messages:
            return "(the channel is empty)"
        return "\n".join(f"[{number}] {sender}: {text}" for number, sender, text in messages)


class Locks:
    """One lock per file path, so two agents never write the same file at once."""

    def __init__(self):
        self._lock = threading.Lock()
        self._held = {}  # path -> owner

    def acquire(self, path, owner, timeout=LOCK_TIMEOUT):
        deadline = time.monotonic() + timeout
        while True:
            with self._lock:
                holder = self._held.get(path)
                if holder in (None, owner):
                    self._held[path] = owner
                    return True
                if time.monotonic() >= deadline:
                    return False
            time.sleep(0.25)

    def release(self, path, owner):
        with self._lock:
            if self._held.get(path) == owner:
                del self._held[path]

    def release_all(self, owner):
        with self._lock:
            self._held = {path: held for path, held in self._held.items() if held != owner}

    def holder(self, path):
        """Who has this path locked, for an error message."""
        with self._lock:
            return self._held.get(path, "another agent")

    def held(self):
        with self._lock:
            return dict(self._held)


class Subagent:
    """One background worker: its own conversation, log and inbox."""

    def __init__(self, swarm, name, task, model):
        self.swarm = swarm
        self.name = name
        self.task = task
        self.model = model
        self.status = "starting"
        self.summary = ""
        self.log = []
        self.inbox = []
        self.owned = set()  # files this agent locked on purpose
        self.stop = threading.Event()
        self.system = SUBAGENT_PROMPT.format(name=name, task=task, root=tools.ROOT)
        self.messages = [{"role": "user", "content": f"Your task: {task}"}]
        self.thread = threading.Thread(target=self._run, name=f"swarm-{name}", daemon=True)

    def note(self, text):
        stamp = time.strftime("%H:%M:%S")
        with self.swarm.lock:
            self.log.append(f"{stamp} {text}")
            del self.log[:-LOG_LINES]

    def _has_inbox(self):
        with self.swarm.lock:
            return bool(self.inbox)

    def _take_inbox(self):
        with self.swarm.lock:
            pending, self.inbox = self.inbox, []
        for text in pending:
            self.messages.append({"role": "user",
                                  "content": f"Message from the orchestrator: {text}"})
            self.note(f"orchestrator: {text}")

    def _payload(self):
        return {
            "model": self.model,
            "messages": [{"role": "system", "content": self.system}, *self.messages],
            "tools": self.swarm.schemas(),
            "reasoning_effort": "low",
            "max_tokens": MAX_TOKENS,
        }

    def _run(self):
        self.status = "working"
        try:
            self._work()
        except Exception as e:  # a dead subagent must not take the process down
            self.note(f"Failed: {e}")
            self.status = "failed"
            self.swarm.notice(f"{self.name} failed: {e}")
            return
        finally:
            self.swarm.locks.release_all(self.name)
        self.status = "stopped" if self.stop.is_set() else "done"
        self.swarm.channel.post(self.name, f"finished: {self.summary[:SUMMARY_CHARS]}")
        self.swarm.notice(f"{self.name} {self.status}: {self.summary[:NOTICE_CHARS]}")

    def _work(self):
        for _ in range(MAX_STEPS):
            if self.stop.is_set():
                return
            self._take_inbox()
            message, _ = self.swarm.ask(self._payload())
            if self.stop.is_set():
                return
            calls = message.get("tool_calls") or []
            self.messages.append(message)
            if message.get("content"):
                self.note(message["content"])
            if not calls:
                if self._has_inbox():
                    continue  # a message arrived while it was finishing, so answer it
                self.summary = message.get("content") or ""
                return
            self._run_calls(calls)
        self.summary = f"Hit the {MAX_STEPS} step limit, the task may be unfinished."
        self.note(self.summary)

    def _run_calls(self, calls):
        for call in calls:
            if self.stop.is_set():
                return
            function = call["function"]
            result = self.run_tool(function["name"], function["arguments"])
            function["arguments"] = _valid_arguments(function["arguments"])
            self.messages.append({"role": "tool", "tool_call_id": call["id"],
                                  "content": result})

    def write(self, name, args):
        path = _path(args)
        if not self.swarm.locks.acquire(path, self.name):
            return (f"Error: {path} is locked by {self.swarm.locks.holder(path)}. "
                    "Wait, or work on another file.")
        try:
            full, before, after = tools.FUNCTIONS[name](**args)
            tools.save(full, after)
            self.note(f"wrote {path}")
            return f"Saved {path}"
        finally:
            if path not in self.owned:
                self.swarm.locks.release(path, self.name)

    def _lock(self, args):
        path = _path(args)
        timeout = int(args.get("timeout", LOCK_TIMEOUT))
        if not self.swarm.locks.acquire(path, self.name, timeout):
            return f"Error: {path} is locked by {self.swarm.locks.holder(path)}."
        self.owned.add(path)
        return f"Locked {path}."

    def _unlock(self, args):
        path = _path(args)
        self.owned.discard(path)
        self.swarm.locks.release(path, self.name)
        return f"Unlocked {path}."

    def run_tool(self, name, arguments):
        try:
            args = _parse_arguments(arguments)
        except ValueError as e:
            return f"Error: could not read the arguments ({e}). Send valid JSON."
        self.note(f"{name} {json.dumps(args)[:LOG_ARG_CHARS]}")
        try:
            if name == "channel_post":
                self.swarm.channel.post(self.name, args.get("text", ""))
                return "Posted to the channel."
            if name == "channel_read":
                return self.swarm.channel.render(int(args.get("since", 0)))
            if name == "lock_file":
                return self._lock(args)
            if name == "unlock_file":
                return self._unlock(args)
            if name == "run_command":
                return "Error: subagents cannot run shell commands."
            if name in ("edit_file", "write_file"):
                return self.write(name, args)
            if name in tools.FUNCTIONS:
                return _truncate(tools.FUNCTIONS[name](**args))
            return f"Error: {name} is not available to subagents"
        except Exception as e:  # bad arguments can fail in many ways, let the model correct itself
            return f"Error: {type(e).__name__}: {e}"


class Swarm:
    """Owns the subagents, the shared channel and the file locks."""

    def __init__(self, ask):
        self.ask = ask  # (payload) -> (message, usage)
        self.channel = Channel()
        self.locks = Locks()
        self.lock = threading.Lock()
        self.agents = {}
        self.notices = []

    def schemas(self):
        read = [schema for _, schema in tools.READ_TOOLS + tools.MEMORY_TOOLS]
        edit = [schema for function, schema in tools.EDIT_TOOLS
                if function.__name__ != "run_command"]  # subagents cannot run commands
        return read + edit + [schema for _, schema in tools.SUBAGENT_TOOLS]

    def notice(self, text):
        with self.lock:
            self.notices.append(text)

    def drain_notices(self):
        with self.lock:
            notices, self.notices = self.notices, []
        return notices

    def _free_name(self):
        for name in NAMES:
            if name not in self.agents:
                return name
        return f"Agent{len(self.agents) + 1}"

    def _unknown(self, name):
        return f"No subagent named {name}. Have: {', '.join(self.agents) or 'none'}"

    def start(self, tasks, model):
        started = []
        with self.lock:
            for task in tasks:
                name = self._free_name()
                agent = Subagent(self, name, task, model)
                self.agents[name] = agent
                agent.thread.start()
                started.append(name)
        return started

    def wait(self):
        for agent in list(self.agents.values()):
            while agent.thread.is_alive():
                agent.thread.join(0.5)  # short waits, so Ctrl+C still works on Windows

    def status(self):
        if not self.agents:
            return "No subagents have been started."
        lines = [f"{agent.name}: {agent.status} — {agent.task[:80]}"
                 for agent in self.agents.values()]
        held = self.locks.held()
        if held:
            lines.append("Locks: " + ", ".join(f"{path} ({owner})"
                                               for path, owner in held.items()))
        return "\n".join(lines)

    def logs(self, name="", lines=40):
        if not name:
            return self.status()
        agent = self.agents.get(name)
        if agent is None:
            return self._unknown(name)
        with self.lock:
            entries = agent.log[-int(lines):]
        return f"{agent.name} ({agent.status})\n" + ("\n".join(entries) or "(no log yet)")

    def send(self, name, text):
        agent = self.agents.get(name)
        if agent is None:
            return self._unknown(name)
        if agent.status not in ("starting", "working"):
            return f"{name} is {agent.status} and cannot take messages."
        with self.lock:
            agent.inbox.append(text)
        return f"Sent to {name}."

    def stop(self, name=None):
        if name and name not in self.agents:
            return self._unknown(name)
        targets = [self.agents[name]] if name else list(self.agents.values())
        targets = [agent for agent in targets if agent.status in ("starting", "working")]
        if not targets:
            return "Nothing to stop, no matching subagent is running."
        for agent in targets:
            agent.stop.set()
            agent.status = "stopping"
        return f"Stopping {', '.join(agent.name for agent in targets)}."
