"""queue + tick: hold briefs until there is room, then launch them in the background.

queue.jsonl lives in the state dir; every read-modify-write holds an flock on queue.jsonl.lock.
`tick` = reconcile jobs, then start queued items (highest priority first, oldest first) while the
profile's quota, the day's budget and the nodes' capacity allow.
`tick --daemon` drives the memory database instead: it takes the org's lease and then takes every
ready task with a compare-and-set (`set --desde pendiente`) before launching it, so two daemons
never launch the same task."""
import json
import os
import re
import sqlite3
import subprocess
import sys
import time

from . import audit, config, i18n, relevo, util

LAUNCH_GRACE_S = 3        # a launch that dies within this time (refused: budget, identity…) is "failed"


def qpath(cfg):
    return os.path.join(cfg.state_dir, "queue.jsonl")


def read_items(cfg):
    items = []
    try:
        with open(qpath(cfg), encoding="utf-8") as f:
            for line in f:
                try:
                    items.append(json.loads(line))
                except ValueError:
                    continue
    except OSError:
        pass
    return items


def write_items(cfg, items):
    tmp = qpath(cfg) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        for it in items:
            f.write(json.dumps(it, ensure_ascii=False) + "\n")
    os.replace(tmp, qpath(cfg))


def lock(cfg):
    return audit.locked(qpath(cfg) + ".lock")


def split_run_args(args):
    """Options after `--` for `delega run`; returns (explicit profile or None)."""
    for i, a in enumerate(args):
        if a == "--profile" and i + 1 < len(args):
            return args[i + 1]
    return None


def add(cfg, repo, brief, prio=0, run_args=()):
    repo, brief = os.path.abspath(repo), os.path.abspath(brief)
    if not os.path.isdir(repo):
        raise FileNotFoundError(repo)
    qid = f"{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
    held = os.path.join(cfg.state_dir, "queue")
    os.makedirs(held, exist_ok=True)
    with open(brief, encoding="utf-8") as src, open(os.path.join(held, qid + ".md"), "w", encoding="utf-8") as dst:
        dst.write(src.read())                       # the brief may be edited or deleted before it runs
    item = {"id": qid, "ts": time.time(), "prio": int(prio), "repo": repo, "brief": os.path.join(held, qid + ".md"),
            "args": list(run_args), "state": "queued"}
    with lock(cfg):
        write_items(cfg, read_items(cfg) + [item])
    return item


def add_once(cfg, repo, brief, prio=0, run_args=()):
    """add(), unless the same brief for the same repo and options is already queued: (item, new?).
    A caller that relaunches in a loop while the node is full ends up with one item, not one per try."""
    repo_abs = os.path.abspath(repo)
    with open(brief, encoding="utf-8") as f:
        text = f.read()
    for it in pending(read_items(cfg)):
        if it["repo"] != repo_abs or it.get("args") != list(run_args):
            continue
        try:
            with open(it["brief"], encoding="utf-8") as f:
                if f.read() == text:
                    return it, False
        except OSError:
            pass
    return add(cfg, repo, brief, prio, run_args), True


def pending(items):
    return sorted((i for i in items if i.get("state") == "queued"), key=lambda i: (-i.get("prio", 0), i.get("ts", 0)))


def launch(cfg, item):
    """Start `delega run` in the background. Returns ("launched"|"failed", detail)."""
    log = item.get("log_path") or os.path.join(cfg.state_dir, "queue", item["id"] + ".log")
    os.makedirs(os.path.dirname(log), exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(time.time() - 5))
    env = dict(os.environ)
    root = os.path.dirname(util.PKG_DIR)            # checkout src/ or the .pyz itself
    env["PYTHONPATH"] = root + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    env["DELEGA_FROM_QUEUE"] = "1"                  # a full node fails back here instead of queueing again
    with open(log, "ab") as out:
        p = subprocess.Popen([sys.executable, "-m", "delega", "run", item["repo"], item["brief"], *item["args"]],
                             stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                             start_new_session=True, env=env, cwd=item["repo"])
    item["pid"], item["log"] = p.pid, log
    item["job_id"] = f"pend:{p.pid}:{stamp}"          # provisional, as wave does: job_state resolves it
    try:
        rc = p.wait(timeout=LAUNCH_GRACE_S)
    except subprocess.TimeoutExpired:
        return "launched", str(p.pid)
    if rc == 0:
        return "launched", str(p.pid)
    from .launch import FULL_RC
    return ("full", "") if rc == FULL_RC else ("failed", f"rc={rc}")


RETRY_BASE_S, RETRY_MAX_S = 60, 1800
_RETRY = {}      # item id -> (failures, not before): a daemon rebuilds its items every cycle, this survives them


def pinned_node(args):
    """The node a queued item fixes with --node (None for "auto" or none)."""
    for i, a in enumerate(args):
        val = a[7:] if a.startswith("--node=") else (args[i + 1] if a == "--node" and i + 1 < len(args) else None)
        if val and val != "auto":
            return val
    return None


def retry_at(item):
    return max(item.get("retry_at") or 0, _RETRY.get(item["id"], (0, 0))[1])


def note_full(item, now=None):
    """The launch found no room: wait twice as long as the last time before trying this item again."""
    fails = max(item.get("fails") or 0, _RETRY.get(item["id"], (0, 0))[0]) + 1
    until = (now or time.time()) + min(RETRY_BASE_S * 2 ** (fails - 1), RETRY_MAX_S)
    item["fails"], item["retry_at"] = fails, until
    _RETRY[item["id"]] = (fails, until)


def node_room(cfg, node_name, cache):
    """(ok, reason): the node an item is pinned to has a free slot (max_jobs; max_local_jobs for local)."""
    from . import jobs
    live = cache.setdefault("_live", jobs.live_counts(cfg))
    if node_name == "local":
        return (live.get("local", 0) < cfg.policy("max_local_jobs")), "node full"
    mx = cfg.node(node_name).get("max_jobs")
    return (not mx or live.get(node_name, 0) < mx), "node full"


def room(cfg, profile_name, today, cache, item=None):
    """(ok, reason): the profile may start one more worker now, on the node the item pins if it pins one."""
    from . import quota, spend
    node_name = pinned_node(item["args"]) if item else None
    if node_name:
        ok, why = node_room(cfg, node_name, cache)
        if not ok:
            return False, why
    if profile_name not in cache:
        cache[profile_name] = quota.capacity(cfg, profile_name)
    cap = cache[profile_name]
    if cap["has_data"] and cap["new"] <= 0:
        return False, "quota"
    if not cap["has_data"] and cap["live"] >= cap["slots"]:
        return False, "capacity"
    prof = cfg.profile(profile_name)
    if spend.total(cfg, today, profile=profile_name) >= float(cfg.policy("budget.day_usd", prof)):
        return False, "budget"
    return True, ""


def main_queue(argv):
    if not argv or argv[0] in ("-h", "--help"):
        print(i18n.t("queue.usage"))
        return 0 if argv else 2
    try:
        cfg = config.load()
    except config.ConfigError as e:
        print(e, file=sys.stderr)
        return 2
    sub, rest = argv[0], argv[1:]
    if sub == "ls":
        items = read_items(cfg)
        for it in sorted(items, key=lambda i: (i.get("state") != "queued", -i.get("prio", 0), i.get("ts", 0))):
            print(f"{it['id']}  {it.get('state', '?'):<9} prio={it.get('prio', 0)}  {os.path.basename(it['repo'])}"
                  f"  {util.short(' '.join(it.get('args', [])), 50)}")
        if not items:
            print(i18n.t("queue.empty"))
        return 0
    if sub == "add":
        run_args = []
        if "--" in rest:
            i = rest.index("--")
            rest, run_args = rest[:i], rest[i + 1:]
        prio, pos = 0, []
        while rest:
            x = rest.pop(0)
            if x == "--prio" and rest:
                prio = rest.pop(0)
            else:
                pos.append(x)
        if len(pos) != 2:
            print(i18n.t("queue.usage"), file=sys.stderr)
            return 2
        try:
            item = add(cfg, pos[0], pos[1], prio, run_args)
        except (OSError, ValueError) as e:
            print(i18n.t("queue.add_failed", err=e), file=sys.stderr)
            return 2
        print(i18n.t("queue.added", id=item["id"], prio=item["prio"]))
        return 0
    print(i18n.t("queue.usage"), file=sys.stderr)
    return 2


def _reconcile(cfg, adopt):
    from . import jobs
    try:
        actions = jobs.reconcile(cfg) or []
    except (AttributeError, NotImplementedError):
        actions = []
    for job_dir, action in actions:
        print(i18n.t("tick.reconciled", job=os.path.basename(job_dir), action=action))
        if adopt and "orphan" in str(action):
            try:
                jobs.adopt(cfg, job_dir)
                print(i18n.t("tick.adopted", job=os.path.basename(job_dir)))
            except (AttributeError, NotImplementedError, OSError) as e:
                print(i18n.t("tick.adopt_failed", job=os.path.basename(job_dir), err=e), file=sys.stderr)


def launch_round(cfg, items, on_result, keep_going=None, reserve=None, unreserve=None):
    """Start the (ordered) items while the profiles' quota, budget and nodes have room.
    reserve(item) is called right before the launch: when it returns False the item is skipped
    (another daemon took it first). unreserve(item) is called when the launch did not happen after
    all (the node turned out to be full). on_result(item, state, detail) is called for every
    launch tried; returns how many started."""
    started, today, cache, blocked = 0, time.strftime("%Y%m%d"), {}, set()
    for it in items:
        if keep_going is not None and not keep_going():
            break
        if time.time() < retry_at(it):
            print(i18n.t("tick.backoff", id=it["id"], secs=int(retry_at(it) - time.time())))
            continue
        try:
            name = cfg.profile(split_run_args(it["args"]) or cfg.profile_for(it["repo"]))["name"]
            ok, why = (False, "profile") if name in blocked else room(cfg, name, today, cache, it)
        except config.ConfigError as e:
            print(i18n.t("tick.bad_item", id=it["id"], err=e), file=sys.stderr)
            continue
        if not ok:
            if why != "node full":        # a pinned node that is full does not stop the profile's other items
                blocked.add(name)
            print(i18n.t("tick.wait", id=it["id"], profile=name, why=why))
            continue
        if reserve is not None and not reserve(it):
            continue                     # another daemon took the task first: it is not ours to launch
        try:
            state, detail = launch(cfg, it)
        except OSError as e:
            state, detail = "failed", str(e)   # the worker never started: the task stays ours
        if state == "full":               # room() said yes but the node had none: keep it queued
            if not pinned_node(it["args"]):           # a full pinned node does not stop the profile's other items
                blocked.add(name)
            note_full(it)
            if unreserve is not None:
                unreserve(it)
            print(i18n.t("tick.wait", id=it["id"], profile=name, why="node full"))
            continue
        _RETRY.pop(it["id"], None)
        on_result(it, state, detail)
        started += 1 if state == "launched" else 0
        if state == "launched" and "_live" in cache:
            node = pinned_node(it["args"])
            if node:
                cache["_live"][node] = cache["_live"].get(node, 0) + 1
        if state == "launched" and cache[name]["has_data"]:
            cache[name]["new"] -= 1
        elif state == "launched":
            cache[name]["live"] += 1
        print(i18n.t("tick." + state, id=it["id"], detail=detail, log=it.get("log", "")))
    return started


def main_tick(argv):
    if "--daemon" in argv or "--once" in argv:
        return main_daemon(argv)
    adopt = "--adopt" in argv
    try:
        cfg = config.load()
    except config.ConfigError as e:
        print(e, file=sys.stderr)
        return 2
    _reconcile(cfg, adopt)

    def mark(it, state, detail):
        it["state"], it["started"] = state, time.time()

    with lock(cfg):
        items = read_items(cfg)
        started = launch_round(cfg, pending(items), mark)
        write_items(cfg, items)
    print(i18n.t("tick.summary", n=started, left=len(pending(read_items(cfg)))))
    return 0


# ── daemon: only the owner of the org's lease acts ─────────────────────────────────────────────
ROLE_PREFIX = "orquestador:"
LEASE_TTL_S = 90.0
INTERVAL_S = 30.0
BUSY_RETRIES = 3          # a locked database is a lock, not a failure: it is retried
BUSY_WAIT_S = 0.2


def mem_reason(rc, payload, task=""):
    """The reason of a failed `mem` call, in the words of mem itself."""
    from . import mem
    if payload.get("error"):
        return payload["error"]
    if rc == mem.EXIT_BUSY:
        return i18n.t("mem.db_busy", err="locked")
    if rc == mem.EXIT_LEASE:
        return i18n.t("mem.state_conflict", task=task, expected="pendiente", current="?")
    return f"rc={rc}"


class MemClient:
    """The org's memory database: opened directly when [memoria.<org>] is this machine, through
    `ssh host delega mem … --json` when it is not. Every call is one short transaction.

    Every call carries the org and the owner (`mem` refuses a write without them) and the
    compare-and-set of `set`: a task is only launched by the daemon that moved it out of
    `pendiente`. A busy database (rc 10) is retried a few times before giving up."""

    def __init__(self, cfg, org, owner, host=None):
        self.org, self.owner, self.m = org, owner, cfg.memoria_for(org)
        # `host`: the name other hosts reach this one by over ssh (what `lanzador` records). Not the
        # owner of the lease: that one is only an identity. A node's is its relevo node name; the Mac has none.
        self.host = host or relevo.node_name(cfg) or _local_id()
        self.role = ROLE_PREFIX + org

    # local ----------------------------------------------------------------------------------
    def _conn(self):
        from . import mem
        return mem.connect(mem.db_path(self.m["path"] or None, org=self.org))

    def _local(self, fn):
        conn = self._conn()
        try:
            return fn(conn)
        finally:
            conn.close()

    def _local_rc(self, fn):
        """(rc, value) of a local call: a locked database is rc 10 (the caller retries it)."""
        from . import mem
        try:
            return mem.EXIT_OK, self._local(fn)
        except sqlite3.OperationalError as e:
            if mem._db_is_busy(e):
                return mem.EXIT_BUSY, {}
            raise

    # remote ---------------------------------------------------------------------------------
    def _ssh(self, *args):
        """(rc, payload) of `delega mem <args> --json` on the host; rc 255 = ssh itself failed."""
        import shlex
        cmd = ('PATH="$HOME/.local/bin:$PATH" '          # non-interactive ssh does not read the profile
               f"DELEGA_MEM_OWNER={shlex.quote(self.owner)} DELEGA_MEM_ORG={shlex.quote(self.org)} delega mem ") + " ".join(shlex.quote(a) for a in args)
        if self.m["path"]:
            cmd += f" --db {shlex.quote(self.m['path'])}"
        r = subprocess.run(["ssh", "-o", "BatchMode=yes", self.m["host"], cmd + " --json"],
                           capture_output=True, text=True, timeout=60)
        payload = {}
        for line in reversed(r.stdout.strip().splitlines()):
            try:
                payload = json.loads(line)
                break
            except ValueError:
                continue
        return r.returncode, payload

    def _remote(self, *args):
        """(rc, payload) of a remote call: rc 9 (conflict) and rc 10 (busy) are answers, not errors."""
        from . import mem
        rc, payload = self._ssh(*args)
        if rc not in (mem.EXIT_OK, mem.EXIT_LEASE, mem.EXIT_BUSY):
            raise mem.MemError(payload.get("error") or f"ssh {self.m['host']} delega mem {args[0]}: rc={rc}")
        return rc, payload

    def _call(self, op):
        """(rc, payload) of op(): a busy database (rc 10) is retried a few times."""
        from . import mem
        rc, payload = mem.EXIT_BUSY, {}
        for attempt in range(BUSY_RETRIES):
            rc, payload = op()
            if rc != mem.EXIT_BUSY:
                return rc, payload
            if attempt < BUSY_RETRIES - 1:
                time.sleep(BUSY_WAIT_S * (attempt + 1))
        return rc, payload

    # operations -----------------------------------------------------------------------------
    def claim(self, ttl):
        """True when this owner holds the lease after the call (taken or renewed)."""
        from . import mem
        if self.m["local"]:
            rc, res = self._call(lambda: self._local_rc(
                lambda c: mem.claim_lease(c, self.role, ttl, owner=self.owner, org=self.org)))
            return rc == mem.EXIT_OK and res.get("estado") != "ocupada"
        rc, _ = self._call(lambda: self._remote("claim", self.role, "--ttl", str(ttl)))
        return rc == mem.EXIT_OK

    def release(self):
        from . import mem
        if self.m["local"]:
            self._call(lambda: self._local_rc(
                lambda c: mem.release_lease(c, self.role, owner=self.owner, org=self.org)))
        else:
            self._call(lambda: self._remote("release", self.role))

    def log(self, task, limit):
        """The last `limit` events of one task (a bounded query, not an export)."""
        from . import mem
        if self.m["local"]:
            rc, res = self._call(lambda: self._local_rc(lambda c: mem.log_events(c, limit=limit, task=task)))
            return res if rc == mem.EXIT_OK else []
        rc, payload = self._call(lambda: self._remote("log", "--task", task, "--limit", str(limit)))
        return payload.get("eventos", [])

    def flows(self):
        from . import mem
        if self.m["local"]:
            rc, res = self._call(lambda: self._local_rc(mem.list_flows))
            return res if rc == mem.EXIT_OK else []
        rc, payload = self._call(lambda: self._remote("flows"))
        return payload.get("flujos", [])

    def ready(self, flow):
        from . import mem
        if self.m["local"]:
            rc, res = self._call(lambda: self._local_rc(lambda c: mem.next_tasks(c, flow)))
            return res[0] if rc == mem.EXIT_OK else []
        rc, payload = self._call(lambda: self._remote("next", flow))
        return payload.get("tareas", [])

    def set(self, task, estado, error=None, desde=None, force=False, job_id=None, rama=None, nodo=None,
            lanzador=None, intentos=None):
        """(rc, payload) of `set`: rc 9 when the compare-and-set found another state (somebody
        else moved the task first), rc 10 when the database stayed locked."""
        from . import mem
        if self.m["local"]:
            def op():
                try:
                    payload = self._local(lambda c: mem.set_task(c, task, estado, error=error,
                                                                desde=desde, force=force, org=self.org,
                                                                job_id=job_id, rama=rama, nodo=nodo,
                                                                lanzador=lanzador, intentos=intentos))
                except mem.MemConflict as e:
                    return mem.EXIT_LEASE, {"error": str(e)}
                except sqlite3.OperationalError as e:
                    if mem._db_is_busy(e):
                        return mem.EXIT_BUSY, {}
                    raise
                return mem.EXIT_OK, payload
            return self._call(op)
        extra = ["--error", error] if error else []
        if desde:
            extra += ["--desde", desde]
        for flag, val in (("--job-id", job_id), ("--rama", rama), ("--nodo", nodo),
                           ("--lanzador", lanzador)):
            if val:
                extra += [flag, val]
        if job_id == "":                       # an empty job id clears it (a task given back)
            extra += ["--job-id", ""]
        if intentos is not None:
            extra += ["--intentos", str(intentos)]
        if force:
            extra += ["--forzar"]
        return self._call(lambda: self._remote("set", task, "--estado", estado, *extra))

    def add_flow(self, repo, flow_id, branch=None):
        from . import mem
        if self.m["local"]:
            rc, res = self._call(lambda: self._local_rc(
                lambda c: mem.add_flow(c, repo, branch=branch, flow_id=flow_id, org=self.org)))
            return res
        extra = ["--branch", branch] if branch else []
        rc, payload = self._call(lambda: self._remote("add-flow", "--repo", repo, "--id", flow_id, *extra))
        return payload

    def add_task(self, flow, brief, task_id, run_args):
        from . import mem
        if self.m["local"]:
            rc, res = self._call(lambda: self._local_rc(
                lambda c: mem.add_task(c, flow, brief, task_id=task_id, run_args=run_args, org=self.org)))
            return res
        rc, payload = self._call(lambda: self._remote("add-task", "--flow", flow, "--brief", brief,
                                                       "--id", task_id, "--run-args", json.dumps(run_args)))
        return payload


def args_to_dict(args):
    """`--k v --flag` → {"k": "v", "flag": True} (the run options a task keeps as JSON)."""
    out, i = {}, 0
    while i < len(args):
        a = args[i]
        if a.startswith("--"):
            if i + 1 < len(args) and not args[i + 1].startswith("--"):
                out[a[2:]] = args[i + 1]
                i += 1
            else:
                out[a[2:]] = True
        i += 1
    return out


def dict_to_args(d):
    out = []
    for k, v in (d or {}).items():
        if k.startswith("_") or v in (False, None):
            continue
        for x in (v if isinstance(v, list) else [v]):
            out += ["--" + k] + ([] if x is True else [str(x)])
    return out


def _checkout(m, remote, hint=None):
    """Local directory of a flow's remote on this machine: [memoria.<org>].repos, else the hint."""
    import re
    for key, path in (m.get("repos") or {}).items():
        if re.search(r"[:/]" + re.escape(key) + r"(\.git)?$", remote.strip()) or key == remote:
            path = os.path.expanduser(path)
            if os.path.isdir(path):
                return path
    return hint if hint and os.path.isdir(hint) else None


def migrate_legacy(cfg, client):
    """Copy the still-queued items of queue.jsonl into the database and mark them `migrated` in the
    file, in the same pass and under the lock, so a normal `delega tick` does not launch them again.
    Idempotent: the task id derives from the queue id, an existing one is skipped."""
    import hashlib
    from . import mem
    n = 0
    with lock(cfg):
        items = read_items(cfg)
        changed = False
        for it in pending(items):
            tid = "q-" + it["id"]
            try:
                remote = config._git(it["repo"], "remote", "get-url", "origin")
                if not remote:
                    raise mem.MemError("repo without an origin remote")
                with open(it["brief"], encoding="utf-8") as f:
                    brief = f.read()
                run_args = args_to_dict(it.get("args", []))
                run_args.setdefault("profile", cfg.profile_for(it["repo"]))
                run_args["_checkout"] = it["repo"]
                fid = "mig-" + hashlib.sha1(remote.encode()).hexdigest()[:8]
                if fid not in {f["id"] for f in client.flows()}:
                    client.add_flow(remote, fid)
                client.add_task(fid, brief, tid, run_args)
                n += 1
                it["state"], changed = "migrated", True
                print(i18n.t("tick.migrated", id=it["id"], task=tid))
            except mem.MemError as e:
                if str(e) == i18n.t("mem.task_exists", id=tid):      # migrated by an earlier pass
                    it["state"], changed = "migrated", True
                    continue
                print(i18n.t("tick.migrate_skip", id=it["id"], err=e), file=sys.stderr)
            except OSError as e:
                print(i18n.t("tick.migrate_skip", id=it["id"], err=e), file=sys.stderr)
        if changed:
            write_items(cfg, items)
    return n


def _safe(text):
    import re
    return re.sub(r"[^\w.-]", "_", str(text))


def _flow_env(cfg, client, fl):
    """The `wave.Env` of a flow: its repo checkout (the node's bare repo on a node, the local checkout
    of `[memoria.<org>].repos` on the Mac), never the cwd of the daemon; the origin must be the flow's repo."""
    from . import mem, wave
    repo = relevo.origin(cfg, fl["repo"], fl.get("rama_destino"))
    paths = relevo.node_paths(cfg, fl["repo"]) if repo else None
    repo = repo or _checkout(client.m, fl["repo"])
    if not repo:
        raise mem.MemError(i18n.t("tick.no_checkout", id=fl["id"], repo=fl["repo"]))
    wave.check_origin(repo, fl["repo"])
    # on a node what `integrate` merges must reach the bare repo the next launches start from
    return wave.Env(repo, org=client.org, bare=paths[0] if paths and repo == paths[1] else None)


def _has_deps(tasks):
    return any(t.get("deps") for t in tasks)


def _wave_step(cfg, client, fl):
    """A flow with waves (or with deps between tasks) is driven by wave.step, one wave at a time,
    with --par. Whatever host holds the lease drives it: with a remote base `wave.step` talks to
    it through the same ssh `MemClient` (every write with --owner/--org and the epoch fence)."""
    from . import mem, wave
    flow = fl["id"]
    prev = os.environ.get("DELEGA_MEM_OWNER")
    os.environ["DELEGA_MEM_OWNER"] = client.owner
    conn = None
    try:
        try:
            env = _flow_env(cfg, client, fl)
            if client.m["local"]:
                conn = client._conn()
                base = conn
            else:
                base = client
            wave.check_profiles(base, flow, client.org, env.repo_dir)
            wave.step(base, flow, env, org=client.org, say=lambda m: print(m), lanzador=client.host,
                      resolve=lambda t: task_state(cfg, client, fl, env, t))
        except mem.MemError as e:
            print(i18n.t("tick.bad_item", id=flow, err=e), file=sys.stderr)
        finally:
            if conn is not None:
                conn.close()
    finally:
        if prev is None:
            os.environ.pop("DELEGA_MEM_OWNER", None)
        else:
            os.environ["DELEGA_MEM_OWNER"] = prev


LANZADOR_MAX_FALLOS = 10     # consecutive cycles without an answer from the launcher (~5 min)
FALLO_EVENT = "lanzador_sin_respuesta"   # one event per cycle without an answer: the count lives in the database
RESPONDE_EVENT = "lanzador_responde"      # the launcher answered: the count starts again


def _local_id():
    """What the Mac (no `[relevo] node`) records as `lanzador`: an explicit id that can never be a node
    name (the `local:` prefix), even when the Mac's hostname is also the name of a node."""
    import socket
    return "local:" + (socket.gethostname() or "mac")


def _ask_lanzador(host, t):
    """The state of a task's job as the host that launched it sees it: the dict of
    `delega job-state --json`, or None when it did not answer (ssh rc 255, timeout, garbage)."""
    import shlex
    cmd = ('PATH="$HOME/.local/bin:$PATH" delega job-state --task %s --rama %s --job-id %s --flujo %s --json'
           % tuple(shlex.quote(str(x or "")) for x in (t["id"], t.get("rama"), t.get("job_id"), t.get("flujo"))))
    try:
        r = subprocess.run(["ssh", "-o", "BatchMode=yes", host, cmd], capture_output=True, text=True,
                           timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode != 0:
        return None
    for line in reversed((r.stdout or "").strip().splitlines()):
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if isinstance(d, dict) and d.get("estado") in ("running", "ok", "fail", "queued", wave_not_found()):
            return d
        return None
    return None


def _event_once(client, t, datos):
    from . import mem
    try:
        if client.m["local"]:
            client._call(lambda: client._local_rc(lambda c: mem.add_event(
                c, "necesita_decision", datos, task=t["id"], once=True, quien=client.owner)))
        else:
            client._remote("event", "necesita_decision", "--task", t["id"], "--once",
                           "--datos", json.dumps(datos))
    except Exception as e:
        print(i18n.t("tick.bad_item", id=t["id"], err=e), file=sys.stderr)


def wave_not_found():
    from . import wave
    return wave.NOT_FOUND


def wave_have(repo_dir, sha):
    from . import wave
    rc, _ = wave._git(repo_dir, "rev-parse", "--verify", "-q", f"{sha}^{{commit}}")
    return rc == 0


def _is_alias(host):
    """An ssh alias or host name: `<host>:tick` (the old `lanzador`, an owner) is not one."""
    return bool(host) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._@-]*", host) is not None


def _known(t, host=None, env=None):
    """`registro` of a decision about a task: the tail of its job's log, else a line of what is known."""
    tail = ""
    if env is not None and hasattr(env, "log_tail"):
        try:
            tail = env.log_tail(t)
        except Exception:
            tail = ""
    if tail:
        return tail[-wave_log_tail():]
    return (f"job_id={t.get('job_id') or '-'} lanzador={host if host is not None else (t.get('lanzador') or '-')} "
            f"error={t.get('error') or '-'} estado={t.get('estado') or '-'}")


def wave_log_tail():
    from . import wave
    return wave.LOG_TAIL


def _decide(client, fl, t, motivo, env=None, **extra):
    """A `necesita_decision` of the task, once (with `registro`: what is known of it)."""
    extra.setdefault("registro", _known(t, extra.get("lanzador"), env))
    _event_once(client, t, dict({"flujo": fl["id"], "motivo": motivo, "job_id": t.get("job_id")}, **extra))


FALLOS_WINDOW = 100      # events of the task read to count the cycles without an answer


def _fallos(client, t):
    """Consecutive cycles without an answer of the task's launcher: the events of THAT task since the last
    `lanzador_responde`, from a bounded query of the database (no export). Once the cap is reached the
    process remembers it (`client._fallos_n`) and asks nothing more for that task."""
    n = 0
    for e in client.log(t["id"], FALLOS_WINDOW):
        if e["que"] == FALLO_EVENT:
            n += 1
        elif e["que"] == RESPONDE_EVENT:
            n = 0
    return n


def _count_failure(client, fl, t, host, motivo, env=None):
    """One more cycle without an answer from the launcher (an event, so a restart does not lose it);
    at LANZADOR_MAX_FALLOS ask for a decision (once). No event beyond the cap."""
    from . import relevo
    counts = client.__dict__.setdefault("_fallos_n", {})
    try:
        n = counts.get(t["id"], 0)
        if n < LANZADOR_MAX_FALLOS:          # below the cap: the database is the truth (a bounded query)
            n = _fallos(client, t)
        if n < LANZADOR_MAX_FALLOS:
            relevo._event(client, FALLO_EVENT, t["id"], {"lanzador": host, "motivo": motivo, "flujo": fl["id"]})
            n += 1
        counts[t["id"]] = n
    except Exception as e:
        print(i18n.t("tick.bad_item", id=t["id"], err=e), file=sys.stderr)
        return
    msg = "n2.lanzador_unreachable" if motivo == "lanzador_caido" else "n2.no_alias"
    print(i18n.t(msg, host=host, id=t["id"], n=n, max=LANZADOR_MAX_FALLOS), file=sys.stderr)
    if n >= LANZADOR_MAX_FALLOS:
        _decide(client, fl, t, motivo, env=env, lanzador=host)


def task_state(cfg, client, fl, env, t):
    """THE decision of the state of a `lanzada`/`arreglo` task, for the daemon (`_reconcile_tasks`) and
    for step 1 of `wave.step`. Returns (state, job_id, sha) or None: leave the task as it is.

    - the job directory is here (or the task is this host's): `env.job_state`, the real thing;
    - the directory is not here and the `lanzador` is another host: ask it over ssh (`delega job-state`).
      No answer: None, and after LANZADOR_MAX_FALLOS cycles a decision. A `lanzador` that is not an ssh
      node of the config (the Mac's `local:<hostname>`, an old `<host>:tick`) is not asked: a decision;
    - a real job id with no directory where it should be (here, or the launcher says `no_encontrado`):
      a decision `job_sin_directorio` (once), never a failure of the job.
    The state of the job of ANOTHER host is never judged from this host's disk."""
    host = (t.get("lanzador") or "").strip()
    if env._job_dir(t) is None and host != client.host:
        return _foreign_state(cfg, client, fl, env, t, host)
    res = env.job_state(t)
    if res[0] == wave_not_found():
        _decide(client, fl, t, "job_sin_directorio", env=env)
        return None
    return res


def _foreign_state(cfg, client, fl, env, t, host):
    nodes =getattr(cfg, "nodes", None) or {}
    if host in nodes:
        alias = (cfg.node(host).get("ssh") or host)
    elif not nodes and _is_alias(host):
        alias = host
    else:                                  # a Mac (or an old/empty `lanzador`): nobody to ask
        _decide(client, fl, t, "lanzador_sin_ssh", env=env, lanzador=host)
        return None
    ans = _ask_lanzador(alias, dict(t, flujo=fl["id"]))
    if ans is None:
        _count_failure(client, fl, t, host, "lanzador_caido", env=env)
        return None
    try:
        counts = client.__dict__.get("_fallos_n", {})
        if counts.get(t["id"]):            # known failures of this process: the launcher is back, count again
            from . import relevo
            relevo._event(client, RESPONDE_EVENT, t["id"], {"lanzador": host, "flujo": fl["id"]})
            counts.pop(t["id"], None)
    except Exception as e:
        print(i18n.t("tick.bad_item", id=t["id"], err=e), file=sys.stderr)
    state, jid = ans["estado"], ans.get("job_id") or t.get("job_id")
    if state == wave_not_found():
        _decide(client, fl, t, "job_sin_directorio", env=env, lanzador=host)
        return None
    if state != "ok":
        return state, jid, None
    sha, node = ans.get("sha"), ans.get("node")
    if not sha:
        return "fail", jid, None
    err = None
    try:
        from . import remote
        if wave_have(env.repo_dir, sha):
            pass
        elif not node:
            err = "unknown node"
        else:
            ok, log = remote.fetch_branch(env.repo_dir, cfg.node(node), relevo.repo_basename(fl["repo"]),
                                          t.get("rama"))
            if not ok or not wave_have(env.repo_dir, sha):
                err = (log or "fetch failed").strip()[-200:]
    except Exception as e:
        err = str(e)
    if err:
        print(i18n.t("n2.ok_not_fetched", id=t["id"], sha=sha[:12], node=node, err=err), file=sys.stderr)
    return "ok", jid, sha


def _reconcile_tasks(cfg, client, fl, tasks):
    """lanzada -> ok/rojo from the state of the task's job (compare-and-set on `lanzada`)."""
    env = None
    for t in tasks:
        if t["estado"] != "lanzada" or not t.get("job_id"):
            continue
        try:
            env = env or _flow_env(cfg, client, fl)
            res = task_state(cfg, client, fl, env, t)
        except Exception as e:
            print(i18n.t("tick.bad_item", id=t["id"], err=e), file=sys.stderr)
            continue
        if res is None or res[0] in ("running", "queued"):
            continue
        state, jid = res[0], res[1]
        target = "ok" if state == "ok" else "rojo"
        rc, _ = client.set(t["id"], target, desde="lanzada", job_id=jid,
                           error=None if target == "ok" else "job failed")
        if rc == 0:
            print(i18n.t("tick.task_reconciled", id=t["id"], estado=target))


def daemon_cycle(cfg, client, ttl=LEASE_TTL_S, adopt=False):
    """One pass: take or renew the lease; without it do nothing. Returns True when it acted."""
    from . import mem
    if not client.claim(ttl):
        print(i18n.t("tick.not_owner", role=client.role))
        return False
    _reconcile(cfg, adopt)
    migrate_legacy(cfg, client)
    items, tasks = [], {}
    qdir = os.path.join(cfg.state_dir, "queue", _safe(client.org))
    os.makedirs(qdir, exist_ok=True)
    try:
        exp = relevo._export(client)
    except mem.MemError as e:
        print(i18n.t("tick.daemon_error", err=e), file=sys.stderr)
        exp = {"tareas": []}
    by_flow = {}
    for t in exp["tareas"]:
        by_flow.setdefault(t["flujo"], []).append(t)
    for fl in client.flows():
        if fl.get("estado") != "activo":
            continue
        # waves: more than one (`ola` defaults to 1, so ola > 0 would take every flow); a flow whose
        # tasks have deps is one too: only wave.step takes the `ok` ones to `hecha` for the dependents
        ftasks = by_flow.get(fl["id"], [])
        if any((t.get("ola") or 1) > 1 for t in ftasks) or _has_deps(ftasks):
            _wave_step(cfg, client, fl)
            continue
        _reconcile_tasks(cfg, client, fl, by_flow.get(fl["id"], []))
        for t in client.ready(fl["id"]):
            ra = t.get("run_args") or {}
            repo = relevo.origin(cfg, fl["repo"], fl.get("rama_destino")) or _checkout(client.m, fl["repo"], ra.get("_checkout"))
            if not repo:
                print(i18n.t("tick.no_checkout", id=t["id"], repo=fl["repo"]), file=sys.stderr)
                continue
            try:
                pname = cfg.profile(ra.get("profile") or cfg.profile_for(repo))["name"]
                if cfg.profile_org(pname) != client.org:
                    raise config.ConfigError(i18n.t("tick.wrong_org", profile=pname, org=client.org))
            except config.ConfigError as e:
                print(i18n.t("tick.bad_item", id=t["id"], err=e), file=sys.stderr)
                continue
            base = f"{_safe(fl['id'])}-{_safe(t['id'])}"
            brief = os.path.join(qdir, base + ".md")
            with open(brief, "w", encoding="utf-8") as f:
                f.write(t["brief"])
            prefix = cfg.profile(pname).get("branch_prefix") or "delega/"
            rama = str(ra.get("branch") or f"{prefix}q-{base}")[:100]
            ra = dict(ra, profile=pname, branch=rama)
            it = {"id": t["id"], "repo": repo, "brief": brief, "args": dict_to_args(ra),
                  "log_path": os.path.join(qdir, base + ".log"), "rama": rama,
                  "nodo": str(ra.get("node") or "auto")}
            items.append(it)
            tasks[t["id"]] = it

    def reserve(it):
        """Take the task with a compare-and-set (`set --desde pendiente`): the daemon that moves
        it out of `pendiente` is the one that launches it; the others get rc 9 and skip it."""
        rc, payload = client.set(it["id"], "lanzada", desde="pendiente", rama=it.get("rama"),
                                 nodo=it.get("nodo"), lanzador=client.host)
        if rc == mem.EXIT_OK:
            return True
        print(i18n.t("tick.bad_item", id=it["id"], err=mem_reason(rc, payload, it["id"])), file=sys.stderr)
        return False

    def unreserve(it):
        """The node turned out to be full after all: the task was not launched, it goes back to
        `pendiente` (only while it is still the one we took)."""
        client.set(it["id"], "pendiente", desde="lanzada", force=True)

    def mark(it, state, detail):
        if state != "launched":               # 'lanzada' -> 'rojo': the worker never started
            client.set(it["id"], "rojo", error=detail)
        else:
            client.set(it["id"], "lanzada", desde="lanzada", job_id=it.get("job_id"), lanzador=client.host)

    started = launch_round(cfg, items, mark, keep_going=lambda: client.claim(ttl),
                           reserve=reserve, unreserve=unreserve)
    print(i18n.t("tick.summary", n=started, left=len(items) - started))
    _escalate_one(cfg, client)
    from . import prune
    if prune.lease_held(client, ttl):          # the round may outlast the lease, or a promotion fence it
        prune.daemon_pass(cfg, client)        # at most once a day; never raises
    return True


def _escalate_one(cfg, client):
    """relevo's escalation, but at most one task per cycle (the rest wait for the next cycle).
    Never stops the daemon."""
    try:
        return relevo.escalate(cfg, client, limit=1)
    except Exception as e:
        print(i18n.t("relevo.error", err=e), file=sys.stderr)
        return []


def main_daemon(argv):
    """`delega tick --daemon [--org o] [--owner id] [--host alias] [--interval s] [--lease-ttl s] [--once] [--adopt]`.

    `--owner` is the identity of the daemon in the org's lease (default `<hostname>:tick`). `--host` is
    something else: the name the OTHER daemons reach this machine by over ssh. It is written as `lanzador`
    on every task this daemon launches, and a daemon that takes the lease over asks that host
    (`ssh <host> delega job-state`) how the job goes instead of judging it from its own disk. By default it
    is the node's name (`[relevo] node`); the Mac records `local:<hostname>`, never a node name, and a task
    launched there whose directory is not on the machine that holds the lease waits and then asks for a decision
    (`necesita_decision`), it is never relaunched or marked red from afar."""
    import signal
    import socket
    import threading
    opts, i = {"interval": INTERVAL_S, "lease-ttl": LEASE_TTL_S}, 0
    while i < len(argv):
        a = argv[i]
        if a.startswith("--") and a[2:] in ("interval", "lease-ttl", "org", "owner", "host") and i + 1 < len(argv):
            opts[a[2:]] = argv[i + 1]
            i += 1
        i += 1
    try:
        cfg = config.load()
        org = cfg.resolve_org(opts.get("org"))
        interval, ttl = float(opts["interval"]), float(opts["lease-ttl"])
        client = MemClient(cfg, org, opts.get("owner") or f"{socket.gethostname()}:tick",
                            host=opts.get("host"))
    except (config.ConfigError, ValueError) as e:
        print(e, file=sys.stderr)
        return 2
    stop = threading.Event()
    if threading.current_thread() is threading.main_thread():
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, lambda *_: stop.set())
    once, adopt = "--once" in argv, "--adopt" in argv
    print(i18n.t("tick.daemon_start", org=org, owner=client.owner, interval=int(interval)), flush=True)
    while not stop.is_set():
        try:
            daemon_cycle(cfg, client, ttl, adopt)
        except Exception as e:                    # the db or ssh is down: try again next time
            print(i18n.t("tick.daemon_error", err=e), file=sys.stderr, flush=True)
        if once:
            break
        stop.wait(interval)
    if not once:
        try:
            client.release()
        except Exception:
            pass
    return 0


# ── delega mem install-daemon ────────────────────────────────────────────────────────────────
def daemon_files(argv_tail, owner=None):
    """{name: text}: the systemd --user unit and the launchd plist that run `delega tick --daemon`."""
    root = os.path.dirname(util.PKG_DIR)
    cmd = [sys.executable, "-m", "delega", "tick", "--daemon", *argv_tail]
    # a service gets no login PATH: `~/.local/bin` holds `claude` (escalation) and the `delega` wrapper
    # (the escalated Claude's `delega relevo-mem`); without it both fail silently
    path = ":".join([os.path.expanduser("~/.local/bin"), "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin"])
    unit = ("[Unit]\nDescription=delega orchestrator daemon (acts only with the org lease)\n"
            "After=network-online.target\n\n[Service]\n"
            f"Environment=PYTHONPATH={root}\nEnvironment=PATH={path}\nEnvironment=PYTHONUNBUFFERED=1\n"
            + (f"Environment=DELEGA_MEM_OWNER={owner}\n" if owner else "")
            + "ExecStart=" + " ".join(cmd) + "\nRestart=always\nRestartSec=10\n\n"
            "[Install]\nWantedBy=default.target\n")
    args = "".join(f"    <string>{a}</string>\n" for a in cmd)
    plist = ('<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
             '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n<plist version="1.0">\n<dict>\n'
             '  <key>Label</key><string>com.delega.tick</string>\n  <key>ProgramArguments</key>\n  <array>\n'
             f'{args}  </array>\n  <key>EnvironmentVariables</key>\n  <dict>\n'
             f'    <key>PYTHONPATH</key><string>{root}</string>\n    <key>PATH</key><string>{path}</string>\n'
             '    <key>PYTHONUNBUFFERED</key><string>1</string>\n'
             + (f'    <key>DELEGA_MEM_OWNER</key><string>{owner}</string>\n' if owner else "") + '  </dict>\n'
             '  <key>RunAtLoad</key><true/>\n  <key>KeepAlive</key><true/>\n</dict>\n</plist>\n')
    return {"delega-tick.service": unit, "com.delega.tick.plist": plist}


def cmd_install_daemon(args, db, as_json):
    """`delega mem install-daemon [--org o] [--owner n] [--interval s] [--yes] [--out dir]`:
    prints the unit and the plist; writes them (never enables them) only with --yes."""
    tail, yes, out, owner, i = [], False, None, None, 0
    while i < len(args):
        a = args[i]
        if a == "--yes":
            yes = True
        elif a in ("--org", "--owner", "--host", "--interval", "--lease-ttl", "--out") and i + 1 < len(args):
            if a == "--out":
                out = args[i + 1]
            else:
                tail += [a, args[i + 1]]
                owner = args[i + 1] if a == "--owner" else owner
            i += 1
        else:
            print(i18n.t("tick.install_usage"), file=sys.stderr)
            return 2
        i += 1
    files = daemon_files(tail, owner)
    home = os.path.expanduser("~")
    targets = {"delega-tick.service": os.path.join(home, ".config", "systemd", "user"),
               "com.delega.tick.plist": os.path.join(home, "Library", "LaunchAgents")}
    if out:
        targets = {k: os.path.abspath(os.path.expanduser(out)) for k in files}
    else:                       # only the one this system runs: no LaunchAgents plist on Linux, no unit on macOS
        mine = "com.delega.tick.plist" if sys.platform == "darwin" else "delega-tick.service"
        files = {mine: files[mine]}
    written = []
    for name, text in files.items():
        path = os.path.join(targets[name], name)
        if yes:
            os.makedirs(targets[name], exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                f.write(text)
            written.append(path)
        if not as_json:
            print(f"# {path}\n{text}")
    if as_json:
        print(json.dumps({"ok": True, "cmd": "install-daemon", "instalado": yes, "ficheros": {
            n: {"ruta": os.path.join(targets[n], n), "texto": t} for n, t in files.items()}}, ensure_ascii=False))
    elif yes:
        print(i18n.t("tick.install_done"))
    else:
        print(i18n.t("tick.install_dry"))
    return 0


main = main_queue
