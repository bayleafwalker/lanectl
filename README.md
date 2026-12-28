# lanectl

Autonomous implementation lanes. Cheap workers (OpenCode Go DeepSeek V4.1 Flash
first) implement planner-written WorkReleases in isolated worktrees; deterministic
gates decide preliminary acceptance; an integrator lands candidate trains.

Design and invariants: [ADR 0001](docs/adr/0001-autonomous-lanes.md).
Full delivery stack and activation: [operation guide](docs/full-stack-operation.md).
Operator lifecycle, claims, verification and accounting: [operator guide](docs/operator-ui.md).
Planner cycle: [.claude/skills/lane-planner/SKILL.md](.claude/skills/lane-planner/SKILL.md).

```sh
lanectl                                # grouped command map (Start here, Plan, Run, Land, Observe)
lanectl status                         # what needs you, what is blocked, `next:` commands (--all, --json)
lanectl doctor                         # is the estate healthy? repeats collapse; ends with a summary
lanectl backlog list --open            # what is open, and in what state
lanectl backlog new <id> --repo R --title T --scope 'src/**'   # scaffold a draft release
lanectl backlog publish <id>           # lint and release it to the lanes
lanectl run --max 3                    # lanes implement ready releases
lanectl candidates && lanectl train <repo> && lanectl land <train_id>
lanectl deploy run <train_id>          # repos with [deploy]: dev deploy + health before land
lanectl deploy list | reap             # live dev deploys; tear down expired/landed/superseded
lanectl lanes | report | view --html out.html   # caps, precision and cost, management page
lanectl allowance [--read-codex]       # subscription use and resets as the providers report them
lanectl resume [allow|cancel|run]      # work stopped by a usage limit: what waits, until when, why
lanectl tui --repo R                   # read-only Ready/Active/Verification TUI (? keys, --plain for a table)
lanectl focus <id> [--role integrator]  # attribute this Claude session's usage to a release
lanectl tick                           # doctor + deploy reap + run (contrib/systemd timer)
lanectl otel export --out spans.json   # OTLP/JSON spans for an OTel collector
```

Run inside the checkout, or set `$LANECTL_HOME`. A missing or wrong home is an error
(exit 3) that names the path and the fix, never an empty result.

`status`, `ready`, `candidates` and `events` take `--json` (objects with a `schema` field,
e.g. `lanectl.status/v1`, which also carries the precision metrics; `lanectl report` has them
as text). `land`, `reject` and `reap` take `--dry-run` (print the plan, change nothing) and
`--yes`, and end with a receipt line and `next:`.

Interface exceptions: `land`, `reject` and `reap` confirm on a TTY but, off a TTY, act
without `--yes` so unattended callers and existing scripts keep working; `claim-hold`,
`claim-run`, `burn` and `stream` keep their preview-plus-`--execute` convention.

Per-repo gate jobs (`[[repos.<r>.gate_jobs]]`) run in the attempt sandbox after acceptance;
dev deploys (`[repos.<r>.deploy]`) run on passed trains with a stripped environment. See
[stage 3 plan](docs/plans/2026-11-10-stage3-gate-jobs-and-train-deploys.md).

Reported allowance: `statusline-headroom-tee` copies the Claude Code status line JSON from
stdin to stdout and stores its `rate_limits` on the way (`input=$(statusline-headroom-tee)`;
always silent, always exit 0). Codex is asked once per `lanectl allowance --read-codex`.
Several subscriptions on one machine need `$LANECTL_ALLOWANCE_ACCOUNT` set to a plain label
in each. Readings are shown beside the ledger estimate; no admission decision uses them.

### After a usage limit

An attempt that a subscription limit stops is parked as waiting. With permission it continues
by itself after the reset, on the next `lanectl tick` (or `lanectl resume run`):

```sh
lanectl tick --resume-after-limit      # what this run claims may continue once (also on `run`)
lanectl resume allow <release>...      # or give one release one automatic start
lanectl resume                         # what waits, since when, until when, why; what is allowed
lanectl resume cancel <release>...     # or --all: withdraw permission, in every state
```

"Continue" is a new attempt from the same base commit, linked to the stopped one; files the
stopped attempt wrote stay on its `lane/` branch. One permission is one start, and a release
gets at most 2 automatic starts in 5 hours and 6 in 7 days. Over all releases there are at
most 4 in 5 hours (`resume_starts_per_5h` in `governance/integrator.toml`). Only `resume allow`
typed on a terminal clears a release's limit; lanectl cannot tell who is typing, so any program
that runs it on a terminal counts as a person. When in doubt it does not start, and `lanectl resume` says why:

- **What counts as a limit:** Claude Code's error result, or OpenCode's `error` event
  (`provider.go-limit`, else its wording). Codex is not covered. Anything else is an ordinary
  failure.
- **Same work:** the release, its acceptance files, the lane and the repository settings must be
  as they were, also under the same revision number.
- **See it beforehand:** `lanectl resume check` says, without any limit having happened, whether
  a resume could start from this shell now (sign-ins per repository, `main`, the lane's sandbox,
  the cap), and all the reasons if not. It fetches and writes nothing, and says how old its view
  of the remotes is; a question only the OpenCode Console can answer shows as `?` unless you add
  `--ask`. It exits 1 if anything is in the way or unknown.
- **Not already done:** before a start, the release's acceptance tests run on the current main
  (local and remote) in the lane's sandbox and time limit. If they pass, a commit since the base
  names the release, or they cannot be run, you are asked instead. If they fail it starts, from
  the release's base like any new attempt.
- **Same sign-in:** a Claude subscription account or OpenCode Go key, identified by a digest.
  For Claude, any `ANTHROPIC_*` or `CLAUDE_*` variable outside a short documented list (in the
  environment or a settings `env` block), an API key or key helper, anything inside a
  `.config/anthropic` folder, or managed settings with `env`, a key helper or sign-in settings stop the start. For OpenCode,
  an API key, config variable or own provider settings do. An active OpenCode Console account
  (`opencode`) is allowed only if OpenCode says the Console's configuration leaves `opencode-go`
  alone: when it names it, `opencode-go/` models are billed through that account. lanectl starts
  a private `opencode serve` for the question, at most once per tick and not while its log is
  locked; no answer means no start. SIGTERM ends that server, and what a killed lanectl left is
  cleared at the next start. Names are shown, never values.
  Claude settings that only choose a model, a limit, a timeout or the display are allowed; their
  values must be the same at the start as at the stop.
  So run the timer from a plain environment, not from inside a Claude Code session. lanectl
  cannot see what a provider bills on its own side (extra usage, "use balance").
- Without a reset time in the message, OpenCode Go's window length plus 10 minutes is tried
  once; otherwise it waits for an `allowance` reading and goes to you after 8 days.

Permissions and cancellations are in `resume.jsonl` beside the event log. The log gets no new
event types, so lanectl 0.4.0 still reads it (and ignores all of this).

State: `$LANECTL_STATE` (default `~/.local/state/lanectl/events.jsonl`).
Governance and backlog: `$LANECTL_HOME` (a checkout of this repo's main).

`lanectl integrate` advances gate-accepted work only for the explicitly reviewed
`autonomous_classes` in `governance/integrator.toml`. With the default empty list,
`tick` remains worker-only. With classes enabled, a tick integrates before and
after execution: deterministic evaluation, train check, optional dev deploy,
local landing, then canonical GitHub PR publication where configured. Required
CI must pass for the exact PR head. Governance parks remain interactive; the
executor applies no fixes beyond the configured class and line budget, and
`lanectl land` refuses a repair outside the release scope, on protected paths or existing tests.

Landing receipts now include the immutable `landed_sha` and `work_request`.
`train.built.checked_sha` binds successful checks to a commit. Failed or changed
trains cannot land. Older train records are rechecked rather than presumed valid.
`work.synced.pending_close` records a PR completion waiting for fresh canonical
ancestry proof; `noted` records a confirmed tracker note so retries can skip it.
`lanectl work reconcile` retries incomplete tracker effects without landing again.
An old receipt without a landed commit is reported as unknown, never inferred
from today's branch tip. A lost tracker-note acknowledgement may still produce
a duplicate note: tracker status convergence is idempotent, while note delivery
has no owner-provided idempotency key.

After an integrator fix, run `lanectl recheck <train_id>` to record a fresh check
bound to the updated commit, then redeploy that tip before landing where required.
Manual execution of the repository check alone does not update the proof receipt.

Configured Vuoro repositories require a complete Work release whose reference
names that repository. Native children and setup commands do not inherit the
configured coordination token environment variables. A lease guard covers native
execution, gates and immediate authorized integration; authority loss cancels the
process group and named sandbox service. Candidate acceptance does not settle
Work. Successful settlement is reported only after landing (and canonical PR
proof where configured), using the actual train check receipt; closure also
requires a fresh owner read reporting done/accepted. Awaiting verification remains
pending. `lanectl work reconcile` retries exact owner-journal completion after a
restart without substituting operator tracker status writes.

Verify an exact pending Work item without claiming it:
`lanectl coordinate example --work-item 123` checks that item 123 is pending at
the configured Work owner (use the ID from that owner's workspace) and creates
no run, lease, event log or journal. Preview the release itself with `claim-run`.
The optional served lane event stream probe is distinct:
`lanectl coordinate example --require-stream-read` requires an authorized read
of the repository's control stream.

For a served event stream, autonomous effect execution additionally requires
`integrator_host` in the reviewed integrator policy to match this host's kernel
hostname. Other hosts may admit workers using atomic stream CAS but cannot deploy,
publish or land trains. Admission conflicts are recomputed before any worker
starts; external effects are reconciled from receipts instead of blindly replayed.

Ticks also recover abandoned attempts before admission. New claims record the
runner's kernel birth identity and named sandbox unit. Automatic recovery needs
both proof that the recorded same-host process is gone or its PID was reused,
and proof that its sandbox is inactive; age alone is insufficient. Foreign-host,
legacy and unreadable liveness remain unknown for owner/manual reconciliation.
A recovered incomplete gate set is requeued to rerun acceptance, never promoted
to a candidate merely because the gate records present so far passed.

Worker sandboxes also mount the resolved coordinator state directory, governance
home and canonical target checkout read-only. The attempt checkout is the only
write exception; status and journal updates remain coordinator operations outside
the worker namespace.
