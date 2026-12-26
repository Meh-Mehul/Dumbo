"""Tests for the pure helpers in tools.py and dumbo.py."""

from concurrent.futures import ThreadPoolExecutor

import pytest

import dumbo
import tools


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setattr(tools, "ROOT", tmp_path.resolve())
    return tmp_path.resolve()


# ---------- split_blocks ----------

def test_split_blocks_splits_on_blank_line_before_new_block():
    done, tail = dumbo.split_blocks("one\n\ntwo\n")
    assert done == "one\n\n"
    assert tail == "two\n"


def test_split_blocks_keeps_open_fence_together():
    source = "text\n\n```python\nx = 1\n\ny = 2\n"
    done, tail = dumbo.split_blocks(source)
    assert done == "text\n\n"
    assert tail == "```python\nx = 1\n\ny = 2\n"


def test_split_blocks_closes_fence_and_splits_after():
    source = "```python\nx = 1\n```\n\nnext\n"
    done, tail = dumbo.split_blocks(source)
    assert done == "```python\nx = 1\n```\n\n"
    assert tail == "next\n"


def test_split_blocks_handles_tilde_fence():
    source = "~~~\ncode\n\nmore\n~~~\n\nafter\n"
    done, tail = dumbo.split_blocks(source)
    assert done == "~~~\ncode\n\nmore\n~~~\n\n"
    assert tail == "after\n"


def test_split_blocks_unclosed_fence_stays_in_tail():
    source = "intro\n\n```\nstill going\n\nand going\n"
    done, tail = dumbo.split_blocks(source)
    assert done == "intro\n\n"
    assert tail == "```\nstill going\n\nand going\n"


def test_split_blocks_indented_line_does_not_split():
    done, tail = dumbo.split_blocks("one\n\n    indented\n")
    assert done == ""
    assert tail == "one\n\n    indented\n"


# ---------- loose_span ----------

def test_loose_span_ignores_whitespace_width():
    before = "def f():\n    return  1\n"
    span = tools.loose_span(before, "def f():\n  return 1")
    assert span == (0, len(before) - 1)


def test_loose_span_none_when_ambiguous():
    before = "x = 1\nx = 1\n"
    assert tools.loose_span(before, "x = 1") is None


def test_loose_span_none_when_missing():
    assert tools.loose_span("abc\n", "zzz") is None


def test_loose_span_none_for_blank_old():
    assert tools.loose_span("abc\n", "   \n") is None


# ---------- edit_file ----------

def test_edit_file_replaces_unique_text(project):
    (project / "a.txt").write_text("hello world\n", encoding="utf-8")
    path, before, after = tools.edit_file("a.txt", "world", "there")
    assert path == project / "a.txt"
    assert before == "hello world\n"
    assert after == "hello there\n"


def test_edit_file_normalises_crlf(project):
    (project / "a.txt").write_bytes(b"one\r\ntwo\r\n")
    _, before, after = tools.edit_file("a.txt", "one\ntwo", "one\nthree")
    assert "\r" not in before and "\r" not in after
    assert after == "one\nthree\n"


def test_edit_file_replace_all(project):
    (project / "a.txt").write_text("x\nx\n", encoding="utf-8")
    _, _, after = tools.edit_file("a.txt", "x", "y", replace_all=True)
    assert after == "y\ny\n"


def test_edit_file_ambiguous_without_replace_all(project):
    (project / "a.txt").write_text("x\nx\n", encoding="utf-8")
    with pytest.raises(tools.ToolError, match="appears 2 times"):
        tools.edit_file("a.txt", "x", "y")


def test_edit_file_not_found(project):
    (project / "a.txt").write_text("hello\n", encoding="utf-8")
    with pytest.raises(tools.ToolError, match="not found"):
        tools.edit_file("a.txt", "nope", "y")


def test_edit_file_no_op_rejected(project):
    (project / "a.txt").write_text("hello\n", encoding="utf-8")
    with pytest.raises(tools.ToolError, match="same"):
        tools.edit_file("a.txt", "hello", "hello")


# ---------- parse_results ----------

def test_parse_results_reads_title_url_snippet():
    page = (
        '<a class="result__a" href="https://example.com/x">Example</a>'
        '<a class="result__snippet">A snippet</a>'
    )
    assert tools.parse_results(page) == [("Example", "https://example.com/x", "A snippet")]


def test_parse_results_unwraps_uddg():
    page = (
        '<a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com%2Fy">T</a>'
        '<a class="result__snippet">S</a>'
    )
    assert tools.parse_results(page)[0][1] == "https://example.com/y"


def test_parse_results_skips_adverts():
    page = (
        '<a class="result__a" href="https://duckduckgo.com/y.js?ad=1">Ad</a>'
        '<a class="result__snippet">Buy</a>'
        '<a class="result__a" href="https://example.com/real">Real</a>'
        '<a class="result__snippet">Fine</a>'
    )
    assert [r[1] for r in tools.parse_results(page)] == ["https://example.com/real"]


def test_parse_results_unescapes_html():
    page = (
        '<a class="result__a" href="https://example.com/?a=1&amp;b=2">A &amp; B</a>'
        '<a class="result__snippet">x &lt; y</a>'
    )
    title, url, snippet = tools.parse_results(page)[0]
    assert title == "A & B"
    assert url == "https://example.com/?a=1&b=2"
    assert snippet == "x < y"


# ---------- resolve ----------

def test_resolve_refuses_traversal(project):
    with pytest.raises(tools.ToolError, match="outside the project"):
        tools.resolve("../secrets.txt")


def test_resolve_refuses_env(project):
    with pytest.raises(tools.ToolError, match="secrets"):
        tools.resolve(".env")


def test_resolve_allows_env_example(project):
    assert tools.resolve(".env.example") == project / ".env.example"


def test_resolve_allows_normal_file(project):
    assert tools.resolve("src/app.py") == project / "src" / "app.py"


# ---------- run_command ----------

def test_run_command_refuses_env_read(project):
    with pytest.raises(tools.ToolError, match="secrets"):
        tools.run_command("cat .env")


def test_commands_do_not_inherit_the_builds_libraries(monkeypatch):
    monkeypatch.setattr(tools.os, "environ", {"LD_LIBRARY_PATH": "/tmp/_MEI1",
                                              "LD_LIBRARY_PATH_ORIG": "/opt/lib"})
    assert tools.child_env()["LD_LIBRARY_PATH"] == "/tmp/_MEI1"  # not a build, so left alone
    if tools.os.name != "nt":
        monkeypatch.setattr(tools.sys, "frozen", True, raising=False)
        assert tools.child_env() == {"LD_LIBRARY_PATH": "/opt/lib"}
        del tools.os.environ["LD_LIBRARY_PATH_ORIG"]
        assert tools.child_env() == {}


def test_run_command_runs_normal_command(project):
    assert "exit code 0" in tools.run_command("echo hi")


# ---------- memory filesystem ----------


def test_memory_write_adds_an_index_entry(project):
    tools.memory_write("notes.md", "# Notes\n\ndecisions")
    index = (project / ".dumbo" / "index.md").read_text(encoding="utf-8")
    assert "- [notes.md](notes.md) \u2014 Notes" in index


def test_memory_write_keeps_a_given_description(project):
    tools.memory_write("notes.md", "# Notes\n\nx", "what the note is about")
    assert "short line" not in tools.memory_list()
    assert "what the note is about" in tools.memory_list()


def test_memory_delete_removes_the_index_entry(project):
    tools.memory_write("a.md", "# A\n\nx")
    tools.memory_write("b.md", "# B\n\nx")
    tools.memory_delete("a.md")
    listed = tools.memory_list()
    assert "a.md" not in listed and "b.md" in listed


def test_memory_index_follows_notes_written_by_hand(project):
    folder = project / ".dumbo"
    folder.mkdir(exist_ok=True)
    (folder / "hand.md").write_text("# Hand\n\nx", encoding="utf-8")
    assert "hand.md" in tools.memory_list()


def test_memory_index_skips_the_session_file(project):
    folder = project / ".dumbo"
    folder.mkdir(exist_ok=True)
    (folder / "session.md").write_text("transcript", encoding="utf-8")
    assert "session.md" not in tools.memory_list()


def test_memory_write_refuses_the_index(project):
    with pytest.raises(tools.ToolError, match="index.md"):
        tools.memory_write("index.md", "x")


def test_memory_path_refuses_escaping_the_folder(project):
    with pytest.raises(tools.ToolError, match="outside"):
        tools.memory_read("../dumbo.py")


def test_memory_index_text_includes_descriptions(project):
    tools.memory_write("notes.md", "# Notes\n\nx", "the short line")
    assert "- notes.md \u2014 the short line" in tools.memory_index_text()


def index_with(project, text):
    folder = project / ".dumbo"
    folder.mkdir(exist_ok=True)
    (folder / "index.md").write_bytes(text.encode("utf-8"))
    return folder / "index.md"


def test_memory_index_keeps_what_the_user_wrote(project):
    index = index_with(project, "# My map\n\nUse tabs.\n\n- [Plan](a.md): the plan\n"
                                "- [Readme](../README.md)\n- [Docs](https://example.com)\n\nBye.\n")
    (project / ".dumbo" / "a.md").write_text("# A", encoding="utf-8")
    before = index.read_text(encoding="utf-8")
    assert tools.refresh_index() == {"a.md": "the plan"}
    assert index.read_text(encoding="utf-8") == before
    tools.memory_write("b.md", "# B")
    assert index.read_text(encoding="utf-8") == before.replace(
        "the plan\n", "the plan\n- [b.md](b.md) \u2014 B\n")


def test_memory_index_that_is_not_utf8_is_reported_and_left_alone(project):
    index = index_with(project, "")
    index.write_bytes(b"- [a.md](a.md) caf\xe9\n")
    assert "could not be read" in tools.memory_index_text()
    with pytest.raises(tools.ToolError, match="UTF-8"):
        tools.memory_write("a.md", "x")
    assert index.read_bytes() == b"- [a.md](a.md) caf\xe9\n"
    assert not (project / ".dumbo" / "a.md").exists()


def test_memory_paths_have_one_spelling(project):
    for path in ("a.md", "./a.md", "sub/../a.md"):
        tools.memory_write(path, "x", path)
    assert tools.refresh_index() == {"a.md": "sub/../a.md"}


def test_memory_descriptions_survive(project):
    tools.memory_write("a (old).md", "# Title", "one\ntwo")
    assert tools.refresh_index() == {"a (old).md": "one two"}
    tools.memory_write("a (old).md", "# Other title")  # a given description stays
    assert tools.refresh_index() == {"a (old).md": "one two"}
    tools.memory_write("b.md", "# Title")
    tools.memory_write("b.md", "# Other title")  # one taken from the text follows the text
    assert tools.refresh_index()["b.md"] == "Other title"


def test_memory_never_shows_secrets(project):
    folder = project / ".dumbo"
    folder.mkdir()
    for name in (".env", "id_rsa"):
        (folder / name).write_text("HUSH", encoding="utf-8")
        with pytest.raises(tools.ToolError, match="secrets"):
            tools.memory_read(name)
    assert tools.memory_index_text() == "No memory notes yet."


def test_memory_refuses_bad_targets(project):
    for path in ("", ".", ".hidden.md", "session.md"):
        with pytest.raises(tools.ToolError):
            tools.memory_write(path, "x")
    for path in ("session.md", "index.md"):
        with pytest.raises(tools.ToolError, match="managed by Dumbo"):
            tools.memory_delete(path)
    assert not (project / ".dumbo").exists()


def test_memory_writes_at_the_same_time_all_land(project):
    with ThreadPoolExecutor(20) as pool:
        list(pool.map(lambda n: tools.memory_write(f"{n}.md", "# x", f"note {n}"), range(20)))
    assert tools.refresh_index() == {f"{n}.md": f"note {n}" for n in range(20)}
    assert not list((project / ".dumbo").glob("*.tmp"))


def test_memory_list_can_be_narrowed_to_a_folder(project):
    tools.memory_write("a.md", "x")
    tools.memory_write("sub/b.md", "y")
    assert tools.memory_list("sub") == "sub/b.md \u2014 y"
    assert "index.md" not in tools.memory_list(".")
