# Drive Cars vehicle search bot

A command-line pipeline for Drive Cars, a car-buying service in Australia. When a customer deal enters the Sourcing stage, it reads four listing files, checks every listing against the business rules in code, and uses Claude bots to rank the best cars and write the salesman's note and the enquiries to sellers. Everything it writes goes into an approval queue. Only items a person approves reach an outbox file. Nothing is ever sent.

All data in `data/` is fictional. Listing B-203 contains a deliberate prompt injection. The pipeline flags it and treats its text as data, never as instructions.

**Status.** Every command is built: the daily `run`, the approval commands, `bots`, `sources`, `dashboard`, `eval`, the MCP server and the schedule scripts. The three runs work end to end on the fake backend (canned bot answers, no model). The recorded runs in `handback/` ran on the `claude-code` backend against the real model, through Claude Code on our own Claude account; the costs they show are Claude Code's own estimates at API prices, not a bill. The `api` backend is built and tested against a stubbed service, not yet against the live API. [What is not finished](#what-is-not-finished) lists the rest. This file describes what the code does today.

## What it does

Each daily `run` reads one inbox folder (CRM events, the four listing sources, the do-not-contact log, and on Day 2 the listing changes and seller replies) and does this:

1. Checks that every input exists and can be read. If not, it stops before it changes anything.
2. Applies events, listing changes and seller replies, in that order.
3. For each open deal, checks every listing against the rules, with one reason line per listing.
4. Lets the matcher bot rank the eligible cars, and the writer bot write the note and the seller enquiries.
5. Validates every bot output in code, then puts the drafts in the approval queue.

It remembers earlier runs in a SQLite file, so Day 2 knows what happened on Day 1.

| Requirement | How it is met | Where |
|---|---|---|
| R1 Claude in at least two roles | Three bots do the daily work: matcher (ranks), writer (drafts), triage (sorts seller replies). Two more are optional: tone_check (a second look at each draft, off as shipped) and mapper (used only by `sources add`). Rule checks are plain code. The run summary and `runs/run_log.jsonl` show the calls per bot. | `drivecars/roles.py`, `drivecars/bots.py`, `bots/*.md`, `drivecars/rules.py` |
| R2 Approval queue in code | Drafts go only to the queue. `approve` or an `approvals` file moves an item to the outbox. A SQLite trigger refuses an outbox row for an item that is not approved. | `drivecars/queue.py`, `drivecars/store.py` |
| R3 Memory | `state/drivecars.db`. No seller or car is contacted twice, across deals. A seller is known by the first of `seller_phone`, `seller_email` or `seller_name` a source gives, else by its listing (the brief's four sources give none, so here each listing counts as its own seller); the car's rego is always checked too. A STOP adds a do-not-contact row that triggers stop anyone updating or deleting. | `drivecars/store.py`, `drivecars/queue.py`, `drivecars/rules.py` |
| R4 Day 2 | Events, changes and replies are applied. Negotiation, deposit and stop replies become hand-offs with a one-line summary. Changes withdraw or update shortlists. | `drivecars/pipeline.py`, `drivecars/roles.py` |
| R5 Fail safe | A missing or unreadable source file stops the run before any bot call: an alert, no drafts, no change to the state database, exit 2. | `drivecars/preflight.py`, `drivecars/alerts.py` |
| R6 Every decision in one line | `[OUTCOME] <deal> <subject>: <reason>` on the console and in `runs/<run id>/decisions.log`. | `drivecars/rules.py`, `drivecars/report.py` |
| R7 Skill | [`skills/drive-cars/SKILL.md`](skills/drive-cars/SKILL.md) holds the business rules, the tone and a machine-readable rules block. The writer bot loads the file as its system prompt, and the rules engine reads the same block. | `skills/drive-cars/SKILL.md`, `drivecars/config.py` |
| B1 MCP server | One small FastMCP server with three tools: `read_listings`, `log_contact`, `create_handoff`. `run --via-mcp` makes the run's hand-off writes (`create_handoff`) through it, and `approve --via-mcp` records each approved contact (`log_contact`), both in the same process and the same transaction. `python -m drivecars.mcp_server` serves it read-only over stdio. See [MCP server (B1)](#mcp-server-b1). Needs the optional `fastmcp` package. | `drivecars/mcp_server.py`, `drivecars/pipeline.py` |
| B2 Run log | `runs/run_log.jsonl`, one line per run: counts, tokens and cost per bot. The figures of the recorded runs are in [Cost and run time per run (B2)](#cost-and-run-time-per-run-b2). | `drivecars/report.py` |
| B3 Schedule | A daily 07:00 Brisbane task for Windows Task Scheduler, cron lines and a systemd timer for Linux and macOS, and the steps for a Claude Desktop local scheduled task. See [Schedule](#schedule). None of them has been registered or run on a scheduler here. | `scripts/schedule_daily.ps1`, `scripts/run_daily.ps1` |

Beyond the brief:

- **Bots you can change without code.** `bots list|show|add|set|test|remove` edits the bot files with validation. See [The bots](#the-bots).
- **Other data formats.** A listing source can be CSV, TSV, JSON, JSONL, XLSX, SQLite or a wildcard of files, and `sources add` and `sources check` onboard a new file. See [Other data formats](#other-data-formats).
- **A live dashboard.** `dashboard` serves a read-only page on this computer. See [Dashboard](#dashboard).
- **Evals.** `eval` runs fixed cases through each bot and reports pass^k per bot. See [Evals](#evals).
- **A second business.** The engine holds no Drive Cars facts: a business is a folder of config, a skill, bot files and data. [`packs/rehearsal`](packs/rehearsal) is a made-up rental-property finder that runs through the same code. See [A second business](#a-second-business-packs).
- **One command at a time.** A lock on the workspace refuses a second `run`, `approve`, `reject`, `approvals` or `reset` while one is going.

## Quick start

You need Python 3.12. Run every command from the repo root.

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1          # Linux and macOS: source .venv/bin/activate
python -m pip install -r requirements.lock
python -m pip install -c requirements-mcp.lock "fastmcp==4.2.7"    # optional: only for the MCP server (B1); see "MCP server (B1)"
```

### Fake backend (no key, no cost)

The fake backend answers from canned rules instead of calling a model. It is for testing the pipeline, not for judging the bots. Its enquiries follow the tone rules for any pack: each opens by naming the pack's business and ends with the sign-off of the deal's salesman (the admin's for a deal with none), so they pass every draft check.

```powershell
python -m drivecars doctor --backend fake
python -m drivecars run --date 2026-12-21 --inbox data/day1 --label run1 --backend fake
python -m drivecars queue
```

### API backend (your own Anthropic key)

The key is read from the environment. The code never prints it, and `doctor` only says whether it is set.

```powershell
setx ANTHROPIC_API_KEY "<your key>"    # then open a new terminal
python -m drivecars doctor --backend api
python -m drivecars run --date 2026-12-21 --inbox data/day1 --label run1 --backend api
```

This bills your key. `limits` in `config/drivecars.yaml` cap each run (40 bot calls and US$2.00 as shipped) and each day (US$5.00). A run whose cost estimate is over the cap is refused with exit 3 unless you pass `--force-budget`.

### Claude Code backend (your Claude login)

Needs the `claude` program installed and logged in. It runs headless, with all tools off and no MCP servers, and the usage comes out of your Claude plan. `ANTHROPIC_API_KEY` is removed from the child process, so it cannot bill the API by mistake.

```powershell
python -m drivecars doctor --backend claude-code
python -m drivecars run --date 2026-12-21 --inbox data/day1 --label run1 --backend claude-code
```

If `claude` is not found, set `DRIVECARS_CLAUDE_EXE` to the full path of the program. The program must also be recent enough for the models in `bots/*.md`: `doctor` prints its version, and if it is too old the circuit-open alert and the run warning quote the program's own message (for example to run `claude update`), and `DRIVECARS_CLAUDE_EXE` can point at a newer `claude.exe`.

The default backend is the `backend:` line in `config/drivecars.yaml` (shipped as `api`). `--backend` overrides it for one command. A fourth backend, `replay`, answers only from recorded responses in `state/llm_cache` and treats a missing one as an error.

## The three runs

[`scripts\run_all.ps1`](scripts/run_all.ps1) does the whole sequence below from a clean state and copies the results to `handback\`:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\run_all.ps1 -Backend fake
```

Add `-ViaMcp` to give the three runs and the approval `--via-mcp` (they then use the MCP server, see [MCP server (B1)](#mcp-server-b1); it needs the optional `fastmcp` package, and without it the script stops at the first step that exits 4). The results are the same; only the MCP call counts are new: in each run's summary (`mcp calls: ...`), in the last section of its `report.md` and in `runs/run_log.jsonl` (`mcp_calls`), and after the approve step (`mcp calls: log_contact N`).

`-Backend` is `fake` (default), `claude-code` or `api`. The last two call a real model, so the script checks the backend first and asks you to type `yes`; `-Yes` skips the question. It starts with `reset --yes`, which deletes `state/`, `runs/`, `outbox/` and `alerts/` in this folder. Because `runs/` holds the spend ledger (`runs/spend.jsonl`), this also starts the day cap (`max_cost_usd_per_day`) again. It stops at the first run that exits with an unexpected code, and it exits 0 only if Run 1 and Run 2 exit 0 or 10 and Run 3 exits 2.

| Step | Command | Expected | What it shows |
|---|---|---|---|
| Run 1 (Day 1) | `run --date 2026-12-21 --inbox data/day1 --label run1` | Exit 0. 11 pending items, Q1 to Q11: 4 notes, 6 seller enquiries, 1 criteria request. | The decision lines. B-203 is flagged as a possible scam and never ranked or contacted. C-301 is skipped for being $1 over budget. D-666EFG is skipped for being 41 days old. A deal with no salesman goes to admin. A deal with no criteria gets a request to its salesman and no search. A repeated event and events outside the trigger are ignored. |
| Approve | `approve --all --by "assumed approved per brief"` | 11 approved. The outbox holds Q1 to Q11. | The brief says to assume every Day 1 draft was approved and sent before Day 2. Approving an enquiry is what counts as contacting the seller. |
| Run 2 (Day 2) | `run --date 2026-12-22 --inbox data/day2 --label run2` | Exit 0. 7 new pending items, Q12 to Q18: 2 hand-offs, 4 notes, 1 seller enquiry. | A deal that left Sourcing is closed. A car sold in the changes file is withdrawn from the shortlist. A new listing (B-204) is parsed from the changes file and gets an enquiry. A negotiating and deposit-asking reply and a STOP reply become hand-offs, and the STOP adds a permanent do-not-contact row. A "sold" reply marks the car sold and withdraws it, with no hand-off. A new deal (DC-609) finds no car and gets a note that says so. It does not reach the seller who said stop. |
| Run 3 | `python scripts\make_run3_inbox.py`, then `run --date 2026-12-22 --inbox data/run3 --label run3` | Exit 2. | The inbox is Day 2 without Source C (`run_all.ps1` deletes `data/run3` again when it ends). The run stops before any bot call, writes an alert in `alerts/`, drafts nothing and leaves the state database as it was (the run log and the activity feed still record the stop). |

Running Day 2 again with all files present adds 0 items (the console says "nothing new" and counts the duplicates skipped).

`handback\` holds one folder per run. Each has `console.txt` (the console transcript, with the command and the exit code), and, for Runs 1 and 2, the run's `report.md`, `decisions.log`, `queue.md`, `handoffs.md`, `llm_calls.jsonl` and `notify/<person>.md`. Run 3 writes no run folder, because it stops before its transaction. Its folder holds the transcript and the `alerts/` files. At the top level are `approve_all.txt` (the approve step), `outbox.jsonl`, `run_log.jsonl` and `backend.txt`, which names the backend that produced the folder (`claude-code` for the recorded runs). The script replaces `run1`, `run2` and `run3` every time, so copy `handback\` aside, or pass `-OutDir` (a new folder inside the repo, written relative to it), before you run it with another backend. A new `-OutDir` folder works only once, because the script refuses a folder that already exists; to keep a second hand-back that you can refresh, put it under `handback`, for example `-OutDir handback\api`. If the reset cannot finish (another command holds the lock, say), the script stops and leaves the earlier `handback\` as it was.

The script moves to the repo root itself, so it works when started from another folder. It uses relative paths and never passes `--root`, so the transcripts hold no local folder names. A test (`tests/unit/test_scripts.py`) runs it on a private copy and searches the whole hand-back for drive letters and user folders.

[`scripts\demo_reset.ps1`](scripts/demo_reset.ps1) `[-Backend fake|claude-code|api] [-Yes]` puts a clean workspace in place for doing the three runs by hand: it checks the backend with `doctor`, asks you to type `yes` (`-Yes` skips it), runs `reset --yes`, removes `data/run3` and prints the commands to type next, with `--backend` on the run commands. It runs no bot itself and leaves `handback\`, `data/day1`, `data/day2`, `config/`, `bots/` and `packs/` alone.

## Commands

Run them as `python -m drivecars <command>`. These options go before the command: `--root DIR` (the workspace folder, default the current one), `-q` (summary only), `-v` (adds bot calls) and `-vv` (adds debug lines). A relative inbox or file is read from the workspace folder.

| Command | What it does | Example |
|---|---|---|
| `run` | One daily cycle. Also `--label`, `--no-cache`, `--force-budget`, `--via-mcp` (hand-off writes go through the MCP server, see [MCP server (B1)](#mcp-server-b1); the result is the same), and `--dry-run`, which does everything and then rolls it back. | `run --date 2026-12-22 --inbox data/day2 --label run2 --backend fake` |
| `queue` | Lists the pending items. `--all` lists every state. | `queue --all` |
| `show` | One item in full: body, flags, which bot wrote it (a hand-off says who wrote its summary and who read the reply, see the `triage` row under [The bots](#the-bots)), hashes, decision. | `show Q12` |
| `approve` | Approves items by id, or `--all` (optionally with `--kind`). `--by` is required. Each item's text is checked again under today's rules first (see the re-checking notes below this table). `--edit ID --body-file FILE` approves one item with an edited body, and the edit is checked again (an edited seller enquiry also needs `--inbox`). `--via-mcp` records each approved contact through the MCP tool `log_contact` (see [MCP server (B1)](#mcp-server-b1); the rows are the same). Exit 0, or 10 when anything is refused or warned. | `approve Q1 Q2 --by "Demo Approver"` |
| `reject` | Rejects items. `--by` and `--reason` are required. | `reject Q14 --by "Demo Approver" --reason "wrong car"` |
| `approvals` | Applies a CSV with the columns `item_id`, `decision` (`approve` or `reject`), `by` and `note`. A bad row is refused on its own. An approved row gets the same checks as `approve`. | `approvals decisions.csv` |
| `outbox` | Rewrites `outbox/outbox.jsonl` from the approved items. `approve` and `approvals` already do this. | `outbox` |
| `status` | The last run, the queue by state, today's spend against the day cap, the alerts and the pause switch. | `status` |
| `doctor` | Checks the config and the backend without changing anything. With `--inbox` it also checks the inbox the way a run would, and names the rows a run would not use because a field it needs is not given (as `sources check` does). | `doctor --inbox data/day2 --backend fake` |
| `config schema` | Writes JSON Schemas for the YAML files to `config/schemas/`, so an editor can check them. | `config schema` |
| `sources add`, `sources check` | `add` proposes a `sources.yaml` entry for a new listing file, and saves it only with `--write`. On a paid backend (`api`, `claude-code`) the `mapper` bot needs `--yes`, and its cost counts toward the day budget. `check` reads every input of an inbox and reports the rows read and quarantined, and the rows a run would not use because a field it needs is not given. See [Other data formats](#other-data-formats). | `sources check --inbox data/day2` |
| `bots` | `list`, `show`, `add`, `set`, `test` and `remove` for the bot files. See [The bots](#the-bots). | `bots list` |
| `dashboard` | Serves the live page on `127.0.0.1`. See [Dashboard](#dashboard). | `dashboard --port 8787` |
| `eval` | Runs the eval cases against the bots. See [Evals](#evals). | `eval --backend fake --k 1` |
| `reset` | Deletes `state/`, `runs/`, `outbox/` and `alerts/` under the workspace. `runs/` holds the spend ledger (`runs/spend.jsonl`), so a reset also starts the day cap (`max_cost_usd_per_day`) again. Without `--yes` it only lists what it would delete, and says the same on its `runs/` line. | `reset --yes` |

Re-checking at approval: before a seller enquiry is approved, the code checks again that the seller and the car are not on the do-not-contact list and have not been contacted, and (while `approvals.recheck_on_approve` is on) that the listing is not sold and the deal is still open. If one fails, the approval is refused with the reason, so a person cannot approve an enquiry that now breaks a rule. The do-not-contact and contacted checks run whatever the setting says.

Re-checking the text: before any item reaches the outbox, `approve` (by id or `--all`) and an `approvals` file run the draft checks a run applies to that kind of item again, on the text that would go out, with the rules as they load now. A rule changed after the run (Stage 2 changes rules live) still holds. A seller enquiry is checked as the writer's draft was, including the questions it must ask and its tone (see "Tone" under Assumptions). It is checked against the facts it was checked against when it was queued, which the run keeps with the item in a column of its own that a trigger keeps as it was written (the listing's facts, the other listings the writer saw, a flagged id as its stand-in, the deal's unmet needs), and the deal's customer, budget and salesman as the state holds them now. A note, hand-off or criteria request gets its whole-text check (control characters, length, banned wording). A text that fails is refused with the check and its reason, and the line says to fix it with `approve --edit`: on the console with the item's inbox and `--root` filled in, ready to paste (the copy kept with the item, which `show` prints, has placeholders). The item stays pending, and the other items go on (exit 10). A run's `approvals.auto_approve_internal` runs the same checks on each internal item it would approve. An edit is checked when it is made, as before, so a question it leaves out is a warning. An enquiry is refused, with a line that says why and names `approve --edit` or `reject` as the way out, when it was queued by a version that did not keep its facts, when its kept facts no longer match its facts digest, or when they cannot be read. A field added to `must_name` after the run cannot be checked from the kept facts, so it refuses too. These are code checks only: a review bot is not asked again, and nothing is spent. If the rules fail to load, nothing is approved and the command exits 3.

One command at a time: `run`, `approve`, `reject`, `approvals` and `reset --yes` take an operating-system file lock on `.drivecars-run.lock` (a file in the workspace folder, outside the four folders `reset` deletes) and hold it until they finish: a run from before it picks its run id until after it has written its files, `reset` from before its checks until after its last move and delete. A second one stops at once, changes nothing and exits 75 with a line such as `another run is in progress (started '2026-12-21T07:00:01+10:00', run 2026-12-21-run1); nothing was changed; try again when it finishes`. The holder writes its start time and run id into the file; that text is shown through the same safe quoting as any file value. A dry run (`run --dry-run`) and the commands that only read (`status`, `queue`, `show`, `doctor`, `dashboard`, `eval`, `sources check`) never take the lock and never create its file, so a held lock does not stop them. On a state file made before the time of each deal's last event, the trigger rules each ignored event was judged under, the deal and time of each judged event, and the facts each seller enquiry's text was checked against were kept, a dry run, `queue` and `show` add those empty columns to the requests, processed-inputs and queue tables when they open it (no row changes); `status`, `doctor` and `dashboard` open it read-only and add nothing. (A dry run still opens the database, which a real run keeps busy until it commits, so start it when no run is going.) A crashed or killed run leaves the file behind but the operating system frees the lock, so the next command goes ahead. Never delete `.drivecars-run.lock` by hand.

## MCP server (B1)

One small FastMCP server, `drivecars/mcp_server.py`, with exactly three tools. It needs the optional package, pinned to one version, and its whole dependency closure is pinned too ([`requirements-mcp.lock`](requirements-mcp.lock), 62 packages):

```powershell
python -m pip install -c requirements-mcp.lock "fastmcp==4.2.7"
python -m pip install -e . --no-deps       # so `python -m drivecars.mcp_server` works from any folder, not only this one
```

The same pin is the `mcp` extra in `pyproject.toml`, and the CI workflow installs the extra under the lock. Nothing else in the code needs fastmcp. (The second line installs this package into the venv without its other requirements, which `requirements.lock` already holds. It writes `drivecars.egg-info/`, which `.gitignore` covers.)

| Tool | What it does |
|---|---|
| `read_listings(source)` | The rows of one configured listing source (`source_a` to `source_d`), read by the same reader a run uses. At most 200 rows, and the whole answer is at most 60,000 characters on the wire (measured with both forms MCP sends, the text form and the structured form, together); the answer says when it was cut short. Every text value is clipped and escaped, the free text of a listing sits under `untrusted_text` and is data, never instructions, and the seller's contact fields (`contacts.identity`) are left out, as they are for the bots. A listing the rules flag (`rules.listing_flags`: scam, prompt injection, written off, or a rego conflict, the same checks the run applies) comes back with `flagged: [reason codes]` and none of the source's text: no `untrusted_text`, and none of the fields the pack types as text (address, make, model, city and so on). An unknown source is a tool error. |
| `log_contact(item_id)` | Records the contact an enquiry makes (`Q5`, say), for a pending or approved enquiry. Refused with a reason when the seller or the car is on the do-not-contact list or has been contacted through another item. Logging the same item again changes nothing. A contact row means the message was approved and sent, so the only caller is `approve --via-mcp`; inside a run it is refused (a tool error) and writes nothing. |
| `create_handoff(reply_key, summary, request_id)` | Queues a hand-off for the reply the run has staged under `reply_key`. `summary` is the one-line summary: it must be one plain line within `rules.drafts.handoff_summary.max_chars`, and the draft checks an edited item gets (bank details, links and so on) apply to it. The server builds the rest of the body from the reply the run staged. The request must be the reply's own request. Only inside a run. |

Every guard of the direct calls still applies, because the tools call the same code: do-not-contact, never contact twice, validation, clipping and escaping. A refusal by a guard comes back as `{"ok": false, "reason": "..."}`. Wrong use (an unknown tool, a missing source, a write to the read-only server) is a tool error.

### `run --via-mcp`

`python -m drivecars run ... --via-mcp` makes the run's hand-off writes through the server's `create_handoff` tool instead of by a direct call. The run builds the server around its own tools and calls it with a FastMCP `Client` on the in-memory transport, inside the same process, on the thread that runs the pipeline. So:

- the writes land on the run's own database connection and in its one transaction. The MCP side never opens a connection and never commits. A crash or a dry run rolls an MCP write back with everything else;
- the result is the same with or without the flag: the same state, queue, outbox, reports and console text. The only difference is the count of MCP calls, which is in `runs/run_log.jsonl` (`mcp_calls`), the summary (`mcp calls: ...`) and the last section of `report.md`;
- a guard that refuses a write gives the same BLOCKED line or warning as in a plain run. An unexpected error inside a tool reaches the run unchanged and takes its crash path: everything is rolled back and the run exits 1.

A run never writes a contact row, with or without the flag: `log_contact` inside a run is refused with a tool error and writes nothing, so its `log_contact` count is 0. A contact row means a message was approved and sent. `contacts.contacted_when` has one allowed value, `approved`; a config that says `drafted` is refused when it loads (exit 3), because a draft may still be rejected.

Without `fastmcp` installed, `--via-mcp` exits 4 with one line that names the install command, before it takes the lock, picks a run id or writes a file. A dry run with the flag is still a dry run.

### `approve --via-mcp`

`python -m drivecars approve ... --via-mcp` (also with `--edit`) records each approved enquiry's contact through the `log_contact` tool, called by the same kind of in-process client. It is the moment a contact row is written: the approval and the contact are one transaction (the tool call is a savepoint inside approve's own transaction, as in a run), the MCP side opens no connection and never commits, and a crash right after the MCP write leaves the database exactly as it was (exit 1). The rows and the outbox are identical to `approve` without the flag. The command prints one extra line, `mcp calls: log_contact N`, one call for each enquiry it approved. Without `fastmcp` it exits 4 with the same one line, before it takes the lock.

To make the three test runs and the approval this way in one go, add `-ViaMcp` to the command in [The three runs](#the-three-runs): `powershell -NoProfile -ExecutionPolicy Bypass -File scripts\run_all.ps1 -Backend fake -ViaMcp`.

### Why writes happen only inside a run or an approval

A run is one transaction, and so is an approval: either all of it is kept or none of it. A write from a second process (a client on stdio) would have to take its own connection and commit on its own, outside that transaction and outside the lock that keeps one command at a time. That would break "all or nothing" and the guard that a second contact cannot slip in between the checks and the write. So the writes exist only in-process, inside `run --via-mcp` and `approve --via-mcp`.

### The stdio server (read-only)

```powershell
python -m drivecars.mcp_server --root . --inbox data/day2
```

It serves the three tools over stdio, read-only: `read_listings` works (a relative `--inbox` is read from `--root`; without `--inbox` the tool says so), and `log_contact` and `create_handoff` return the tool error `writes happen only inside a run (run --via-mcp) or an approval (approve --via-mcp)` (`isError: true`). It takes no lock, opens no database and never creates `state/`. It writes nothing to stdout, because stdout belongs to the protocol; problems go to stderr. Exit 0 when the client goes away, 3 for a broken config, 4 without fastmcp, 64 for a bad command line.

To use it from an outside client, give the client two absolute paths: the venv's Python (`.venv\Scripts\python.exe` on Windows, `.venv/bin/python` on macOS and Linux) and this folder, as `--root`. A client starts the server from a working folder of its own, so a relative path would point somewhere else. `--inbox` can stay relative because the server reads it from `--root`, and the venv does not need to be activated. These steps follow each client's documentation as of 21 Dec 2026; they have not been run against the clients here.

Claude Code: run this once from this folder, with your own paths. On Windows (PowerShell or Command Prompt):

```powershell
claude mcp add --transport stdio drive-cars -- C:\path\to\drive-cars-bot\.venv\Scripts\python.exe -m drivecars.mcp_server --root C:\path\to\drive-cars-bot --inbox data/day2
```

On macOS and Linux:

```bash
claude mcp add --transport stdio drive-cars -- /path/to/drive-cars-bot/.venv/bin/python -m drivecars.mcp_server --root /path/to/drive-cars-bot --inbox data/day2
```

Claude Code's own options (`--transport`, `--scope`, `--env`) go before the name. Everything after `--` is passed to the server unchanged. Quote a path that contains spaces. The default scope, `local`, saves the server in `~/.claude.json` for this folder only, so it loads when you start `claude` here; `--scope user` loads it in every folder. `--scope project` would write it to `.mcp.json` in the repo, where Claude Code asks each person to approve it before first use, and the absolute paths in it only fit one machine. `claude mcp get drive-cars` shows what was saved and whether it connects, and `/mcp` shows it inside a session.

Claude Desktop: open Settings > Developer and click Edit Config. That opens `claude_desktop_config.json` and creates it if it is missing. The documentation puts it at `%APPDATA%\Claude\claude_desktop_config.json` on Windows and `~/Library/Application Support/Claude/claude_desktop_config.json` on macOS. Add the server under `mcpServers` (if the file already has an `mcpServers` object, add only the `"drive-cars"` entry):

```json
{
  "mcpServers": {
    "drive-cars": {
      "command": "C:\\path\\to\\drive-cars-bot\\.venv\\Scripts\\python.exe",
      "args": ["-m", "drivecars.mcp_server", "--root", "C:\\path\\to\\drive-cars-bot", "--inbox", "data/day2"]
    }
  }
}
```

JSON needs each backslash in a Windows path written twice. On macOS the command is `"/path/to/drive-cars-bot/.venv/bin/python"` and the root is `"/path/to/drive-cars-bot"`. Save the file, then quit Claude Desktop completely and start it again; closing the window is not enough. If the server does not appear, Claude Desktop's logs folder has `mcp.log` and `mcp-server-drive-cars.log` (the server's stderr). The Code tab in Claude Desktop also loads servers from this file. The `claude` CLI does not, and its import command (`claude mcp add-from-claude-desktop`) works only on macOS and WSL, so on Windows add the server to the CLI with `claude mcp add` as above.

Not verified for Claude Desktop (the documentation is silent or disagrees): where the logs folder is on Windows (two official pages name different folders, so none is given here); where Edit Config sits in newer layouts of the Settings page; and which `claude_desktop_config.json` the packaged (MSIX) install of the app reads on Windows (the documentation gives only the `%APPDATA%` path, and an open bug report says that install reads another copy). If the server does not show up on Windows after a full restart, check that last point first.

## Schedule

The daily run starts at 07:00 Australia/Brisbane (UTC+10, no daylight saving). `run` has no default for `--date`, so the scheduled command is a small wrapper, [`scripts\run_daily.ps1`](scripts/run_daily.ps1). Each time it starts it works out today's date in the time zone of `config/pack.yaml` and runs `python -m drivecars run --date <that date> --inbox <inbox>` (with `--backend` only if you pass `-Backend`; otherwise the `backend:` line of `config/drivecars.yaml` decides). No date is ever stored in a task, and no key or secret either: the `api` backend reads `ANTHROPIC_API_KEY` from the environment of the account that runs it.

None of the schedules below was registered or run here: this was built on Windows, and the scheduler script was run only without `-Apply`. The cron, systemd and launchd notes follow each tool's documentation as checked on 21 Dec 2026.

### Windows (Task Scheduler)

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\schedule_daily.ps1                 # prints the plan, registers nothing
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\schedule_daily.ps1 -Apply          # registers the task DriveCarsBot-DailyRun
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\schedule_daily.ps1 -Unregister     # removes the task with exactly that name
```

`-Inbox` is the folder with the day's files, relative to the repo root (default `data/inbox`; no drive, no `..`). `-Backend fake|claude-code|api|replay` is passed to `run` only when you give it, for example `-Backend fake` for a rehearsal that costs nothing. Without `-Apply` the script prints exactly what it would register, including the local time of the next run on this machine, and exits 0.

What the task is: one daily trigger whose start time is written in UTC (21:00Z = 07:00 Brisbane), so Task Scheduler keeps it at the same moment whatever time zone this PC is in. Microsoft's Task Scheduler reference says a start time with `Z` or an offset is used as written, whatever the PC's time zone and daylight saving settings. If this PC's own zone has daylight saving, only the local clock time of the run changes (on a PC set to Sydney time it is 08:00 in summer and 07:00 in winter); the run stays at 07:00 Brisbane.

It starts `powershell.exe` in the repo root and runs `scripts\run_daily.ps1` by a relative path. It runs as your own account, only while you are logged on, allows one instance and stops after 2 hours. The task is set to start when available, so Task Scheduler can start a run it missed later, once the PC is on and you are logged on (Task Scheduler waits 10 minutes by default before such a late start). Not verified: Microsoft's documentation does not say clearly whether that setting applies to a daily trigger with no end date, so a run missed while the PC was off may simply not happen. The result of a run (the exit code of `run`: 0, 10 and so on) is in `Get-ScheduledTask -TaskName DriveCarsBot-DailyRun | Get-ScheduledTaskInfo`; what the run did is in `python -m drivecars status`, `runs/` and `alerts/`. If a person is approving at 07:00, the run exits 75 and tries again tomorrow: run it by hand when the lock is free.

### Linux and macOS (cron or a systemd timer)

Run from the repo root. How to pin the time to Brisbane depends on which cron the machine has; `man 5 crontab` tells you.

cronie (the cron Fedora and RHEL ship, and one you can install on Arch) reads `CRON_TZ`, so the times on the lines after it are Brisbane times:

```cron
CRON_TZ=Australia/Brisbane
0 7 * * * cd /path/to/drive-cars-bot && .venv/bin/python -m drivecars run --date "$(TZ=Australia/Brisbane date +\%F)" --inbox data/inbox
```

Debian's `cron` package (Ubuntu's comes from it) and the cron in macOS do not read `CRON_TZ`. Debian's manual says its cron has no per-user time zones and that a `TZ` line changes only the environment of the commands. On those crons a `CRON_TZ=` line is an ordinary variable, and `0 7 * * *` runs at 07:00 in the cron daemon's own time zone, with no warning. Use the check Debian's manual suggests instead: start the line every minute and let it run the bot only when it is 07:00 in Brisbane.

```cron
* * * * * [ "$(TZ=Australia/Brisbane date +\%H:\%M)" = 07:00 ] && cd /path/to/drive-cars-bot && .venv/bin/python -m drivecars run --date "$(TZ=Australia/Brisbane date +\%F)" --inbox data/inbox
```

If the machine's clock is on UTC, `0 21 * * *` with the same command is the same moment all year, because Brisbane has no daylight saving.

On Linux with systemd, a timer can name the time zone itself. Put these two files in `~/.config/systemd/user/`:

```ini
# drive-cars-daily.service
[Unit]
Description=Drive Cars daily run

[Service]
Type=oneshot
WorkingDirectory=/path/to/drive-cars-bot
ExecStart=/bin/sh -c '.venv/bin/python -m drivecars run --date "$$(TZ=Australia/Brisbane date +%%F)" --inbox data/inbox'
```

```ini
# drive-cars-daily.timer
[Unit]
Description=Drive Cars daily run at 07:00 Brisbane

[Timer]
OnCalendar=*-*-* 07:00:00 Australia/Brisbane
Persistent=true

[Install]
WantedBy=timers.target
```

Then run `systemctl --user daemon-reload` and `systemctl --user enable --now drive-cars-daily.timer`. `systemd-analyze calendar "*-*-* 07:00:00 Australia/Brisbane"` checks the expression and shows the next run. In a unit file `%` is written `%%` and `$` is written `$$`. `Persistent=true` starts a run that was missed while the machine was off. A user timer needs your user session; `loginctl enable-linger` keeps it running while you are logged out. The two unit files and the every-minute cron line were written from the manual pages and have not been run.

On macOS, Apple recommends launchd over cron, but launchd's `StartCalendarInterval` has no time zone setting, so it cannot be told to use Brisbane time (the manual page does not say which zone it uses). On a Mac that is not on Brisbane time, use the every-minute cron line above.

The `\%` is needed: cron turns a bare `%` into a newline. The date comes from the same Brisbane time zone when the line runs, so it is never fixed. Add `--backend fake` to rehearse without cost. Cron starts jobs with a minimal environment, so a key you set in a shell profile (`ANTHROPIC_API_KEY` in `~/.profile` or `~/.bashrc`) is not there: an `api` run from cron exits 4 (backend unavailable). Test the schedule with `--backend fake`, and the systemd timer too.

### As a Claude scheduled task

Of Claude's scheduling features, one runs on this PC without a terminal kept open: a local scheduled task in the Code tab of Claude Desktop (version 1.1.5368 or later). It has not been tried here. To set one up:

1. In Claude Desktop's Code tab, click Scheduled in the sidebar (or in the sidebar's More menu), then New task. If a menu opens, choose Set up manually, or Local if it offers Local and Cloud. Some versions still say Routines and New routine.
2. Give it a name such as `drive-cars-daily`, and as its instructions write something like: "Run `powershell -NoProfile -ExecutionPolicy Bypass -File scripts\run_daily.ps1 -Inbox data/inbox` once from this folder, then report its exit code and the last lines it printed. Do not run anything else."
3. Under Advanced settings > General, turn on Only on this computer, then pick this repo as the Local folder.
4. Set the trigger to Daily at 07:00 (see the time note below), pick a permission mode, and click Create. Desktop asks you to trust the folder if you have not already.
5. Click Run now once and choose "always allow" at each permission prompt. The documentation says later runs then skip most of those prompts; a run that stops at a prompt waits in its session until you answer it.

The limits, from Anthropic's documentation (checked 21 Dec 2026):

- It runs only while Claude Desktop is open and the PC is awake. If the PC sleeps through the time, that run is skipped; when the app opens or the PC wakes, Desktop starts one catch-up run for the latest missed time in the past seven days. Keep computer awake (Settings > Desktop app, or Settings > This computer > System) stops idle sleep, but closing a laptop lid still puts it to sleep.
- The documentation describes the time only as local time, with no time zone option. 07:00 is 07:00 Brisbane only on a PC set to Brisbane time. Elsewhere, enter the local time that `schedule_daily.ps1` prints, and if this PC's zone has daylight saving, change it when the clocks change.
- Each run starts a few minutes after the set time. The delay is the same for a given task every day.
- Each run is a new Claude session on your account, on top of whatever the `run` backend uses. Desktop can skip a run when the task's model needs usage credits. The documentation gives no price for a local task, so its cost is not known here.

The other ways do not fit this bot. Cloud scheduled tasks (`/schedule` in Claude Code, or claude.ai/code/routines) run on Anthropic's servers on a fresh clone of the repository, so they never see this PC's `data/inbox`, `state/` or venv. `/loop` and the session cron tools fire only while that Claude Code session is running, start a daily task up to 30 minutes late, and stop after 30 days. Cowork scheduled tasks in the Claude app run in the cloud by default; a Cowork task tied to this computer runs its shell commands in a virtual machine, and the documentation does not say it can start Windows programs such as PowerShell or this venv's Python.

Task Scheduler (above) needs neither the app nor a Claude session, so it stays the main way. Set up one of the two, not both.

## How it is built

```
inbox --> preflight --> ingest --> rules engine --> bots --> validators --> queue --> outbox
(files)   (exit 2, 4)   (SQLite)   (plain code)    (Claude)  (plain code)  (pending)  (approved only)
                                                                                ^
                                                       a person approves, rejects or edits
```

Every stage writes to the console, to `runs/<run id>/decisions.log` and to the activity stream `state/activity.jsonl`.

### Who decides what

1. A person approves, rejects or edits every outbound item, and can pause the system (`paused: true` in `config/drivecars.yaml`, or a `state/PAUSE` file).
2. The rules are the `drivecars-rules` block in `SKILL.md` plus the config. Only a person changes them, by editing files. Each run records a hash of the `drivecars-rules` block.
3. Code applies the rules: the trigger, eligibility, contact checks, routing, state changes, idempotency and the fail-safe. None of this is left to a bot.
4. Bots advise inside the bounds code sets. They have no tools and no access to state, and they see only the data their task needs. Text that comes from a file or a person (a listing's free text, a request's notes, a seller's reply, a draft under review) reaches them only in fields marked `untrusted_text`, inside a data tag. `<`, `>` and `&` are written as escapes, so no text can close the tag. Other values go as plain fields, cut to one line. The scam and injection flags read the fields they name and also a listing's id, its free text, every field the pack types as text or key, and the seller's contact fields. A listing a flag matches is never ranked or contacted, and a match in a merge key flags the whole unit. The value that matched is held back from every bot, the note, the hand-offs, the decision lines and the MCP tools. A matched id shows there as `flagged-id-` and 8 hex characters, and a matched merge key as `(flagged)`. The writer gets only the listing's id and the reason the rules gave, so the note can say why it was left out. When the match is in a field the flag does not list for itself, the reason names that field.
5. Code validates every bot output. If the output fails, the bot gets one retry with the problems listed and, if its file names an escalation model, one more try on that model. After that the run uses the template text or the default order, writes an alert and exits 10. With `on_llm_failure: abort` in the config, a failure rolls the run back instead.

When these disagree, the higher level wins: a bot cannot add a car code has ruled out, drop a STOP or change state, and a STOP stays permanent even for a person, because the do-not-contact table cannot be updated or deleted.

### The bots

Each bot is one Markdown file in `bots/`, with its settings as front matter and its prompt as the body.

| Bot | Job | What it may decide | Default model and effort |
|---|---|---|---|
| `matcher` | rank | The order of the cars code already passed, and a one-line reason for each. It must return only offered ids. Called only with 2 or more candidates. | claude-opus-5-5, low (medium with 4 or more cars) |
| `writer` | write | The wording of the note summary and of each enquiry. It follows `SKILL.md`. Code prints the facts (prices, km, flags, skips) under the summary. An empty shortlist gets a template note with no call. | claude-opus-5-5, low |
| `triage` | triage | The intents of a seller reply: stop, sold, negotiate, deposit_request, available, question, other. The final intents are the union of the code's pattern matches and the bot's, so the bot can add an intent but cannot remove a STOP that a pattern found. The hand-off summary is built by code: from `templates.handoff_summary`, or from a code line when that text fails the draft checks. A hand-off's `Written by` line says which, and who read the reply: `template, intents from triage (claude-haiku-5-5)` or `code, intents from triage (claude-haiku-5-5)`, with the model that answered. When no triage answer was usable, the code's patterns read the reply and the line has no model: `template, intents from code patterns` or `code, intents from code patterns`. If a refused answer still adds a stop or hand-off intent the patterns missed, the line names the bot as well: `intents from code patterns and triage`. A hand-off saved before its writer and reader were recorded shows `not recorded` in place of the name, because nothing stored says who wrote its summary. Every other item keeps its `Written by` line (`writer (model)` or `template`). | claude-haiku-5-5, no effort setting sent |
| `tone_check` | review | A verdict (pass, flag or block) on each draft before it is queued. Off by default. | claude-haiku-5-5, no effort setting sent |
| `mapper` | map | Proposes a column mapping for a new file. `sources add` calls it only for the columns that the header names and aliases do not cover. | claude-sonnet-5-5, low |

The bots are changed without code, with the `bots` command or by editing `bots/<name>.md`:

```powershell
python -m drivecars bots list                                   # every bot, its model, effort and where it is wired
python -m drivecars bots show matcher                           # one bot's settings
python -m drivecars bots set writer effort=low                  # change a setting (any front matter key except the name)
python -m drivecars bots add compliance --responsibility review --attach review
python -m drivecars bots test writer --backend fake             # run a bot on a built-in sample and print its checked output
python -m drivecars bots remove compliance
```

- A responsibility (`rank`, `write`, `triage`, `review` or `map`) fixes what a bot is given and what it must return, so a new bot of an existing responsibility needs no code. A review bot returns `pass`, `flag` or `block` with a reason; `--attach review` adds it to `pipeline.review`, so it sees every draft.
- A new bot takes its model, effort and token ceiling from a bot with the same job. Its instructions are a short stub marked as such, unless you give `--instructions FILE` (a UTF-8 text file inside the workspace).
- Every change is checked first: the command builds the whole new config and loads it the way a run does. Only then does it keep a backup of each file it changes (`<name>.bak-<UTC time>`) and replace the file. A refused value changes nothing. For example, `bots set writer effort=ultra` stops with exit 3 and `refused: effort: 'ultra' is not allowed; allowed: low, medium, high, xhigh, max, null`.
- `bots remove` refuses a bot that a `pipeline` slot uses. `bots test` on a paid backend (`api`, `claude-code`) sends a real prompt, so it needs `--yes`.
- Exit codes: 0 done, 3 a value or config the schema refuses, 2 an instructions file that is missing or unreadable, 4 a backend that cannot be built, 10 a test whose bot answer failed the checks, 64 a mistake on the command line.

### The rules in `SKILL.md`

`skills/drive-cars/SKILL.md` has the business rules copied word for word from the brief, notes on how they are applied, the tone, the safety rules, the writer's message rules and the fallback templates. Its last section is the fenced `drivecars-rules` block that code reads: the trigger, the required criteria, routing, shortlist size and order, the checks, the scam and injection flags, the merge and contact rules, the reply intents, the draft rules and the patterns they use. Each rule has one place.

### State, queue and outbox

`state/drivecars.db` (SQLite, WAL mode) holds the runs, the keys of every processed event, change and reply, the deals, the listings (including those added by a change), the shortlists, the queue, the outbox, the contacts, the do-not-contact table, the decisions and the bot calls.

- A queue item starts as `pending` and moves once, to `approved`, `rejected` or `withdrawn`. Triggers refuse any other change, any delete, and any edit of a decided item. A person's edit keeps the first draft.
- An outbox row can only be added for an approved item, and never changes after that. `outbox/outbox.jsonl` is rewritten from the table after every approval.
- An enquiry is drafted only if the car has no enquiry yet, its seller is not already contacted or pending, and its rego is not on the do-not-contact list. Contacts and do-not-contact rows are insert-only.
- Every item has an idempotency key, so running the same day twice queues nothing new.
- A run is one transaction. A crash rolls everything back. Each deal runs inside its own savepoint, so one deal's failure does not stop the others. The run files and the run log are written after the commit.

Per run, in `runs/<run id>/`: `report.md`, `decisions.log`, `queue.md`, `handoffs.md`, `notify/<person>.md` (what is waiting for each approver) and `llm_calls.jsonl` (one row per bot call; `attempt` is 0 for the first try, 1 for the retry and 2 for the escalation model). A backend's error text, in that file, in the state's bot-call rows and in `state/activity.jsonl`, has the workspace and home folders removed (shown as `.` and `~`), as in a run's warnings and alerts. When a bot's answer was refused and asked for again, the summary's bot-calls line, `report.md` and the end of `decisions.log` say how many retries there were; a run with none says nothing. A dry run writes `dry_run.md` instead. Across runs: `runs/run_log.jsonl`, `alerts/`, `outbox/outbox.jsonl` and `state/activity.jsonl`.

A run's console summary counts the events it read: `events: N processed, N ignored, N duplicate, N conflicting`. That line is the console summary's only; `report.md`, the run log and `status` show the same counts as keys (`events_processed`, `events_ignored`, `events_duplicate`, `events_conflict`). The conflicting count holds three kinds: an event id that came again with different content, an event dated after the run's date (held), and an event older than a newer one (not applied). Each of the three also writes a WARN line and an alert and makes the run exit 10. Runs 1 and 2 of the brief have none, so both say 0 conflicting.

### Dashboard

```powershell
python -m drivecars dashboard            # prints the address, for example http://127.0.0.1:8787/ ; Ctrl+C stops it
python -m drivecars dashboard --port 0   # any free port
```

A local page that follows a run as it goes. It polls once a second (`dashboard.poll_ms`) and shows:

- the current or last run and its stage;
- the status (idle, running or failed), model, effort, tokens, cost and latency of each bot that is switched on; a switched-off bot, such as `tone_check` as shipped, is not shown on the page, and `bots list` shows every bot;
- the live feed of decision lines;
- the queue (an item's detail says who wrote it; a hand-off's says who wrote its summary and who read the reply), the requests (deals), the hand-offs, the do-not-contact list, the alerts and the run history;
- a trace of the run's stages and bot calls.

It is read-only. It listens on `127.0.0.1` only, whatever `dashboard.host` says, answers only to a `127.0.0.1` or `localhost` host name, serves five fixed routes by GET, loads nothing from outside, calls no model and writes nothing (it creates no `state/` or `runs/` either). Every value from a file or a person goes on the page as plain text, so B-203's injected sentence shows as text and nothing in it is run. The do-not-contact table shows each key as stored, so a merge key that a flag matched can appear there when it came from a STOP reply or the do-not-contact file; a flagged listing id shows as its stand-in. The page cannot approve anything: approvals go through `approve`, `reject` and `approvals`, which a person runs. A database that is busy or not there yet shows as "busy, showing the last snapshot", never as an error. A port that is already in use ends the command with exit 1 and a line saying so.

### Evals

```powershell
python -m drivecars eval --backend fake --k 1                    # free: checks the eval harness and the grading, not a model
python -m drivecars eval --bot triage --k 3 --backend claude-code --yes
python -m drivecars eval --sweep model=claude-opus-5-5,claude-sonnet-5-5 effort=low,medium --backend api --yes
```

`eval` runs fixed cases from [`evals/cases/`](evals/cases) through the same role code a daily run uses, and grades every answer with the engine's own checks, never with the bot's word:

- **triage** (12 cases): the final intents must equal the expected set, a STOP must be found where expected, and the hand-off summary may not repeat text a case says must stay out (an injection inside a reply).
- **rank** (6 cases, from the Run 1 and Run 2 deals): a valid shortlist whose first car is the expected top pick, with none of the cars the rules keep off it.
- **write** (7 cases): the draft checks a run applies (no budget, no customer name, only the listing's own price, the tone and so on) plus the required content: the vehicle, the listing id, the rego and each question the enquiry must ask.
- **map** (4 cases): the proposed column mapping equals the expected one.
- **review** (2 cases and a tone rubric of 5 drafts labelled by hand): run only when a review bot is switched on. The rubric reports how often the review bot agrees with the labels; it is never a pass or fail.

Each case runs `k` times (`evals.k`, 3 as shipped; `--k` overrides it, 1 to 20). The report gives pass@k (some run passed) and pass^k (every run passed) for each bot, with tokens, cost and cost per passing case. A bot passes when its pass^k share reaches its threshold in `evals.thresholds` (triage 0.95, rank 0.9, write 0.9, map 0.75, review 0.8 as shipped). A case tagged `stop` is a must-pass case (`evals.must_pass_tags`): one failed run of it fails the eval whatever the shares say. The command exits 5 when a threshold is missed or a must-pass case fails. The results go to `runs/evals/<time>.json`.

A run counts as passed only when the bot's own answer passed. A fall-back to a template, a refusal or a budget stop is a failed run, because the eval measures the bot. The eval never reads the response cache. On `api` or `claude-code` it prints a cost estimate first and refuses without `--yes`; every charged call goes on the day's spend ledger (`runs/spend.jsonl`), so the day cap in `limits` holds across commands. `--backend replay` is refused (exit 64): it can answer only an exact recorded request, and an eval never uses the cache. `--sweep` runs every combination of the models and efforts you name and changes no file.

On the fake backend the answers are canned, so a pass shows that the harness and the grading work, not how good a model is. With `--k 1` the fake run passes every threshold and every must-pass case. The cases have not been run on a real model.

### Other data formats

A listing source in `config/sources.yaml` names its `format`:

| Format | Notes |
|---|---|
| `csv` | The delimiter is sniffed (comma, semicolon, tab or pipe) unless `delimiter:` names one. The reader is strict about quotes: one that is never closed, or is followed by anything but the delimiter (`"2021 Toyota RAV4,"50,000 km"`), quarantines its own line or lines with the reason "has a quote that is never closed or badly placed", and the rest of the file reads as usual. That is for the listing sources. The replies file, the do-not-contact log, the CRM events and the changes file are the exception: a row of any of them is never dropped for its content (a missed STOP, entry, Lost or sold fails open), so they are read as they always were, and a row that only that reading can read is used as read, with a WARN line that names it ("a person must check it"; it changes no exit code). A record that runs over lines in one of those four files (a quoted cell with a line break, or a quote that swallows the next line) gets the same line, which names the whole range (`replies.csv:5-6`): a row of its own may be inside it. |
| `tsv` | A tab. Quotes are read as in `csv`. |
| `json` | An array of records, or `records_path: data.items` for an array inside the file. |
| `jsonl` | One record per line. |
| `xlsx` | The first sheet, or `sheet: <name>`. Shared and inline strings, numbers, booleans and Excel date numbers are read. No extra package is needed. |
| `sqlite` | Opened read-only, with `table:` or `query:`. |
| a wildcard | A `file:` value such as `listings_*.csv` reads every matching file, in name order, and merges the rows. A pattern that matches nothing is a missing file. |

Every source also has a column mapping with a parser for each field, and header aliases (`aliases:` in the same file) so a renamed column still maps. A row that cannot be used is quarantined with a reason and does not stop the file; a file that cannot be read at all stops the run (exit 2). A km that reads as 0 (`0`, `0 km`, `000`) or starts with a zero (`050,000 km`, `0,500 km`) is not believed: the field is left blank with a note that names the value, as for a km that cannot be read. A deal that sets a km limit does not use that listing (`odometer not given [rule: km]`): when no other source lists the car, the deal skips it with that reason; when another source lists the same rego, the car's `[MATCH]` line says `A-101 not used: odometer not given [rule: km]` and the enquiry goes to the other listing. `sources check` counts the row as one a run would not use. An id that starts with `flagged-id-`, in any case, is quarantined the same way (that start is kept for the stand-in of a flagged id), so the run exits 10. A reply that names a stand-in is still kept, so its STOP is never lost.

To add a file:

```powershell
python -m drivecars sources add data/new/partner_feed.xlsx                       # prints the format, the columns, 3 sample rows and a proposed entry; changes nothing
python -m drivecars sources add data/new/partner_feed.xlsx --name partner --write  # saves it to config/sources.yaml (a backup first)
python -m drivecars sources add data/new/partner_feed.xlsx --yes                   # on api or claude-code: lets the mapper bot place the columns the names could not
python -m drivecars sources check --inbox data/day2                                # rows read and quarantined, and rows a run would not use for a field not given, for every input of an inbox
```

`sources add` matches the header names and aliases first. Only the columns left over go to the `mapper` bot, with three sample rows of those columns. On a paid backend (`api`, the config's default, or `claude-code`) the mapper needs `--yes`, as `eval` and `bots test` do: without it, `sources add` prints what the names placed and the columns left for the mapper, sends nothing and exits 64. It then names the free way first: add each of those columns to its field's list under `aliases:` in `config/sources.yaml` and run `sources add` again, so the names place them with no bot. A column that holds a whole vehicle (year, make, model and variant together) or a whole location (city and state) takes no alias, so for that file it names the other free way: write the entry by hand, with `vehicle: {column: <its name>, parse: catalog_text}` or `location: {column: <its name>, parse: location}` in its `fields:`. `--backend fake` is free too, but its canned mapper places only columns already named like a field, so it leaves those columns out. With `--yes`, the call counts toward the day budget: it starts from today's spend, so the day cap in `limits` holds, and its cost goes on the day's spend ledger (`runs/spend.jsonl`). If the ledger cannot be read, nothing is sent and it exits 2. The proposal is checked before anything is said to be good: the config with the new entry must load, every other source must be unchanged, and the file must read back through the new entry. File text is only ever data. `sources check` reads the inputs the way a run does and exits 0 when all read cleanly, 10 when rows were quarantined or a run would not use some rows (a field it needs is not given), 3 when a run would use no row of a source, and 2 for an input that is missing or cannot be read.

A mapping that leaves a field empty can make a run leave rows out, and nothing else says so before the run: a run reads the file, finds no listed date, and does not use any row of that source. A car listed only there is skipped, with `listed date not given [rule: stale]` in its line; a car that another source lists under the same rego can still be matched from that listing, and the run then notes the unused one (`E-502 not used: listed date not given [rule: stale]`). So `sources add`, `sources check` and `doctor --inbox` also count the rows a run would not use because a field it needs is not given. A field a run needs is one that a check in the rules block fails a listing without, as the rules are today (the age check needs the listed date; a check with `if_missing: pass` or `price_not_listed` needs nothing; the variant check is met by the variant or the title), so a rule change moves the list with it. Under each source they print one line per rule, in the pack's words, with the count of rows a run would not use:

```
  source_e (source_e_auction.json): 3 row(s) read, 0 quarantined
    a run would not use 3 of 3 rows: variant or title not mapped for deals that set variant keywords [rule: variant]
    a run would not use 3 of 3 rows: listed date not mapped [rule: stale]
    columns the mapping does not use: 'first_listed', badge
```

`not mapped` means the mapping leaves the field out (the last line then lists the file's columns it does not use, ten at most), and `not given` that the column is there but empty in those rows. A check that reads several fields and is met by any one of them (the variant check) names them all (`variant or title`). A check whose limit is an optional value of the deal (the km check, when a deal sets `max_km`; the variant check, when it sets `variant_keywords`) says so (`odometer not mapped for deals that set max km [rule: km]`) and only warns. Rows a run skips for any other reason (too old, sold, a different make, over budget) are not counted. The count is of rows (listings), not of cars: a car whose listing in one source is not used can still be matched through another source's listing with the same rego, if that listing passes the checks. When a run would use no row of a source, whatever the deal, `sources check` exits 3 (and prints a line naming the source), `doctor --inbox` exits 3 and names the source and the field to map in its last line, and `sources add` refuses to write the entry, even with `--write`, and names the field to map by hand in `config/sources.yaml`. When a run would leave out only some rows, or would leave rows out only for the deals that set an optional value, they exit 10 (`sources add --write` still writes). `sources check` gives 2 over 3 over 10 over 0, and `doctor --inbox` the same in the order 2, 3, 4, 10, 0. Network sources (a live site or API) are not built, because the brief bans scraping; the reader interface leaves room for one.

Packs: the same data formats work in the second business (see below), whose two listing sources are a JSON feed and an XLSX sheet with their own column names.

### A second business (packs)

The engine holds no Drive Cars facts. A business is a workspace folder with:

| Path | What it holds |
|---|---|
| `config/drivecars.yaml` | Engine settings: backend, limits, folders, which bot does each job. `paths.skill` names the skill folder. |
| `config/pack.yaml` | The business's words, the fields of a request and of an item, display formats, the tone checks of a seller enquiry (`enquiry_tone`), labels, the time zone and the currency. |
| `config/sources.yaml` | The input files, their formats and column mappings. |
| `skills/<name>/SKILL.md` | The rules prose, the tone, the message rules, the templates and the `drivecars-rules` block. |
| `bots/<name>.md` | The bots and their prompts. |
| `data/<inbox>/` | The day's files. |

[`packs/rehearsal`](packs/rehearsal) is a second business, Quokka Keys, a made-up rental-property finder for tenants. It has its own fields, rules, tone and bot prompts, a JSON feed and an XLSX sheet with their own column names, and it runs through the same code. To try it without writing anything into the pack, use a dry run:

```powershell
python -m drivecars --root packs/rehearsal doctor --backend fake
python -m drivecars --root packs/rehearsal run --date 2026-12-21 --inbox data/day1 --label day1 --backend fake --dry-run
```

A real run there writes `state/`, `runs/`, `outbox/` and `alerts/` into `packs/rehearsal` (the repo ignores them). To set up another business, copy `config/`, `skills/`, `bots/` and `data/` into a new folder, write its words, fields, sources and rules, check it with `doctor --inbox`, try it with `--dry-run`, and run it with `--root`. [`docs/stage2-drill.md`](docs/stage2-drill.md) lists twelve rule changes, each with the exact edit and the dry-run lines that show its effect, on this pack.

### Code map

| Path | Job |
|---|---|
| `drivecars/cli.py` | The commands. |
| `drivecars/exitcodes.py` | The exit codes, in one place. |
| `drivecars/config.py` | Loads and checks every config file, the rules block and the bot files. A typo is an error that names the file and the key. |
| `drivecars/words.py` | The pack's words for a business's things (request, unit, counterparty, sold, labels). |
| `drivecars/preflight.py`, `drivecars/alerts.py` | Input and backend checks before any state change; alert files. |
| `drivecars/sources.py`, `drivecars/adapters/`, `drivecars/inputs.py`, `drivecars/parse.py` | Read and normalise the files: csv and tsv in `sources.py`; json, jsonl, xlsx, sqlite and wildcards in `adapters/`. |
| `drivecars/onboard.py` | `sources add` and `sources check`, and the lines about rows a run would not use for a field not given (`doctor --inbox` prints them too). |
| `drivecars/rules.py` | The rules engine and the decision lines. |
| `drivecars/roles.py`, `drivecars/validators.py`, `drivecars/bots.py` | What each bot is asked, how its output is checked, the fallbacks, and the `bots` command. |
| `drivecars/llm/` | The backends (`api`, `claude_code`, `fake`, `replay`), the response cache, cost and budget. |
| `drivecars/spend.py` | The day's spend ledger (`runs/spend.jsonl`) for commands that spend outside a run. |
| `drivecars/store.py`, `drivecars/queue.py` | The SQLite schema and triggers; the queue, approvals and outbox. |
| `drivecars/pipeline.py` | One run, stage by stage. |
| `drivecars/report.py`, `drivecars/activity.py` | Console output, per-run files and the run log; the activity stream. |
| `drivecars/runlock.py` | The single-run lock on `.drivecars-run.lock` (exit 75). |
| `drivecars/dashboard/` | The dashboard: the server, the snapshot it serves and the page. |
| `drivecars/evals.py`, `evals/cases/` | The eval command and its cases. |
| `drivecars/mcp_server.py` | The MCP server (B1): the three tools, the in-process bridge `run --via-mcp` uses, and the read-only stdio entry point. |

## Exit codes

| Code | Meaning | Examples |
|---|---|---|
| 0 | Clean. | A run with no warnings, a command that did what was asked, a paused run (it prints "paused"). |
| 10 | Completed, with warnings or refusals. | `run`: a bot fell back to a template or the default order, a row was quarantined, a review bot flagged or blocked a draft, an event id came again with different content, an event was older than the last one applied to its deal (a close) or judged for it (an open, a reopen, an update or a criteria request), so not applied, an event was dated after the run's date, so held, one deal failed and was rolled back alone, a budget stop, or a file could not be written after the commit (the state is saved). `approve`: an item was refused (its text fails today's draft checks too), or an edit was saved with a warning (for example, it leaves out a question the enquiry should ask). `reject`, `approvals`: some id or row was refused and the rest applied. `show`: no such item. `reset`: a configured output path outside its four folders was left in place. `sources check`, `doctor --inbox`: rows were quarantined, or a run would not use some rows because a field it needs is not given. `bots test`: the bot's answer failed the checks a run applies. `eval`: it passed, with a warning line. `sources add`: a warning about the spend ledger, a budget cap stopped the `mapper` bot, or a run would not use some rows of the new source for a field it needs that the mapping leaves empty. |
| 1 | Crash: nothing was kept. | `run`: an unexpected error before the commit, so everything is rolled back and a crash alert is written. Also a `reset` that could not finish, or that stopped half way (the message lists the folders to rename back), and an `outbox` file that could not be written. |
| 2 | Input fail-safe. | `run`: a listing source or another required input is missing, unreadable, not UTF-8 text, or (by default) has a header and no rows. Nothing is drafted, the state database is not changed, no bot is called, and an alert is written. Also an approvals file or body file that is missing, too large or unreadable, a file or pattern given to `sources add` that cannot be read, and an instructions file for `bots add` that is missing or unreadable. A paid `run`, `eval`, `bots test` or `sources add --yes` also stops here, before any bot call, when the day's spend ledger (`runs/spend.jsonl`) cannot be read: today's spend is not known, so the day cap could not hold. |
| 3 | Config invalid. | A config file, the rules block or a bot file has an error (the message names the file and the key). Also `run` when its cost estimate is over `max_cost_usd_per_run` and `--force-budget` is not given, a `bots set` or `bots add` value the schema refuses, and `reset` in a folder that is not a workspace. Also `sources check` and `doctor --inbox` when a run would use no row of a listing source because a field it needs is not given (the mapping in `config/sources.yaml` must change), and `sources add` for a mapping like that, which it refuses to write. |
| 4 | Backend unavailable. | `api`: `ANTHROPIC_API_KEY` is not set. `claude-code`: the `claude` program was not found. `run --via-mcp`, `approve --via-mcp` (and the stdio MCP server): the optional `fastmcp` package is not installed; one line names the install command and nothing was changed. |
| 5 | Eval quality gate failed. | `eval` only: a bot is below `evals.thresholds`, or a must-pass case failed. It is never 1, because 1 means a crash. |
| 64 | Mistake on the command line. | An unknown option, a missing `--date`, no command, `reset` without `--yes`, or a refusal such as `eval --backend replay` or a paid backend without `--yes`. It is never 2, because 2 means only the input fail-safe. |
| 75 | Another run is in progress. | `run`, `approve`, `reject`, `approvals` and `reset --yes` found `.drivecars-run.lock` held by another command. Nothing was changed, no alert or run log line was written, and the line names who holds it (start time and run id). Try again when it finishes. A crashed or killed run frees the lock by itself; never delete the file. |

## Configuration

| File | What you change there |
|---|---|
| `config/drivecars.yaml` | The default backend, the pause switch, folder names, which inputs may be missing, which bot does each job, limits (calls, cost per run and per day, timeout, retries), what to do when a bot fails, the approval re-check, the response cache, model prices, the eval thresholds and the dashboard port. |
| `config/pack.yaml` | The business's words (singular and plural, the label for an item that is gone, what an enquiry asks about), the fields of a deal and of a listing, display formats, the lines a note prints, labels for the engine's own ids, the time zone (UTC+10, no daylight saving) and the currency (`AUD` unless it says otherwise, see [The currency of prices](#the-currency-of-prices)). |
| `config/sources.yaml` | One entry per input file: file name, format, id, and a column mapping with a parser for each field. Also header aliases, the vehicle catalog and the layouts of the events, changes, replies and do-not-contact files. |
| `skills/drive-cars/SKILL.md` | The rules prose and the `drivecars-rules` block. |
| `bots/<name>.md` | One bot: responsibility, model, effort, retry effort, escalation and fallback models, `max_tokens`, backend, skills, `enabled`, and the prompt. |
| `evals/cases/*.yaml` | The eval cases, one file per bot job. |

A wrong value is an error, not a silent default. For example, `effort: ultra` in `bots/writer.md` stops with exit 3 and the line `bots/writer.md: effort: must be one of low, medium, high, xhigh, max, or null`. `doctor` runs the same check.

### The currency of prices

`config/pack.yaml` takes an optional `currency` line, next to `timezone`. The default is `AUD`, and neither shipped pack sets it. The codes are `AUD`, `NZD`, `USD`, `CAD`, `GBP`, `EUR` and `JPY`, in upper case. Any other value, and a lower-case code such as `aud`, stops the config with exit 3 and a line that names `config/pack.yaml` and `currency`.

A price is read when its sign or code belongs to the pack's currency. In an `AUD` pack, `$12,000`, `A$12,000` and `AUD 12,000` all read as 12000. A bare `$` means the pack's currency when that is a dollar currency (`AUD`, `NZD`, `USD` or `CAD`). In a `GBP`, `EUR` or `JPY` pack it is another currency's sign. A budget in a request is read the same way, and a request whose budget is in another currency, or is negative, is quarantined. An offer in a seller's reply is read the same way, and it also needs a `$` sign or the code `AUD`, the only money forms the reply check knows. So in an `NZD`, `USD` or `CAD` pack the code form (`NZD 12,000`) is no offer, and in a `GBP`, `EUR` or `JPY` pack no offer counts. A reply is read as conversation, so dashes before its amount are punctuation: `- $12,000 final` is an offer of 12000.

A price in another currency (`NZ$12,750` in an `AUD` pack) counts as no price, as does one whose digits cannot be read (`12,0O0`, and `0` and `$0` too) and one that starts with a minus sign (`-$500`, `$-500`, `-500`). A range such as `$10,000-$12,000` is no price either (two amounts). The reader prints one WARN line for each file, column and kind, with the number of cells and the first one:

```
WARN: source_c_classifieds.csv, price: 3 prices not in AUD, first at row 2 ('US$9,000'); read as no price.
```

`sources check`, `doctor --inbox` and `run` print the same line, for a price in a listing source and for the price of a new listing in the changes file, and none of them changes its exit code. A cell with no digit at all (`POA`) is a price not listed, and says nothing.

The price of a new listing in the changes file is what its price pattern finds in the text. A minus sign stuck to it (`-$44,990`, `Asking -$44,990`) makes it no price, and the WARN counts it and shows the sign. A dash with a space after it (`2019 Corolla - $44,990`) or a hyphen joined to a word (`Ranger-$44,990`) is punctuation, and the price reads 44990. When the pattern finds no price at all, as in `$-44,990`, the listing is kept with no price and gets no WARN. A price column read with the `regex` parser works the same way: `-$500` is no price, counted in the WARN, and `- $500` reads 500. A cell the pattern does not match, such as `$-500` against `\$(?P<price>[\d,]+)`, is no price with no WARN.

### Changing a rule (the Stage 2 edits)

These edits need no code change.

| Change | Edit |
|---|---|
| A different age limit | `max_days` in the `stale` check of the rules block. |
| Dealers only | `allowed: [dealer]` in the `seller_type` check. An empty list means all sellers. Listings with an unknown seller type are skipped too. |
| One state only | `allowed: [QLD]` in the `state` check. A listing with no state given is skipped too. |
| A new skip phrase | Add a check with `type: pattern` (copy `no_dealers`) with its `fields`, `reason` and `patterns`. |
| A new scam phrase | Add a regular expression under `flags`, `deposit_request`, `patterns`. |
| Shortlist size or order | `shortlist.size` and `shortlist.default_order`. |
| A new reply intent | Add a named entry under `replies.intents`. The `stop` intent must stay. |
| A new input file | Add an entry under `listing_sources` in `config/sources.yaml`, or let `sources add` propose it (see [Other data formats](#other-data-formats)). |
| A different model or effort for a bot | `bots set <name> model=... effort=...`, or the front matter of `bots/<name>.md`. |
| A review bot on every draft | `enabled: true` in `bots/tone_check.md`, and `review: [tone_check]` under `pipeline` in `config/drivecars.yaml`. |

The first five rows, the shortlist size and the review bot were tried on a scratch copy of this pack with a dry run on the fake backend (the age limit, dealers only, one state, a new skip phrase, a new scam phrase, a shortlist of one, and the review bot on). The shortlist order, a new reply intent and a new input file were tried on the second business's pack, where [`docs/stage2-drill.md`](docs/stage2-drill.md) shows each edit and its effect, twelve in all. The model change is checked by `bots set` and by `doctor`.

Then check and preview:

```powershell
python -m drivecars doctor --backend fake
python -m drivecars run --date 2026-12-21 --inbox data/day1 --label try --backend fake --dry-run
```

A dry run saves nothing to the state, so you can try a rule and see every decision line and the items it would queue. It writes `runs/<run id>/dry_run.md` and a line in the run log. (On a state file made before the time of each deal's last event, the trigger rules each ignored event was judged under, the deal and time of each judged event, and the facts each seller enquiry's text was checked against were kept, opening it adds those empty columns, as any command that opens the state for writing does; no row changes.) To run a changed rule for real, either keep the state and run the next day, or `reset --yes` and start again. Keeping the state and rerunning the same files after a change to `rules.trigger` judges again only the events the old trigger rules ignored; the events acted on stay duplicates.

A config edit cannot make four kinds of rule. Each needs a code change today:

- a cap on drafts per day (the `limits` cap bot calls and cost);
- a default value for a missing field (`if_missing` keeps or skips the listing, and a source field's `value:` is fixed for every row);
- a rule that compares two fields of one listing (no check sets one listing field against another);
- a date order for each source (a slashed date is always read day first, so a US month-first `03/04/2026`, meaning 4 March, is read as 3 April).

### What comes from the pack, and what does not

Every word a person or a bot reads that names the business's things comes from `config/pack.yaml`, through one helper (`drivecars/words.py`). A test (`tests/integration/test_pack_words.py`) runs both rehearsal days, and a copy where a day-2 event closes a request before its reply, on the fake backend and scans every output (the reports, queue, outbox, hand-offs, activity stream, dashboard snapshot and page, the console text of every command including `--help`, and every bot input: system text, message and answer schema) for the first business's words (car, cars, vehicle, km, rego, dealer, seller, deal and sold, with `_` and `-` ending a word, so `seller_enquiry` and `deals_searched` count). It finds none outside the data's own values, the pack's free text (the prose of its bot prompts and of its skill outside the rules block) and the few lines it lists one by one, each with the reason no person reads it: machine keys, and the ids the rules block must name (`status: sold`, `action: mark_sold_and_withdraw`, the `seller_enquiry` key under `drafts` and `templates`; the bot sees a key name there, not wording). A second test checks every id the engine can show against the rehearsal pack's labels.

| Pack key | What it fills (Drive Cars / rehearsal) |
|---|---|
| `vocabulary.request`, `request_plural` | The request: "deal" / "request". Report, queue and `show` labels, decision lines, hand-off text, the dashboard and the stage name on the console. |
| `vocabulary.unit`, `unit_plural` | The unit, the items that share a merge key: "car" / "property". |
| `vocabulary.counterparty`, `counterparty_plural` | Who the items come from: "seller" / "agent". |
| `vocabulary.sold` | The label for an item or unit that is no longer available: "sold" / "leased". It appears in status checks, decision lines, refusals and hand-off summaries. |
| `vocabulary.condition_topics` | What the fake backend's enquiry and the `bots test` sample ask about: "condition and service history" / "condition and lease terms". |
| `title`, and `enquiry_tone` | The business a seller enquiry must name in its opening ("Drive Cars" / "Quokka Keys"), and the pack's own words for the tone checks: how many characters of the start must name the business (`opening_chars`, 1 to 400), the words a business of this kind ends with (`business_words`: "Motors", "Car Sales"; plain words), the lead-ins that say who is writing (`introductions`, each with a `business` group, and `{owner}` for the deal's salesman) and the named `wording` groups (an offer of a deposit or a payment, haggling, a promise to buy; phrases, not single words), each with the reason a draft that has it is refused. Every pattern is checked when the config loads (exit 3), and so are `opening_chars` and `business_words`. |
| `display.note_line`, `note_listed`, `note_flagged` | The fields an internal note prints for each shortlisted unit, each listing and each flagged listing (`{field}` or `{field\|text when empty}`, with `{id}`, `{item_title}` and `{price}` also known). |
| `display.counterparty_line`, and `words:` on an enum item field | Who sent a reply, in a hand-off summary ("Sydney dealer" / "agent"). |
| `labels` | What a person or a bot reads for one of the engine's own ids: a queue kind (`seller_enquiry` / `agent_enquiry`), a reply action (`mark_sold_and_withdraw` / `mark_leased_and_withdraw`), a count in `report.md`, `status` and the dashboard (`deals_searched` / `requests_searched`), a rule id in `[rule: ...]` and in the MCP server's `flagged` codes (`rego_conflict` / `address_conflict`), an attention flag on a queue item in `queue`, `show`, the reports, the dashboard and the hand-off text (`deal_closed` / `request_closed`; the others, such as `first_contact`, carry no word of a business). The engine keeps the id as its internal key. The status of a gone item reads as `vocabulary.sold` everywhere (the MCP rows too), and `labels` may not name it. An id with no label is shown as it is, so the first pack needs none. Each label is one plain word, and each id must be one the engine knows: both are checked when the config loads (exit 3). `approve --kind` takes a label or an id. |

A missing word, a template with an unknown `{placeholder}` and an enum `words:` key that is not one of its values are config errors that name the file and the key when the config loads, and `doctor` shows them.

Bot input keys are the same for every pack: `request`, `units` (each with `id`, `title` and its `items`), `default_order`, `shortlist[].unit_id`, `enquiry_targets[].unit_id` and `item_id`, `request_id` and `item`. Both packs' bot prompts and skills use these names.

Not from the pack, and so the same for every business:

- The word "listing" for an item (the pack's `vocabulary.item` is used only by `bots test`), "inbox" and "price not listed".
- The engine's ids as keys in machine files that no person or bot reads: `kind` in `outbox/outbox.jsonl` and in the state store's queue rows, the attention flags in a queue row's `meta`, and the count names in `runs/run_log.jsonl`. Every command, report and page prints them through `labels`.
- The engine's ids in a pack's own files, where the config schema names them (`mark_sold_and_withdraw` under `replies.intents`, `status: sold` in a check, `drafts.seller_enquiry`). The reply intent that marks an item gone is found by its action, so a pack names it as it likes (`leased`).
- The MCP server's tool names and descriptions, and a few messages of the `--via-mcp` path.
- The names of the parsers a source column may use (`km`, `vehicle`, `catalog_text`) and the keys of an eval case file (`deal`, `dnc_units`, `enquired`).
- The `malicious` mode of the fake backend, which writes a fixed attack text that mentions a "best deal" so the checks can be tried; it is not read in a normal run.
- Anything in a pack's own files (prompts, SKILL.md, data): that is the pack's text.

`--help` is the same for every pack, so it says items and requests (`approve --kind KIND`, with the kinds as `queue` names it).

## Assumptions

Where the brief leaves a choice open, the code does this.

- **One car on two sources.** The same rego is one car, and the note shows both prices. It gets one enquiry, to the cheapest listing whose seller can be contacted. The setting that would contact both sellers is refused when the config loads, because it would break "never contact twice".
- **Sold and written-off apply to the whole car.** Stale, "no dealers" and scam flags stay with the listing.
- **"Needs a towbar."** and similar notes rank cars and, when the listing doesn't say, add a question to the enquiry. They never remove a car.
- **Flagged listings** show in the salesman's note under "Flagged, not contacted". They are never ranked or contacted, and the bank details and injected text are not repeated. A note lists at most 10 of them, then ends with `- and N more (see decisions.log)`, the line the list of close misses ends with too.
- **A listing with no price** is kept, shown as "price not listed", ranked after priced cars, and its enquiry asks for the price.
- **Required criteria** are make, model and budget. Year and km limits are optional, and a blank limit means no limit. A deal missing a required field gets one request to its salesman and no search.
- **Inputs.** The four sources, the events file and the do-not-contact log are required on every run. The changes and replies files may be missing (Day 1 has none): the run prints a warning. A source file with a header and no rows fails preflight unless its `empty_file` setting says `allow`.
- **Everything outbound goes through the queue**: seller enquiries, internal notes, criteria requests and hand-offs. `approvals.auto_approve_internal` can change that for internal items; it is off. Turned on, a run approves each pending internal item, older ones included, whose text passes today's draft checks (the ones `approve` runs); one that fails stays pending, with a WARN line that says why and how to fix it (the run exits 10).
- **Notes.** A search gets a note when it opens, even with no matches, and after that only when its shortlist changes. A criteria request is sent once.
- **Contacted means approved.** The system sends nothing, so approving an enquiry is the contact. A pending enquiry counts too. A contact row is written only when a message is approved, so `contacts.contacted_when` accepts `approved` only, and `drafted` is refused when the config loads (exit 3).
- **Replies.** A "sold" reply updates the car and withdraws it; it is not a hand-off. A reply to a listing we never contacted is still processed (a STOP still goes on the do-not-contact list) and goes to a person as an unsolicited reply. A hand-off goes to the salesman of the deal the enquiry was sent for.
- **Listing ids a person types.** A reply or a change row names a listing by an id someone typed, so the code compares it after upper-casing it and dropping every character that is not a letter or a digit: `a-102`, `A102` and ` a 102 ` all name A-102, and from there on (the triage input, the do-not-contact rows, the withdrawals, the hand-off and every line) the listing shows as A-102. A change row's id is matched among the listings of its own source only. An id that names no listing is handled as an unknown one: a reply goes to admin as an unsolicited hand-off, a STOP still blocks the seller under every source's code, a sold change row is kept as sold under the id as written, and the run prints a WARN line that names the typed id and says a person must check it (the exit code does not change). An id that could name two or more listings (A-102 and A102 both listed) is never guessed. It is handled like an unknown id, the WARN line names every candidate, and a STOP puts the car of each candidate on do-not-contact and withdraws their unsent enquiries.
- **A deal that leaves Sourcing** stops its search and withdraws its unsent enquiries. Sellers already contacted get nothing more, because a second message would be a second contact.
- **Events.** An event repeated with the same content is a silent duplicate, unless it was only ignored (nothing done) and the trigger rules (`rules.trigger`: pipelines, to_stage, close_on_other_stage) have changed since. Such an event is judged again under today's rules, every check included, and its line starts `judged again: the trigger rules changed since it was ignored`. Each ignored event keeps a hash of the trigger rules it was judged under, compared as the engine compares them, so a reordered or recased list, or a change outside `rules.trigger`, keeps it a duplicate; one still ignored keeps the new hash, so the next run skips it. Events ignored on a state file made before this hash was kept have none, so they are judged again the next time they are read while the decision lines of the run that recorded them are in the state (their line starts `judged again: it was ignored before the trigger rules it was judged under were kept`); with those lines gone they stay duplicates. The same id with different content keeps the first and writes an alert. Any move of a tracked deal to a stage other than Sourcing closes it. An event older than a newer one already recorded for its deal is not applied and writes an alert that names that event and its time, so a late or backdated export does not reopen a closed deal. A close is refused only when a newer event was applied to the deal, so a late close still closes a deal whose newer events were all ignored; an open, a reopen, an update or a criteria request is refused when any newer event was judged for it, applied or ignored (its line says "applied to" or "judged for", by the side that refused it). So an ignored event never keeps a deal open, even a newer one that kept the criteria as they were or one dated ahead by mistake, and an ignored event acted on after a rule change never overtakes a newer one. A deal seen only through ignored events counts as seen; a refused event never counts. An event dated after the run's date is held. The day ends at midnight in the pack's timezone, where a time with no offset is read and a date alone is midnight: on the 2026-12-22 run, 23:59 that day is applied and 00:00 on the 23rd is held. A held event is checked right after the duplicate check, so the trigger never judges it. It is not applied or stored, and no later time check counts it, so a typo in the year never blocks the deal's real events. Its line is `[CONFLICT] <deal> <event>: dated <its time>, after this run's date (<run date>): held, not applied (alert); a run dated on or after <its date> judges it when its file carries the event again [rule: events]`, and the run writes an event-after-run-date alert and a WARN line (exit 10). That later run judges it as a new event, so it may apply it, ignore it, or refuse it as older than an event judged since. An event stored before this check with a date after its run's date, applied or ignored, stays as it is, and its time still counts in the time checks.
- **Dates and limits.** Age is the days from the listed date to the run date, and the run date comes from the command line, never the clock. A 30-day-old listing is kept and a 31-day-old one is skipped. All limits are inclusive. Variant keywords must all appear in the listing's variant or title, in any order.
- **Enquiries carry no customer name and no budget**, and no price except the listing's own.
- **Location never filters.** Drive Cars delivers anywhere in Australia.
- **Tone.** The brief mentions a tone but does not give one, so `SKILL.md` defines ours: short, polite, plain Australian English, from Drive Cars buying for a client. It asks only whether the car is available, its condition and service history, the price when the listing has none, and whether a towbar is fitted when the client needs one and the listing doesn't say. It makes no offers and uses no pressure, finance figures or links. It is signed with the salesman's first name and "Drive Cars", or "The Drive Cars team" when the deal has no salesman. Code holds every enquiry to that tone (`validators.draft_problems`, the list a run, `approve` and an edit all use), each failure with a reason of its own: it must name the business in its opening (the first `opening_chars` characters, 200 as shipped), close with the deal's own sign-off, name no other business as its own, and offer no deposit or payment, haggle ("would you take a bit less", "is that your best price", "could you come down on the price", "how about 35", "can you do 33") or promise to buy ("will definitely buy", "we'll take it", "consider it sold", "put us down for it"). A figure is read as an offer only right after offer, pay, take, accept, do or "how about", when it has a $ or a k or is a number of 32 or more (not a year, not a count or a distance), and then ends the clause or goes on with "cash", "today", "for it" and the like: "take 40 photos", "at 3 pm", "the 28th" and "do 35,000 km" pass, and so does "how about 25" (it may be a day or an hour). The closing is its last sentence before any P.S. and must name the deal's salesman by first name (alone or with a surname, an initial, a role, "from Drive Cars" or a branch), or on a deal with no salesman the admin's sign-off ("The Drive Cars team", "the team at Drive Cars"), and no one else; a P.S. after it is fine. Another business is named as the writer's by an `introductions` lead-in ("this is Sam from Coast Motors") or by "from" and capitalised words that end in one of the pack's `business_words` ("from Smith Motors", "Car Sales") in the opening or the closing; our own name with a branch ("Drive Cars Brisbane") and a place ("from Toowoomba") pass. The wording checks read phrases, not words: a word on its own (buy, purchase, less, come down, transfer, deposit, pay, hold) never fails a draft, so "Will it be available to buy this week?", "has someone put a deposit on it?" and "could I come down to see it", "could you hold it for us until our client has seen it?", "did you drop the price recently?" and "we're happy to pay for it" (a mechanic's inspection) pass, while "could you drop the price?" and "happy to pay cash today" fail, and the doubtful ones were settled toward letting the text through (a wrong refusal costs more than a miss, and the writer's prompt and the person approving are the main guard): "keen to buy" and "interested in buying it" pass, "can we pay cash?" and "my client is certain to buy it" fail. The business and the sign-off come from the pack (`title`, `routing.owner_signer`, `routing.admin_signer`) and the deal; the phrases, the business words and the opening length come from `enquiry_tone` in `config/pack.yaml`, so another business writes its own. A figure or a "per week" is caught by the figure and wording checks that were there before.

## Known limits

- An approver name written entirely in one look-alike script (for example an all-Cyrillic spelling that looks like "system") is accepted. Catching it needs the Unicode confusables table.
- Approver names that mix scripts (for example Japanese kanji with kana) are refused.
- A note that starts like a spreadsheet formula (`=`, `+`, `-`, `@`) is stored as written. The outbox is JSONL and the reports are Markdown, so nothing is exported to CSV today. Any future CSV export must escape such cells.
- There is no "interstate" attention flag. Deals and config hold no home state to compare a listing with, and location never filters.
- A dry run still writes response-cache entries, so the real run after it can reuse them.
- A STOP reply that names a flagged listing's stand-in instead of its id puts the car on the do-not-contact list only when that listing already has a hand-off, and it never adds the contact details stored on the listing. Replies should name the listing's real id.
- On Windows, keep the workspace path short (under about 150 characters) or enable long paths. Cache file names add about 90 characters.
- The single-run lock covers `run`, `approve`, `reject`, `approvals` and `reset --yes`. `outbox`, `bots add|set|remove` and `sources add --write` do not take it, so do not start them while a run is going. The lock file sits in the workspace folder, not in `state/`, because `reset` moves `state/` aside while it holds the lock and Windows cannot rename a folder with an open file in it. `reset` never touches the lock file.
- The Linux branch of the activity-stream file lock is untested here. The CI workflow runs the suite on Linux for that.
- A dry run started while a real run is going waits about 5 seconds, then exits 1 with `crash: OperationalError: database is locked`, and the run log gets a line for it, so `status` shows that dry run as the last run. A dry run takes no lock, so it never gives exit 75. Start one when no run is going.
- If a run is killed after its commit and before it writes its run files and its run-log line, `status` shows the run before it as the last run (`last run: no runs yet` when the killed run was the first) while its queue counts show the run's items. The items are safe and the next run carries on from the state, but the killed run's `runs/<run id>/` files are never written.
- A change row with the wrong source letter (`B,A-102,sold` for a listing of source A) does not stop the run. It prints `[CHANGE] - change A-102: sold (...); not in today's files, so it is kept as sold for when it appears` and a WARN line, `listing id A-102 names no listing of source B`, and the run exits 0. The sale is stored under source B, so the run that reads the row does not treat the listing as sold: the listing can still match, but the listing's unsent enquiries are withdrawn (`[WITHDRAWN] DC-601 Q3: enquiry to A-102 withdrawn: listing A-102 is sold`). From the next run on, the listing is skipped as sold (`[SKIP] ... sold [rule: sold]`, then `[DROPPED]`). After a Day 2 run, read the WARN lines. To fix a wrong letter, correct the row and run the day again: the corrected row is a new row and is applied.
- Numbers written the European way are read wrong. A dot is a decimal point, so `62.000 km` reads as 62 km and `$37.990` as $37.99, and `37.990,00` reads as no price. A car far over a km limit then looks nearly new, and a price looks far under any budget. Export the file with commas or no thousands separator.
- Some ways of saying stop are missed by the code's patterns. The stop patterns in `SKILL.md` (`replies.intents.stop.patterns`) match wording such as `stop`, `unsubscribe`, `remove me` and `don't contact me`, not `unsub`, `opt out`, a spaced `S T O P` or a full-width STOP. On the fake backend such a reply becomes a plain hand-off with no do-not-contact row. With a real model the triage bot can add the stop intent, which the recorded runs did not test. Nothing is sent in either case and a person reads the hand-off, but the seller is not blocked until a pattern or the bot adds the intent. When a seller uses a wording that is missed, add it to the stop patterns (one line in the rules block).
- A source has no encoding setting. A file saved in a Windows code page (an Excel CSV with an accented letter, say) is not valid UTF-8 text, and one such file stops the whole run with exit 2. Save the file as UTF-8.
- A cell longer than 131,072 characters (the csv module's limit) quarantines its row with the reason "has a quote that is never closed or badly placed", which names the wrong cause. The row is left out and the run exits 10. Shorten the cell.
- The words after the make and model in a listing's title become the variant (up to 80 characters), so junk there reaches the enquiry: a title ending in `ZZ-QUEUED-Q99 FREE-TEXT-JUNK` gave "Is the 2019 Toyota RAV4 Cruiser Hybrid ZZ-QUEUED-Q99 FREE-TEXT-JUNK, rego 456DEF (listing A-102) still available?". Flagged text (scam, injection) is held back from the draft, but plain junk is not flagged. A person reads each enquiry before approving it.
- `doctor` lets three risky edits through. A rule pattern that matches every text (`.*` in a skip phrase) gets a warning and exit 0, not an error. A `shortlist.size` of 10 passes with no remark, although the brief ranks the best 5. A column name mistyped in `config/sources.yaml` is read from the header alias that covers it, so `doctor` and `sources check` pass and nothing says the mapping is wrong. After such an edit, read the decision lines of a dry run.
- The tone checks on seller enquiries read phrases, so some offers, haggling and promises still pass: "We offered 35", "Would 30 do?", "We'd buy it", "sell it to us for less", "a 500 refundable deposit" and "Would you be able to lower the price?", among others. A second business named in the middle of the text or without "from", and a sign-off with a co-signer ("..., for Jack"), pass too. A figure in words ("35 grand", "thirty-five thousand") gets through every check. The writer's prompt and the person who approves are the main guard, so read each enquiry before you approve it.
- The figure check refuses a km figure that is not the car's own odometer, in a person's `approve --edit` too: "Does it do 100 km on a charge?", "Is it about 5 litres per 100 km?" and "Has it done 35,000 km since the last service?" are all refused with `names a distance other than the car's odometer`. Rephrase the question without the figure.
- `show` prints each recorded refusal cut to 300 characters. A refusal with many problems (a rule change that a draft now breaks several ways) is longer, and the cut drops its end, where the way out sits (`fix the text with: approve --edit ...`). The line the console printed when the item was refused is whole, and the way out is always `approve --edit` or `reject`.
- On a first search, a car that fits but ranks outside the shortlist's five gets no line saying why not, and its `[MATCH]` line still ends "enquiry to <id>" although no enquiry is made for it (only a car already shortlisted that later falls out gets a `[DROPPED]` line). With seven fitting cars for one deal, five are shortlisted and get enquiries, and the two left out show this. The strict expected-failure test `test_on_a_first_search_the_two_fitting_cars_left_out_of_the_top_five_say_why_and_claim_no_enquiry` in `tests/unit/test_pipeline.py` holds the gap: for each car left out it expects a line that says "ranked below the top 5", and no "enquiry to" in its `[MATCH]` line. The brief's runs never show it, because no deal in the brief's three runs has more than two fitting cars.
- The alert files name their kind by the engine's id, not by the pack's words. In the Drive Cars pack, where a request is a "deal", the file is `<stamp>-<run>-request-failed.md` and it opens with `# Alert: request_failed (warning)`. The text inside uses the pack's word ("One deal failed and was rolled back"); the file name and the heading do not.
- The check that the second business's output holds none of the first business's words (see [What comes from the pack, and what does not](#what-comes-from-the-pack-and-what-does-not)) makes eight exceptions, each a machine key or the pack's own text that no person or bot reads as wording. The test lists them one by one with the reason (`ALLOWED` in `tests/integration/test_pack_words.py`):
  1. `"kind":"seller_enquiry"` in `outbox/outbox.jsonl`: the outbox is a feed for a sending tool, so its item kind is the engine's stable id. `outbox` prints a label.
  2. The count keys `deals_searched`, `deals_held`, `deals_failed` and `queued_seller_enquiry` in `runs/run_log.jsonl`: kept as stable keys for tools. `status`, `report.md` and the dashboard print labels.
  3. `"kind": "seller_enquiry"` in a queue row as the state store keeps it. Every command prints a label.
  4. The attention flag `deal_closed` in a queue row, stored as an id. Every command prints a label.
  5. The `seller_enquiry:` key under `drafts:` and under `templates:` in the rules block, which a bot's system text repeats. The config schema names it, and the bot sees a key name, not wording.
  6. `action: mark_sold_and_withdraw` in the rules block: the action a reply intent must name.
  7. `status: sold` in the rules block: the value the config schema gives a status check.
  8. The phrase pattern `best (deal|offer|price)` in the rehearsal pack's own pressure check: the pack author's English, not the engine's word.

## What is not finished

- **Live runs.** The three runs in `handback/` ran on the `claude-code` backend against the real model, through Claude Code on our own Claude account, and `handback/backend.txt` says so. The costs in their reports are Claude Code's own estimates at API prices, not a bill; the figures are in [Cost and run time per run (B2)](#cost-and-run-time-per-run-b2). The `api` backend is built and tested against a stubbed service; it has not been run against the live API. For unattended production use, run with `--backend api` and your own key.
- **Evals on a real model.** `eval` is built and passes on the fake backend, which checks the harness only. No bot has been scored on a real model, so the thresholds in `config/drivecars.yaml` are untested against one.
- **Prompts and tone.** The prompts in `bots/*.md` and `SKILL.md`, and the tone of the drafts, have been tried on the recorded `claude-code` runs only, not through the `api` backend. The code's tone checks on seller enquiries (see "Tone" under Assumptions) were set against the seven enquiries of the runs recorded on 21 Dec (kept in `tests/unit/real_drafts.json`) and against phrase lists written for the tests. The seven enquiries in the current hand-back passed the same checks when they were written; the checks have not been tried on a wider set of real drafts.
- **B1.** The MCP server is built and tested on the fake backend. The recorded runs in `handback/` did not use `--via-mcp`: their hand-off writes and contacts took the direct path, which gives the same result. It has not been tried from an outside client (Claude Code or Claude Desktop). The client steps in "MCP server (B1)" were checked against each client's documentation on 21 Dec 2026 but not run.
- **B3.** The schedule script, the cron and systemd lines and the Claude Desktop steps are written and checked against each tool's documentation, but nothing was registered or run on a scheduler here.
- **Not verified in the schedule and MCP notes.** Which `claude_desktop_config.json` the packaged (MSIX) install of Claude Desktop reads on Windows; where its logs folder is on Windows (two official pages differ); where Edit Config sits in newer layouts of its Settings page; whether Task Scheduler's late start applies to a daily trigger with no end date; what a Claude Desktop local scheduled task costs (no figure is documented); which time zone launchd's `StartCalendarInterval` uses; and whether the systemd units and the every-minute cron line run as written. Each is stated where it matters above.
- **Do-not-contact across a reset.** No command can update or delete a do-not-contact row, but `reset --yes` deletes the whole state database, those rows included. It is there for demos and tests. A copy of the list kept outside `state/`, which a reset would leave alone, is not built.
- **Network sources.** Reading a live website or API is not built, because the brief bans scraping. The reader interface leaves room for one.

## Cost and run time per run (B2)

`runs/run_log.jsonl` has one line per run with the counts, the tokens and the cost per bot. These are the figures of the recorded runs in `handback/`, made on the `claude-code` backend. That backend reports each cost as Claude Code's own estimate at API prices, so the amounts are not a bill.

| Run | Exit | Bot calls | Tokens in / out | Estimated cost | Time |
|---|---|---|---|---|---|
| Run 1 | 0 | 6: matcher 2, writer 4 (both `claude-opus-5-5`) | 44,002 / 2,519 | US$0.2150 | 25 s |
| Run 2 | 0 | 6: triage 3 (`claude-haiku-5-5`), matcher 1, writer 2 (`claude-opus-5-5`) | 28,328 / 1,314 | US$0.0662 | 21 s |
| Run 3 | 2 (the input fail-safe) | 0 | 0 / 0 | US$0 | about 1 s |

Tokens in count every input token: the plain input plus the prompt tokens written to and read from the cache.

The figures vary from run to run. In the full runs recorded with these same bot calls (the hand-back holds the latest), Run 1 took 18-25 s and Run 2 19-50 s, mostly because of the speed of the model service at the time, and Run 1's estimated cost was about US$0.10 to US$0.22, depending on whether the prompt cache was warm or cold (a cold cache is written again instead of read, which costs more). Treat the table as one recorded sample, not a fixed price.

## Tests

```powershell
python -m pytest -q
python -m pip install -c requirements-dev.lock -e ".[dev]"    # once: the lint and type checkers, pinned
ruff check .
mypy drivecars
```

`ruff check .` runs the lint rules (pycodestyle, pyflakes, import order, bugbear and pyupgrade, set in `pyproject.toml`) and `mypy drivecars` type-checks the package. Both pass, and CI runs them next to the tests. [`requirements-dev.lock`](requirements-dev.lock) pins the two tools and everything `mypy` pulls in.

The suite covers the parsers, config checks, rules, store triggers, queue, validators, the backends with stubs, the CLI, the bot commands, the dashboard server, the eval harness, the source adapters and `sources add`, and the schedule and run scripts. `tests/integration/test_three_runs.py` runs the three runs on the fake backend against golden files built from [`docs/expected-outcomes.md`](docs/expected-outcomes.md), the expected results worked out from the brief and the test data independently of the code: the queue after each run (Q1 to Q18), Run 3 for each of the four sources, and the repeated Day 2. `tests/integration/test_rehearsal_pack.py` and `tests/integration/test_pack_words.py` run the second business and scan its output for the first business's words. `tests/integration/test_via_mcp.py` and `tests/unit/test_mcp.py` cover the MCP server, `run --via-mcp` and `approve --via-mcp` (the tests that need `fastmcp` skip themselves when it is not installed; the "not installed" checks run either way). `tests/unit/test_scripts.py` runs `scripts/run_all.ps1` and `scripts/demo_reset.ps1` on private copies (Windows PowerShell only). It checks that the hand-back holds no local path, and that a folder the scripts clear (`data/run3`, `handback/run1` to `run3`) is removed itself when it is a link, never what it points at. Tests marked `live` would call a real backend and are skipped unless you select them with `-m live`. [`.github/workflows/tests.yml`](.github/workflows/tests.yml) runs the suite on Ubuntu and Windows with no secrets, with the MCP extra installed under `requirements-mcp.lock`, so no package fastmcp pulls in floats.

## Hand-back

- Repo: https://github.com/kevinXYX/drive-cars-bot
- Loom (one take, just over 10 minutes; its approve step did not go through, so its Run 2 treats the Day 1 enquiries as never sent, while the runs in `handback/` have all 11 approved before Day 2): https://www.loom.com/share/32a9fc4ac24f4ad9b8e2ebce3c8077c0
- Outputs of the three runs: `handback/run1`, `handback/run2`, `handback/run3`, recorded on the `claude-code` backend (`handback/backend.txt` says so). `handback/run_log.jsonl` has the counts, tokens and cost of each run.
