# Dumbo

A small terminal coding agent that runs on Sarvam AI's Token Factory.

## Setup

1. `pip install -r requirements.txt`
2. Put your key in `.env`: `SARVAM_API_KEY=your_key`

## Run

    python dumbo.py                 # work in the current folder
    python dumbo.py C:\path\to\app  # work in another folder
    python dumbo.py -p "explain tools.py"  # one-shot, no interactive loop
    python dumbo.py --no-split      # don't open the second pane

On Windows `dumbo.bat` does the same; add this folder to your PATH to type `dumbo` anywhere. On
Linux use `dumbo.sh`:

    python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
    chmod +x dumbo.sh
    ln -s "$PWD/dumbo.sh" ~/.local/bin/dumbo

## Build a binary

    python build.py      # python3 on Linux

`build.py` sees which system it is on and builds for that one: `dist\dumbo.exe` on Windows,
`dist/dumbo` on Linux, both for 64-bit x86. It cannot build for the other system, so run it once
on each (WSL counts as Linux). It uses a temporary environment, and only replaces the old program
once the new one has started successfully.

On Linux, install [uv](https://docs.astral.sh/uv/) first if you can: `build.py` then uses a Python
that also works on older distributions. Without it you need `python3-venv` and `python3-dev`, and
the program only runs on systems at least as new as yours.

The program reads `.env` from **its own folder**, so copy `.env` next to it or set `SARVAM_API_KEY`
in the environment.

## Commands

| Command  | What it does |
| -------- | ------------ |
| `/model` | Pick a model from the list. `/model glm5.3-flash` or another Sarvam chat model ID also works |
| `/mode`  | Switch between `edit` (changes files, asks first) and `suggest` (only shows code) |
| `/swarm <task>` | Split the task between background subagents on the cheap model |
| `/swarm logs [name]` | Read a subagent's log, or the status of all of them |
| `/swarm send <name> <text>` | Send a message to a running subagent |
| `/swarm stop [name]` | Stop one subagent, or all of them |
| `/clear` | Forget the conversation |
| `/compact` | Summarise the conversation to free up context |
| `/better <prompt>` | Rewrite a prompt to be clearer, without running it |
| `/config` | Show the settings, or `/config <name> <value>` to change one |
| `/memory` | List the notes in the memory index, or `/memory <path>` to read a note |
| `/undo` | Restore the file from the last edit |
| `/split` | Open a shell in the other half of the window |
| `/vs` | Split left/right and open a shell in the new pane |
| `/hs` | Split top/bottom and open a shell in the new pane |
| `/help` | Show the command list |
| `/exit`  | Quit |

`deepseekv4-pro` and `kimi-k3.1-pro` only work once Sarvam enables them for your account.
The rest are serverless and work with any key.

Dumbo can list, read, search, edit and create files, run commands (it asks first), and search the
web. A command that takes a while reports every 15 seconds that it is still running, and Ctrl+C
stops it. Its file tools cannot leave the project folder or read `.env` files. `run_command` also
refuses obvious attempts to read `.env`, but that check is a heuristic, not a sandbox. It can also
call Sarvam Prism or Clef (`decide`) for fast yes/no / choice / score judgements, and compact the
conversation itself when the context fills up (`compact`). Tools live in `tools.py`.

Web search is free and needs no key. It asks Exa and Parallel, then DuckDuckGo and SearXNG
(searx.be), then Wikipedia, so your search queries are sent to those services.

## Memory

Notes live in `.dumbo/` next to the project, so they are shared by every
session in that folder. `.dumbo/index.md` is the entry point: one line per
note, a link and a short description.

The index is injected into the system prompt on every call, so the agent always
knows which notes exist and what each one is about, without reading them.
`memory_write` adds the entry, `memory_delete` removes it, and any note
written by hand is picked up on the next refresh. The index itself and
`session.md` are never listed.

```
your-project/
  .dumbo/
    index.md      # the map: one line per note
    session.md    # the saved transcript, rewritten every turn
    notes.md      # a note you or the agent wrote
    sub/deep.md   # notes can live in subfolders
```

You can edit `index.md` yourself. Dumbo only adds, updates and removes the lines that link to
notes, and leaves the rest alone. Hidden files, `.env` files and keys in `.dumbo/` are never
listed or read.

`/memory` lists the notes; `/memory <path>` prints one. The next interactive start in the same
folder picks up the conversation from `session.md`. `-p` runs do not read or change it.

## Settings

`/config` shows the settings and `/config <name> <value>` changes one. They are saved in
`.dumbo/config.json`, so every session in that folder starts with them.

| Setting | Default | What it does |
|---|---|---|
| `steps` | 50 | Model calls per message before it pauses and asks you to say `continue` |
| `max_tokens` | 32768 | Most tokens in one reply, thinking included |
| `reasoning_effort` | low | `low`, `high` or `max` |
| `max_context_tokens` | 100000 | Trim old tool results past this many tokens |
| `compact_tokens` | 500000 | Summarise the conversation past this many tokens |
| `max_tool_chars` | 60000 | Longest tool result kept in the history |

`config.json` is not a memory note, so it never shows up in the index.

## Split pane

On launch Dumbo asks the terminal to split the window in half and opens a shell in the new pane,
in the project folder, so you can work while the agent thinks. It works in Windows Terminal
(`wt.exe`) and inside `tmux`; other terminals cannot be split from a program, so Dumbo just
carries on. `/split` opens a pane later, `--no-split` skips it at startup.

## Subagents

`/swarm <task>` asks the cheap model to split the task into independent parts, then starts one
background subagent per part. They run on `deepseekv4.1-flash-1214` while you keep talking to the
main model, which can start, message and stop them with the `swarm_*` tools.

Each subagent has a name, its own conversation and a log you only see on demand (`/swarm logs`).
They share a channel (`channel_post` / `channel_read`) and lock the files they write
(`lock_file` / `unlock_file`), so two agents never edit the same file at once. Subagents only start in `edit` mode. They cannot
run shell commands and nobody approves their edits, so they change files directly. Their code is
in `swarm.py`.

## UI improvement opportunities

A review of the terminal interface in `dumbo.py`, ordered by how much each change would help.
Nothing here is implemented yet; the notes name the function to change so each item can be
picked up on its own.

### High value

**1. The prompt does not say which model is running.** `Agent.loop` draws
`HTML(f"<ansicyan><b>{self.mode} ❯</b></ansicyan> ")`, so the model is only visible in the
startup banner and in the `context` line after a reply. After `/model glm5.3` there is no
lasting sign of the switch. Show it in the prompt, e.g. `edit · glm5.3 ❯`, or move it to a
`bottom_toolbar` so the prompt stays short.

**2. No persistent input history.** `Agent.session` builds
`PromptSession(multiline=True, key_bindings=build_key_bindings())` with the default
`InMemoryHistory`, so Up-arrow forgets everything when Dumbo exits. Pass a
`FileHistory(tools.ROOT / tools.MEMORY_DIR / "history")` and add
`auto_suggest=AutoSuggestFromHistory()`. Ctrl+R reverse search then works for free, and the
file belongs in `.dumbo/` next to `session.md` (add `.dumbo/` to `.gitignore` if it is not
meant to be committed).

**3. Subagent progress is invisible while you work.** `/swarm logs` is on demand only, and
`Agent.report_swarm` prints notices only between steps of a reply. While a subagent runs and
you are idle, the screen says nothing. A `bottom_toolbar` reading
`swarm: 2 working · 1 done · locks: tools.py` (from `Swarm.status`) would cover both this and
item 1 in one line, refreshed on each prompt.

**4. `console.clear()` at startup throws away scrollback.** `main` calls `console.clear()`
before the banner, so anything the user had on screen is gone, and the manual
`console.print("\n" * max(console.size.height - 5, 1), end="")` trick that pushes the cursor
to the bottom row breaks on terminals shorter than five rows and after a resize. Prefer
prompt_toolkit's own layout: a `bottom_toolbar` plus `erase_when_done`, or simply skip the
clear and let the banner scroll. At minimum add `--no-clear`.

**5. Argument parsing is ad hoc and there is no `--help` or `--version`.** `main` strips
`--no-split` from anywhere in `sys.argv` and only recognises `-p` as the first argument, so
`python dumbo.py --help` prints `Not a folder: --help`. Move to `argparse` with
`--help`, `--version`, `--model`, `--mode`, `--no-split`, `--no-clear`, `--no-color` and
`-p/--prompt`. This is also the cheapest way to expose the settings that are currently
constants at the top of the file (`REASONING_EFFORT`, `MAX_STEPS`).

**6. Approval prompts are free-text and hide their default.** `Agent.apply_edit` and
`Agent.confirm_command` both ask
`"<b>Apply?</b> [y]es, [n]o, [a]lways, or type what to change: "`. The user has to read a
sentence to learn that Enter means no, and the `always` state is invisible afterwards even
though it silently approves every later edit in the same turn. Bind `y`/`n`/`a` as single
keys (any other text still goes back as feedback), print the choices as a dim hint line
under the diff, and show `always` in the prompt or toolbar while it is on. Note that
`always_edit` and `always_run` are reset at the top of every `run_turn`, which is easy to
miss.

### Medium value

**7. Completion only knows slash commands.** `Agent.loop` uses
`WordCompleter(list(COMMANDS), sentence=True)`, which matches whole words anywhere in the
line. So `/swarm logs` completes as two unrelated words, and a message like
`explain tools.py` gets no path completion at all. A small custom `Completer` that offers
command names only at position 0 and `PathCompleter` afterwards would fix both. Also gate
`complete_while_typing` on the buffer starting with `/` so the menu does not pop up over
ordinary prose.

**8. `/help` is a bare loop, not a table.** `Agent.command` prints
`f"  [bold]{command:<12}[/] [dim]{note}[/]"` for each entry. `/model` already builds a
proper `rich.Table`; `/help` should too, grouped into Session, Files, Swarm and Window, with
the `/swarm` sub-commands indented under `/swarm`. Printing through markup also means a
command containing `[` would crash, which `show_plain` exists to avoid elsewhere.

**9. `/model` is a text prompt, not a picker.** `Agent.choose_model` prints a table and then
asks for a number with `self.session.prompt(...)`, with no completion and no way to cancel
other than Ctrl+C. prompt_toolkit ships `radiolist_dialog` / `checkboxlist_dialog`, which
give arrow-key selection with the current model pre-selected. Keep the numbered form for
`/model 3` so scripts still work.

**10. Errors are undecorated red text.** `Agent.loop`, `run_tool` and `swarm_command` all do
`console.print(Text(str(e), style="red"))`. In a screen full of output a bare red line is
easy to miss and gives no next step. `explain_error` already produces good hints; wrap them
in a consistent shape, e.g. `✗ <message>` followed by a dim `→ try /model or /clear` line.

**11. Long diffs flood the screen.** `show_diff` prints every line of the hunk, so a
200-line rewrite scrolls the conversation away. Cap it at roughly 60 lines and print
`… 140 more lines (not shown)`, and turn the `⋯` hunk separator into `⋯ 12 unchanged lines`
so the user knows what was skipped. The header line could also distinguish a new file from
an edit.

**12. Tool-call lines truncate the useful part.** `Agent.run_tool` prints
`● name  <all argument values joined>` with `no_wrap=True, overflow="ellipsis"`. For
`edit_file` that is the whole old and new text, so the path is cut off first. Print the
identifying argument only (path for file tools, query for `web_search`, command for
`run_command`) and add a short result summary such as `→ 42 lines` or `→ 3 matches`.

**13. `/swarm status` and `/swarm logs` are plain text.** `Swarm.status` returns
`name: status — task` lines and `Agent.swarm_command` prints them through `show_plain`, so
there is no colour, no alignment and no elapsed time. A `rich.Table` with name, status,
elapsed and a truncated task would read much better, and log lines could be dimmed by
timestamp. `/memory` with no argument has the same problem.

**14. `suggest` mode looks exactly like `edit` mode.** The prompt is the same cyan
`{self.mode} ❯` in both. Since the whole point of `suggest` is that edits are refused, give
it a different colour (yellow) so a user who forgot which mode they are in notices before
asking for a change.

**15. The 15-second command report scrolls instead of updating.** `report_command` prints a
new `still running…` line every time. A `rich.Live` line that updates in place keeps the
transcript clean, and the same `Live` can show the elapsed time of the command.

### Smaller polish

**16. `--no-color` and `NO_COLOR`.** Rich already honours the `NO_COLOR` environment
variable, but the banner, `console.clear()` and the `Live` spinner still emit escape codes,
and there is no flag to turn colour off for one run. Add `--no-color` and pass
`no_color=True` to `Console`.

**17. ASCII fallback.** The interface uses `●`, `⋯`, `❯` and `🐘`. `stream.reconfigure`
handles the encoding, but legacy Windows console fonts may not have the glyphs. A `--ascii`
flag (or a check on the console encoding) that swaps them for `*`, `...`, `>` and no emoji
is cheap insurance.

**18. `/undo` gives no sense of depth.** `Agent.undo_stack` is a plain list and `/undo`
pops one entry. Printing `Restored tools.py (3 more to undo)` or accepting `/undo 3` makes
the stack visible.

**19. `/clear` is destructive and silent.** It drops the conversation and deletes
`.dumbo/session.md` with no confirmation. Ask, or require `/clear yes`, and say what was
lost.

**20. Ctrl+C at the prompt does nothing visible.** `Agent.loop` catches `KeyboardInterrupt`
and `continue`s. On the first press, print the dim hint `Ctrl+D or /exit to quit` so the
key does not look broken.

**21. The footer after a reply is thin.** `run_turn` prints
`{model} · context {n} tokens`. Adding output tokens and wall-clock time
(`glm5.3 · 12.4k in / 1.2k out · 8s`) makes it obvious when a model is slow or expensive.

**22. The banner is not shown again after `/clear`.** `main` prints the four-line banner
once. Repeating the two dim hint lines after `/clear` would help a user who has scrolled
past them.
