# Rex agents onboarding

Rex agents launches native interactive Claude Code and Codex workers into a Rex session of their own, and closes the workers a driver owns. Reason handles discovery and messaging. Rex handles terminals.

## What it does, and what it leaves to Reason

- `rex-agents launch` opens a worker in an unfocused pane, with a chosen model and optional effort. Placement can use the driver's pane, a separate tab or session, another owned worker, or a named group.
- `rex-agents cleanup` closes the calling driver's workers, and the workers session once it is empty.
- A hook sends a driver-owned Claude worker's AskUserQuestion or Reason `ask_user` to its driver instead of the human. A driver-owned Claude worker's permission prompt goes to its driver, who answers it with `rex-agents answer`; without an answer in 60 s, and for other workers, it pops up a Reason notification to the human (Claude and Codex).

Find agents with `reason-network who` or MCP `list_team`. Message them with MCP `send_message`. Earlier versions also had `list`, `send`, `focus`, `navigation`, `doctor`, an older remote-host design, and Rex palette actions. Those are removed. Workers on another machine now use `launch --host`.

## Choose model and effort

Ask the driver to work with a model by name: sol, terra, astra, luna (Codex) or opus, fable, sonnet, haiku (Claude Code). The skill maps each name to its model ID. The model picks the harness: `claude-*` runs Claude Code, `gpt-*` runs Codex. The driver uses the model and effort you name. When you leave one open, the driver names the task's role (implement, validate, plan, advise, research, commit), takes the model and effort from the skill's role table, which may pick either harness, and tells you the pick. Every worker runs in a pane, even on the driver's own harness.

## Launch a worker

```sh
cat > /tmp/review-task.txt <<'TASK'
Read this project and identify three simplification opportunities.
Do not change files. Give file references and concrete reasons.
When done, send your result with MCP send_message to person/driver-session.
TASK

rex-agents launch --name reviewer --cwd /Users/juan/Code/rex-agents \
  --model claude-opus-5-5 --effort xhigh --task-file /tmp/review-task.txt
```

`--model` is required. An omitted `--effort` inherits native settings. Repeat `--env KEY=VALUE` to set variables in the worker; Codex workers also pass them to their tool shells. Keys match `[A-Za-z_][A-Za-z0-9_]*`; values hold no NUL or newline. `--permission-mode MODE` starts a Claude worker in that Claude Code permission mode, such as `bypassPermissions`; a Codex worker refuses it. Omitted, the worker takes its settings' mode and may stop on a permission prompt in its pane. `--disallowed-tools TOOL [TOOL ...]` removes those tools from a Claude worker, so their schemas leave every request; a Codex worker refuses it. Selectors change no global defaults or permissions. The directory must exist. The launcher creates no worktree. It passes the task once as one argument; nothing evaluates it as shell code. Names use letters, digits, underscores, or hyphens, up to 64 characters.

`--tab` opens the worker alone in a new, unfocused tab of the driver's session, labeled with its name. `--with WORKER` opens it in the driver's own worker WORKER's tab. When that tab holds only the driver's workers, as a `--tab` tab does, every pane in it, WORKER included, shares the tab as an equal grid with no more rows than columns: 2 sit side by side, 4 sit 2x2, 5 sit 2+1+2, 9 sit 3x3. Otherwise the worker opens beside WORKER in the same balanced columns as beside the driver. Rex closes a tab with its last pane.

`--new-session` opens the worker in a new Rex session labeled with its name, and Rex attaches no client to it. Use it for long work that gathers helpers: `--with WORKER` opens each helper as a pane in that session. Rex keeps a session after its last pane closes, so a worker that ended on its own leaves its session empty. Launching that name with `--new-session` again moves back into it. `--new-session LABEL` labels the session LABEL instead, so workers launched with the same LABEL each get a tab in one session, even one that holds other panes; the window still carries the worker's name. Two sessions with that label make the launch refuse. `resume --name NAME` takes `--with WORKER`, `--new-session [LABEL]`, or `--tab` to reopen a worker somewhere other than where it last ran; the record keeps the new placement once the resume succeeds. `--new-session` and `--with` also work when the driver runs outside Rex. Placement options are mutually exclusive.

`--group NAME` creates or joins a Rex session named NAME. The first worker from a native conversation opens a tab named after that worker. Later group launches from that conversation join any surviving owned pane in that tab. Another conversation using the same group opens its own tab in the session. Groups require a native conversation identity. An existing session with that label is reused, including when it has other tabs. If several sessions have that label, launch refuses until a unique label is chosen. Group names follow the worker-name rules. The launcher accepts labels such as `codex`, `research`, and `reviews` with identical behavior. The skill tells a Codex driver to use `--group codex` by default unless the user requests another placement. The label comes from those caller instructions.

Grouped panes run left to right in launch order. Each row has the same height, and each pane takes an equal share of its row. Up to three workers share one row. Four form a 2×2 grid, five form rows of 3+2, and six form 3+3. Seven, eight, and nine form 3+2+2, 3+3+2, and 3+3+3. A surviving worker can anchor later launches after the first exits. Group launches, cleanup, and a running worker wait reflow the remaining panes. A direct close in Rex without a running wait leaves its native layout until the next group operation.

The result returns the session ID, pane IDs, the pane label, and `registration: pending`. The worker is ready when it messages you.

With no placement option, workers open in the driver's tab, in balanced columns of up to three on its right, and the driver keeps its full height. One column takes the right third. Two or more columns share the right half, all the same width. Each new worker goes to the shortest column, leftmost on a tie, and rows in a column stay equal. When every column holds three, the next worker opens a new column, and the last column's lowest worker moves above it: 3 workers sit in one column, 4 sit 2+2, 6 sit 3+3, and 7 sit 3+2+2. A worker that has focus is never moved. Placement reads the live layout. When a worker closes, Rex gives its space to a neighbor and nothing rebalances, so sizes can end up uneven. When the last worker closes, the driver regains the full width. Workers in other tabs or sessions, such as a workers session from an earlier version, do not affect placement. Pane labels (`rex-agents:<owner>:<name>`) remain the authoritative record. Human launches follow the same rule. Launches never take focus. Workers share the driver's session, so the skill tells them to leave its name alone, and the `SessionStart` hook tells them again, since Rex's own hook asks every agent to name the session. `cleanup` kills a session only if it emptied it.

## Workers on another machine

`--host HOST` opens the worker on another machine's Rex server. HOST is a label from `rex hosts`, such as `mini`, or a server address. The worker's pane, process, and files live on HOST. Its record, `wait`, and `cleanup` stay with the driver.

```sh
rex-agents launch --name mini-review --host mini --cwd '~/Code/rex-agents' \
  --model claude-opus-5-5 --effort high --task-file /tmp/review-task.txt
```

Before the first launch to a host:

1. Install rex-agents there, so `rex-agents` is on the PATH its interactive shell sets. `install` links it into `~/.local/bin`.
2. Install the worker's harness there and log in to it.
3. For a Claude worker, check that HOST has the driver's `CLAUDE_CONFIG_DIR` at the same path. If it does not, pass `--env CLAUDE_CONFIG_DIR=DIR` naming one HOST has.

`--cwd` names a directory on HOST. Quote a path that starts with `~`, so your shell leaves it for HOST to expand. Any other path is made absolute on the driver's machine and checked on HOST. The driver reads `--task-file` and passes its text.

With no placement option, the worker opens in a new session on HOST named after it. `--new-session LABEL`, `--group NAME`, and `--with WORKER` work as they do on the driver's server, but on HOST. `--tab` is refused, because it means a tab of the driver's session.

The pane runs `rex-agents _exec`. It checks the directory, trusts it for the harness, finds the harness on HOST's PATH, and then becomes the worker. If a check fails, the pane closes at once with exit status 2.

A name stays unique per driver across hosts. Launch refuses a name with a pane on the driver's server, on HOST, or on the host its record names.

`status` and `status --all` list workers on the driver's server and on every host the records name. Each row from another host carries `host`. A host that does not answer is listed under `unreachable`, and `status` exits 1. `wait --name` and `cleanup --name` go to the worker's host. `cleanup` covers every host the driver used, and a host that does not answer comes back under `uncertain`. Read a remote worker's screen with `rex -S HOST capture -s SESSION -b BLOCK --trim`.

Limits:

- A remote worker reaches its driver over Reason only. Claude's native `SendMessage` works on one machine.
- `resume` reopens a remote Claude worker's conversation unless the worker ran `/clear`. A remote Codex worker cannot resume, because its SessionStart hook runs on HOST and cannot write the driver's record.
- `launch.lock` orders launches on one machine. Two drivers on different machines can both launch the same name onto one host.

## Worker protocol

1. The driver puts its own Reason address in the task. In a Claude shell, take the `is_me` row of `~/.reason/bin/reason-network who --json`; `reason-network` may not be on PATH. In Codex, use MCP `list_team`; `reason-network` fails inside the Codex sandbox with `could not start the network daemon`.
2. The worker reports by messaging that address with MCP `send_message`. It sends blocking human questions there instead of opening AskUserQuestion, `request_user_input`, or Reason `ask_user`.
3. The driver replies to the message's `from` with `reply_to`. It asks its human before answering a question meant for them.
4. Delivered or queued does not mean the work finished. Wait for an explicit completion message.

## Watch workers

A worker that exits sends no message: its pane closes and the driver hears nothing. Two commands cover that.

```sh
rex-agents status              # the driver's live workers: name, session, block
rex-agents wait --name NAME    # blocks until that worker's pane ends, then prints how
```

`status` reads the pane labels. A worker missing from it has no pane. To read a worker's screen, pass its IDs to Rex: `rex capture -s SESSION -b BLOCK --trim`.

Run `wait` as a background command of the driver's harness, right after the launch (Claude Code: `run_in_background`). Its exit wakes the driver. It uses `rex wait`, which follows Rex's event stream, so nothing polls and no extra process outlives the driver. It prints the worker's `name`, `session`, and `block`, and one of:

- `"ended": {"exit_code": N}`: the worker's program exited. `-1` with an `error` such as `signal: killed` means a signal ended it.
- `"ended": {"block_id": ...}`: the pane was closed, as `cleanup` or a person closing the tab does.
- `"gone": true`: no pane of the driver's carries that name.

It exits 0 in all three cases, and 1 when Rex fails before reporting an end, such as a server restart. Then check `status`. A wait started before a launch does not cover that worker: start one per worker. A driver restart ends its background commands, so start them again from `status`.

## Close workers

Collect every result first. Then, from the same driver conversation, before its final answer:

```sh
rex-agents cleanup
```

Cleanup closes every pane labeled with the driver's owner, including unfinished workers. In-flight work is lost; native transcripts remain. It protects the driver pane and every unlabeled pane. It prints JSON with `closed`, `gone`, and `uncertain`, exits 0 when `uncertain` is empty, otherwise 1. Retrying is safe. Complete cleanup resets the next direction to `right`. Cleanup never closes human-launched panes (`rex-agents:-:<name>`). It also never closes panes from earlier versions, which carry `rex-agents:<uuid>` labels. Close those by hand.

To stop one worker and keep the rest, run `rex-agents cleanup --name NAME`. It applies the same ownership rule to that one name. A name the driver does not own, or one already closed, comes back under `gone`.

Cleanup kills each session it emptied, so a `--new-session` session goes with its last pane. `cleanup --name NAME` on a worker that already ended also kills the empty session labeled NAME. A shared `--group NAME` session stays open while any other conversation has a pane in it. Cleanup closes only the caller's labeled panes. A shared `--new-session LABEL` session goes when cleanup closes its last live worker, but if its last worker ended on its own it stays, empty, until the next launch with that LABEL moves back in.

No Stop or SessionEnd hook runs cleanup. A driver crash leaves panes for manual closing. Claude `/clear` changes the driver's identity, so close older workers by hand.

## How it works

The pane label is the only worker record: `rex-agents:<owner>:<name>`. The owner is the first 16 hex characters of `sha256("kind:native_id")` for an agent driver, or `-` for a human. The native ID comes from `CODEX_THREAD_ID`, `CLAUDE_CODE_SESSION_ID`, or, in an Antigravity (`agy`) tool shell, `ANTIGRAVITY_CONVERSATION_ID` (kind `antigravity`). A shell carrying two of them, as one started from another agent's shell does, is refused. Rex keeps labels through title changes, and a pane closes when its process exits. So the label tells launch which names are taken and whether the driver is itself a worker. It tells cleanup which panes it may close.

Claude shells carry `REX_BLOCK`; current Rex (0.1.0-preview.23 and .25) sets no `REX_SESSION`, and the block is enough. Codex tool shells carry neither, even with `--no-daemon`. The `SessionStart` hook records each conversation's pane in `~/.cache/rex-agents/sessions/<owner>.json`, and launch and cleanup fall back to it. A driver outside Rex can launch with `--group NAME`, `--new-session`, or `--with WORKER`. Placement relative to the driver requires a pane. If the hook has not run (for example, Codex hooks are not trusted), pass the pane explicitly:

```sh
rex-agents --session SESSION_ID --block BLOCK_ID launch \
  --name helper --cwd /absolute/project --model gpt-6.2-sol --task-file /tmp/task.txt
```

Codex workers start with `--no-daemon`, because the shared app server drops the Rex environment before hooks run. The blocking-prompt hook reads its own pane label. In a driver-owned worker, it refuses Reason `ask_user`, and in Claude also `AskUserQuestion`, and tells the worker to send the question to its driver the way its task says. A native subagent cannot receive a Reason reply, so the hook tells it to put the question in its final reply instead, and its worker relays it. A driver-owned worker also gets the owner protocol at SessionStart: it owns its task and may use native subagents freely. A driver-owned Claude worker's permission prompt, a subagent's included, goes to its driver: the hook writes a pending request under `~/.local/state/rex-agents/requests/<owner>/`, sends the driver one Reason message with the full command and the answer commands, and waits up to 60 s (`REX_AGENTS_PERMISSION_WAIT`, at most 100) for `rex-agents answer NAME REQUEST allow|deny [--reason TEXT]`. Only the driver whose identity hashes to the worker's owner can answer. Claude shows the prompt in the pane while the hook waits and blocks it about 2 minutes after it appears in an unattended worker. For other blocking prompts in a worker pane, and after an unanswered wait, it sends the human a `--notify` message as the worker, and the prompt still waits in the pane. Codex `request_user_input` has no hook, and Codex offers it only in Plan mode; the task's rules are the only guard.

## Install

Requirements: Python 3.13 or newer (as `python3`, or `python3.13` on `PATH`), Rex, the Reason engine, and the agent CLIs you use.

1. Enable Claude Code and Codex through Reason's supported setup: `~/.reason/bin/reason-network setup`.
2. Run `./bin/rex-agents install`, then `rex config check` and `rex config reload`.
3. In Codex, trust the hooks through its dialog or `/hooks`. Changed hooks need renewed trust.

Install adds CLI and skill symlinks into this checkout and its own hook entries. Reinstalling over an earlier version also removes its old hook events, the Lua module, and the `require` line in Rex `init.lua`. Re-trust Codex hooks and run `rex config reload` afterward. Reinstall right after pulling this version: until then the old hook events stay registered. They are inert, but they still start a process on every prompt and tool call.

## Troubleshooting

**`No Rex pane known for this conversation`:** the shell has no Rex context and no locator exists. Use `--group NAME`, `--new-session`, or `--with WORKER` to launch from outside Rex. For placement relative to the driver, trust Codex hooks and resume the conversation, or pass `--session` and `--block`.

**`Owned workers cannot launch nested workers`:** the driver pane is itself an owned worker. Launch from a human-started conversation.

**`Worker NAME already has a Rex pane`:** close that pane or choose another name.

**`Launch outcome uncertain`:** Rex may have created the pane. Look for its label with `rex block ls --json`. A retry refuses while the labeled pane exists. If the split timed out locally, Rex may still be creating the pane, so wait a few seconds and check again before retrying.

Launch trusts the worker's directory before opening its pane. Codex gets an invocation-only config override; Claude records `hasTrustDialogAccepted` in `~/.claude.json`. A Codex worker also starts with `--dangerously-bypass-hook-trust`, so its hooks run without the review dialog, including a `.codex/hooks.json` checked into the directory. Launch a worker only where you would trust those hooks.

**A worker on another host ended at once:** `wait` shows its exit code. 2 means `rex-agents _exec` refused to start it, because the directory, the Claude config dir, or the harness is missing on that host. 127 means that host's shell found no `rex-agents`. The error message went to the pane, which closed.

**A worker seems stuck:** it may wait on login or a prompt. Select its pane and look.

## Remove

```sh
rex-agents uninstall
rex config reload
```

Removal deletes only this project's hooks, links, legacy Lua additions, and cache. Reason integrations, active conversations, unrelated configuration, and backups remain. Hooks already loaded become inert.
