# Changelog

All notable changes to this project are documented here. Format: [Keep a Changelog](https://keepachangelog.com/),
versioning: [SemVer](https://semver.org/).

## [Unreleased]

### Changed
- ssh and scp reuse one connection per host for a minute (`ControlMaster`); `DELEGA_SSH_MUX=0` turns it off.
  A kindling job makes ~70 calls: 25 s of connections become 11 s.
- Waiting for a remote job: the node waits for `rc` itself, up to the poll interval, and answers as soon as it
  appears. The end of a job is seen within a second instead of up to 20 s later.

### Fixed
- kindling: a job branch with no commits past the base came back as a bundle of the whole history (68 MB on
  a real repo); now it is the tip alone, with the base's parents as prerequisites.

## [0.2.0]

### Security
- `allowed_engines` per profile (default `["claude"]`) replaces the deny-list; Pi/MiniMax needs `"pi"` there and
  is refused in repos of a profile that forbids it. `forbidden_engines` still vetoes.
- A `--profile` / `DELEGA_PROFILE` other than the one whose `repo_match` takes the repo is refused.
- `git.strip_trailers` defaults to true: workers' commits lose Co-Authored-By / "Generated with" trailers.
- Hooks: `damage-control` also catches global git options, `+branch` refspecs, `find -delete` and `~/.ssh`
  through Bash, and warns when the local rules fail to load; the new `datos-privados` hook checks commits
  and pushes against the private list that lives outside the repo.
- The audit `launch` event records `engine`, `model` and, with `--effort`, the effort.

### Changed
- Zone clash: a job whose zone overlaps a live one in the same repo is queued (rc 6, `Full`) instead of
  refused. `reviewer` and `summarizer` are read-only and exempt. The brief lint (`lint.zone`, default
  `error`) asks for a zone when another job is live in the repo.
- Queue retries: an item with `--node` waits for that node and respects its `max_jobs`; each retry waits
  twice as long (60 s up to 30 min) and a full node no longer blocks the rest of its profile.
- Refusal audit: `refused` events carry profile, node and repo; the "full" messages state the live count
  and the cap that was reached.
- Kindling quota: slots on a kindling node reserve the microVM's real memory (`golden_mem`, default 4G)
  plus 384 MiB, not a fixed 1500 MB per job. `host_mem_mb` is an optional key of the node.
- `golden_stale` warns once per fingerprint.
- Bundle sync writes `.delega-manifest.json`; the node drops what the bundle no longer ships (only files it
  put there before) and `doctor` compares the manifest hash with the node's.
- CI lives at the repo root (`working-directory: delega`), adds a job for the hook tests, pins ruff and
  names its rules (`E4,E7,E9,F`).
- Duplicated helpers (`globs_overlap`, `_git`, `redact`) are unified and dead code removed.
- `delega prune` only looks at the jobs of its own org, starts a branch's clock at its first sight, keeps a branch
  whose tip no local checkout has, exits 2 when the org cannot be told, protects `rojo` tasks, pins the commit under
  `refs/delega/pruned/<branch>` before deleting, stops compose projects without `-v` (only the volumes their
  containers mounted are removed) and no longer runs `docker builder prune`.
- `fusionar-settings.py` quotes the Python path and only rewrites hooks that live in `~/.claude/hooks/` or
  `$CLAUDE_CONFIG_DIR/hooks/`; `delega doctor` checks that the interpreters of the hooks exist.
- Sync never removes files through a symlinked directory and warns when two profiles share a config dir.
- A kindling node without `host_mem_mb` uses the probed host memory; `golden_mem` accepts `4GB` / `4Gi`.

### Added
- `delega run --effort low|medium|high|xhigh|max` (claude only; other engines warn and ignore it).
- `delega prune`: lists and, with `--yes`, deletes expired delega branches, job directories and docker
  leftovers after 7 days; dry-run by default, refuses branches with an open PR, records the sha first and
  can restore (`--restore`). The `tick --daemon` cycle runs it once a day.
- `delega clean` also purges local `out.bundle` files of closed jobs older than 14 days
  (`--bundles-older-than`); `nodes/systemd/` has a `systemd --user` timer that runs `delega clean --yes` daily.
- Hooks: one dispatcher (`claude/hooks/despachar.py`) runs damage-control, chrono-primero, delega-scan,
  delega-pr-gate, no-cat-grande, datos-privados and agente-modelo in one Python process; the first block
  wins and the messages are the same. `agente-modelo` blocks an `Agent` call without `model` (except
  `fork`). `modelo-orquestador` also warns when `modelSettings.*.autoCompactWindow` is above 300000.
- Waves, central memory and escalation (`delega mem`, `wave`, `relevo-mem`, `tick --daemon`) and the Pi engine,
  documented in the README and ARCHITECTURE.

### Also in 0.2.0
#### Changed
- Engines are an allow-list: `allowed_engines` per profile, default `["claude"]`; Pi/MiniMax needs `"pi"` there.
  `forbidden_engines` is still read and vetoes.
- `delega run` refuses a `--profile` / `DELEGA_PROFILE` other than the profile whose `repo_match` takes the repo.
- `git.strip_trailers` defaults to true: workers' commits lose Co-Authored-By / "Generated with" trailers.
- The audit `launch` event records `engine` and `model`.

#### Added
- Databases in kindling jobs: `[projects."owner/repo".databases.<name>]` (postgres, mariadb, mysql, redis,
  mongo, sqlite) and `delega run --db <name>|all [--db-mode]`. The dump lives only in a kindling volume
  (`delega db volume create|refresh|rm|ls`, streamed from the host or through ssh, verified by sha256,
  refresh keeps a snapshot); each job restores it inside its own VM from a frozen read-only seed sandbox,
  or clones a data golden with the databases loaded and frozen (`delega golden db`, ~1 s instead of
  ~30 s for 85 MB). `delega-db` (`src/delega/data/dbctl.sh`) installs, loads, starts and checks the engines.
- Several accounts on one kindling host: one node per account (own token and golden names); `kindling.json`
  is keyed by host; a database only reaches jobs of its project's profile (`databases.<name>.profile`).
- `delega golden build|db|ls|rm` and `delega sandbox up|exec|shell|env|freeze|thaw|save|rm|ls` on kindling.
- Workers get `context.md` in their system prompt (job id, node, VM, golden, profile, account, caps, budget,
  branch, databases and the rules for real data) and `DELEGA_JOB_ID|NODE|PROFILE|BRANCH` in their environment.
- Audit events `scan`, `db_volume`, `golden_build`, `golden_db`, `golden_rm`, `sandbox_*`; kindling `launch`/`end`
  carry `vm`, `golden` and `dbs` (volume and sha).
- `sync` bundles also carry `skills/`, `rules/`, `commands/`, `output-styles/` and the profile's `bundle_skills`.
- `golden.sh` installs `DB_ENGINES` and `delega-db` in the golden; `VM_DISK`/`VM_MEM`.
- Templates `brief-db.md`, `order-db.md` and `closing.md` (en/es) for work with real data.
- `runner = "kindling"` nodes: each job runs in an ephemeral microVM cloned from a golden image
  (`nodes/kindling/golden.sh`); only HEAD's commits on top of the golden travel, the branch comes back
  as a bundle, the VM is deleted at the end, and the worker's token (`token_command`) reaches it by
  process only, never written to disk. `--resume` and `--requires` are refused on these nodes.
- Broker `DELEGA_KEEP_ENV` (legacy `ORQ_CONSERVAR`): comma list of `CLAUDE_*`/`ANTHROPIC_*` variables
  the worker keeps.
- `delega sync --tar <file>`: write the node bundle to a tar without contacting nodes.
- Operations commands: `quota`, `spend`, `scan`, `handoff`, `queue`/`tick`, `integrate`, `sync`, `audit`,
  `metrics`, `doctor`.
- Per-profile quota history (`limits.tsv`); legacy `limite.tsv` is read as the default profile.
- `sync` supports `bundle_post_sync` commands and a `home/` directory in the bundle.
- Node bootstrap scripts (`nodes/linux.sh`, `nodes/windows-wsl/`), worker image (`nodes/Dockerfile.worker`),
  resource sampler (`nodes/sample.sh`).
- Claude Code plugin (`.claude-plugin/`) with the orchestration skill and English/Spanish brief and order templates.
- CI: unittest, ruff, shellcheck and `.pyz` build on Linux and macOS, Python 3.11 and 3.13.
