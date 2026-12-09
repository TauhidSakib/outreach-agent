"""Directory scrape for leads still without email. usage: dirs.py SINCE URLS.json RES.json"""
import sys, json, re, html, urllib.parse; sys.path.insert(0, ".")
from tools.common import *
since=sys.argv[1]; D=json.load(open(sys.argv[2])); res=json.load(open(sys.argv[3])); pages={}
for r in M.load():
    if r["status"]!="needs_email" or r["added_at"]<since or res.get(r["id"],{}).get("found"): continue
    nm=r["name"]; dom=(M.institution(r["university"]) or {}).get("domain","x.edu")
    last=[p for p in re.findall(r"[A-Za-z]+", nm) if len(p)>1][-1]; hits=set(); src={}
    for u in D.get(r["university"],[]):
        if u not in pages: pages[u]=get(u) or ""
        t=html.unescape(pages[u])
        for m in re.finditer(last, t):
            for e in emails(t[max(0,m.start()-1500):m.start()+1500],dom):
                if namey(e,nm): hits.add(e); src[e]=u
        for h in list(set(re.findall(r'href="([^"]*%s[^"]*)"'%last.lower(), pages[u].lower())))[:3]:
            full=urllib.parse.urljoin(u,h); tt=get(full) or ""
            for e in emails(tt,dom):
                if namey(e,nm): hits.add(e); src[e]=full
    res.setdefault(r["id"],{"name":nm})["found"]=sorted(hits); res[r["id"]]["src"]=src
    print(nm,"|",r["university"],"|",sorted(hits) or "-",flush=True)
json.dump(res,open(sys.argv[3],"w"),indent=1)
