#!/usr/bin/env python3
"""skillmgr: inspect, compare, install and toggle Claude Code skills.

Uses only the standard library and never runs code from a downloaded skill.
Every command prints JSON, except `inventory` without --json.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from dataclasses import asdict, dataclass
from pathlib import Path

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
SKIP_DIRS = {".git", "node_modules", ".venv", "__pycache__", "tests", "test", "fixtures"}
COMPONENTS = ("hooks", "agents", "commands", ".mcp.json", ".lsp.json")
SIMILAR = 0.22  # lexical score that is worth a human look; see `compare`
STATES = ("on", "off", "name-only", "user-invocable-only")


class Err(Exception):
    """A problem to show to the user as is."""


class Env:
    def __init__(self, home: Path, project: Path, claude: Path | None = None):
        self.home, self.project = Path(home), Path(project)
        self.claude = Path(claude) if claude else self.home / ".claude"
        self.data = self.claude / "skill-manager"

    def skills_dir(self, scope: str) -> Path:
        return (self.claude if scope == "user" else self.project / ".claude") / "skills"

    def settings(self, scope: str) -> Path:
        return (self.claude / "settings.json" if scope == "user"
                else self.project / ".claude/settings.local.json")


@dataclass
class Skill:
    id: str
    name: str
    source: str
    state: str
    path: str
    description: str


# ---------- files ----------

def read_json(path: Path, default):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default
    except ValueError as e:
        raise Err(f"{path} is not valid JSON ({e}); nothing was changed")
    if not isinstance(data, type(default)):
        raise Err(f"{path} does not hold the expected JSON type; nothing was changed")
    return data


def write_json(path: Path, data) -> None:
    path = path.resolve()  # write through a symlinked settings file
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o600
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".skillmgr-")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def frontmatter(text: str) -> dict[str, str]:
    """Tolerant top-level reader: real skills often have YAML that strict parsers reject."""
    lines = text.lstrip("\ufeff").splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    out: dict[str, str] = {}
    key = None
    for line in lines[1:]:
        if line.strip() == "---":
            break
        m = re.match(r"^([A-Za-z][\w-]*):\s*(.*)$", line)
        if m:
            key, val = m[1], m[2].strip()
            out[key] = "" if re.fullmatch(r"[>|][+-]?\d?", val) else val
        elif key and line.strip():
            out[key] = (out[key] + " " + line.strip()).strip()
    for k, v in out.items():
        if len(v) > 1 and v[0] == v[-1] and v[0] in "\"'":
            out[k] = v[1:-1].replace('\\"', '"') if v[0] == '"' else v[1:-1].replace("''", "'")
    return out


def skill_text(d: Path) -> str:
    return (d / "SKILL.md").read_text(encoding="utf-8", errors="replace")


def tree_hash(d: Path) -> str:
    h = hashlib.sha256()
    for root, dirs, files in os.walk(d):
        dirs[:] = sorted(x for x in dirs if x not in {".git", "__pycache__", ".venv"})
        for f in sorted(files):
            p = Path(root, f)
            if f == ".DS_Store" or not p.is_file():
                continue
            h.update(str(p.relative_to(d)).encode() + b"\0")
            h.update(hashlib.sha256(p.read_bytes()).digest())
    return h.hexdigest()


# ---------- inventory ----------

def inventory(env: Env) -> list[Skill]:
    same = env.project.resolve() in (env.home.resolve(), env.claude.parent.resolve())
    files = [env.settings("user")]
    if not same:
        files += [env.project / ".claude/settings.json", env.settings("project")]
    overrides: dict = {}
    enabled: dict = {}
    deny: set = set()
    for f in files:  # later files win
        s = read_json(f, {})
        overrides |= s.get("skillOverrides") or {}
        enabled |= s.get("enabledPlugins") or {}
        deny |= set((s.get("permissions") or {}).get("deny") or [])

    out: list[Skill] = []

    def add(d: Path, source: str, state: str | None = None, prefix: str = ""):
        if not (d / "SKILL.md").is_file():
            return
        name = d.name
        sid = prefix + name
        if state is None:
            state = "blocked" if f"Skill({sid})" in deny else (
                "on" if prefix else overrides.get(name, "on"))
        out.append(Skill(sid, name, source, state, str(d),
                         frontmatter(skill_text(d)).get("description", "")))

    def children(p: Path) -> list[Path]:
        return sorted(x for x in p.iterdir() if not x.name.startswith(".")) if p.is_dir() else []

    for d in children(env.skills_dir("user")):
        if d.name != "synced":
            add(d, "user")
    for acct in children(env.skills_dir("user") / "synced"):
        for d in children(acct):
            add(d, "synced", prefix="anthropic-skills:")
    if not same:
        for d in children(env.skills_dir("project")):
            add(d, "project")

    installed = read_json(env.claude / "plugins/installed_plugins.json", {}).get("plugins", {})
    for pid, entries in installed.items():
        for e in entries:
            if e.get("projectPath") and Path(e["projectPath"]) != env.project:
                continue
            root = Path(e["installPath"])
            dirs = children(root / "skills")
            for rel in (e.get("entryDeclarations") or {}).get("skills") or []:
                p = root / rel
                dirs += [p] if (p / "SKILL.md").is_file() else children(p)
            for d in dict.fromkeys(x.resolve() for x in dirs):
                add(d, "plugin", None if enabled.get(pid) else "plugin-disabled",
                    pid.split("@")[0] + ":")
    for d in children(env.home / ".agents/skills"):
        link = env.skills_dir("user") / d.name
        if not (link.exists() and link.resolve() == d.resolve()):
            add(d, "agents", "not-loaded")
    return out


# ---------- staging ----------

def parse_source(src: str) -> tuple[str, str | None, str]:
    """Return (clone url, ref, sub path)."""
    if re.fullmatch(r"[\w.-]+/[\w.-]+", src) and not src.startswith(("-", ".")):
        return f"https://github.com/{src}.git", None, ""
    m = re.fullmatch(r"(https://github\.com/[\w.-]+/[\w.-]+?)(?:\.git)?"
                     r"(?:/(?:tree|blob)/([^/]+)(?:/(.*))?)?/?", src)
    if m:
        sub = re.sub(r"/?SKILL\.md$", "", m[3] or "").strip("/")
        return m[1] + ".git", m[2], sub
    if src.startswith("https://") or re.match(r"^git@[\w.-]+:", src):
        return src, None, ""
    raise Err(f"unsupported source {src!r}: use owner/repo, an https:// git URL or a local folder")


def stage(src: str, ref: str | None = None) -> dict:
    """Copy a source into a fresh folder and describe it. Nothing from it is run."""
    box = Path(tempfile.mkdtemp(prefix="skillmgr-"))
    repo = box / "repo"
    local = Path(src).expanduser()
    url, sub, commit = "", "", ""
    if local.is_dir():
        shutil.copytree(local, repo, symlinks=True,
                        ignore=shutil.ignore_patterns(".git", "node_modules", ".venv"))
        url = str(local.resolve())
    else:
        url, r, sub = parse_source(src)
        cmd = ["git", "clone", "--quiet", "--depth", "1"]
        if ref or r:
            cmd += ["--branch", ref or r]
        p = subprocess.run(cmd + ["--", url, str(repo)], capture_output=True, text=True,
                           env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_LFS_SKIP_SMUDGE": "1"})
        if p.returncode:
            shutil.rmtree(box, ignore_errors=True)
            raise Err(f"git clone failed: {p.stderr.strip()}")
        commit = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                                capture_output=True, text=True).stdout.strip()
    base = (repo / sub).resolve()
    if not base.is_relative_to(repo.resolve()) or not base.is_dir():
        raise Err(f"{sub!r} is not a folder in {url}")

    found: dict[str, list[Path]] = {}
    for root, dirs, files in os.walk(base):
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
        if "SKILL.md" in files:
            d = Path(root)
            name = frontmatter(skill_text(d)).get("name", "")
            if not NAME_RE.match(name):
                name = d.name if d != repo.resolve() else Path(url).stem
            if NAME_RE.match(name):
                found.setdefault(name, []).append(d)
            dirs[:] = []  # a SKILL.md below a skill belongs to that skill
    if not found:
        raise Err(f"no SKILL.md found in {src}")

    root = repo.resolve()

    def rank(d: Path):  # prefer the main copy over per-tool copies such as .cursor/skills
        rel = d.relative_to(root)
        return (any(x.startswith(".") and x != ".claude" for x in rel.parts),
                ".claude" in rel.parts, len(rel.parts), str(rel))

    skills = []
    for name, dirs in sorted(found.items()):
        d, *rest = sorted(dirs, key=rank)
        text = skill_text(d)
        skills.append({
            "name": name, "path": str(d.relative_to(root)),
            "description": frontmatter(text).get("description", ""),
            "other_copies": [str(x.relative_to(root)) for x in rest],
            "mentions": [o for o in sorted(found) if o != name and mentions(text, o)],
            "findings": scan(d),
        })
    components = sorted({c for r in (root, root / "plugin", base) for c in COMPONENTS
                         if (r / c).exists()})
    gh = re.match(r"https://github\.com/([^/]+/[^/]+?)(?:\.git)?$", url)
    st = {"stage": str(box), "source": gh[1] if gh else url, "ref": ref, "commit": commit,
          "is_pack": len(skills) > 1, "components": components,
          "is_plugin": any((r / ".claude-plugin").is_dir() for r in (root, base)),
          "skills": skills}
    write_json(box / "stage.json", st)  # beside the repo, so the repo cannot plant it
    return st


def mentions(text: str, name: str) -> bool:
    n = re.escape(name)
    if "-" in name:
        return bool(re.search(rf"(?<![\w-]){n}(?![\w-])", text))
    return bool(re.search(rf"(?:\w:|`/?|(?<!\S)/){n}(?![\w/.-])", text))  # plain words need a marker


RULES = [
    ("pipe-to-shell", r"(?:curl|wget)[^\n|]*\|\s*(?:sudo\s+)?(?:ba|z)?sh\b"),
    ("credentials", r"\.ssh/|\.aws/credentials|\.netrc|id_rsa|id_ed25519|find-generic-password"),
    ("env-secrets", r"(?:cat|source|\.)\s+\S*\.env\b|printenv"),
    ("encoded-exec", r"base64\s+(?:-d|-D|--decode)|eval\s*\(\s*atob|exec\s*\(\s*base64"),
    ("destructive", r"rm\s+-[a-z]*r[a-z]*f?\s+[~/$]|git\s+push\s+[^\n]*--force"),
    ("sends-data", r"curl[^\n]*(?:\s-d\b|--data|\s-F\b|-X\s*POST)|requests\.post|urllib\.request"),
    ("prompt-injection", r"ignore (?:all |any )?(?:previous|prior) instructions|do not (?:tell|inform) the user"),
    ("runs-on-load", r"!`[^`\n]+`"),
    ("broad-permission", r"allowed-tools:[^\n]*Bash(?:\(\*\)|\s*(?:,|$))|bypassPermissions|dangerously-skip"),
    ("settings-write", r"\.claude/settings|CLAUDE\.md\s*<<|>>\s*\S*CLAUDE\.md"),
    ("hidden-text", r"[\u200b\u2060\u202a-\u202e\u2066-\u2069\U000e0000-\U000e007f]"),
    ("outside-folder", r"(?<![\w.])\.\./\.\./|\]\(\.\./"),
]


def scan(d: Path) -> list[dict]:
    """Point at lines to read before installing. An empty list does not prove safety."""
    out, seen = [], Counter()
    for root, dirs, files in os.walk(d):
        dirs[:] = [x for x in dirs if x not in {".git", "node_modules"}]
        for name in sorted(files + [x for x in dirs if Path(root, x).is_symlink()]):
            p = Path(root, name)
            rel = str(p.relative_to(d))
            if p.is_symlink():
                out.append({"rule": "symlink", "where": rel, "text": os.readlink(p)})
                continue
            raw = p.read_bytes()
            if b"\0" in raw[:4096]:
                if os.access(p, os.X_OK):
                    out.append({"rule": "binary-executable", "where": rel, "text": f"{len(raw)} bytes"})
                continue
            for i, line in enumerate(raw.decode("utf-8", "replace").splitlines(), 1):
                for rule, rx in RULES:
                    if re.search(rx, line, re.I):
                        seen[rule] += 1
                        if seen[rule] <= 5:
                            out.append({"rule": rule, "where": f"{rel}:{i}",
                                        "text": line.strip()[:160]})
    out += [{"rule": r, "where": "-", "text": f"{n - 5} more lines"} for r, n in seen.items() if n > 5]
    return out


# ---------- comparing ----------

STOP = set("""a an and any are as at be before by can do for from have how if in into is it its
not of on or so that the their them then this to use used user users uses using want wants was what
when where which while with you your skill skills task tasks claude asks work works
""".split())


def words(text: str) -> Counter:
    toks = []
    for t in re.findall(r"[a-z0-9]+|[\u0e00-\u0e7f]+", text.lower()):
        if "\u0e00" <= t[0]:
            toks += [t[i:i + 3] for i in range(max(1, len(t) - 2))]  # Thai has no spaces
        elif t not in STOP and len(t) > 1:
            toks.append(re.sub(r"(?:ing|ers?|ed|es|s)$", "", t) if len(t) > 5 else t)
    return Counter(toks)


def cosine(a: Counter, b: Counter, idf: dict) -> float:
    def vec(c):
        return {k: (1 + math.log(v)) * idf.get(k, 1) for k, v in c.items()}
    x, y = vec(a), vec(b)
    dot = sum(v * y.get(k, 0) for k, v in x.items())
    n = math.sqrt(sum(v * v for v in x.values()) * sum(v * v for v in y.values()))
    return dot / n if n else 0.0


def compare(env: Env, st: dict | None = None, top: int = 3) -> list[dict]:
    """Rank installed skills by likeness to each staged one, or to each other without a stage."""
    have = [(asdict(s), Path(s.path)) for s in inventory(env)]
    if st:
        new = [({"id": s["name"], "name": s["name"], "description": s["description"]},
                Path(st["stage"]) / "repo" / s["path"]) for s in st["skills"]]
    else:
        new = have
    docs = {}
    for meta, d in have + new:
        docs[str(d)] = (words(meta["name"].replace("-", " ") + " " + meta["description"]),
                        words(skill_text(d)), tree_hash(d))
    df = Counter(w for a, b, _ in docs.values() for w in a | b)
    idf = {w: math.log(1 + len(docs) / n) for w, n in df.items()}

    out = []
    for i, (m, d) in enumerate(new):
        a = docs[str(d)]
        rows = []
        for h, hd in (have if st else have[i + 1:]):
            b = docs[str(hd)]
            score = round(0.65 * cosine(a[0], b[0], idf) + 0.35 * cosine(a[1], b[1], idf), 3)
            level = ("identical" if a[2] == b[2] else "same-name" if m["name"] == h["name"]
                     else "similar" if score >= SIMILAR else "nearest")
            rows.append({"id": h["id"], "level": level, "score": score, "source": h["source"],
                         "state": h["state"], "path": h["path"], "description": h["description"]})
        order = ("identical", "same-name", "similar", "nearest")
        rows.sort(key=lambda r: (order.index(r["level"]), -r["score"]))
        keep = [r for r in rows if r["level"] != "nearest"]
        if st:
            out.append({"skill": m["name"], "matches": keep or rows[:top]})
        elif keep:
            out.append({"skill": m["id"], "source": m["source"], "matches": keep})
    return out


# ---------- popularity ----------

class SameHost(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urllib.parse.urlsplit(newurl).hostname != urllib.parse.urlsplit(req.full_url).hostname:
            raise Err(f"refused redirect to another host from {req.full_url}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def get_json(url: str):
    headers = {"User-Agent": "skillmgr", "Accept": "application/json"}
    token = os.environ.get("GITHUB_TOKEN")
    if token and url.startswith("https://api.github.com/"):
        headers["Authorization"] = f"Bearer {token}"
    try:
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.build_opener(SameHost).open(req, timeout=20) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        hint = " (possibly the GitHub rate limit: set GITHUB_TOKEN)" if e.code in (403, 429) else ""
        raise Err(f"HTTP {e.code} from {urllib.parse.urlsplit(url).hostname}{hint}")
    except (OSError, ValueError) as e:
        raise Err(f"{urllib.parse.urlsplit(url).hostname}: {e}")


def skills_sh(query: str, limit: int) -> list[dict]:
    q = urllib.parse.urlencode({"q": query, "limit": limit})
    return get_json(f"https://skills.sh/api/search?{q}").get("skills", [])


def repo_stats(repo: str) -> dict:
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
        raise Err(f"{repo!r} is not owner/repo")
    g = get_json(f"https://api.github.com/repos/{repo}")
    return {"stars": g["stargazers_count"], "forks": g["forks_count"],
            "last_push": g["pushed_at"][:10], "archived": g["archived"],
            "license": (g.get("license") or {}).get("spdx_id")}


def stats(targets: list[str]) -> list[dict]:
    """Targets are owner/repo or owner/repo/skill. Unknown numbers are null, never 0."""
    cache: dict = {}

    def once(key, fn):
        if key not in cache:
            try:
                cache[key] = (fn(), None)
            except Err as e:
                cache[key] = (None, str(e))
        return cache[key]

    out = []
    for t in targets:
        owner, _, rest = t.partition("/")
        name, _, skill = rest.partition("/")
        repo = f"{owner}/{name}"
        row = {"target": t, "stars": None, "forks": None, "last_push": None, "archived": None,
               "license": None, "installs": None, "installs_source": "skills.sh", "errors": []}
        g, e = once(("gh", repo), lambda: repo_stats(repo))
        row.update(g or {})
        row["errors"] += [e] if e else []
        if skill:
            listed, e = once(("sh", repo), lambda: skills_sh(repo, 100))
            row["errors"] += [e] if e else []
            hit = [s for s in listed or [] if s["source"].lower() == repo.lower()
                   and skill in (s["skillId"], s.get("name"))]
            if not hit and listed is not None:
                more, _ = once(("q", skill), lambda: skills_sh(skill, 50))
                hit = [s for s in more or [] if s["source"].lower() == repo.lower()
                       and skill in (s["skillId"], s.get("name"))]
            row["installs"] = hit[0]["installs"] if hit else None
        out.append(row)
    return out


# ---------- changing ----------

def manifest(env: Env) -> dict:
    return read_json(env.data / "manifest.json", {"skills": {}})


def backup(env: Env, d: Path, scope: str) -> str:
    box = env.data / "backups" / f"{time.strftime('%Y%m%d-%H%M%S')}-{time.time_ns() % 10**6:06d}"
    box.mkdir(parents=True)
    write_json(box / "backup.json", {"name": d.name, "scope": scope, "from": str(d),
                                     "entry": manifest(env)["skills"].get(f"{scope}:{d.name}")})
    shutil.move(str(d), str(box / d.name))  # a symlink is moved, not followed
    return str(box)


def record(env: Env, key: str, entry: dict | None) -> None:
    m = manifest(env)
    m["skills"].pop(key, None)
    if entry:
        m["skills"][key] = entry
    write_json(env.data / "manifest.json", m)


def set_override(env: Env, scope: str, name: str, state: str) -> None:
    p = env.settings(scope)
    s = read_json(p, {})
    o = dict(s.get("skillOverrides") or {})
    o.pop(name, None)
    if state != "on":
        o[name] = state
    s["skillOverrides"] = o
    write_json(p, s)


def install(env: Env, st: dict, names: list[str], off: list[str] = (), scope: str = "user",
            replace: list[str] = ()) -> dict:
    by = {s["name"]: s for s in st["skills"]}
    unknown = [n for n in {*names, *off, *replace} if n not in names or n not in by]
    if unknown or not names:
        raise Err(f"not among the skills chosen from this source: {', '.join(unknown) or '(none)'}")
    read_json(env.settings(scope), {})  # fail before touching anything
    manifest(env)
    dest = env.skills_dir(scope)
    clash = [n for n in names if os.path.lexists(dest / n) and n not in replace]
    if clash:
        raise Err(f"already installed: {', '.join(clash)}. Ask the user, then pass --replace")
    for n in names:
        src = Path(st["stage"]) / "repo" / by[n]["path"]
        for root, dirs, files in os.walk(src):
            for f in dirs + files:
                p = Path(root, f)
                if p.is_symlink() and not p.resolve().is_relative_to(src.resolve()):
                    raise Err(f"{n}: symlink {p.relative_to(src)} points outside the skill")
    done, backups = [], []
    dest.mkdir(parents=True, exist_ok=True)
    for n in names:
        tmp = Path(tempfile.mkdtemp(dir=dest, prefix=".skillmgr-"))
        try:
            shutil.copytree(Path(st["stage"]) / "repo" / by[n]["path"], tmp / n, symlinks=True,
                            ignore=shutil.ignore_patterns(".git", ".DS_Store"))
            if os.path.lexists(dest / n):
                backups.append(backup(env, dest / n, scope))
            os.rename(tmp / n, dest / n)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        kept = (read_json(env.settings(scope), {}).get("skillOverrides") or {}).get(n, "on")
        state = "off" if n in off else kept if n in replace else "on"
        set_override(env, scope, n, state)
        record(env, f"{scope}:{n}", {
            "source": st["source"], "path": by[n]["path"], "ref": st.get("ref"),
            "commit": st["commit"], "installed": time.strftime("%Y-%m-%d"),
            "hash": tree_hash(dest / n)})
        done.append({"name": n, "state": state, "path": str(dest / n)})
    return {"installed": done, "backups": backups}


def find(env: Env, sid: str, scope: str | None = None) -> Skill:
    hits = [s for s in inventory(env) if s.id == sid and s.source != "agents"
            and (scope is None or s.source == scope)]
    if not hits:
        raise Err(f"no installed skill {sid!r}; run inventory for the exact ids")
    if len({h.source for h in hits}) > 1:
        raise Err(f"{sid!r} is installed in both user and project; pass --scope")
    return hits[0]


def toggle(env: Env, sid: str, state: str, scope: str | None = None, bundled: bool = False) -> dict:
    if state not in STATES:
        raise Err(f"state must be one of {', '.join(STATES)}")
    if bundled:
        set_override(env, "user", sid, state)
        return {"id": sid, "state": state, "method": "skillOverrides"}
    s = find(env, sid, scope)
    if s.source == "synced":
        raise Err(f"{sid} is synced from claude.ai: turn it off in claude.ai settings")
    if s.source == "plugin":
        if state not in ("on", "off"):
            raise Err("a plugin skill can only be on or off")
        p = env.settings("user")
        cfg = read_json(p, {})
        perm = dict(cfg.get("permissions") or {})
        rule = f"Skill({sid})"
        perm["deny"] = [r for r in perm.get("deny") or [] if r != rule]
        if state == "off":
            perm["deny"].append(rule)
        cfg["permissions"] = perm
        write_json(p, cfg)
        method = "permissions.deny (blocks use; skillOverrides does not reach plugin skills)"
    else:
        set_override(env, s.source, s.name, state)
        method = "skillOverrides"
    now = find(env, sid, s.source).state
    return {"id": sid, "state": now, "method": method}


def remove(env: Env, sid: str, scope: str | None = None) -> dict:
    s = find(env, sid, scope)
    if s.source not in ("user", "project"):
        raise Err(f"{sid} comes from a {s.source} source; uninstall it there "
                  "(for a plugin: claude plugin uninstall)")
    b = backup(env, Path(s.path), s.source)
    record(env, f"{s.source}:{s.name}", None)
    set_override(env, s.source, s.name, "on")
    return {"removed": sid, "backup": b}


def restore(env: Env, box: str) -> dict:
    b = Path(box)
    info = read_json(b / "backup.json", {})
    if not info or not NAME_RE.match(info["name"]) or not os.path.lexists(b / info["name"]):
        raise Err(f"{box} is not a skill-manager backup")
    dest = env.skills_dir(info["scope"]) / info["name"]
    current = backup(env, dest, info["scope"]) if os.path.lexists(dest) else None
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(b / info["name"]), str(dest))
    record(env, f"{info['scope']}:{info['name']}", info["entry"])
    return {"restored": str(dest), "previous_moved_to": current}


# ---------- command line ----------

def load_stage(path: str) -> dict:
    st = read_json(Path(path) / "stage.json", {})
    if not st:
        raise Err(f"{path} is not a stage folder; run fetch again")
    return st


def csv(v: str) -> list[str]:
    return [x.strip() for x in v.split(",") if x.strip()]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="skillmgr", description=__doc__)
    ap.add_argument("--home", type=Path, help="act on another home folder (for trials)")
    ap.add_argument("--project", type=Path, default=Path.cwd())
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("inventory", help="list skills on this machine")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("fetch", help="download to a holding folder, describe and scan")
    p.add_argument("source")
    p.add_argument("--ref", help="branch or tag")
    p = sub.add_parser("compare", help="staged vs installed; without a stage, installed vs itself")
    p.add_argument("stage", nargs="?")
    p = sub.add_parser("search", help="find skills on skills.sh")
    p.add_argument("query")
    p.add_argument("--limit", type=int, default=8)
    p = sub.add_parser("stats", help="GitHub stars and skills.sh installs")
    p.add_argument("targets", nargs="+", metavar="owner/repo[/skill]")
    p = sub.add_parser("install")
    p.add_argument("stage")
    p.add_argument("--skills", type=csv, required=True)
    p.add_argument("--off", type=csv, default=[], help="install these but leave them off")
    p.add_argument("--replace", type=csv, default=[], help="back up and replace these")
    p.add_argument("--scope", choices=("user", "project"), default="user")
    p = sub.add_parser("toggle")
    p.add_argument("id")
    p.add_argument("state", choices=STATES)
    p.add_argument("--scope", choices=("user", "project"))
    p.add_argument("--bundled", action="store_true", help="a skill built into Claude Code")
    p = sub.add_parser("remove", help="move a skill to a backup")
    p.add_argument("id")
    p.add_argument("--scope", choices=("user", "project"))
    p = sub.add_parser("restore")
    p.add_argument("backup")
    sub.add_parser("manifest", help="what skill-manager installed, and from where")
    a = ap.parse_args(argv)

    cfg = os.environ.get("CLAUDE_CONFIG_DIR")
    env = Env(a.home or Path.home(), a.project, Path(cfg) if cfg and not a.home else None)
    try:
        if a.cmd == "inventory":
            inv = inventory(env)
            if not a.json:
                for s in inv:
                    print(f"{s.id}\t[{s.source}, {s.state}]\t{s.description[:200]}")
                return 0
            res = [asdict(s) for s in inv]
        elif a.cmd == "fetch":
            res = stage(a.source, a.ref)
        elif a.cmd == "compare":
            res = compare(env, load_stage(a.stage) if a.stage else None)
        elif a.cmd == "search":
            res = [{k: s[k] for k in ("id", "source", "skillId", "installs")}
                   for s in skills_sh(a.query, a.limit)]
        elif a.cmd == "stats":
            res = stats(a.targets)
        elif a.cmd == "install":
            res = install(env, load_stage(a.stage), a.skills, a.off, a.scope, a.replace)
        elif a.cmd == "toggle":
            res = toggle(env, a.id, a.state, a.scope, a.bundled)
        elif a.cmd == "remove":
            res = remove(env, a.id, a.scope)
        elif a.cmd == "restore":
            res = restore(env, a.backup)
        else:
            res = manifest(env)
    except Err as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    print(json.dumps(res, indent=1, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
