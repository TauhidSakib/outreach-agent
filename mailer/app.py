#!/usr/bin/env python3
"""Web control panel for the PhD outreach agent.  Run:  python3 app.py   then open http://127.0.0.1:8765
It also runs the agent in the background: the daily update (new leads, research, drafts, schedule),
timed sending (only when Auto-send is ON), and reply checking. Local only; pure standard library."""
import re, json, os, random, smtplib, threading, time, traceback, urllib.parse, urllib.request, urllib.error, hmac, hashlib, http.cookies
from datetime import timedelta
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
import mailer as M
import chat
import sync as SY
import shutil, subprocess

PORT = 8765
APP_DIR = os.path.realpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "android", "assets"))
JOB = {"name": None, "started": None}
JOBLOCK = threading.Lock()
_sched_cache = {"t": 0, "data": {}}

def start_job(name, fn):
    if not JOBLOCK.acquire(blocking=False): return False
    def runner():
        JOB.update(name=name, started=M.stamp())
        try: fn()
        except Exception as e: M.log(f"{name} failed: {e}")
        finally:
            JOB.update(name=None, started=None); _sched_cache["t"] = 0; JOBLOCK.release()
    threading.Thread(target=runner, daemon=True).start(); return True

def collect_leads():
    n = M.discover(); M.research(max(20, n)); M.plan()
JOBS = {"daily": ("Daily update", M.daily), "discover": ("Collecting new leads", collect_leads),
        "research": ("Researching professors", lambda: M.research(40)), "draft": ("Writing drafts", lambda: M.draft(40)),
        "replies": ("Checking replies", M.check_replies), "plan": ("Updating schedule", M.plan)}
chat.START_JOB = lambda j: start_job(*JOBS[j])

def schedule():
    if time.time() - _sched_cache["t"] > 20:
        _sched_cache.update(t=time.time(), data={k: v.isoformat() for k, v in M.schedule_rows().items()})
    return _sched_cache["data"]

# ---------------- background agent ----------------
def scheduler():
    """The Mac copy of the agent. Shares state with the GitHub copy through the repo; never double-sends (see sync.py)."""
    last_reply = last_sync = last_recover = 0
    next_send = 0
    while True:
        try:
            c, t = M.cfg(), M.now()
            if time.time() - last_sync > 60:                      # pick up approvals / sends from the other copy
                last_sync = time.time(); SY.sync(); M.heartbeat(); _sched_cache["t"] = 0
            if time.time() - last_recover > 600:
                last_recover = time.time(); M.recover_stale(); M.write_schedule()
            st = M.state()
            if st.get("last_daily") != t.strftime("%Y-%m-%d") and t.strftime("%H:%M") >= c["daily_time"] and not JOB["name"]:
                if M.claim_daily(): start_job("Daily update", M.daily)
            if st.get("autosend") and not M.preflight() and time.time() >= next_send:
                if M.send_due(max_n=1, gap=(0, 0)):
                    _sched_cache["t"] = 0; next_send = time.time() + 60 * random.uniform(*c["gap_minutes"])
            if (time.time() - last_reply > c["reply_check_minutes"] * 60 and M.secret("GMAIL_APP_PASSWORD")
                    and any(r["status"] in ("sent", "followup_sent") for r in M.load())):
                if start_job("Checking replies", M.check_replies): last_reply = time.time()
        except Exception:
            M.log("scheduler error: " + traceback.format_exc(limit=2).replace("\n", " | "))
        time.sleep(30)

# ---------------- API ----------------
FIELDS = ["id","status","name","title","university","country","tz","email","homepage","subject","quality","paper_used",
          "added_at","source","drafted_at","sent_at","reply_at","reply_snippet","research_focus","match_area","notes","recruiting"]

def api_state():
    rows = M.load(); st = M.state(); c = M.cfg()
    logs = open(M.LOGF).read().splitlines()[-250:] if os.path.exists(M.LOGF) else []
    return {"rows": [{k: r.get(k, "") for k in FIELDS} for r in rows], "schedule": schedule(), "deadlines": {k: v.get("deadline", "") for k, v in M.deadlines().items()},
            "now": M.now().isoformat(), "job": JOB, "log": logs[::-1],
            "settings": {"autosend": bool(st.get("autosend")), "autosend_stopped": st.get("autosend_stopped", ""),
                         "autodiscover": st.get("autodiscover", True), "unis_per_day": c["discover"]["universities_per_day"],
                         "auto_approve": bool(st.get("auto_approve")), "runners": st.get("runners", {}), "daily_by": st.get("daily_by", ""),
                         "daily_time": c["daily_time"], "caps": M.caps(), "ramp": M.ramp_info(), "sender_email": c["sender_email"],
                         "window": c["send_window"], "blackout": c["blackout"]},
            "last_daily": st.get("last_daily", ""), "last_reply_check": st.get("last_reply_check", ""),
            "setup": {"anthropic_key": bool(M.api_keys()), "key1": bool(M.secret("ANTHROPIC_API_KEY")), "key2": bool(M.secret("ANTHROPIC_API_KEY_2")),
                      "active_key": 2 if st.get("active_key","").endswith("_2") else 1, "gmail_password": bool(M.secret("GMAIL_APP_PASSWORD")), "openalex": bool(M.secret("OPENALEX_API_KEY")),
                      "panel_password": bool(M.secret("PANEL_PASSWORD")), "panel_user": M.cfg().get("panel_user", ""),
                      "sessions": sum(1 for v in st.get("sessions", {}).values() if v > time.time()),
                      "cv": {k: os.path.exists(p) for k, p in c["cv_by_country"].items()}}}

def read(p): return open(p).read() if os.path.exists(p) else ""

def api_item(rid):
    r = next((r for r in M.load() if r["id"] == rid), None)
    if not r: return {"error": "not found"}
    return {"row": r, "draft": read(f"drafts/{rid}.txt"), "research": read(f"research/{rid}.txt"), "reply": read(f"replies/{rid}.txt")}

def set_config(**kw):
    with M.LOCK:
        c = M.cfg(); c.update(kw); json.dump(c, open("config.json.tmp", "w"), indent=2); os.replace("config.json.tmp", "config.json")

def post(path, d):
    rid = d.get("id", "")
    if path == "/api/save":
        body = d["body"].rstrip() + "\n"
        open(f"drafts/{rid}.txt", "w").write(body); M.update_row(rid, subject=d["subject"].strip()); return {"ok": True}
    if path == "/api/status":
        allowed = {"approved","drafted","skip","new","replied","sent","researched"}
        if d["status"] not in allowed: return {"error": "bad status"}
        M.update_row(rid, status=d["status"], last_note=M.stamp()); M.log(f"{d['status']}: {rid} (by you)"); _sched_cache["t"] = 0
        threading.Thread(target=SY.sync, daemon=True).start()
        return {"ok": True}
    if path == "/api/approve_ok":
        n = 0
        for r in M.load():
            if r["status"] == "drafted" and r["quality"] == "ok": M.update_row(r["id"], status="approved"); n += 1
        M.log(f"approved {n} drafts that passed the check (by you)"); _sched_cache["t"] = 0; return {"ok": True, "n": n}
    if path == "/api/email":
        em = d["email"].strip().lower()
        if not M.EMAIL_RE.fullmatch(em): return {"error": "That does not look like an email address."}
        M.update_row(rid, email=em, status="new", notes=f"email added by hand {M.stamp()}"); return {"ok": True}
    if path == "/api/add":
        if not (d.get("name") and d.get("university") and M.EMAIL_RE.fullmatch(d.get("email", "").strip())):
            return {"error": "Name, university and a valid email are required."}
        M.add(d["name"].strip(), d["university"].strip(), d["email"].strip().lower(), d.get("homepage", "").strip(),
              d.get("focus", "").strip(), d.get("country", "USA")); return {"ok": True}
    if path == "/api/logout_all":
        M.set_state(sessions={}); M.log("logged out all devices (by you)"); return {"ok": True}
    if path == "/api/chat_reset":
        chat.reset(); return {"ok": True}
    if path == "/api/job":
        name, fn = JOBS[d["job"]]
        return {"ok": start_job(name, fn), "busy": JOB["name"]}
    if path == "/api/redraft":
        r = next(r for r in M.load() if r["id"] == rid)
        return {"ok": start_job(f"Rewriting email to {r['name']}", lambda: M.draft_one(r))}
    if path in ("/api/send_now", "/api/test_email"):
        if M.preflight(): return {"error": "; ".join(M.preflight())}
        r = next(r for r in M.load() if r["id"] == rid)
        to = None if path == "/api/send_now" else (d.get("to") or "").strip()
        if path == "/api/test_email" and (not to or to.lower() == M.cfg()["sender_email"].lower()):
            return {"error": "Send tests to a different address (for example a mail-tester.com address). Gmail rejects mail sent to yourself this way."}
        try:
            if to: M.send_row(r, to)
            elif not M.send_claimed(r): return {"error": "Not sent: another copy of the agent has it, it was already sent, or GitHub/Gmail could not be reached."}
        except Exception as e: return {"error": str(e)}
        if to: M.log(f"test email for {r['name']} sent to {to}")
        _sched_cache["t"] = 0; return {"ok": True}
    if path == "/api/settings":
        if "autosend" in d:
            if d["autosend"] and M.preflight():
                return {"error": "Can't turn on auto-send yet: " + "; ".join(M.preflight())}
            M.set_state(autosend=bool(d["autosend"]), autosend_stopped="")
            M.log(f"auto-send turned {'ON' if d['autosend'] else 'OFF'} (by you)")
        if "auto_approve" in d:
            M.set_state(auto_approve=bool(d["auto_approve"])); M.log(f"auto-approve turned {'ON' if d['auto_approve'] else 'OFF'} (by you)")
        if "autodiscover" in d:
            M.set_state(autodiscover=bool(d["autodiscover"]))
            M.log(f"auto-find new professors turned {'ON' if d['autodiscover'] else 'OFF'} (by you)")
        if d.get("unis_per_day"):
            c = M.cfg(); c["discover"]["universities_per_day"] = max(1, min(20, int(d["unis_per_day"]))); set_config(discover=c["discover"])
        kw = {}
        if d.get("daily_time"): kw["daily_time"] = d["daily_time"]
        if d.get("caps"):
            kw["daily_cap_by_country"] = {k: max(0, min(60, int(v))) for k, v in d["caps"].items()}
            r = M.cfg().get("ramp", {}); r["on"] = False; kw["ramp"] = r            # typing your own limits turns the ramp off
        if "ramp_on" in d:
            r = M.cfg().get("ramp", {}); r["on"] = bool(d["ramp_on"]); kw["ramp"] = r
        if d.get("sender_email"): kw["sender_email"] = d["sender_email"].strip()
        if d.get("panel_user"):
            u = d["panel_user"].strip()
            if len(u) < 3: return {"error": "Username needs at least 3 characters."}
            kw["panel_user"] = u
        if kw: set_config(**kw); _sched_cache["t"] = 0
        threading.Thread(target=SY.sync, daemon=True).start()        # share the change with the GitHub copy now
        return {"ok": True}
    if path == "/api/secret":
        if d["name"] not in ("ANTHROPIC_API_KEY", "ANTHROPIC_API_KEY_2", "GMAIL_APP_PASSWORD", "PANEL_PASSWORD", "OPENALEX_API_KEY"): return {"error": "unknown secret"}
        if d["name"] == "PANEL_PASSWORD" and len(d["value"].strip()) < 10: return {"error": "Use at least 10 characters."}
        if d["name"] == "PANEL_PASSWORD": M.set_state(sessions={})   # new password logs out every device
        val = d["value"].strip().replace(" ", "") if d["name"] == "GMAIL_APP_PASSWORD" else d["value"].strip()
        M.set_secret(d["name"], val); M.log(f"{d['name']} saved to Keychain")
        if d["name"] != "PANEL_PASSWORD" and (shutil.which("gh") or os.path.exists("/opt/homebrew/bin/gh")):      # the GitHub copy needs the same keys
            url = SY.git("remote", "get-url", "origin").stdout.strip()
            repo = re.sub(r"^.*github.com[/:]|\.git$", "", url)
            r = subprocess.run([shutil.which("gh") or "/opt/homebrew/bin/gh", "secret", "set", d["name"], "-R", repo], input=val, capture_output=True, text=True, timeout=60)
            M.log(f"{d['name']} {'copied to GitHub secrets' if r.returncode == 0 else 'NOT copied to GitHub: ' + r.stderr[:100]}")
        return {"ok": True}
    if path == "/api/test_gmail":
        try: M.smtp().quit(); return {"ok": True, "msg": "Gmail login works."}
        except Exception as e: return {"error": f"Gmail login failed: {e}"}
    if path == "/api/test_llm":
        if d.get("key") in ("ANTHROPIC_API_KEY", "ANTHROPIC_API_KEY_2"):
            k = M.secret(d["key"])
            if not k: return {"error": "That key is not saved."}
            try:
                req = urllib.request.Request("https://api.anthropic.com/v1/messages", headers={"x-api-key": k, "anthropic-version": "2023-06-01",
                      "content-type": "application/json"}, data=json.dumps({"model": "claude-haiku-5-5", "max_tokens": 16,
                      "messages": [{"role": "user", "content": "Say ok"}]}).encode())
                urllib.request.urlopen(req, timeout=60).read(); return {"ok": True, "msg": "This key works."}
            except urllib.error.HTTPError as e: return {"error": f"Key test failed ({e.code}): {e.read().decode()[:160]}"}
            except Exception as e: return {"error": f"Key test failed: {e}"}
        try: out = M.llm("Reply with the single word: ready"); return {"ok": True, "msg": f"AI works: {out.strip()[:40]}"}
        except Exception as e: return {"error": f"AI test failed: {e}"}
    return {"error": "unknown action"}


# ---------------- remote access ----------------
# Port 8765 = this Mac only (no login). Port 8766 = for Tailscale Funnel / phone: ALWAYS needs username + password.
REMOTE_PORT = 8766
LOCAL = {f"127.0.0.1:{PORT}", f"localhost:{PORT}"}
STATIC = {"/manifest.webmanifest": "application/manifest+json", "/sw.js": "text/javascript",
          "/icon-192.png": "image/png", "/icon-512.png": "image/png"}
FAILS = {}            # ip -> [timestamps of failed logins]
SESSION_DAYS = 30
LOGIN = """<!doctype html><html><head><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>outreach / agent</title><link rel=manifest href=/manifest.webmanifest><meta name=theme-color content="#0c0c0b">
<link rel=apple-touch-icon href=/icon-192.png>
<style>body{margin:0;min-height:100vh;display:grid;place-items:center;background:#0c0c0b;color:#ecebe4;font:15px -apple-system,sans-serif}
form{width:300px}h1{font:400 34px Georgia,serif;margin:0 0 6px}.s{color:#8d8c84;font:12px ui-monospace,monospace;letter-spacing:.08em;margin-bottom:22px}
input{width:100%;box-sizing:border-box;background:#131312;border:1px solid #33332f;color:#ecebe4;padding:13px;font:16px -apple-system,sans-serif;margin-bottom:10px;border-radius:0}
input:focus{outline:none;border-color:#ff5b1f}button{width:100%;padding:13px;border:0;background:#ff5b1f;color:#120700;margin-top:6px;
font:600 12px ui-monospace,monospace;letter-spacing:.1em;text-transform:uppercase}p{color:#ff5c5c;font:12px ui-monospace,monospace}</style></head>
<body><form method=post action=/login autocomplete=on><h1>outreach<span style="color:#ff5b1f">/</span>agent</h1><div class=s>SIGN IN</div>
<input name=u id=username autocomplete=username autocapitalize=none placeholder=Username required>
<input type=password name=p id=password autocomplete=current-password placeholder=Password required>
<button type=submit>Unlock</button>__MSG__</form></body></html>"""

def allowed_host(handler):
    h = handler.headers.get("Host", ""); host = h.split(":")[0]
    if not handler.REMOTE: return h in LOCAL
    return host.endswith(".ts.net") or host in M.cfg().get("allowed_hosts", []) or host in ("127.0.0.1", "localhost")

def client_ip(handler):
    return (handler.headers.get("X-Forwarded-For", "") or handler.client_address[0]).split(",")[0].strip()

def _h(t): return hashlib.sha256(t.encode()).hexdigest()
def new_session():
    t = os.urandom(32).hex(); s = M.state().get("sessions", {}); now = time.time()
    s = {k: v for k, v in s.items() if v > now}; s[_h(t)] = now + SESSION_DAYS * 86400
    M.set_state(sessions=dict(sorted(s.items(), key=lambda x: -x[1])[:20])); return t

def authed(handler):
    if not handler.REMOTE and handler.headers.get("Host", "") in LOCAL: return True
    c = http.cookies.SimpleCookie(handler.headers.get("Cookie", ""))
    if "panel" not in c: return False
    return M.state().get("sessions", {}).get(_h(c["panel"].value), 0) > time.time()

def check_login(handler, user, pw):
    ip = client_ip(handler); now = time.time()
    FAILS[ip] = [t for t in FAILS.get(ip, []) if now - t < 900]
    if len(FAILS[ip]) >= 5: return "Too many attempts. Try again in 15 minutes."
    real_u, real_p = M.cfg().get("panel_user", ""), M.secret("PANEL_PASSWORD")
    if not (real_u and real_p): return "Set a username and password in Settings on your Mac first."
    if hmac.compare_digest(user.strip().lower(), real_u.lower()) and hmac.compare_digest(pw, real_p): FAILS.pop(ip, None); return ""
    FAILS[ip].append(now); M.log(f"failed panel login from {ip}"); time.sleep(1.5); return "Wrong username or password."

class H(BaseHTTPRequestHandler):
    REMOTE = False
    def log_message(self, *a): pass
    def _ok_host(self):
        return allowed_host(self)
    def _send(self, code, body, ctype="application/json"):
        b = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code); self.send_header("Content-Type", ctype); self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def do_GET(self):
        if not self._ok_host(): return self._send(403, {"error": "forbidden"})
        u = urllib.parse.urlparse(self.path); q = urllib.parse.parse_qs(u.query)
        if u.path in STATIC: return self._send(200, open("web" + u.path, "rb").read(), STATIC[u.path])
        if u.path == "/login": return self._send(200, LOGIN.replace("__MSG__", "").encode(), "text/html; charset=utf-8")
        if u.path == "/logout":
            c = http.cookies.SimpleCookie(self.headers.get("Cookie", ""))
            if "panel" in c:
                s = M.state().get("sessions", {}); s.pop(_h(c["panel"].value), None); M.set_state(sessions=s)
            self.send_response(302); self.send_header("Location", "/login")
            self.send_header("Set-Cookie", "panel=; Max-Age=0; Path=/; HttpOnly; Secure; SameSite=Strict"); self.end_headers(); return
        if not authed(self):
            if u.path.startswith("/api/"): return self._send(401, {"error": "login required"})
            self.send_response(302); self.send_header("Location", "/login"); self.end_headers(); return
        if u.path == "/app":
            self.send_response(302); self.send_header("Location", "/app/"); self.end_headers(); return
        if u.path.startswith("/app/"):                               # the phone app, served on this Mac too
            name = u.path[5:] or "index.html"
            p = os.path.realpath(os.path.join(APP_DIR, name))
            if not p.startswith(APP_DIR + os.sep) or not os.path.isfile(p): return self._send(404, {"error": "not found"})
            ctype = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8", ".png": "image/png"}.get(os.path.splitext(p)[1], "application/octet-stream")
            return self._send(200, open(p, "rb").read(), ctype)
        if u.path == "/": return self._send(200, open("ui.html", "rb").read(), "text/html; charset=utf-8")
        if u.path == "/api/state": return self._send(200, api_state())
        if u.path == "/api/item": return self._send(200, api_item(q.get("id", [""])[0]))
        if u.path == "/api/chat_history": return self._send(200, chat.history())
        if u.path == "/api/usage": return self._send(200, chat.usage_summary())
        self._send(404, {"error": "not found"})
    def do_POST(self):
        if not self._ok_host(): return self._send(403, {"error": "forbidden"})
        if urllib.parse.urlparse(self.path).path == "/login":
            n = int(self.headers.get("Content-Length", 0)); f = urllib.parse.parse_qs(self.rfile.read(min(n, 4096)).decode())
            err = check_login(self, f.get("u", [""])[0], f.get("p", [""])[0])
            if not err:
                self.send_response(302); self.send_header("Location", "/")
                self.send_header("Set-Cookie", f"panel={new_session()}; Max-Age={SESSION_DAYS*86400}; Path=/; HttpOnly; Secure; SameSite=Strict")
                self.end_headers(); M.log(f"panel login from {client_ip(self)}"); return
            return self._send(200, LOGIN.replace("__MSG__", f"<p>{err}</p>").encode(), "text/html; charset=utf-8")
        if self.headers.get("X-Panel") != "1" or not authed(self): return self._send(403, {"error": "forbidden"})
        try:
            d = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
            if urllib.parse.urlparse(self.path).path == "/api/chat":
                self.close_connection = True
                self.send_response(200); self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-store"); self.send_header("Connection", "close"); self.end_headers()
                def emit(ev):
                    try: self.wfile.write(("data: " + json.dumps(ev) + "\n\n").encode()); self.wfile.flush()
                    except Exception: pass
                return chat.stream(str(d.get("text", ""))[:8000], emit, d.get("files") or [])
            self._send(200, post(urllib.parse.urlparse(self.path).path, d))
        except Exception as e:
            self._send(500, {"error": str(e)})

if __name__ == "__main__":
    M.log(f"control panel started on http://127.0.0.1:{PORT}")
    threading.Thread(target=scheduler, daemon=True).start()
    class HR(H): REMOTE = True
    threading.Thread(target=ThreadingHTTPServer(("127.0.0.1", REMOTE_PORT), HR).serve_forever, daemon=True).start()
    ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()
