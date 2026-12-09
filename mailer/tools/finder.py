"""Free email finder: OpenAlex -> ORCID (emails + homepages) -> homepage scrape. usage: finder.py SINCE OUT.json"""
import sys, json, urllib.parse; sys.path.insert(0, ".")
from tools.common import *
since, outp = sys.argv[1], sys.argv[2]; out={}
for r in M.load():
    if r["status"]!="needs_email" or r["added_at"]<since: continue
    nm,uni=r["name"],r["university"]; inst=M.institution(uni) or {}; dom=inst.get("domain","")
    if not dom: continue
    urls=[]; found=set(); src={}
    try: au=M.get_json("https://api.openalex.org/authors?per_page=5&select=id,display_name,orcid,last_known_institutions&search="+urllib.parse.quote(nm))["results"]
    except Exception: au=[]
    for o in [a["orcid"].rsplit("/",1)[-1] for a in au if a.get("orcid") and any((i.get("id") or "").endswith(inst["id"]) for i in a.get("last_known_institutions") or [])][:2]:
        p=get(f"https://pub.orcid.org/v3.0/{o}/person", j=True, h={"Accept":"application/json"}) or {}
        for e in ((p.get("emails") or {}).get("email") or []):
            em=e.get("email","").lower()
            if em.endswith(".".join(dom.split(".")[-2:])): found.add(em); src[em]="orcid"
        urls += [(u.get("url") or {}).get("value") for u in ((p.get("researcher-urls") or {}).get("researcher-url") or []) if (u.get("url") or {}).get("value")]
    if r.get("homepage"): urls.append(r["homepage"])
    for u in urls[:4]:
        t=get(u)
        if t:
            for e in emails(t,dom):
                if namey(e,nm): found.add(e); src.setdefault(e,u)
    out[r["id"]]={"name":nm,"uni":uni,"found":sorted(found),"src":src}
    print(nm,"|",uni,"|",sorted(found) or "-",flush=True)
json.dump(out,open(outp,"w"),indent=1)
