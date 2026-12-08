# /// script
# requires-python = ">=3.11"
# dependencies = ["anthropic>=2", "google-genai>=1", "pydantic>=2"]
# ///
"""Stock pilot: describe + sanity-check shortlisted photos in one vision call, then, only for photos approved
in review.py (/sanity), judge each one per service.

  uv run pilot.py describe --limit 200
  uv run pilot.py describe --people "Name One,Name Two" --limit 200
  uv run pilot.py describe --landscape --limit 300
  uv run pilot.py judge

Provider: Claude when ANTHROPIC_API_KEY is set (environment or .env next to this file), otherwise Gemini with
GEMINI_API_KEY (environment, .env here, or the Fin project's .env). Force one with MOMENTS_PROVIDER=claude|gemini,
pick the model with MOMENTS_MODEL.

Nothing is uploaded anywhere except the 720px thumbnail to that provider's API. Decisions land in the
`decisions` table as status 'pending' and wait for approval in review.py (/queue).
"""
import argparse, atexit, base64, json, os, re, shlex, shutil, sqlite3, subprocess, sys, threading, time
from concurrent.futures import ThreadPoolExecutor
from typing import List, Literal

ROOT = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(ROOT, "data", "moments.db")
FIN_ENV = os.path.expanduser("~/projects/income-share/.env")   # Gemini key lives with the Fin project
SHORTLIST = "p.best = 1 AND p.score >= 0.7 AND p.utility = 0 AND COALESCE(p.soft, 0) = 0"
# what a shoot's "selected" means: best frame of its group, in focus, above a modest score (0.7 is the stock cut)
GALLERY = "p.best = 1 AND p.utility = 0 AND p.score >= 0.5 AND COALESCE(p.soft, 0) = 0 AND NOT EXISTS (SELECT 1 FROM picks k WHERE k.hash = p.hash AND k.keep = 0)"
PICKS = "CREATE TABLE IF NOT EXISTS picks(hash TEXT PRIMARY KEY, keep INT, reason TEXT)"   # the cull verdict; a row by hand overrides the model
WORKERS = 4   # parallel model calls
NAS, ORIGINALS = "ozelen@192.168.1.185", "/mnt/lake/photoprism/originals/"
RAW_DIR, OUT_DIR = os.path.join(ROOT, "data", "raw"), os.path.join(ROOT, "data", "export")
UP_DIR = os.path.join(ROOT, "data", "upload")
INBOX = os.path.expanduser("~/Library/Mobile Documents/com~apple~CloudDocs/Moments")   # iCloud Drive: one folder per set
PHOTO_EXT = {".cr3": "raw", ".cr2": "raw", ".dng": "raw", ".arw": "raw", ".nef": "raw", ".raf": "raw", ".jpg": "jpg", ".jpeg": "jpg", ".heic": "heic"}
# Shutterstock's contributor categories; also the filter in the app
CATEGORIES = ["Abstract", "Animals/Wildlife", "Arts", "Backgrounds/Textures", "Beauty/Fashion", "Buildings/Landmarks",
              "Business/Finance", "Education", "Food and Drink", "Healthcare/Medical", "Holidays", "Industrial", "Interiors",
              "Miscellaneous", "Nature", "Objects", "Parks/Outdoor", "People", "Religion", "Science", "Signs/Symbols",
              "Sports/Recreation", "Technology", "Transportation", "Vintage"]
# contributor upload endpoints: Shutterstock = FTPS with the account login, Adobe = SFTP with the id/password from its upload page
STOCK = {"shutterstock": ("ftps", "ftps.shutterstock.com"), "adobe": ("sftp", "sftp.contributor.adobestock.com")}

SCHEMA = """
CREATE TABLE IF NOT EXISTS descriptions(hash TEXT PRIMARY KEY, model TEXT, json TEXT, created TEXT DEFAULT CURRENT_TIMESTAMP,
  status TEXT DEFAULT 'pending');   -- pending | approved | rejected: the human sanity gate, judge runs on approved only
CREATE TABLE IF NOT EXISTS decisions(
  hash TEXT, service TEXT,
  decision TEXT,            -- commercial | editorial | reject  (after the consent gate)
  model_decision TEXT,      -- what the judge said before the consent gate
  reasons TEXT,             -- json list
  blocked_by TEXT,          -- json list of people / unknown faces that stop commercial use
  title TEXT, keywords TEXT, -- keywords: json list, already within the service's limits
  status TEXT DEFAULT 'pending',   -- pending | approved | rejected   (set by a human in review.py)
  reviewed_at TEXT,
  PRIMARY KEY(hash, service));
-- one row per developed photo: json = per-photo corrections for ./develop (see develop.swift), notes = last AI remark
CREATE TABLE IF NOT EXISTS edits(hash TEXT PRIMARY KEY, raw TEXT, scene TEXT, json TEXT DEFAULT '{}', notes TEXT DEFAULT '');
-- what came back: an agency's rejection reason (source = service) or the photographer's retouch remark (source = 'me');
-- lessons() feeds these into the next describe / judge / critique prompts
CREATE TABLE IF NOT EXISTS feedback(hash TEXT, source TEXT, text TEXT, created TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS album_items(album TEXT, hash TEXT, PRIMARY KEY(album, hash));
-- the photographer's own words about a set (from the .txt / .md files dropped next to the photos); given to describe
CREATE TABLE IF NOT EXISTS album_notes(album TEXT PRIMARY KEY, text TEXT);
-- one row per run of a step that called a model; `status` turns it into money
CREATE TABLE IF NOT EXISTS usage(ts TEXT DEFAULT CURRENT_TIMESTAMP, cmd TEXT, model TEXT, calls INT, tin INT, tout INT, note TEXT DEFAULT '');
"""


def read_env(path, only=None):
    if os.path.exists(path):
        for line in open(path):
            k, sep, v = line.strip().partition("=")
            if sep and k and not k.startswith("#") and (only is None or k in only):
                os.environ.setdefault(k, v.strip().strip("'\""))


def provider(model=None):
    """Returns (name, model, ask) where ask(fmt, system, text, image=None) -> (parsed or None, tokens_in, tokens_out)."""
    read_env(os.path.join(ROOT, ".env"))
    read_env(FIN_ENV, only={"GEMINI_API_KEY"})
    name = os.environ.get("MOMENTS_PROVIDER") or ("claude" if os.environ.get("ANTHROPIC_API_KEY") else "gemini")
    if name == "claude":
        if not os.environ.get("ANTHROPIC_API_KEY"): sys.exit("No ANTHROPIC_API_KEY in the environment or " + os.path.join(ROOT, ".env"))
        import anthropic
        c, model = anthropic.Anthropic(), os.environ.get("MOMENTS_MODEL", "claude-opus-5-5")

        def ask(fmt, system, text, image=None):
            content = [{"type": "text", "text": text}]
            if image: content.insert(0, {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": base64.standard_b64encode(image).decode()}})
            for attempt in range(5):
                try:
                    # the system prompt repeats across photos, so cache it
                    r = c.messages.parse(model=model, max_tokens=4000, output_format=fmt, messages=[{"role": "user", "content": content}],
                                         system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}])
                    return (None if r.stop_reason == "refusal" else r.parsed_output), r.usage.input_tokens, r.usage.output_tokens
                except anthropic.RateLimitError:
                    time.sleep(15 * (attempt + 1))
                except anthropic.APIStatusError as e:
                    if e.status_code < 500: raise
                    time.sleep(10 * (attempt + 1))
                except anthropic.APIConnectionError:
                    time.sleep(10 * (attempt + 1))
            return None, 0, 0
    else:
        if not os.environ.get("GEMINI_API_KEY"): sys.exit("No GEMINI_API_KEY in the environment, .env here, or " + FIN_ENV)
        from google import genai
        from google.genai import errors, types
        c, model = genai.Client(api_key=os.environ["GEMINI_API_KEY"]), model or os.environ.get("MOMENTS_MODEL", "gemini-3.8-flash")

        def ask(fmt, system, text, image=None):
            contents = ([types.Part.from_bytes(data=image, mime_type="image/jpeg")] if image else []) + [text]
            for attempt in range(5):
                try:
                    r = c.models.generate_content(model=model, contents=contents, config=types.GenerateContentConfig(
                        system_instruction=system, response_mime_type="application/json", response_schema=fmt))
                    u = r.usage_metadata
                    return r.parsed, (u.prompt_token_count or 0), (u.candidates_token_count or 0) + (u.thoughts_token_count or 0)   # thinking is billed as output; parsed is None when blocked
                except errors.APIError as e:
                    if e.code not in (429, 500, 502, 503, 504): raise
                    time.sleep(20 * (attempt + 1))
            return None, 0, 0
    used, lock, raw_ask = [0, 0, 0], threading.Lock(), ask

    def ask(*a, **k):
        r = raw_ask(*a, **k)
        with lock: used[0] += 1; used[1] += r[1]; used[2] += r[2]
        return r

    def record():   # ponytail: written once at exit, so a killed run leaves no row; per-call rows if that ever matters
        if used[0]:
            with sqlite3.connect(DB) as db: db.execute("INSERT INTO usage(cmd, model, calls, tin, tout) VALUES(?,?,?,?,?)", (sys.argv[1], model, *used))
    atexit.register(record)
    return name, model, ask


def models():
    from pydantic import BaseModel, Field

    class Look(BaseModel):   # how to develop the RAW; the model picks settings, code does every pixel change
        scene_light: Literal["daylight", "overcast", "golden_hour", "backlit_sun", "night", "dark_subject", "high_key"]
        crop_box: List[float]              # [left, top, right, bottom] fractions of the frame; [] = framing is fine

    class Description(Look):
        summary: str                       # one factual sentence
        subjects: List[str]
        setting: str
        location_guess: str                # "" when not evident
        people_count: int                  # all people visible, including backs and distant figures
        recognizable_people: int           # people a viewer who knows them could identify
        minors_visible: bool
        logos_or_brands: List[str]
        visible_text: List[str]
        property_or_artwork: List[str]     # distinctive private buildings, interiors, artworks, designs
        sensitive_content: bool
        technical_issues: List[str]        # only what is visible at this size
        commercial_concepts: List[str]
        stock_appeal: int = Field(ge=1, le=5)  # 1 (snapshot) .. 5 (clear commercial use); Gemini rejects integer enums
        title: str
        category: Literal[tuple(CATEGORIES)]   # the single best fit
        candidate_keywords: List[str]      # 30-50, most important first
        sanity: Literal["pass", "fail"]    # generic, agency-independent: worth a per-service look at all?
        sanity_reasons: List[str]

    class Decision(BaseModel):
        decision: Literal["commercial", "editorial", "reject"]
        reasons: List[str]
        title: str
        keywords: List[str]

    class Cat(BaseModel):
        category: Literal[tuple(CATEGORIES)]

    class Edit(BaseModel):   # corrections relative to the developed image the model is looking at
        ok: bool                 # true = nothing worth changing
        notes: str
        ev: float; contrast: float; shadows: float; vibrance: float; saturation: float; warmth: float; rotate: float
        crop: List[float]

    class Taste(Edit):   # the editor's pass for the gallery: what the picture is about first, then corrections that serve it
        intent: str
        stars: int = Field(ge=1, le=5)
        scene_light: Literal["daylight", "overcast", "golden_hour", "backlit_sun", "night", "dark_subject", "high_key"]
        tint: float; highlights: float; clarity: float; vignette: float
        heal: List[List[float]]

    return Description, Decision, Look, Edit, Cat, Taste


LOOK = """Say how this frame should be developed. scene_light: "daylight", "overcast", "golden_hour" (low warm sun, not in frame), "backlit_sun" (sun or its glare in frame), "night", "dark_subject" (the subject is clearly darker than a bright background and should be readable, not a deliberate silhouette), or "high_key" (fog, snow, bright mist). crop_box: only when a tighter crop clearly makes a stronger stock photo (dead space, distracting edge objects), give [left, top, right, bottom] as fractions 0..1 of the frame, keeping at least 60% of it; otherwise an empty list."""

CRITIQUE = """You are the second look at a photo that was developed automatically from RAW for stock submission. \
Aim for a natural, clean, well-exposed result: level horizon, upright verticals, readable shadows, no harsh contrast. \
Give corrections as changes relative to the image you see, 0 for no change, and be conservative:
- ev: exposure in stops, -1..1 (positive = brighter)
- contrast: -0.15..0.15 (negative = softer)
- shadows: -0.4..0.4 (positive lifts dark areas)
- vibrance: -0.3..0.3 (boosts muted colours only)
- saturation: -0.3..0.3 (all colours)
- warmth: kelvin shift, -800..800 (positive = warmer)
- rotate: degrees to turn the picture clockwise, -5..5. A horizon that drops towards the right needs a negative value.
- crop: [left, top, right, bottom] fractions of this image for a clearly stronger framing, else an empty list.
Set ok to true (and every number to 0) when the image needs nothing. notes: one short sentence on what you changed and why. \
If the photographer gives an instruction, follow it and set ok to false."""

TASTE_MODEL = os.environ.get("MOMENTS_TASTE_MODEL", "gemini-4-carbon")   # the strongest model, used only where judgement matters
TASTE = """You are a photo editor with taste, finishing one frame for the photographer's own gallery. You see the current \
automatic development of a RAW file. Work the way a thoughtful editor does, not the way an auto-enhance button does.

First decide what this picture is about and the mood it should carry, and say it in one sentence (intent). Every \
correction must serve that; a correction that does not is left at 0. Do not normalise: low sun stays warm and deep, shade may \
stay cool, a silhouette stays dark, haze stays soft, a quiet picture stays quiet. Skin must stay believable. Prefer \
restraint: this photographer found the earlier automatic edits too contrasty and too saturated.

Crop like an editor, and only when it makes the picture stronger: remove dead space and edge distractions, put the \
subject where the eye lands, leave room in the direction of a gaze or movement, never cut through joints, and keep the \
place readable when the place is part of the story. Keep at least 60% of the frame.

Give corrections as changes relative to the image you see, 0 for no change:
- scene_light: the light this was shot in: "daylight", "overcast", "golden_hour" (low warm sun, not in frame), \
"backlit_sun" (sun or glare in frame), "night", "dark_subject" (subject clearly darker than a bright background and \
should be readable), "high_key". It sets the exposure target of the next development.
- ev: stops, -1..1. contrast: -0.15..0.15. shadows: -0.4..0.4 (positive lifts). vibrance, saturation: -0.3..0.3.
- warmth: kelvin, -800..800 (positive = warmer). tint: -15..15 (positive = more magenta).
- highlights: -0.5..0 (negative recovers bright areas). clarity: 0..0.3 (local contrast; rarely on faces).
- vignette: 0..0.5 (darkens corners to hold the eye; only when the picture wants it).
- rotate: degrees clockwise, -5..5. A horizon that drops towards the right needs a negative value.
- crop: [left, top, right, bottom] fractions of this image, else an empty list.
- heal: at most 5 small distractions worth removing (sensor dust, a stray tiny object, a blemish), each [x, y, radius] \
as fractions of the image width and height; usually an empty list.
- stars: 1..5, how strong the frame is once finished; be honest, most frames of a shoot are a 3.
- notes: one short sentence on what you changed and why.
When you look again at your own result, set ok to true (and every number to 0) if it now serves the intent."""

FINISH = {"tint": (-30, 30), "highlights": (-1, 0), "clarity": (0, 0.6), "vignette": (0, 1)}   # applied after the crop by develop
LIMITS = {"ev": 2, "contrast": 0.3, "shadows": 0.6, "vibrance": 0.5, "saturation": 0.5, "warmth": 2000, "rotate": 10}

DESCRIBE = """You are cataloguing a photo for stock-photography submission. Describe only what is visible; \
do not guess identities and do not name people. Count every person, and separately count those who are \
recognisable (face or other identifying features visible). List every logo, brand name, readable text, and any \
distinctive private property or artwork, because each of those can block commercial licensing. This is a 720px \
preview, so report only technical problems you can actually see at this size.

Then give a generic sanity verdict, independent of any agency. The preview is usually an unedited RAW render: dark, flat or dull exposure and colour are fixed in development and are NOT a reason to fail. "fail" only for a snapshot with no stock value, a defect editing cannot fix (missed focus, motion blur, clipped subject, heavy noise) or sensitive content. People, logos and property do not fail a photo here; they are handled later.\n\n""" + LOOK

JUDGE = """You decide whether one photo may be submitted to the stock agency "{service}" and prepare its metadata.

Agency rules:
{rules}

The contributor's own tag rules (these override the agency's where stricter):
{tag_rules}

Limits: {kmin}-{kmax} keywords, title at most {tmax} characters. Editorial submissions: {editorial}.

Decide:
- "commercial" when the photo has clear stock value and nothing in the description blocks commercial licensing \
apart from model releases (releases are checked separately from the consent records below, do not reject for them).
- "editorial" when it is only usable editorially and the agency allows that.
- "reject" when it has little stock value, has blocking technical issues, or breaks a rule that metadata cannot fix.
Give short concrete reasons. Write the final title and keywords following every rule above, keywords most important first."""


def thumb(h):
    with open(os.path.join(ROOT, "data", "thumbs", h[0], h[1], h[2], f"{h}_720x720_fit.jpg"), "rb") as f:
        return f.read()


def stage1():
    """Score, label and group near-duplicates for every thumbnail not seen yet. Local and free."""
    thumbs = os.path.join(ROOT, "data", "thumbs")
    for step in (["score", thumbs, DB], ["labels", thumbs, DB], ["focus", thumbs, DB], ["dedupe", DB]):
        r = subprocess.run([os.path.join(ROOT, "stage1")] + step, capture_output=True, text=True, cwd=ROOT, stdin=subprocess.DEVNULL)
        print("stage1", step[0], (r.stdout.strip().splitlines() or [r.stderr.strip()[-200:]])[-1], flush=True)


PP_SQL = r"""SELECT f.id, f.file_hash, p.photo_uid, f.file_primary, f.file_type, f.file_root, f.file_name, f.file_width, f.file_height,
       IFNULL(p.taken_at_local,\"\"), p.photo_type, p.photo_quality, p.photo_favorite, p.photo_private,
       p.photo_lat, p.photo_lng, IFNULL(p.photo_country,\"\"), IFNULL(p.place_id,\"\"), IFNULL(p.camera_id,0), IFNULL(p.lens_id,0),
       p.photo_iso, p.photo_f_number, p.photo_focal_length, IFNULL(p.photo_exposure,\"\"), p.deleted_at IS NOT NULL
FROM files f JOIN photos p ON p.id = f.photo_id
WHERE f.file_missing = 0 AND f.file_hash <> \"\" AND f.deleted_at IS NULL AND f.id > %d AND f.created_at < NOW() - INTERVAL 2 MINUTE ORDER BY f.id"""


def nas(script, data=None):
    return subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", NAS, script], input=data, capture_output=True, cwd=ROOT)


def shoot(db, h, day):
    """Put a photo that came in without a folder into its shoot: the album of photos taken on the same or the next day,
    named after the first day seen. An upload from a trip of consecutive days so ends up as one album."""
    # ponytail: joins by date only; two different shoots on adjacent days become one album, split by hand if it matters
    a = db.execute("""SELECT a.album FROM album_items a JOIN files f ON f.hash = a.hash WHERE a.album LIKE 'Shoot %'
                      AND date(f.taken_at) BETWEEN date(?, '-1 day') AND date(?, '+1 day') ORDER BY a.album LIMIT 1""", (day, day)).fetchone()
    album = a[0] if a else "Shoot " + day
    db.execute("INSERT OR IGNORE INTO album_items(album, hash) VALUES(?, ?)", (album, h))
    return album


PP_KINDS = {   # the PhotoPrism albums kept for every shoot: suffix -> which of the shoot's photos belong
    "all": "1",
    "selected": f"EXISTS (SELECT 1 FROM edits e JOIN photos p ON p.hash = e.hash WHERE e.hash = a.hash AND {GALLERY})",
    "stock": "EXISTS (SELECT 1 FROM decisions d WHERE d.hash = a.hash AND d.status = 'approved' AND d.decision != 'reject')"}


def pp_api():
    """PhotoPrism API caller (app password in .env), or None when there is no token."""
    import urllib.request
    read_env(os.path.join(ROOT, ".env"), ["PHOTOPRISM_TOKEN"])
    tok = os.environ.get("PHOTOPRISM_TOKEN")
    def call(method, path, body=None):
        r = urllib.request.Request("https://photo.zelen.uk/api/v1/" + path, method=method, data=None if method == "GET" else json.dumps(body or {}).encode(),
                                   headers={"Authorization": "Bearer " + tok, "Content-Type": "application/json", "User-Agent": "moments-pipeline"})
        with urllib.request.urlopen(r, timeout=120) as f: return json.loads(f.read() or b"null")
    return call if tok else None


PP_EDITS = "CREATE TABLE IF NOT EXISTS pp_edits(hash TEXT PRIMARY KEY, name TEXT, mtime REAL, shown INT DEFAULT 0)"


def pp_edits(db):
    """Show the edits in PhotoPrism: each selected shoot photo's developed JPEG is written next to its RAW in originals
    (same name, .jpg), the folder is indexed so PhotoPrism stacks it with the RAW, and it is made the file PhotoPrism
    shows. Never overwrites a file this did not write. A re-rendered photo is written again.
    ponytail: a photo that later drops out of the selection keeps its JPEG there; delete by hand if that ever matters."""
    call = pp_api()
    if not call: return
    db.execute(PP_EDITS)
    rows = db.execute(f"""SELECT e.hash, e.raw, min(r.name), f.photo_uid, u.mtime FROM edits e JOIN photos p ON p.hash = e.hash
                          JOIN files f ON f.hash = e.hash JOIN files r ON r.photo_uid = f.photo_uid AND r.type = 'raw' AND r.root = '/'
                          LEFT JOIN pp_edits u ON u.hash = e.hash
                          WHERE {GALLERY} AND EXISTS (SELECT 1 FROM album_items a WHERE a.hash = e.hash AND a.album LIKE 'Shoot %')
                          GROUP BY e.hash""").fetchall()
    folders = set()
    for h, raw, rname, uid, sent in rows:
        local = os.path.join(OUT_DIR, os.path.splitext(raw)[0] + ".fix.jpg")
        if not os.path.exists(local) or os.path.getmtime(local) == sent: continue
        name = os.path.splitext(rname)[0] + ".jpg"
        # claim it first, so a parallel run does not write the same file; an unclaimed file that is already there is not ours
        mine = sent is not None or db.execute("INSERT OR IGNORE INTO pp_edits(hash, name) VALUES(?, ?)", (h, name)).rowcount
        db.commit()
        if not mine: continue
        d = shlex.quote(ORIGINALS + name)
        guard = "" if sent is not None else f"sudo -n test -e {d} && exit 3; "
        with open(local, "rb") as f:   # owned by PhotoPrism's user, like everything else in originals
            part = shlex.quote(ORIGINALS + os.path.dirname(name) + "/." + os.path.basename(name) + ".part")   # hidden until complete
            rc = nas(guard + f"sudo -n install -o 568 -g 568 -m 660 /dev/stdin {part} && sudo -n mv -f {part} {d}", f.read()).returncode
        if rc:
            if sent is None: db.execute("DELETE FROM pp_edits WHERE hash = ?", (h,)); db.commit()
            print(h[:10], "edited JPEG not written:", "a file with that name is already there" if rc == 3 else f"ssh {rc}", flush=True); continue
        db.execute("UPDATE pp_edits SET mtime = ?, shown = 0 WHERE hash = ?", (os.path.getmtime(local), h)); db.commit()
        folders.add(os.path.dirname(name))
    for folder in sorted(folders):   # blocking, like the import: PhotoPrism has to see the new files before they can be shown
        print(time.strftime("%F %T"), f"photoprism: indexing {folder}", flush=True)
        nas("""P=$(sudo -n k3s kubectl -n ix-photoprism-main get pods -o name | head -1)
sudo -n k3s kubectl -n ix-photoprism-main exec $P -- sh -c 'while ps -eo args | grep -q "^photoprism index"; do sleep 20; done
exec setpriv --reuid "$PHOTOPRISM_UID" --regid "$PHOTOPRISM_GID" --clear-groups photoprism index '%s""" % shlex.quote(shlex.quote(folder)))
    shown = 0
    for h, name, uid in db.execute("SELECT u.hash, u.name, min(f.photo_uid) FROM pp_edits u JOIN files f ON f.hash = u.hash WHERE u.shown = 0 AND u.mtime IS NOT NULL GROUP BY u.hash").fetchall():
        f = next((f for f in call("GET", "photos/" + uid)["Files"] if f.get("Root") == "/" and f["Name"] == name), None)
        if not f: continue   # not indexed yet: next run
        if not f.get("Primary"): call("POST", f"photos/{uid}/files/{f['UID']}/primary")
        db.execute("UPDATE pp_edits SET shown = 1 WHERE hash = ?", (h,)); db.commit(); shown += 1
    if shown: print(time.strftime("%F %T"), f"photoprism: {shown} photos now show their edit", flush=True)


def pp_albums(db):
    """Mirror every shoot into PhotoPrism albums '<shoot> - all / selected / stock' through its API (app password in .env,
    scope albums + photos). An album is created when it gets its first photo; rename it in PhotoPrism freely, it is
    tracked by id. A photo that stops qualifying is taken out of the album again (only ones this put there)."""
    call = pp_api()
    if not call: return
    db.executescript("""CREATE TABLE IF NOT EXISTS pp_albums(album TEXT, kind TEXT, uid TEXT, PRIMARY KEY(album, kind));
                        CREATE TABLE IF NOT EXISTS pp_album_items(uid TEXT, photo_uid TEXT, PRIMARY KEY(uid, photo_uid));""")
    for album, in db.execute("SELECT DISTINCT album FROM album_items WHERE album LIKE 'Shoot %'").fetchall():
        for kind, cond in PP_KINDS.items():
            uid = (db.execute("SELECT uid FROM pp_albums WHERE album = ? AND kind = ?", (album, kind)).fetchone() or [None])[0]
            want = {p for p, in db.execute(f"""SELECT DISTINCT f.photo_uid FROM album_items a JOIN files f ON f.hash = a.hash AND f.root != 'inbox'
                                               WHERE a.album = ? AND {cond}""", (album,))}
            have = {p for p, in db.execute("SELECT photo_uid FROM pp_album_items WHERE uid = ?", (uid or "",))}
            new, gone = sorted(want - have), sorted(have - want)
            for i in range(0, len(gone), 500):
                call("DELETE", f"albums/{uid}/photos", {"photos": gone[i:i + 500]})
                db.executemany("DELETE FROM pp_album_items WHERE uid = ? AND photo_uid = ?", [(uid, p) for p in gone[i:i + 500]]); db.commit()
            if gone: print(time.strftime("%F %T"), f"photoprism album '{album} - {kind}': -{len(gone)} photos", flush=True)
            if not new: continue
            if not uid:
                uid = call("POST", "albums", {"Title": f"{album} - {kind}"})["UID"]
                db.execute("INSERT INTO pp_albums VALUES(?, ?, ?)", (album, kind, uid)); db.commit()
            for i in range(0, len(new), 500):
                call("POST", f"albums/{uid}/photos", {"photos": new[i:i + 500]})
                db.executemany("INSERT OR IGNORE INTO pp_album_items VALUES(?, ?)", [(uid, p) for p in new[i:i + 500]]); db.commit()
            print(time.strftime("%F %T"), f"photoprism album '{album} - {kind}': +{len(new)} photos", flush=True)


def pp_import(db, force=False):
    """Start PhotoPrism's own import (the Library > Import button, files are moved into originals/<year>/<month>) once an
    upload into its import folder has settled: nothing written for 10 minutes and the same file count as on the last run,
    so a running upload or a running import is never joined. Files an import leaves behind do not trigger it again."""
    db.execute("CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT)")
    get = lambda k: (db.execute("SELECT v FROM meta WHERE k = ?", (k,)).fetchone() or [""])[0]
    count = "I=/mnt/lake/photoprism/import; echo $(sudo -n find $I -type f | wc -l) $(sudo -n find $I -type f -mmin -10 | wc -l)"
    n, fresh = nas(count).stdout.decode().split() or ("0", "0")
    settled = n != "0" and fresh == "0" and n == get("import_seen") and n != get("import_left")
    db.execute("INSERT OR REPLACE INTO meta VALUES('import_seen', ?)", (n,)); db.commit()
    if not (settled or (force and n != "0")): return
    print(time.strftime("%F %T"), f"import: starting PhotoPrism import of {n} files", flush=True)
    # as the server's own user, so the moved files keep its ownership
    r = nas("""P=$(sudo -n k3s kubectl -n ix-photoprism-main get pods -o name | head -1)
sudo -n k3s kubectl -n ix-photoprism-main exec $P -- sh -c 'exec setpriv --reuid "$PHOTOPRISM_UID" --regid "$PHOTOPRISM_GID" --clear-groups photoprism import' 2>&1 | tail -3""")
    left = nas(count).stdout.decode().split()[0]
    db.execute("INSERT OR REPLACE INTO meta VALUES('import_left', ?)", (left,)); db.commit()
    print(time.strftime("%F %T"), f"import: done, {left} files left in the import folder;", r.stdout.decode(errors="replace").strip()[-300:], flush=True)


def sync(db):
    """Change capture from PhotoPrism: take the file rows its index gained since the last run (by row id), copy their
    thumbnails, then score, label and group them. Read-only on the NAS, local and free: no model call.
    A folder that is not PhotoPrism's own year/month becomes an album, its .txt / .md files the notes for the set."""
    import gzip, re
    db.execute(PP_EDITS)
    pp_import(db)
    last = int((db.execute("SELECT v FROM meta WHERE k = 'pp_file_id'").fetchone() or [0])[0])
    # ponytail: additions only (row id watermark); edits and deletions made in PhotoPrism later are not followed.
    # gzip inside the pod: a plain kubectl exec stream gets cut silently, a cut gzip fails loudly. The 2 minute lag
    # lets PhotoPrism finish a photo (RAW row, then its JPEG) before we read it.
    r = nas("""P=$(sudo -n k3s kubectl -n ix-mariadb-photoprism get pods -o name | head -1)
sudo -n k3s kubectl -n ix-mariadb-photoprism exec $P -- sh -c 'mariadb -u"$MARIADB_USER" -p"$MARIADB_PASSWORD" -B -N photoprism -e "%s" | gzip -c'""" % (PP_SQL % last))
    if r.returncode: sys.exit("PhotoPrism query failed: " + r.stderr.decode()[-300:])
    new, albums = 0, {}
    for line in gzip.decompress(r.stdout).decode().splitlines():
        c = line.split("\t")
        if len(c) != 25: continue
        last = max(last, int(c[0]))
        if db.execute("SELECT 1 FROM files WHERE hash = ?", (c[1],)).fetchone(): continue
        if db.execute("SELECT 1 FROM pp_edits WHERE name = ?", (c[6],)).fetchone(): continue   # our own edited JPEG coming back
        db.execute("INSERT INTO files VALUES(" + ",".join("?" * 24) + ")", c[1:])
        new += 1
        folder = os.path.dirname(c[6])
        if c[3] == "1" and folder and not re.fullmatch(r"\d{4}(/\d{2})?", folder):
            db.execute("INSERT OR IGNORE INTO album_items(album, hash) VALUES(?, ?)", (folder.replace("/", " / "), c[1]))
            albums[folder] = albums.get(folder, 0) + 1
        elif c[3] == "1" and c[9][:4] > "1990":   # PhotoPrism's own year/month folder: group by the day it was taken
            a = shoot(db, c[1], c[9][:10]); albums[a] = albums.get(a, 0) + 1
    for folder in [a for a in albums if not a.startswith('Shoot ')]:
        t = nas("sudo -n find %s -maxdepth 1 -type f \\( -iname '*.txt' -o -iname '*.md' \\) -exec cat {} +" % shlex.quote(ORIGINALS + folder)).stdout.decode(errors="replace").strip()
        if t: db.execute("INSERT OR REPLACE INTO album_notes(album, text) VALUES(?, ?)", (folder.replace("/", " / "), t[:4000]))
    db.execute("INSERT OR REPLACE INTO meta VALUES('pp_file_id', ?)", (str(last),))
    db.commit()
    # thumbnails of every photo not scored yet; one PhotoPrism has not made yet is simply asked for again next run
    tdir = os.path.join(ROOT, "data", "thumbs")
    want = [f"{h[0]}/{h[1]}/{h[2]}/{h}_720x720_fit.jpg" for (h,) in db.execute(
        "SELECT f.hash FROM files f WHERE f.is_primary = 1 AND f.root != 'inbox' AND NOT EXISTS (SELECT 1 FROM photos p WHERE p.hash = f.hash)")]
    want = [w for w in want if not os.path.exists(os.path.join(tdir, w))]
    if want:
        ssh = subprocess.Popen(["ssh", "-o", "BatchMode=yes", NAS, "sudo -n tar -C /mnt/lake/photoprism/persist/cache/thumbnails -cf - --ignore-failed-read -T - 2>/dev/null"],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, cwd=ROOT)
        tar = subprocess.Popen(["tar", "-xf", "-", "-C", tdir], stdin=ssh.stdout, stderr=subprocess.DEVNULL, cwd=ROOT)
        ssh.stdin.write("\n".join(want).encode()); ssh.stdin.close(); tar.wait(); ssh.wait()
    got = sum(os.path.exists(os.path.join(tdir, w)) for w in want)
    print(time.strftime("%F %T"), f"sync: {new} new files, {got} of {len(want)} thumbnails, up to PhotoPrism file {last}", flush=True)
    if got: stage1()
    for a, n in albums.items(): print(f"album {a.replace('/', ' / ')!r}: +{n} photos", flush=True)
    busy = develop(db, 40)   # a batch per run, so a big shoot is worked off over the next runs
    # PhotoPrism re-reads the whole folder on index (1h24m for 1,669 files), so edits go over once the shoot is developed
    for step in (pp_albums,) if busy else (pp_edits, pp_albums):
        try: step(db)
        except Exception as e: print(step.__name__, "failed:", e, flush=True)


def ingest(db, source):
    """Take in what was dropped into the Moments folder: every folder is an album, its .txt / .md files are notes for
    the whole set. Copies each new photo here, makes its thumbnail, then scores, labels and groups near-duplicates.
    Free and local: no model call. Never deletes or changes anything in the source folder."""
    import hashlib
    try: walk = sorted(os.walk(source))
    except PermissionError: sys.exit(f"no access to {source} (macOS blocks background jobs from iCloud Drive)")
    if not os.path.isdir(source): sys.exit(f"{source} does not exist")
    os.makedirs(RAW_DIR, exist_ok=True)
    new = known = 0
    for folder, _, names in walk:
        album = os.path.relpath(folder, source).replace(os.sep, " / ") if folder != source else "Inbox"
        notes = "\n\n".join(open(os.path.join(folder, n), errors="replace").read().strip() for n in sorted(names)
                             if not n.startswith(".") and os.path.splitext(n)[1].lower() in (".txt", ".md"))
        if notes: db.execute("INSERT OR REPLACE INTO album_notes(album, text) VALUES(?, ?)", (album, notes[:4000]))
        for n in sorted(names):
            kind = PHOTO_EXT.get(os.path.splitext(n)[1].lower())
            if not kind or n.startswith("."): continue
            src = os.path.join(folder, n)
            sha = hashlib.sha1()
            with open(src, "rb") as f:   # reading also makes iCloud download a file that is still in the cloud
                for chunk in iter(lambda: f.read(1 << 20), b""): sha.update(chunk)
            h = sha.hexdigest()
            db.execute("INSERT OR IGNORE INTO album_items(album, hash) VALUES(?, ?)", (album, h))
            if db.execute("SELECT 1 FROM files WHERE hash = ?", (h,)).fetchone():   # same bytes as a photo already here or in PhotoPrism
                known += 1; db.commit(); continue
            stem, ext = os.path.splitext(n)
            local = os.path.join(RAW_DIR, n)
            if os.path.exists(local): local = os.path.join(RAW_DIR, f"{stem}_{h[:8]}{ext}")   # another photo with this name
            shutil.copyfile(src, local)
            t = os.path.join(ROOT, "data", "thumbs", h[0], h[1], h[2], f"{h}_720x720_fit.jpg")
            os.makedirs(os.path.dirname(t), exist_ok=True)
            subprocess.run(["sips", "-s", "format", "jpeg", "-s", "formatOptions", "85", "-Z", "720", local, "--out", t], capture_output=True, cwd=ROOT, stdin=subprocess.DEVNULL)
            if not os.path.exists(t): os.remove(local); print("skipped (cannot read)", src, flush=True); continue
            info = dict(l.strip().split(": ", 1) for l in subprocess.run(["sips", "-g", "creation", "-g", "pixelWidth", "-g", "pixelHeight", local],
                                                                          capture_output=True, text=True).stdout.splitlines() if ": " in l)
            taken = info.get("creation", "")
            taken = taken[:10].replace(":", "-") + taken[10:]   # 2022:08:24 14:31:42 -> 2022-08-24 14:31:42
            # photo_uid ties a photo to its RAW; here the dropped file is both
            db.execute("""INSERT INTO files(hash, photo_uid, is_primary, type, root, name, width, height, taken_at, private, deleted)
                          VALUES(?, ?, 1, ?, 'inbox', ?, ?, ?, ?, 0, 0)""",
                       (h, "in_" + h[:16], kind, os.path.basename(local), info.get("pixelWidth"), info.get("pixelHeight"), taken))
            db.commit(); new += 1
            print(f"{album}: {n}", flush=True)
    db.commit()
    print(f"ingested {new} new, {known} already known", flush=True)
    if new: stage1()
    for album, n, best in db.execute("""SELECT a.album, count(*), sum(p.best = 1 AND p.utility = 0) FROM album_items a JOIN files f ON f.hash = a.hash AND f.root = 'inbox'
                                        LEFT JOIN photos p ON p.hash = a.hash GROUP BY 1"""):
        print(f"album {album!r}: {n} photos, {best or 0} best of their group", flush=True)


def describe(db, limit, faces, people, landscape, album=""):
    Description = models()[0]
    name, model, ask = provider()
    print(f"provider {name}, model {model}")
    args = []
    if people:
        # only photos where every detected face is one of the named people (no unnamed or other faces)
        uids = [u for u, in db.execute(f"SELECT subj_uid FROM people WHERE name IN ({','.join('?' * len(people))})", people)]
        if len(uids) != len(people): sys.exit(f"not all of {people} found in the people table")
        marks = ",".join("?" * len(uids))
        face_filter = f"""AND EXISTS (SELECT 1 FROM markers m WHERE m.hash = p.hash AND m.invalid = 0)
                          AND NOT EXISTS (SELECT 1 FROM markers m WHERE m.hash = p.hash AND m.invalid = 0 AND m.subj_uid NOT IN ({marks}))"""
        args = uids
    else:
        face_filter = {"none": "AND NOT EXISTS (SELECT 1 FROM markers m WHERE m.hash = p.hash AND m.invalid = 0)",
                       "any": ""}[faces]
    shortlist = SHORTLIST
    if landscape:
        # stock candidates: no people by Apple's classifier or PhotoPrism faces, outdoor scene, lower score cut
        # (the photo that actually sold scored 0.55, under the 0.7 portrait-friendly cut)
        shortlist = "p.best = 1 AND p.utility = 0 AND p.score >= 0.3"
        face_filter = """AND NOT EXISTS (SELECT 1 FROM markers m WHERE m.hash = p.hash AND m.invalid = 0)
            AND EXISTS (SELECT 1 FROM labels l WHERE l.hash = p.hash
                        AND json_extract(l.json,'$.people') IS NULL AND json_extract(l.json,'$.adult') IS NULL
                        AND json_extract(l.json,'$.child') IS NULL AND json_extract(l.json,'$.crowd') IS NULL
                        AND (json_extract(l.json,'$.outdoor') IS NOT NULL OR json_extract(l.json,'$.land') IS NOT NULL
                             OR json_extract(l.json,'$.sky') IS NOT NULL))"""
        args = []
    if album:   # a set the photographer dropped in: their choice, so no score cut and faces allowed
        shortlist, face_filter, args = "p.best = 1 AND p.utility = 0", "AND EXISTS (SELECT 1 FROM album_items a WHERE a.hash = p.hash AND a.album = ?)", [album]
    notes = dict(db.execute("SELECT a.hash, n.text FROM album_items a JOIN album_notes n ON n.album = a.album"))
    rows = db.execute(f"""
        SELECT p.hash FROM photos p
        WHERE {shortlist} {face_filter}
          AND NOT EXISTS (SELECT 1 FROM descriptions d WHERE d.hash = p.hash)
          AND NOT EXISTS (SELECT 1 FROM files f WHERE f.hash = p.hash AND (f.private = 1 OR f.deleted = 1))
        ORDER BY substr(p.hash, 1, 8)      -- stable pseudo-random order, spreads across years
        LIMIT ?""", args + [limit]).fetchall()
    tin = tout = 0
    hashes = [h for h, in rows]
    with ThreadPoolExecutor(WORKERS) as ex:   # model calls in parallel, database writes here on the main thread
        system = DESCRIBE + lessons(db, "source != 'me'", [], "Stock agencies rejected this photographer's earlier submissions for these reasons; fail the sanity check when a photo has the same problem:")
        results = ex.map(lambda h: ask(Description, system, "Describe this photo." + ("\n\nThe photographer's notes about this set (trust them for places, names and dates):\n" + notes[h] if h in notes else ""), thumb(h)), hashes)
        for i, (h, (d, i_tok, o_tok)) in enumerate(zip(hashes, results), 1):
            tin += i_tok; tout += o_tok
            if d is None:
                print(f"{i}/{len(rows)} {h[:10]} skipped (refused or failed)", flush=True); continue
            db.execute("INSERT OR REPLACE INTO descriptions(hash, model, json) VALUES(?,?,?)", (h, model, d.model_dump_json()))
            db.commit()
            print(f"{i}/{len(rows)} {h[:10]} {d.sanity} appeal {d.stock_appeal}  {d.title[:60]}", flush=True)
    print(f"described {len(rows)}; tokens in {tin:,} out {tout:,}")


def look(db):
    """One small vision call for approved photos described before scene_light existed."""
    Look = models()[2]
    name, model, ask = provider()
    hashes = [h for h, in db.execute("SELECT hash FROM descriptions WHERE status = 'approved' AND json_extract(json,'$.scene_light') IS NULL")]
    tin = tout = 0
    with ThreadPoolExecutor(WORKERS) as ex:
        for h, (d, i_tok, o_tok) in zip(hashes, ex.map(lambda h: ask(Look, LOOK, "This is an unedited RAW preview.", thumb(h)), hashes)):
            tin += i_tok; tout += o_tok
            if d is None: continue
            db.execute("UPDATE descriptions SET json = json_patch(json, ?) WHERE hash = ?", (d.model_dump_json(), h)); db.commit()
            print(h[:10], d.scene_light, d.crop_box, flush=True)
    print(f"looks for {len(hashes)}; tokens in {tin:,} out {tout:,}")


PICK = """You are culling a photo shoot for the photographer's own gallery: keep the frames worth showing, drop the in-between ones. \
Drop a frame when the moment failed: the main person's face is hidden by a hand, hair or a turned-down head; eyes shut or mid-blink; \
an awkward in-between pose (bending over, climbing, fixing hair or clothes, mid-step); the subject is covered by a foreground blur or \
cut off by the frame edge; an animal whose head is out of focus or leaving the frame. Keep deliberate compositions: a silhouette, \
a back view towards scenery, a candid look away with the face readable. Scenery without people: keep unless it is plainly a throwaway. \
This is an unedited RAW preview: dark or flat exposure and colour are fixed later and are never a reason to drop. reason: a few words."""


def pick(db):
    """One small vision call per selected shoot photo: is the moment worth showing? Drops leave the selection at the next sync."""
    from pydantic import BaseModel

    class Pick(BaseModel):
        keep: bool
        reason: str

    name, model, ask = provider()
    hashes = [h for h, in db.execute(f"""SELECT p.hash FROM photos p WHERE {GALLERY} AND NOT EXISTS (SELECT 1 FROM picks k WHERE k.hash = p.hash)
                                         AND EXISTS (SELECT 1 FROM album_items a WHERE a.hash = p.hash AND a.album LIKE 'Shoot %')""")]
    tin = tout = 0
    with ThreadPoolExecutor(WORKERS) as ex:
        for h, (d, i_tok, o_tok) in zip(hashes, ex.map(lambda h: ask(Pick, PICK, "Keep or drop?", thumb(h)), hashes)):
            tin += i_tok; tout += o_tok
            if d is None: continue
            db.execute("INSERT OR REPLACE INTO picks VALUES(?,?,?)", (h, int(d.keep), d.reason)); db.commit()
            print(h[:10], "keep" if d.keep else "DROP", d.reason, flush=True)
    print(f"picked {len(hashes)} with {model}; tokens in {tin:,} out {tout:,}")


def merge(edits, d):
    """Add a correction made while looking at the current result to the stored edits."""
    out = dict(edits)
    for k, lim in LIMITS.items():
        out[k] = round(max(-lim, min(lim, edits.get(k, 0) + d.get(k, 0))), 3)
    f = dict(edits.get("finish") or {})
    for k, (lo, hi) in FINISH.items(): f[k] = round(max(lo, min(hi, f.get(k, 0) + (d.get(k) or 0))), 3)
    f = {k: v for k, v in f.items() if v}
    if f: out["finish"] = f
    if d.get("heal"): out["heal"] = [s for s in d["heal"] if len(s) == 3][:5]   # ponytail: recorded, not applied; develop has no heal yet
    c = d.get("crop") or []
    if len(c) == 4 and 0 <= c[0] < c[2] <= 1 and 0 <= c[1] < c[3] <= 1:
        l, t, r, b = edits.get("crop") or [0, 0, 1, 1]   # the new box is inside the current crop
        out["crop"] = [round(v, 4) for v in (l + c[0] * (r - l), t + c[1] * (b - t), l + c[2] * (r - l), t + c[3] * (b - t))]
    return out


def render(db, h):
    raw, scene, ej = db.execute("SELECT raw, scene, json FROM edits WHERE hash = ?", (h,)).fetchone()
    r = subprocess.run([os.path.join(ROOT, "develop"), os.path.join(RAW_DIR, raw), OUT_DIR, "auto", scene, ej], capture_output=True, text=True)
    return (r.stdout.splitlines() or [r.stderr.strip()])[0]


def develop(db, limit):
    """Approved photos with a RAW: copy the RAW from the NAS (read-only) and write the fixed JPEG to data/export."""
    os.makedirs(RAW_DIR, exist_ok=True); os.makedirs(OUT_DIR, exist_ok=True)
    # two ways in: approved for stock, or the best frame of its group in a shoot (developed for the gallery whether or
    # not it ever goes to an agency). ponytail: a shoot photo nobody described is developed as "daylight"; `look` or
    # `describe` gives it its real scene, then delete its edits row to redo it.
    # a shoot photo that no longer qualifies (missed focus, lost its group to a better frame) and that nobody worked on
    # loses its render, so "selected" stays what the rule says
    for h, raw in db.execute(f"""SELECT e.hash, e.raw FROM edits e JOIN photos p ON p.hash = e.hash
                                 WHERE NOT ({GALLERY}) AND e.notes = '' AND e.retouch = ''
                                   AND EXISTS (SELECT 1 FROM album_items a WHERE a.hash = e.hash AND a.album LIKE 'Shoot %')
                                   AND NOT EXISTS (SELECT 1 FROM descriptions d WHERE d.hash = e.hash)
                                   AND NOT EXISTS (SELECT 1 FROM decisions x WHERE x.hash = e.hash)""").fetchall():
        stem = os.path.join(OUT_DIR, os.path.splitext(raw)[0])
        for f in (stem + ".fix.jpg", stem + ".view.jpg", os.path.join(RAW_DIR, raw)):
            if os.path.exists(f): os.remove(f)
        db.execute("DELETE FROM edits WHERE hash = ?", (h,)); db.commit()
        print(h[:10], "no longer selected, render removed", flush=True)
    rows = db.execute(f"""SELECT p.hash, d.json, min(r.name) FROM photos p JOIN files f ON f.hash = p.hash
                         JOIN files r ON r.photo_uid = f.photo_uid AND r.type = 'raw' AND r.root = '/'
                         LEFT JOIN descriptions d ON d.hash = p.hash
                         WHERE NOT EXISTS (SELECT 1 FROM edits e WHERE e.hash = p.hash) AND f.private = 0 AND f.deleted = 0
                           AND ((d.status = 'approved' AND json_extract(d.json,'$.scene_light') IS NOT NULL)
                             OR ({GALLERY} AND EXISTS (SELECT 1 FROM album_items a WHERE a.hash = p.hash AND a.album LIKE 'Shoot %')))
                         GROUP BY p.hash ORDER BY p.hash LIMIT ?""", (limit,)).fetchall()
    for h, dj, name in rows:
        local = os.path.join(RAW_DIR, os.path.basename(name))
        if not os.path.exists(local):
            part = f"{local}.{os.getpid()}.part"   # copy under another name, so a parallel run never sees half a file
            with open(part, "wb") as f:   # names come from PhotoPrism's own index; quoted for the remote shell
                ok = subprocess.run(["ssh", "-o", "BatchMode=yes", NAS, "sudo -n cat " + shlex.quote(ORIGINALS + name)], stdout=f).returncode == 0
            if not ok: os.remove(part); print(h[:10], "RAW copy failed", flush=True); continue
            os.replace(part, local)
        d = json.loads(dj) if dj else {}
        took = db.execute("INSERT OR IGNORE INTO edits(hash, raw, scene, json) VALUES(?,?,?,?)",
                   (h, os.path.basename(name), d.get("scene_light") or "daylight", json.dumps(merge({}, {"crop": d.get("crop_box")})))).rowcount
        db.commit()
        if not took: continue   # another run (the scheduled one) got to it first
        out = render(db, h)
        if not os.path.exists(os.path.join(OUT_DIR, os.path.splitext(os.path.basename(name))[0] + ".fix.jpg")):
            db.execute("DELETE FROM edits WHERE hash = ?", (h,)); db.commit()   # no result: leave it for the next run
        print(h[:10], out, flush=True)
    return len(rows)


def critique(db, hashes, rounds, prompt, taste=0):
    """Review-and-retry: the model looks at the developed result, corrects it, looks again. Settings only, never pixels.
    taste = N: the editor's pass with the strongest model on the N best kept shoot photos it has not seen yet."""
    Edit = models()[5 if taste else 3]
    name, model, ask = provider(TASTE_MODEL if taste else None)
    if not hashes and taste:
        hashes = [h for h, in db.execute(f"""SELECT p.hash FROM photos p JOIN edits e ON e.hash = p.hash WHERE {GALLERY} AND e.notes = ''
            AND EXISTS (SELECT 1 FROM album_items a WHERE a.hash = p.hash AND a.album LIKE 'Shoot %') ORDER BY p.score DESC LIMIT ?""", (taste,))]
    if not hashes: hashes = [h for h, in db.execute("SELECT hash FROM edits ORDER BY hash")]
    tin = tout = 0
    system = (TASTE if taste else CRITIQUE) + lessons(db, "source = 'me'", [], "The photographer's remarks on earlier retouching, as a guide to their taste (apply only where relevant):")

    def one(h):
        nonlocal tin, tout
        own = sqlite3.connect(DB, timeout=30)   # each worker thread needs its own connection
        for n in range(rounds):
            raw, ej = own.execute("SELECT raw, json FROM edits WHERE hash = ?", (h,)).fetchone()
            with open(os.path.join(OUT_DIR, os.path.splitext(raw)[0] + ".view.jpg"), "rb") as f: image = f.read()
            text = "Corrections already applied: " + ej + ("\nPhotographer's instruction: " + prompt if prompt and n == 0 else "")
            d, i_tok, o_tok = ask(Edit, system, text, image)
            tin += i_tok; tout += o_tok
            if d is None or (d.ok and not (prompt and n == 0)):
                print(h[:10], f"round {n + 1}: ok", flush=True); break
            notes = d.notes
            if taste:
                notes = f"{d.stars}/5 · {d.intent} · {d.notes}"
                if n == 0: own.execute("UPDATE edits SET scene = ? WHERE hash = ?", (d.scene_light, h))
            own.execute("UPDATE edits SET json = ?, notes = ? WHERE hash = ?", (json.dumps(merge(json.loads(ej), d.model_dump())), notes, h)); own.commit()
            render(own, h)
            print(h[:10], f"round {n + 1}: {d.notes}", flush=True)
        own.close()

    with ThreadPoolExecutor(WORKERS) as ex: list(ex.map(one, hashes))
    print(f"critiqued {len(hashes)} with {model}; tokens in {tin:,} out {tout:,}")


def consent(db, h, desc):
    """Who stops commercial use. Deterministic: the judge model never decides on releases."""
    blocked = []
    faces = db.execute("""SELECT m.subj_uid, IFNULL(pe.name,''), IFNULL(pe.release_status,'none'), IFNULL(pe.publish_rule,'ask')
                          FROM markers m LEFT JOIN people pe ON pe.subj_uid = m.subj_uid
                          WHERE m.hash = ? AND m.invalid = 0""", (h,)).fetchall()
    never = any(rule == "never" for _, _, _, rule in faces)
    for subj, name, status, _ in faces:
        if not subj: blocked.append("unnamed face")
        elif status != "signed": blocked.append(f"{name}: no signed release")
    extra = desc["recognizable_people"] - len(faces)
    if extra > 0: blocked.append(f"{extra} recognisable person(s) not matched to a known face")
    return sorted(set(blocked)), never


def lessons(db, where, args, intro):
    """Feedback as a prompt block (newest 20, deduplicated), or '' when there is none yet."""
    rows = db.execute(f"SELECT text FROM feedback WHERE {where} GROUP BY text ORDER BY max(created) DESC LIMIT 20", args).fetchall()
    return "\n\n" + intro + "\n" + "\n".join("- " + t[:200] for t, in rows) if rows else ""


def categorize(db):
    """Backfill: one text-only call per approved description that has no category yet (new describes carry it already)."""
    Cat = models()[4]
    name, model, ask = provider()
    rows = db.execute("SELECT hash, json FROM descriptions WHERE status = 'approved' AND json_extract(json, '$.category') IS NULL").fetchall()
    tin = tout = 0
    with ThreadPoolExecutor(WORKERS) as ex:
        texts = [json.dumps({k: json.loads(j).get(k) for k in ("title", "summary", "subjects", "setting")}) for _, j in rows]
        for (h, _), (d, i_tok, o_tok) in zip(rows, ex.map(lambda t: ask(Cat, "Pick the single best stock-photo category for this photo.", t), texts)):
            tin += i_tok; tout += o_tok
            if d: db.execute("UPDATE descriptions SET json = json_set(json, '$.category', ?) WHERE hash = ?", (d.category, h)); db.commit()
    print(f"categorized {len(rows)}; tokens in {tin:,} out {tout:,}")


def upload(db, services, send):
    """Approved in /queue + developed + not sent yet: tag a copy with title and keywords, list it, and with --send transfer it.
    Without --send nothing leaves this Mac."""
    import csv, ftplib
    read_env(os.path.join(ROOT, ".env"))
    for col in ("uploaded_at TEXT", "agency_status TEXT DEFAULT ''"):
        if col.split()[0] not in [c[1] for c in db.execute("PRAGMA table_info(decisions)")]: db.execute(f"ALTER TABLE decisions ADD COLUMN {col}")
    for service in services:
        kind, host = STOCK[service]
        # everything the agency has not answered yet goes into the CSV; only what was never sent gets tagged and transferred
        rows = db.execute("""SELECT x.hash, x.decision, x.title, x.keywords, e.raw, ifnull(json_extract(d.json, '$.category'), ''), x.uploaded_at
                             FROM decisions x JOIN edits e ON e.hash = x.hash JOIN descriptions d ON d.hash = x.hash
                             WHERE x.service = ? AND x.status = 'approved' AND x.decision != 'reject' AND ifnull(x.agency_status, '') = ''
                             ORDER BY x.hash""", (service,)).fetchall()
        out = os.path.join(UP_DIR, service); os.makedirs(out, exist_ok=True)
        files = []
        # the CSV is for the agency's own "CSV" button on its submit page (after the files arrived): category and the
        # editorial flag are not read from the file. Shutterstock's header is its documented template; Adobe's is a guess.
        shutter = service == "shutterstock"
        with open(os.path.join(out, "metadata.csv"), "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["Filename", "Description", "Keywords", "Categories", "Editorial", "Mature content", "illustration"] if shutter else ["Filename", "Title", "Keywords", "Category", "Releases"])
            for h, dec, title, kws, raw, cat, sent in rows:
                stem = os.path.splitext(raw)[0]
                dst = os.path.join(out, stem + ".jpg")
                kws = ",".join(json.loads(kws))
                w.writerow([stem + ".jpg", title, kws, cat, "Yes" if dec == "editorial" else "No", "No", "No"] if shutter else [stem + ".jpg", title, kws, "", ""])
                if sent: continue
                subprocess.run([os.path.join(ROOT, "tag"), os.path.join(OUT_DIR, stem + ".fix.jpg"), dst, title, kws], check=True, cwd=ROOT, stdin=subprocess.DEVNULL)
                files.append((h, dst))
                print(f"{service} {dec:10} {stem}.jpg  {title}", flush=True)
        print(f"{service}: {len(files)} file(s) ready in {out}" + ("" if send else "  (dry run: add --send to transfer)"), flush=True)
        if not send or not files: continue
        user, pw = os.environ[service.upper() + "_USERNAME"], os.environ[service.upper() + "_PASSWORD"]
        if kind == "ftps":
            ftp = ftplib.FTP_TLS(host, user, pw, timeout=120); ftp.prot_p()
            for i, (h, f) in enumerate(files, 1):   # marked one by one, so a broken connection never re-sends what arrived
                with open(f, "rb") as fh: ftp.storbinary("STOR " + os.path.basename(f), fh)
                db.execute("UPDATE decisions SET uploaded_at = datetime('now') WHERE hash = ? AND service = ?", (h, service)); db.commit()
                print(f"{service}: sending {i} of {len(files)}", flush=True)
            ftp.quit()
        else:
            # ponytail: stock sftp + askpass instead of a paramiko dependency; BatchMode=no because -b would forbid the password
            askpass = os.path.join(UP_DIR, ".askpass")
            with open(askpass, "w") as f: f.write('#!/bin/sh\necho "$STOCK_PW"\n')
            os.chmod(askpass, 0o700)
            subprocess.run(["sftp", "-o", "BatchMode=no", "-o", "StrictHostKeyChecking=accept-new", "-b", "-", f"{user}@{host}"],
                           input="".join(f'put "{f}"\n' for _, f in files), text=True, check=True, cwd=ROOT,
                           env={**os.environ, "SSH_ASKPASS": askpass, "SSH_ASKPASS_REQUIRE": "force", "STOCK_PW": pw})
        # sftp batch is all-or-nothing here; ftps rows are already marked, so only fill the gaps
        db.executemany("UPDATE decisions SET uploaded_at = datetime('now') WHERE hash = ? AND service = ? AND uploaded_at IS NULL", [(h, service) for h, _ in files])
        db.commit()
        print(f"{service}: sent {len(files)}", flush=True)


def clean_keywords(kws, tags, limits):
    out, seen = [], set()
    banned = {k.lower() for k in tags.get("banned_keywords", [])}
    for k in list(tags.get("always_add", [])) + kws:
        k = " ".join(k.split())
        if tags.get("lowercase", True): k = k.lower()
        if not k or k.lower() in seen or k.lower() in banned: continue
        if any(s.lower() in k.lower() for s in tags.get("banned_substrings", [])): continue
        seen.add(k.lower()); out.append(k)
    return out[: limits["keywords_max"]]


def judge(db, services):
    Decision = models()[1]
    name, model, ask = provider()
    print(f"provider {name}, model {model}")
    tags = json.load(open(os.path.join(ROOT, "rules", "tags.json")))
    for service in services:
        rules = json.load(open(os.path.join(ROOT, "rules", f"{service}.json")))
        lim = rules["limits"]
        system = JUDGE.format(service=service, rules="\n".join("- " + r for r in rules["rules"]),
                              tag_rules="\n".join("- " + r for r in tags["rules"]),
                              kmin=lim["keywords_min"], kmax=lim["keywords_max"], tmax=lim["title_max_chars"],
                              editorial="allowed" if rules["editorial_allowed"] else "not accepted")
        system += lessons(db, "source = ?", [service], "This agency rejected the photographer's earlier submissions for these reasons; reject photos with the same problem:")
        rows = db.execute("""SELECT d.hash, d.json FROM descriptions d
                             WHERE d.status = 'approved' AND NOT EXISTS (SELECT 1 FROM decisions x WHERE x.hash = d.hash AND x.service = ?)""", (service,)).fetchall()
        # consent first, in code: no model call for photos that cannot be submitted to this service anyway
        todo, tin, tout = [], 0, 0
        for h, dj in rows:
            desc = json.loads(dj)
            blocked, never = consent(db, h, desc)
            if never or (blocked and not rules["editorial_allowed"]):
                why = "contains a person marked never publish" if never else "missing releases and this agency takes no editorial"
                save(db, h, service, "reject", None, [why], blocked, desc["title"], [])
            else:
                todo.append((h, dj, blocked))
        print(f"{service}: {len(rows) - len(todo)} settled by consent rules, {len(todo)} to judge", flush=True)
        with ThreadPoolExecutor(WORKERS) as ex:
            results = ex.map(lambda t: ask(Decision, system, "Photo description:\n" + t[1]), todo)
            for i, ((h, dj, blocked), (d, i_tok, o_tok)) in enumerate(zip(todo, results), 1):
                tin += i_tok; tout += o_tok
                if d is None:
                    print(f"{service} {i}/{len(todo)} {h[:10]} skipped", flush=True); continue
                reasons, final = list(d.reasons), d.decision
                kws = clean_keywords(d.keywords, tags, lim)
                if final == "commercial" and blocked:
                    final = "editorial"; reasons.append("commercial use blocked by missing releases")
                if final != "reject" and len(kws) < lim["keywords_min"]:
                    final = "reject"; reasons.append(f"only {len(kws)} usable keywords")
                save(db, h, service, final, d.decision, reasons, blocked, real_date(db, h, d.title)[: lim["title_max_chars"]], kws)
                print(f"{service} {i}/{len(todo)} {h[:10]} {final}", flush=True)
        print(f"{service}: tokens in {tin:,} out {tout:,}")


def real_date(db, h, title):
    """The judge sees no capture date and invents one for the editorial dateline: put the real one in."""
    day = db.execute("SELECT min(taken_at) FROM files WHERE hash = ?", (h,)).fetchone()[0]
    if not day: return title
    t = time.strptime(day[:10], "%Y-%m-%d")
    return re.sub(r" - [A-Z][a-z]+ \d{1,2}, \d{4}: ", f" - {time.strftime('%B', t)} {t.tm_mday}, {t.tm_year}: ", title, count=1)


def save(db, h, service, final, model_dec, reasons, blocked, title, kws):
    db.execute("""INSERT OR REPLACE INTO decisions(hash, service, decision, model_decision, reasons, blocked_by, title, keywords)
                  VALUES(?,?,?,?,?,?,?,?)""",
               (h, service, final, model_dec, json.dumps(reasons), json.dumps(blocked), title, json.dumps(kws)))
    db.commit()


OWNER = "Oleksiy Zelenyuk"   # the only person whose photos go out without a human look (said 2026-12-08); everyone else waits in /queue
BUDGET = 10   # default $ of model calls per month (the app can set another); past the cap `daily` only sends what is ready
DATELINE = re.compile(r"^[^:]{3,60} - [A-Z][a-z]+ \d{1,2}, \d{4}: ")   # Shutterstock's editorial caption form
# what `daily` may approve by itself: the model's own sanity pass, some commercial appeal (the 2s end up "data licensing
# only"), no minors, no face but the owner's, no person at all that face detection missed (back views included), and a RAW to develop
AUTO = f"""json_extract(d.json,'$.sanity') = 'pass' AND json_extract(d.json,'$.stock_appeal') >= 3 AND NOT json_extract(d.json,'$.minors_visible')
  AND NOT EXISTS (SELECT 1 FROM markers m LEFT JOIN people pe ON pe.subj_uid = m.subj_uid WHERE m.hash = d.hash AND m.invalid = 0 AND ifnull(pe.name,'') != '{OWNER}')
  AND json_extract(d.json,'$.people_count') <= (SELECT count(*) FROM markers m WHERE m.hash = d.hash AND m.invalid = 0)
  AND EXISTS (SELECT 1 FROM files f JOIN files r ON r.photo_uid = f.photo_uid AND r.type = 'raw' AND r.root = '/' WHERE f.hash = d.hash AND f.private = 0 AND f.deleted = 0)"""


def spend(db):
    """(model spend this month, the monthly cap) in $. The cap is a row in the database so the app can raise it."""
    db.execute("CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT)")
    spent = sum(cost(m, d, i, o) or 0 for m, d, i, o in db.execute("SELECT model, substr(ts,1,10), tin, tout FROM usage WHERE substr(ts,1,7) = ?", (time.strftime("%Y-%m"),)))
    cap = db.execute("SELECT value FROM settings WHERE key = 'budget'").fetchone()
    return spent, float(cap[0]) if cap else BUDGET


def alert(db, spent, cap):
    """A macOS notification at 80% and at 100% of the cap, once each per month and cap."""
    level = 100 if spent >= cap else 80 if spent >= 0.8 * cap else 0
    mark = f"{time.strftime('%Y-%m')}:{cap:g}:{level}"
    if not level or db.execute("SELECT 1 FROM settings WHERE key = 'budget_alert' AND value = ?", (mark,)).fetchone(): return
    text = f"Model spend ${spent:.2f} of ${cap:g} this month." + (" Daily run now only sends what is ready; raise the cap in app.zelen.uk > Moments." if level == 100 else "")
    subprocess.run(["osascript", "-e", f'display notification "{text}" with title "Moments budget"'], stdin=subprocess.DEVNULL)
    db.execute("INSERT OR REPLACE INTO settings VALUES('budget_alert', ?)", (mark,)); db.commit()


def daily(db, limit, send):
    """The unattended day, at most `limit` photos: describe more when the stock of candidates runs low, approve what AUTO
    allows, develop, correct, judge for Shutterstock, send. Files land by FTPS; the portal's CSV and Submit are the agent's."""
    spent, cap = spend(db)   # ponytail: usage rows land when a run exits, so this is the spend up to the previous run
    print(time.strftime("%Y-%m-%d %H:%M:%S"), f"daily: ${spent:.2f} of ${cap:g} spent this month", flush=True)
    alert(db, spent, cap)
    if spent < cap:
        if db.execute(f"SELECT count(*) FROM descriptions d WHERE d.status = 'pending' AND {AUTO}").fetchone()[0] < limit:
            describe(db, limit * 2, "none", [], True)
            describe(db, limit // 2, "none", [OWNER], False)
        db.execute(f"""UPDATE descriptions SET status = 'approved' WHERE hash IN (SELECT d.hash FROM descriptions d WHERE d.status = 'pending' AND {AUTO}
                       ORDER BY json_extract(d.json,'$.stock_appeal') DESC, d.hash LIMIT ?)""", (limit,)); db.commit()
        look(db)   # older descriptions carry no scene_light, and develop waits for it
        develop(db, limit)
        # the 10-minute sync develops too, so "fresh" is whatever is developed, unremarked and not sent yet
        fresh = [h for h, in db.execute("""SELECT e.hash FROM edits e JOIN descriptions d ON d.hash = e.hash WHERE d.status = 'approved' AND e.notes = ''
                                           AND NOT EXISTS (SELECT 1 FROM decisions x WHERE x.hash = e.hash AND x.uploaded_at IS NOT NULL) LIMIT ?""", (limit * 2,))]
        if fresh: critique(db, fresh, 2, "")   # never with an empty list: that means "every developed photo"
        categorize(db)   # older descriptions carry no category, and the portal will not submit without one
        judge(db, ["shutterstock"])
        for h, dec, title in db.execute(f"""SELECT x.hash, x.decision, x.title FROM decisions x JOIN descriptions d ON d.hash = x.hash
                                            WHERE x.service = 'shutterstock' AND x.status = 'pending' AND x.decision != 'reject' AND {AUTO}""").fetchall():
            if dec == "editorial" and not DATELINE.match(title): continue   # stays in /queue: it would be rejected for the caption
            db.execute("UPDATE decisions SET status = 'approved', reviewed_at = datetime('now') WHERE hash = ? AND service = 'shutterstock'", (h,))
        db.commit()
    upload(db, ["shutterstock"], send)


def result(db, service, name, state, note):
    """What the agency did with a file: accepted | rejected (the two answers review.py knows), with the agency's own words.
    A rejection also becomes a lesson for this agency's judge (feedback, source = service), with the photo's title as the example.
    ponytail: "AI generated" is skipped by name, the one known false flag on a real photo; a per-lesson off switch if more kinds turn up."""
    if state not in ("accepted", "rejected"): sys.exit("result <file> accepted|rejected [the agency's reason]")
    hashes = [h for h, in db.execute("SELECT hash FROM edits WHERE raw LIKE ?", (os.path.splitext(name)[0] + ".%",))]
    n = 0
    for h in hashes:
        n += db.execute("UPDATE decisions SET agency_status = ?, agency_note = ? WHERE service = ? AND hash = ?", (state, note, service, h)).rowcount
        db.execute("DELETE FROM feedback WHERE hash = ? AND source = ?", (h, service))   # the daily task reports the same result more than once
        if state == "rejected" and note and "ai generated" not in note.lower():
            title = (db.execute("SELECT json_extract(json, '$.title') FROM descriptions WHERE hash = ?", (h,)).fetchone() or [""])[0]
            db.execute("INSERT INTO feedback(hash, source, text) VALUES(?, ?, ?)", (h, service, f"{note}: {title}"))
    db.commit()
    print(name, state if n else "NOT FOUND")


# $ per million tokens (input, output), by the first day the price applies. Google's intro rate for 3.8 Flash ends 2026-12-31.
PRICES = {"gemini-3.8-flash": [("2027-01-01", 1.50, 7.50), ("", 0.75, 3.75)], "gemini-4-carbon": [("2026-12-01", 4, 20), ("", 2, 10)]}


def cost(model, day, tin, tout):
    for since, pin, pout in PRICES.get(model, []):
        if day >= since: return (tin * pin + tout * pout) / 1e6
    return None   # unknown model: tokens are still shown


def status(db):
    """Where every photo stands, whether the sync is healthy, and what the model calls cost."""
    one = lambda q: db.execute(q).fetchone()[0]
    print("photos", f"{one('SELECT count(*) FROM photos'):,}", "| scored", f"{one('SELECT count(*) FROM photos WHERE score IS NOT NULL'):,}",
          "| failed to read", one("SELECT count(*) FROM photos WHERE err IS NOT NULL"), "| missed focus", f"{one('SELECT count(*) FROM photos WHERE soft = 1'):,}")
    for album, in db.execute("SELECT DISTINCT album FROM album_items WHERE album LIKE 'Shoot %' ORDER BY 1"):
        n = lambda where: db.execute(f"SELECT count(*) FROM album_items a JOIN photos p ON p.hash = a.hash WHERE a.album = ? AND {where}", (album,)).fetchone()[0]
        print(f"{album}: {n('1')} photos, {n(GALLERY)} selected, {n('EXISTS (SELECT 1 FROM picks k WHERE k.hash = p.hash AND k.keep = 0)')} dropped by the judge,",
              f"{n('EXISTS (SELECT 1 FROM edits e WHERE e.hash = p.hash)')} developed, {n('EXISTS (SELECT 1 FROM pp_edits x WHERE x.hash = p.hash AND x.shown = 1)')} edited in PhotoPrism")
    print("stock:", ", ".join(f"{n} {st}" for st, n in db.execute("SELECT status, count(*) FROM descriptions GROUP BY 1")), "described;",
          ", ".join(f"{n} {sv} {st}" for sv, st, n in db.execute("SELECT service, status, count(*) FROM decisions GROUP BY 1, 2")) or "no decisions")
    log = os.path.join(ROOT, "data", "sync.log")
    lines = open(log, errors="replace").read().splitlines() if os.path.exists(log) else []
    runs = [l for l in lines if " sync: " in l]
    late = not runs or time.time() - time.mktime(time.strptime(runs[-1][:19], "%Y-%m-%d %H:%M:%S")) > 1800
    print("sync:", runs[-1] if runs else "never ran", "<-- STALE, should run every 10 min" if late else "")
    for l in [l for l in lines[-300:] if "failed" in l or "Traceback" in l or "Error" in l][-5:]: print("  recent problem:", l)
    print(f"disk: {shutil.disk_usage(ROOT).free / 1e9:.0f} GB free")
    total, priced = 0, True
    print("model spend (month, step, model: calls, tokens in / out, $):")
    for month, cmd, model, calls, tin, tout, c in db.execute("""SELECT substr(ts,1,7), cmd, model, sum(calls), sum(tin), sum(tout), NULL FROM usage GROUP BY 1, 2, 3 ORDER BY 1, 2"""):
        c = sum(cost(model, d, i, o) or 0 for d, i, o in db.execute("SELECT substr(ts,1,10), tin, tout FROM usage WHERE substr(ts,1,7) = ? AND cmd = ? AND model = ?", (month, cmd, model)))
        priced &= model in PRICES; total += c
        print(f"  {month} {cmd:<10} {model}: {calls or '?'} calls, {tin:,} / {tout:,}, ${c:.2f}" + ("" if model in PRICES else " (no price known)"))
    print(f"  total ${total:.2f}" + ("" if priced else ", without the unpriced models"))


def demo():
    """Self-check for the parts that need no API call."""
    lim = {"keywords_max": 3}
    tags = {"lowercase": True, "banned_keywords": ["photo"], "banned_substrings": ["nikon"], "always_add": []}
    assert clean_keywords(["Cat", "cat ", "photo", "Nikon D5", "grey  fur", "pet", "animal"], tags, lim) == ["cat", "grey fur", "pet"]
    db = sqlite3.connect(":memory:")
    db.executescript("CREATE TABLE markers(hash, invalid, subj_uid); CREATE TABLE people(subj_uid, name, release_status, publish_rule);"
                     "INSERT INTO markers VALUES('h',0,'a'),('h',0,'b'),('h',0,''); "
                     "INSERT INTO people VALUES('a','Ann','signed','allow'),('b','Bob','none','ask');")
    blocked, never = consent(db, "h", {"recognizable_people": 4})
    assert blocked == ["1 recognisable person(s) not matched to a known face", "Bob: no signed release", "unnamed face"] and not never
    e = merge({"ev": 0.5, "crop": [0.1, 0.0, 0.9, 1.0]}, {"ev": 1.8, "rotate": -2, "crop": [0.5, 0.5, 1.0, 1.0]})
    assert e["ev"] == 2 and e["rotate"] == -2 and e["crop"] == [0.5, 0.5, 0.9, 1.0]
    db.executescript("CREATE TABLE feedback(hash, source, text, created); INSERT INTO feedback VALUES('h','adobe','soft focus',1),('g','adobe','soft focus',2),('h','me','too warm',3);")
    assert lessons(db, "source = ?", ["adobe"], "Past:") == "\n\nPast:\n- soft focus" and lessons(db, "source = ?", ["x"], "Past:") == ""
    db.executescript("CREATE TABLE files(hash, taken_at); CREATE TABLE album_items(album, hash, PRIMARY KEY(album, hash));"
                     "INSERT INTO files VALUES('a','2026-11-21 10:00:00'),('b','2026-11-22 09:00:00'),('c','2026-11-25 09:00:00');")
    assert [shoot(db, h, d) for h, d in (("a", "2026-11-21"), ("b", "2026-11-22"), ("c", "2026-11-25"))] == ["Shoot 2026-11-21", "Shoot 2026-11-21", "Shoot 2026-11-25"]
    db.executescript("CREATE TABLE picks(hash, keep, reason); INSERT INTO picks VALUES('meh',0,''),('ok',1,''); "
                     "CREATE TABLE photos(hash, best, utility, score, soft); INSERT INTO photos VALUES('ok',1,0,0.6,0),('old',1,0,0.6,NULL),('meh',1,0,0.9,0),"
                     "('soft',1,0,0.9,1),('dull',1,0,0.4,0),('dup',0,0,0.9,0);")
    assert [h for h, in db.execute(f"SELECT hash FROM photos p WHERE {GALLERY} ORDER BY 1")] == ["ok", "old"]
    m = merge({"finish": {"vignette": 0.2}}, {"vignette": 0.1, "highlights": 0.5, "tint": -4, "heal": [[0.5, 0.5, 0.01], [1]]})
    assert m["finish"] == {"tint": -4, "vignette": 0.3} and m["heal"] == [[0.5, 0.5, 0.01]], m
    assert abs(cost("gemini-3.8-flash", "2026-12-31", 1e6, 1e6) - 4.5) < 1e-9 and cost("gemini-3.8-flash", "2027-01-01", 1e6, 0) == 1.5 and cost("x", "2027", 1, 1) is None
    assert DATELINE.match("Moab, United States - April 23, 2023: An SUV on a dirt road") and not DATELINE.match("A young girl smiling: close-up")
    db.execute("INSERT INTO files VALUES('e','2021-07-03 13:12:56')")
    assert real_date(db, "e", "Carpathians, Ukraine - October 14, 2023: A car") == "Carpathians, Ukraine - July 3, 2021: A car" and real_date(db, "e", "A car") == "A car"
    db.executescript("CREATE TABLE edits(hash, raw); CREATE TABLE decisions(hash, service, agency_status, agency_note); CREATE TABLE descriptions(hash, json);"
                     "INSERT INTO edits VALUES('r','IMG_1.CR3'); INSERT INTO decisions VALUES('r','ss','',''); INSERT INTO descriptions VALUES('r','{\"title\":\"A shop sign\"}');")
    for note in ("Visible Trademark", "Visible Trademark", "AI Generated Content"):
        result(db, "ss", "IMG_1.jpg", "rejected", note)
        assert lessons(db, "source = ?", ["ss"], "Past:") == ("" if note.startswith("AI") else "\n\nPast:\n- Visible Trademark: A shop sign")
    print("ok")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["sync", "import", "ingest", "describe", "look", "pick", "develop", "critique", "categorize", "judge", "upload", "daily", "result", "status", "demo"])
    ap.add_argument("rest", nargs="*", help="result: file name, then what the agency said")
    ap.add_argument("--limit", type=int, default=200)
    ap.add_argument("--faces", choices=["none", "any"], default="none", help="describe only photos with no detected faces (default) or any")
    ap.add_argument("--landscape", action="store_true", help="people-free outdoor stock candidates (uses the labels table)")
    ap.add_argument("--people", default="", help='comma-separated names: only photos whose every detected face is one of them')
    ap.add_argument("--services", default="shutterstock,adobe")
    ap.add_argument("--hash", default="", help="critique: only this photo (default: every developed photo)")
    ap.add_argument("--rounds", type=int, default=2)
    ap.add_argument("--taste", type=int, default=0, help="critique: the editor's pass with the strongest model on this many of the best kept shoot photos")
    ap.add_argument("--source", default=INBOX, help="ingest: the folder to take photos from (default: iCloud Drive / Moments)")
    ap.add_argument("--album", default="", help="describe: only this ingested album, without the score cut")
    ap.add_argument("--send", action="store_true", help="upload: really transfer the files (default is a dry run)")
    ap.add_argument("--prompt", default="", help="critique: an instruction in your own words")
    a = ap.parse_args()
    if a.cmd == "demo":
        demo(); sys.exit()
    db = sqlite3.connect(DB)
    db.executescript(SCHEMA)
    db.execute(PICKS)
    if 'status' not in [c[1] for c in db.execute("PRAGMA table_info(descriptions)")]:
        db.execute("ALTER TABLE descriptions ADD COLUMN status TEXT DEFAULT 'pending'")
    if 'agency_note' not in [c[1] for c in db.execute("PRAGMA table_info(decisions)")]:
        db.execute("ALTER TABLE decisions ADD COLUMN agency_note TEXT DEFAULT ''")
    if a.cmd == "sync": sync(db)
    elif a.cmd == "import": pp_import(db, force=True); sync(db)
    elif a.cmd == "ingest": ingest(db, a.source)
    elif a.cmd == "describe": describe(db, a.limit, a.faces, [n.strip() for n in a.people.split(',') if n.strip()], a.landscape, a.album)
    elif a.cmd == "look": look(db)
    elif a.cmd == "pick": pick(db)
    elif a.cmd == "status": status(db)
    elif a.cmd == "develop": develop(db, a.limit)
    elif a.cmd == "categorize": categorize(db)
    elif a.cmd == "upload": upload(db, a.services.split(","), a.send)
    elif a.cmd == "daily": daily(db, a.limit if a.limit != 200 else 20, a.send)
    elif a.cmd == "result": result(db, a.services.split(",")[0], a.rest[0], a.rest[1], " ".join(a.rest[2:]))
    elif a.cmd == "critique": critique(db, [h for h in a.hash.split(",") if h], a.rounds, a.prompt, a.taste)
    else: judge(db, a.services.split(","))
