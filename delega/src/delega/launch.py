"""launch (`delega run`): start a worker on this machine or on a node, wait for it, bring the work back.

Order of checks (nothing is spent before all of them pass): profile/project → role → permission mode →
daily budget → brief lint (sections + lint.py rules) → zones → forbidden terms → resume guard + node affinity → node
selection → local limit → identity → compute → version → run → collect → scan → summary.
Exit codes: 2 invalid input/refused (lint, zones, mode, resume), 3 config, 4 wrong account,
5 no capacity or node unavailable, 8 over budget, 9 forbidden terms; otherwise the worker's rc.
"""
import argparse
import fnmatch
import json
import os
import re
import shlex
import subprocess
import sys
import time

from . import config as _config
from . import context, databases, jobs, kindling, lint, nod, nodes, remote, util
from .i18n import t

REFUSED_RC = 2
COPY_BACK = ["summary.json", "result.json", "results.jsonl", "state.json", "progress.log", "notices.jsonl",
             "events.jsonl", "stderr.log", "inbox.jsonl", "rc", "nod.jsonl"]


class Refused(Exception):
    def __init__(self, rc, msg, event="refused", **fields):
        super().__init__(msg)
        self.rc, self.msg, self.event, self.fields = rc, msg, event, fields


FULL_RC = 6


class Full(Refused):
    """No room on the node right now: nothing was started, the brief waits in the queue."""
    def __init__(self, msg, **fields):
        super().__init__(FULL_RC, msg, event="full", **fields)


# ── optional collaborators (other modules; called through the documented contract) ──
def _spend_total(cfg, day, profile=None, project=None):
    from . import spend
    fn = getattr(spend, "total", None)
    return float(fn(cfg, day, profile=profile, project=project)) if fn else 0.0


def _terms(path):
    from . import scan
    fn = getattr(scan, "load_terms", None)
    return fn(_config.expand(path)) if fn and path else []


def _scan_text(text, terms):
    from . import scan
    fn = getattr(scan, "scan_text", None)
    return fn(text, terms) if fn and terms else []


def _scan_branch(repo_dir, branch, base, terms):
    from . import scan
    fn = getattr(scan, "scan_branch", None)
    return fn(repo_dir, branch, base, terms) if fn and terms else {"files": [], "commit_lines": 0}


def _audit(cfg, event, **fields):
    from . import audit
    fn = getattr(audit, "record", None)
    if fn:
        try:
            fn(cfg, event, **fields)
        except OSError:
            pass


# ── brief: lint and zones ───────────────────────────────────────────────────
def lint_brief(text, locale="en", require=None):
    """Sections the brief lacks: a subset of ["done", "cap", "report"] (headings in English or Spanish)."""
    return lint.sections(text, require)


def role_settings(cfg, profile, role):
    """[roles.<role>] merged with the profile's roles.<role>; None if the role is not configured."""
    base, own = (cfg.raw.get("roles") or {}).get(role), (profile.get("roles") or {}).get(role)
    if base is None and own is None:
        return None
    return dict(base or {}, **(own or {}))


READ_ONLY_ROLES = {"reviewer", "summarizer"}   # no escriben: no chocan de zona


def zones_from_brief(text):
    """Globs listed under a `## Zone` / `## Zona` heading: backticked tokens, else bullet items."""
    m = re.search(r"^#{1,6}\s*zon(?:e|a)s?\b[^\n]*\n(.*?)(?=^#{1,6}\s|\Z)", text, re.I | re.M | re.S)
    if not m:
        return []
    body = m.group(1)
    toks = re.findall(r"`([^`\n]+)`", body)
    if not toks:
        for line in body.splitlines():
            line = re.sub(r"^\s*[-*+]\s*", "", line).strip()
            toks += [x.strip() for x in re.split(r"[,\s]+", line.split(" — ")[0].split(" - ")[0]) if x.strip()]
    out = []
    for tok in toks:
        tok = tok.strip().strip(",;")
        if re.search(r"[/*]|\.\w{1,6}$", tok) and " " not in tok and tok not in out:
            out.append(tok)
    return out


def _glob_parts(g):
    return [p for p in g.strip().strip("/").split("/") if p]


def globs_overlap(a, b):
    """Could two path globs match a common file? Empty glob = the whole repo."""
    if not a or not b:
        return True
    pa, pb = _glob_parts(a), _glob_parts(b)
    for x, y in zip(pa, pb):
        if x == "**" or y == "**":
            return True
        if not (fnmatch.fnmatchcase(x, y) or fnmatch.fnmatchcase(y, x)):
            return False
    return True   # one is a directory prefix of the other


def zones_overlap(za, zb):
    if not za or not zb:
        return None if (za and zb) else ("**", "**")
    for a in za:
        for b in zb:
            if globs_overlap(a, b):
                return (a, b)
    return None


def zone_conflict(cfg, repo, zone, exclude=None):
    """(job_dir, glob_new, glob_live) of a live job of the same repo whose zone overlaps, else None."""
    for d in jobs.job_dirs(cfg):
        if exclude and os.path.abspath(d) == os.path.abspath(exclude):
            continue
        meta = util.read_meta(d)
        if meta.get("REPO") != repo or not jobs.alive(cfg, d):
            continue
        other = [z for z in meta.get("ZONE", "").split(",") if z]
        hit = zones_overlap(zone, other)
        if hit:
            return d, hit[0], hit[1]
    return None


# ── sessions ────────────────────────────────────────────────────────────────
def sessions_path(cfg):
    return os.path.join(cfg.state_dir, "sessions.jsonl")


def record_session(cfg, session_id, node, worktree, branch, profile, job):
    if session_id:
        os.makedirs(cfg.state_dir, exist_ok=True)
        util.append(sessions_path(cfg), json.dumps(
            {"session_id": session_id, "node": node, "worktree": worktree, "branch": branch,
             "profile": profile, "job": job}, ensure_ascii=False))


def find_session(cfg, sid):
    """Where a session ran: {node, worktree, branch, job_dir}. Reads sessions.jsonl, the legacy
    sesiones.tsv and, for the age check, the job directory that holds the session's result."""
    found = {}
    try:
        for line in jobs.slurp(sessions_path(cfg)).splitlines():
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if r.get("session_id") == sid:
                found = {"node": r.get("node"), "worktree": r.get("worktree") or "", "branch": r.get("branch") or ""}
    except OSError:
        pass
    if not found:
        try:
            for line in jobs.slurp(os.path.join(cfg.state_dir, "sesiones.tsv")).splitlines():
                f = line.rstrip("\n").split("\t") + ["", "", "", ""]
                if f[0] == sid:
                    found = {"node": f[1], "worktree": f[2], "branch": f[3]}
        except OSError:
            pass
    for d in reversed(jobs.job_dirs(cfg)):
        for name in ("summary.json", "result.json"):
            data = util.read_json(util.channel_file(d, name), {}) or {}
            if data.get("session_id") == sid:
                found.setdefault("node", util.read_meta(d).get("NODE"))
                found["job_dir"] = d
                return found
    return found or None


def session_age_min(job_dir):
    for name in ("rc", "result.json"):
        p = util.channel_file(job_dir, name)
        if os.path.exists(p):
            return int((time.time() - os.path.getmtime(p)) / 60)
    return 0


# ── building the worker command ─────────────────────────────────────────────
def broker_argv(python=None, pyz=None):
    """argv prefix of `delega broker`. DELEGA_BROKER_CMD overrides it (test hook)."""
    env = os.environ.get("DELEGA_BROKER_CMD")
    if env:
        return shlex.split(env)
    if pyz:
        return [python or "python3", pyz, "broker"]
    pkg = os.path.dirname(util.PKG_DIR)
    if pkg.endswith(".pyz"):
        return [sys.executable, pkg, "broker"]
    return [sys.executable, "-m", "delega", "broker"]


def claude_args(mode, resume, model, worktree=None, effort=None):
    a = ["-p", "--permission-mode", mode]
    if resume:
        a += ["--resume", resume]
    if model:
        a += ["--model", model]
    if effort:
        a += ["--effort", effort]
    if worktree:
        a += ["--worktree", worktree]
    return a


def caps_env(cfg, profile, project, args):
    caps = {"DELEGA_JOB_MAX_MIN": args.cap_min if args.cap_min is not None else cfg.policy("job.max_min", profile, project),
            "DELEGA_JOB_MAX_USD": args.cap_usd if args.cap_usd is not None else cfg.policy("job.max_usd", profile, project),
            "DELEGA_JOB_MAX_TURNS": args.cap_turns if args.cap_turns is not None else cfg.policy("job.max_turns", profile, project),
            "DELEGA_JOB_GRACE_S": cfg.policy("job.grace_s", profile, project),
            "DELEGA_STALL_S": cfg.policy("stall_s", profile, project),
            "DELEGA_ANSWER_WAIT_S": cfg.policy("answer_wait_s", profile, project),
            "DELEGA_LEASE_RENEW_S": cfg.policy("lease.renew_s", profile, project),
            "DELEGA_LOCALE": cfg.locale}
    return {k: str(v) for k, v in caps.items()}


def _home(rel):
    """Path relative to the node's $HOME as a shell word."""
    rel = rel.strip()
    if rel.startswith("~/"):
        rel = rel[2:]
    if os.path.isabs(rel):
        return shlex.quote(rel)
    return '"$HOME"/' + shlex.quote(rel)


def build_run_sh(node, profile, caps, chan, wt, argv_claude, engine=None, pi_model=None):
    """run.sh for a node: exports caps, locale and the profile's config dir, runs the broker in the worktree
    (directly, or with the worker inside `docker run` when node.runner == "docker")."""
    py = node.get("python", "python3")
    pyz = f"{remote.workdir(node)}/delega.pyz"
    cd = nodes.config_dir_for(profile, node)
    lines = ["#!/bin/bash -l"]
    lines += [f"export {k}={shlex.quote(v)}" for k, v in caps.items()]
    if cd:
        lines.append(f"export CLAUDE_CONFIG_DIR={_home(cd)}")
    lines.append(f"cd {_home(wt)} || {{ echo 99 > {_home(chan)}/rc; exit; }}")
    launcher = nodes.launcher_for(profile, node)
    if engine == "pi":      # Pi runs on the host, never in the claude docker image
        from .engines import pi as pi_engine
        broker = f"PYTHONPATH={_home(pyz)} {shlex.quote(py)} -m delega.engines.pi"
        worker = " ".join(shlex.quote(x) for x in pi_engine.pi_argv(pi_model))
        lines.append(f"{broker} run {_home(chan)} {_home(chan + '/brief.md')} -- {worker}"
                     f" < /dev/null 2>> {_home(chan)}/stderr.log")
        lines.append(f"rc=$?; test -f {_home(chan)}/rc || echo $rc > {_home(chan)}/rc")
        return "\n".join(lines) + "\n"
    if node.get("runner", "host") == "docker":
        image = node.get("docker_image")
        if not image:
            raise Refused(3, t("launch.err.docker_image", node=node["name"]))
        d = ["docker", "run", "--rm", "-i", "--user", '"$(id -u):$(id -g)"', "-w", '"$PWD"',
             "-v", '"$PWD":"$PWD"',   # worktree, writable
             "-v", f'{_home(remote.workdir(node) + "/")}:{_home(remote.workdir(node) + "/")}']
        # the worktree's .git points into the bare repo under the workdir: mounted at the same path
        if cd:
            d += ["-v", f'{_home(cd)}:{_home(cd)}:ro', "-e", f'CLAUDE_CONFIG_DIR={_home(cd)}']
        worker = " ".join(d) + " " + shlex.quote(image) + " " + " ".join(shlex.quote(x) for x in launcher + argv_claude)
    else:
        worker = " ".join(shlex.quote(x) for x in launcher + argv_claude)
    broker = os.environ.get("DELEGA_BROKER_CMD") or f"{shlex.quote(py)} {_home(pyz)} broker"
    lines.append(f"{broker} run {_home(chan)} {_home(chan + '/brief.md')} -- {worker}"
                 f" < /dev/null 2>> {_home(chan)}/stderr.log")
    lines.append(f"rc=$?; test -f {_home(chan)}/rc || echo $rc > {_home(chan)}/rc")
    return "\n".join(lines) + "\n"


# ── collecting results ──────────────────────────────────────────────────────
def print_summary(job_dir, rc):
    summ = util.read_json(util.channel_file(job_dir, "summary.json"), {}) or {}
    res = util.read_json(util.channel_file(job_dir, "result.json"))
    if res is None and not summ:
        print(t("launch.sum.no_output", rc=rc, dir=job_dir))
        return
    res = res or {}
    cost = summ.get("cost_usd", res.get("total_cost_usd"))
    print(t("launch.sum.line", rc=rc, session=summ.get("session_id") or res.get("session_id"),
            error=res.get("is_error"), min=summ.get("duration_min", "?"),
            messages=summ.get("messages", res.get("num_turns", "?")), tools=summ.get("tools", "?"),
            cost=cost) + (" · " + t("launch.sum.cap", cap=summ["cap"]) if summ.get("cap") else ""))
    print(t("launch.sum.report"))
    print(res.get("result", ""))


RC_NOT_STARTED, RC_BROKER_LOST, RC_NO_CONTACT = 98, 97, 96
SSH_DOWN = (255, 124)        # ssh could not reach the host / timed out: retry, never conclude anything


class NoContact(Exception):
    """The host did not answer after every retry. The job is left as it is (VM included)."""
    def __init__(self, waited_s, err):
        super().__init__(err)
        self.waited_s, self.err = waited_s, err


def retry_delays(cfg):
    """Waits between ssh retries: retry_s doubling up to retry_max_s, `ssh.retries` of them."""
    n, first, top = int(cfg.policy("ssh.retries")), float(cfg.policy("ssh.retry_s")), float(cfg.policy("ssh.retry_max_s"))
    return [min(first * 2 ** i, top) for i in range(n)]


def ssh_retry(cfg, node, cmd, timeout=30, delays=None):
    """remote.ssh that retries while ssh itself fails (rc 255/124) and raises NoContact when it gives up.
    A non-zero rc of the command (file missing, VM gone) is an answer and is returned as is."""
    delays = retry_delays(cfg) if delays is None else delays
    waited = 0.0
    for i in range(len(delays) + 1):
        r = remote.ssh(node, cmd, timeout=timeout)
        if r.returncode not in SSH_DOWN:
            return r
        if i == len(delays):
            break
        print(t("launch.ssh_retry", host=remote.alias(node), n=i + 1, total=len(delays), s=int(delays[i]),
                err=((r.stderr or "").strip().splitlines() or ["?"])[-1]), file=sys.stderr)
        time.sleep(delays[i])
        waited += delays[i]
    raise NoContact(waited, ((r.stderr or "").strip().splitlines() or ["?"])[-1])


def wait_for_rc(cfg, node, chan, poll_s, on_poll=None):
    """rc of the remote job. Never waits forever: if the broker shows no sign of life (no lease
    nor state file) within DELEGA_START_TIMEOUT_S → 98 (run.sh did not start); if its lease went
    stale without an rc (broker killed, node rebooted) → 97. ssh failures are retried with growing
    waits (`ssh.retries`, `ssh.retry_s`, `ssh.retry_max_s`); if the host stays silent → 96: nothing is
    concluded about the worker, which may well be running."""
    q = shlex.quote(chan)
    start_timeout = float(os.environ.get("DELEGA_START_TIMEOUT_S", 180))
    stale = float(cfg.policy("lease.stale_s"))
    t0 = time.time()
    # the node waits for rc itself (up to poll_s) and answers as soon as it appears
    wait_rc = f"i=0; while [ $i -lt {int(poll_s)} ] && ! test -f {q}/rc; do sleep 1; i=$((i+1)); done; cat {q}/rc"
    try:
        while True:
            if on_poll:
                on_poll()
            t_poll = time.time()
            r = ssh_retry(cfg, node, wait_rc, timeout=poll_s + 30)
            if r.returncode == 0:
                try:
                    return int(r.stdout.strip().splitlines()[-1])
                except (ValueError, IndexError):
                    return 1
            lease = ssh_retry(cfg, node, remote.lease_cmd(chan))
            if lease.returncode == 0:
                d, age = remote.lease_age(lease)      # by the node's clock, not this machine's
                if d and not d.get("final") and age > stale:
                    return RC_BROKER_LOST
            elif time.time() - t0 > start_timeout:
                alive = ssh_retry(cfg, node, f"test -f {q}/state.json || test -f {q}/estado.json")
                if alive.returncode != 0:
                    return RC_NOT_STARTED
            time.sleep(max(0.0, poll_s - (time.time() - t_poll)))
    except NoContact as e:
        node.setdefault("_no_contact", (e.waited_s, e.err))
        return RC_NO_CONTACT


def wait_and_finish(cfg, job_dir, poll_s=None, rc=None):
    """Remote job: wait for rc, copy the channel back, close the job, fetch the branch, scan, report.
    Shared by `delega run`, `delega adopt` and `delega recover` (which passes the rc it read: no wait).
    Returns the worker's rc (9 on forbidden terms in the branch, 96 if the host stopped answering)."""
    meta = util.read_meta(job_dir)
    node = remote.job_node(cfg, meta)
    given, rc = rc, None
    try:
        rc = _finish(cfg, job_dir, meta, node, poll_s, given)
        return rc
    finally:
        # without contact the VM (and the work in it) stays: `delega adopt`/`recover` closes it later
        if node.get("vm") and not node.get("keep_vm") and rc != RC_NO_CONTACT:
            kindling.destroy(node, node["vm"])


def _finish(cfg, job_dir, meta, node, poll_s, rc=None):
    chan = meta["CHANNEL"]
    poll_s = float(os.environ.get("DELEGA_WAIT_POLL_S", 20)) if poll_s is None else poll_s
    # the node cannot see this machine's Nod collector: its envelopes are pulled and forwarded from here
    if rc is None:
        rc = wait_for_rc(cfg, node, chan, poll_s, on_poll=lambda: nod.pull_and_forward(cfg, job_dir, meta))
    else:
        nod.pull_and_forward(cfg, job_dir, meta)
    if rc == RC_NO_CONTACT:
        return _disconnected(cfg, job_dir, meta, node)
    for f in COPY_BACK:
        remote.scp_from(node, f"{chan}/{f}", job_dir + "/")
    nod.forward(job_dir, meta, nod.job_terms(job_dir))
    util.add_meta(job_dir, END=int(time.time()))
    profile = cfg.profile(meta.get("PROFILE") or None)
    summ = jobs.ensure_summary(job_dir, rc, None if rc not in (RC_NOT_STARTED, RC_BROKER_LOST)
                               else {RC_NOT_STARTED: "not_started", RC_BROKER_LOST: "broker_lost"}[rc])
    sid = summ.get("session_id") or ""
    branch, repo_dir = meta.get("BRANCH", ""), meta.get("REPO_DIR", "")
    if sid and not meta.get("RESUMED"):
        record_session(cfg, sid, meta["NODE"], meta.get("WORKTREE", ""), branch, profile["name"], job_id_of(job_dir))
    _audit(cfg, "end", job=job_id_of(job_dir), profile=profile["name"], account=meta.get("ACCOUNT"),
           node=meta["NODE"], branch=branch, base=meta.get("BASE"), project=meta.get("PROJECT"),
           owner=meta.get("OWNER"), cost_usd=summ.get("cost_usd", summ.get("total_cost_usd")), rc=rc,
           vm=meta.get("VM") or None, golden=meta.get("GOLDEN") or None, dbs=meta.get("DBS") or None)
    hits = False
    if branch and repo_dir and os.path.isdir(repo_dir):
        if node.get("vm"):
            ok, log = kindling.fetch_branch(repo_dir, node, chan, job_dir, branch)
            source = os.path.join(job_dir, "out.bundle")
        else:
            ok, log = remote.fetch_branch(repo_dir, node, meta.get("REPO", ""), branch)
            source = f"{remote.alias(node)}:{remote.bare_rel(node, meta.get('REPO', ''))}"
        where, shown = None, branch
        if not ok and remote.is_checked_out_error(log):
            # the branch is open in a worktree here: git will not move it; bring it to refs/delega/<id>
            ok, log2, where = remote.fetch_into(repo_dir, source, branch, job_id_of(job_dir),
                                                None if node.get("vm") else remote._git_env())
            log += log2
            if ok and where == "ref":
                shown = f"refs/delega/{job_id_of(job_dir)}"
        with open(os.path.join(job_dir, "fetch.log"), "w") as f:
            f.write(log)
        if ok:
            last = subprocess.run(["git", "-C", repo_dir, "log", "--oneline", "-1", shown], capture_output=True,
                                  text=True).stdout.strip()
            sha = subprocess.run(["git", "-C", repo_dir, "rev-parse", "--verify", "-q", f"{shown}^{{commit}}"],
                                 capture_output=True, text=True).stdout.strip()
            if sha:                           # wave/clean read this instead of guessing from fetch.log
                util.add_meta(job_dir, FETCHED=sha)
            print(t("launch.branch.fetched", branch=branch, last=last))
            if where == "merged":
                print(t("launch.branch.merged", branch=branch))
            elif where == "ref":
                print(t("launch.branch.in_ref", branch=branch, ref=shown), file=sys.stderr)
            terms = _terms(profile.get("forbidden_terms_file"))
            hits = _report_scan(repo_dir, shown, meta.get("BASE"), terms)
            _audit(cfg, "scan", job=job_id_of(job_dir), branch=branch, node=meta["NODE"],
                   result="hits" if hits else "clean" if terms else "no_terms",
                   dbs=meta.get("DBS") or None)
        else:
            first = next((x.strip() for x in log.splitlines() if x.strip()), "?")
            print(t("launch.branch.fetch_failed", branch=branch, first=first, log=os.path.join(job_dir, "fetch.log")))
    print_summary(job_dir, rc)
    return 9 if hits and rc == 0 else rc


def _disconnected(cfg, job_dir, meta, node):
    """The host stopped answering: mark the job `disconnected` (no END) and say how to pick it up."""
    waited, err = node.get("_no_contact", (0, "?"))
    job = job_id_of(job_dir)
    util.add_meta(job_dir, DISCONNECTED=int(time.time()))
    _audit(cfg, "disconnected", job=job, node=meta.get("NODE"), vm=meta.get("VM") or None, err=err)
    print(t("launch.disconnected", host=remote.alias(node), min=max(1, round(waited / 60)), err=err,
            where=t("launch.disconnected.vm", vm=node["vm"]) if node.get("vm") else "", job=job), file=sys.stderr)
    return RC_NO_CONTACT


def _report_scan(repo_dir, branch, base, terms):
    if not terms:
        return False
    base = base or subprocess.run(["git", "-C", repo_dir, "merge-base", "HEAD", branch], capture_output=True,
                                  text=True).stdout.strip()
    r = _scan_branch(repo_dir, branch, base, terms)
    if r.get("files") or r.get("commit_lines"):
        print(t("launch.scan.hits", branch=branch))
        for f in r.get("files", []):
            print("  " + t("launch.scan.file", file=f))
        if r.get("commit_lines"):
            print("  " + t("launch.scan.commits", n=r["commit_lines"]))
        return True
    print(t("launch.scan.clean", branch=branch))
    return False


def job_id_of(job_dir):
    return jobs.job_id(job_dir)


# ── CLI ─────────────────────────────────────────────────────────────────────
def build_parser():
    ap = argparse.ArgumentParser(
        prog="delega run", description="Launch a Claude Code worker on this machine or on a node, wait for it "
        "and bring its branch back.", epilog="Exit codes:" + __doc__.split("Exit codes:")[1],
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("repo", help="git repository (or a folder inside it) the worker starts from")
    ap.add_argument("brief", help="file with the brief (see skills/delega/templates)")
    ap.add_argument("--node", default="auto", metavar="auto|local|NAME",
                    help="where to run: auto tries the profile's auto_order (default: kindling, then host nodes by "
                    "free RAM, then local)")
    ap.add_argument("--heavy", action="store_true",
                    help="heavy job (E2E with containers, benchmarks): --node auto skips kindling nodes")
    ap.add_argument("--rebuild-golden", action="store_true",
                    help="kindling: rebuild the repo golden first if its lockfile fingerprint differs from HEAD's")
    ap.add_argument("--profile", help="profile (account + policy); default: from repo_match, else the default profile")
    ap.add_argument("--requires", action="append", default=[], metavar="COMPUTE",
                    help="compute provider the job needs, as named in [compute.*] (repeatable)")
    ap.add_argument("--resume", metavar="SESSION_ID", help="continue a session on the node where it ran")
    ap.add_argument("--force-resume", action="store_true",
                    help="resume even if the session has been idle longer than policy resume_max_min")
    ap.add_argument("--mode", help="permission mode for the worker (default: policy permission_mode.default; "
                    "modes in permission_mode.deny are refused)")
    ap.add_argument("--model", help="model (default: the role's model, else the profile's)")
    ap.add_argument("--effort", choices=("low", "medium", "high", "xhigh", "max"),
                    help="Claude Code effort level for the worker (default: the CLI's)")
    ap.add_argument("--engine", choices=("claude", "pi"), default="claude",
                    help="worker engine (default claude); pi = `pi -p --mode json` (MiniMax), personal profiles only")
    ap.add_argument("--role", help="worker (default), reviewer, summarizer…: model and cost cap from [roles.<role>]; "
                    "a role with require_cap_usd is refused without --cap-usd")
    ap.add_argument("--worktree", metavar="NAME", help="local runs only: passed to claude --worktree")
    ap.add_argument("--branch", help="branch the worker commits to (default delega/<id>); an existing branch "
                    "on the node is continued (handoff)")
    ap.add_argument("--owner", help="orchestrator label for ps/watch (default: $DELEGA_OWNER or the folder name)")
    ap.add_argument("--cap-min", type=float, metavar="N", help="wall-clock cap in minutes (policy job.max_min)")
    ap.add_argument("--cap-usd", type=float, metavar="N", help="list-price cost cap (policy job.max_usd)")
    ap.add_argument("--cap-turns", type=int, metavar="N", help="assistant-message cap (policy job.max_turns)")
    ap.add_argument("--zone", action="append", default=[], metavar="GLOB",
                    help="files this job may touch (repeatable); default: the brief's `## Zone` section, else "
                    "the whole repo. Refused when a live job of the same repo overlaps")
    ap.add_argument("--db", action="append", default=[], metavar="NAME",
                    help="kindling only: a throwaway copy of this project database inside the job's VM (repeatable, "
                    "or all); those declared attach = \"always\" come anyway")
    ap.add_argument("--db-mode", choices=("auto", "golden", "volume"),
                    help="golden: clone the data golden (databases already loaded); volume: restore from the "
                    "dump volume; auto (default): golden while it is fresh")
    ap.add_argument("--with-ref", action="append", default=[], metavar="BRANCH",
                    help="kindling only: also send this local branch to the VM (repeatable)")
    ap.add_argument("--no-lint", action="store_true",
                    help="skip the brief checks (done-when, cap, report; branch, live run, text)")
    ap.add_argument("--over-budget", action="store_true", help="launch even if the daily budget is spent")
    ap.add_argument("--allow-version-skew", action="store_true",
                    help="allow a node whose claude MAJOR.MINOR differs from this machine's")
    return ap


def main(argv):
    args = build_parser().parse_args(argv)
    try:
        cfg = _config.load()
    except _config.ConfigError as e:
        print(f"delega: {e}", file=sys.stderr)
        return 3
    return Launch(cfg, args, argv).run()


def queue_args(argv, args):
    """`delega run` options of argv without the two positionals, to relaunch it from the queue."""
    rest, pos = list(argv), [args.repo, args.brief]
    for x in pos:
        if x in rest:
            rest.remove(x)
    return rest


class Launch:
    def __init__(self, cfg, args, argv=None):
        self.cfg, self.args, self.argv = cfg, args, list(argv or [])
        self.job_dir = None
        self.started = False
        self.vm = None          # kindling: node dict with the job's microVM, once created
        self.pi_model = None
        self.dbs = []           # database specs the job gets (kindling only)
        self.ctx = {}           # profile, node and repo of the launch, for the audit of a refusal
        self.budget = (0.0, 0.0)

    # -- helpers
    def fail(self, e):
        print(("ERROR: " if e.rc else "") + e.msg, file=sys.stderr)
        _audit(self.cfg, e.event, job=jobs.job_id(self.job_dir) if self.job_dir else None,
               reason=e.msg[:200], rc=e.rc, **dict(self.ctx, **e.fields))
        return e.rc

    def full(self, e):
        """Host full: the job folder goes (nothing ran), the brief is queued once and `delega tick`
        launches it when there is room. From the queue itself, or with queue.when_full = "fail", it
        only fails, with the fix."""
        _audit(self.cfg, e.event, reason=e.msg[:200], rc=e.rc, **dict(self.ctx, **e.fields))
        if self.job_dir and os.path.isdir(self.job_dir):
            import shutil
            shutil.rmtree(self.job_dir, ignore_errors=True)
        self.job_dir = None
        a = self.args
        rest = queue_args(self.argv, a)
        if os.environ.get("DELEGA_FROM_QUEUE") or self.cfg.policy("queue.when_full") == "fail":
            cmd = " ".join(shlex.quote(x) for x in ["delega", "queue", "add", a.repo, a.brief]
                           + (["--", *rest] if rest else []))
            print("ERROR: " + t("launch.full.fail", reason=e.msg, cmd=cmd), file=sys.stderr)
            return e.rc
        from . import queue
        item, new = queue.add_once(self.cfg, a.repo, a.brief, run_args=rest)
        print(t("launch.full.queued" if new else "launch.full.already", reason=e.msg, id=item["id"]),
              file=sys.stderr)
        return e.rc

    def run(self):
        try:
            return self._run()
        except Full as e:
            return self.full(e)
        except Refused as e:
            return self.fail(e)
        except _config.ConfigError as e:
            return self.fail(Refused(3, str(e)))
        except remote.RemoteError as e:
            return self.fail(Refused(5, str(e)))
        except Exception as e:   # a crash before the worker starts is still a refused launch for the audit
            if not self.started:
                _audit(self.cfg, "refused", job=jobs.job_id(self.job_dir) if self.job_dir else None,
                       reason=f"{type(e).__name__}: {e}"[:200], rc=1, **self.ctx)
            raise
        finally:
            # A launch that dies before the worker starts must not look alive for hours.
            if self.job_dir and not self.started and os.path.isdir(self.job_dir):
                jobs.close_job(self.job_dir, "launch_failed")
                if self.vm:
                    kindling.destroy(self.vm, self.vm["vm"])

    def _run(self):
        cfg, a = self.cfg, self.args
        repo_dir = os.path.abspath(a.repo)
        if not os.path.isdir(repo_dir):
            raise Refused(REFUSED_RC, t("launch.err.no_repo", path=repo_dir))
        try:
            with open(a.brief, encoding="utf-8") as f:
                brief_text = f.read()
        except OSError:
            brief_text = ""
        if not brief_text.strip():
            raise Refused(REFUSED_RC, t("launch.err.brief_empty", path=a.brief))
        # 1. profile / project
        matched = cfg.matched_profile(repo_dir)
        profile = cfg.profile(a.profile or os.environ.get("DELEGA_PROFILE") or matched or cfg.profile_for(repo_dir))
        if matched and matched != profile["name"]:
            raise Refused(REFUSED_RC, t("launch.err.profile_mismatch", profile=profile["name"], repo=repo_dir,
                                        matched=matched))
        project = cfg.project_for(repo_dir)
        self.ctx = {"profile": profile["name"]}
        pol = lambda k: cfg.policy(k, profile, project)
        engine = a.engine or "claude"
        if engine == "pi":
            from .engines import pi as pi_engine
            why = pi_engine.refuse_reason(profile, a.model)
            if why:
                raise Refused(REFUSED_RC, why)
            self.pi_model = a.model        # explicit only: role/profile models are Claude's
        role = role_settings(cfg, profile, a.role or "worker")
        if a.role and role is None:
            raise Refused(REFUSED_RC, t("launch.err.role_unknown", role=a.role))
        if role:
            if role.get("require_cap_usd") and a.cap_usd is None:
                raise Refused(REFUSED_RC, t("launch.err.role_cap", role=a.role or "worker"))
            a.model = a.model or role.get("model")
            if a.cap_usd is None and role.get("cap_usd") is not None:
                a.cap_usd = float(role["cap_usd"])
        if a.branch and project:
            prefixes = cfg.projects[project].get("branch_prefixes")
            if prefixes and not any(a.branch.startswith(p) for p in prefixes):
                raise Refused(REFUSED_RC, t("launch.err.branch_prefix", branch=a.branch, prefixes=", ".join(prefixes)))
        # 2. permission mode
        mode = a.mode or pol("permission_mode.default")
        if mode in (pol("permission_mode.deny") or []):
            raise Refused(REFUSED_RC, t("launch.err.mode_denied", mode=mode))
        # 3. daily budget
        today = time.strftime("%Y%m%d")
        spent, limit = _spend_total(cfg, today, profile=profile["name"]), float(pol("budget.day_usd"))  # cada perfil, su tope
        if not a.over_budget and spent >= limit:
            raise Refused(8, t("launch.err.budget", spent=f"{spent:.2f}", limit=f"{limit:.2f}"))
        self.budget = (spent, limit)
        repo = remote.repo_name(repo_dir) if _is_git(repo_dir) else os.path.basename(repo_dir)
        zone = a.zone or zones_from_brief(brief_text)
        self.ctx["repo"] = repo
        read_only = (a.role or "worker") in READ_ONLY_ROLES
        # 4. brief lint
        if not a.resume and not a.no_lint:
            missing = lint_brief(brief_text, cfg.locale, pol("lint.require"))
            if missing:
                raise Refused(REFUSED_RC, t("launch.err.lint", missing="; ".join(t("launch.lint." + m) for m in missing)))
            zone_needed = not read_only and not zone and bool(zone_conflict(cfg, repo, []))
            found = lint.check_for(brief_text, cfg, profile, project, a.requires, zone_needed)
            found += [("warn", c, p) for c, p in lint.check_rounds(cfg, a.branch)]
            for level, code, params in found:
                print(t("launch.lint_rule." + level, msg=t("lint." + code, **params)), file=sys.stderr)
            if found:
                _audit(cfg, "lint", profile=profile["name"], project=project,
                       codes=[f"{lv}:{c}" for lv, c, _ in found])
            errors = [c for lv, c, _ in found if lv == "error"]
            if errors:
                raise Refused(REFUSED_RC, t("launch.err.lint_rules", codes=", ".join(errors)))
        # 5. zones
        clash = None if read_only else zone_conflict(cfg, repo, zone)
        if clash:
            raise Full(t("launch.err.zone", job=os.path.basename(clash[0]), mine=clash[1], theirs=clash[2]))
        self._warn_behind(repo_dir, a.branch)
        # 6. forbidden terms in the brief (never print what matched)
        terms = _terms(profile.get("forbidden_terms_file"))
        hits = _scan_text(brief_text, terms)
        if hits:
            raise Refused(9, t("launch.err.forbidden", n=len(hits)))
        # 7. databases: only on kindling, the data never leaves its host
        try:
            self.dbs = databases.select(cfg, project, a.db)
            databases.check_profile(cfg, repo_dir, profile["name"], self.dbs)
        except databases.DbError as e:
            raise Refused(REFUSED_RC, str(e))
        # 8. resume guard + node affinity
        prev, node_opt = None, a.node
        if a.db and not a.resume:
            try:
                node_opt = databases.kindling_node(cfg, profile, self.dbs, node_opt)
            except databases.DbError as e:
                raise Refused(REFUSED_RC, str(e))
        if a.resume:
            prev = find_session(cfg, a.resume)
            if prev and prev.get("node"):
                node_opt = prev["node"]
            elif node_opt == "auto":
                raise Refused(REFUSED_RC, t("launch.err.resume_unknown", session=a.resume))
            if prev and prev.get("job_dir") and not a.force_resume:
                age = session_age_min(prev["job_dir"])
                if age > pol("resume_max_min"):
                    raise Refused(REFUSED_RC, t("launch.err.resume_old", age=age, max=pol("resume_max_min"),
                                                job=jobs.job_id(prev["job_dir"])))
        # job dir
        for bump in range(120):       # ids are per second + pid: several launches in one process need distinct ones
            job_id = time.strftime("%Y%m%d-%H%M%S", time.localtime(time.time() + bump)) + f"-{os.getpid()}"
            self.job_dir = os.path.join(cfg.state_dir, f"{job_id}-{repo}")
            try:
                os.makedirs(self.job_dir)
                break
            except FileExistsError:
                self.job_dir = None
        else:
            raise Refused(5, t("launch.err.no_job_id"))
        with open(os.path.join(self.job_dir, "brief.md"), "w", encoding="utf-8") as f:
            f.write(brief_text)
        owner = a.owner or jobs.owner_label()
        base = _git(repo_dir, "rev-parse", "HEAD") or ""
        with open(os.path.join(self.job_dir, "waiter.pid"), "w") as f:
            f.write(str(os.getpid()))
        util.add_meta(self.job_dir, OWNER=owner, PROFILE=profile["name"], PROJECT=project or "", REPO=repo,
                      REPO_DIR=repo_dir, ZONE=",".join(zone), BASE=base, BRANCH=a.branch or "")
        # 8. node selection
        node_name = self._choose_node(profile, node_opt, a.requires, prev, repo)
        self.ctx["node"] = node_name
        # 9-11. identity, compute, version
        if node_name == "local":
            live = jobs.live_counts(cfg, exclude=self.job_dir).get("local", 0)
            if not a.resume and live >= pol("max_local_jobs"):
                raise Full(t("launch.err.local_full", live=live, n=pol("max_local_jobs")))
            p = nodes.local_probe(cfg, profile, a.requires)
            node = None
        else:
            node = cfg.node(node_name)
            if profile["name"] not in node["profiles"]:
                raise Refused(5, t("launch.err.node_profile", node=node_name, profile=profile["name"]))
            p = nodes.probe(cfg, node, profile, a.requires)
            mx = node.get("max_jobs")
            live = jobs.live_counts(cfg, exclude=self.job_dir).get(node_name, 0)
            if not a.resume and mx and live >= mx:
                raise Full(t("launch.err.node_full", node=node_name, live=live, n=mx))
        if not p["ok"] and p["kind"] == "resources":
            raise Full(t("launch.err.node_not_ok", node=node_name, reason=p["reason"], fix=p["fix"]))
        if not p["ok"]:
            raise Refused(4 if p["kind"] == "identity" else 5,
                          t("launch.err.node_not_ok", node=node_name, reason=p["reason"], fix=p["fix"]))
        if node and not kindling.is_kindling(node):   # kindling: checked inside the VM once it exists
            lv = nodes.claude_version(profile["launcher"], profile.get("config_dir"))
            if not a.allow_version_skew and lv and not nodes.same_minor(lv, p.get("claude_version")):
                raise Refused(5, t("launch.err.version", node=node_name, remote=p.get("claude_version"), local=lv))
        account = p.get("email") or ""
        caps = caps_env(cfg, profile, project, a)
        if engine == "pi" and kindling.is_kindling(node):
            raise Refused(REFUSED_RC, t("engine.pi.no_kindling", node=node_name))
        if a.effort and engine != "claude":
            print(t("launch.effort_ignored", engine=engine), file=sys.stderr)
            a.effort = None
        argv_claude = claude_args(mode, a.resume, a.model or profile.get("model"),
                                  None if node else a.worktree, a.effort)
        self.engine_audit = {"engine": engine, "model": (self.pi_model or pi_engine.DEFAULT_MODEL) if engine == "pi"
                             else a.model or profile.get("model"), "effort": a.effort}
        util.add_meta(self.job_dir, ACCOUNT=account, CLAUDE_VERSION=p.get("claude_version") or "",
                      DELEGA_VERSION=_version(), RESUMED="1" if a.resume else "", EFFORT=a.effort or "")
        if self.dbs and a.db and not kindling.is_kindling(node):
            raise Refused(REFUSED_RC, t("launch.err.db_not_kindling", node=node_name))
        if not kindling.is_kindling(node):
            self.dbs = []       # attach = "always" means every kindling job of the project
        caps = dict(caps, **context.job_env(job_id, node_name, profile,
                                            a.branch or ("" if node is None else f"delega/{job_id}")))
        if node is None:
            return self._run_local(profile, project, repo_dir, account, caps, argv_claude, repo)
        if kindling.is_kindling(node):
            return self._run_kindling(profile, project, node, repo_dir, repo, job_id, account, caps, argv_claude)
        return self._run_remote(profile, project, node, repo_dir, repo, job_id, account, caps, argv_claude, prev)

    def _warn_behind(self, repo_dir, branch):
        """Only HEAD travels to the node: say so when origin/<branch> has commits HEAD does not."""
        if not _is_git(repo_dir):
            return
        b = branch or _git(repo_dir, "rev-parse", "--abbrev-ref", "HEAD")
        if not b or b == "HEAD" or not _git(repo_dir, "rev-parse", "--verify", "-q", f"refs/remotes/origin/{b}"):
            return
        n = _git(repo_dir, "rev-list", "--count", f"HEAD..refs/remotes/origin/{b}")
        if n and n.isdigit() and int(n) > 0:
            print(t("launch.warn.behind", n=n, branch=b), file=sys.stderr)

    # -- node choice
    def _choose_node(self, profile, node_opt, requires, prev, repo=None):
        cfg = self.cfg
        if node_opt == "local":
            name = "local"
        elif node_opt != "auto":
            name = node_opt
        else:
            def record(choice):
                util.add_meta(self.job_dir, NODE=choice)
            name = nodes.select(cfg, profile, requires, lambda: jobs.live_counts(cfg, exclude=self.job_dir),
                                on_choice=record, job={"repo": repo, "heavy": self.args.heavy})
            if name == "local":
                print(t("launch.local_fallback"))
        util.add_meta(self.job_dir, NODE=name)
        return name

    # -- local
    def _run_local(self, profile, project, repo_dir, account, caps, argv_claude, repo):
        cfg, a = self.cfg, self.args
        chan = self.job_dir
        env = {**os.environ, **caps}
        if profile.get("config_dir"):
            env["CLAUDE_CONFIG_DIR"] = _config.expand(profile["config_dir"])
        pkg = os.path.dirname(util.PKG_DIR)
        if not pkg.endswith(".pyz"):
            env["PYTHONPATH"] = pkg + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        util.add_meta(self.job_dir, CHANNEL=chan, WORKTREE=repo_dir)
        self._forbidden_file(profile, chan)
        self._context(profile, project, "local", a.branch or "", account, caps)
        job_id = jobs.job_id(self.job_dir)
        _audit(cfg, "launch", job=job_id, profile=profile["name"], account=account, node="local",
               branch=a.branch or "", base=util.read_meta(self.job_dir).get("BASE"), project=project,
               owner=util.read_meta(self.job_dir).get("OWNER"), **self.engine_audit)
        print(t("launch.start", dir=self.job_dir, node="local", owner=util.read_meta(self.job_dir).get("OWNER"),
                id=job_id))
        if a.engine == "pi":
            from .engines import pi as pi_engine
            argv = pi_engine.runner_argv() + ["run", chan, os.path.join(self.job_dir, "brief.md"), "--"] \
                + pi_engine.pi_argv(self.pi_model)
        else:
            argv = broker_argv() + ["run", chan, os.path.join(self.job_dir, "brief.md"), "--"] + profile["launcher"] + argv_claude
        self.started = True
        rc = subprocess.run(argv, cwd=repo_dir, env=env, stdin=subprocess.DEVNULL).returncode
        util.add_meta(self.job_dir, END=int(time.time()))
        summ = jobs.ensure_summary(self.job_dir, rc)
        if summ.get("session_id") and not a.resume:
            record_session(cfg, summ["session_id"], "local", "", a.branch or "", profile["name"], job_id)
        _audit(cfg, "end", job=job_id, profile=profile["name"], account=account, node="local",
               branch=a.branch or "", project=project, owner=util.read_meta(self.job_dir).get("OWNER"),
               cost_usd=summ.get("cost_usd", summ.get("total_cost_usd")), rc=rc)
        print_summary(self.job_dir, rc)
        return rc

    def _context(self, profile, project, node_label, branch, account, caps, **kw):
        meta = util.read_meta(self.job_dir)
        text = context.render(jobs.job_id(self.job_dir), profile, account, node_label, branch, meta.get("BASE"),
                              project, [z for z in meta.get("ZONE", "").split(",") if z], caps, self.budget, **kw)
        return context.write(self.job_dir, text)

    def _forbidden_file(self, profile, chan, node=None):
        path = profile.get("forbidden_terms_file")
        terms = _terms(path)
        if terms:
            with open(os.path.join(self.job_dir, "forbidden.txt"), "w", encoding="utf-8") as f:
                f.write("\n".join(terms) + "\n")

    # -- remote
    def _run_remote(self, profile, project, node, repo_dir, repo, job_id, account, caps, argv_claude, prev):
        cfg, a = self.cfg, self.args
        name = node["name"]
        if not _is_git(repo_dir):
            raise Refused(REFUSED_RC, t("launch.err.not_git", path=repo_dir))
        sha = remote.ensure_pyz(cfg, node)
        chan = remote.channel_rel(node, job_id)
        if prev and prev.get("worktree"):
            wt, branch = prev["worktree"], prev.get("branch") or a.branch or ""
        else:
            branch = a.branch or f"delega/{job_id}"
            if _git(repo_dir, "status", "--porcelain", "--untracked-files=no"):
                print(t("launch.warn.dirty", dir=repo_dir, sha=_git(repo_dir, "rev-parse", "--short", "HEAD")))
            remote.push_head(repo_dir, node, job_id, cfg.projects.get(cfg.project_for(repo_dir) or "", {}).get("git") or profile.get("git"))
            self._free_branch(node, repo, branch)
            wt = remote.make_worktree(node, repo, job_id, branch)
        util.add_meta(self.job_dir, CHANNEL=chan, BRANCH=branch, WORKTREE=wt, PYZ_SHA=sha)
        remote.must(remote.ssh(node, f"mkdir -p {shlex.quote(chan)}"), "mkdir channel")
        remote.must(remote.scp_to(node, os.path.join(self.job_dir, "brief.md"), f"{chan}/brief.md"), "upload brief")
        self._forbidden_file(profile, chan)
        if os.path.exists(os.path.join(self.job_dir, "forbidden.txt")):
            remote.must(remote.scp_to(node, os.path.join(self.job_dir, "forbidden.txt"), f"{chan}/forbidden.txt"),
                        "upload forbidden.txt")
        caps = dict(caps, DELEGA_BRANCH=branch)
        remote.must(remote.scp_to(node, self._context(profile, project, name, branch, account, caps),
                                  f"{chan}/context.md"), "upload context.md")
        run_sh = build_run_sh(node, profile, caps, chan, wt, argv_claude, a.engine, self.pi_model)
        local_sh = os.path.join(self.job_dir, "run.sh")
        with open(local_sh, "w") as f:
            f.write(run_sh)
        remote.must(remote.scp_to(node, local_sh, f"{chan}/run.sh"), "upload run.sh")
        meta = util.read_meta(self.job_dir)
        _audit(cfg, "launch", job=job_id, profile=profile["name"], account=account, node=name, branch=branch,
               base=meta.get("BASE"), project=project, owner=meta.get("OWNER"), **self.engine_audit)
        # detached from this connection: if the ssh drops, the worker keeps going
        remote.must(remote.ssh(node, f"S=$(command -v setsid || true); nohup $S bash -l {_home(chan + '/run.sh')} > /dev/null 2>&1 < /dev/null &"),
                    "start worker")
        self.started = True
        print(t("launch.started_remote", node=name, wt=wt, branch=branch, id=job_id))
        return wait_and_finish(cfg, self.job_dir)

    # -- kindling: one ephemeral microVM per job
    def _free_branch(self, node, repo, branch):
        """`--branch` on a branch another worktree of the node still has open: retire that worktree when its
        job has ended, refuse (rc 5) when the job is alive or unknown."""
        holder = remote.worktree_holder(node, repo, branch)
        if not holder:
            return
        holder_job = os.path.basename(os.path.dirname(holder.rstrip("/")))
        for d in jobs.job_dirs(self.cfg):
            if jobs.job_id(d) == holder_job and util.read_meta(d).get("END"):
                remote.remove_worktree(node, repo, holder)
                print(t("launch.worktree.retired", job=holder_job, branch=branch))
                return
        raise Refused(5, t("launch.err.branch_in_use", branch=branch, job=holder_job, path=holder))

    def _run_kindling(self, profile, project, node, repo_dir, repo, job_id, account, caps, argv_claude):
        cfg, a = self.cfg, self.args
        if a.resume:
            raise Refused(REFUSED_RC, t("launch.err.kindling_resume"))
        if not _is_git(repo_dir):
            raise Refused(REFUSED_RC, t("launch.err.not_git", path=repo_dir))
        token = kindling.read_token(node)
        vm, golden = kindling.vm_name(job_id), kindling.golden(node, repo)
        try:
            from . import golden as _golden
            _golden.ensure_fresh(cfg, profile, node, project, repo_dir, golden, rebuild=a.rebuild_golden)
        except databases.DbError as e:
            raise Refused(5, str(e))
        image, db_mode, why = golden, None, ""
        if self.dbs:
            try:
                db_mode, image, why = databases.plan(cfg, node, golden, self.dbs, a.db_mode)
            except databases.DbError as e:
                raise Refused(REFUSED_RC, str(e))
            if why:
                print(t("launch.db_fallback", why=why))
        util.add_meta(self.job_dir, VM=vm, GOLDEN=image)
        node = dict(node, vm=vm)
        t0 = time.time()
        # the host freezes the VM past cap + grace + margin even if this machine dies; real data is removed instead
        try:
            kindling.create(node, vm, image, ttl=kindling.ttl_min(cfg, caps, profile["name"], project),
                            on_ttl="remove" if self.dbs else "freeze",
                            labels={"delega.job": job_id, "delega.owner": util.read_meta(self.job_dir).get("OWNER") or "?"})
        except remote.RemoteError as e:
            if kindling.no_room(str(e)):      # the host's memory, not max_jobs: same as a full node
                raise Full(str(e).strip().splitlines()[0][:300])
            raise
        self.vm = node
        dbrecs = []
        if self.dbs:
            try:
                dbrecs = databases.attach(cfg, node, vm, self.dbs, db_mode)
            except databases.DbError as e:
                raise Refused(5, str(e))
            caps = dict(caps, **databases.env(self.dbs))
            util.add_meta(self.job_dir, DBS=",".join(f"{r['name']}:{r['volume']}@{r['sha']}" for r in dbrecs),
                          DB_MODE=db_mode)
            for r in dbrecs:
                print(t("launch.db_ready", name=r["name"], engine=r["engine"], mode=r["mode"], s=r["s"], check=r["check"]))
        rv = remote.ssh(node, " ".join(shlex.quote(x) for x in nodes.launcher_for(profile, node) + ["--version"]))
        m = re.search(r"\d+\.\d+(\.\d+)?", rv.stdout or "")
        vv = m.group(0) if m else None
        lv = nodes.claude_version(profile["launcher"], profile.get("config_dir"))
        if not a.allow_version_skew and lv and not nodes.same_minor(lv, vv):
            raise Refused(5, t("launch.err.version", node=node["name"], remote=vv, local=lv))
        sha = remote.ensure_pyz(cfg, node)
        chan = remote.channel_rel(node, job_id)
        branch = a.branch or f"delega/{job_id}"
        if _git(repo_dir, "status", "--porcelain", "--untracked-files=no"):
            print(t("launch.warn.dirty", dir=repo_dir, sha=_git(repo_dir, "rev-parse", "--short", "HEAD")))
        remote.must(remote.ssh(node, f"mkdir -p {shlex.quote(chan)}"), "mkdir channel")
        for r in a.with_ref:
            if not _git(repo_dir, "rev-parse", "--verify", "-q", f"refs/heads/{r}^{{commit}}"):
                raise Refused(REFUSED_RC, t("kindling.err.with_ref", ref=r))
        kindling.push_head(repo_dir, node, chan, job_id, cfg.projects.get(cfg.project_for(repo_dir) or "", {}).get("git") or profile.get("git"),
                           refs=a.with_ref)
        wt = kindling.make_worktree(node, job_id, branch)
        util.add_meta(self.job_dir, CHANNEL=chan, BRANCH=branch, WORKTREE=wt, PYZ_SHA=sha, ACCOUNT=node.get("account", ""),
                      CLAUDE_VERSION=vv or "")
        remote.must(remote.scp_to(node, os.path.join(self.job_dir, "brief.md"), f"{chan}/brief.md"), "upload brief")
        self._forbidden_file(profile, chan)
        if os.path.exists(os.path.join(self.job_dir, "forbidden.txt")):
            remote.must(remote.scp_to(node, os.path.join(self.job_dir, "forbidden.txt"), f"{chan}/forbidden.txt"),
                        "upload forbidden.txt")
        caps = dict(caps, DELEGA_KEEP_ENV=kindling.keep_env(node), DELEGA_BRANCH=branch)
        ctx = self._context(profile, project, node["name"], branch, node.get("account", ""), caps, vm=vm, image=image,
                            egress=node.get("egress_allow", kindling.DEFAULT_EGRESS), dbs=self.dbs, db_mode=db_mode)
        remote.must(remote.scp_to(node, ctx, f"{chan}/context.md"), "upload context.md")
        local_sh = os.path.join(self.job_dir, "run.sh")
        with open(local_sh, "w") as f:
            f.write(build_run_sh(node, profile, caps, chan, wt, argv_claude))
        remote.must(remote.scp_to(node, local_sh, f"{chan}/run.sh"), "upload run.sh")
        print(t("launch.kindling_ready", vm=vm, image=image, s=int(time.time() - t0)))
        meta = util.read_meta(self.job_dir)
        _audit(cfg, "launch", job=job_id, profile=profile["name"], account=meta.get("ACCOUNT"), node=node["name"],
               branch=branch, base=meta.get("BASE"), project=project, owner=meta.get("OWNER"), vm=vm, golden=image,
               dbs=[{k: r[k] for k in ("name", "engine", "volume", "sha", "mode", "check")} for r in dbrecs] or None,
               db_fallback=why or None, **self.engine_audit)
        remote.must(kindling.start_worker(node, chan, token), "start worker")
        token = None
        self.started = True
        print(t("launch.started_remote", node=f"{node['name']}:{vm}", wt=wt, branch=branch, id=job_id))
        return wait_and_finish(cfg, self.job_dir)


def _is_git(path):
    return _git(path, "rev-parse", "--git-dir") is not None


_git = _config._git


def _version():
    from . import __version__
    return __version__
