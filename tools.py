"""The tools Dumbo can call. Each one takes plain arguments and returns a string for the model.

To add a tool: write a function, then add an entry to TOOLS at the bottom.
"""

import difflib
import functools
import html
import json
import os
import re
import signal
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed, TimeoutError as FutureTimeout
from fnmatch import fnmatch
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qs, quote, unquote, urlencode, urlparse
from urllib.request import Request, urlopen

import certifi

ROOT = Path.cwd().resolve()  # changed by dumbo.py when a folder is passed

SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", "env", "dist", "build",
             ".next", "target", ".idea", ".vscode", ".pytest_cache", ".mypy_cache", ".dumbo"}
MAX_LINES = 1500
MAX_RESULTS = 200
MAX_LINE_CHARS = 2000  # longer lines are cut when shown to the model
MAX_FILE_BYTES = 1_000_000  # files bigger than this are not searched
NEVER = float("-inf")  # a time that has always already passed


class ToolError(Exception):
    """A problem the model should be told about so it can correct itself."""


# ---------- helpers ----------

SECRET_NAMES = {".npmrc", ".netrc", ".pypirc", "credentials", "credentials.json", "id_rsa",
                "id_dsa", "id_ecdsa", "id_ed25519", "secrets.json", "secrets.yaml", "secrets.yml"}
SECRET_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".keystore")


def is_secret(path):
    name = path.name.lower()
    if name.startswith(".env") and not name.endswith((".example", ".sample", ".template")):
        return True
    return name in SECRET_NAMES or name.endswith(SECRET_SUFFIXES)


def resolve(path):
    """Turn a model-supplied path into a real one, refusing anything outside the project."""
    full = (ROOT / path).resolve()
    if not full.is_relative_to(ROOT):
        raise ToolError(f"{path} is outside the project folder")
    if is_secret(full):
        raise ToolError(f"{path} holds secrets and is off limits")
    return full


def rel(path):
    return path.relative_to(ROOT).as_posix()


def read_text(path):
    if not path.is_file():
        raise ToolError(f"File not found: {path.name}. Use list_files to see what exists.")
    try:
        return path.read_bytes().decode("utf-8")
    except UnicodeDecodeError:
        raise ToolError(f"{path.name} is not a UTF-8 text file")


def gitignore_patterns():
    """Read the project's .gitignore, if there is one."""
    path = ROOT / ".gitignore"
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except OSError:
        return []
    return [line.strip() for line in lines
            if line.strip() and not line.strip().startswith(("#", "!"))]


def ignored(path, patterns):
    for pattern in patterns:
        pattern = pattern.rstrip("/")
        if fnmatch(path.name, pattern) or fnmatch(rel(path), pattern):
            return True
    return False


def walk(start):
    patterns = gitignore_patterns()
    for folder, dirs, files in os.walk(start):
        dirs[:] = sorted(d for d in dirs
                         if d not in SKIP_DIRS and not ignored(Path(folder) / d, patterns))
        for name in sorted(files):
            path = Path(folder) / name
            if not path.is_symlink() and not is_secret(path) and not ignored(path, patterns):
                yield path


def matches(path, glob):
    return not glob or fnmatch(path.name, glob) or fnmatch(rel(path), glob)


# ---------- read-only tools ----------

def list_files(path=".", glob=""):
    start = resolve(path)
    if not start.is_dir():
        raise ToolError(f"Not a folder: {path}")
    found = []
    for file in walk(start):
        if matches(file, glob):
            found.append(rel(file))
            if len(found) == MAX_RESULTS:
                found.append(f"... stopped at {MAX_RESULTS} files, narrow it with path or glob")
                break
    return "\n".join(found) or "No files found"


def read_file(path, offset=1, limit=MAX_LINES):
    lines = read_text(resolve(path)).splitlines()
    if not lines:
        return "(empty file)"
    first = max(int(offset), 1) - 1
    chunk = lines[first:first + max(int(limit), 1)]
    if not chunk:
        raise ToolError(f"offset {offset} is past the end, the file has {len(lines)} lines")
    out = "\n".join(f"{n}\t{line[:MAX_LINE_CHARS]}" for n, line in enumerate(chunk, first + 1))
    if any(len(line) > MAX_LINE_CHARS for line in chunk):
        out += f"\n... some lines were cut at {MAX_LINE_CHARS} characters"
    last = first + len(chunk)
    if last < len(lines):
        out += f"\n... {len(lines) - last} more lines, continue with offset={last + 1}"
    return out


def search_code(pattern, path=".", glob=""):
    try:
        regex = re.compile(pattern, re.IGNORECASE)
    except re.error as e:
        raise ToolError(f"Bad regex: {e}")
    start = resolve(path)
    if not start.exists():
        raise ToolError(f"Path not found: {path}")
    hits = []
    for file in ([start] if start.is_file() else walk(start)):
        if not matches(file, glob) or file.stat().st_size > MAX_FILE_BYTES:
            continue
        try:
            text = read_text(file)
        except (ToolError, OSError):
            continue
        for n, line in enumerate(text.splitlines(), 1):
            if regex.search(line):
                hits.append(f"{rel(file)}:{n}: {line.strip()[:200]}")
                if len(hits) == MAX_RESULTS:
                    return "\n".join(hits) + f"\n... stopped at {MAX_RESULTS} matches"
    return "\n".join(hits) or "No matches"


# Exa and Parallel both run free search servers for agents that need no key or account.
# Each group is raced in parallel and the first good answer wins. The next group is tried only
# if the one before finds nothing. Wikipedia is last: it is so fast that it could win every
# race, and it is rarely what a coding question needs.
SEARCH_COOLDOWN = 300  # seconds to skip a provider after it fails
RACE_TIMEOUT = 45  # seconds to wait for one group before trying the next
DDG_GAP = 3  # seconds between requests to DuckDuckGo
DDG_RETRIES = (5, 15)  # seconds to wait before each DuckDuckGo retry
SESSION_ID = uuid.uuid4().hex  # random per run, Parallel uses it for its free limit
search_cache = {}  # (query, max_results) -> text, for this session
search_resume = {}  # provider -> time it may be used again
cache_lock = threading.Lock()
search_lock = threading.Lock()  # one search at a time, so DDG's pacing stays correct
ddg_last = NEVER


@functools.cache
def certificates():
    """The system's certificates plus certifi's, as a build cannot always find the system's."""
    context = ssl.create_default_context()
    context.load_verify_locations(certifi.where())
    return context


def http(request, timeout=20):
    """Returns (status, body), with error statuses returned rather than raised."""
    try:
        with urlopen(request, timeout=timeout, context=certificates()) as response:
            return response.status, response.read().decode("utf-8", "replace")
    except HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")
    except (OSError, HTTPException) as e:
        raise ToolError(str(e) or type(e).__name__)


def call_mcp(url, name, arguments):
    """Call one tool on a hosted MCP server and return its result object."""
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": name, "arguments": arguments}}
    status, reply = http(Request(url, data=json.dumps(body).encode(), headers={
        "Content-Type": "application/json", "Accept": "application/json, text/event-stream",
        "User-Agent": "dumbo/1.0"}))
    if status != 200:
        raise ToolError("free limit reached" if status == 429 else f"HTTP {status}")
    # The reply is either plain JSON or an event stream with the JSON on a "data:" line.
    for line in [reply, *reply.splitlines()]:
        try:
            message = json.loads(line.removeprefix("data:"))
        except ValueError:
            continue
        if isinstance(message, dict) and ("result" in message or "error" in message):
            result = message.get("result") or {}
            if "error" in message or result.get("isError"):
                raise ToolError(str(message.get("error") or result.get("content"))[:300])
            return result
    raise ToolError("unreadable reply")


def search_exa(query, count):
    result = call_mcp("https://mcp.exa.ai/mcp", "web_search_exa",
                      {"query": query, "objective": query, "numResults": count})
    found = "\n".join(part.get("text", "") for part in result.get("content", []))
    return found[:20000] if "URL:" in found else ""


def search_parallel(query, count):
    result = call_mcp("https://search.parallel.ai/mcp", "web_search",
                      {"objective": query, "search_queries": [query], "session_id": SESSION_ID})
    data = result.get("structuredContent") or json.loads(result["content"][0]["text"])
    return "\n\n".join(
        f"{item.get('title') or ''}\n{item['url']}\n" + "\n".join(item.get("excerpts") or [])[:2500]
        for item in data["results"][:count])


def search_duckduckgo(query, count):
    global ddg_last
    # urllib on purpose: DuckDuckGo answers httpx with 403 whatever headers it sends.
    request = Request("https://html.duckduckgo.com/html/?" + urlencode({"q": query}),
                      headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})
    for delay in (0, *DDG_RETRIES):
        time.sleep(max(delay, ddg_last + DDG_GAP - time.monotonic(), 0))
        try:
            status, page = http(request)
        finally:
            ddg_last = time.monotonic()
        results = parse_results(page)[:count]
        if results or (status == 200 and "anomaly" not in page):
            return "\n\n".join(f"{title}\n{url}\n{snippet}" for title, url, snippet in results)
    raise ToolError("rate limited")


def search_wikipedia(query, count):
    params = urlencode({"action": "query", "list": "search", "srsearch": query,
                        "format": "json", "srlimit": count})
    status, body = http(Request(f"https://en.wikipedia.org/w/api.php?{params}",
                                headers={"User-Agent": "dumbo/1.0"}))
    if status != 200:
        raise ToolError(f"HTTP {status}")
    hits = json.loads(body).get("query", {}).get("search", [])
    return "\n\n".join(f"{h['title']}\nhttps://en.wikipedia.org/wiki/"
                       f"{h['title'].replace(' ', '_')}\n{html.unescape(re.sub('<[^>]+>', '', h['snippet']))}"
                       for h in hits)


def search_searxng(query, count):
    status, body = http(Request(
        "https://searx.be/search?" + urlencode({"q": query, "format": "json"}),
        headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}))
    if status != 200:
        raise ToolError(f"HTTP {status}")
    results = json.loads(body).get("results", [])[:count]
    return "\n\n".join(f"{r.get('title', '')}\n{r.get('url', '')}\n{r.get('content', '')}"
                       for r in results)


SEARCH_GROUPS = ((("Exa", search_exa), ("Parallel", search_parallel)),
                 (("DuckDuckGo", search_duckduckgo), ("SearXNG", search_searxng)),
                 (("Wikipedia", search_wikipedia),))


def cached(key):
    """The cached answer for key, or None."""
    with cache_lock:
        return search_cache.get(key)


def remember(key, found):
    with cache_lock:
        search_cache[key] = found


def race(group, query, count, problems):
    """Run one group of providers at once and return (answer, answered).

    answer is the first non-empty result, or "". answered says whether any provider
    replied at all, even with nothing. Providers that fail are put on a cooldown and
    their problem is added to problems.
    """
    ready = [(name, search) for name, search in group
             if time.monotonic() >= search_resume.get(name, NEVER)]
    if not ready:
        return "", False
    answered = False
    pool = ThreadPoolExecutor(max_workers=len(ready))
    futures = {pool.submit(search, query, count): name for name, search in ready}
    try:
        for future in as_completed(futures, timeout=RACE_TIMEOUT):
            name = futures[future]
            try:
                found = future.result()
            except Exception as e:  # one broken provider must not stop the others
                search_resume[name] = time.monotonic() + SEARCH_COOLDOWN
                problems.append(f"{name}: {e}")
                continue
            if found:
                return found, True
            answered = True
    except FutureTimeout:
        problems.append(f"no answer in {RACE_TIMEOUT}s")
    finally:
        pool.shutdown(wait=False, cancel_futures=True)  # do not wait for the losers
    return "", answered


def web_search(query, max_results=6):
    count = min(max(int(max_results), 1), 10)
    key = (" ".join(query.lower().split()), count)
    if (found := cached(key)) is not None:
        return found
    with search_lock:  # one search at a time, so DDG's pacing stays correct
        if (found := cached(key)) is not None:  # another thread may have raced us to it
            return found
        problems, answered = [], False
        for group in SEARCH_GROUPS:
            found, replied = race(group, query, count, problems)
            if found:
                remember(key, found)
                return found
            answered = answered or replied
        if answered:
            return "No results"
        raise ToolError("Web search is unavailable for a few minutes, answer without it. "
                        + "; ".join(problems))


def parse_results(page):
    def clean(fragment):
        return html.unescape(re.sub(r"<[^>]+>", "", fragment)).strip()

    results = []
    # Each chunk after the first starts at a result title and contains that result's snippet.
    for chunk in re.split(r'(?=<a[^>]*class="result__a")', page)[1:]:
        link = re.match(r'<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>', chunk, re.S)
        if not link:
            continue
        url = html.unescape(link[1])
        url = parse_qs(urlparse(url).query).get("uddg", [url])[0]
        if "duckduckgo.com/y.js" in url:  # advert
            continue
        snippet = re.search(r'class="result__snippet"[^>]*>(.*?)</a>', chunk, re.S)
        results.append((clean(link[2]), url, clean(snippet[1]) if snippet else ""))
    return results


# ---------- editing tools ----------
# These return (path, old_text, new_text). dumbo.py shows the diff, asks, then calls save().

def squeeze(text):
    """Collapse whitespace runs to one space, and map each new index back to the old one."""
    out, index = [], []
    for position, char in enumerate(text):
        if char.isspace():
            if out and out[-1] == " ":
                continue
            out.append(" ")
        else:
            out.append(char)
        index.append(position)
    return "".join(out), index


def loose_span(before, old):
    """Find old in before ignoring whitespace width. Returns (start, end) or None."""
    squeezed_before, index = squeeze(before)
    squeezed_old, _ = squeeze(old)
    squeezed_old = squeezed_old.strip()
    if not squeezed_old:
        return None
    start = squeezed_before.find(squeezed_old)
    if start == -1 or squeezed_before.find(squeezed_old, start + 1) != -1:
        return None
    return index[start], index[start + len(squeezed_old) - 1] + 1


def edit_file(path, old_text, new_text, replace_all=False):
    full = resolve(path)
    current = read_text(full)
    # Match on \n so the model never has to think about Windows line endings.
    before = current.replace("\r\n", "\n")
    old, new = old_text.replace("\r\n", "\n"), new_text.replace("\r\n", "\n")
    if not old:
        raise ToolError("old_text is empty. Use write_file to create a file.")
    count = before.count(old)
    if count == 0:
        span = loose_span(before, old)
        if span is None:
            raise ToolError("old_text was not found. Read the file again and copy the text "
                            "exactly, without line numbers.")
        after = before[:span[0]] + new + before[span[1]:]
        if after == before:
            raise ToolError("old_text and new_text are the same")
        return full, before, after
    if count > 1 and not replace_all:
        raise ToolError(f"old_text appears {count} times. Include more surrounding lines, "
                        "or set replace_all.")
    after = before.replace(old, new)
    if after == before:
        raise ToolError("old_text and new_text are the same")
    return full, before, after


def write_file(path, content):
    full = resolve(path)
    if full.is_dir():
        raise ToolError(f"{path} is a folder")
    before = read_text(full).replace("\r\n", "\n") if full.exists() else ""
    return full, before, content.replace("\r\n", "\n")


def save(path, text):
    """Write the file, keeping the line endings it already had."""
    if path.exists() and b"\r\n" in path.read_bytes():
        text = text.replace("\n", "\r\n")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


def diff_lines(before, after):
    return list(difflib.unified_diff(before.splitlines(), after.splitlines(), lineterm="", n=3))[2:]


# ---------- memory ----------
# Notes the agent keeps between sessions, stored under .dumbo/ in the project.
# .dumbo/index.md is the entry point: one line per note, a link and a short description.
# Only the lines that link to notes are managed here. Anything else in it belongs to the user.

MEMORY_DIR = ".dumbo"
MEMORY_INDEX = "index.md"
MEMORY_SKIP = {MEMORY_INDEX, "session.md", "config.json"}  # not notes: index, transcript, settings
MEMORY_HEADER = """# Memory

Notes kept between sessions for this project. Read one with memory_read, then follow
what it points to. One line per note: a link and a short description."""
MEMORY_ENTRY = re.compile(r"\s*[-*]\s+\[(?P<label>.*?)\]\((?P<target>[^)]*)\)\s*[-\u2013\u2014:]?\s*(?P<note>.*)$")
MEMORY_NOTE_CHARS = 200  # how much of a description is kept
MEMORY_PROMPT_NOTES = 100  # how many notes the system prompt lists
memory_lock = threading.RLock()  # subagents write notes from their own threads


def memory_path(path=""):
    """Resolve a path inside .dumbo/, refusing anything that escapes it or holds secrets."""
    base = (ROOT / MEMORY_DIR).resolve()
    full = (base / path).resolve()
    if not full.is_relative_to(base):
        raise ToolError(f"{path} is outside the memory folder")
    if is_secret(full):
        raise ToolError(f"{path} holds secrets and is off limits")
    return full


def memory_name(full):
    """The one spelling of a note's path that the index uses."""
    return full.relative_to(memory_path()).as_posix()


def one_line(text):
    return " ".join(text.split())[:MEMORY_NOTE_CHARS].rstrip()


def memory_summary(text):
    """A one-line description of a note: its first heading, or its first line of prose."""
    for line in text.splitlines():
        if re.search(r"\w", line):  # skip rules and front matter markers
            return one_line(line.strip().lstrip("#"))
    return ""


def memory_files():
    """Every note in .dumbo, skipping the index, the saved transcript, hidden files and secrets."""
    base = memory_path()
    names = []
    for file in base.rglob("*"):
        path = file.relative_to(base)
        if (path.as_posix() not in MEMORY_SKIP and not any(p.startswith(".") for p in path.parts)
                and not is_secret(file) and not file.is_symlink() and file.is_file()):
            names.append(path.as_posix())
    return sorted(names)


def read_index():
    """The lines of the index, or none if there is no index yet."""
    index = memory_path(MEMORY_INDEX)
    return read_text(index).removeprefix("\ufeff").splitlines() if index.is_file() else []


def write_index(lines):
    """Replace the index in one step, so another session never reads half of it."""
    index, temporary = memory_path(MEMORY_INDEX), memory_path(f".index-{uuid.uuid4().hex}.tmp")
    newline = "\r\n" if index.is_file() and b"\r\n" in index.read_bytes() else "\n"
    index.parent.mkdir(parents=True, exist_ok=True)
    temporary.write_bytes((newline.join(lines) + newline).encode("utf-8"))
    try:
        for attempt in range(5):
            try:
                os.replace(temporary, index)
                return
            except PermissionError:  # Windows refuses while another program has it open
                if attempt == 4:
                    raise
                time.sleep(0.05)
    finally:
        temporary.unlink(missing_ok=True)


def index_entry(line):
    """The (name, description) an index line gives a note, or None if it is not about one."""
    match = MEMORY_ENTRY.match(line)
    if not match:
        return None
    try:
        full = memory_path(unquote(match["target"].strip().split("#")[0]))
        if "://" in match["target"] or full.is_dir():
            return None
    except (ToolError, OSError, ValueError):  # a link to somewhere else is the user's business
        return None
    name, label = memory_name(full), match["label"].strip()
    return name, match["note"].strip() or (label if label != name else "")


def index_line(name, note):
    return f"- [{name}]({quote(name)})" + (f" \u2014 {note}" if note else "")


def refresh_index(changes=None):
    """Bring the index in line with the notes on disk and return it as {name: description}.

    Entries for missing notes go, unlisted notes are added, and every other line stays as it
    is. changes maps names to new descriptions.
    """
    changes = changes or {}
    with memory_lock:
        before, notes = read_index(), memory_files()
        entries, lines, end = {}, [], None  # end is where new entries go, after the last one
        for line in before or [*MEMORY_HEADER.splitlines(), ""]:
            entry = index_entry(line)
            if entry:
                name, note = entry
                if name not in notes or name in entries:
                    continue
                if name in changes:
                    note = changes[name]
                    line = index_line(name, note)
                entries[name] = note
                end = len(lines) + 1
            lines.append(line)
        added = []
        for name in notes:
            if name not in entries:
                try:
                    note = changes[name] if name in changes else memory_summary(memory_read(name))
                except (ToolError, OSError):  # not text, or gone again
                    note = ""
                entries[name] = note
                added.append(index_line(name, note))
        if added and end is None:
            if lines and lines[-1].strip():
                lines.append("")
            end = len(lines)
        if added:
            lines[end:end] = added
        if lines != before and (entries or before):
            write_index(lines)
        return entries


def memory_index_text():
    """The index, for the system prompt: which notes exist and what each one is about."""
    try:
        entries = refresh_index()
    except (ToolError, OSError) as e:  # a damaged index must not stop the conversation
        return f"(the memory index could not be read: {e})"
    if not entries:
        return "No memory notes yet."
    lines = [f"- {name} \u2014 {one_line(note)}" if note else f"- {name}"
             for name, note in entries.items()]
    if len(lines) > MEMORY_PROMPT_NOTES:
        lines[MEMORY_PROMPT_NOTES:] = [f"- ... {len(lines) - MEMORY_PROMPT_NOTES} more, "
                                       "see memory_list"]
    return "\n".join(lines)


def memory_list(path=""):
    start = memory_path(path)
    if start != memory_path() and not start.is_dir():
        raise ToolError(f"Not a folder: {path}")
    found = [f"{name} \u2014 {note}" if note else name for name, note in refresh_index().items()
             if memory_path(name).is_relative_to(start)]
    if len(found) > MAX_RESULTS:
        found[MAX_RESULTS:] = [f"... stopped at {MAX_RESULTS} notes, narrow it with path"]
    return "\n".join(found) or "No memories yet"


def memory_read(path):
    full = memory_path(path)
    if not full.is_file():
        raise ToolError(f"Memory not found: {path}")
    return read_text(full)


def memory_write(path, content, description=""):
    full = memory_path(path)
    if full == memory_path() or full.is_dir():
        raise ToolError(f"{path or 'An empty path'} is a folder")
    if full == memory_path("session.md"):
        raise ToolError("session.md is rewritten with the conversation after every turn, so this "
                        "would be lost. Use another file such as notes.md, or the compact tool.")
    if full == memory_path(MEMORY_INDEX):
        raise ToolError("index.md is the memory index and is kept up to date for you. "
                        "Write a note instead, such as notes.md.")
    if any(part.startswith(".") for part in full.relative_to(memory_path()).parts):
        raise ToolError("Names that start with a dot are hidden from the index. Pick another.")
    with memory_lock:
        listed = refresh_index()  # first, so a damaged index is reported before anything is saved
        old = listed.get(memory_name(full), "")
        if old and full.is_file():
            try:
                if old == memory_summary(read_text(full)):
                    old = ""  # it came from the old text, so take it from the new text instead
            except ToolError:
                pass
        save(full, content.replace("\r\n", "\n"))
        name = memory_name(memory_path(path))  # again, now that the file's real case is known
        refresh_index({name: one_line(description or "") or old or memory_summary(content)})
    return f"Saved memory {name}"


def memory_delete(path):
    full = memory_path(path)
    if full in (memory_path(MEMORY_INDEX), memory_path("session.md")):
        raise ToolError(f"{full.name} is managed by Dumbo and cannot be deleted. "
                        "Delete a note instead.")
    if not full.is_file():
        raise ToolError(f"Memory not found: {path}")
    with memory_lock:
        full.unlink()
        refresh_index()
    return f"Deleted memory {memory_name(full)}"


# ---------- running commands ----------

MAX_COMMAND_SECONDS = 600
CHECK_SECONDS = 15  # how often to report that a command is still running
SECRET_CMD = re.compile(r"\b(cat|type|more|less|head|tail|grep|findstr|copy|cp)\b.*\.env\b", re.I)


def child_env():
    """The environment for programs Dumbo starts.

    The Linux build points LD_LIBRARY_PATH at its own bundled libraries, which can break the
    system's programs, so put back what it was before.
    """
    env = dict(os.environ)
    if getattr(sys, "frozen", False) and os.name != "nt":
        env.pop("LD_LIBRARY_PATH", None)
        if "LD_LIBRARY_PATH_ORIG" in env:
            env["LD_LIBRARY_PATH"] = env.pop("LD_LIBRARY_PATH_ORIG")
    return env


def kill_tree(process):
    """Stop a command and everything it started. Killing only the shell leaves the rest running."""
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"],
                       stdin=subprocess.DEVNULL, capture_output=True)
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    process.kill()


def last_line(path):
    """The newest line of output so far, to show what a slow command is doing."""
    with open(path, "rb") as file:
        file.seek(max(file.seek(0, os.SEEK_END) - 4000, 0))
        lines = file.read().decode("utf-8", "replace").split("\n")
    # Progress bars redraw one line with \r, so keep only what is after the last one.
    lines = [line.strip().rpartition("\r")[2].strip() for line in lines]
    return next((line for line in reversed(lines) if line), "")


def run_command(command, timeout=120, on_wait=None):
    """Run a shell command in the project folder and return its output.

    While it runs, on_wait(seconds, timeout, last line) is called every CHECK_SECONDS.
    """
    if SECRET_CMD.search(command):
        raise ToolError("that command looks like it reads secrets")
    timeout = min(max(int(timeout), 1), MAX_COMMAND_SECONDS)
    # Output goes to a file, not a pipe: a pipe stays open, and keeps us waiting, for as long as
    # any background program the command started is alive. Such a program can also keep the file
    # open, so failing to delete it is fine.
    with tempfile.TemporaryDirectory(prefix="dumbo-", ignore_cleanup_errors=True) as folder:
        path = Path(folder) / "output.txt"
        try:
            with open(path, "wb") as output:
                process = subprocess.Popen(command, shell=True, cwd=ROOT, stdin=subprocess.DEVNULL,
                                           stdout=output, stderr=subprocess.STDOUT, env=child_env(),
                                           start_new_session=os.name != "nt")
        except OSError as e:
            raise ToolError(f"Could not run the command: {e}")
        started, next_check = time.monotonic(), CHECK_SECONDS
        try:
            while True:
                try:
                    process.wait(0.25)  # short waits, so Ctrl+C works on Windows
                    result = f"exit code {process.returncode}"
                    break
                except subprocess.TimeoutExpired:
                    elapsed = time.monotonic() - started
                if elapsed >= timeout:
                    kill_tree(process)
                    result = f"Stopped: the command did not finish in {timeout}s. Output so far:"
                    break
                if elapsed >= next_check:
                    next_check += CHECK_SECONDS
                    if on_wait:
                        on_wait(int(elapsed), timeout, last_line(path))
        except BaseException:  # Ctrl+C included: never leave the command running unseen
            kill_tree(process)
            raise
        with open(path, "rb") as output:
            out = output.read(80000).decode("utf-8", "replace").strip()
    if len(out) > 20000:
        out = out[:20000] + "\n... output cut"
    return f"{result}\n{out}" if out else result


# ---------- decision models ----------
# Sarvam Prism and Clef answer typed questions (yes/no, pick-one, score) about an
# input and return calibrated probabilities instead of generated text, on
# POST /v2/systemone. Output tokens are always 0.
# Docs: https://docs.sarvam.ai/api/token-factory/decisions-api

API_BASE = os.environ.get("SARVAM_BASE_URL", "https://api.sarvam.ai/v2")
API_KEY = ""  # set by dumbo.py once the key is loaded
DECISION_MODELS = ("sarvam-prism", "clef")


def decide(state, questions, model="sarvam-prism"):
    """Ask a decision model about the state; questions is a JSON object."""
    if model not in DECISION_MODELS:
        raise ToolError(f"model must be one of {', '.join(DECISION_MODELS)}")
    if isinstance(questions, str):
        try:
            questions = json.loads(questions or "{}")
        except ValueError as e:
            raise ToolError(f"questions is not valid JSON: {e}")
    if not isinstance(questions, dict) or not questions:
        raise ToolError("questions must be a non-empty JSON object")
    for name, question in questions.items():
        if not isinstance(question, dict) or question.get("type") not in ("noul", "choice", "score"):
            raise ToolError(f"question '{name}' needs a type of noul, choice or score")
    body = json.dumps({"model": model, "state": state, "questions": questions}).encode()
    status, reply = http(Request(f"{API_BASE}/systemone", data=body, headers={
        "Content-Type": "application/json", "api-subscription-key": API_KEY}), timeout=70)
    if status != 200:
        raise ToolError(f"HTTP {status}: {reply[:300]}")
    data = json.loads(reply)
    usage = data.get("usage") or {}
    parts = [f"model {model} ({usage.get('input_tokens', '?')} input tokens, 0 output)"]
    for name, answer in (data.get("answers") or {}).items():
        kind = answer.get("type")
        if kind == "noul":
            parts.append(f"{name}: yes {float(answer.get('noul', 0)):.3f}")
        elif kind == "choice":
            parts.append(f"{name}: {answer.get('choice')} "
                         f"(confidence {float(answer.get('confidence', 0)):.3f}, "
                         f"probabilities {json.dumps(answer.get('probabilities', {}))})")
        elif kind == "score":
            parts.append(f"{name}: score {answer.get('score')} "
                         f"(confidence {float(answer.get('confidence', 0)):.3f}, "
                         f"legend {json.dumps(answer.get('legend', {}))})")
    return "\n".join(parts)


# ---------- schemas sent to the model ----------

def _schema(tool_name, about, required, **properties):
    """Build the JSON schema the model sees for one tool."""
    return tool_name, {"type": "function", "function": {
        "name": tool_name, "description": about,
        "parameters": {"type": "object", "properties": properties, "required": required}}}


def tool(function, about, required, **properties):
    """Pair a tool function with its schema, named after the function."""
    return function, _schema(function.__name__, about, required, **properties)[1]


def text(description):
    return {"type": "string", "description": description}


def number(description):
    return {"type": "integer", "description": description}


READ_TOOLS = [
    tool(list_files, "List project files, recursively.", [],
         path=text("Folder, default is the project root"), glob=text("Filter such as *.py")),
    tool(read_file, "Read a text file. Lines come back as: number, tab, content.", ["path"],
         path=text("File path relative to the project root"),
         offset=number("First line to read, default 1"), limit=number("How many lines to read")),
    tool(search_code, "Search file contents with a case-insensitive regex.", ["pattern"],
         pattern=text("Regular expression"), path=text("File or folder to search"),
         glob=text("Filter such as *.py")),
    tool(web_search, "Search the internet. Returns titles, URLs and excerpts.",
         ["query"], query=text("What to search for"), max_results=number("Default 6")),
    tool(memory_list, "List the notes saved in the project's .dumbo memory folder.", [],
         path=text("Folder inside .dumbo, default is the root")),
    tool(memory_read, "Read a note from the .dumbo memory folder.", ["path"],
         path=text("File path inside .dumbo")),
    tool(decide, "Ask a decision model (Sarvam Prism or Clef) typed questions about a text and "
         "get calibrated probabilities back: yes/no, pick-one, or score. For routing, triage "
         "or judging. It does not generate text.",
         ["state", "questions"],
         state=text("The input to decide on"),
         questions=text('JSON object of question id -> {type: "noul"|"choice"|"score", '
                        'instructions: "...", criteria: {...} or [...]}'),
         model=text("sarvam-prism (default, 32K) or clef (64K, also reads images)")),
]

MEMORY_TOOLS = [
    tool(memory_write, "Save a note in the .dumbo memory folder, to remember it next session. "
         "The note is added to the memory index with a short description.",
         ["path", "content"],
         path=text("File path inside .dumbo, such as notes.md"),
         content=text("Full text of the note"),
         description=text("One short line saying what the note is about, for the index")),
    tool(memory_delete, "Delete a note from the .dumbo memory folder and its index.", ["path"],
         path=text("File path inside .dumbo")),
]

EDIT_TOOLS = [
    tool(edit_file, "Replace an exact piece of text in an existing file. Read the file first.",
         ["path", "old_text", "new_text"],
         path=text("File path relative to the project root"),
         old_text=text("Exact text to replace, including indentation. Must be unique in the file."),
         new_text=text("Replacement text"),
         replace_all={"type": "boolean", "description": "Replace every occurrence"}),
    tool(write_file, "Create a new file, or completely overwrite one. Prefer edit_file for changes.",
         ["path", "content"],
         path=text("File path relative to the project root"), content=text("Full file content")),
    tool(run_command, "Run a shell command in the project folder and return its output.",
         ["command"], command=text("The command line to run"),
         timeout=number("Seconds before it is stopped, default 120, at most 600")),
]

EDIT_NAMES = {function.__name__ for function, _ in EDIT_TOOLS}
FUNCTIONS = {function.__name__: function
             for function, _ in READ_TOOLS + EDIT_TOOLS + MEMORY_TOOLS}


# Only subagents see these; swarm.py runs them, so they are not in FUNCTIONS.
SUBAGENT_TOOLS = [
    _schema("channel_post", "Post a message to the shared channel every agent can read.",
            ["text"], text=text("What to tell the other agents")),
    _schema("channel_read", "Read the shared channel.", [],
            since=number("Only show messages from this number on, default 0")),
    _schema("lock_file", "Claim a file so no other agent writes it while you work on it.",
            ["path"], path=text("File path relative to the project root"),
            timeout=number("Seconds to wait for the lock, default 60")),
    _schema("unlock_file", "Release a file you locked.", ["path"],
            path=text("File path relative to the project root")),
]


COMPACT_SCHEMA = _schema(
    "compact", "Replace the conversation history with a summary of itself, freeing up "
               "context. Use when the session is long and earlier details are no longer "
               "needed verbatim.", [])[1]


SWARM_SCHEMAS = [
    _schema("swarm_start", "Start background subagents on independent tasks. They work in "
            "parallel, lock the files they write, and share a channel. You keep talking "
            "while they run.", ["tasks"],
            tasks={"type": "array", "items": {"type": "string"},
                   "description": "One task per subagent, independent and non-overlapping"},
            model=text("Model for the subagents, default the cheap one")),
    _schema("swarm_status", "Show what the subagents are doing and which files are locked.", []),
    _schema("swarm_logs", "Read a subagent's log. Leave name empty for the status of all.", [],
            name=text("Subagent name"), lines=number("How many log lines, default 40")),
    _schema("swarm_send", "Send a message to a running subagent.", ["name", "text"],
            name=text("Subagent name"), text=text("What to tell it")),
    _schema("swarm_stop", "Stop one subagent, or all of them when name is empty.", [],
            name=text("Subagent name, or empty for all")),
]


def schemas(can_edit):
    """The tool schemas for the model: everything, minus what the mode forbids."""
    tools_list = READ_TOOLS + (EDIT_TOOLS if can_edit else []) + MEMORY_TOOLS
    swarm = [entry for entry in SWARM_SCHEMAS
             if can_edit or entry[0] != "swarm_start"]  # subagents change files
    return [schema for _, schema in tools_list + [("compact", COMPACT_SCHEMA)] + swarm]
