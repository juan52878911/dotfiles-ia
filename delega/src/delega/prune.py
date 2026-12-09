"""prune: the 7-day life of what an orchestration leaves behind.

`delega prune [--org o] [--ttl 7d] [--yes] [--json]` lists (and with --yes deletes):

* **branches delega launched** (in `tareas.rama` of the org's memory or in a job's `meta`, and with one
  of the project's `branch_prefixes`): a merged one 7 days after the merge, an unmerged one (task
  `bloqueada`, or job with END not integrated) 7 days after its last activity. Never `main`/`master`/the
  default branch/the destination of an `activo` flow, a branch whose task is `pendiente`, `lanzada`, `ok`
  or `arreglo`, one with an open PR, or one whose tip moved since delega last saw it (the clock restarts).
  Deleted on GitHub (`git push origin --delete`), in every node's bare, in the relevo clone and in the
  local checkouts (worktrees only when clean). A `prune.rama` event with the sha is written first (the
  org's memory, else the audit) and `delega prune --restore <branch>` recreates it from that sha.
* **job directories**: `clean.clean(..., older_than_s=ttl, yes=True)`.
* **docker**: a compose project whose working dir is inside an ended job is stopped (restart=no) as soon
  as the job ends and removed (`down -v`) after the ttl; the build cache older than the ttl is pruned.

`tick --daemon` runs it (`daemon_pass`) at most once every 24 h (the first time 24 h after the daemon
first sees the memory); a failure never stops the tick.
"""
import argparse
import io
import json
import os
import re
import shlex
import subprocess
import sys
import time

from . import audit, clean, jobs, remote, util
from . import config as _config
from .i18n import t

PROTECTED_STATES = ("pendiente", "lanzada", "ok", "arreglo", "rojo")
DEFAULT_PREFIXES = ("claude/", "delega/")
ALWAYS_KEPT = ("main", "master")
DAEMON_EVERY_S = 24 * 3600
COMPOSE_EVERY_S = 600
META_KEY = "prune.ultima"
EV_BRANCH, EV_DELETED, EV_PASS, EV_ERROR = "prune.rama", "prune.borrada", "prune.pasada", "prune.error"
_SHA = re.compile(r"[0-9a-f]{7,40}")
_PS_FORMAT = ('{{.ID}}\\t{{.Label "com.docker.compose.project"}}\\t'
              '{{.Label "com.docker.compose.project.working_dir"}}\\t{{.State}}')


# ── small helpers ─────────────────────────────────────────────────────────────────────────────
class _R:
    def __init__(self, rc, out="", err=""):
        self.returncode, self.stdout, self.stderr = rc, out or "", err or ""


def _local(argv, cwd=None, timeout=120, env=None):
    try:
        r = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, timeout=timeout,
                           stdin=subprocess.DEVNULL, env=env)
        return _R(r.returncode, r.stdout, r.stderr)
    except FileNotFoundError as e:
        return _R(127, "", str(e))
    except subprocess.TimeoutExpired:
        return _R(124, "", "timeout")


def _git(path, *args, timeout=120, net=False):
    """git in a local checkout; `net` uses delega's ssh (batch mode, timeouts) for the remote."""
    return _local(["git", "-C", path, *args], timeout=timeout, env=remote._git_env() if net else None)


def _self_node(cfg):
    from . import relevo
    return relevo.node_name(cfg)


def _on(cfg, node, argv_or_cmd, timeout=120):
    """Run on a node: locally when the node is this machine (`[relevo] node`), else over ssh."""
    cmd = argv_or_cmd if isinstance(argv_or_cmd, str) else shlex.join(argv_or_cmd)
    if node.get("name") == _self_node(cfg):
        try:
            r = subprocess.run(["bash", "-c", cmd], cwd=os.path.expanduser("~"), capture_output=True, text=True,
                               timeout=timeout, stdin=subprocess.DEVNULL)
            return _R(r.returncode, r.stdout, r.stderr)
        except subprocess.TimeoutExpired:
            return _R(124, "", "timeout")
    return remote.ssh(node, cmd, timeout=timeout)


def _host_nodes(cfg):
    out = []
    for name in cfg.nodes:
        node = cfg.node(name)
        if node.get("runner") != "kindling":
            out.append(node)
    return out


def _err(r):
    return (r.stderr or r.stdout or f"rc={r.returncode}").strip()[-200:]


def _basename(repo):
    return re.sub(r"\.git$", "", str(repo).strip().rstrip("/")).rsplit("/", 1)[-1].rsplit(":", 1)[-1]


def ttl_seconds(cfg, project=None, override=None):
    return clean.duration(override if override is not None else cfg.retention_ttl(project))


def _days(s):
    return f"{s / 86400:.1f}d"


# ── state (what delega last saw of each branch) ──────────────────────────────────────────────
def _state_path(cfg):
    return os.path.join(cfg.state_dir, "prune.json")


def _load_state(cfg):
    return util.read_json(_state_path(cfg), {}) or {}


def _save_state(cfg, state):
    os.makedirs(cfg.state_dir, exist_ok=True)
    util.write_json(_state_path(cfg), state)


# ── the memory (optional: the personal profile has none) ─────────────────────────────────────
def _client(cfg, org, owner=None):
    """A queue.MemClient for the org, or None when there is no [memoria] to use."""
    if not cfg.memoria:
        return None
    try:
        org = cfg.resolve_org(org)
    except _config.ConfigError:
        if org:
            raise
        return None
    from . import queue
    return queue.MemClient(cfg, org, owner or os.environ.get("DELEGA_MEM_OWNER") or f"{_hostname()}:prune")


def _hostname():
    import socket
    return socket.gethostname()


def _export(client):
    from . import relevo
    return relevo._export(client)


def _event(cfg, client, que, datos):
    """Append one event to the org's memory, else to the audit."""
    from . import mem
    if client is None:
        audit.record_checked(cfg, que, **datos)     # raises when the line is not in the audit afterwards
        return
    if client.m["local"]:
        rc, _ = client._call(lambda: client._local_rc(lambda c: mem.add_event(c, que, datos, quien=client.owner)))
    else:
        rc, _ = client._call(lambda: client._remote("event", que, "--org", client.org,
                                                    "--datos", json.dumps(datos, ensure_ascii=False)))
    if rc != mem.EXIT_OK:
        raise mem.MemError(f"event {que}: rc={rc}")


def _set_last_pass(client, ts):
    """The time of the last daemon pass: `meta` of a local memory, and always a `prune.pasada` event."""
    from . import mem
    if client.m["local"]:
        def op(c):
            c.execute("INSERT INTO meta (clave, valor) VALUES (?,?) "
                      "ON CONFLICT(clave) DO UPDATE SET valor = excluded.valor", (META_KEY, str(ts)))
        client._local(lambda conn: mem.write(conn, op))


def last_pass(client, exp=None):
    """When the daemon last ran prune (0 when never)."""
    best = 0.0
    if client.m["local"]:
        row = client._local(lambda c: c.execute("SELECT valor FROM meta WHERE clave = ?", (META_KEY,)).fetchone())
        try:
            best = float(row[0]) if row else 0.0
        except (TypeError, ValueError):
            best = 0.0
    if not best:
        try:
            exp = exp or _export(client)
        except Exception:
            exp = {}
        for e in exp.get("eventos") or []:
            if e.get("que") == EV_PASS:
                best = max(best, float(e.get("ts") or 0))
    return best


# ── collecting the branches delega launched ──────────────────────────────────────────────────
def _entry(entries, name, rama):
    return entries.setdefault((name, rama), {
        "repo": name, "rama": rama, "url": None, "into": None, "estados": set(), "actualizado": 0.0,
        "hecha_ts": 0.0, "end_ts": 0.0, "running": False, "checkouts": [], "project": None,
        "fetched": None, "jobs": [], "profiles": set()})


def collect(cfg, client=None, exp=None):
    """({(repo, branch): entry}, {(repo, destination of an activo flow)}, export)."""
    entries, protected = {}, set()
    if client is not None:
        from . import queue
        exp = exp or _export(client)
        flows = {f["id"]: f for f in exp.get("flujos") or []}
        hecha = {}
        for e in exp.get("eventos") or []:
            d = e.get("datos") or {}
            if e.get("que") == "task.set" and d.get("estado") == "hecha" and d.get("tarea"):
                hecha[d["tarea"]] = max(hecha.get(d["tarea"], 0.0), float(e.get("ts") or 0))
        for f in flows.values():
            if f.get("estado") == "activo" and f.get("rama_destino"):
                protected.add((_basename(f["repo"]), f["rama_destino"]))
        for tk in exp.get("tareas") or []:
            fl = flows.get(tk.get("flujo"))
            if not tk.get("rama") or not fl:
                continue
            en = _entry(entries, _basename(fl["repo"]), tk["rama"])
            en["url"] = en["url"] or fl["repo"]
            en["into"] = en["into"] or fl.get("rama_destino")
            en["estados"].add(tk["estado"])
            en["actualizado"] = max(en["actualizado"], float(tk.get("actualizado") or 0))
            if tk["estado"] == "hecha":
                en["hecha_ts"] = max(en["hecha_ts"], hecha.get(tk["id"]) or float(tk.get("actualizado") or 0))
            if tk.get("job_id"):
                en["jobs"].append(tk["job_id"])
            co = queue._checkout(client.m, fl["repo"])
            if co:
                en["checkouts"].append(co)
            from . import relevo
            paths = relevo.node_paths(cfg, fl["repo"])
            if paths and os.path.isdir(paths[1]):
                en["checkouts"].append(paths[1])
    org = client.org if client is not None else None
    for job_dir in jobs.job_dirs(cfg):
        meta = util.read_meta(job_dir)
        rama = meta.get("BRANCH")
        if not rama or not jobs.in_org(cfg, meta, org):
            continue
        # the same key as the tasks: the repo of the checkout's `origin`, not the local folder's name
        url = _origin_raw(os.path.expanduser(meta["REPO_DIR"])) if meta.get("REPO_DIR") else None
        name = _basename(url) if url else (meta.get("REPO") or (_basename(meta["REPO_DIR"]) if meta.get("REPO_DIR") else ""))
        if not name:
            continue
        en = _entry(entries, name, rama)
        en["jobs"].append(jobs.job_id(job_dir))
        en["project"] = en["project"] or meta.get("PROJECT") or None
        if meta.get("PROFILE"):
            en["profiles"].add(meta["PROFILE"])
        base = (meta.get("BASE") or "").strip()
        if base and not _SHA.fullmatch(base):        # BASE may be the sha the job started from: not a branch
            en["into"] = en["into"] or base
        if meta.get("REPO_DIR"):
            en["checkouts"].append(meta["REPO_DIR"])
        if meta.get("FETCHED"):
            en["fetched"] = meta["FETCHED"].strip()
        end = clean._end_age(meta)
        if end is None:
            en["running"] = True
        else:
            en["end_ts"] = max(en["end_ts"], time.time() - end)
    for en in entries.values():
        seen, out = set(), []
        for co in en["checkouts"]:
            co = os.path.realpath(os.path.expanduser(co))
            if co not in seen and os.path.isdir(co):
                seen.add(co)
                out.append(co)
        en["checkouts"] = out
        if not en["project"] and out:
            en["project"] = cfg.project_for(out[0])
    return entries, protected, exp


def _prefixes(cfg, en):
    pr = (cfg.projects.get(en["project"] or "") or {}).get("branch_prefixes")
    if pr:
        return tuple(pr)
    extra = tuple(p.get("branch_prefix") for p in cfg.profiles.values() if p.get("branch_prefix"))
    return DEFAULT_PREFIXES + extra


# ── the sites of a branch ────────────────────────────────────────────────────────────────────
def _tip_local(path, rama):
    r = _git(path, "rev-parse", "-q", "--verify", f"refs/heads/{rama}^{{commit}}")
    return r.stdout.strip() if r.returncode == 0 else None


def _origin_raw(path):
    """origin's URL as configured (no insteadOf rewriting), or None."""
    if not os.path.isdir(path):
        return None
    r = _git(path, "config", "--get", "remote.origin.url")
    return r.stdout.strip() if r.returncode == 0 and r.stdout.strip() else None


def _gh_repo(url):
    """`[HOST/]OWNER/REPO` for gh -R from a git URL, or None."""
    m = re.match(r"^(?:[a-z+]+://)?(?:[^@/]+@)?([^:/]+)[:/](?:\d+/)?(.+?)(?:\.git)?/?$", url or "")
    if not m or m.group(2).count("/") < 1:
        return None
    host, path = m.group(1), "/".join(m.group(2).split("/")[-2:])
    return path if host == "github.com" else f"{host}/{path}"


def _origin_url(path):
    r = _git(path, "remote", "get-url", "origin")
    return r.stdout.strip() if r.returncode == 0 else None


def sites(cfg, en, warn):
    """[{kind, label, path, node, tip}] where the branch exists now."""
    out, github = [], None
    from . import relevo
    paths = relevo.node_paths(cfg, en["url"]) if en["url"] else None
    clone = paths[1] if paths else None
    for co in en["checkouts"]:
        kind = "clone" if clone and os.path.realpath(clone) == co else "local"
        tip = _tip_local(co, en["rama"])
        if tip:
            out.append({"kind": kind, "label": f"{kind}:{co}", "path": co, "node": None, "tip": tip})
        if github is None and _origin_url(co):
            r = _git(co, "ls-remote", "--heads", "origin", f"refs/heads/{en['rama']}", timeout=60, net=True)
            if r.returncode == 0:
                line = r.stdout.strip().split()
                github = {"kind": "github", "label": "github", "path": co, "node": None,
                          "tip": line[0] if line else None}
            else:
                warn(t("prune.github_unreachable", rama=en["rama"], err=_err(r)))
                github = False
    if github:
        if github["tip"]:
            out.insert(0, github)
    for node in _host_nodes(cfg):
        if node["name"] == _self_node(cfg) and paths:
            bare = paths[0]
            tip = _tip_local(bare, en["rama"]) if os.path.isdir(bare) else None
            if tip:
                out.append({"kind": "bare", "label": f"bare:{node['name']}", "path": bare, "node": None, "tip": tip})
            continue
        bare = remote.bare_rel(node, en["repo"])
        r = _on(cfg, node, f"git -C {shlex.quote(bare)} rev-parse -q --verify "
                           f"{shlex.quote('refs/heads/' + en['rama'] + '^{commit}')} 2>/dev/null; true", timeout=60)
        if r.returncode != 0:
            warn(t("prune.node_unreachable", node=node["name"], err=_err(r)))
            continue
        tip = r.stdout.strip().splitlines()[-1] if r.stdout.strip() else None
        if tip:
            out.append({"kind": "bare", "label": f"bare:{node['name']}", "path": bare, "node": node, "tip": tip})
    return out


def _default_branches(cfg, en):
    out = set(ALWAYS_KEPT)
    for co in en["checkouts"]:
        for args in (("symbolic-ref", "-q", "--short", "refs/remotes/origin/HEAD"), ("symbolic-ref", "-q", "--short", "HEAD")):
            r = _git(co, *args)
            if r.returncode == 0 and r.stdout.strip():
                out.add(r.stdout.strip().split("/", 1)[-1] if args[-1].startswith("refs/remotes") else r.stdout.strip())
    return out


def _merged_since(cfg, en, sha):
    """(merged, time): merged is False when the sha is not in its `into` (as far as the checkouts tell,
    and always when the destination branch cannot be known); time is the merge commit's, or None for a
    fast-forward (or the tip itself), where git keeps no date of the merge."""
    for co in en["checkouts"]:
        into = en["into"]
        if not into:
            r = _git(co, "symbolic-ref", "-q", "--short", "refs/remotes/origin/HEAD")
            into = r.stdout.strip().split("/", 1)[-1] if r.returncode == 0 and r.stdout.strip() else None
        if not into:
            continue
        for ref in (f"refs/remotes/origin/{into}", f"refs/heads/{into}"):
            if _git(co, "rev-parse", "-q", "--verify", ref).returncode != 0:
                continue
            if _git(co, "merge-base", "--is-ancestor", sha, ref).returncode != 0:
                continue
            r = _git(co, "log", "--format=%ct %P", "--ancestry-path", "--topo-order", "--reverse", f"{sha}..{ref}")
            first = r.stdout.splitlines()[:1]
            bits = first[0].split() if first else []
            if len(bits) > 2 and not bits[1].startswith(sha):     # a merge commit: sha came in by a parent > 1
                return True, float(bits[0])
            return True, None
    return False, None


def _commit_ts(en, sha):
    for co in en["checkouts"]:
        r = _git(co, "log", "-1", "--format=%ct", sha)
        if r.returncode == 0 and r.stdout.strip():
            return float(r.stdout.strip())
    return 0.0


def _anchor_path(en, found, sha):
    """A local checkout that has the commit `sha` (or None)."""
    paths = [s["path"] for s in found if not s["node"]] + list(en.get("checkouts", ()))
    return next((p for p in paths if os.path.isdir(p)
                 and _git(p, "cat-file", "-e", f"{sha}^{{commit}}").returncode == 0), None)


def _open_pr(en, site):
    """True/False, or None when gh is missing or fails (or the repo cannot be named: gh is always told
    which repo with -R, never left to guess it from the folder)."""
    repo = _gh_repo(en.get("url") or _origin_raw(site["path"]))
    if not repo:
        return None
    r = _local(["gh", "pr", "list", "-R", repo, "--head", en["rama"], "--state", "open", "--json", "number"],
               cwd=site["path"], timeout=60)
    if r.returncode != 0:
        return None
    try:
        return bool(json.loads(r.stdout))              # empty output is not "no PR": gh did not answer
    except ValueError:
        return None


# ── the decision ─────────────────────────────────────────────────────────────────────────────
def decide(cfg, en, protected, state, now, ttl_override, warn, busy_by_rama=None):
    """{repo, rama, sha, accion: borrar|queda, motivo, fusionada, sites}. Updates `state` (last tip seen,
    first time a fast-forward merge was seen). `busy_by_rama`: task states by branch name over every
    entry, so a task protects its branch whatever the repo key of the entry."""
    d = {"repo": en["repo"], "rama": en["rama"], "sha": None, "accion": "queda", "motivo": "",
         "fusionada": False, "sites": [], "vence": None}
    rama = en["rama"]
    if not rama.startswith(_prefixes(cfg, en)):
        return None                                   # not a branch delega names: never touched
    if rama in _default_branches(cfg, en) or (en["repo"], rama) in protected:
        d["motivo"] = t("prune.why.protected")
        return d
    busy = sorted((en["estados"] | set((busy_by_rama or {}).get(rama, ()))) & set(PROTECTED_STATES))
    if busy:
        d["motivo"] = t("prune.why.task", estado=", ".join(busy))
        return d
    if en["running"]:
        d["motivo"] = t("prune.why.running")
        return d
    found = sites(cfg, en, warn)
    if not found:
        return None                                   # nothing left anywhere
    sha = found[0]["tip"]
    d["sha"], d["sites"] = sha, found
    key = f"{en['repo']}:{rama}"
    seen = state.get(key) or {}
    if not any(s["node"] for s in found) and not _anchor_path(en, found, sha):   # tip only on a remote: unknown here
        state[key] = {"sha": sha, "cambio": seen.get("cambio", now)}
        d["motivo"] = t("prune.why.unknown_sha")
        return d
    last = seen.get("sha") or en["fetched"]
    if last and not (sha.startswith(last) or last.startswith(sha)):
        state[key] = {"sha": sha, "cambio": now}
        d["motivo"] = t("prune.why.moved")
        return d
    # first sight (no state, never fetched): the clock starts now, not at the epoch
    state[key] = {"sha": sha, "cambio": seen.get("cambio", 0.0 if en["fetched"] else now)}
    if seen.get("fusion"):
        state[key]["fusion"] = seen["fusion"]
    changed = float(state[key]["cambio"])
    ttl = ttl_seconds(cfg, en["project"], ttl_override)
    merged_at = en["hecha_ts"] if "hecha" in en["estados"] else None
    if merged_at is None:
        merged, merged_at = _merged_since(cfg, en, sha)
        if merged and merged_at is None:              # fast-forward: the first time delega saw it merged
            merged_at = float(seen.get("fusion") or now)
            state[key]["fusion"] = merged_at
    if merged_at is not None:
        d["fusionada"] = True
        since = max(merged_at, changed)
    elif "bloqueada" in en["estados"] or en["end_ts"]:
        since = max(_commit_ts(en, sha), en["actualizado"], en["end_ts"], changed)
    else:
        d["motivo"] = t("prune.why.not_eligible")
        return d
    d["vence"] = since + ttl
    if now < since + ttl:
        d["motivo"] = t("prune.why.young", left=_days(since + ttl - now))
        return d
    d["accion"] = "borrar"
    d["motivo"] = t("prune.why.merged" if d["fusionada"] else "prune.why.unmerged", age=_days(now - since))
    return d


# ── deleting ─────────────────────────────────────────────────────────────────────────────────
def _run_site(cfg, site, argv):
    if site["node"]:
        return _on(cfg, site["node"], argv)
    return _local(argv)


def _worktrees(cfg, site, rama):
    r = _run_site(cfg, site, ["git", "-C", site["path"], "worktree", "list", "--porcelain"])
    if r.returncode != 0:
        return None
    out, cur = [], None
    for line in r.stdout.splitlines():
        if line.startswith("worktree "):
            cur = line[9:]
        elif line == f"branch refs/heads/{rama}" and cur:
            out.append(cur)
    return out


def _anchor(cfg, site, rama, sha):
    """Keep the commit reachable from refs/delega/pruned/<rama> in the site's own repository, so that no
    gc (nor the purge of a job's out.bundle) leaves `--restore` without a copy. True when anchored."""
    r = _run_site(cfg, site, ["git", "-C", site["path"], "update-ref", f"refs/delega/pruned/{rama}", sha])
    return r.returncode == 0


def _delete_site(cfg, site, rama, sha, warn, anchored=False):
    """True when the branch is gone from the site. GitHub goes last and only once some site keeps the commit."""
    if site["kind"] == "github":
        if not anchored and not _anchor(cfg, site, rama, sha):
            warn(t("prune.site_failed", rama=rama, where=site["label"], err="refs/delega/pruned"))
            return False
        r = _local(["git", "-C", site["path"], "push", "-q", f"--force-with-lease=refs/heads/{rama}:{sha}",
                    "origin", "--delete", rama], timeout=120, env=remote._git_env())
        if r.returncode != 0:
            warn(t("prune.github_failed", rama=rama, err=_err(r)))
            return False
        return True
    if site["tip"] != sha:
        warn(t("prune.site_differs", rama=rama, where=site["label"]))
        return False
    if not _anchor(cfg, site, rama, sha):
        warn(t("prune.site_failed", rama=rama, where=site["label"], err="refs/delega/pruned"))
        return False
    wts = _worktrees(cfg, site, rama)
    if wts is None:                                   # cannot tell whether a worktree holds the branch
        warn(t("prune.site_failed", rama=rama, where=site["label"], err="git worktree list"))
        return False
    for wt in wts:
        st = _run_site(cfg, site, ["git", "-C", wt, "status", "--porcelain"])
        if st.returncode != 0 or st.stdout.strip():
            warn(t("prune.worktree_dirty", rama=rama, path=wt))
            return False
        st = _run_site(cfg, site, ["git", "-C", wt, "status", "--ignored", "--porcelain"])
        if st.returncode != 0 or st.stdout.strip():     # `worktree remove` would delete the ignored files
            warn(t("prune.worktree_ignored", rama=rama, path=wt))
            return False
        r = _run_site(cfg, site, ["git", "-C", site["path"], "worktree", "remove", wt])
        if r.returncode != 0:
            warn(t("prune.worktree_dirty", rama=rama, path=wt))
            return False
    r = _run_site(cfg, site, ["git", "-C", site["path"], "update-ref", "-d", f"refs/heads/{rama}", sha])
    if r.returncode != 0:
        warn(t("prune.site_failed", rama=rama, where=site["label"], err=_err(r)))
        return False
    return True


def pr_gate(d, warn):
    """An open PR keeps the branch; without a working `gh` it is not deleted on GitHub (and a warning)."""
    gh = [s for s in d["sites"] if s["kind"] == "github"]
    if not gh:
        return
    pr = _open_pr(d, gh[0])
    if pr:
        d["accion"], d["motivo"] = "queda", t("prune.why.pr")
    elif pr is None:
        warn(t("prune.gh_unavailable", rama=d["rama"]))
        d["sites"] = [s for s in d["sites"] if s["kind"] != "github"]


def delete_branch(cfg, client, d, warn):
    """Record the event and delete the branch everywhere it is. Returns the labels where it went.
    Nothing is deleted unless the `prune.rama` record (with the sha) was written; afterwards a
    `prune.borrada` record says where it actually went (`borrada_en`, what --restore uses)."""
    en_sites = list(d["sites"])
    if not en_sites:
        return []
    datos = {"repo": d["repo"], "rama": d["rama"], "sha": d["sha"], "fusionada": d["fusionada"],
             "donde": [s["label"] for s in en_sites]}
    try:
        _event(cfg, client, EV_BRANCH, datos)
    except Exception as e:                            # noqa: BLE001 — no record, no deletion
        warn(t("prune.record_failed", rama=d["rama"], err=e))
        return []
    done = []
    for s in sorted(en_sites, key=lambda s: s["kind"] == "github"):
        if _delete_site(cfg, s, d["rama"], d["sha"], warn, anchored=bool(done)):
            done.append(s["label"])
    if done:
        gh = next((s["path"] for s in en_sites if s["kind"] == "github"), None)
        try:
            _event(cfg, client, EV_DELETED, {"repo": d["repo"], "rama": d["rama"], "sha": d["sha"],
                                             "borrada_en": done, "origen": gh})
        except Exception as e:                        # noqa: BLE001 — the prune.rama record still has the sha
            warn(t("prune.record_failed", rama=d["rama"], err=e))
    return done


# ── docker ───────────────────────────────────────────────────────────────────────────────────
def _ended_jobs_on(cfg, node_name, org=None):
    """[(channel, END ts, project)] of this node's jobs (None END: still running)."""
    out = []
    for job_dir in jobs.job_dirs(cfg):
        meta = util.read_meta(job_dir)
        if meta.get("NODE") != node_name or not meta.get("CHANNEL") or not jobs.in_org(cfg, meta, org):
            continue
        age = clean._end_age(meta)
        out.append((meta["CHANNEL"].strip("/"), None if age is None else time.time() - age,
                    meta.get("PROJECT") or None))
    return out


def compose(cfg, yes, ttl_override=None, warn=None, only_stop=False, now=None, org=None):
    """Actions on the compose projects of ended jobs: [{node, proyecto, accion, ids, hecho}];
    accion: down|stop (the whole project, `-p`), rm|stop_ids (only those containers, by id)."""
    warn = warn or (lambda m: None)
    actions, now = [], now or time.time()
    for node in _host_nodes(cfg):
        known = _ended_jobs_on(cfg, node["name"], org)
        if not known:
            continue
        r = _on(cfg, node, f'echo "$HOME"; docker ps -a --filter label=com.docker.compose.project '
                           f"--format {shlex.quote(_PS_FORMAT)}", timeout=60)
        if r.returncode != 0:
            warn(t("prune.docker_failed", node=node["name"], err=_err(r)))
            continue
        lines = r.stdout.splitlines()
        home = (lines[0] if lines else "").rstrip("/")
        projects = {}                                  # name -> [(id, wd, live)]
        for line in lines[1:]:
            parts = line.split("\t")
            if len(parts) < 4 or not parts[1]:
                continue
            projects.setdefault(parts[1], []).append((parts[0], parts[2], parts[3] in ("running", "restarting")))
        for name, cs in sorted(projects.items()):
            # a compose project name is not a job's (`wt` in every worktree, a fixed `name:`): it is
            # grouped by (name, working dir) and `-p <name>` is used only when every container of the
            # project is in an ended job of delega; otherwise only that job's containers, by id.
            groups = {}
            for cid, wd, live in cs:
                g = groups.setdefault(wd, {"ids": [], "live": False, "job": _job_of(home, wd, known)})
                g["ids"].append(cid)
                g["live"] = g["live"] or live
            ours = {wd: g for wd, g in groups.items() if g["job"] is not None and g["job"][0] is not None}
            if not ours:
                continue                                   # not delega's, or every job is still running
            for g in ours.values():
                end, proj = g["job"]
                g["expired"] = now - end >= ttl_seconds(cfg, proj, ttl_override)
            whole = len(ours) == len(groups)
            gone = [g for g in ours.values() if g["expired"] and not only_stop]
            kept = [g for g in ours.values() if not (g["expired"] and not only_stop)]
            live = [i for g in kept if g["live"] for i in g["ids"]]
            q = shlex.quote(name)
            if whole and not kept:
                plan = [("down", [i for g in gone for i in g["ids"]],
                         f"docker compose -p {q} down --remove-orphans")]
            elif whole and not gone:
                if not live:
                    continue
                ids = [i for g in kept for i in g["ids"]]
                plan = [("stop", ids, f"docker update --restart=no {_q(ids)} >/dev/null && "
                                      f"docker compose -p {q} stop")]
            else:                                          # shared or partly expired: by id only
                plan = [("rm", g["ids"], None) for g in gone]
                if live:
                    plan.append(("stop_ids", live, f"docker update --restart=no {_q(live)} >/dev/null && "
                                                   f"docker stop {_q(live)} >/dev/null"))
            for act, ids, cmd in plan:
                item = {"node": node["name"], "proyecto": name, "accion": act, "ids": ids, "hecho": False}
                if yes:
                    rr = (_rm_by_id(cfg, node, name, ids) if act == "rm"
                          else _down(cfg, node, name, ids, cmd) if act == "down"
                          else _on(cfg, node, cmd, timeout=300))
                    item["hecho"] = rr.returncode == 0
                    if rr.returncode != 0:
                        warn(t("prune.docker_failed", node=node["name"], err=_err(rr)))
                actions.append(item)
    return actions


def _q(ids):
    return " ".join(shlex.quote(i) for i in ids)


def _job_of(home, wd, known):
    """(END ts or None, project) of the job whose channel holds `wd`, or None when it is not delega's."""
    for chan, end, proj in known:
        root = f"{home}/{chan}"
        if wd == root or wd.startswith(root + "/"):
            return end, proj
    return None


def _project_volumes(cfg, node, name, ids):
    """(volumes mounted by these containers that carry the project's label, None) or (None, failed run).
    Only those are ever removed: never `down -v`, which would take every volume of the project."""
    fmt = '{{range .Mounts}}{{if eq .Type "volume"}}{{.Name}} {{end}}{{end}}'
    r = _on(cfg, node, f"docker inspect --format {shlex.quote(fmt)} {_q(ids)}", timeout=60)
    if r.returncode != 0:
        return None, r
    vols = set(r.stdout.split())
    if vols:
        r = _on(cfg, node, "docker volume ls -q --filter "
                           + shlex.quote(f"label=com.docker.compose.project={name}"), timeout=60)
        if r.returncode != 0:
            return None, r
        vols &= set(r.stdout.split())
    return vols, None


def _drop_volumes(cfg, node, vols):
    if vols:                                      # a volume still in use is refused: that is the guard
        _on(cfg, node, f"docker volume rm {_q(sorted(vols))} >/dev/null 2>&1; true", timeout=300)


def _rm_by_id(cfg, node, name, ids):
    """`docker rm -f` of these containers and `docker volume rm` of their own volumes."""
    vols, failed = _project_volumes(cfg, node, name, ids)
    if failed:
        return failed
    r = _on(cfg, node, f"docker rm -f {_q(ids)} >/dev/null", timeout=300)
    if r.returncode == 0:
        _drop_volumes(cfg, node, vols)
    return r


def _down(cfg, node, name, ids, cmd):
    """`docker compose down` of the whole project, then only the volumes its containers mounted."""
    vols, failed = _project_volumes(cfg, node, name, ids)
    if failed:
        return failed
    r = _on(cfg, node, cmd, timeout=300)
    if r.returncode == 0:
        _drop_volumes(cfg, node, vols)
    return r


# ── the pass ─────────────────────────────────────────────────────────────────────────────────
def run(cfg, client=None, ttl=None, yes=False, out=None, err=None, as_json=False, now=None):
    """One prune pass. Returns the report dict."""
    out, err = out or sys.stdout, err or sys.stderr
    warnings = []

    def warn(msg):
        warnings.append(msg)
        if not as_json:
            print(msg, file=err)

    now = now or time.time()
    state = _load_state(cfg)
    entries, protected, exp = collect(cfg, client)
    ramas, busy_by_rama = [], {}
    for en in entries.values():
        busy_by_rama.setdefault(en["rama"], set()).update(en["estados"] & set(PROTECTED_STATES))
    for key in sorted(entries):
        d = decide(cfg, entries[key], protected, state, now, ttl, warn, busy_by_rama)
        if d is None:
            continue
        if d["accion"] == "borrar":
            pr_gate(d, warn)
        if d["accion"] == "borrar" and yes:
            d["borrada_en"] = delete_branch(cfg, client, d, warn)
        ramas.append(d)
    _save_state(cfg, state)

    buf = io.StringIO()
    org = client.org if client is not None else None
    carpetas = clean.clean(cfg, older_than_s=ttl_seconds(cfg, None, ttl), yes=yes, out=buf, err=buf, org=org)
    dock = compose(cfg, yes, ttl, warn, now=now, org=org)
    report = {"ramas": [{k: v for k, v in d.items() if k != "sites"}
                        | {"donde": d["borrada_en"] if "borrada_en" in d else [s["label"] for s in d["sites"]]}
                        for d in ramas],
              "carpetas": carpetas, "docker": dock, "avisos": warnings, "yes": yes}
    if as_json:
        print(json.dumps(report, ensure_ascii=False), file=out)
        return report
    if not ramas:
        print(t("prune.none"), file=out)
    for d in report["ramas"]:
        where = ", ".join(d["donde"]) or "-"
        if d["accion"] == "borrar":
            key = "prune.deleted" if yes else "prune.would_delete"
            where = ", ".join(d.get("borrada_en") or []) or "-" if yes else where
        else:
            key = "prune.kept"
        print(t(key, repo=d["repo"], rama=d["rama"], sha=(d["sha"] or "")[:12], where=where, why=d["motivo"]),
              file=out)
    text = buf.getvalue().strip()
    if text:
        print(text, file=out)
    for item in dock:
        print(t("prune.docker_" + item["accion"] + ("" if yes else "_would"), node=item["node"],
                project=item["proyecto"], ids=" ".join(item["ids"])), file=out)
    if not yes:
        print(t("prune.hint"), file=out)
    return report


# ── restore ──────────────────────────────────────────────────────────────────────────────────
def _ts(v):
    """A record's ts as epoch seconds (memory events: float; audit lines: local ISO time)."""
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return time.mktime(time.strptime(str(v), "%Y-%m-%dT%H:%M:%S"))
    except (TypeError, ValueError):
        return 0.0


def _recorded(cfg, client, rama, repo=None):
    """The latest `prune.rama` record of the branch (by ts, memory and audit together), with `donde`
    replaced by the `borrada_en` of its `prune.borrada` when there is one (where it really went)."""
    records = []
    if client is not None:
        for e in _export(client).get("eventos") or []:
            if e.get("que") in (EV_BRANCH, EV_DELETED):
                records.append((_ts(e.get("ts")), e.get("que"), e.get("datos") or {}))
    for r in audit.read(cfg):
        if r.get("event") in (EV_BRANCH, EV_DELETED):
            records.append((_ts(r.get("ts")), r.get("event"), r))
    records.sort(key=lambda x: x[0])
    mine = [(ts, que, d) for ts, que, d in records
            if d.get("rama") == rama and (not repo or d.get("repo") == repo)]
    best = next((i for i in range(len(mine) - 1, -1, -1) if mine[i][1] == EV_BRANCH), None)
    if best is None:
        return None
    rec = dict(mine[best][2])
    gone = [d for _, que, d in mine[best:] if que == EV_DELETED and d.get("sha") == rec.get("sha")]
    if gone:
        rec["donde"] = gone[-1].get("borrada_en") or []
        rec["origen"] = gone[-1].get("origen")
    return rec


def restore(cfg, client, rama, repo=None, out=None, err=None):
    out, err = out or sys.stdout, err or sys.stderr
    rec = _recorded(cfg, client, rama, repo)
    if not rec or not rec.get("sha"):
        print(t("prune.restore_unknown", rama=rama), file=err)
        return 1
    sha, name, done = rec["sha"], rec.get("repo") or "", []
    nodes = {n["name"]: n for n in _host_nodes(cfg)}
    wheres = rec.get("donde") or []
    for where in [w for w in wheres if w != "github"] + [w for w in wheres if w == "github"]:
        kind, _, rest = where.partition(":")
        if kind == "github":                          # pushed from a checkout that has the commit again
            srcs = [w.partition(":")[2] for w in done if w.partition(":")[0] in ("clone", "local")]
            srcs += [p for p in (rec.get("origen"),) if p]
            src = next((p for p in srcs if os.path.isdir(p) and
                        _git(p, "cat-file", "-e", sha + "^{commit}").returncode == 0), None)
            if not src:
                print(t("prune.restore_failed", rama=rama, where=where, err="no checkout"), file=err)
                continue
            r = _local(["git", "-C", src, "push", "-q", f"--force-with-lease=refs/heads/{rama}:", "origin",
                        f"{sha}:refs/heads/{rama}"], timeout=120, env=remote._git_env())
        elif kind == "bare" and rest in nodes:
            node = nodes[rest]
            if rest == _self_node(cfg):
                bare = os.path.join(os.path.expanduser("~"), node["workdir"], name + ".git")
                r = _git(bare, "update-ref", f"refs/heads/{rama}", sha, "")
            else:
                bare = shlex.quote(remote.bare_rel(node, name))
                r = _on(cfg, node, f"git -C {bare} cat-file -e {shlex.quote(sha + '^{commit}')} && "
                                   f"git -C {bare} update-ref {shlex.quote('refs/heads/' + rama)} {shlex.quote(sha)} ''")
        elif kind in ("clone", "local") and os.path.isdir(rest):
            r = _git(rest, "update-ref", f"refs/heads/{rama}", sha, "")
        else:
            continue
        if r.returncode == 0:
            done.append(where)
        else:
            print(t("prune.restore_failed", rama=rama, where=where, err=_err(r)), file=err)
    if not done:
        print(t("prune.restore_failed", rama=rama, where="-", err="gc?"), file=err)
        return 1
    print(t("prune.restored", rama=rama, sha=sha[:12], where=", ".join(done)), file=out)
    return 0


# ── the daemon ───────────────────────────────────────────────────────────────────────────────
_last_compose = {}


def lease_held(client, ttl):
    """Renew the lease right before the pass: True only when this owner holds it in the current
    epoch (`ocupada` or `epoca_vieja`, rc 9, or any failure: no pass). Never raises."""
    from . import mem
    try:
        if client.m["local"]:
            rc, res = client._call(lambda: client._local_rc(
                lambda c: mem.claim_lease(c, client.role, ttl, owner=client.owner, org=client.org)))
        else:
            rc, res = client._call(lambda: client._remote("claim", client.role, "--ttl", str(ttl)))
    except Exception:                                 # noqa: BLE001
        return False
    return rc == mem.EXIT_OK and (res or {}).get("estado") in ("tomada", "renovada")


def daemon_pass(cfg, client, now=None):
    """Called by `tick --daemon` once it holds the lease. Stops the compose projects of ended jobs
    (every few minutes) and runs `prune --yes` at most once every 24 h. Never raises."""
    now = now or time.time()
    try:
        if now - _last_compose.get(client.org, 0) >= COMPOSE_EVERY_S:
            _last_compose[client.org] = now
            compose(cfg, True, only_stop=True, warn=lambda m: print(m, file=sys.stderr), now=now, org=client.org)
    except Exception as e:                            # noqa: BLE001 — prune never stops the tick
        print(t("prune.daemon_error", err=e), file=sys.stderr)
    try:
        last = last_pass(client)
        if not last:                                  # first sight of this memory: the clock starts now,
            _set_last_pass(client, now)               # the first pass runs 24 h later (time to look first)
            _event(cfg, client, EV_PASS, {"ts": now, "primera": True})
            return False
        if now - last < DAEMON_EVERY_S:
            return False
        _set_last_pass(client, now)
        _event(cfg, client, EV_PASS, {"ts": now})
    except Exception as e:                            # noqa: BLE001
        print(t("prune.daemon_error", err=e), file=sys.stderr)
        return False
    try:
        rep = run(cfg, client, yes=True, out=io.StringIO(), err=sys.stderr, as_json=False, now=now)
        print(t("prune.daemon_done", n=sum(1 for d in rep["ramas"] if d.get("borrada_en"))))
    except Exception as e:                            # noqa: BLE001
        print(t("prune.daemon_error", err=e), file=sys.stderr)
        try:
            _event(cfg, client, EV_ERROR, {"error": str(e)[-300:]})
        except Exception:                             # noqa: BLE001
            pass
    return True


# ── CLI ──────────────────────────────────────────────────────────────────────────────────────
def main(argv):
    ap = argparse.ArgumentParser(prog="delega prune", description=t("prune.usage"))
    ap.add_argument("--org")
    ap.add_argument("--ttl", type=clean.duration, default=None, help="7d")
    ap.add_argument("--yes", action="store_true")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--restore", metavar="BRANCH")
    ap.add_argument("--repo")
    a = ap.parse_args(argv)
    try:
        cfg = _config.load()
        client = _client(cfg, a.org)
        if client is None and cfg.memoria:            # an org cannot be told: never run blind over every org's jobs
            raise _config.ConfigError(t("prune.no_org"))
    except _config.ConfigError as e:
        print(f"delega: {e}", file=sys.stderr)
        return 2
    ttl = None if a.ttl is None else f"{a.ttl}s"
    if a.restore:
        return restore(cfg, client, a.restore, a.repo)
    run(cfg, client, ttl=ttl, yes=a.yes, as_json=a.json)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
