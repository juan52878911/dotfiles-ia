# delega — architecture and module contracts

delega runs Claude Code **workers** (headless `claude -p`, stream-json) on behalf of an
**orchestrator** (a Claude Code session, usually on another account), on this machine or on
**nodes** reached over SSH. It enforces hard caps per job, a daily budget, account usage
windows, identity checks and a forbidden-terms scan, and gives the orchestrator a two-way
channel with each worker.

Python ≥ 3.11, **stdlib only** (the same code runs on nodes as a single `delega.pyz`).
Every module exposes `main(argv) -> int` (or `main_<command>` when a module serves several
commands) and is reached through `delega <command>` (`src/delega/__main__.py`).

## Concepts

- **Profile** = one account + its policy. Fields: `owner = "self"` (mandatory), `launcher`
  (argv prefix, default `["claude"]`), `config_dir` (exported as `CLAUDE_CONFIG_DIR`),
  `identity.expect_email` / `identity.expect_email_domain`, `repo_match`, `git`, `model`,
  `nodes`, `auto_order`, `compute`, `forbidden_terms_file`, `allowed_engines`, `node_bundle`, `policy.*`.
  A job is born with a profile and never changes it: **no failover or rotation between
  accounts** (`config.validate()` refuses it).
- **Node** = SSH alias + capacity: `ssh`, `max_jobs`, `min_disk_gb`, `profiles`,
  `workdir` (relative to the node's `$HOME`, default `delega`), `jobs_subdir` (default `jobs`),
  `python`, `launcher` (default `["claude"]`; the profile launcher is only used on this machine), `runner = "host" | "docker" | "kindling"`, `config_dirs = {profile = "path"}`, `docker_image`.
  A **kindling** node (`ssh` = the kindling host) runs each job in its own microVM `delega-<id>`
  cloned from `golden` (default `claude-{repo}`; built with `nodes/kindling/golden.sh`). Its channel,
  pyz and checkout (`vm_repo`, default `wt`) live inside the VM; `remote.ssh/scp_*` reach them through
  `kling exec`/`kling cp` when the node dict carries `vm` (`remote.job_node(cfg, meta)` adds it from
  meta `VM`). HEAD travels as a bundle on top of `golden_base_ref`, the branch comes back as a bundle
  (a file, through `kling cp`: never stdout, which `kling exec` cuts at 8 MiB), and the VM is removed
  when the job ends (`keep_vm` to keep it). Every job VM is created with `-ttl` = cap-min + grace +
  `kindling.ttl_margin_min`, `-on-ttl freeze` (`remove` with `--db`: real data is never left frozen)
  and labels `delega.job=<id>`, `delega.owner=<owner>`, so the host stops it even if this machine dies. The token comes from
  `token_command`, goes through ssh stdin and `kling exec -e` into the worker (broker
  `DELEGA_KEEP_ENV`): never on a disk. No `--resume` (the VM is gone), no `--requires`; picked by
  `--node auto` only when listed in the profile's `nodes` (then first, see **Node selection**).
- **Compute** = an external provider a job may need (`--requires <name>`): `kind = "gcp-adc"`
  (`adc_path`, refresh-token check without printing it), `"env"` (`var`), `"command"`
  (`check = [argv]`, exit 0 = ok). `fix_hint` is printed when the check fails. A profile's `compute` list
  is also **watched**: a host node where one of them is `expired` is refused by `select`, `nodes` and
  `doctor --batch` even for jobs without `--requires` (`missing` is not a reason then).
- **Node selection** (`--node auto`, `nodes.select`): the profile's `auto_order` (default
  `["kindling", "host", "docker", "local"]`; entries are runners or node names; profile nodes no entry
  names go after the listed ones; `local` is always last) is tried group by group, probing only until a
  group yields a node. Kindling fits jobs without `--requires`, without `--heavy` and whose repo golden
  exists (`kling template ls -q`), and wins by fewest live VMs; hosts win by free RAM minus
  `reserve_mb_per_job` per live job. Every node refused by its probe is recorded with
  `audit.record(cfg, "refused", scope="node", stage="select"|"batch", node, kind, reason, fix)`.
  `--db` keeps its own route (`databases.kindling_node`: always the kindling node, data golden or volume).
- **Golden fingerprint**: `golden.lock_fingerprint(repo, rev)` = sha256 over (path, blob id) of the
  lockfiles tracked at `rev` (`package-lock.json`, `pnpm-lock.yaml`, `yarn.lock`, `poetry.lock`, `uv.lock`,
  `requirements*.txt`, `go.sum`, `Cargo.lock`, `Gemfile.lock`… anywhere in the tree; "" if none). `golden
  build` stores it as `lockfp` in the golden's record in `kindling.json` (kling templates take no labels).
  A kindling launch calls `golden.ensure_fresh`: same fingerprint → silent; different → warning and
  `golden_stale` in the audit, and with `--rebuild-golden` or policy `golden.auto_rebuild` a rebuild before
  the VM is cloned, under a per-golden lock (a failed rebuild refuses the job); no record → a warning,
  or a rebuild when one was asked for.
- **Project** = `[projects."owner/repo"]` matched against the `origin` remote: `policy.*`
  overrides (e.g. `budget.day_usd`), `verify = [commands]`, `branch_prefixes`, `databases.<name>`.
- **Database** = `[projects."owner/repo".databases.<name>]`: `engine` (postgres, mariadb, mysql, redis,
  mongo, sqlite), `version`, `database`, `volume` (default `db-<repo>-<name>`), `attach = "always"|"ask"`,
  `mode = "auto"|"golden"|"volume"`, `env = {VAR = "{url}"}` ({host} {port} {user} {password} {database}
  {url} {path}), `node`, `profile` (the account whose jobs may get it; default: the profile whose `repo_match`
  takes the repo — any other profile is refused in run, sandbox and golden db). Only on kindling nodes (`--db` elsewhere is refused). The dump lives in a kindling
  **volume** (`dump.<ext>.part-*` + `MANIFEST`, written once by `delega db volume create|refresh`, never
  mounted read-write after); a **seed sandbox** `delega-seed-<volume>` mounts it read-only and sleeps
  frozen; jobs copy the parts VM to VM through the host and `delega-db` (`src/delega/data/dbctl.sh`, run
  as root in the VM) restores them on the VM's own disk. A **data golden** `<golden>-db` (`delega golden db`)
  is the golden with the databases restored and running, frozen: `mode = "auto"` clones it while it holds
  the same databases, the volumes' sha256 match and the base golden is not newer; otherwise it restores
  from the volume and says why. Restored templates cannot take new disks, hence the copy instead of a mount.
- **Policy** keys (dotted under `[policy]`, see `config.DEFAULTS`): `job.max_min`,
  `job.max_turns`, `job.max_usd`, `job.grace_s`, `stall_s`, `answer_wait_s`,
  `resume_max_min`, `max_local_jobs`, `expected_hours`, `node.max_load_pct`,
  `node.min_disk_gb`, `node.min_mem_mb`, `node.reserve_mb_per_job`,
  `permission_mode.default`, `permission_mode.deny`, `budget.day_usd`,
  `quota.window_5h_pct`, `quota.weekly_pct`, `lint.require`, `lease.renew_s`, `lease.stale_s`,
  `golden.auto_rebuild` (default false), `ssh.retries` / `ssh.retry_s` / `ssh.retry_max_s` (waiting for a
  remote job: 5 retries, 30 s doubling up to 300 s), `kindling.ttl_margin_min` (30).
  Read them only through `cfg.policy(key, profile, project)`.

`config.load()` → `Config` with `.locale`, `.state_dir`, `.owner_name`, `.profile(name)`,
`.profile_for(repo_dir)`, `.project_for(repo_dir)`, `.policy(key, profile, project)`,
`.node(name)`, `.nodes_for(profile)`, `.compute`, `.projects`.

## Files

### Orchestrator side: `<state_dir>/<job_id>-<repo>/`

`job_id` = `YYYYMMDD-HHMMSS-<pid>`. Contents: `brief.md`, `meta`, `run.sh` (remote), copies of
the channel files after the job ends, `fetch.log`, `waiter.pid` (pid of the local process
waiting for a remote job).

`meta` is `KEY=VALUE` lines, later wins (`util.read_meta`, `util.add_meta`). Keys:
`NODE` (node name or `local`), `VM`, `GOLDEN`, `DBS` (`name:volume@sha,…`), `DB_MODE`, `CHANNEL` (local: absolute path of the channel dir; remote: path
relative to the node's `$HOME`), `BRANCH`, `BASE` (sha the job started from), `OWNER`
(orchestrator label), `PROFILE`, `ACCOUNT` (verified email), `PROJECT`, `ZONE` (comma-separated
globs), `CLAUDE_VERSION`, `DELEGA_VERSION`, `PYZ_SHA`, `BUNDLE_SHA`, `CONFIG_SHA`, `SESSION`,
`END` (epoch; present = closed), `DISCONNECTED` (epoch the waiter lost the host, rc 96: the job
stays open, its VM untouched, until `adopt`/`recover`). Legacy keys (`HOST`, `RJOB`, `RAMA`, `DUENO`, `FIN`) are
mapped on read.

Other state files: `sessions.jsonl` (`{session_id, node, worktree, branch, profile, job}`; also
read legacy `sesiones.tsv`: `session_id\thost\twt\tbranch`), `audit.jsonl` (append-only,
`{ts, event, job, profile, account, node, branch, base, project, owner, cost_usd, ...}` with
events `launch`, `end`, `disconnected`, `resume`, `handoff`, `integrate`, `refused`, `scan`, `db_volume`, `golden_build`,
`golden_db`, `golden_rm`, `golden_stale`, `sandbox_up|freeze|thaw|rm|save`; kindling launches carry `vm`, `golden`,
`dbs = [{name, engine, volume, sha, mode, check}]`), `kindling.json` (what delega made on each kindling host, keyed by its ssh alias whichever node — account —
reached it; records keyed by node name are migrated on read:
`volumes` {host/volume: sha256, bytes, format, engine, updated}, `goldens` {node/name: built, base, dbs,
lockfp},
`sandboxes`), `limits.tsv` (quota
history; legacy `limite.tsv`), `queue.jsonl`, `.select.lock/` (node selection lock dir).

### Channel dir (where the worker runs: local job dir, or `~/<workdir>/<jobs_subdir>/<id>/` on a node)

| File | Writer → reader | Content |
|---|---|---|
| `inbox.jsonl` | orchestrator → broker | `{ts, text}` per message, injected as `[orchestrator] …` |
| `notices.jsonl` | worker → orchestrator | `{ts, kind: milestone|blocker|question, text}` |
| `progress.log` | broker | `ts\tTYPE\ttext` (types below) |
| `state.json` | broker | `{state, start, last_event, last_action, tools, turns, alerts, messages, session_id, rc, pid, model, cost_usd, cap, cap_ts, caps}` |
| `lease.json` | broker | `{pid, host, renewed}` renewed every `lease.renew_s` |
| `events.jsonl` | broker | raw stream-json |
| `result.json` | broker | last `result` event |
| `results.jsonl` | broker | `{ts, result, is_error, cost_usd}` per result |
| `summary.json` | broker at END; else the Mac (`jobs.ensure_summary`) | `{session_id, rc, model, duration_min, messages, tools, alerts, cost_usd, cap, start, end}`; a synthetic one (from `state.json`/`result.json`, broker killed, start failure, broker lost, `adopt`, `reconcile`) adds `synthetic: <reason>`. Every closed job has one |
| `nod.jsonl` | broker, `notify` | Nod v1 envelopes of the job (see *Nod bus*); copied back and forwarded by the Mac. `nod.sent` = lines already forwarded, `nod.down` = collector failed recently |
| `forbidden.txt` | launch (optional) | terms redacted from notices/progress |
| `context.md` | launch → broker | the job's facts (id, node, VM, golden, profile, account, caps, budget, branch, databases and the rules for real data); appended to the worker's system prompt |
| `notify` | broker | executable the worker calls: `notify milestone "<text>"` |
| `rc` | broker | exit code |

Legacy names (`buzon.jsonl`, `avisos.jsonl`, `progreso.log`, `estado.json`, `eventos.jsonl`,
`salida.json`, `resultados.jsonl`, `resumen.json`, `avisar`) are read through
`util.channel_file()`; new jobs write only the English names.

`progress.log` types: `START`, `TOOL`, `TEXT`, `MESSAGE`, `RESULT`, `END`,
`NOTICE:milestone|blocker|question`, `ALERT:stall|loop|errors|no_answer|undelivered|cap|cap_cut`.
`watch` adds `ALERT:dead` when the broker is gone without END. Legacy Spanish types
(`AVISO:hito`, `ALERTA:atasco`, `RESULTADO`, `FIN`…) must still be understood by `watch`/`ps`.

### On a node: `~/<workdir>/`

`<repo>.git` (bare; HEAD pushed as `refs/heads/delega-base/<id>`), `<jobs_subdir>/<id>/wt`
(worktree on the job branch, default `delega/<id>`), `delega.pyz`, `bundles/<profile>/`.

## Nod bus (`nod.py`)

delega emits **Nod v1 envelopes** (`~/Documents/GitHub/nod/docs/nod-v1.md`), one per line, one event per
envelope: `source = {instance: "delega", host: "delega", run, host_version, machine, profile, privacy: "completo"}`,
event `{seq, ts (ms), type, session = task = job id, data}`. Every `data` carries what is known of
`job, owner, profile, node, branch` and goes through the forbidden-terms redaction (channel `forbidden.txt`; on the
Mac also the profile's `forbidden_terms_file`) before it is written anywhere.

| `type` | Emitted by | `data` |
|---|---|---|
| `job.launch` | `audit.record("launch")` (Mac) | `node, branch, base, project, vm, golden` |
| `job.notice` | broker `notify` | `kind` (milestone, blocker, question), `text` |
| `decision.request` | broker `notify` question / blocker, besides `job.notice` | `kind, text, recommendation` (when the notice says «Recomendación:» / «Recommendation:» …), `deadline` = ts + `answer_wait_s` (ms), `reply_cmd` = `delega say <job> "<respuesta>"` |
| `job.alert` | broker `ALERT:*`; `audit.record("refused")` | `kind` (stall, loop, errors, no_answer, undelivered, cap, cap_cut, refused), `text`; refused adds `reason, rc` |
| `job.result` | broker `RESULT` | `text, is_error, cost_usd, session_id` |
| `job.end` | `audit.record("end")` (Mac: run, `_finish`, adopt, reconcile) | `cost_usd, rc, node, branch, reason` |

Sequence: channel events use `run = sha1(job id)[:8]` and `seq` = line number in the channel's `nod.jsonl`;
Mac events use `run = sha1("mac:" + state_dir)[:8]` and `<state_dir>/nod.jsonl`. Re-sending a line keeps its
identity `(instance, run, seq)`, so consumers deduplicate.

Sinks: append to `NOD_EVENTS_FILE` (default `~/.local/state/nod/events.jsonl`, what chrono's `nod` source reads)
and `POST <NOD_COLLECTOR_URL>/v1/events` (default `http://127.0.0.1:8787`, empty = no POST, `NOD_COLLECTOR_TOKEN`
→ bearer) with a 0.5 s timeout; after a failed POST the channel skips POSTs for 60 s (the file keeps all).
`DELEGA_NOD=off` disables everything. Where: a **local** job's broker (`DELEGA_NODE` = local) forwards at once;
on a **node** the broker only writes the channel's `nod.jsonl` (nodes do not see the Mac's collector) and the
Mac pulls it (`tail -c +N` over ssh/kling, complete lines only, under `nod.pull.lock`) and forwards it: the
waiter on each `wait_for_rc` poll, `watch` / `watch --bus` for jobs without a live waiter (every
`DELEGA_NOD_PULL_S`, 10 s), and the copy-back at the end. The Mac fills `owner` (and node, branch, profile)
from the job's meta: a node does not know them.

`delega watch --bus [--all] [--from-start]` follows the Nod events file and prints one line per delega event of
`$DELEGA_OWNER` (or the folder name): `HH:MM:SS [job] type[:kind] text`, decisions with their `reply_cmd`. One
`Monitor` on it replaces one `watch` per job.

`delega spend --check [day|all]` compares the cost in the summaries of ended jobs with the `cost_usd` of the
audit's `end` records (last per job) and exits 1 with a warning when they differ by more than 2 %, listing jobs
without an audit end, audit ends without a job dir, and jobs whose costs differ.

## Module contracts (public functions other modules may call)

- `broker`: `main(argv)` with `run <channel> <brief> -- <claude argv…>`, `notify <channel> <kind> <text>`,
  `say <channel> <text>`, `status <channel>`, `watch <channel> [label] [--all]`, `limits <channel…>`,
  `metrics <channel>`. Env: `DELEGA_JOB_MAX_MIN`, `DELEGA_JOB_MAX_TURNS`, `DELEGA_JOB_MAX_USD`,
  `DELEGA_JOB_GRACE_S`, `DELEGA_STALL_S`, `DELEGA_ANSWER_WAIT_S`, `DELEGA_LEASE_RENEW_S`,
  `DELEGA_LOCALE`. Appends the channel's `context.md` to the system prompt after the protocol. Removes `CLAUDE_*`/`ANTHROPIC_*` from the child env **except**
  `CLAUDE_CONFIG_DIR` and those listed in `DELEGA_KEEP_ENV` (legacy `ORQ_CONSERVAR`).
- `nodes`: `probe(cfg, node, profile, requires=()) -> dict` with
  `{ok, reason, fix, email, mem_mb, disk_gb, load_pct, containers, claude_version, pyz_sha,
  python, os, compute: {name: "ok"|"expired"|"missing"|"error_…"|"unknown"}}` (kindling adds `vms`);
  `probe(…, watch=[compute])` / `local_probe(cfg, profile, requires=(), watch=())` also check watched
  compute (`watched(profile, requires)`); `select(cfg, profile, requires, live_counts, on_choice=None,
  say=print, job={"repo", "heavy"}) -> node name | "local"`; `auto_order(profile)`. CLI: `delega nodes
  [--requires X]`.
- `remote`: `ssh(node, cmd, input=None, timeout=…) -> CompletedProcess`, `scp_to(node, src, dst)`,
  `scp_from(node, src, dst)`, `ensure_pyz(cfg, node) -> sha`, `push_head(repo_dir, node, job_id)`,
  `make_worktree(node, repo, job_id, branch)`, `fetch_branch(repo_dir, node, repo, branch)`.
  SSH options: `BatchMode=yes, ConnectTimeout=5, ServerAliveInterval=30`. Never copy
  credentials (`~/.claude*`, `~/.config/gcloud`, `~/.ssh`, `.env`) — a test enforces it.
- `jobs`: `job_dirs(cfg) -> [path]`, `resolve(cfg, pattern) -> path` (`last` = newest),
  `alive(cfg, job_dir) -> bool` (END absent and: local → lease fresh or pid alive; remote →
  `waiter.pid` alive, else meta newer than 12 h), `live_counts(cfg) -> {node: n}`,
  `reconcile(cfg) -> [(job_dir, action)]` (close dead local jobs, report orphaned remote ones; a
  `DISCONNECTED` job is reported as `disconnected`, never closed),
  `adopt(cfg, job_dir)` (waits for the rc, also of a `disconnected` job, and brings the branch),
  `recover(cfg, job_dir, force=False)` (no wait: rc read in the VM — 97 if none and the lease is stale;
  refuses while the lease is fresh unless force — then the same close as adopt: channel, branch via
  `kling cp`, scan, END, VM deleted), `gc(cfg, node_names=None, yes=False)` (VMs `delega-*` whose job has
  END or is not in this state_dir: listed, deleted with yes; other orphans are listed with `recover`; VMs with only the old `delega.owner` label are listed as «old label, delete by hand», never deleted), `close_job(job_dir, reason, cfg=None, rc=None)` (END + summary; with cfg, audit `end`),
  `ensure_summary(job_dir, rc, reason) -> dict`; CLI `ps [--all] [job]`, `say <job> <text>`,
  `watch [--all] [--from-start] [--bus] [job…]`,
  `adopt <job>`, `recover <job> [--force]`, `gc [--node n]… [--yes]`. Default scope = jobs whose `OWNER` equals `DELEGA_OWNER` or the basename of `$PWD`.
- `launch`: `main(argv)` = `delega run <repo> <brief> [--node auto|local|<n>] [--profile p]
  [--requires c]… [--resume sid [--force-resume]] [--mode m] [--model m] [--worktree n]
  [--branch b] [--owner o] [--cap-min n] [--cap-usd n] [--cap-turns n] [--zone glob]…
  [--db name|all]… [--db-mode auto|golden|volume] [--heavy] [--rebuild-golden] [--no-lint] [--over-budget] [--allow-version-skew]`.
  `wait_for_rc(cfg, node, chan, poll_s)`: every poll goes through `ssh_retry` (rc 255/124 = ssh failed:
  retried per `ssh.*`; any other rc is an answer). Codes: 98 not started, 97 broker lost, 96 no contact
  with the host after every retry → `DISCONNECTED` in meta, audit `disconnected`, VM kept, message with
  `delega adopt <id>`. `wait_and_finish(cfg, job_dir, poll_s=None, rc=None)` (rc given = `recover`: no wait).
  A failed branch fetch prints the first line of `fetch.log`.
  Exports `DELEGA_JOB_ID`, `DELEGA_NODE`, `DELEGA_PROFILE`, `DELEGA_BRANCH` (and the databases' variables). `lint_brief(text, locale) -> [missing]`,
  `zones_from_brief(text) -> [globs]`.
- `quota`: `limits_from_channels(dirs) -> [records]`, `capacity(cfg, profile) -> dict`; CLI
  `quota [--profile p] [--hours h]`.
- `spend`: `job_cost(job_dir) -> float|None`, `total(cfg, day, profile=None, project=None) -> float`,
  `check(cfg, day) -> {summaries, audit, diff_pct, ok, missing_audit, missing_summary, differ}`;
  CLI `spend [YYYYMMDD|all] [--by profile|project|owner] [--total] [--check]`.
- `nod`: `channel_emit(channel, type, data, terms)`, `from_progress(channel, tipo, text, extra, terms)`,
  `decision_request(channel, kind, text, answer_wait_s, terms)`, `from_audit(cfg, rec)`,
  `forward(dir, meta=None, terms=None) -> n`, `pull(node, chan, job_dir)`, `pull_and_forward(cfg, job_dir)`,
  `watch_bus(cfg, owner, from_start, …)`, `envelope(…)`. Never raises into a job.
- `scan`: `load_terms(path) -> [str]`, `scan_text(text, terms) -> [term]`,
  `redact(text, terms) -> str`, `scan_branch(repo_dir, branch, base, terms) -> {files, commit_lines}`;
  CLI `scan <repo> <branch> [base]` / `scan --text <file>` (exit 9 on hits; never prints the matched text).
- `handoff`: CLI `handoff <job> [out.md]`.
- `queue`: CLI `queue add <repo> <brief> [--prio n] [-- run options]`, `queue ls`, `tick [--adopt]`.
  `delega run` on a full node (probe `resources`, `max_jobs`, `max_local_jobs`, or `kling run` saying
  `doesn't fit`) raises `Full`: rc 6, the job folder is removed (audit event `full`) and `add_once`
  queues the brief unless the same repo, brief and options are already queued (`queue.when_full`:
  `queue` | `fail`). `tick` launches with `DELEGA_FROM_QUEUE=1`, so a full node fails back (rc 6) and
  the item stays queued instead of being queued again.
- `integrate`: CLI `integrate <repo> <branch> [--into main]`: `git merge-tree --write-tree` dry run,
  then the project's `verify` commands in a temporary worktree.
- `kindling`: `probe(cfg, node, profile, requires)` (same shape as `nodes.probe`; `vms` = VMs with a live job,
  `orphans` = [(vm, why)]; full → fix `delega gc --node n`), `host_vms(node) -> [(vm, state)]`,
  `classify(cfg, node, vms) -> (active, orphans)` (active: job here without END, VM running and lease inside it
  renewed within `lease.stale_s`, or no lease yet within 15 min of launch; why: ended, unknown, frozen, stale,
  no_lease), `ttl_min(cfg, caps, profile, project)`, `has_golden(node, repo)`,
  `create(node, vm, image, ttl=None, on_ttl="freeze", labels=None)`, `destroy`,
  `push_head`, `make_worktree`, `fetch_branch`, `start_worker`, `read_token`.
- `databases`: `specs(cfg, project)`, `select(cfg, project, wanted)`, `env(dbs)`, `kindling_node(cfg, profile,
  dbs, node_opt)`, `plan(cfg, node, golden, dbs, mode) -> (mode, image, why)`, `attach(cfg, node, vm, dbs, mode)
  -> [records]`, `volume_load(cfg, node, spec, source, kind, fmt, size, refresh)`, `bake(cfg, node, golden, dbs)`;
  CLI `db [--node n] ls | volume create|refresh <name> --from-host|--from-host-cmd|--from-file|--from-cmd … | volume rm <name> --yes`.
- `golden`: `lock_fingerprint(repo_dir, rev)`, `ensure_fresh(cfg, profile, node, project, repo_dir, name, rebuild)`;
  CLI `golden build [repo] [--engines …] [--dry-run]` (runs `nodes/kindling/golden.sh` with the node's and
  profile's settings and the project's engines), `golden db [repo] [--db n]…`, `golden ls`, `golden rm <name> --yes`.
- `sandbox`: CLI `sandbox up <name> [repo] [--db n]… [--ttl 30m] [--egress allowlist|none|internet]`, `exec <name> [--root]
  -- cmd`, `shell`, `env`, `freeze|thaw|rm <name>…`, `save <name> <template>`, `ls`. VMs are `sb-<name>`.
- `context`: `render(…) -> str`, `write(job_dir, text)`, `job_env(job_id, node, profile, branch)`.
- `sync`: CLI `sync [--profile p] [--tar file] [node…]`: tar the profile's `node_bundle` (CLAUDE.md, hooks/,
  agents/, skills/, rules/, commands/, output-styles/, settings.json, plus `bundle_skills` dirs) into the node's `~/.claude` (or its `config_dirs[profile]`). A `home/` dir in the bundle is unpacked relative to `$HOME`;
  the profile's `bundle_post_sync = ["cmd", …]` run on the node after unpacking (e.g. to merge settings.json).
  A rendered node-rules section is appended to CLAUDE.md; credential-like files are never sent; `--dry-run` lists what would go.
- `audit`: `record(cfg, event, **fields)` (launch, end and refused also go to the Nod bus); CLI `audit [job|branch]`.
  Every refused launch is recorded (`refused`, `reason`, `rc`), also a crash before the worker starts; every
  close records `end` with `cost_usd`.
- `metrics`: CLI `metrics start|stop [node…]`, `metrics report [pattern] [--orchestrator transcript.jsonl]`.
- `doctor`: CLI `doctor [repo] [--profile p]`: checklist with ✓/✗ and the exact fix command;
  `doctor --batch N [repo]` runs `preflight.batch(cfg, profile, n, repo_dir)`: per node disk, load, RAM,
  identity, watched compute, claude MAJOR.MINOR, `kling ps`, free slots and the repo golden; refused nodes
  go to the audit; exit 0 when the nodes that pass have room for N jobs.

### Orchestration memory, waves and escalation

- `mem`: one SQLite database per organization (`flujos`, `tareas`, leases, append-only log), reached through
  ssh (`ssh <server> delega mem <order> --json`) or locally. `MemClient` is the Python door; writes carry the owner
  of the lease and a fenced owner gets rc 9.
- `wave`: `plan <flujo> <ola.tsv>` validates (disjoint zones, known deps) before writing; `step <flujo>` is idempotent
  and only moves the lowest wave that is not all `hecha`: reconcile ended jobs (`ok`/`rojo`), launch ready tasks up to
  `--par`, integrate into `--into` one by one when the wave is green (rc 7: one fix job; rc 8: `bloqueada`). `status` reads it.
  `jobstate` is the read-only `delega job-state` another daemon asks over ssh.
- `queue.main_daemon` (`delega tick --daemon`): holds the org's lease (`LEASE_TTL_S`), calls `wave step` and
  the queue's `tick` on an interval, runs `prune` once a day, and a daemon that takes the lease over asks the
  `lanzador` host where each job stands instead of judging from its own disk.
- `relevo`: `derive_config` (the node's config, never the keychain `token_command` nor another profile),
  `origin` (the node's bare repo) and `escalate`: the second `rojo` of a task asks ONE capped Claude, once
  per task. `relevo_mem` is that Claude's only door to the memory.
- `prune`: dry-run by default; writes a `prune.rama` event with the sha before deleting, never touches a branch
  with an open PR, a protected state or a moved tip; `--restore` recreates it.
- `engines/pi`: the Pi engine writes the same channel files as the broker; `refuse_reason` applies
  `allowed_engines`. `--effort` only reaches claude.
- Queue and quota: `queue.room` honours an item's pinned `--node` and the node's `max_jobs`; a full item backs
  off 60 s doubling to 30 min (`retry_at`, `note_full`). `quota.node_slots` on kindling reserves
  `kindling.vm_mem_mb(node)` plus 384 MiB per job. A zone clash is a `Full` (rc 6) except for read-only roles.
- `sync`: `stage` writes `.delega-manifest.json` (sha256 per file and an aggregate); `sync_node` runs `PRUNE_PY` on
  the node to remove what the previous manifest had and the new one lacks (never `CLAUDE.md` or `settings.json`);
  `bundle_hash(cfg, prof)` is what `doctor` compares with the node's manifest.
- `clean`: `clean()` for job directories and `purge_bundles()` for local `out.bundle` of closed, fetched jobs
  older than 14 days. `nodes/systemd/` runs it daily.

## Tests

`python3 -m unittest discover -s tests` (stdlib unittest). `tests/fakes/claude` emits
stream-json and is driven by env vars (see the file). `tests/fakes/ssh` and `tests/fakes/scp`
run commands locally under a temporary `$HOME` so the remote flow can be tested end to end; while
`$FAKE_NODE_HOME/.ssh.fail` holds N > 0 (or `always`) ssh fails with rc 255 (N times). The tests set
`DELEGA_SSH_RETRY_S`/`_MAX_S` to hundredths of a second.
`tests/fakes/kling-bin/kling` fakes machines (one cloned from a golden at a time, any number of loaders and
sandboxes), volumes, snapshots, templates and `cp`/`exec` with path mapping (`run` records `-ttl`,
`-on-ttl`, `-label`; `exec` cuts stdout at 8 MiB like the real one); `stub_broker.py` takes
`STUB_WAIT_FILE` (keep running, renewing the lease) and `STUB_BIG_MB` (commit a branch bigger than 8 MiB); `fake-dbctl` stands for
`delega-db` and `split` for GNU split. `tests/nod_sandbox.py` (imported first by every test module) points `NOD_EVENTS_FILE` to
a temp file and empties `NOD_COLLECTOR_URL`: a test run never writes the real Nod file nor POSTs to :8787.
