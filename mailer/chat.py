"""Live chat agent for the control panel. Claude with tools over the tracker, streamed to the browser.
Raw HTTP (urllib) to match the rest of this stdlib-only project."""
import json, os, threading, urllib.request, urllib.error
import mailer as M

HIST = "chat.json"
_msgs = []                  # full API conversation (tool blocks and thinking blocks included, passed back unchanged)
_lock = threading.Lock()
START_JOB = None            # set by app.py so the agent can start background jobs

SYSTEM = """You are the copilot inside the PhD outreach control panel of the applicant described in the profile below.
They are applying for fully funded PhDs. The panel finds professors, researches them,
drafts personal emails, sends approved emails in each professor's local morning, and tracks replies.

How to work:
- Be brief and concrete, like a sharp assistant. Plain sentences or short "-" lists. No emojis, no headings.
- Look things up with tools; never guess a professor's details, email, status or schedule.
- Change things (approve, skip, edit a draft, add a professor, run a job, toggle auto-send) only when the applicant asks
  for that in their latest message. After a change, say exactly what you changed.
- You cannot send emails yourself. Approved emails go out automatically only while Auto-send is ON.
- When editing an email, keep its rules: 90-140 words before the signature, open with who they are and why they are writing,
  quote one exact paper title of the professor, one plain question, no em dashes, no exclamation marks, never mention GPA,
  describe roles and collaborations exactly as the profile states them.
- Times: say them in the applicant's home time zone unless they ask otherwise. Today is {today}.

Applicant profile (PROFILE.md):
{profile}

System handbook (AGENT_STATE.md, how this outreach system works):
{handbook}

Attachments: the applicant may attach images (screenshots of faculty pages, emails), PDFs (papers, CVs, job ads) or text files.
Read them carefully. If one lists professors, you may add them with add_professor only when they ask, and only with emails
that are visible in the attachment."""

TOOLS = [
 {"name":"overview","description":"Counts by status, auto-send state, setup status, last daily update, and the next 5 scheduled emails.",
  "input_schema":{"type":"object","properties":{}}},
 {"name":"search_professors","description":"Find professors by name, university, topic or status. Status values: new, researched, drafted, approved, sent, replied, auto_reply, bounced, skip, needs_email.",
  "input_schema":{"type":"object","properties":{"query":{"type":"string"},"status":{"type":"string"},"limit":{"type":"integer"}}}},
 {"name":"get_professor","description":"Everything about one professor: details, current draft email, research notes (their recent papers) and any reply.",
  "input_schema":{"type":"object","properties":{"id":{"type":"string"}},"required":["id"]}},
 {"name":"update_draft","description":"Replace a professor's draft email body (without the signature) and optionally the subject. Returns the automatic quality-check result.",
  "input_schema":{"type":"object","properties":{"id":{"type":"string"},"body":{"type":"string"},"subject":{"type":"string"}},"required":["id","body"]}},
 {"name":"rewrite_draft","description":"Ask the drafting model to write the email again from the research, with optional extra instructions (e.g. 'mention my segmentation work'). Takes ~15 s.",
  "input_schema":{"type":"object","properties":{"id":{"type":"string"},"instructions":{"type":"string"}},"required":["id"]}},
 {"name":"set_status","description":"Set a professor's status: approved (queue for sending), drafted (unapprove), skip, replied, new.",
  "input_schema":{"type":"object","properties":{"id":{"type":"string"},"status":{"type":"string","enum":["approved","drafted","skip","replied","new"]}},"required":["id","status"]}},
 {"name":"add_professor","description":"Add a professor by hand. The email must come from an official page.",
  "input_schema":{"type":"object","properties":{"name":{"type":"string"},"university":{"type":"string"},"email":{"type":"string"},
   "country":{"type":"string","enum":["USA","Australia"]},"homepage":{"type":"string"},"focus":{"type":"string"}},"required":["name","university","email","country"]}},
 {"name":"schedule","description":"Upcoming send times (Dhaka and the professor's local time), approved first.",
  "input_schema":{"type":"object","properties":{"limit":{"type":"integer"},"approved_only":{"type":"boolean"}}}},
 {"name":"run_job","description":"Start a background job: daily (full update), discover (collect new leads: find new professors and their emails), research, draft, replies (check inbox), plan.",
  "input_schema":{"type":"object","properties":{"job":{"type":"string","enum":["daily","discover","research","draft","replies","plan"]}},"required":["job"]}},
 {"name":"set_autofind","description":"Turn the daily automatic search for new professors on or off. Only when the applicant asks.",
  "input_schema":{"type":"object","properties":{"on":{"type":"boolean"}},"required":["on"]}},
 {"name":"set_autosend","description":"Turn automatic sending on or off. Only when the applicant explicitly asks in their latest message.",
  "input_schema":{"type":"object","properties":{"on":{"type":"boolean"}},"required":["on"]}},
 {"name":"usage","description":"Token usage and estimated API cost per day and per kind (chat, drafts, email lookup).",
  "input_schema":{"type":"object","properties":{}}},
 {"name":"activity","description":"The most recent lines of the agent's activity log.",
  "input_schema":{"type":"object","properties":{"lines":{"type":"integer"}}}},
]

LABEL = {"overview":"Reading the dashboard","search_professors":"Searching professors","get_professor":"Opening a professor",
         "update_draft":"Saving the draft","rewrite_draft":"Rewriting the email","set_status":"Updating status",
         "add_professor":"Adding a professor","schedule":"Reading the schedule","run_job":"Starting a job",
         "set_autosend":"Changing auto-send","set_autofind":"Changing auto-find","activity":"Reading the activity log","usage":"Reading token usage"}

def _row(rid):
    r = next((r for r in M.load() if r["id"] == rid), None)
    if not r: raise ValueError(f"no professor with id {rid}; use search_professors first")
    return r
def _brief(r): return {k: r.get(k,"") for k in ("id","name","title","university","country","status","email","research_focus","sent_at","reply_at")}
def _read(p): return open(p).read() if os.path.exists(p) else ""

def t_overview():
    rows = M.load(); st = M.state(); sch = M.schedule_rows(); by = {r["id"]: r for r in rows}
    from collections import Counter
    nxt = sorted(sch.items(), key=lambda x: x[1])[:5]
    return {"counts": dict(Counter(r["status"] for r in rows)), "autosend": bool(st.get("autosend")),
            "last_daily_update": st.get("last_daily",""), "last_reply_check": st.get("last_reply_check",""),
            "setup_missing": M.preflight() + ([] if M.secret("ANTHROPIC_API_KEY") else ["Claude API key not saved"]),
            "next": [{"name": by[i]["name"], "university": by[i]["university"], "status": by[i]["status"],
                      "dhaka": t.strftime("%a %d %b %H:%M")} for i, t in nxt]}

def t_search(query="", status="", limit=25):
    q = query.lower()
    rs = [r for r in M.load() if (not status or r["status"] == status) and
          (not q or q in (r["name"]+" "+r["university"]+" "+r["research_focus"]+" "+r["match_area"]).lower())]
    return {"total": len(rs), "results": [_brief(r) for r in rs[:min(limit or 25, 60)]]}

def t_get(id):
    r = _row(id)
    return {"professor": {k: r.get(k,"") for k in ("id","name","title","university","country","tz","email","homepage","status",
            "research_focus","recruiting","notes","subject","paper_used","quality","sent_at","reply_at")},
            "draft": _read(f"drafts/{id}.txt"), "research": _read(f"research/{id}.txt")[:3000], "reply": _read(f"replies/{id}.txt")[:3000]}

def t_update_draft(id, body, subject=None):
    r = _row(id); body = body.strip().split("\nBest regards")[0].strip()
    open(f"drafts/{id}.txt","w").write(body + M.signature())
    fields = {"subject": subject.strip()} if subject else {}
    probs = M.check(body, subject or r["subject"], r["paper_used"], _read(f"research/{id}.txt"), r["name"].split()[-1])
    fields["quality"] = "ok" if not probs else "CHECK: " + "; ".join(probs)
    if r["status"] == "approved": fields["status"] = "drafted"
    M.update_row(id, **fields); M.log(f"draft edited via chat: {r['name']}")
    return {"saved": True, "quality_check": probs or "passed", "note": "status reset to drafted, approve again" if r["status"]=="approved" else ""}

def t_rewrite(id, instructions=""):
    r = _row(id)
    if not M.llm_ready(): return {"error": "no Claude API key saved"}
    ok = M.draft_one(r, extra=instructions); r = _row(id)
    return {"ok": ok, "subject": r["subject"], "quality": r["quality"], "draft": _read(f"drafts/{id}.txt")}

def t_set_status(id, status):
    r = _row(id)
    if status == "approved" and not os.path.exists(f"drafts/{id}.txt"): return {"error": "no draft yet"}
    M.update_row(id, status=status, last_note=M.stamp()); M.log(f"{status}: {r['name']} (via chat)")
    return {"ok": True, "name": r["name"], "status": status}

def t_add(name, university, email, country, homepage="", focus=""):
    if not M.EMAIL_RE.fullmatch(email.strip()): return {"error": "invalid email"}
    M.add(name, university, email.strip().lower(), homepage, focus, country); return {"ok": True}

def t_schedule(limit=15, approved_only=False):
    by = {r["id"]: r for r in M.load()}; out = []
    for i, t in sorted(M.schedule_rows().items(), key=lambda x: x[1]):
        r = by[i]
        if approved_only and r["status"] != "approved": continue
        from zoneinfo import ZoneInfo
        out.append({"name": r["name"], "university": r["university"], "status": r["status"], "dhaka": t.strftime("%a %d %b %H:%M"),
                    "their_time": t.astimezone(ZoneInfo(r["tz"])).strftime("%a %H:%M")})
        if len(out) >= min(limit or 15, 60): break
    return out

def t_autosend(on):
    if on and M.preflight(): return {"error": "cannot turn on: " + "; ".join(M.preflight())}
    M.set_state(autosend=bool(on), autosend_stopped=""); M.log(f"auto-send turned {'ON' if on else 'OFF'} (via chat)"); return {"autosend": bool(on)}

def t_activity(lines=30):
    return _read(M.LOGF).splitlines()[-min(lines or 30, 120):]

IMPL = {"overview": t_overview, "search_professors": t_search, "get_professor": t_get, "update_draft": t_update_draft,
        "rewrite_draft": t_rewrite, "set_status": t_set_status, "add_professor": t_add, "schedule": t_schedule,
        "run_job": lambda job: {"started": bool(START_JOB and START_JOB(job))}, "set_autosend": t_autosend, "set_autofind": lambda on: (M.set_state(autodiscover=bool(on)), M.log(f"auto-find turned {'ON' if on else 'OFF'} (via chat)"), {"autofind": bool(on)})[2], "activity": t_activity, "usage": lambda: usage_summary()}

def usage_summary():
    try: led = json.load(open("usage.json"))
    except Exception: led = {}
    today = M.now().strftime("%Y-%m-%d"); total = {}
    for d in led.values():
        for k, v in d.items():
            t = total.setdefault(k, {"cost":0.0,"in":0,"out":0,"calls":0})
            t["cost"] = round(t["cost"] + v["cost"], 4); t["in"] += v["in"] + v["cache_read"] + v["cache_write"]; t["out"] += v["out"]; t["calls"] += v["calls"]
    return {"today": led.get(today, {}), "all_time": total}

# ---------------- history ----------------
def history():
    try: return json.load(open(HIST))
    except Exception: return []
def _save_hist(h): json.dump(h[-200:], open(HIST,"w"))
def reset():
    global _msgs
    with _lock: _msgs = []; _save_hist([])

# ---------------- streaming loop ----------------
def _call(body, emit, blocks, use):
    partial, stop = {}, None
    with M.anthropic_open(body, timeout=300, extra_headers={"anthropic-beta": "server-side-fallback-2026-07-01"}) as resp:
        for raw in resp:
            line = raw.decode("utf-8", "ignore").strip()
            if not line.startswith("data:"): continue
            ev = json.loads(line[5:]); t = ev.get("type")
            if t == "message_start": use.update((ev.get("message") or {}).get("usage") or {})
            if t == "content_block_start":
                i = ev["index"]; blocks[i] = ev["content_block"]
                if blocks[i].get("type") == "tool_use": partial[i] = ""
            elif t == "content_block_delta":
                i, d = ev["index"], ev["delta"]; dt = d.get("type")
                if dt == "text_delta": blocks[i]["text"] = blocks[i].get("text","") + d["text"]; emit({"t":"text","v":d["text"]})
                elif dt == "input_json_delta": partial[i] += d.get("partial_json","")
                elif dt == "thinking_delta": blocks[i]["thinking"] = blocks[i].get("thinking","") + d["thinking"]
                elif dt == "signature_delta": blocks[i]["signature"] = d["signature"]
            elif t == "content_block_stop":
                i = ev["index"]
                if i in partial: blocks[i]["input"] = json.loads(partial[i] or "{}")
            elif t == "message_delta":
                stop = ev["delta"].get("stop_reason") or stop
                for k, v in (ev.get("usage") or {}).items():
                    if isinstance(v, int): use[k] = v
            elif t == "error": raise RuntimeError(ev.get("error",{}).get("message","stream error"))
    return stop

IMG = {"image/png","image/jpeg","image/gif","image/webp"}
TEXTY = (".txt",".md",".csv",".json",".py",".tex",".bib",".html",".xml",".yaml",".yml")
def build_content(text, files):
    """User message content: attachments first (images, PDFs, text files), then the typed text."""
    import base64
    content, names = [], []
    for f in files or []:
        name, typ, data = f.get("name","file"), f.get("type",""), f.get("data","")
        if "," in data[:100]: data = data.split(",",1)[1]
        names.append(name)
        if typ in IMG: content.append({"type":"image","source":{"type":"base64","media_type":typ,"data":data}})
        elif typ == "application/pdf" or name.lower().endswith(".pdf"):
            content.append({"type":"document","source":{"type":"base64","media_type":"application/pdf","data":data},"title":name})
        elif name.lower().endswith(TEXTY) or typ.startswith("text/"):
            content.append({"type":"text","text":f"Attached file {name}:\n" + base64.b64decode(data).decode("utf-8","ignore")[:60000]})
        else: raise ValueError(f"{name}: unsupported file type (use images, PDF or text files)")
    content.append({"type":"text","text": text or "(see attachment)"})
    return content, names

def stream(text, emit, files=None):
    if not M.api_keys():
        emit({"t":"text","v":"Add your Claude API key in Settings first, then I can help."}); emit({"t":"done"}); return
    if not _lock.acquire(blocking=False):
        emit({"t":"error","v":"Still answering the previous message."}); return
    hist = history(); turn = {"role":"assistant","text":"","steps":[],"usage":{}}
    start = len(_msgs); model = M.cfg().get("chat_model","claude-opus-5-5")
    tot = {"input_tokens":0,"output_tokens":0,"cache_read_input_tokens":0,"cache_creation_input_tokens":0}
    try:
        content, names = build_content(text, files)
        hist.append({"role":"user","text":text,"files":names})
        _msgs.append({"role":"user","content":content})
        system = SYSTEM.format(today=M.now().strftime("%A %d %B %Y, %H:%M"), profile=M.profile_brief(),
                               handbook=open("AGENT_STATE.md").read()[:20000])
        def out(ev):
            if ev["t"] == "text": turn["text"] += ev["v"]
            emit(ev)
        for _ in range(10):
            blocks, use = {}, {}
            stop = _call({"model": model, "max_tokens": 16000, "stream": True,
                          "system": system, "tools": TOOLS, "messages": _msgs, "output_config": {"effort": "low"},
                          "cache_control": {"type": "ephemeral"}, "fallbacks": "default"}, out, blocks, use)
            M.record_usage("chat", model, use)
            for k in tot: tot[k] += use.get(k, 0)
            content = [blocks[i] for i in sorted(blocks)]
            _msgs.append({"role":"assistant","content":content})
            if stop == "refusal": out({"t":"text","v":"\n(The model declined that request.)"}); break
            if stop == "pause_turn": continue
            uses = [b for b in content if b.get("type") == "tool_use"]
            if stop != "tool_use" or not uses: break
            results = []
            for b in uses:
                emit({"t":"tool","id":b["id"],"label":LABEL.get(b["name"], b["name"])})
                try: res, err = json.dumps(IMPL[b["name"]](**(b.get("input") or {})), default=str)[:14000], False
                except Exception as e: res, err = f"Error: {e}", True
                turn["steps"].append(LABEL.get(b["name"], b["name"]))
                emit({"t":"tool_done","id":b["id"],"ok":not err})
                results.append({"type":"tool_result","tool_use_id":b["id"],"content":res,"is_error":err})
            _msgs.append({"role":"user","content":results})
            if turn["text"] and not turn["text"].endswith("\n"): out({"t":"text","v":"\n\n"})
        turn["usage"] = dict(tot, cost=round(M.cost_of(model, tot), 5), model=model)
        emit(dict({"t":"usage"}, **turn["usage"])); emit({"t":"done"})
    except urllib.error.HTTPError as e:
        del _msgs[start:]; emit({"t":"error","v":f"API error {e.code}: {e.read().decode('utf-8','ignore')[:300]}"})
    except Exception as e:
        del _msgs[start:]; emit({"t":"error","v":str(e)})
    finally:
        if turn["text"] or turn["steps"]: hist.append(turn)
        _save_hist(hist); _lock.release()
