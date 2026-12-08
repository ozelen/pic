"""Local review app.  python3 review.py [port]  ->  http://127.0.0.1:8765
Binds to localhost only. app.zelen.uk reaches it through a Cloudflare Tunnel: such requests must carry
MOMENTS_KEY (from .env next to this file) and may only use /api/* and /e/*; without a key they are all refused."""
import hmac, html, os, re, shutil, sqlite3, subprocess, sys
import pilot   # prices and the monthly cap
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from urllib.parse import parse_qs, urlencode, urlparse

ROOT = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(ROOT, "data", "moments.db")
THUMBS = os.path.join(ROOT, "data", "thumbs")
PER_PAGE = 120
RAW_DIR, OUT_DIR = os.path.join(ROOT, "data", "raw"), os.path.join(ROOT, "data", "export")
UV = shutil.which("uv") or os.path.expanduser("~/.local/bin/uv")   # AI corrections run pilot.py, which needs uv
# slider: (label, min, max, step) — same keys and ranges as LIMITS in pilot.py
TOOLS = {"ev": ("Brightness (exposure, stops)", -2, 2, 0.05), "contrast": ("Contrast", -0.3, 0.3, 0.01), "shadows": ("Shadows", -0.6, 0.6, 0.02),
         "saturation": ("Saturation", -0.5, 0.5, 0.02), "vibrance": ("Vibrance", -0.5, 0.5, 0.02), "warmth": ("Warmth (K)", -2000, 2000, 50), "rotate": ("Rotate (° clockwise)", -10, 10, 0.1)}

# one metadata row per hash (a hash can belong to several file rows)
META = """(SELECT hash, min(NULLIF(taken_at,'')) taken_at, max(private) private, max(deleted) deleted,
                 max(photo_uid) photo_uid, max(name) name FROM files GROUP BY hash)"""

CSS = """body{font:13px -apple-system,sans-serif;margin:16px;background:#111;color:#ddd}
a{color:#8cf} form{margin-bottom:12px;display:flex;gap:10px;flex-wrap:wrap;align-items:center}
select,input,button,textarea{background:#222;color:#ddd;border:1px solid #444;padding:4px 6px;border-radius:4px}
.g{display:grid;grid-template-columns:repeat(auto-fill,minmax(220px,1fr));gap:8px}
.c{background:#1b1b1b;border-radius:6px;overflow:hidden} .c img{width:100%;height:200px;object-fit:contain;background:#000;display:block}
.c div{padding:4px 6px;display:flex;justify-content:space-between;gap:6px} .s{font-weight:600;color:#fff}
.b{color:#7d7} .u{color:#fa6} .m{color:#888} nav{margin:12px 0;display:flex;gap:16px}
.q{display:grid;grid-template-columns:260px 1fr;gap:12px;background:#1b1b1b;border-radius:6px;padding:10px;margin-bottom:10px}
.q img{width:260px;height:200px;object-fit:contain;background:#000} .q input[type=text],.q textarea{width:100%;box-sizing:border-box}
.q textarea{height:70px} .ed{display:grid;grid-template-columns:1fr 320px;gap:16px} .ed label{display:block;margin:8px 0 2px}
.ed input[type=range]{width:100%;padding:0} #wrap{position:relative;display:inline-block;cursor:crosshair} #wrap img{max-width:100%;display:block;user-select:none}
#box{position:absolute;border:2px solid #fc6;background:rgba(255,200,100,.12);display:none;pointer-events:none} .commercial{color:#7d7} .editorial{color:#fc6} .reject{color:#f77} table{border-collapse:collapse}
td,th{padding:4px 8px;border-bottom:1px solid #333;text-align:left} ul{margin:4px 0;padding-left:18px}"""

NAV = '<nav><a href="/">Photos</a><a href="/sanity">1 · Sanity check</a><a href="/queue">2 · Per-service queue</a><a href="/developed">3 · Developed</a><a href="/people">People &amp; consent</a></nav>'
HEAD = "<!doctype html><meta charset=utf-8><title>moments review</title><style>%s</style>" % CSS + NAV
E = html.escape


def env_key():
    p = os.path.join(ROOT, ".env")
    for line in open(p) if os.path.exists(p) else []:
        k, _, v = line.strip().partition("=")
        if k == "MOMENTS_KEY": return v.strip().strip("'\"")
    return ""


KEY = env_key()


CAT = "ifnull(json_extract(d.json, '$.category'), 'Uncategorised')"
DEV = "FROM edits e LEFT JOIN descriptions d ON d.hash = e.hash"


def state(dec, st, up, ag):
    """One word for where a photo stands with one agency: the agency's answer, else sent, else our own gate."""
    return ag or ("sent" if up else "no" if dec == "reject" else {"pending": "to review", "approved": "ready", "rejected": "declined"}.get(st, st))


def photo_json(db, h):
    row = db.execute(f"SELECT e.hash, e.scene, e.json, e.notes, {CAT}, ifnull(json_extract(d.json, '$.title'), ''), e.retouch {DEV} WHERE e.hash = ?", (h,)).fetchone()
    if not row: return None
    stock = {s: state(*r) for s, *r in db.execute("SELECT service, decision, status, uploaded_at, agency_status FROM decisions WHERE hash = ?", (h,))}
    return {"hash": row[0], "scene": row[1], "edits": json.loads(row[2]), "notes": row[3], "category": row[4], "title": row[5], "retouch": row[6],
            "stock": stock, "albums": [a for a, in db.execute("SELECT album FROM album_items WHERE hash = ? ORDER BY album", (h,))]}


def counts(db):
    one = lambda sql: db.execute(sql).fetchone()[0]
    apps = {}
    for r in db.execute("SELECT decision, status, uploaded_at, agency_status FROM decisions WHERE decision != 'reject'"):
        apps[state(*r)] = apps.get(state(*r), 0) + 1
    spent, cap = pilot.spend(db)
    return {"spend": {"spent": round(spent, 2), "cap": cap},
            "developed": one("SELECT count(*) FROM edits"),
            "sanity": one("SELECT count(*) FROM descriptions WHERE status = 'pending'"),
            "queue": one("SELECT count(DISTINCT hash) FROM decisions WHERE status = 'pending' AND decision != 'reject'"),
            "retouch": one("SELECT count(*) FROM edits WHERE retouch != ''"),
            "applications": apps,
            # what `pilot.py upload` would take right now: approved, developed, not sent
            "sendable": dict(db.execute("""SELECT x.service, count(*) FROM decisions x JOIN edits e ON e.hash = x.hash JOIN descriptions d ON d.hash = x.hash
                                           WHERE x.status = 'approved' AND x.decision != 'reject' AND x.uploaded_at IS NULL GROUP BY 1""")),
            "albums": dict(db.execute("SELECT album, count(*) FROM album_items JOIN edits USING(hash) GROUP BY 1 ORDER BY 1")),
            "categories": dict(db.execute(f"SELECT {CAT}, count(*) {DEV} GROUP BY 1 ORDER BY 2 DESC"))}


SEND_LOG = os.path.join(ROOT, "data", "upload.log")
SENDING = None   # the running `pilot.py upload --send`, if any


def send_status():
    lines = open(SEND_LOG).read().strip().splitlines() if os.path.exists(SEND_LOG) else []
    return {"running": SENDING is not None and SENDING.poll() is None, "last": lines[-1][:300] if lines else ""}


def applications(db):
    """Every photo that is in play with at least one agency, with its state per agency."""
    # ponytail: unpaged, a few hundred rows; page it when the list gets slow
    out = {}
    for h, s, dec, st, up, ag, title, fb, dev in db.execute("""
            SELECT x.hash, x.service, x.decision, x.status, x.uploaded_at, x.agency_status, x.title,
                   (SELECT text FROM feedback f WHERE f.hash = x.hash AND f.source = x.service ORDER BY f.created DESC LIMIT 1),
                   EXISTS (SELECT 1 FROM edits e WHERE e.hash = x.hash)
            FROM decisions x WHERE x.hash IN (SELECT hash FROM decisions WHERE decision != 'reject') ORDER BY x.hash, x.service"""):
        row = out.setdefault(h, {"hash": h, "title": title, "developed": bool(dev), "apps": {}})
        row["apps"][s] = {"state": state(dec, st, up, ag), "feedback": fb or ""}
    return list(out.values())


def migrate():
    db = connect(write=True)
    db.executescript("""CREATE TABLE IF NOT EXISTS feedback(hash TEXT, source TEXT, text TEXT, created TEXT DEFAULT CURRENT_TIMESTAMP);
                        CREATE TABLE IF NOT EXISTS album_items(album TEXT, hash TEXT, PRIMARY KEY(album, hash));""")
    for table, col in (("decisions", "uploaded_at TEXT"), ("decisions", "agency_status TEXT DEFAULT ''"), ("edits", "retouch TEXT DEFAULT ''")):
        if has(db, table) and col.split()[0] not in [c[1] for c in db.execute(f"PRAGMA table_info({table})")]:
            db.execute(f"ALTER TABLE {table} ADD COLUMN {col}")
    db.commit(); db.close()


def connect(write=False):
    # not mode=ro: a read-only handle cannot recreate the WAL -shm file once the scorer has closed the db
    db = sqlite3.connect(DB, timeout=30)
    if not write: db.execute("PRAGMA query_only = 1")
    return db


def has(db, table):
    return db.execute("SELECT 1 FROM sqlite_master WHERE name = ?", (table,)).fetchone() is not None


def queue_page(q):
    """Human approval gate: nothing is exported or uploaded unless its row here is 'approved'."""
    db = connect()
    if not has(db, "decisions"): return HEAD + "<p>No decisions yet. Run <code>uv run pilot.py describe</code> then <code>judge</code>.</p>"
    service, status, decision = q.get("service", ""), q.get("status", "pending"), q.get("decision", "")
    where, args = ["1=1"], []
    for col, val in (("service", service), ("status", status), ("decision", decision)):
        if val: where.append(f"{col} = ?"); args.append(val)
    p = max(int(q.get("page", "1") or 1), 1)
    rows = db.execute(f"""SELECT hash, service, decision, model_decision, reasons, blocked_by, title, keywords, status
                          FROM decisions WHERE {' AND '.join(where)} ORDER BY decision, hash, service LIMIT 41 OFFSET ?""",
                      args + [(p - 1) * 40]).fetchall()
    counts = db.execute("SELECT service, decision, status, count(*) FROM decisions GROUP BY 1,2,3 ORDER BY 1,2,3").fetchall()
    services = [s for s, in db.execute("SELECT DISTINCT service FROM decisions ORDER BY 1")]
    db.close()
    opt = lambda v, cur: f'<option value="{v}"{" selected" if v == cur else ""}>{v or "all"}</option>'
    out = [HEAD, "<form><select name=service>", *(opt(v, service) for v in [""] + services), "</select><select name=status>",
           *(opt(v, status) for v in ["pending", "approved", "rejected", ""]), "</select><select name=decision>",
           *(opt(v, decision) for v in ["", "commercial", "editorial", "reject"]), "</select><button>Apply</button>",
           '<span class=m>', " · ".join(f"{s} {d} {st}: {n}" for s, d, st, n in counts), "</span></form>"]
    for h, svc, dec, mdec, reasons, blocked, title, kws, st in rows[:40]:
        kws, blocked = json.loads(kws or "[]"), json.loads(blocked or "[]")
        note = f' <span class=m>(judge said {E(mdec)})</span>' if mdec and mdec != dec else ""
        out.append(f'<form class=q method=post action=/decide><a href="/t/{h}" target=_blank><img loading=lazy src="/t/{h}"></a><div>'
                   f'<input type=hidden name=hash value={h}><input type=hidden name=service value="{E(svc)}">'
                   f'<b>{E(svc)}</b> · <span class="{E(dec)}">{E(dec)}</span>{note} · <span class=m>{E(st)}</span>'
                   f'<ul>{"".join(f"<li>{E(r)}</li>" for r in json.loads(reasons or "[]"))}'
                   f'{"".join(f"<li class=reject>blocked: {E(b)}</li>" for b in blocked)}</ul>'
                   f'<input type=text name=title value="{E(title or "", quote=True)}">'
                   f'<textarea name=keywords>{E(", ".join(kws))}</textarea><span class=m>{len(kws)} keywords</span> '
                   f'<button name=action value=approved>Approve</button> <button name=action value=rejected>Reject</button> '
                   f'<button name=action value=pending>Back to pending</button></div></form>')
    out.append("<nav>")
    link = lambda pg: "?" + urlencode({**q, "page": pg})
    if p > 1: out.append(f'<a href="{link(p - 1)}">← previous</a>')
    if len(rows) > 40: out.append(f'<a href="{link(p + 1)}">next →</a>')
    return "".join(out) + "</nav>"


def sanity_page(q):
    """First human gate: one generic verdict per photo. Only approved photos get the per-service judge."""
    db = connect()
    if not has(db, "descriptions"): return HEAD + "<p>Nothing described yet. Run <code>uv run pilot.py describe</code>.</p>"
    status, verdict = q.get("status", "pending"), q.get("verdict", "")
    where, args = ["1=1"], []
    if status: where.append("status = ?"); args.append(status)
    if verdict: where.append("json_extract(json,'$.sanity') = ?"); args.append(verdict)
    p = max(int(q.get("page", "1") or 1), 1)
    rows = db.execute(f"""SELECT hash, json, status FROM descriptions WHERE {' AND '.join(where)}
                          ORDER BY json_extract(json,'$.sanity') DESC, json_extract(json,'$.stock_appeal') DESC, hash
                          LIMIT 41 OFFSET ?""", args + [(p - 1) * 40]).fetchall()
    counts = db.execute("SELECT IFNULL(json_extract(json,'$.sanity'),'no verdict'), status, count(*) FROM descriptions GROUP BY 1,2").fetchall()
    db.close()
    opt = lambda v, cur: f'<option value="{v}"{" selected" if v == cur else ""}>{v or "all"}</option>'
    out = [HEAD, "<form><select name=status>", *(opt(v, status) for v in ["pending", "approved", "rejected", ""]),
           "</select><select name=verdict>", *(opt(v, verdict) for v in ["", "pass", "fail"]), "</select><button>Apply</button>",
           "<span class=m>", " · ".join(f"{v} {st}: {n}" for v, st, n in counts),
           " — approved photos are judged per service by <code>uv run pilot.py judge</code></span></form>"]
    for h, dj, st in rows[:40]:
        d = json.loads(dj)
        v = d.get("sanity") or "no verdict"   # rows described before the sanity check existed
        li = lambda cls, items: "".join(f"<li class={cls}>{E(str(x))}</li>" for x in items)
        out.append(f'<form class=q method=post action=/sane><a href="/t/{h}" target=_blank><img loading=lazy src="/t/{h}"></a><div>'
                   f'<input type=hidden name=hash value={h}><span class="{"commercial" if v == "pass" else "reject"}">{E(v)}</span>'
                   f' · appeal {E(str(d.get("stock_appeal", "")))} · <span class=m>{E(st)}</span><br><b>{E(d.get("title", ""))}</b><br>{E(d.get("summary", ""))}'
                   f'<ul>{li("m", d.get("sanity_reasons", []))}{li("editorial", d.get("technical_issues", []))}</ul>'
                   f'<span class=m>people {d.get("people_count", 0)} ({d.get("recognizable_people", 0)} recognisable) · '
                   f'logos {E(", ".join(d.get("logos_or_brands", [])) or "none")} · property {E(", ".join(d.get("property_or_artwork", [])) or "none")}</span><br><br>'
                   f'<button name=action value=approved>Approve</button> <button name=action value=rejected>Reject</button> '
                   f'<button name=action value=pending>Back to pending</button></div></form>')
    out.append("<nav>")
    link = lambda pg: "?" + urlencode({**q, "page": pg})
    if p > 1: out.append(f'<a href="{link(p - 1)}">← previous</a>')
    if len(rows) > 40: out.append(f'<a href="{link(p + 1)}">next →</a>')
    return "".join(out) + "</nav>"


def developed_page():
    db = connect()
    if not has(db, "edits"): return HEAD + "<p>Nothing developed yet. Run <code>uv run pilot.py develop</code>.</p>"
    rows = db.execute("SELECT hash, scene, notes FROM edits ORDER BY hash").fetchall()
    db.close()
    return HEAD + f"<p class=m>{len(rows)} photos developed from RAW. Click one to correct it.</p><div class=g>" + "".join(
        f'<div class=c><a href="/edit/{h}"><img loading=lazy src="/e/{h}"></a><div><span>{E(scene)}</span><span class=m>{E((notes or "")[:40])}</span></div></div>'
        for h, scene, notes in rows) + "</div>"


def edit_page(h):
    db = connect()
    row = db.execute("SELECT scene, json, notes FROM edits WHERE hash = ?", (h,)).fetchone()
    db.close()
    if not row: return HEAD + "<p>Not developed.</p>"
    scene, ej, notes = row
    e = json.loads(ej)
    sliders = "".join(f'<label>{label}: <output>{e.get(k, 0)}</output></label><input type=range name={k} min={lo} max={hi} step={st} value="{e.get(k, 0)}" '
                      f'oninput="this.previousElementSibling.lastChild.value=this.value">' for k, (label, lo, hi, st) in TOOLS.items())
    return HEAD + f"""<div class=ed><div><div id=wrap><img id=im src="/e/{h}" draggable=false><div id=box></div></div>
<p class=m>Drag on the photo to mark a crop, then Apply. {E(notes or "")}</p></div>
<form method=post action=/edit><input type=hidden name=hash value={h}><input type=hidden name=crop id=crop>
<b>{E(scene)}</b> <span class=m>crop {E(str(e.get("crop") or "none"))}</span>{sliders}
<p><button name=action value=save>Apply</button> <button name=action value=uncrop>Remove crop</button> <button name=action value=reset>Reset all</button></p>
<label>Tell the AI what to fix</label><textarea name=prompt style="width:100%;height:70px" placeholder="e.g. level the horizon, less contrast, crop out the crane"></textarea>
<p><button name=action value=ai>Ask AI</button> <button name=action value=review>AI review (2 rounds)</button></p>
<p class=m>AI changes these settings only; pixels are never generated. Each step re-develops the RAW and takes a few seconds.</p>
<p><a href="/developed">← all developed</a></p></form></div>
<script>
const w=document.getElementById('wrap'),b=document.getElementById('box'),c=document.getElementById('crop');let s=null;
const pos=e=>{{const r=w.getBoundingClientRect();return [Math.min(1,Math.max(0,(e.clientX-r.left)/r.width)),Math.min(1,Math.max(0,(e.clientY-r.top)/r.height))]}};
w.onmousedown=e=>{{s=pos(e);e.preventDefault()}};
window.onmousemove=e=>{{if(!s)return;const p=pos(e),l=Math.min(s[0],p[0]),t=Math.min(s[1],p[1]),r=Math.max(s[0],p[0]),o=Math.max(s[1],p[1]);
b.style.cssText=`display:block;left:${{l*100}}%;top:${{t*100}}%;width:${{(r-l)*100}}%;height:${{(o-t)*100}}%`;c.value=[l,t,r,o].map(v=>v.toFixed(4)).join(',')}};
window.onmouseup=()=>{{s=null}};
</script>"""


def people_page():
    """Consent is stored once per person and applies to every photo they appear in."""
    db = connect()
    if not has(db, "people"): return HEAD + "<p>No people table yet.</p>"
    rows = db.execute("""SELECT pe.subj_uid, pe.name, (SELECT count(*) FROM markers m WHERE m.subj_uid = pe.subj_uid),
                                pe.release_status, pe.publish_rule, IFNULL(pe.release_file,''), IFNULL(pe.release_date,''), pe.guardian_signed
                         FROM people pe WHERE pe.deleted = 0 ORDER BY 3 DESC""").fetchall()
    db.close()
    out = [HEAD, "<p class=m>A photo can go to stock commercially only if every recognisable person in it has release = signed. "
                 "Publish rule 'never' removes the person's photos from the stock pipeline entirely.</p>",
           "<table><tr><th>Person<th>Faces<th>Release<th>Publish rule<th>Release file<th>Signed on<th>Guardian signed<th></tr>"]
    # a <form> cannot wrap table cells, so each row's controls point at their form with form=
    sel = lambda fid, name, cur, vals: f'<select form={fid} name={name}>' + "".join(f'<option{" selected" if v == cur else ""}>{v}</option>' for v in vals) + "</select>"
    for i, (uid, name, n, rel, rule, f, d, g) in enumerate(rows):
        fid = f"p{i}"
        out.append(f'<tr><td>{E(name)}<td>{n:,}<td>{sel(fid, "release_status", rel, ["none", "signed", "declined"])}'
                   f'<td>{sel(fid, "publish_rule", rule, ["ask", "allow", "never"])}'
                   f'<td><input form={fid} type=text name=release_file size=36 value="{E(f, quote=True)}" placeholder="path to the signed PDF">'
                   f'<td><input form={fid} type=date name=release_date value="{E(d, quote=True)}">'
                   f'<td><input form={fid} type=checkbox name=guardian_signed value=1{" checked" if g else ""}>'
                   f'<td><form id={fid} method=post action=/person><input type=hidden name=subj_uid value="{E(uid, quote=True)}">'
                   f'<button>Save</button></form></tr>')
    return "".join(out) + "</table>"


def page(q):
    sort = q.get("sort", "top")
    year = q.get("year", "")
    grp = q.get("grp", "")
    p = max(int(q.get("page", "1") or 1), 1)
    where, args = ["p.score IS NOT NULL"], []
    if q.get("best"): where.append("(p.best = 1 OR p.grp IS NULL)")
    if q.get("noutil"): where.append("p.utility = 0")
    if not q.get("hidden"): where.append("IFNULL(m.private,0) = 0 AND IFNULL(m.deleted,0) = 0")
    if re.fullmatch(r"\d{4}", year): where.append("substr(m.taken_at,1,4) = ?"); args.append(year)
    if grp.isdigit(): where.append("p.grp = ?"); args.append(int(grp))
    order = {"top": "p.score DESC", "bottom": "p.score ASC", "date": "m.taken_at DESC, p.score DESC",
             "dups": "n DESC, p.grp, p.score DESC"}.get(sort, "p.score DESC")
    if sort == "dups" and not grp.isdigit(): where.append("n > 1")
    sql = f"""SELECT p.hash, p.score, p.utility, p.best, p.grp, m.taken_at,
                     (SELECT count(*) FROM photos x WHERE x.grp = p.grp) n
              FROM photos p LEFT JOIN {META} m ON m.hash = p.hash
              WHERE {' AND '.join(where)} ORDER BY {order} LIMIT ? OFFSET ?"""
    db = connect()
    rows = db.execute(sql, args + [PER_PAGE + 1, (p - 1) * PER_PAGE]).fetchall()
    total, = db.execute("SELECT count(*) FROM photos WHERE score IS NOT NULL").fetchone()
    years = [y for y, in db.execute("SELECT DISTINCT substr(taken_at,1,4) FROM files WHERE taken_at > '1990' ORDER BY 1 DESC")]
    db.close()

    def link(**kw):
        d = {**q, **{k: str(v) for k, v in kw.items()}}
        return "?" + urlencode({k: v for k, v in d.items() if v})
    opt = lambda v, label, cur: f'<option value="{v}"{" selected" if v == cur else ""}>{label}</option>'
    chk = lambda name, label: f'<label><input type="checkbox" name="{name}" value="1"{" checked" if q.get(name) else ""}> {label}</label>'
    out = [HEAD, f"<form><b>{total:,} scored</b><select name=sort>",
           *(opt(v, l, sort) for v, l in [("top", "Best first"), ("bottom", "Worst first"), ("date", "Newest first"), ("dups", "Duplicate groups")]),
           "</select><select name=year>", opt("", "All years", year), *(opt(y, y, year) for y in years), "</select>",
           chk("best", "one per duplicate group"), chk("noutil", "hide screenshots/documents"), chk("hidden", "show private/deleted"),
           "<button>Apply</button>", f'<a href="{link(grp="", page="")}">clear group</a>' if grp else "", "</form><div class=g>"]
    for h, score, util, best, g, taken, n in rows[:PER_PAGE]:
        tags = (' <span class=b>best</span>' if best and n > 1 else '') + (' <span class=u>utility</span>' if util else '')
        dup = f'<a href="{link(grp=g, sort="top", page="")}">{n} similar</a>' if n and n > 1 else ''
        out.append(f'<div class=c><a href="/t/{h}" target=_blank><img loading=lazy src="/t/{h}"></a>'
                   f'<div><span class=s>{score:.2f}{tags}</span><span class=m>{html.escape((taken or "")[:10])}</span></div>'
                   f'<div><span>{dup}</span></div></div>')
    out.append("</div><nav>")
    if p > 1: out.append(f'<a href="{link(page=p - 1)}">← previous</a>')
    out.append(f"<span class=m>page {p}</span>")
    if len(rows) > PER_PAGE: out.append(f'<a href="{link(page=p + 1)}">next →</a>')
    return "".join(out) + "</nav>"


class H(BaseHTTPRequestHandler):
    def guard(self):
        """Local browser: open. Anything that came through the tunnel: key required, API paths only."""
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0]
        if host in ("localhost", "127.0.0.1") and not self.headers.get("Cf-Ray") and not self.headers.get("Cf-Connecting-Ip"): return True
        ok = bool(KEY) and hmac.compare_digest(self.headers.get("Authorization") or "", "Bearer " + KEY) and re.match(r"/(api|e|t)/", self.path)
        if not ok: self.send_error(403)
        return bool(ok)

    def send_json(self, obj, status=200):
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store"); self.end_headers(); self.wfile.write(body)

    def do_GET(self):
        if not self.guard(): return
        u = urlparse(self.path)
        if u.path in ("/api/developed", "/api/applications") or re.fullmatch(r"/api/photo/[0-9a-f]{40}", u.path):
            db = connect()
            if u.path == "/api/applications":
                out = {"photos": applications(db), "counts": counts(db), "send": send_status()}
            elif u.path == "/api/developed":   # ?category=&album=&retouch=1&offset=&limit= : one page, newest first
                q = {k: v[0] for k, v in parse_qs(u.query).items()}
                try: off, lim = max(0, int(q.get("offset", 0))), max(1, min(100, int(q.get("limit", 24))))
                except ValueError: db.close(); return self.send_error(400)
                conds, args = [], []
                if q.get("category"): conds.append(f"{CAT} = ?"); args.append(q["category"])
                if q.get("album"): conds.append("e.hash IN (SELECT hash FROM album_items WHERE album = ?)"); args.append(q["album"])
                if q.get("retouch"): conds.append("e.retouch != ''")
                where = "WHERE " + " AND ".join(conds) if conds else ""
                out = {"tools": {k: {"label": l, "min": lo, "max": hi, "step": st} for k, (l, lo, hi, st) in TOOLS.items()},
                       "total": db.execute(f"SELECT count(*) {DEV} {where}", args).fetchone()[0], "counts": counts(db),
                       "photos": [photo_json(db, h) for h, in db.execute(f"SELECT e.hash {DEV} {where} ORDER BY e.raw DESC LIMIT ? OFFSET ?", args + [lim, off]).fetchall()]}
            else:
                out = photo_json(db, u.path[-40:])
            db.close()
            return self.send_json(out) if out else self.send_error(404)
        m = re.fullmatch(r"/t/([0-9a-f]{40})", u.path)  # hash-only path: no traversal possible
        if m:
            h = m.group(1)
            f = os.path.join(THUMBS, h[0], h[1], h[2], f"{h}_720x720_fit.jpg")
            if not os.path.isfile(f): return self.send_error(404)
            body, ctype, cache = open(f, "rb").read(), "image/jpeg", "max-age=86400"
        elif (m := re.fullmatch(r"/e/([0-9a-f]{40})", u.path)):
            db = connect(); row = db.execute("SELECT raw FROM edits WHERE hash = ?", (m.group(1),)).fetchone(); db.close()
            f = os.path.join(OUT_DIR, os.path.splitext(row[0])[0] + ".view.jpg") if row else ""
            if not os.path.isfile(f): return self.send_error(404)
            body, ctype, cache = open(f, "rb").read(), "image/jpeg", "no-store"   # changes after every edit
        elif (m := re.fullmatch(r"/edit/([0-9a-f]{40})", u.path)):
            body, ctype, cache = edit_page(m.group(1)).encode(), "text/html; charset=utf-8", "no-store"
        elif u.path == "/developed":
            body, ctype, cache = developed_page().encode(), "text/html; charset=utf-8", "no-store"
        elif u.path in ("/", "/queue", "/sanity", "/people"):
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            body = (page(q) if u.path == "/" else queue_page(q) if u.path == "/queue" else sanity_page(q) if u.path == "/sanity" else people_page()).encode()
            ctype, cache = "text/html; charset=utf-8", "no-store"
        else:
            return self.send_error(404)
        self.send_response(200)
        self.send_header("Content-Type", ctype); self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache); self.end_headers(); self.wfile.write(body)

    def do_POST(self):
        if not self.guard(): return
        # reject cross-site form posts
        origin = self.headers.get("Origin") or ""
        if origin and urlparse(origin).hostname not in ("localhost", "127.0.0.1"): return self.send_error(403)
        raw = self.rfile.read(int(self.headers.get("Content-Length", 0))).decode()
        if self.path == "/api/bulk":   # one action on many photos: {hashes, action, text}
            try:
                f = json.loads(raw)
                hs, act, text = [h for h in f["hashes"] if re.fullmatch(r"[0-9a-f]{40}", str(h))][:500], f["action"], str(f.get("text") or "").strip()[:500]
            except (ValueError, KeyError, TypeError): return self.send_error(400)
            if act not in ("approved", "rejected", "pending", "retouch", "album") or not hs or (act == "album" and not text): return self.send_error(400)
            db = connect(write=True)
            marks = ",".join("?" * len(hs))
            if act == "album":
                db.executemany("INSERT OR IGNORE INTO album_items(album, hash) VALUES(?, ?)", [(text, h) for h in hs])
            elif act == "retouch":   # back to the editor: out of the outgoing batch, and the remark is kept as a lesson for the AI
                db.execute(f"UPDATE edits SET retouch = ? WHERE hash IN ({marks})", [text or "yes"] + hs)
                db.execute(f"UPDATE decisions SET status = 'pending' WHERE decision != 'reject' AND uploaded_at IS NULL AND hash IN ({marks})", hs)
                if text: db.executemany("INSERT INTO feedback(hash, source, text) VALUES(?, 'me', ?)", [(h, text) for h in hs])
            else:   # the human gate; never touches what the judge or the consent gate rejected
                db.execute(f"UPDATE decisions SET status = ?, reviewed_at = datetime('now') WHERE decision != 'reject' AND hash IN ({marks})", [act] + hs)
                if act == "approved": db.execute(f"UPDATE edits SET retouch = '' WHERE hash IN ({marks})", hs)
            db.commit()
            out = {"photos": [x for x in (photo_json(db, h) for h in hs) if x], "counts": counts(db)}
            db.close()
            return self.send_json(out)
        if self.path == "/api/agency":   # what the agency answered: {hash, service, status, text}
            try: f = json.loads(raw); h, s, st, text = str(f["hash"]), str(f["service"]), f["status"], str(f.get("text") or "").strip()[:500]
            except (ValueError, KeyError, TypeError): return self.send_error(400)
            if st not in ("ready", "sent", "accepted", "rejected") or not re.fullmatch(r"[0-9a-f]{40}", h): return self.send_error(400)
            db = connect(write=True)
            # ready = not uploaded yet, sent = uploaded and waiting, accepted / rejected = the agency's answer (which implies sent)
            db.execute("""UPDATE decisions SET agency_status = ?, uploaded_at = CASE WHEN ? = 'ready' THEN NULL ELSE ifnull(uploaded_at, datetime('now')) END
                          WHERE hash = ? AND service = ? AND decision != 'reject' AND status = 'approved'""",
                       (st if st in ("accepted", "rejected") else "", st, h, s))
            if st == "rejected" and text: db.execute("INSERT INTO feedback(hash, source, text) VALUES(?, ?, ?)", (h, s, text))
            db.commit()
            out = {"photos": applications(db), "counts": counts(db), "send": send_status()}
            db.close()
            return self.send_json(out)
        if self.path == "/api/budget":   # the monthly cap on model calls, in $: {cap}
            try: cap = float(json.loads(raw)["cap"])
            except (ValueError, KeyError, TypeError): return self.send_error(400)
            if not 0 <= cap <= 500: return self.send_error(400)   # ponytail: a fat-finger guard, not a policy
            db = connect(write=True)
            pilot.spend(db)   # makes the settings table
            db.execute("INSERT OR REPLACE INTO settings VALUES('budget', ?)", (str(cap),)); db.commit()
            out = {"counts": counts(db)}
            db.close()
            return self.send_json(out)
        if self.path == "/api/send":   # start the real upload in the background; /api/applications reports how it goes
            global SENDING
            try: services = [str(s) for s in json.loads(raw)["services"]]
            except (ValueError, KeyError, TypeError): return self.send_error(400)
            known = {f[:-5] for f in os.listdir(os.path.join(ROOT, "rules")) if f.endswith(".json")} - {"tags"}
            if not services or not set(services) <= known: return self.send_error(400)
            if not send_status()["running"]:
                SENDING = subprocess.Popen([UV, "run", os.path.join(ROOT, "pilot.py"), "upload", "--send", "--services", ",".join(services)],
                                           stdout=open(SEND_LOG, "w"), stderr=subprocess.STDOUT, cwd=ROOT, stdin=subprocess.DEVNULL)
            return self.send_json({"send": {"running": True, "last": "starting…"}})
        api = self.path == "/api/edit"   # same edit action as the form, JSON in and out
        try: f = {k: v for k, v in json.loads(raw).items()} if api else {k: v[0] for k, v in parse_qs(raw, keep_blank_values=True).items()}
        except (ValueError, AttributeError): return self.send_error(400)
        if api: self.path = "/edit"
        db = connect(write=True)
        if self.path == "/decide" and f.get("action") in ("approved", "rejected", "pending"):
            kws = [k.strip() for k in f.get("keywords", "").split(",") if k.strip()]
            db.execute("UPDATE decisions SET status = ?, title = ?, keywords = ?, reviewed_at = datetime('now') WHERE hash = ? AND service = ?",
                       (f["action"], f.get("title", ""), json.dumps(kws), f.get("hash"), f.get("service")))
        elif self.path == "/sane" and f.get("action") in ("approved", "rejected", "pending"):
            db.execute("UPDATE descriptions SET status = ? WHERE hash = ?", (f["action"], f.get("hash")))
        elif self.path == "/edit" and re.fullmatch(r"[0-9a-f]{40}", f.get("hash", "")) and f.get("action") in ("save", "uncrop", "reset", "ai", "review"):
            h, act = f["hash"], f["action"]
            row = db.execute("SELECT raw, scene, json FROM edits WHERE hash = ?", (h,)).fetchone()
            if not row: db.close(); return self.send_error(404)
            if act in ("ai", "review"):
                db.close()   # pilot.py writes the edits itself
                cmd = [UV, "run", os.path.join(ROOT, "pilot.py"), "critique", "--hash", h] + (["--rounds", "1", "--prompt", str(f.get("prompt", ""))[:500]] if act == "ai" else [])
                subprocess.run(cmd, capture_output=True, timeout=180, cwd=ROOT, stdin=subprocess.DEVNULL)   # not the server's cwd: uv searches it for a project
                db = connect(write=True)
            else:
                e = json.loads(row[2])
                if act == "reset": e = {}
                else:
                    for k, (_, lo, hi, _) in TOOLS.items(): e[k] = max(lo, min(hi, float(f.get(k) or 0)))
                    if act == "uncrop": e.pop("crop", None)
                    try: c = [float(x) for x in str(f.get("crop") or "").split(",")]
                    except ValueError: c = []
                    if act == "save" and len(c) == 4 and c[2] - c[0] > 0.2 and c[3] - c[1] > 0.2:
                        l, t, r, b = e.get("crop") or [0, 0, 1, 1]   # drawn on the current crop, stored against the full frame
                        e["crop"] = [l + c[0] * (r - l), t + c[1] * (b - t), l + c[2] * (r - l), t + c[3] * (b - t)]
                db.execute("UPDATE edits SET json = ? WHERE hash = ?", (json.dumps(e), h)); db.commit()
                subprocess.run([os.path.join(ROOT, "develop"), os.path.join(RAW_DIR, row[0]), OUT_DIR, "auto", row[1], json.dumps(e)], capture_output=True, timeout=120, cwd=ROOT, stdin=subprocess.DEVNULL)
        elif self.path == "/person" and f.get("release_status") in ("none", "signed", "declined") and f.get("publish_rule") in ("ask", "allow", "never"):
            db.execute("UPDATE people SET release_status = ?, publish_rule = ?, release_file = ?, release_date = ?, guardian_signed = ? WHERE subj_uid = ?",
                       (f["release_status"], f["publish_rule"], f.get("release_file", ""), f.get("release_date", ""), 1 if f.get("guardian_signed") else 0, f.get("subj_uid")))
        else:
            db.close(); return self.send_error(400)
        db.commit()
        out = photo_json(db, f.get("hash")) if api else None
        db.close()
        if api: return self.send_json(out)
        self.send_response(303); self.send_header("Location", self.headers.get("Referer") or "/"); self.end_headers()

    def log_message(self, *a): pass


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8765
    migrate()
    print(f"http://127.0.0.1:{port}", flush=True)
    ThreadingHTTPServer(("127.0.0.1", port), H).serve_forever()
