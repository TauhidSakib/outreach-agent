#!/usr/bin/env python3
"""Shared state between the runners (this Mac and GitHub Actions) through the private GitHub repo.

Rules that make double-sending impossible:
- A runner must CLAIM an email (status 'sending' + its claim tag) and PUSH that claim before sending.
  git push only succeeds on top of the latest remote state, so two runners can never both push a claim
  for the same email: the second one merges, sees the other runner's claim, and backs off.
- Before sending, the Gmail Sent folder is checked; anything already sent to that address is never sent again.
- An offline runner cannot push a claim, so it cannot send.
Run directly (python3 sync.py) to sync once; autosync.sh does that every 15 minutes."""
import csv, fcntl, io, json, os, subprocess, threading, time
from contextlib import contextmanager

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RUNNER = os.environ.get("OUTREACH_RUNNER") or ("github" if os.environ.get("GITHUB_ACTIONS") else "mac")
TRACKER = "mailer/tracker.csv"
_rl = threading.RLock(); _depth = [0]; _fd = [None]

@contextmanager
def repo_lock():
    """One git/tracker writer at a time, across threads and processes on this machine."""
    with _rl:
        if _depth[0] == 0:
            _fd[0] = open(os.path.join(ROOT, ".git", "outreach.lock"), "w"); fcntl.flock(_fd[0], fcntl.LOCK_EX)
        _depth[0] += 1
        try: yield
        finally:
            _depth[0] -= 1
            if _depth[0] == 0: fcntl.flock(_fd[0], fcntl.LOCK_UN); _fd[0].close()

def git(*args, inp=None):
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, input=inp, timeout=120)

# ---------------- 3-way merges for files both runners write ----------------
RANK = {"new":1,"needs_email":1,"researched":2,"drafted":3,"approved":4,"skip":4,"sending":5,"sent":6,
        "followup_sent":7,"bounced":7,"auto_reply":7,"replied":8}

def merge_tracker(base, ours, theirs):
    def parse(t):
        if not t: return [], {}
        rd = csv.DictReader(io.StringIO(t)); rows = list(rd); return rd.fieldnames or [], {r["id"]: r for r in rows}
    fb, B = parse(base); fo, O = parse(ours); ft, T = parse(theirs)
    cols = list(dict.fromkeys((ft or []) + (fo or []) + (fb or [])))
    order = list(T) + [i for i in O if i not in T]
    out = []
    for i in order:
        b, o, t = B.get(i), O.get(i), T.get(i)
        if o is None: out.append(t); continue
        if t is None: out.append(o); continue
        row = {}
        for f in cols:
            bv, ov, tv = (b or {}).get(f, ""), o.get(f, ""), t.get(f, "")
            if ov == tv: v = ov
            elif ov == bv: v = tv
            elif tv == bv: v = ov
            elif f == "status": v = ov if RANK.get(ov, 0) > RANK.get(tv, 0) else tv
            elif f in ("sent_at", "reply_at"): v = ov or tv
            else: v = tv                      # both changed: the version already on GitHub wins
            row[f] = v
        out.append(row)
    buf = io.StringIO(); w = csv.DictWriter(buf, fieldnames=cols); w.writeheader()
    for r in out: w.writerow({k: r.get(k, "") for k in cols})
    return buf.getvalue()

def merge_json(base, ours, theirs, numeric_sum=False):
    b = json.loads(base or "{}"); o = json.loads(ours or "{}"); t = json.loads(theirs or "{}")
    def m(b, o, t, key=""):
        if isinstance(o, dict) and isinstance(t, dict):
            b = b if isinstance(b, dict) else {}
            return {k: m(b.get(k), o.get(k), t.get(k), k) for k in dict.fromkeys(list(t) + list(o)) if not (o.get(k) is None and t.get(k) is None)}
        if o is None: return t
        if t is None: return o
        if o == t: return o
        if numeric_sum and isinstance(o, (int, float)) and isinstance(t, (int, float)) and isinstance(b, (int, float)): return o + t - b
        if o == b: return t
        if t == b: return o
        if isinstance(o, list) and isinstance(t, list): return list(dict.fromkeys(t + o))
        if key in ("last_daily", "discover_idx", "last_reply_check") and isinstance(o, type(t)): return max(o, t)
        return t
    return json.dumps(m(b, o, t), indent=1)

def merge_lines(base, ours, theirs):
    return "\n".join(sorted(set((ours or "").splitlines()) | set((theirs or "").splitlines()))) + "\n"

def _stage(n, f):
    r = git("show", f":{n}:{f}"); return r.stdout if r.returncode == 0 else ""

def resolve(f):
    base, ours, theirs = _stage(1, f), _stage(2, f), _stage(3, f)
    if f == TRACKER: data = merge_tracker(base, ours, theirs)
    elif f in ("mailer/shared.json", "mailer/deadlines.json", "mailer/config.json"): data = merge_json(base, ours, theirs)
    elif f == "mailer/schedule.json": data = theirs or ours        # regenerated every few minutes anyway
    elif f == "mailer/usage.json": data = merge_json(base, ours, theirs, numeric_sum=True)
    elif f.endswith(".log"): data = merge_lines(base, ours, theirs)
    else:
        git("checkout", "--ours", "--", f); git("add", "--", f); return
    open(os.path.join(ROOT, f), "w").write(data); git("add", "--", f)

# ---------------- sync ----------------
def _commit(msg):
    git("add", "-A")
    if git("diff", "--cached", "--quiet").returncode != 0: git("commit", "-q", "-m", msg)

def sync(msg=None, tries=6):
    """Commit local changes, merge what the other runner pushed, push. True only if GitHub now has our state."""
    with repo_lock():
        _commit(msg or f"sync from {RUNNER}")
        for _ in range(tries):
            if git("fetch", "-q", "origin", "main").returncode != 0: return False     # offline
            behind = int(git("rev-list", "--count", "HEAD..origin/main").stdout.strip() or 0)
            if behind:
                if git("merge", "--no-edit", "-q", "--autostash", "origin/main").returncode != 0:
                    for f in git("diff", "--name-only", "--diff-filter=U").stdout.split():
                        resolve(f)
                    if git("commit", "--no-edit", "-q").returncode != 0:
                        git("merge", "--abort"); return False
            ahead = int(git("rev-list", "--count", "origin/main..HEAD").stdout.strip() or 0)
            if not ahead: return True
            if git("push", "-q", "origin", "HEAD:main").returncode == 0: return True
            time.sleep(2)
        return False

if __name__ == "__main__":
    print("synced" if sync(f"auto-sync from {RUNNER} {time.strftime('%Y-%m-%d %H:%M')}") else "sync failed (offline?)")
