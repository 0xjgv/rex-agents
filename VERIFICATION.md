# Verification record

Versions: Rex `0.0.1792787366-g623b2d` (API revision 7), Claude Code `2.1.310`, Codex `0.164.0`, Reason Network `0.12.13`, Python standard library.

## Earlier design (historical)

These results describe the earlier, larger design (locators, reservations, `list`/`send`/`focus`, Lua actions). They still hold for Reason and the native harnesses:

- Claude and Codex conversations exchanged Reason messages with correct senders and `reply_to`. Multiline bodies with quotes, `$(...)`, backticks, `$HOME`, and spaced paths arrived literally. The integration never polled or acknowledged an inbox.
- A delivery result (pushed, queued, or left in an inbox) was observed separately from completed work. Reason rejects self-sends.
- Codex's shared app server drops the Rex environment before hooks run. `--no-daemon` preserves it for hooks.
- Cross-harness launches showed the requested models (Claude Opus 5.5 high, `GPT-6.1-Sol high`) and right/below/right splits without focus changes. Empty Codex sessions display effort as `default` until the first prompt.
- Reason's wrapper failed account enrollment with `this link names only this computer, which can't let itself in`. Local messaging works; no second machine is enrolled.

Raw evidence is under `.verification/` (gitignored).

## Simplification (2026-10-26)

Probes (raw notes in `.verification/simplify/probes.md`):

- Rex pane labels persist through process title changes (tested with a 92-character label). Rex rejects labels over 128 characters: `label must be at most 128 characters`.
- `rex split` panes start with the Rex server's environment (`REX_*` only). The caller's variables, including `CLAUDE*`, are not inherited.
- Panes close themselves when their process exits, with status 0 or 3 (`block target ... not found`).
- Claude Bash shells carry `REX_SERVER`, `REX_SESSION`, `REX_BLOCK`, and `CLAUDE_CODE_SESSION_ID`.
- Codex tool shells carry `CODEX_THREAD_ID` but no `REX_*` variables, with and without `--no-daemon`.
- Inside the Codex workspace-write sandbox, `reason-network who --json` fails: `Error: could not start the network daemon`.
- From a plain Claude Bash shell, `reason-network who --json` marks the right session `is_me` without `REASON_NETWORK_*` variables.
- Codex hook review showed the `PermissionRequest` alert hook untrusted ("1 hook needs review"), so the Codex alert was inactive before this change.

Live smoke run from a Claude driver pane, using the new code without reinstalling:

- `launch claude --model claude-haiku-5-5` opened a worker whose header showed Haiku 5.5.
- A task containing quotes, `$(printf x)`, backticks, `$HOME`, and a path with spaces arrived literally.
- A second launch with the same name was refused (exit 1).
- A second worker (`launch codex --effort low`) anchored on the first worker and split `below`.
- A launch with `REX_BLOCK` set to a worker pane was refused: `Owned workers cannot launch nested workers`.
- `cleanup` closed exactly the two workers and exited 0. A repeat returned empty `closed`, `gone`, and `uncertain` lists. Unrelated panes remained.

An independent review then found five defects, all fixed with regression tests that fail when each fix is reverted:

- Hook events left by the earlier install reached the alert path.
- An explicit `--block` bypassed the nesting guard.
- A session closing mid-scan aborted launch and cleanup.
- An unexpected Reason output shape escaped the hook.
- The executable was resolved on the caller's PATH, not the pane's.

After the fixes, a third live launch started Claude from its absolute path with Haiku 5.5 and the literal task, and `cleanup` closed it with no uncertainty. The suite has 29 tests.

Not yet verified live:

- Alert hook delivery of the Reason `--notify` pop-up.
- A Codex driver launching through its `SessionStart` locator after hook re-trust.

Reinstall migration on the live configuration:

- `rex-agents install` left our hooks on Claude `SessionStart`, `PermissionRequest`, and `PreToolUse` (`AskUserQuestion`), and on Codex `SessionStart` and `PermissionRequest`.
- It removed our `UserPromptSubmit`, `PostToolUse`, `Stop`, and `SessionEnd` entries.
- The six unrelated hooks in each file and all non-hook Claude settings were unchanged.
- The `require` line and `rex_agents.lua` were removed.
- `rex config check` reported zero actions, and `rex config reload` succeeded.
- Codex hooks still need re-trust through `/hooks`.

## Model picks the harness (2026-10-27)

`launch` takes no harness argument. `--model` is required: `claude-*` runs Claude Code, `gpt-*` runs Codex. The skill maps sol, terra, astra, opus, fable, and sonnet to model IDs. Every worker gets a pane, even on the driver's own harness. The colliding skills (Claude `sol`, `astra`, `fable`, `opus`, `sonnet`; Codex `fable`) were deleted, and the Codex `fable` MCP server that the deleted skill hosted was disabled.

Live run from a Claude driver pane, without reinstalling:

- `launch --model gpt-6.1-sol --effort low` opened Codex. Its footer showed `GPT-6.1-Sol low`.
- `launch --model claude-sonnet-5-5 --effort low` opened Claude Code, anchored on the first worker. Its header showed `Sonnet 5.5 with low effort`, and it answered the task.
- `launch --model llama-4` was refused before Rex: `Unknown model family llama-4: expected claude-* or gpt-*`.
- `cleanup` closed both workers and exited 0.

## Dogfood: plain-language drivers (2026-10-27)

Two fresh driver conversations ran in their own Rex tabs, opened as a human would, with no model or effort hints. The prompts, both final plans, and the pane watch logs are in `.verification/dogfood-2026-10-27/`.

- **Claude driver** (`claude`, default Opus 5.5 xhigh, `--allowedTools` for `rex-agents`, `reason-network`, and the Reason MCP send and list tools). The prompt began "Work with sol 6.1 on a plan". It loaded `Skill(rex-agents)` first, launched `sol-plan` on `gpt-6.1-sol` at effort `high`, which it chose itself, and exchanged several rounds with sol.
- **Codex driver** (plain `codex`, with the shared app-server daemon, `model_reasoning_effort="medium"` to save time). The prompt began "Work with opus on a plan". It used `/Users/juan/.agents/skills/rex-agents/SKILL.md`, launched `opus-cleanup-plan` on Claude Opus 5.5 at effort `high`, agreed a five-bullet plan over several rounds, ran `rex-agents cleanup` itself, and closed opus. It launched without `--session` or `--block`. Its `SessionStart` hook wrote locator `d81bdee8d2826351.json`, pointing to its own pane, even though it was started without `--no-daemon`. That conflicts with the note that the shared app server drops `REX_*` before hooks, which may be stale for Codex 0.164. Whether this pane used the shared daemon was not checked, so workers keep `--no-daemon`.
- **Idle wake.** The Claude driver ended its turn at 09:57:09 UTC ("Waiting on sol's revision"). At 09:58:27 sol's Reason message started a new turn: "Another Claude session sent a message: <reason-message …>". No task notification came first. A relay worker showed the same thing: it ended its turn at 09:57:55 and woke at 09:58:00 on the driver's reply. Codex idle wake was already recorded (`it runs after the current turn, or now if idle`).
- **Question relay.** A haiku worker told to call AskUserQuestion was refused by the hook: `PreToolUse:AskUserQuestion hook error: You are a rex-agents worker, and only your driver talks to the human. …`. It sent the question to its driver with `send_message`, and the driver's reply woke it. Nothing waited on the human.
- **Human alerts.** Before the relay change, an AskUserQuestion in a Claude worker and a command approval in a worker-labeled Codex pane (`approval_policy="on-request"`, `sandbox_mode="read-only"`) each fired the hook. The human first reported no pop-up, then reported that both appeared, so delivery may lag. A direct `alert()` replay popped up. `approval_policy = "untrusted"` is rejected by Codex 0.164: `Error loading configuration: approval_policy = "untrusted" is no longer supported; remove this setting`.
- Codex hooks are trusted: `SessionStart` wrote locators for Codex workers. The `⚠ 1 warning` is gone from `--no-daemon` panes started after the `fable` MCP server was disabled. It remains in the daemon-backed Codex driver pane, probably because that daemon loaded the old config (inferred, not checked).
- `This machine isn't on a Reason Network yet: ask your user to run \`reason network\`.` trails every successful send. It concerns team enrollment (`"team": null`), not delivery.

Findings fed back: the skill now tells drivers to end their turn while waiting, because the Claude driver had built its own pane watcher to wake itself. The new hook relays worker questions to the driver.

Still open:

- Codex permission prompts never happen on this machine (`approval_policy = "never"`), so the Codex alert is rarely reachable.
- Codex `request_user_input` has no hook; only the task's rules keep it from reaching the human.
- Drivers and workers alike rename the shared Rex session when the Rex `SessionStart` hook asks them to name their work. Here the Codex driver and the `sol-plan` worker (`worker-startup-detection`) both renamed it.

The suite has 33 tests.

## Reason `ask_user` relay (2026-10-27)

Reason's MCP `ask_user` pops a question up on the human's screen and waits, and `~/.claude/settings.json` allows it without a prompt. The Claude `PreToolUse` hook now matches `AskUserQuestion|mcp__reason-network__ask_user`.

- `rex-agents install` changed only that matcher in `~/.claude/settings.json`. `~/.codex/hooks.json` stayed byte-identical, so Codex needs no re-trust.
- A Haiku 5.5 worker (`relay-ask-user`, effort low) told to call `ask_user` was refused: `PreToolUse:mcp__reason-network__ask_user hook error: You are a rex-agents worker, and only your driver talks to the human. …`. It sent that text to its driver with `send_message`. `cleanup` closed it and exited 0.

Fixture-only: a human-launched worker's `ask_user` passes untouched, since Reason pops it up itself. Codex workers have no hook for `ask_user`; only the task's rules stop them.

The suite has 34 tests.

## Splits anchor on the driver (2026-10-27)

Owned launches now split the driver pane every time, alternating `right` and `below`. Earlier sections that say a worker "anchored on the first worker" describe the previous behavior.

Live run from a Claude driver pane, without reinstalling: three idle `claude-sonnet-5-5` workers (`--effort low`, no task) all reported the driver as `anchor_id`. `rex window ls --json` showed the driver window as a horizontal split (worker 1 on the right half), whose left half was a vertical split (worker 2 on the bottom), whose top was a horizontal split (driver, then worker 3 on its right). `cleanup` closed all three, exited 0, and removed the caller's split state. Panes owned by another driver were untouched.

Fixture-only: human launches still split right from the driver every time.

## Columns of two (2026-10-27)

The driver splits once. Later workers fill full-height columns of two beside it, and every column keeps the same width. Launch now calls Rex's `session.new_split` API through `rex api call`, because `rex split -b` refuses a split ID (`"split:…" is a split ID, not a block`), and only a split anchor can open a full-height column. The previous section describes the behavior this replaces. The `splits/<owner>.json` cache is gone.

- Environment parity: in a scratch session, a pane from `rex split -- CMD` and a pane from `session.new_split` with `command`, `cwd`, and the caller's `PATH` as `path_prepend` had identical `env` output, apart from `REX_BLOCK` and `_`. Without `path_prepend`, the API pane lacked the caller's `PATH` entries from `.zshrc`.
- Live run from a Claude driver pane, without reinstalling: five idle `claude-sonnet-5-5` workers (`--effort low`, no task). Anchors: the driver, `col1`, `col1`'s column split, `col3`, then the split holding all worker columns. `rex window ls --json` showed the driver at `[0, 0, 0.5, 1]`, then `col1/col2`, `col3/col4`, and `col5`, each column 0.167 wide.
- `col6` went below `col5`. After `rex block close` on `col1`, five workers remained and the newest column was full, so `col7` opened a fourth column with ratio 0.75. All four columns were 0.125 wide, with `col2` alone at full height.
- In both layout snapshots, the driver window's `focused_block_id` was still the driver, and the driver's window never became active.
- The `col5` pane showed `Sonnet 5.5 with low effort`. `cleanup` closed `col2` through `col7` and exited 0. Panes owned by another driver were untouched.

Fixture-only: human launches use the same placement. No Codex worker ran through the API path; the environment probe and `test_gpt_model_runs_codex` cover its argv.

The suite has 35 tests.

## Workers session (2026-10-27)

Workers now open in a Rex session of their own, and the driver's pane never splits. The first launch calls `session.create` with a session labeled `<driver session label>-workers`. Later launches call `session.new_split` in the session of the newest owned pane and fill columns of two, as in the previous section. That section's layout beside the driver is replaced. `cleanup` kills a session it emptied.

- Live run from a Claude driver pane, without reinstalling: five idle `claude-sonnet-5-5` workers (`--effort low`, no task). All five reported the same `session_id`, labeled `csproj-lockfile-fix-workers` after the driver's session. Anchors: `q1`, `q1`'s column split, `q3`, then the window's root split.
- `rex window ls --json` showed one window: `q1/q2`, `q3/q4`, and `q5`, each column 0.333 wide. The driver's layer was still the driver alone at `[0, 0, 1, 1]`, and it was still focused.
- The user watched the screen during the launches and reported that the Rex view stayed put.
- The `q5` pane showed `Sonnet 5.5 with low effort`. `cleanup` closed `q1` through `q5` and exited 0. `rex ls` then listed only the driver's session.
- Rex accepts duplicate session labels: `rex session new probe-dup` twice created two sessions with that label. Two drivers in one Rex session therefore get two workers sessions with the same name; launch does not fail.

Fixture-only: workers join an existing owned pane's session; human launches use the same placement; cleanup leaves alone sessions that still hold other panes, and sessions that held none of the caller's panes. A workers session that empties because its workers exited on their own stays until the user closes it. No Codex worker ran through these API calls.

The suite has 37 tests.

## Routed model and effort (2026-10-27)

Historical. Since 2026-10-30 the skill takes the model and effort from its own role table and no longer calls effort-router or reads `EFFORT_ROUTER_DIR`. The table matches `ROLES` in effort-router's `route.py` at commit `8991be8`. A driver following the table has not been verified live.

When the user leaves the model or effort open and `EFFORT_ROUTER_DIR` is set, the skill routes the task file through effort-router's `route.py --exclude <other harness> --json -- "$(cat task)"`. The router now scores four tiers (judgment, hard, routine, trivial) and four efforts, the same eight definitions for every harness, and maps the tier to the first model whose harness the caller did not exclude. The skill table gained `haiku` and `luna`. rex-agents code is unchanged.

- Live run from a Claude driver pane, before `--exclude` replaced `--target`: a synthetic two-line task file whose lines start with `- ` scored through Respan in about 1 second for each target. `--target claude` returned `{"model": "sonnet", "effort": "medium", "tier": "routine"}`; `--target codex` returned `gpt-6.1-terra`, `medium`, `routine`. The `--` kept the leading `-` from being read as an option.
- Mapping `sonnet` to `claude-sonnet-5-5` and launching with `--effort medium` gave a pane showing `Sonnet 5.5 with medium effort`. `cleanup` closed it, exited 0, and killed its workers session.
- Re-run after `--exclude` replaced `--target`: the same task file returned `{"model": "sonnet", "effort": "medium", "tier": "routine", "harness": "claude"}` with `--exclude codex` and `gpt-6.1-terra` with `--exclude claude`. Excluding both exited 2. On six synthetic prompts, `--exclude codex` matched the old Claude picks and `--exclude claude` matched the tier router's Codex picks (commit `659fa10`). Evidence is in `.verification/routing-2026-10-27/exclude/`.

Not verified live: a driver following the skill text on its own, a Codex driver routing with `--exclude claude`, and the router's fallback path when every scoring provider fails (covered by effort-router's tests). Terra's place in the routine tier is an inference from its predecessor's description, not a measured result.

## Workers window label (2026-10-28)

The first launch's `session.create` request now labels the workers session's window `workers of <driver session label>`. Workers rename their session when Rex's own `SessionStart` hook asks them to name their work, and that hook names only the session, so the tab keeps the driver's name.

- Live before the change: session `standing-scan-remeasure` held one pane, `rex-agents:bc0347cbdf6e97b0:astra-measure2`, a Codex worker whose pane showed `Ran rex session rename session:01a182ac-… standing-scan-remeasure`. Its locator `bc0347cbdf6e97b0.json` pointed to the driver's pane in session `worker-session-identity`.
- Live after the change, from a Claude driver pane in `worker-session-identity`, without reinstalling: one idle `claude-haiku-5-5` worker (`--effort low`, no task). `rex session inspect` showed session `worker-session-identity-workers` with one window, `workers of worker-session-identity`, holding `rex-agents:74dc4aa878fbf412:probe-winlabel`. `cleanup` closed it, exited 0, and the session was gone from `rex session ls`. Evidence is in `.verification/window-label-*`.

Not verified: how prominently the Rex app shows window labels, and whether a worker given a task leaves the window label alone (the Rex hook text and the `/rex` skill rename tabs only on request). A driver that renames its session after launch leaves the window label stale.

The suite has 37 tests.

## Workers beside the driver (2026-10-29)

Workers open in the driver's tab again, replacing the workers session. The first worker splits the driver's pane with ratio 2/3, so the driver keeps two thirds of the width and its full height. Each later worker goes after the top of the newest worker's column with ratio n/(n+1). Every launch calls `session.new_split` in the driver's session; `session.create` is no longer used. Owned panes in other windows or sessions do not affect placement. The skill's task rules now tell workers to leave the Rex session's name alone, because they share the driver's session.

- Live run from a Claude driver pane alone in its tab, without reinstalling: three idle `claude-haiku-5-5` workers (`--effort low`, no task). All three reported the driver's `session_id`. Anchors: the driver, `probe-st1`, then the split holding `probe-st1` and `probe-st2`. `rex window ls --json` showed the driver at `[0, 0, 0.667, 1]` and the three workers at x 0.667, each 0.333 wide and 0.333 high. The driver window's `focused_block_id` stayed on the driver. The `probe-st3` pane showed `Haiku 5.5 with low effort`.
- After `rex block close` on `probe-st2`, Rex gave its space to `probe-st1` and did not rebalance the column. `probe-st4` anchored on the column's top split with ratio 2/3 and got 0.333 of the height; `probe-st1` and `probe-st3` were left at 0.444 and 0.222.
- `cleanup` closed `probe-st1`, `probe-st3`, and `probe-st4` with nothing uncertain. The driver's layout went back to `[0, 0, 1, 1]`, and the driver's session was not killed. Evidence is in `.verification/same-tab-2026-10-29/`.

Not verified live: a worker given a task leaving the session name alone, human launches, a Codex driver, and a driver tab that already holds other panes. Fixture-only: owned panes in other tabs or sessions are ignored for placement; cleanup kills a workers session left by an earlier version once it empties it.

The suite has 36 tests.

## Balanced columns (2026-10-29)

Columns now hold up to three workers, replacing the single column of the previous section. One column takes the right third; two or more share the right half. Each worker goes below the leftmost shortest column. When every column is full, the worker opens a new column after the workers' area with ratio c/(c+1), `session.move_block` moves the last column's lowest unfocused worker above it, and `session.resize_pane` sets the driver's border to 1/2.

- Before the change, four idle `gpt-6.1-terra` workers (`--effort low`) stacked in one column at x 0.667, each 0.25 high. `cleanup` closed them with nothing uncertain.
- Live after the change, from the same Claude driver pane, without reinstalling: seven idle `gpt-6.1-terra` workers (`--effort low`, no task). After four, `rex window ls --json` showed the driver at `[0, 0, 0.5, 1]`, `terra-1`/`terra-2` at x 0.5 and `terra-3`/`terra-4` at x 0.75, each 0.25 wide and 0.5 high. After seven: `terra-1`, `terra-2`, `terra-5` at x 0.5, each 0.333 high; `terra-3`/`terra-4` at x 0.667 and `terra-6`/`terra-7` at x 0.833, each 0.5 high; every column 0.167 wide.
- In both snapshots, the driver window's `focused_block_id` was the driver, and the active window was another tab. The moved panes, `terra-3` and `terra-6`, still showed `GPT-6.1 Terra low` at an empty prompt. Evidence is in `.verification/columns-2026-10-29/`.

Fixture-only: a focused worker is never the one moved; a driver whose right side holds another pane splits itself again; a failed move or resize after the split. Not verified live: placement after closes, ten or more workers, and Claude workers in this layout.

The suite has 38 tests.

## Codex `ask_user` relay (2026-10-30)

Codex 0.166.0 now gets the `PreToolUse` hook for Reason's `ask_user`. Codex names the tool `mcp__reason_network__ask_user`: the server's hyphen becomes an underscore. `ASK_USER` holds each harness's name, and `alert()` checks the one for the hook's harness.

- First try, with the matcher `mcp__reason-network__ask_user`: after the user trusted the new hook, a `gpt-6.1-terra` worker (`--effort medium`, launched without `--cwd`) called `ask_user` from Codex's `exec` code mode. The hook did not fire, and the human got the pop-up. The rollout shows the tool listed as `mcp__reason_network__ask_user`.
- With the matcher `mcp__reason_network__ask_user` and a second trust: the same task's `ask_user` call was refused before it ran, with `Tool call blocked by PreToolUse hook: You are a rex-agents worker, and only your driver talks to the human. …`. The worker sent that text to its driver with `send_message`. So `PreToolUse` fires for MCP calls made inside `exec`. `cleanup` closed both workers with nothing uncertain.
- The pane opened in `~/Code/rex-agents`, the caller's directory, so the `--cwd` default works live.
- Both workers ran `rex session rename` despite the task's rule to leave the session's name alone. The second retried with the explicit session ID and renamed the driver's session to `rex-hook-test`. Rex's SessionStart hook tells every agent to name the session, and that hook context outranked the rule in the task.
- `rex-agents install` rewrote non-ASCII characters in `~/.claude/settings.json` as `\u` escapes without changing its JSON; the original bytes were restored by hand.

Fixes: in a worker pane, our `SessionStart` hook now returns `KEEP_NAME` as `additionalContext`. The hook command is unchanged, so Codex asked for no re-trust. `atomic()` writes UTF-8 with `ensure_ascii=False`, and `read()` reads UTF-8.

- After reinstalling, `~/.claude/settings.json` was byte-identical to its copy from before the install, and `~/.codex/hooks.json` was unchanged.
- A `gpt-6.1-terra` worker and a `claude-haiku-5-5` worker (`--effort low`) ran a small counting task with the usual rules. Both transcripts contain `KEEP_NAME`. Neither made a rename call: the Codex rollout holds two tool calls, `rg` and `send_message`. The driver's session kept the label `explain-rex-agents`. `cleanup` closed both workers with nothing uncertain. Evidence is in `.verification/codex-ask-user-2026-10-30/`.

Fixture-only: a human-launched Codex worker's `ask_user` passes untouched. Not verified live: Codex `request_user_input`, which Codex offers only in Plan mode. The rename result is one run per harness: the hook context instructs the model, and no code blocks `rex session rename`.

The suite had 41 tests.

## Task owners and subagents (2026-10-30)

Change: an owned worker's `SessionStart` context adds `OWNER`. Hooks no longer drop payloads carrying `agent_id`: a subagent writes no locator, its blocking prompts reach `alert()`, and in an owned pane its Reason `ask_user` is denied with `RETURN`. The hook command is unchanged, so no reinstall or Codex re-trust was needed.

Live run (Claude Code 2.1.314 driver; workers `claude-sonnet-5-5` and `gpt-6.1-terra`, both `--effort low`, Codex 0.166.0). Each worker spawned one native subagent and told it to call Reason `ask_user`:

- Both subagents were denied with `RETURN` verbatim. Claude shows it as `PreToolUse:mcp__reason-network__ask_user hook error: …`, and Codex as `Tool call blocked by PreToolUse hook: …`.
- Each subagent put the question in its final reply. Each worker relayed it to the driver with `send_message`.
- The driver answered "blue" to Claude and "red" to Codex. Claude resumed its subagent with `SendMessage`, and Codex resumed its own. Each subagent repeated its answer. No pop-up reached the human.
- The Codex subagent saw `mcp__reason_network__ask_user`, and its hook ran with the pane's Rex context.
- The Claude worker's `SessionStart:startup` hook returned `OWNER`, and the Codex root rollout contains it. The Claude subagent's transcript records the parent's `sessionId` on every line.
- `cleanup` closed both workers with nothing uncertain.

Evidence is in `.verification/subagent-routing-2026-10-30/`.

Fixture-only: subagent permission prompts. The user's `defaultMode` is `auto`, which raised none. Not logged live: the `session_id` field of a Claude subagent's hook payload. The transcript evidence points to the parent's ID.

The suite had 44 tests.

## Field test and single-worker close (2026-10-30)

A `gamma` driver (Claude Code 2.1.314, Opus) ran "how would you implement the linter?" through two rpi workers: `sol-linter` (`gpt-6.1-sol`, xhigh, Codex 0.166.0) and `sonnet-linter` (`claude-sonnet-5-5`, xhigh). Watched read-only from transcripts:

- Both workers' SessionStart context carried `OWNER`.
- Subagents nested two levels deep. Sol: Raman, Ptolemy, Singer, and Banach at depth 1, and Copernicus and Darwin under Ptolemy at depth 2. Codex v2 children reported to `/root` with its `send_message`. Sonnet: rpi pinned Opus and Fable stage agents at depth 1 and Sonnet analyzers at depth 2. The worker's model picks only its coordinator; `~/.claude/settings.json` also sets `CLAUDE_CODE_SUBAGENT_MODEL=opus`.
- No subagent called `ask_user` or messaged the driver, and no pop-up reached the human. The Codex rpi (`~/.agents/skills/rpi`) has no design gate and returns choices through `needs_root`. Sol settled its choices from evidence and sent six progress reports.
- Sonnet sent its rpi design gate (5 decisions) to the driver with `send_message`, as the task and `OWNER` said, a minute before the driver reminded it. The driver accepted all five without asking the human. `gamma`'s `_ROLES` now says approval gates always go to the human (not re-tested).
- To stop sol alone, the driver used raw `rex block close`. For sonnet, the last worker, it used `cleanup`. After each close, no `codex --no-daemon` or `claude --name` worker process remained, so subagents died with their pane.

Change: `cleanup --name NAME` closes one owned worker. Live with two `claude-haiku-5-5` workers: `--name drop-b` closed only `drop-b`; `--name nope` returned `gone: [{"name": "nope"}]`; plain `cleanup` closed `keep-a`. Evidence is in `.verification/cleanup-name-2026-10-30/run.txt`.

The suite has 45 tests.

## Worker tabs share a grid (2026-11-06)

`--with WORKER` into a tab that holds only the caller's workers, as a `--tab` tab does, now places every pane in it, WORKER included, as an equal grid with no more rows than columns. It replaces the 2/3 split that kept WORKER in the driver's seat. A tab holding any other pane keeps the old placement.

- Live run from a Claude driver pane, without reinstalling: `grid-1` with `--tab`, then `grid-2` to `grid-5` with `--with grid-1`, all idle `claude-haiku-5-5` (`--effort low`, no task). Anchors: `grid-1` twice, `grid-2`, then the tab's root split. `rex window ls --json` showed `grid-1`/`grid-3` at x 0, `grid-2` alone at x 0.333, and `grid-4`/`grid-5` at x 0.667: every column 0.333 wide, each half-height pane 0.5 high. The tab was not active and its focus stayed on `grid-1`. Moved `grid-4` still showed `Haiku 5.5 with low effort`.
- `cleanup` closed all five with nothing uncertain. Evidence is in `.verification/grid-tab-2026-11-06/`.

Fixture-only: grids past five panes (3x3 at nine) and the fallback for a tab holding other panes. The suite has 56 tests.

## Status and wait (2026-11-09)

Why: in a 13-hour coordinator session, three worker panes ended without a word, and the driver found out only when its human asked for status. Open PRs went unwatched meanwhile. Why the panes ended is not known.

`status` lists the caller's live workers. `wait --name NAME` blocks on `rex wait` until that worker's pane ends, then prints how. Versions: Rex `0.0.1793645657-gd018d2`, Claude Code `2.1.321`, Reason Network `0.12.17`.

Probes of `rex wait BLOCK --json` on unplaced terminal blocks:

| End | Exit status | stdout |
|---|---|---|
| Program exits 0 | 0 | `{"exit_code":0}` |
| Program exits 7 | 7 | `{"exit_code":7,"error":"exit status 7"}` |
| Program killed with SIGKILL | 1 | `{"exit_code":-1,"error":"signal: killed"}` |
| `rex block close` | 1 | `{"block_id":"block:…"}` |
| Block already gone | 3 | none; stderr `block or window target "…" not found` |

Live run from a Claude driver pane: two idle `claude-haiku-5-5` workers (`--tab`, `--effort low`, no task), each with `wait --name` running as a Claude Code background command.

- `status` listed both with their session and block, and `{"workers": []}` before the launches and after both ended.
- `kill -9` on the first worker's `claude` process: its wait printed `"ended": {"exit_code": -1, "error": "signal: killed"}` and exited 0. The driver got the background-task notification.
- `cleanup --name` on the second: its wait printed `"ended": {"block_id": …}` and exited 0. The driver was notified again.
- `wait --name nope` printed `{"name": "nope", "gone": true}` and exited 0.
- No pane, tab, or `claude` process was left. Evidence is in `.verification/status-wait-2026-11-09/run.txt`.

Not verified: a Codex worker's exit, a Codex driver (whether its harness wakes it when a background command exits), a Rex server restart during a wait, and the human-shell view of `status`. Fixture-only: a pane that ends between the listing and the wait, and a Rex failure with no payload. The suite has 64 tests.

## A session per worker (2026-11-09)

`launch --new-session` opens the worker in a new Rex session labeled with its name (`session.create`), and `--with WORKER` adds helpers there. Before, a worker could open only in the driver's own session, beside it or in a tab.

Probes: Rex accepts two sessions with one label. A session stays, empty, after its last pane's program exits.

Live run from a Claude driver pane, idle `claude-haiku-5-5` workers (`--effort low`, no task):

- `launch --new-session --name ns-probe` created session `ns-probe` with one window `ns-probe`. `rex capture` on the pane showed Claude Code running as `Haiku 5.5 (low)`.
- `launch --with ns-probe --name ns-probe-rev` opened in the same session, as a horizontal split at 0.5. `status` listed both with that session.
- `cleanup --name ns-probe-rev` closed the helper and kept the session. `cleanup --name ns-probe` then closed the worker, and the session was gone from `rex ls`.
- After `kill -9` on the worker, the session stayed, empty. A second `launch --new-session --name ns-probe` returned the same session ID, and `rex ls` showed one `ns-probe` session, not two.
- After another `kill -9`, `cleanup --name ns-probe` returned `gone: [{"name": "ns-probe"}]` and the empty session was gone from `rex ls`.
- No `ns-probe` session or `claude` process was left.

Not verified: whether the Rex app keeps showing the driver's session during the launch (Rex's API reports which sessions a client is attached to, not which one it shows; the app attached to the new session at once), a Codex worker in its own session, and the reworded `KEEP_NAME` hook text, which the probes above did not use. Fixture-only: a same-label session held by another pane is left alone by both launch and cleanup. The suite has 68 tests.

## Claude workers accept their driver's messages (2026-11-10)

`launch` starts a Claude worker with `--settings '{"crossSessionInbound":"accept"}'`. Before, the worker ran with no value, so Claude Code decided by permission mode, and a worker that prompts held every `SendMessage` from a bypass-mode driver.

Live run from a Claude driver pane in bypass mode (`--dangerously-skip-permissions`), idle `claude-haiku-5-5` workers in auto mode (`--effort low`). Versions: Claude Code `2.1.322`.

- Before the change, the driver's `SendMessage` to the worker was not delivered. The worker's pane showed `Held peer message … not delivered to Claude (1 held). The sending session's permission mode class doesn't match this session's.` and waited on a `Deny` / `Deliver` prompt.
- After it, the worker's process line was `claude --name xs-probe-accept --settings {"crossSessionInbound":"accept"} --model claude-haiku-5-5 --effort low -- …`. The same message started a turn in the idle worker: `› Message from @utils-47: PROBE: …`, then the worker's answer.
- A third worker, told to answer with `SendMessage`, replied to the driver, whose own session sets `accept`.

Not verified: a Codex driver or worker (Codex has no `SendMessage`), a driver that does not set `accept` itself, and a worker in another permission mode than auto. The suite has 68 tests.

## Workers share a labeled session (2026-11-11)

`launch --new-session LABEL` labels the new session LABEL instead of the worker's name; the window keeps the worker's name. A later launch with the same LABEL opens an unfocused window (`session.new_window`) in that session, if it holds no pane but the caller's workers. Bare `--new-session` is unchanged. LABEL must match the worker-name pattern and is checked before any Rex call.

Cleanup is unchanged. `cleanup --name` of the last live worker empties the shared session and kills it. A shared session whose last worker ended on its own stays, empty, until the next launch with that LABEL moves back in; `cleanup --name` kills only an empty session labeled with the worker's name.

Live run from a Claude driver pane (driver in Rex session `lab`, `CLAUDE_CONFIG_DIR=~/.claude-work`), idle `claude-haiku-5-5` workers (`--effort low`, no task), at commit 8f7bc34:

- `launch --new-session cos-probe --name probe-a`, then the same with `--name probe-b`. Both returned the same `session_id` (…d27229) and different `window_id`s (…04c684, …76f1bc).
- `rex session ls` showed one session labeled `cos-probe`. `rex window ls -s cos-probe` showed windows `probe-a` and `probe-b`, one block each.
- `rex window ls -s lab` was byte-identical before and after the two launches, so the driver's session kept its active window.
- `rex capture` on probe-b's pane showed a started Claude prompt: `Haiku 5.5 (low)`, title `probe-b`.
- `status` listed both probes with that one session.
- `cleanup --name probe-a` returned `closed: [probe-a]`, exit 0; session `cos-probe` stayed with window `probe-b` only.
- `cleanup --name probe-b` returned `closed: [probe-b]`, exit 0; no session labeled `cos-probe` remained.

Fixture-only: reuse refused when the labeled session holds a foreign pane, `--with` inside a shared session, a shared session left empty by a worker that ended on its own, a Codex worker, and a human launch. The suite has 74 tests.

## Claude workers run on their driver's config dir (2026-11-11)

`launch` gives a Claude worker the driver's `CLAUDE_CONFIG_DIR`, unless `--env` sets one, and `trust_claude` writes that directory's `.claude.json`. Before, the pane started on `~/.claude` whatever the driver ran on, and only `~/.claude.json` was trusted.

Live run from a Claude driver pane on `CLAUDE_CONFIG_DIR=~/.claude-work` in bypass mode, with `rex-agents install` run for that directory. One `claude-haiku-5-5` worker (`--effort low`, `--new-session`) in a new scratch directory. Versions: Claude Code `2.1.322`.

- The trust entry for the worker's directory landed in `~/.claude-work/.claude.json` and not in `~/.claude.json`. The worker opened with no trust dialog, in auto mode, and its transcript is under `~/.claude-work/projects/`.
- Its `AskUserQuestion` call was refused with the channel-neutral `RELAY`: `… Send this question to your driver the way your task says to reach it, then wait for its reply.`
- Its task named the driver's session and `SendMessage`. It sent `QUESTION: …` to the driver, ended its turn, took the driver's `SendMessage` answer, and sent `DONE: …`.
- `cleanup --name` closed the worker and its session.

Not verified: a Codex worker under a driver with `CLAUDE_CONFIG_DIR` set (it should take nothing; unit-tested only), and a driver on the default `~/.claude`. The suite has 75 tests.

## Launch passes a permission mode to Claude workers (2026-11-11)

`launch --permission-mode MODE` adds `--permission-mode MODE` to a Claude worker's argv. Before, a worker always started in its settings' mode, so a worker in auto mode under a bypass-mode driver could stop on a permission prompt that only the human could answer.

Live run from a Claude driver pane on `CLAUDE_CONFIG_DIR=~/.claude-work` in bypass mode, from this branch's `bin/rex-agents`, without reinstalling. One `claude-haiku-5-5` worker (`--effort low`, `--new-session`, `--permission-mode bypassPermissions`) in a new scratch directory. Versions: Claude Code `2.1.322`.

- The worker's process line was `claude --name pm-probe --settings {"crossSessionInbound":"accept"} --model claude-haiku-5-5 --effort low --permission-mode bypassPermissions -- …`.
- Its footer showed `bypass permissions on`. It read `/etc/hosts`, outside its directory, with the Read tool and ran `sw_vers` with no prompt.
- `cleanup --name` closed the worker and its session.

Fixture-only: the refusal for a `gpt-*` model and for a malformed mode. Not verified: modes other than `bypassPermissions`. The suite has 76 tests.

## Grouped placement (2026-11-12)

Using two detached conversation identities and an arbitrary group name on the local Rex server, the live check measured every worker's rectangle after each launch from one through nine. Every rectangle matched its expected position, equal row height and share of the row width within 0.001 of the window dimensions. Removing the fourth and sixth workers from the nine-worker tab produced 3+3+2 and 3+2+2 with surviving workers in launch order. The second owner had a separate tab and its worker survived cleanup of the first owner.

The layout check used stand-in processes. A separate three-worker run used real Haiku workers in the `codex` group. All three replied via Reason and their panes occupied equal thirds of one tab.

## Worker resume (2026-11-16)

Claude Code `2.1.325`. Run from a plain shell pane in a scratch Rex session, with `CLAUDE_CODE_SESSION_ID=ra-probe-driver` as a stand-in driver identity, since an owned worker cannot launch workers.

- `launch --name ra-resume-probe --tab --cwd /tmp --model claude-haiku-5-5 --task 'Remember the word PELICAN, reply OK'` wrote the record with `id` `9a60432c-…`; the worker's footer showed `9a60432` and it answered `OK`.
- `cleanup --name ra-resume-probe` closed it. `resume --name ra-resume-probe --task 'What word did I ask you to remember?'` opened a new tab whose screen held the first exchange and then `⏺ PELICAN`.
- One transcript existed afterwards, `~/.claude/projects/-private-tmp/9a60432c-….jsonl`, not two.

Evidence: `.verification/resume-2026-11-16/`. Fixture-only: the Codex path (`SessionStart` storing the ID, `codex resume --no-daemon … -- ID TASK`), the refusal while a pane exists, and a missing record. Re-run on `worker-resume-local` (local `main` with `--group`): the same steps gave `⏺ PELICAN` in conversation `cde6d34…`, and `resume` replays `group` too (fixture-only). The suite has 99 tests.

## Cross-machine workers (2026-11-29)

`launch --host HOST` opens a worker on another machine's Rex server, through the `rex-agents _exec` trampoline, and `status`, `wait`, `cleanup`, and `resume` follow the worker's record there.

Probe, local server only: `rex api call block_creator.list` documents the terminal options. `interactive` makes the shell that runs `command` read its interactive startup files, such as `~/.zshrc`. A `cwd` that does not exist starts the terminal in the home directory. Reported from host `air`, not re-run here: its non-interactive login shell's PATH lacks `~/.local/bin`.

Fixture-only, with one in-memory Rex per server:

- A remote launch sends `session.create` to the target with `command` `["rex-agents", "_exec", CWD, "--", ARGV...]`, `interactive: true`, and no `path_prepend`. The driver calls no `working_directory`, `shutil.which`, or `trust_claude`, and writes no `.claude.json`. A `~` cwd passes through, and the record keeps `host`.
- `_exec` on that command execs the same argv as a local launch of the same worker, for Claude and for Codex, trust included.
- `--tab` and a malformed host are refused before any Rex call. `--with`, `--group`, and `--new-session LABEL` place on the target, column moves and grid reflow included.
- A name with a pane on the driver's server, on the target, or on the server its record names is refused.
- `status` and `status --all` across servers, with one that does not answer under `unreachable`, CLI exit 1, and a failing driver server still an error.
- `wait`, `cleanup`, `cleanup --name`, and `resume` on the recorded host, an unreachable host under `uncertain`, and resume's `--with` anchor checked on that host.
- `_exec` exits 2 for a missing directory, a missing Claude config dir, a missing harness, and a command that is not a worker's.

Process-level: the real `bin/rex-agents _exec` execs a stand-in `claude` from PATH in the resolved directory, with the task's `--` intact, and exits 2 with `rex-agents: Working directory does not exist` for a missing one.

Live, driver on this MacBook (Rex 0.1.0-preview.23, Claude Code 2.1.332), the branch checked out on `mini` (Rex preview.25) and `air` for the run, worker names `xh-*`:

- `launch --host mini --cwd '~/Code/rex-agents' --model claude-haiku-5-5` opened Haiku 5.5 on the driver's work login (`CLAUDE_CONFIG_DIR=~/.claude-work`, which mini has), with no trust prompt. It answered `XHOST-OK /Users/juan/Code/rex-agents 0xjgv-mini.local`. `status` listed it with `host: mini`.
- `wait` from the driver returned `{"host": "mini", "ended": {"exit_code": 0}}` after the worker ran `/exit`. `resume --name xh-claude` reopened it in its emptied mini session on its own conversation: `RESUMED XHOST-OK …`.
- A Codex worker (`gpt-6-luna`) on mini answered `CODEX-OK /Users/juan/Code/rex-agents 0xjgv-mini.local`.
- `--cwd /nonexistent/dir` on mini: `wait` gave `exit_code` 2 and the pane showed `rex-agents: Working directory does not exist: /nonexistent/dir`.
- On `air`, which has no `~/.claude-work`, the default launch failed with `rex-agents: Claude config directory does not exist on this host`. Before the quick-exit threshold, the pane closed first and `wait` said `gone`. With `quick_exit_threshold_ms` 15000, `wait` gave `exit_code` 2 and the pane kept the error; launch to exit took 1.6 s. With `--env CLAUDE_CONFIG_DIR=/Users/juan/.claude`, Claude started in `~/Code/rex-agents` on air and stopped at Claude Code's first-run theme picker: air's Claude Code was never set up.
- Air's interactive shell found `rex-agents` and `claude`; its non-interactive login PATH lacks `~/.local/bin`.
- The worker's pane on mini carried `REX_BLOCK` only, no `REX_SESSION` or `REX_SERVER`, so its hooks returned early. With the hook fix, the remote worker's `AskUserQuestion` was denied with `RELAY` and mini wrote its locator.
- On this Mac, `launch` beside the driver from a Claude driver with `REX_BLOCK` but no `REX_SESSION` and no locator: main refused with `No Rex pane known for this conversation; pass --session and --block`; the branch split the driver's pane and `cleanup` closed the worker.
- `cleanup` with no name closed five workers on two hosts (`closed`, none `uncertain`) and left no `xh-*` session on either. A local `--new-session` launch from the branch answered `LOCAL-OK` and cleaned up.

Not verified:

- The exit code when the host's shell finds no `rex-agents` (127 by shell convention).
- How a dropped connection ends a long remote `wait`.
- Reason messages between a driver and a worker on different machines, and permission-prompt notifications from a remote worker.

The suite had 121 tests.

## Permission prompts go to the driver (2026-11-30)

An owned Claude worker's `PermissionRequest`, a subagent's included, goes to its driver over Reason, and `rex-agents answer` returns the verdict through the hook.

Live, Claude Code 2.1.332, Rex 0.1.0-preview.25, driver this conversation, Haiku 5.5 low-effort workers in `bypassPermissions`, each in its own throwaway `--new-session`. Test hooks came through the worker's `--settings`; the worker's `XDG_DATA_HOME` pointed at an empty directory so the installed rex-agents hooks stayed inert; from the second run on, `REX_AGENTS_REASON` pointed at a wrapper that logs every Reason call and drops each `--notify`, so no test prompt reached the human. Raw evidence: `.verification/probe/` and `.verification/e2e/`.

Prototype, a hook script that logs its payload and answers allow:

- `rm -rf "$(...)"`, brace expansion, `${X:=...}`, `eval`, and zsh glob qualifiers ran under bypass with no prompt. ``rm -rf "`echo \"/tmp/x\"`"`` raised `PermissionRequest` every time; the pane shows `Dangerous rm operation on statically-unresolvable target: command substitution output`. The exact `can't be sure it read this command the way the shell will` text was not reproduced; both are Claude's dangerous-removal safety checks, and both ask even under bypass.
- The worker's own call: the hook's allow ran it, `Allowed by PermissionRequest hook`.
- A subagent's call: `PermissionRequest` fired with `agent_id` and `agent_type: general-purpose`, and the allow ran it. The payload carries no reason text, and `permission_suggestions` was `[]`.
- Claude shows the prompt in the pane while the hook runs, with `Claude Code will automatically block this request in 2:00, to avoid holding up an unattended session`. A hook that slept 620 s never got to answer: the call was denied by the built-in safety check about 2 minutes after it appeared. So the hook's own timeout (the 600 s default, unconfirmed) never comes into play; the 2-minute block bounds the relay. That is why the wait is 60 s, at most 100.

End to end, the branch's `_hook claude-code PermissionRequest` in worker `relay-e2e`:

- Allow: the driver got one message from the worker with the full command, the directory, and both answer commands. The first send from a worker 0 s old failed (`this session isn't registered with Reason Network`) and the retry sent it. `rex-agents answer relay-e2e <id> allow` → `Allowed by PermissionRequest hook`, and the command ran.
- Deny: `answer … deny --reason "relay e2e: denied on purpose, use the scratch dir instead"` → `Not run · permission denied`, `Reason: Your driver denied this: relay e2e: denied on purpose, use the scratch dir instead`; the worker did not run it or a substitute.
- Non-owner: the same `answer` under another `CLAUDE_CODE_SESSION_ID` exited 1 with `No pending permission request … or another driver owns it`; the owner's answer then landed.
- Subagent: the message read `relay-e2e asks permission for its subagent general-purpose (a42aefe5c96713086)`, and `allow` let the subagent run it.
- No answer: after 62 s the hook sent `send <person> --notify` with `relay-e2e is waiting in its Rex pane: approve Bash: …` (caught by the wrapper), the prompt stayed in the pane with 0:59 left, and Claude blocked it at about 2 minutes.
- Human-launched worker (`rex-agents:-:relay-human`, record `driver: null`): no relay; the `--notify` went out at once, as before.

- After the review fixes, a fresh `relay-e2e` relayed and `allow` ran its command again. `answer` from this conversation's own pane, itself an owned cos worker, was refused with `Workers cannot answer permission prompts`; the driver ran it from outside that pane (no `REX_BLOCK`, a temp cache), as it launched these workers past the nesting guard.

The first e2e run, before the wrapper, sent the human a real pop-up through the fallback, and showed the unregistered-sender failure that the retry fixes.

Fixture-only: requests kept beside the record when the pane names another state directory, an answer landing after the hook gave up reported gone, a relay Reason keeps refusing falling back after 10 s, non-command input capped, the request files' modes (directory 0700, files 0600), a verdict naming another request ignored, a malformed wait falling back to the human, the clamp, Codex prompts not relayed, the install timeout (Claude's `PermissionRequest` 130 s, every other entry 15 s), and `answer`'s argument checks.

Not verified:

- Codex: its `PermissionRequest` output shape was not checked, so Codex workers keep the human notification.
- A worker on another host: its hook cannot read the driver's record there, so it falls back to the human.
- What makes Claude call a worker session unattended, and whether that 2-minute block can change.

The suite has 140 tests.

## Resume takes a placement (2026-11-30)

`resume --name NAME` takes `--with WORKER`, `--new-session [LABEL]`, or `--tab`, and the record keeps the placement once the resume succeeds. Live, Rex 0.1.0-preview.25, from this branch's `bin/rex-agents` with no install: a fake `claude` on `PATH` that prints its argv and sleeps, `CLAUDE_CODE_SESSION_ID=ra-live-probe-<pid>` as a stand-in driver, and `XDG_STATE_HOME`, `XDG_CACHE_HOME`, and `CLAUDE_CONFIG_DIR` in a scratch directory, so no live worker, record, or config was touched.

- `launch` `lead` and `w1` with `--new-session ra-live-lead-<pid>`, then `cleanup --name w1`. `resume --name w1 --with lead` split `lead`'s pane: `session.view` on that session showed one window, `lead`, holding both blocks, and the record changed to `beside: lead`, `new_session: false`.
- `cleanup --name w1`, then `resume --name w1 --new-session ra-live-play-<pid>` created that session: `session.view` showed one window `w1` with the resumed block, and the record changed to `new_session: ra-live-play-<pid>`. A bare `resume` after another `cleanup --name w1` reopened it in a session with that label.
- The conversation `id` stayed the same in the record throughout. A final `cleanup` closed both and left no `ra-live` session.

Evidence: `.verification/resume-placement-2026-11-30/`. Fixture-only: a failed resume leaving the record, `--tab`, the remote `--tab` refusal, CLI mutual exclusion, a bare resume refusing when its `--with` anchor has ended (or using the record's session label), and `--new-session LABEL` reusing the one labeled session that holds another owner's pane and refusing two; the record lock between resume and the SessionStart hook; an empty label refused; a failed record save or reread naming the running worker; `launch.lock` held from resume's launch to its save; an empty `--with`/`--new-session` refused on any host; an unreachable anchor host failing with Rex's error; an anchor that ends mid-resume still taking the record's label, and a live anchor winning over it; `launch.lock` reentrant only on its own thread; two placements refused by `resume()`; a record deleted mid-resume left deleted. The suite has 157 tests.

## Print-mode children leave the worker's record alone (2026-11-30)

Claude Code `2.1.332`, Rex server `0xjgv-mini-rex`. Raw evidence: `.verification/record-id-children/` (`dumps/*/` hold each SessionStart hook's payload, environment, and process ancestry; `rec-*.json` the record at each step).

Repro, confirmed. A throwaway session held one pane labeled `rex-agents:feedfacefeedface:repro-record-id`, running an interactive Haiku Claude with `--session-id 2bd2ee2d-…` and `REX_AGENTS_RECORD` pointing at a scratch record (no install, no real worker). The installed hook (origin/main `9824998`) ran in it. The worker ran `claude -p` from its Bash tool:

| Step | Record `id` |
| --- | --- |
| Start | `2bd2ee2d-…` (pinned) |
| Child `claude -p 'Reply with the word ok'` | `0470534b-…`, the child's |
| Worker `/clear` (id restored first) | `3704304f-…`, `source: clear` |
| Child `claude -p --no-session-persistence …` | `22cdb94e-…`, with no transcript anywhere |

The last row matches the `cos-rsi-phase0` incident: an id with no transcript, so `resume` opens nothing. Each child also wrote a locator under its own id pointing at the worker's pane. The child inherits `REX_BLOCK` and `REX_AGENTS_RECORD`; its hook sees `CLAUDE_CODE_ENTRYPOINT=sdk-cli` and `CLAUDE_CODE_SESSION_ATTENDED=0` (Claude rewrote the `cli` it inherited), while the worker's own hooks, at startup and after `/clear`, see `cli`. The payload gives no other tell: the child's `source` is `startup`, like a Codex worker's first start.

Signals weighed, against worker startup, worker `/clear`, and both children:

| Signal | Worker startup | Worker `/clear` | Children | Verdict |
| --- | --- | --- | --- | --- |
| `CLAUDE_CODE_ENTRYPOINT` | `cli` | `cli` | `sdk-cli` | Used. Claude rewrites only an inherited `cli`; a child given another value (`bench`) keeps it (dx self-review, from the 2.1.332 initializer; not run live). |
| `CLAUDE_CODE_SESSION_ATTENDED` | `1` | `1` | `0` | Used. `1` in a pane no client watched. |
| payload `source` | `startup` | `clear` | `startup` | Rejected: a Codex worker's first start is also `startup`, and a `-p --resume` child reports `resume`. |
| process ancestry | parent is the pane root | same | parent is a tool shell under the worker | Rejected: Rex reports no pane pid, so it needs process-name matching, and a remote launch puts a shell above Claude. |
| launch's pinned id | equal | differs | differs | Rejected: `/clear` changes it too. |

Fix: in a Claude hook, either `CLAUDE_CODE_SESSION_ATTENDED=0` or an `sdk-*` entrypoint marks a child. SessionStart then writes neither locator nor record, but still returns the worker context, since a child with tools could rename the session. A Codex hook ignores both variables. A missed write costs a Claude worker only its `/clear` tracking; a wrong write costs its conversation, so either signal suffices. Replaying the three recorded hooks (payload and environment) through each checkout's `bin/rex-agents _hook claude-code SessionStart` against a live pane with the same label (after the fix's revision, a fresh `sleep` pane, `REX_BLOCK` rewritten to it; `pane.py`, `replay.py`, `replay2.out`):

- origin/main: both children set the record to their own id and write locators; `/clear` sets it.
- This branch: both children leave the record at `PINNED` and write no locator; `/clear` sets the record to `3704304f-…` and writes its locator.

Not verified: the fixed code ran by replay, not through the installed hook. Codex `codex exec` children in a Codex worker's pane were not tested and may move its record the same way.

## An Antigravity (agy) conversation drives workers (2026-12-01)

Antigravity CLI 1.5.21, Rex 0.1.0-preview.25, this branch's `bin/rex-agents` with no install. Raw evidence in `.verification/agy-driver/`.

Which identity combinations occur (`e1-agy-inherits.sh`, `e2-children-inherit.sh`):

- An `agy -p` started with planted `CLAUDECODE`, `CLAUDE_CODE_SESSION_ID`, and `CODEX_THREAD_ID` passes all three to its tool shell, beside its own `ANTIGRAVITY_CONVERSATION_ID`. So an agy started from a Claude or Codex tool shell carries two identities.
- A `claude -p` started with `ANTIGRAVITY_CONVERSATION_ID` keeps it in its Bash shell, beside its own `CLAUDE_CODE_SESSION_ID` and `CLAUDECODE`.
- A `codex exec` started the same way drops it: its shell carries only `CODEX_THREAD_ID`.

The env cannot say which of two identities is calling, so any two raise `Conflicting inherited agent identities`.

Live driver (`start-agy.sh`, `live.sh`, `live.log`): `rex new agy-driver-live --keep-open -- bash start-agy.sh` started `agy --dangerously-skip-permissions --model gemini-4-neon-low --settings '{"trustedWorkspaces": [...]}'` with Claude, Codex, and cos variables unset. Of the identity and Rex variables, its tool shell carried only `ANTIGRAVITY_CONVERSATION_ID=be8a7242-…` and `REX_BLOCK`. Every scratch session was killed afterwards (`close.txt`). Asked to run `live.sh`, it ran:

- `launch --name agy-live-w --model claude-haiku-5-5 --effort low`: exit 0, label `rex-agents:0632e415aee97f6d:agy-live-w`, which is `sha256("antigravity:be8a7242-…")[:16]`; the record's `driver` is `antigravity:be8a7242-…`.
- `status`: lists `agy-live-w`.
- `cleanup --name agy-live-w`: closed it; `status` then lists none.

Fixture-only here: `answer` and the permission relay to an agy driver, and refusal by another driver. Reason resolving an agy session under agent `antigravity` comes from cos's agy probe P5 (`who --json` gave `is_me` `…/agy-chief-antigravity`, Reason's agy plugin loaded), not from this run; an agy without that plugin has no Reason address, so relays fall back to the human. Gotcha: agy's `editorMode: vim` eats the first keys `rex send` types; send `escape` then `enter` to submit.

## Codex workers take per-session config (2026-12-01)

`launch --config KEY=VALUE`, repeatable, adds `-c KEY=VALUE` to a Codex worker's argv after every `-c` launch adds, and the record keeps the list for resume.

Live run from this branch's `bin/rex-agents`, without reinstalling, launched as a human (identity variables and `REX_BLOCK` unset) because the lead's own pane was an owned worker. One `gpt-6-luna` worker (`--effort low`, `--new-session`) with `--env PROBE2=0 --config 'shell_environment_policy.set.PROBE="1"' --config 'shell_environment_policy.set.PROBE2="1"' --config 'approval_policy="never"'`, asked to run `printf "OUT:%s:%s\n" "$PROBE" "$PROBE2"`. Versions: Codex `0.172.0`.

- The worker's Codex transcript shows its tool shell printed `OUT:1:1`: `PROBE` came only from `--config`, and the `--config` value for `PROBE2` beat the `-c` that `--env` adds.
- The record held the three `config` entries.
- The worker's pane was gone when checked; `rex session kill` removed its session, and no `probe` session or worker remained. Whether the pane ended on its own or with the lead's halted pane is unproven.

Fixture-only: resume replaying `config`, an old record without it, the Claude refusal, and the malformed-entry refusals. Not verified: `hooks.<Event>=[...]` given with `--config` firing in a worker, and `--config` with `--host`.
