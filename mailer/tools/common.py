import re, json, html, urllib.request, urllib.parse
import mailer as M
UA={"User-Agent":"Mozilla/5.0 (Macintosh) AppleWebKit/537.36 Chrome/120 Safari/537.36"}
def get(u, j=False, h=None):
    try:
        req=urllib.request.Request(u, headers={**UA, **(h or {})}); b=urllib.request.urlopen(req, timeout=20).read()
        return json.loads(b) if j else b.decode("utf-8","ignore")
    except Exception: return None
def emails(t, dom):
    t=html.unescape(t); t=re.sub(r"\s*(\[at\]|\(at\)|\{at\}| at )\s*","@",t,flags=re.I); t=re.sub(r"\s*(\[dot\]|\(dot\)|\{dot\}| dot )\s*",".",t,flags=re.I)
    base=".".join(dom.split(".")[-2:])
    return {e.lower().rstrip(".").replace("%20","") for e in M.EMAIL_RE.findall(t) if e.lower().rstrip(".").endswith(base)}
def namey(e, nm):
    loc=e.split("@")[0].replace(".","").replace("_","").replace("-","")
    parts=[p.lower() for p in re.findall(r"[A-Za-z]+", nm) if len(p)>1]
    last=parts[-1]; first=parts[0]
    return last in loc or (first in loc and len(first)>3) or (loc.startswith(first[0]) and last[:4] in loc)
