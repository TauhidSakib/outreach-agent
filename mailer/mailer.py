#!/usr/bin/env python3
"""PhD outreach mailer: engine + CLI. Read AGENT_STATE.md first. Pure standard library (Python 3.9+).
The web control panel (app.py) imports this module."""
import csv, json, os, re, sys, time, random, html, ssl, smtplib, imaplib, subprocess, threading
import urllib.request, urllib.parse, urllib.error, email
import socket; socket.setdefaulttimeout(120)   # no network call may hang forever (a hang once froze the Mac runner while it held the repo lock)
from datetime import datetime, timedelta, date
from zoneinfo import ZoneInfo
from email.message import EmailMessage
from email.utils import make_msgid, formatdate
from email import policy

D = os.path.dirname(os.path.abspath(__file__)); os.chdir(D)
TR, STATE, LOGF = "tracker.csv", "state.json", "activity.log"
COLS = ["id","status","priority","tier","country","university","tz","name","title","email","homepage",
        "research_focus","match_area","recruiting","recent_relevant_paper","notes","subject","paper_used","quality",
        "added_at","source","drafted_at","sent_at","followup_at","reply_at","reply_snippet","last_note"]
for d in ("research","drafts","replies"): os.makedirs(d, exist_ok=True)
LOCK = threading.RLock()
import sync as SY            # shared state with the other runner (GitHub repo)
RUNNER = SY.RUNNER
SHARED = "shared.json"       # settings and coordination both runners must agree on (synced through GitHub)
SHARED_KEYS = {"cc_reserved", "autosend", "autodiscover", "auto_approve", "discover_idx", "discover_seen", "institutions",
               "last_daily", "daily_by", "last_reply_check", "runners"}

def cfg(): return json.load(open("config.json"))
def tzmap(): return json.load(open("timezones.json"))
HOME = ZoneInfo(cfg().get("home_tz","Asia/Dhaka"))

# ---------------- small helpers ----------------
def now(): return datetime.now(HOME)
def stamp(): return now().strftime("%Y-%m-%d %H:%M")
def log(msg):
    line = f"{now():%Y-%m-%d %H:%M:%S} [{RUNNER}] {msg}"
    print(line, flush=True)
    with LOCK, open(LOGF, "a") as f: f.write(line + "\n")

def _readj(p):
    try: return json.load(open(p))
    except Exception: return {}
def state():
    s = _readj(STATE); s.update(_readj(SHARED)); return s
def set_state(**kw):
    with LOCK, SY.repo_lock():
        loc, sh = _readj(STATE), _readj(SHARED)
        for k, v in kw.items(): (sh if k in SHARED_KEYS else loc)[k] = v
        for p, d in ((STATE, loc), (SHARED, sh)):
            json.dump(d, open(p+".tmp","w"), indent=1, sort_keys=True); os.replace(p+".tmp", p)

def secret(name):
    """Env var first, then the macOS Keychain (service 'phd-mailer')."""
    if os.environ.get(name): return os.environ[name]
    try:
        out = subprocess.run(["security","find-generic-password","-s","phd-mailer","-a",name,"-w"],
                             capture_output=True, text=True, timeout=10)
        return out.stdout.strip() if out.returncode == 0 else ""
    except Exception: return ""
def set_secret(name, value):
    subprocess.run(["security","add-generic-password","-U","-s","phd-mailer","-a",name,"-w",value],
                   capture_output=True, timeout=10, check=True)

# ---------------- storage ----------------
def load():
    with LOCK: return list(csv.DictReader(open(TR))) if os.path.exists(TR) else []
def save(rows):
    with LOCK, SY.repo_lock():
        with open(TR+".tmp","w",newline="") as f:
            w = csv.DictWriter(f, fieldnames=COLS); w.writeheader()
            for r in rows: w.writerow({k:r.get(k,"") for k in COLS})
        os.replace(TR+".tmp", TR)
def update_row(rid, **fields):
    """Read-modify-write one row under the lock, so the web panel and background jobs never overwrite each other."""
    with LOCK, SY.repo_lock():
        rows = load()
        for r in rows:
            if r["id"] == rid: r.update(fields); save(rows); return r
def mkid(name, uni): return re.sub(r"[^a-z]","",name.lower())[:20]+"_"+re.sub(r"[^a-z]","",uni.lower())[:10]
def norm_name(n): return re.sub(r"[^a-z ]","",re.sub(r"^(dr|prof|professor)\.? ","",n.lower())).split()

def tz_for(country, uni):
    t = tzmap()
    for z, unis in t["tz"].items():
        if uni in unis: return z
    return t["default"].get(country, "America/Chicago")

def sync():
    with LOCK:
        rows = load(); have = {r["id"] for r in rows}; emails = {r["email"].lower() for r in rows if r["email"]}; n = 0
        for m in csv.DictReader(open(cfg()["master_csv"])):
            if m.get("country") not in ("USA","Australia"): continue
            i = mkid(m["name"], m["university"])
            if i in have or (m["email"] and m["email"].lower() in emails): continue
            r = {k:m.get(k,"") for k in COLS}; r.update(id=i, added_at=stamp(), source="master list")
            r["status"] = "new" if m.get("send")=="yes" and m["email"] else "skip"
            rows.append(r); have.add(i); emails.add(m["email"].lower()); n += 1
        for r in rows:
            if not r.get("tz"): r["tz"] = tz_for(r["country"], r["university"])
            if not r.get("added_at"): r["added_at"] = "2026-11-28 00:00"; r["source"] = r.get("source") or "master list"
        save(rows)
    log(f"sync: +{n} from master list, {len(rows)} total")

def counts():
    from collections import Counter
    return dict(Counter(r["status"] for r in load()))
def status():
    print(counts()); t = now().strftime("%Y-%m-%d")
    print("sent today:", sum(r["sent_at"].startswith(t) for r in load()), "| limits today:", caps())

# ---------------- HTTP ----------------
class OpenAlexBudget(Exception): pass
_OA_KEY = None
def get_json(url, tries=3):
    global _OA_KEY
    if "api.openalex.org" in url:
        if _OA_KEY is None: _OA_KEY = secret("OPENALEX_API_KEY")
        if _OA_KEY: url += ("&" if "?" in url else "?") + "api_key=" + urllib.parse.quote(_OA_KEY)
    for k in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent":"phd-outreach-mailer/1.0"})
            return json.load(urllib.request.urlopen(req, timeout=30))
        except urllib.error.HTTPError as e:
            if e.code == 429 and "api.openalex.org" in url:     # daily budget used up: retrying won't help until midnight UTC
                raise OpenAlexBudget("OpenAlex daily free limit used up (resets at midnight UTC). Add a free OPENALEX_API_KEY to raise it.")
            if k == tries-1: raise
        except Exception:
            if k == tries-1: raise
            time.sleep(3*(k+1))
def strip(h):
    h = re.sub(r"(?is)<(script|style|nav|footer|header).*?</\1>", " ", h)
    return re.sub(r"\s+"," ", html.unescape(re.sub(r"<[^>]+>"," ",h))).strip()

# ---------------- OpenAlex ----------------
STOP = {"university","of","the","at","and","state","college","institute","technology"}
def uni_tokens(uni):
    a = re.sub(r"\(.*?\)", "", tzmap()["aliases"].get(uni, uni))
    return [t for t in re.findall(r"[a-z]+", a.lower()) if t not in STOP] or re.findall(r"[a-z]+", a.lower())
def inst_match(inst_name, toks): n = (inst_name or "").lower(); return all(t in n for t in toks)

def _kw(group): return [k.lower() for k in cfg().get("interests", {}).get(group, [])]
def _rx(words): return re.compile("|".join(re.escape(w) for w in words) or r"(?!)", re.I)
REL = _rx(_kw("theory") + _kw("ml") + _kw("medical") + ["segment", "polyp", "fundus", "llm"])

def fit_priority(text):
    """1 = theory / conceptual ML (the applicant's first choice), 2 = broad ML/DL, 3 = medical AI (last option)."""
    t = (text or "").lower()
    th = sum(t.count(w) for w in _kw("theory")); md = sum(t.count(w) for w in _kw("medical"))
    if md > th: return "3"
    if th: return "1"
    return "2"

def fit_text(r):
    """Focus + paper titles (not the noisy homepage text) used to score how well a professor fits."""
    p = f"research/{r['id']}.txt"; papers = ""
    if os.path.exists(p):
        papers = " ".join(re.findall(r'^- "(.+?)"', open(p).read(), re.M))
    return " ".join([r.get("research_focus", ""), r.get("match_area", ""), r.get("recent_relevant_paper", ""), papers])

def send_by(r, dl=None):
    """The real last day to email: the deadline, or the day before the holiday pause if the deadline falls in it
    (or within 10 days after it, when there is too little sending time left)."""
    d = deadline_of(r, dl)
    if not d: return d
    for a, b in cfg()["blackout"].get(r.get("country"), []):
        if a <= d <= (date.fromisoformat(b) + timedelta(days=10)).isoformat():
            return (date.fromisoformat(a) - timedelta(days=1)).isoformat()
    return d

def order_key(r, dl=None, today=None):
    """Send / work order: must-send-soon (deadline or holiday pause in the next 21 days) first, then fit (theory > ML > medical), then that date, then age."""
    dl = deadlines() if dl is None else dl; today = today or now().strftime("%Y-%m-%d")
    d = send_by(r, dl) or ""; d = d if d >= today else "9999"
    soon = (now() + timedelta(days=cfg().get("must_send_days", 21))).strftime("%Y-%m-%d")
    urgent = (now() + timedelta(days=8)).strftime("%Y-%m-%d")   # deadline within ~a week: earliest deadline first, before fit
    if d <= urgent: return (0, d, r.get("priority") or "9", r.get("added_at", ""))
    return (1 if d <= soon else 2, r.get("priority") or "9", d, r.get("added_at", ""))

def openalex_papers(name, uni, k=4):
    """Recent papers by this professor, credited to their current university, ranked by overlap with my areas."""
    toks = uni_tokens(uni)
    cands = get_json("https://api.openalex.org/authors?per_page=10&search="+urllib.parse.quote(name))["results"]
    def insts(a):
        s = [i["display_name"] for i in (a.get("last_known_institutions") or [])]
        s += [x["institution"]["display_name"] for x in (a.get("affiliations") or []) if x.get("institution")]
        return s
    good = [a for a in cands if any(inst_match(i, toks) for i in insts(a))]
    if not good: return []
    a = max(good, key=lambda a: a.get("works_count", 0)); aid = a["id"].rsplit("/",1)[-1]
    ws = get_json(f"https://api.openalex.org/works?per_page=25&sort=publication_date:desc"
                  f"&filter=author.id:{aid},from_publication_date:{date.today().year-3}-01-01")["results"]
    seen, scored = set(), []
    for n, w in enumerate(ws):
        mine = [x for x in w.get("authorships", []) if ((x.get("author") or {}).get("id") or "").endswith(aid)]
        ins = [i.get("display_name") or "" for x in mine for i in (x.get("institutions") or [])]
        if ins and not any(inst_match(i, toks) for i in ins): continue
        t = html.unescape(w.get("title") or "")
        if not t or t.lower() in seen or w.get("type") in ("erratum","paratext","peer-review"): continue
        seen.add(t.lower())
        ab = ""
        if w.get("abstract_inverted_index"):
            pos = {p:tok for tok,ps in w["abstract_inverted_index"].items() for p in ps}
            ab = " ".join(pos[i] for i in sorted(pos))[:400]
        rel = len(REL.findall(t + " " + ab))
        if rel == 0: continue
        src = ((w.get("primary_location") or {}).get("source") or {}).get("display_name") or ""
        scored.append((-rel, n, f'- "{t}" ({w.get("publication_year")}, {src})' + (f"\n  Abstract: {ab}" if ab else "")))
    return [x[2] for x in sorted(scored)[:k]]

# ---------------- research (no LLM) ----------------
def by_urgency(rows):
    dl = deadlines(); today = now().strftime("%Y-%m-%d")
    return sorted(rows, key=lambda r: order_key(r, dl, today))

def research(limit=20):
    k = 0
    for r in by_urgency(load()):
        if r["status"] != "new" or k >= limit: continue
        txt = ""
        if r["homepage"].startswith("http"):
            try:
                req = urllib.request.Request(r["homepage"], headers={"User-Agent":"Mozilla/5.0"})
                txt = strip(urllib.request.urlopen(req, timeout=20, context=ssl.create_default_context()).read().decode("utf-8","ignore"))
            except Exception: txt = ""
        kw = re.compile(r"(research|interest|lab|recent|news|publication|paper|accepted|student|recruit|PhD|prospective)", re.I)
        sents = re.split(r"(?<=[.!?])\s+", txt)
        snippet = " ".join([s for s in sents if kw.search(s)] or sents)[:1800]
        try: papers = openalex_papers(r["name"], r["university"])
        except Exception as e: papers = []; log(f"  openalex failed for {r['name']}: {e}")
        open(f"research/{r['id']}.txt","w").write(
            f"Focus (directory): {r['research_focus']}\nRecruiting: {r['recruiting']}\n"
            f"Recent paper (directory): {r['recent_relevant_paper']}\nNotes: {r['notes']}\n"
            f"RECENT PAPERS (OpenAlex, verified author+university):\n" + ("\n".join(papers) or "none found") +
            f"\nHOMEPAGE TEXT:\n{snippet}\n")
        update_row(r["id"], status="researched"); k += 1
        log(f"researched {r['name']} ({r['university']}): {len(papers)} papers"); time.sleep(1)
    return k

# ---------------- LLM + token ledger ----------------
# $ per million tokens: input, output, cache read, cache write. Web search: $10 per 1,000 searches.
PRICES = {"claude-opus-5-5": (4, 20, 0.20, 5.0), "claude-sonnet-5-5": (2, 10, 0.10, 2.5), "claude-haiku-5-5": (0.10, 0.50, 0.01, 0.125)}
def cost_of(model, u):
    p = PRICES.get(model, PRICES["claude-opus-5-5"])
    return (u.get("input_tokens",0)*p[0] + u.get("output_tokens",0)*p[1] + u.get("cache_read_input_tokens",0)*p[2]
            + u.get("cache_creation_input_tokens",0)*p[3]) / 1e6 + ((u.get("server_tool_use") or {}).get("web_search_requests",0)) * 0.01
def record_usage(kind, model, u):
    """Add one API call's usage to usage.json (per day, per kind: chat / drafts / email lookup)."""
    with LOCK:
        try: led = json.load(open("usage.json"))
        except Exception: led = {}
        day = led.setdefault(now().strftime("%Y-%m-%d"), {}); k = day.setdefault(kind, {"calls":0,"in":0,"out":0,"cache_read":0,"cache_write":0,"searches":0,"cost":0.0})
        k["calls"] += 1; k["in"] += u.get("input_tokens",0); k["out"] += u.get("output_tokens",0)
        k["cache_read"] += u.get("cache_read_input_tokens",0); k["cache_write"] += u.get("cache_creation_input_tokens",0)
        k["searches"] += (u.get("server_tool_use") or {}).get("web_search_requests",0); k["cost"] = round(k["cost"] + cost_of(model, u), 6)
        json.dump(led, open("usage.json","w"), indent=1)

KEY_NAMES = ["ANTHROPIC_API_KEY", "ANTHROPIC_API_KEY_2"]
def api_keys():
    return [(n, secret(n)) for n in KEY_NAMES if secret(n)]

def _account_exhausted(code, text):
    """True when this key can't be used right now (rate limit, no credit, spend limit), so the other key should be tried."""
    t = text.lower()
    return code in (402, 429) or (code in (400, 403) and any(w in t for w in ("credit balance", "billing", "spend limit", "usage limit", "quota")))

def anthropic_open(body, timeout=180, extra_headers=None):
    """POST /v1/messages with automatic failover: start with the active key; if its account is out of
    limit or credit, switch to the other key and retry. Returns the open HTTP response."""
    keys = api_keys()
    if not keys: raise RuntimeError("no Claude API key saved")
    active = state().get("active_key", KEY_NAMES[0])
    keys.sort(key=lambda k: k[0] != active)
    last = None
    for name, key in keys:
        hd = {"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json", **(extra_headers or {})}
        req = urllib.request.Request("https://api.anthropic.com/v1/messages", data=json.dumps(body).encode(), headers=hd)
        try:
            resp = urllib.request.urlopen(req, timeout=timeout)
            if name != active: set_state(active_key=name); log(f"switched to {'account 2' if name.endswith('_2') else 'account 1'} API key")
            return resp
        except urllib.error.HTTPError as e:
            text = e.read().decode("utf-8", "ignore"); last = (e.code, text)
            if _account_exhausted(e.code, text) and len(keys) > 1:
                log(f"{'account 2' if name.endswith('_2') else 'account 1'} key unavailable ({e.code}): trying the other key"); continue
            raise RuntimeError(f"API error {e.code}: {text[:300]}")
    raise RuntimeError(f"all API keys are out of limit or credit (last error {last[0]}): {last[1][:200]}")

def llm_raw(body, kind="drafts"):
    if not cfg().get("agent_llm", True): raise RuntimeError("agent_llm is off: the agent only sends; research, drafts and lookups are done in Claude Code")
    j = json.load(anthropic_open(body, timeout=180))
    try: record_usage(kind, body.get("model",""), j.get("usage") or {})
    except Exception: pass
    return j

def llm(prompt):
    c = cfg(); p = c["provider"]; m = c["models"][p]
    if p == "anthropic":
        j = llm_raw({"model":m,"max_tokens":4000,"output_config":{"effort":"low"},
                     "messages":[{"role":"user","content":prompt}]})
        if j.get("stop_reason") == "refusal": raise RuntimeError("model declined")
        return "".join(b.get("text","") for b in j["content"] if b.get("type")=="text")
    if p == "openai":
        req = urllib.request.Request("https://api.openai.com/v1/chat/completions",
            data=json.dumps({"model":m,"max_tokens":700,"messages":[{"role":"user","content":prompt}]}).encode(),
            headers={"Authorization":"Bearer "+secret("OPENAI_API_KEY"),"Content-Type":"application/json"})
        return json.load(urllib.request.urlopen(req, timeout=90))["choices"][0]["message"]["content"]
    req = urllib.request.Request(f"https://generativelanguage.googleapis.com/v1beta/models/{m}:generateContent?key="+secret("GEMINI_API_KEY"),
        data=json.dumps({"contents":[{"parts":[{"text":prompt}]}],"generationConfig":{"maxOutputTokens":700}}).encode(),
        headers={"Content-Type":"application/json"})
    return json.load(urllib.request.urlopen(req, timeout=90))["candidates"][0]["content"]["parts"][0]["text"]

def llm_ready():
    p = cfg()["provider"]
    if p == "anthropic": return bool(api_keys())
    return bool(secret({"openai":"OPENAI_API_KEY"}.get(p,"GEMINI_API_KEY")))

# ---------------- daily lead discovery ----------------
MED_Q = ('"medical image" OR "medical imaging" OR segmentation OR radiology OR interpretability OR explainable '
         'OR "vision transformer" OR "model editing" OR "clinical natural language"')
def topic_q():
    i = cfg().get("interests", {}); q = i.get("discover_query") or MED_Q
    return f"({q}) OR ({MED_Q})" if i.get("include_medical_in_discovery") else q

def institution(uni):
    cache = state().get("institutions", {})
    if uni in cache: return cache[uni]
    name = re.sub(r"\(.*?\)", "", tzmap()["aliases"].get(uni, uni)).strip()
    cc = "AU" if tz_for("", uni).startswith("Australia") else "US"
    res = get_json("https://api.openalex.org/institutions?per_page=3&select=id,display_name,homepage_url"
                   f"&filter=country_code:{cc}&search=" + urllib.parse.quote(name))["results"]
    if not res: return None
    i = res[0]; dom = urllib.parse.urlparse(i.get("homepage_url") or "").netloc.lower()
    if dom.startswith("www."): dom = dom[4:]
    info = {"id": i["id"].rsplit("/",1)[-1], "name": i["display_name"], "domain": dom}
    cache[uni] = info; set_state(institutions=cache); return info

def area_for(text):
    t = text.lower()
    if re.search(r"theor|generaliz|optimi|sample complexity|kernel|identifiab|causal|statistical learning|in-context", t): return "ML theory/foundations"
    if re.search(r"medic|clinic|radiol|patholog|imaging|health", t): return "medical imaging"
    if re.search(r"interpret|explain|editing", t): return "interpretability/model editing"
    if re.search(r"language|nlp|text", t): return "NLP/health NLP"
    if re.search(r"vision|image|visual", t): return "computer vision"
    return "AI for health"

FIT = re.compile(r"image|imaging|vision|segment|neural network|deep learning|machine learning|language|interpretab|"
                 r"explainab|radiomic|computer-aided|artificial intelligence|transformer|learning|optimization|"
                 r"statistical|causal|robust|adversarial|generaliz|kernel|bayesian|reinforcement|representation", re.I)
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
def find_email(name, uni, domain):
    """One small Claude call with server-side web search. Accepts only an email on the university's own domain,
    seen on a page that actually appeared in the search results."""
    if not api_keys() or not cfg().get("agent_llm", True): return None
    prompt = (f"Find the official university email address of {name}, a faculty member at {uni} (website: {domain}).\n"
              f"Search the web and look at the official faculty profile, department directory or the professor's own homepage.\n"
              f"Rules: report an email only if a page actually shows it (decode forms like 'name [at] uni [dot] edu'). "
              f"Never construct an email from a naming pattern. If unsure, leave email empty.\n"
              f'Answer with ONLY this JSON: {{"email": "", "source_url": "", "homepage": "", "title": "", "department": ""}}')
    msgs = [{"role":"user","content":prompt}]; urls = set(); text = ""
    for _ in range(3):
        j = llm_raw({"model": cfg()["models"]["anthropic"], "max_tokens": 3000, "output_config":{"effort":"low"},
                     "tools":[{"type":"web_search_20250305","name":"web_search","max_uses":4}], "messages": msgs}, kind="email lookup")
        for b in j.get("content", []):
            if b.get("type") == "web_search_tool_result" and isinstance(b.get("content"), list):
                urls |= {x.get("url","") for x in b["content"]}
            if b.get("type") == "text": text += b.get("text","")
        if j.get("stop_reason") != "pause_turn": break
        msgs = [msgs[0], {"role":"assistant","content":j["content"]}]
    m = re.search(r"\{.*\}", text, re.S)
    if not m: return None
    try: d = json.loads(m.group(0))
    except Exception: return None
    em = (d.get("email") or "").strip().lower(); src = d.get("source_url") or ""
    parts = domain.split(".")
    base = ".".join(parts[-3:]) if domain.endswith(".edu.au") else ".".join(parts[-2:])
    edom = em.split("@")[-1] if "@" in em else ""
    sdom = urllib.parse.urlparse(src).netloc.lower()
    ok = bool(EMAIL_RE.fullmatch(em)) and (edom.endswith(base) or (sdom.endswith(base) and edom.endswith((".edu",".edu.au"))))
    seen = any(src and (src.rstrip("/") in u or u.rstrip("/") in src) for u in urls if u)
    d["email"] = em if ok and seen else ""
    d["source_url"] = src if seen else ""
    return d

# ---------------- application deadlines (per university) ----------------
DEADLINES = "deadlines.json"
def deadlines():
    try: return json.load(open(DEADLINES))
    except Exception: return {}

def deadline_of(r, dl=None):
    """YYYY-MM-DD or '' for a tracker row (by university)."""
    return ((dl if dl is not None else deadlines()).get(r["university"]) or {}).get("deadline", "")

def find_deadline(uni, country):
    """One small Claude call with web search: the Fall 2027 PhD application deadline (Australia: 2027 scholarship round)."""
    if not api_keys() or not cfg().get("agent_llm", True): return None
    ask = ("the application deadline for the Fall 2027 PhD program in Computer Science (or the closest computing / AI program)"
           if country == "USA" else "the closing date of the next scholarship round (e.g. RTP) for a 2027 PhD start in Computer Science / IT")
    prompt = (f"Find {ask} at {uni}. Use web search and prefer the university's own admissions pages.\n"
              f"If several dates exist, give the one that matters for funded PhD admission (priority / scholarship consideration).\n"
              f'Answer with ONLY this JSON: {{"deadline": "YYYY-MM-DD or empty if unknown", "program": "", "source_url": "", "note": ""}}')
    msgs = [{"role": "user", "content": prompt}]; urls = set(); text = ""
    for _ in range(3):
        j = llm_raw({"model": cfg()["models"]["anthropic"], "max_tokens": 3000, "output_config": {"effort": "low"},
                     "tools": [{"type": "web_search_20250305", "name": "web_search", "max_uses": 3}], "messages": msgs}, kind="deadline lookup")
        for b in j.get("content", []):
            if b.get("type") == "web_search_tool_result" and isinstance(b.get("content"), list): urls |= {x.get("url", "") for x in b["content"]}
            if b.get("type") == "text": text += b.get("text", "")
        if j.get("stop_reason") != "pause_turn": break
        msgs = [msgs[0], {"role": "assistant", "content": j["content"]}]
    mm = re.search(r"\{.*\}", text, re.S)
    if not mm: return {"deadline": "", "note": "not found"}
    try: d = json.loads(mm.group(0))
    except Exception: return {"deadline": "", "note": "not found"}
    src = d.get("source_url") or ""; dl = (d.get("deadline") or "").strip()
    seen = any(src and (src.rstrip("/") in u or u.rstrip("/") in src) for u in urls if u)
    if not re.fullmatch(r"20\d\d-\d\d-\d\d", dl) or not seen: dl = ""
    return {"deadline": dl, "program": d.get("program", ""), "source_url": src if seen else "", "note": d.get("note", ""), "checked": stamp()}

def update_deadlines(limit=200):
    """Look up deadlines for universities in the tracker that don't have one yet (or were checked over 30 days ago)."""
    dl = deadlines(); unis = {}
    for r in load():
        if r["status"] != "skip": unis.setdefault(r["university"], r["country"])
    old = (now() - timedelta(days=30)).strftime("%Y-%m-%d"); n = 0
    for uni, country in unis.items():
        if n >= limit: break
        if uni in dl and (dl[uni].get("deadline") or dl[uni].get("checked", "") >= old): continue
        try: info = find_deadline(uni, country)
        except Exception as e: log(f"deadline lookup failed for {uni}: {e}"); continue
        if info is None: log("deadline lookup skipped: no Claude key"); break
        dl[uni] = info; n += 1
        json.dump(dl, open(DEADLINES, "w"), indent=1, sort_keys=True)
        log(f"deadline {uni}: {info.get('deadline') or 'not found'}")
    return n

def discover(unis_per_day=None, max_new=None, emails=True, unis=None):
    """Daily: find new faculty at target universities (OpenAlex, free) and their official emails (web search)."""
    from collections import Counter
    c = cfg()["discover"]; unis_per_day = unis_per_day or c["universities_per_day"]; max_new = max_new or c["max_new_per_day"]
    t = tzmap(); exclude = set(c.get("exclude_universities", []))
    allunis = [u for z, us in t["tz"].items() for u in us if u not in exclude]
    st = state(); idx = st.get("discover_idx", 0); seen = set(st.get("discover_seen", []))
    pick = unis or [allunis[(idx + i) % len(allunis)] for i in range(unis_per_day)]
    if not unis: set_state(discover_idx=(idx + unis_per_day) % len(allunis))
    known = {" ".join(norm_name(r["name"])) for r in load()}
    since = (date.today() - timedelta(days=540)).isoformat(); added = 0
    for uni in pick:
        if added >= max_new: break
        try:
            inst = institution(uni)
            if not inst: log(f"discover: {uni} not found in OpenAlex"); continue
            ws = get_json(f"https://api.openalex.org/works?per_page=100&select=id,title,authorships"
                          f"&filter=institutions.id:{inst['id']},from_publication_date:{since}&search=" + urllib.parse.quote(topic_q()))["results"]
        except OpenAlexBudget as e: log(f"discover: stopped, {e}"); break
        except Exception as e: log(f"discover: {uni} failed: {e}"); continue
        last = Counter(); paper = {}
        for w in ws:
            for a in w.get("authorships", []):
                aid = ((a.get("author") or {}).get("id") or "").rsplit("/",1)[-1]
                if a.get("author_position") == "last" and aid and any((i.get("id") or "").endswith(inst["id"]) for i in a.get("institutions") or []):
                    last[aid] += 1; paper.setdefault(aid, w.get("title") or "")
        cands = [a for a, _ in last.most_common(25) if a not in seen]
        if not cands: continue
        try:
            au = get_json("https://api.openalex.org/authors?per_page=50&select=id,display_name,summary_stats,last_known_institutions,topics"
                          "&filter=openalex_id:" + "|".join(cands))["results"]
        except Exception as e: log(f"discover: author lookup failed: {e}"); continue
        found = 0
        for a in sorted(au, key=lambda a: -last[a["id"].rsplit("/",1)[-1]]):
            aid = a["id"].rsplit("/",1)[-1]
            if found >= c["max_per_university"] or added >= max_new: break
            seen.add(aid)
            if (a.get("summary_stats") or {}).get("h_index", 0) < c["min_h_index"]: continue
            if not any((i.get("id") or "").endswith(inst["id"]) for i in a.get("last_known_institutions") or []): continue
            nm = a["display_name"]
            if " ".join(norm_name(nm)) in known: continue
            topics = ", ".join(x["display_name"] for x in (a.get("topics") or [])[:2])
            tops = " ".join(x["display_name"] for x in (a.get("topics") or [])[:4])
            if not FIT.search(tops): continue
            pri = fit_priority(tops + " " + paper.get(aid, ""))
            if pri == "3" and not cfg().get("interests", {}).get("include_medical_in_discovery"): continue
            try: info = (find_email(nm, uni, inst["domain"]) if emails else None) or {}
            except Exception as e: info = {}; log(f"  email search failed for {nm}: {e}")
            country = "Australia" if tz_for("", uni).startswith("Australia") else "USA"
            r = {"id": mkid(nm, uni), "status": "new" if info.get("email") else "needs_email", "priority": pri, "tier": "Discovered",
                 "country": country, "university": uni, "tz": tz_for(country, uni), "name": nm,
                 "title": info.get("title") or "Faculty", "email": info.get("email",""),
                 "homepage": info.get("homepage") or info.get("source_url",""),
                 "research_focus": topics, "match_area": area_for(topics + " " + paper.get(aid,"")), "recruiting": "unknown",
                 "recent_relevant_paper": paper.get(aid,""),
                 "notes": f"email seen at {info.get('source_url','')}" if info.get("email") else "",
                 "added_at": stamp(), "source": "daily discovery"}
            with LOCK:
                rows = load()
                if any(x["id"] == r["id"] or (r["email"] and x["email"].lower() == r["email"]) for x in rows): continue
                rows.append(r); save(rows)
            known.add(" ".join(norm_name(nm))); added += 1; found += 1
            log(f"new lead: {nm} ({uni}) - " + (f"email {r['email']}" if r["email"] else "email not found yet"))
    set_state(discover_seen=sorted(seen)[-5000:])
    log(f"discover: {added} new leads from {', '.join(pick)}"); return added

def reprioritize():
    """Re-score every lead from its research (theory first, medical last). Returns how many changed."""
    n = 0
    for r in load():
        p = fit_priority(fit_text(r))
        if r["priority"] != p: update_row(r["id"], priority=p); n += 1
    log(f"re-scored fit for {n} professors (1 theory, 2 ML, 3 medical)"); return n

# ---------------- drafting ----------------
PROMPT = """Write a short cold email from a PhD applicant to Professor {name} ({title}, {university}, {country}).
It must read as if the applicant personally read the professor's work. Follow every rule.

RULES
- Plain text, 90-140 words, 3 short paragraphs. Start exactly with "Dear Professor {last},". Do NOT write a sign-off or signature.
- Write simply, like a polite, confident student. No jargon, no unexplained acronyms. A busy professor should get it in one read.
- Paragraph 1 (why I am writing, 1-2 sentences): my full name and my most recent degree (both from APPLICANT PROFILE),
  and that I am applying for a {intake} PhD and hope to join their group.
- Paragraph 2 (why them, 2 sentences): ONE recent paper of theirs, quoted by its exact title. Take the title from RECENT PAPERS
  (verified); use the directory paper only if RECENT PAPERS says "none found". Say what idea in it caught my interest in plain
  words, and how it connects to my best-matching result from APPLICANT PROFILE. Use at most ONE number in the whole email.
  Never praise ("impressive", "inspiring").
- Paragraph 3: one direct question. {ask} Say my CV is attached.
- Fit: follow "What I want to work on" in APPLICANT PROFILE. If the professor works on theory or general ML (not medicine),
  frame my evidence conceptually, using the "How to pitch it" notes in APPLICANT PROFILE. Mention applied domains only as where I tested ideas. Say I want to understand why models
  work or fail. Never claim theory results I do not have.
- Describe my roles and collaborations exactly as APPLICANT PROFILE states them; never upgrade a title or affiliation.
- Only state facts present below. If no paper is listed, refer to their stated research focus instead and output PAPER_USED: NONE.
- Banned: "I hope this email finds you well", "I am writing to express", "esteemed", "renowned", "passionate", "delve", "cutting-edge",
  "groundbreaking", "fascinated", "align perfectly", "leverage", "furthermore", "moreover", "research assistant", em dashes,
  exclamation marks, GPA.
- Subject: specific, under 10 words, e.g. "Prospective PhD student ({intake}): <their topic>". No em dashes. Follow any subject rule in Notes.

OUTPUT FORMAT (exactly):
PAPER_USED: <exact title you referenced, or NONE>
SUBJECT: <subject>
BODY:
<body>

APPLICANT PROFILE:
{profile}

PROFESSOR DATA (may be noisy; use only what is clearly stated):
{research}
"""
ASK = {"USA": "Ask whether they expect to take a new PhD student for Fall 2027.",
       "Australia": "Ask whether they would consider supervising a PhD (or MPhil) for a 2027 start with a scholarship such as RTP."}
BANNED = (r"(hope this (e-?mail|message) finds|writing to express|esteemed|renowned|passionat|delve|cutting-edge|groundbreaking|"
          r"fascinat|align(s|ed)? perfectly|leverag|furthermore|moreover|—|!|\bc?gpa\b|\[|\]|deeply (impressed|inspired)|truly|research assistant)")
WORDS = (80, 155)

def profile_brief(): return re.sub(r"\n{2,}", "\n", open("PROFILE.md").read().split("## Email rules")[0])

def check(body, subj, paper, research_txt, last):
    bad = []; n = len(body.split())
    if not WORDS[0] <= n <= WORDS[1]: bad.append(f"length {n} words (need 90-140)")
    first = body.split("\n", 1)[0]
    if not (first.startswith(("Dear Professor ", "Dear Dr ")) and first.endswith(",") and last in first): bad.append(f'must start with "Dear Professor {last}," (or "Dear Dr {last}," for lecturers)')
    for t, pat in ((body, BANNED), (subj, BANNED.replace(r"|\[|\]", ""))):   # brackets allowed in subjects (some professors require them)
        m = re.search(pat, t, re.I)
        if m: bad.append(f'banned phrase "{m.group(0)}"')
    if paper and paper.upper() != "NONE":
        if paper.lower()[:40] not in research_txt.lower(): bad.append("PAPER_USED is not in the professor data (invented?)")
        if paper.lower()[:25] not in body.lower(): bad.append("the paper title must appear in the body")
    for q in re.findall(r'["“]([^"”]{12,})["”]', body):              # every quoted title must exist in the data, word for word
        if q.lower().strip(" .,")[:60] not in research_txt.lower():
            bad.append(f'quoted title not found in the professor data (invented?): "{q[:60]}"')
    if re.search(r"best regards|sincerely|warm regards", body, re.I): bad.append("do not add a sign-off")
    return bad

def signature():
    lines = cfg().get("signature") or [cfg().get("sender_name", "")]
    return "\n\nBest regards,\n" + "\n".join(lines) + "\n"

def with_links(text):
    """Every email carries the GitHub link (added after the Scholar line, or at the end) even if the draft predates it."""
    url = cfg().get("github_url", "")
    if not url or url in text: return text
    GITHUB_LINE = "GitHub: " + url
    m = re.search(r"^Google Scholar: .*$", text, re.M)
    if m: return text[:m.end()] + "\n" + GITHUB_LINE + text[m.end():]
    return text.rstrip() + "\n" + GITHUB_LINE + "\n"

def draft_one(r, extra=""):
    p = f"research/{r['id']}.txt"
    res = open(p).read() if os.path.exists(p) else r["research_focus"]
    last = r["name"].split()[-1]; intake = "Fall 2027" if r["country"]=="USA" else "2027"
    prompt = PROMPT.format(name=r["name"], title=r["title"], university=r["university"], country=r["country"], last=last,
                           intake=intake, ask=ASK[r["country"]], profile=profile_brief(), research=res)
    if extra: prompt += f"\nEXTRA INSTRUCTIONS FROM THE APPLICANT (follow them, but keep every rule above):\n{extra}\n"
    fb = ""; problems = ["bad format"]
    for _ in range(2):
        out = llm(prompt + fb)
        m = re.search(r"PAPER_USED:\s*(.+?)\s*\nSUBJECT:\s*(.+?)\s*\nBODY:\s*\n(.*)", out, re.S)
        if not m: fb = "\n\nYour last answer broke the OUTPUT FORMAT. Follow it exactly."; continue
        paper, subj, body = m.group(1).strip().strip('"'), m.group(2).strip(), m.group(3).strip()
        problems = check(body, subj, paper, res, last)
        if not problems: break
        fb = "\n\nYour previous draft had these problems, fix all of them:\n- " + "\n- ".join(problems) + "\nPrevious draft:\n" + out
    if problems == ["bad format"]: log(f"draft failed (format) for {r['name']}"); return False
    open(f"drafts/{r['id']}.txt","w").write(body + signature())
    auto = not problems and state().get("auto_approve")
    update_row(r["id"], subject=subj, paper_used=paper, quality="ok" if not problems else "CHECK: "+"; ".join(problems),
               status="approved" if auto else "drafted", drafted_at=stamp())
    log(f"drafted {r['name']} ({'ok' if not problems else 'needs a look'})"); return True

def draft(limit=20, force=False):
    if not llm_ready(): log("draft skipped: no LLM API key saved"); return 0
    k = 0; res = cc_reserved()
    for r in by_urgency(load()):
        if k >= limit: break
        if r["status"]!="researched" and not (force and r["status"]=="drafted"): continue
        if r["id"] in res: continue                      # Claude Code is writing this one (reserved < 24 h ago)
        try:
            if draft_one(r): k += 1
        except Exception as e: log(f"LLM error for {r['name']}: {e}"); break
    return k

# ---------------- drafting by Claude Code (no API tokens) ----------------
def cc_reserved(hours=24):
    """Professors a Claude Code session took in the last `hours` hours (shared through GitHub, so the API skips them)."""
    cut = (now() - timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M")
    return {k for k, v in (state().get("cc_reserved") or {}).items() if v >= cut}
def export_batch(n=10, path="drafting/batch.json"):
    """Write the next n professors (nearest deadline first) with everything needed to write their email, and print it compactly."""
    os.makedirs("drafting", exist_ok=True); out = []
    for r in by_urgency([r for r in load() if r["status"] == "researched"])[:n]:
        res = open(f"research/{r['id']}.txt").read() if os.path.exists(f"research/{r['id']}.txt") else ""
        papers = (re.search(r"RECENT PAPERS.*?\n(.*?)\nHOMEPAGE TEXT", res, re.S) or [None, ""])[1].strip()
        out.append({"id": r["id"], "name": r["name"], "title": r["title"], "university": r["university"], "country": r["country"],
                    "deadline": deadline_of(r), "focus": r["research_focus"], "recruiting": r["recruiting"], "notes": r["notes"],
                    "directory_paper": r["recent_relevant_paper"], "papers": papers[:1400], "subject": "", "body": "", "paper_used": ""})
    json.dump(out, open(path, "w"), indent=1, ensure_ascii=False)
    keep = {k: v for k, v in (state().get("cc_reserved") or {}).items() if k in cc_reserved()}
    keep.update({x["id"]: stamp() for x in out}); set_state(cc_reserved=keep); SY.sync("Claude Code reserves a drafting batch")
    for x in out:
        short = re.sub(r"(  Abstract: .{170}).*", r"\1…", x["papers"]) if x["papers"] else "directory paper: " + x["directory_paper"]
        print(f"### {x['id']} | {x['name']} | {x['university']}, {x['country']} | dl {x['deadline'] or '?'}\n"
              f"focus: {x['focus'][:120]} | rec: {x['recruiting'][:80]} | notes: {x['notes'][:120]}\n{short}\n")
    print(f"{len(out)} exported to {path}")

def import_batch(path="drafting/batch.json"):
    """Check and save the drafts written into the batch file. Drafts that fail the check are saved as 'needs a look'."""
    auto = state().get("auto_approve"); ok = bad = 0
    for x in json.load(open(path)):
        if not x.get("body"): continue
        r = next((y for y in load() if y["id"] == x["id"]), None)
        if not r or not (r["status"] == "researched" or (r["status"] == "drafted" and r["last_note"] == "drafted in Claude Code")):
            print("skip", x["id"], "(already drafted elsewhere or no longer waiting)"); continue
        res = open(f"research/{r['id']}.txt").read() if os.path.exists(f"research/{r['id']}.txt") else r["research_focus"]
        body = x["body"].strip().split("\n\nBest regards")[0].strip()
        problems = check(body, x["subject"], x.get("paper_used") or "NONE", res + " " + r["recent_relevant_paper"], r["name"].split()[-1])
        open(f"drafts/{r['id']}.txt", "w").write(body + signature())
        update_row(r["id"], subject=x["subject"].strip(), paper_used=x.get("paper_used", ""), drafted_at=stamp(),
                   quality="ok" if not problems else "CHECK: " + "; ".join(problems),
                   status="approved" if (auto and not problems) else "drafted", last_note="drafted in Claude Code")
        if problems: bad += 1; print("NEEDS A LOOK", r["name"], problems)
        else: ok += 1
    res = {k: v for k, v in (state().get("cc_reserved") or {}).items() if k not in {x["id"] for x in json.load(open(path))}}
    set_state(cc_reserved=res)
    log(f"Claude Code drafts imported: {ok} passed, {bad} need a look"); SY.sync("drafts written in Claude Code")

def review():
    for r in load():
        if r["status"]!="drafted": continue
        p = f"drafts/{r['id']}.txt"
        print("\n"+"="*72+f"\nTO: {r['name']} <{r['email']}> | {r['university']}\nQUALITY: {r['quality']}\nSUBJECT: {r['subject']}\n"+"-"*72)
        print(open(p).read())
        c = input("[a]pprove [e]dit [s]kip [n]ext [q]uit > ").strip().lower()
        if c=="q": break
        if c=="e": subprocess.call([os.environ.get("EDITOR","nano"), p]); c = input("approve now? [a/n] ").strip().lower()
        if c=="a": update_row(r["id"], status="approved")
        elif c=="s": update_row(r["id"], status="skip")

# ---------------- timing ----------------
def blacked_out(country, d):
    return any(a <= d.isoformat() <= b for a, b in cfg()["blackout"].get(country, []))
def hm(s): return datetime.strptime(s, "%H:%M").time()

def rush(r, dl=None):
    """Deadline within deadline_rush.days: email as soon as possible (any day, wide local hours)."""
    c = cfg().get("deadline_rush") or {}
    if not c.get("on"): return False
    d = send_by(r, dl); today = now().strftime("%Y-%m-%d")
    return bool(d) and today <= d <= (now() + timedelta(days=c.get("days", 3))).strftime("%Y-%m-%d")

def in_window(r, t=None):
    w = cfg()["send_window"]; t = (t or now()).astimezone(ZoneInfo(r["tz"] or tz_for(r["country"], r["university"])))
    if rush(r):
        c = cfg()["deadline_rush"]
        return c["local_start"] <= t.strftime("%H:%M") < c["local_end"] and not blacked_out(r["country"], t.date())
    return t.weekday() in w["days"] and w["start"] <= t.strftime("%H:%M") < w["end"] and not blacked_out(r["country"], t.date())

# ---------------- daily limits: automatic ramp-up + spam protection ----------------
def caps(d=None):
    """Today's limits per country. With the ramp on, the total grows by week (e.g. 10 -> 20 -> 35), split ~70% USA / 30% Australia.
    The bounce guard can hold it at a lower level (state 'ramp_hold')."""
    c = cfg(); r = c.get("ramp") or {}
    if not r.get("on"): return c["daily_cap_by_country"]
    days = ((d or now().date()) - date.fromisoformat(r["start"])).days
    total = r["steps"][0][1]
    for after, n in r["steps"]:
        if days >= after: total = n
    hold = state().get("ramp_hold")
    if hold: total = min(total, int(hold))
    us = round(total * r.get("usa_share", 0.7))
    return {"USA": us, "Australia": total - us}

def ramp_info():
    c = cfg(); r = c.get("ramp") or {}; t = caps()
    return {"on": bool(r.get("on")), "today": sum(t.values()), "caps_today": t, "steps": r.get("steps", []), "start": r.get("start", ""),
            "held_at": state().get("ramp_hold"), "per_university": c.get("max_per_university_per_day", 2)}

def bounce_guard():
    """3 bounces in 7 days: stop growing the daily limit. 5 bounces: pause auto-send. Protects the Gmail account's reputation."""
    week = (now() - timedelta(days=7)).strftime("%Y-%m-%d")
    n = sum(1 for r in load() if r["status"] == "bounced" and (r["last_note"] or r["sent_at"])[:10] >= week)
    st = state()
    if n >= 5 and st.get("autosend"):
        set_state(autosend=False, autosend_stopped=f"{stamp()}: {n} emails bounced this week. Paused to protect your Gmail. Fix the addresses in Replies, then turn auto-send back on.")
        log(f"bounce guard: {n} bounces in 7 days, auto-send paused")
    elif n >= 3 and not st.get("ramp_hold"):
        set_state(ramp_hold=sum(caps().values())); log(f"bounce guard: {n} bounces in 7 days, daily limit held at {sum(caps().values())}")
    return n

def sent_today(rows, country):
    t = now().strftime("%Y-%m-%d")
    return sum(r["sent_at"].startswith(t) and r["country"]==country for r in rows)

def schedule_rows(days=35):
    """Expected send time for every professor in the queue (approved first, then not-yet-approved), honouring windows and caps."""
    c = cfg(); w = c["send_window"]; rows = load(); t0 = now(); per_uni = c.get("max_per_university_per_day", 2); capc = {}
    queue = [r for r in rows if r["status"] in ("approved","drafted","researched","new")]
    dl = deadlines(); today = now().strftime("%Y-%m-%d")
    urg = lambda r: deadline_of(r, dl) if deadline_of(r, dl) >= today else "9999"
    queue.sort(key=lambda r: (r["status"]!="approved",) + order_key(r, dl, today))
    used = {}
    for r in rows:
        if r["sent_at"]:
            used[(r["country"], r["sent_at"][:10])] = used.get((r["country"], r["sent_at"][:10]), 0) + 1
            used[(r["university"], r["sent_at"][:10])] = used.get((r["university"], r["sent_at"][:10]), 0) + 1
    wins = []
    for z in {r["tz"] for r in queue}:
        tz = ZoneInfo(z); d0 = t0.astimezone(tz).date()
        for i in range(days):
            d = d0 + timedelta(days=i)
            if d.weekday() not in w["days"]: continue
            s = datetime.combine(d, hm(w["start"]), tz); e = datetime.combine(d, hm(w["end"]), tz)
            if e <= t0: continue
            wins.append((max(s, t0).astimezone(HOME), e.astimezone(HOME), z, d))
    wins.sort()
    out = {}; left = list(queue); gap = sum(c["gap_minutes"]) / 2
    rc = c.get("deadline_rush") or {}; t = t0; per = {}
    for r in [r for r in queue if r["status"] == "approved" and rush(r, dl)]:       # deadline rush: as soon as possible
        tz = ZoneInfo(r["tz"]); day = None; u = t
        for _ in range(200):
            lt = u.astimezone(tz)
            if rc["local_start"] <= lt.strftime("%H:%M") < rc["local_end"] and per.get((r["university"], lt.date()), 0) < rc.get("per_university_per_day", 6):
                day = lt.date(); break
            u += timedelta(minutes=30)
        if day is None or send_by(r, dl) < u.astimezone(tz).strftime("%Y-%m-%d"): continue
        per[(r["university"], day)] = per.get((r["university"], day), 0) + 1
        out[r["id"]] = u; left.remove(r)
        if u == t: t += timedelta(minutes=gap)
    for s, e, z, d in wins:
        k = 0
        for r in list(left):
            if r["tz"] != z or blacked_out(r["country"], d): continue
            if r.get("followup_at") and e.strftime("%Y-%m-%d %H:%M") <= r["followup_at"]: continue   # held until a set Dhaka time
            day = s.strftime("%Y-%m-%d"); key, ukey = (r["country"], day), (r["university"], day)
            if day not in capc: capc[day] = caps(s.date())
            urgent_r = day <= (send_by(r, dl) or "") <= (s + timedelta(days=c.get("urgent_days", 7))).strftime("%Y-%m-%d")
            if used.get(key, 0) >= capc[day].get(r["country"], 0) + (c.get("urgent_extra_per_day", 5) if urgent_r else 0) or used.get(ukey, 0) >= per_uni: continue
            at = s + timedelta(minutes=gap * k)
            if at >= e: break
            out[r["id"]] = at; used[key] = used.get(key, 0) + 1; used[ukey] = used.get(ukey, 0) + 1; left.remove(r); k += 1
    return out

def write_schedule(n=80):
    """schedule.json: the next sends, for the phone app (read through GitHub). Written only when it changes."""
    rows = {r["id"]: r for r in load()}; out = []
    for rid, at in sorted(schedule_rows().items(), key=lambda x: x[1])[:n]:
        r = rows[rid]; out.append({"id": rid, "name": r["name"], "university": r["university"], "tz": r["tz"],
                                   "status": r["status"], "deadline": deadline_of(r), "at": at.replace(second=0, microsecond=0, minute=at.minute - at.minute % 10).isoformat()})
    data = json.dumps({"rows": out, "limits": ramp_info()}, indent=1)
    if not os.path.exists("schedule.json") or open("schedule.json").read() != data: open("schedule.json","w").write(data)

def plan(days=21):
    sch = schedule_rows(days); rows = {r["id"]: r for r in load()}; c = cfg()
    lines = ["# Send schedule (auto-generated)\n", f"Generated {stamp()} Dhaka time. Window: Mon-Thu {c['send_window']['start']}-"
             f"{c['send_window']['end']} in each professor's local time. Limit today: {caps()}.\n",
             "| Dhaka time | Professor | University | Their local time | Status |", "|---|---|---|---|---|"]
    for rid, at in sorted(sch.items(), key=lambda x: x[1]):
        r = rows[rid]; lt = at.astimezone(ZoneInfo(r["tz"]))
        lines.append(f"| {at:%a %d %b %H:%M} | {r['name']} | {r['university']} | {lt:%a %H:%M} | {r['status']} |")
    open("SCHEDULE.md","w").write("\n".join(lines)+"\n"); write_schedule(); log(f"plan: {len(sch)} professors scheduled")

# ---------------- sending ----------------
def build(r, to=None):
    c = cfg(); msg = EmailMessage(); dom = c["sender_email"].split("@")[1]
    msg["From"] = f'{c["sender_name"]} <{c["sender_email"]}>'; msg["To"] = to or r["email"]; msg["Subject"] = r["subject"]
    msg["Date"] = formatdate(localtime=True); msg["Message-ID"] = make_msgid(domain=dom)
    msg.set_content(with_links(open(f"drafts/{r['id']}.txt").read()))
    msg.add_attachment(open(c["cv_by_country"][r["country"]],"rb").read(), maintype="application", subtype="pdf", filename=c["cv_filename"])
    return msg

def smtp():
    s = smtplib.SMTP_SSL("smtp.gmail.com", 465, context=ssl.create_default_context(), timeout=60)
    s.login(cfg()["sender_email"], secret("GMAIL_APP_PASSWORD")); return s

def preflight():
    problems = [f"CV for {k} missing ({p})" for k, p in cfg()["cv_by_country"].items() if not os.path.exists(p)]
    if not secret("GMAIL_APP_PASSWORD"): problems.append("Gmail app password not saved")
    return problems

def send_row(r, to=None):
    srv = smtp()
    try: srv.send_message(build(r, to))
    finally: srv.quit()
    if not to:
        update_row(r["id"], status="sent", sent_at=stamp()); log(f"SENT to {r['name']} ({r['university']})")

# ---------------- exactly-once sending across runners ----------------
CLAIM_STALE_MIN = 20

def already_sent(addr, days=120):
    """True if Gmail's Sent folder has any email to addr in the last `days` days. None if Gmail can't be checked."""
    pw = secret("GMAIL_APP_PASSWORD")
    if not pw: return None
    try:
        im = imaplib.IMAP4_SSL("imap.gmail.com", timeout=60); im.login(cfg()["sender_email"], pw)
        try:
            im.select('"[Gmail]/Sent Mail"', readonly=True)
            since = (now() - timedelta(days=days)).strftime("%d-%b-%Y")
            typ, data = im.search(None, f'(TO "{addr}" SINCE {since})')
            return typ == "OK" and bool(data[0].split())
        finally: im.logout()
    except Exception as e:
        log(f"Sent-folder check failed: {e}"); return None

def _row(rid): return next((r for r in load() if r["id"] == rid), None)

def claim(rid):
    """Mark the email 'sending' with this runner's claim and push it to GitHub. Returns the claim tag if WE own it."""
    with SY.repo_lock():
        if not SY.sync(): return None                         # offline or GitHub unreachable: never send
        r = _row(rid)
        if not r or r["status"] != "approved" or r["sent_at"]: return None
        tag = f"claim:{RUNNER}:{int(time.time())}:{os.urandom(3).hex()}"
        update_row(rid, status="sending", last_note=tag)
        ok = SY.sync(f"{RUNNER} claims {rid}")
        r = _row(rid)
        return tag if ok and r and r["status"] == "sending" and r["last_note"] == tag else None

def send_claimed(r):
    """Claim, double-check the Sent folder, send, record. Safe to call from any runner at any time."""
    tag = claim(r["id"])
    if not tag: return False
    seen = already_sent(r["email"])
    if seen is None:                                         # can't verify: release the claim, try again later
        update_row(r["id"], status="approved", last_note=f"released by {RUNNER}: Sent folder not checkable"); SY.sync(); return False
    if seen:
        update_row(r["id"], status="sent", sent_at=stamp(), last_note=f"already in Sent folder (found by {RUNNER})")
        log(f"skip {r['name']}: an email to {r['email']} is already in Sent"); SY.sync(); return False
    try:
        send_row(r)                                           # sets status=sent, sent_at
        update_row(r["id"], last_note=f"sent by {RUNNER}")
    except Exception as e:
        update_row(r["id"], status="approved", last_note=f"send failed on {RUNNER}: {str(e)[:120]}"); SY.sync(); raise
    SY.sync(f"{RUNNER} sent {r['id']}"); return True

def recover_stale():
    """A runner died between claiming and recording? Look in Sent: mark sent if it went out, else put it back in the queue."""
    for r in load():
        if r["status"] != "sending": continue
        p = r["last_note"].split(":")
        if len(p) < 3 or time.time() - int(p[2]) < CLAIM_STALE_MIN * 60: continue
        seen = already_sent(r["email"])
        if seen is None: continue
        if seen: update_row(r["id"], status="sent", sent_at=r["sent_at"] or stamp(), last_note=f"recovered as sent by {RUNNER}")
        else: update_row(r["id"], status="approved", last_note=f"stale claim released by {RUNNER}")
        log(f"recovered stale claim for {r['name']}: {'sent' if seen else 'back in queue'}")
    SY.sync()

def heartbeat():
    hb = dict(state().get("runners", {})); last = hb.get(RUNNER, "")
    if last[:15] != stamp()[:15]: hb[RUNNER] = stamp(); set_state(runners=hb)     # at most every ~10 minutes

def send_due(max_n=3, gap=(40, 90)):
    """Send up to max_n due emails (inside windows, within caps), each through claim_and_send."""
    n = 0
    for _ in range(max_n):
        if not state().get("autosend") or preflight(): break
        r = due_row()
        if not r: break
        last = max((x["sent_at"] for x in load() if x["sent_at"]), default="")
        if last and now() - datetime.strptime(last, "%Y-%m-%d %H:%M").replace(tzinfo=HOME) < timedelta(minutes=cfg().get("min_gap_minutes", 3)):
            break                       # shared spacing: whichever runner sent last, wait at least min_gap_minutes
        try:
            if send_claimed(r): n += 1; time.sleep(random.uniform(*gap))
        except Exception as e:
            log(f"Sending stopped (auto-send OFF) after an error with {r['name']}: {e}")
            set_state(autosend=False, autosend_stopped=f"{stamp()} [{RUNNER}]: {e}"); SY.sync(); break
    return n

def claim_daily():
    """Only one runner does the daily update per day."""
    with SY.repo_lock():
        if not SY.sync(): return False
        today = now().strftime("%Y-%m-%d")
        if state().get("last_daily") == today: return False
        set_state(last_daily=today, daily_by=RUNNER)
        return SY.sync(f"{RUNNER} runs the daily update") and state().get("daily_by") == RUNNER and state().get("last_daily") == today

def due_row():
    rows = load(); lim = caps(); t = now().strftime("%Y-%m-%d"); per_uni = cfg().get("max_per_university_per_day", 2)
    busy = {c: sent_today(rows, c) + sum(1 for r in rows if r["status"]=="sending" and r["country"]==c) for c in lim}
    uni = {}
    for r in rows:
        if r["sent_at"].startswith(t) or r["status"] == "sending": uni[r["university"]] = uni.get(r["university"], 0) + 1
    dl = deadlines(); today = now().strftime("%Y-%m-%d")
    soon = (now() + timedelta(days=cfg().get("urgent_days", 7))).strftime("%Y-%m-%d")
    urgent = lambda r: today <= (send_by(r, dl) or "") <= soon
    extra = cfg().get("urgent_extra_per_day", 5)        # tight deadlines may go a little over the daily limit
    rc = cfg().get("deadline_rush") or {}; total = sum(busy.values())
    def ok(r):
        if r["status"] != "approved" or r["sent_at"] or not in_window(r): return False
        if r.get("followup_at") and now().strftime("%Y-%m-%d %H:%M") < r["followup_at"]: return False   # held: not before this Dhaka time
        if rush(r, dl):      # deadline in the next few days: send now, with its own (higher) limits
            return uni.get(r["university"], 0) < rc.get("per_university_per_day", 6) and total < rc.get("max_per_day", 30)
        return uni.get(r["university"], 0) < per_uni and busy.get(r["country"], 0) < lim.get(r["country"], 0) + (extra if urgent(r) else 0)
    due = [r for r in rows if ok(r)]
    due.sort(key=lambda r: (not rush(r, dl),) + order_key(r, dl, today)); return due[0] if due else None

def run(live):
    """CLI daemon (the web panel has the same loop built in)."""
    if preflight(): print("\n".join(preflight())); return
    log(f"runner started, live={live}")
    while True:
        r = due_row()
        if not r: time.sleep(60); continue
        if not live: print("[DRY RUN] would send", r["name"]); return
        try: send_claimed(r)
        except Exception as e: log(f"send error, stopping: {e}"); return
        time.sleep(60*random.uniform(*cfg()["gap_minutes"]))

# ---------------- replies ----------------
def body_text(msg):
    part = msg.get_body(preferencelist=("plain","html"))
    t = part.get_content() if part else ""
    if part and part.get_content_type() == "text/html": t = strip(t)
    out = []
    for line in t.splitlines():
        if re.match(r"^On .+wrote:\s*$", line.strip()) or line.startswith(">"): break
        out.append(line)
    return "\n".join(out).strip()

def check_replies():
    pw = secret("GMAIL_APP_PASSWORD")
    if not pw: log("reply check skipped: no Gmail app password"); return 0
    rows = [r for r in load() if r["status"] in ("sent","followup_sent") and r["email"]]
    if not rows: set_state(last_reply_check=stamp()); return 0
    im = imaplib.IMAP4_SSL("imap.gmail.com", timeout=60); im.login(cfg()["sender_email"], pw); n = 0
    try:
        im.select('"[Gmail]/All Mail"', readonly=True)
        for r in rows:
            since = datetime.strptime(r["sent_at"][:10], "%Y-%m-%d").strftime("%d-%b-%Y")
            typ, data = im.search(None, f'(FROM "{r["email"]}" SINCE {since})')
            ids = data[0].split() if typ == "OK" else []
            if not ids: continue
            typ, msgdata = im.fetch(ids[-1], "(RFC822)")
            msg = email.message_from_bytes(msgdata[0][1], policy=policy.default)
            txt = body_text(msg); subj = str(msg["Subject"] or "")
            auto = bool(re.search(r"automatic reply|auto.?reply|out of (the )?office|away from", subj + " " + txt[:300], re.I))
            open(f"replies/{r['id']}.txt","w").write(f"From: {msg['From']}\nDate: {msg['Date']}\nSubject: {subj}\n\n{txt}\n")
            update_row(r["id"], status="auto_reply" if auto else "replied", reply_at=stamp(), reply_snippet=txt[:280].replace("\n"," "))
            log(f"{'auto-reply' if auto else 'REPLY'} from {r['name']}"); n += 1
        first = min(r["sent_at"][:10] for r in rows)
        typ, data = im.search(None, f'(FROM "mailer-daemon" SINCE {datetime.strptime(first, "%Y-%m-%d"):%d-%b-%Y})')
        for i in (data[0].split() if typ == "OK" else []):
            typ, msgdata = im.fetch(i, "(RFC822)"); raw = msgdata[0][1].decode("utf-8","ignore").lower()
            # account-level problems: stop at once so Gmail never sees a stream of rejected mail
            danger = re.search(r"5\.7\.(26|30|1)\b|dkim|authenticat|daily (user )?sending quota|limit exceeded|account (has been )?(disabled|suspended)", raw)
            to_self = cfg()["sender_email"].lower() in re.findall(r"original-recipient:.*?;\s*([^\s]+)", raw) or "to: " + cfg()["sender_email"].lower() in raw
            if danger and not to_self and state().get("autosend"):
                set_state(autosend=False, autosend_stopped=f"{stamp()}: Gmail rejected an email ({danger.group(0)}). Sending paused to protect your account. Tell Claude in chat to check it.")
                log(f"SAFETY: Gmail rejection '{danger.group(0)}' found, auto-send paused")
            for r in rows:
                if r["email"].lower() in raw:
                    update_row(r["id"], status="bounced", last_note=stamp()); log(f"BOUNCED: {r['name']} <{r['email']}>")
    finally:
        try: im.logout()
        except Exception: pass
    set_state(last_reply_check=stamp()); bounce_guard(); return n

# ---------------- the daily job ----------------
def daily():
    log("=== daily update started ===")
    auto_find = state().get("autodiscover", True)
    if not auto_find: log("auto-find new professors is OFF: skipping discovery")
    for name, fn in (("sync", sync), ("discover", discover if auto_find else (lambda: 0)), ("research", lambda: research(cfg()["daily_research_limit"])),
                     ("fit", reprioritize), ("deadlines", lambda: update_deadlines(30) if cfg().get("agent_llm", True) else 0),
                     ("draft", lambda: draft(cfg()["daily_draft_limit"]) if cfg().get("drafting", "hybrid") != "claude_code" else log("drafting is done in Claude Code only (config drafting=claude_code): skipped")), ("reply check", check_replies), ("plan", plan)):
        try: fn()
        except Exception as e: log(f"{name} failed: {e}")
    set_state(last_daily=now().strftime("%Y-%m-%d")); log("=== daily update finished ==="); SY.sync(f"{RUNNER} daily update")

def followup(days):
    cut = now() - timedelta(days=days)
    for r in load():
        if r["status"]=="sent" and r["sent_at"] and datetime.strptime(r["sent_at"],"%Y-%m-%d %H:%M").replace(tzinfo=HOME) < cut:
            print(f'{r["id"]} | {r["name"]} | {r["email"]} | sent {r["sent_at"]}')

def add(name, uni, mail, home, focus, country="USA"):
    with LOCK:
        rows = load(); rows.append({"id":mkid(name,uni),"status":"new","priority":"1","name":name,"university":uni,"country":country,
            "tz":tz_for(country,uni),"email":mail,"homepage":home,"research_focus":focus,"added_at":stamp(),"source":"added by hand"}); save(rows)
    log(f"added by hand: {name}")

if __name__ == "__main__":
    a = sys.argv[1:]; cmd = a[0] if a else "status"
    num = lambda f, d: int(a[a.index(f)+1]) if f in a else d
    {"sync":sync, "status":status, "daily":daily,
     "discover":lambda: discover(num("--unis",None), num("--max",None), "--no-email" not in a,
                                 [u.strip() for u in a[a.index("--only")+1].split(";")] if "--only" in a else None),
     "fit":reprioritize,
     "research":lambda: research(num("--limit",20)),
     "draft":lambda: draft(num("--limit",20), "--force" in a),
     "review":review, "plan":lambda: plan(num("--days",21)),
     "export-batch":lambda: export_batch(num("--n",10)), "import-batch":import_batch,
     "replies":check_replies, "run":lambda: run("--live" in a),
     "followup":lambda: followup(num("--days",10)),
     "mark":lambda: update_row(a[1], status=a[2], last_note=stamp()),
     "add":lambda: add(*a[1:7])}[cmd]()
