#!/usr/bin/env python3
"""projpipe · OpenLKA CAN-lab bundle privacy transform (openlka/static/can/**, in place).

The lab pipeline exports the clip folders plus index.json, dongles.json and routes_map.json with raw comma recorder ids,
raw route names, clock times and 5-6 dp GPS. This script turns that bundle into the published one:
  recorders  → rec-A, rec-B, … in dongles.json order (= the #rec-grid card order, so the map colours stay put)
  routes     → route_NNN, keyed on the (recorder, route) pair, numbered once in (date, recorder, raw name) order
  times      → dates only; t_route / segments / where_latlon / file prefixes / route-relative offsets are dropped
  route map  → both ends trimmed: straight-line ≥ 1 km + keyed jitter from the raw start/end, and out of any secret-radius,
               secret-offset zone around frequently used endpoints that holds the route's start or end; routes with < 1 km
               left are dropped; 3 dp (~100 m), consecutive duplicates removed, RDP 0.0005°
  clip GPS   → [t, lat, lon]: thinned on the precise points (RDP 0.0002°), then 3 dp, runs of identical points collapsed,
               RDP 0.0005°; withheld (files.track = null) when the clip comes within 1.5 km of its own route's raw start
               or end, or enters a zone that holds one of them
Every JSON it rewrites carries a "privacy" marker (meta.json: privacy.transform) and goes through a scrub() safety net that
maps any raw id / route name left in a string to its alias and cuts date-times to the date. Writers match the pipeline
byte for byte (compact separators, ensure_ascii, no trailing newline; meta.json indent=1); SHA256SUMS is regenerated.

  openlka_privacy.py apply [--refresh-snapshot] [--literal-spec] [--withhold ID] [--keep-track ID]
  openlka_privacy.py check

Private state, never in the repository: $PROJPIPE_WORK/openlka_privacy/ (mode 700)
  raw/                  verbatim snapshot of the bundle JSONs before the first transform
  openlka_id_map.json   salt, recorder and route alias maps, endpoint zones
  deny_tokens.txt       raw recorder ids and route names (validate.py reads it through PROJPIPE_DENY_TOKENS)
apply is a pure function of (snapshot, state, flags), so running it again changes nothing. Bundle states:
  raw (no marker)           → snapshot it, then transform
  transformed + snapshot    → regenerate from the snapshot
  transformed, no snapshot  → nothing to do (exit 0)
  raw but ≠ snapshot        → refused unless --refresh-snapshot (a new pipeline export)
--literal-spec trims exactly 1 km and skips the keyed jitter and the endpoint zones (not the default).
Nothing raw is ever printed: messages name clip ids, aliases and counts only."""
import argparse, copy, hashlib, hmac, json, math, os, re, secrets, sys
import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import PATHS  # noqa: E402

TRANSFORM = "openlka_privacy/2"   # /2: frames.json restricted to decoded, non-sensitive messages
BUNDLE = os.path.join(PATHS["repo"], "openlka", "static", "can")
PAGE_DIR = os.path.join(PATHS["repo"], "openlka")
STATE_DIR = os.path.join(PATHS["work"], "openlka_privacy")
RAW_DIR = os.path.join(STATE_DIR, "raw")
STATE_FILE = os.path.join(STATE_DIR, "openlka_id_map.json")
DENY_FILE = os.path.join(STATE_DIR, "deny_tokens.txt")

TRIM_M, TRIM_JITTER_M = 1000.0, 500.0      # per route end: TRIM_M + TRIM_JITTER_M·u, u = HMAC(salt, alias|end) ∈ [0, 1)
STEP_M, MIN_KEEP_M = 25.0, 1000.0          # walk resolution; routes with less than this left are dropped
MARGIN_M = 150.0                           # construction margin: 3-dp rounding (≤ 75 m) + RDP (≤ 56 m) cannot pull a point back in
ZONE_LINK_M, ZONE_MIN_N = 300.0, 5         # ≥ 5 raw endpoints within 300 m form a zone …
ZONE_R_M, ZONE_OFFSET_M = (1000.0, 1500.0), 400.0  # … with a secret radius and a secret centre offset (persisted)
DP, RDP_DEG, PRE_RDP_DEG = 3, 0.0005, 0.0002
TRACK_GUARD_M = 1500.0                     # clip tracks this close to their route's raw ends are withheld
EARTH_R = 6371000.0
TOP_TRANSFORMED = ("index.json", "dongles.json", "routes_map.json")
CLIP_TRANSFORMED = ("meta.json", "track.json", "signals.json", "frames.json")
# CAN frames: only frames a DBC decoded are published (undecoded payloads cannot be vetted — e.g. Hyundai/Kia CAN-FD
# 0x4EB LOCAL_TIME2 carries the wall-clock time), and decoded messages/signals that can carry time, position, odometer
# or identity are dropped as well.
SENSITIVE_MSG_RX = re.compile(r"TIME|CLOCK|DATE|GPS|GNSS|NAV|ODO|MILEAGE|VIN|SERIAL|UI_SETTING", re.I)
SENSITIVE_SIG_RX = re.compile(r"TIME|CLOCK|HOUR|MINUTE|SECOND|DATE|YEAR|MONTH|DAY|GPS|GNSS|LATITUDE|LONGITUDE|ODO|MILEAGE|VIN|SERIAL", re.I)
COORD_KEYS = {"pts", "coords", "bbox", "where_latlon", "latlon", "lat", "lon", "lng", "latitude", "longitude"}
DATETIME_RX = re.compile(r"(\d{4}-\d{2}-\d{2})[ T]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?")
TSROUTE_RX = re.compile(r"(\d{4}-\d{2}-\d{2})--\d{2}-\d{2}-\d{2}")
HEXROUTE_RX = re.compile(r"(?<![0-9a-f])[0-9a-f]{8}--[0-9a-f]{10}(?![0-9a-f])")
FRAMES_DATA_RX = re.compile(rb'"data"\s*:\s*"[0-9A-Fa-f]*"')


class Refused(Exception):
    pass


# ---------------------------------------------------------------- io
def dumps(o, meta=False):
    """byte-for-byte the pipeline's write_json(): compact (or indent=1 for meta.json), ensure_ascii, no trailing newline."""
    s = json.dumps(o, indent=1, allow_nan=False) if meta else json.dumps(o, separators=(",", ":"), allow_nan=False)
    return s.encode("ascii")

def sha256b(b): return hashlib.sha256(b).hexdigest()

def write_if_changed(path, b, private=False):
    if os.path.exists(path):
        with open(path, "rb") as f:
            if f.read() == b: return False
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "wb") as f: f.write(b)
    if private: os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    return True

def private_dirs():
    for d in (STATE_DIR, RAW_DIR):
        os.makedirs(d, exist_ok=True); os.chmod(d, 0o700)

def clip_ids_of(index_bytes):
    try: return [c["id"] for c in json.loads(index_bytes)["clips"]]
    except Exception: return []

def bundle_files():
    """→ sorted relpaths of every published file (top level + the clip folders index.json lists), SHA256SUMS excluded."""
    p = os.path.join(BUNDLE, "index.json")
    clips = set(clip_ids_of(open(p, "rb").read())) if os.path.exists(p) else set()
    out = []
    for root, dirs, fs in os.walk(BUNDLE):
        dirs.sort()
        rel_root = os.path.relpath(root, BUNDLE)
        if rel_root != "." and rel_root.split(os.sep)[0] not in clips: continue
        for f in fs:
            if f == "SHA256SUMS" or f.endswith(".tmp"): continue
            out.append(os.path.normpath(os.path.join(rel_root, f)) if rel_root != "." else f)
    return sorted(out)

def read_jsons(base, rels=None):
    out = {}
    for root, _, fs in os.walk(base):
        for f in fs:
            if not f.endswith(".json"): continue
            rel = os.path.relpath(os.path.join(root, f), base)
            if rels is None or rel in rels:
                with open(os.path.join(root, f), "rb") as fh: out[rel] = fh.read()
    return out

def is_transformed_rel(rel):
    return rel in TOP_TRANSFORMED or (os.sep in rel and os.path.basename(rel) in CLIP_TRANSFORMED)

def marked(b):
    try: o = json.loads(b)
    except Exception: return False
    p = o.get("privacy") if isinstance(o, dict) else None
    return isinstance(p, dict) and str(p.get("transform", "")).startswith("openlka_privacy/")


# ---------------------------------------------------------------- state
def load_state(create):
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE) as f: return json.load(f)
    if not create: return None
    return {"version": 1, "salt": secrets.token_hex(32), "recorders": {}, "routes": [], "zones": []}

def save_state(state):
    private_dirs()
    return write_if_changed(STATE_FILE, (json.dumps(state, indent=1, sort_keys=True) + "\n").encode("ascii"), private=True)

def hu(salt, *parts):
    """keyed uniform in [0, 1): HMAC-SHA256(salt, 'a|b|…')."""
    d = hmac.new(bytes.fromhex(salt), "|".join(str(p) for p in parts).encode(), hashlib.sha256).digest()
    return int.from_bytes(d[:8], "big") / 2.0 ** 64

def letters(k):
    s = ""
    k += 1
    while k: k, r = divmod(k - 1, 26); s = chr(65 + r) + s
    return s

def assign_recorders(state, ordered):
    rec = state.setdefault("recorders", {})
    for rid in ordered:
        if rid in rec: continue
        used, k = set(rec.values()), 0
        while f"rec-{letters(k)}" in used: k += 1
        rec[rid] = f"rec-{letters(k)}"
    return rec

def assign_routes(state, pairs):
    """pairs {(raw recorder, raw route): date or None}; existing aliases are kept, new pairs get the next numbers."""
    have = {(r[0], r[1]): r[2] for r in state.get("routes", [])}
    nmax = max([int(a.rsplit("_", 1)[1]) for a in have.values()] + [0])
    new = sorted((p for p in pairs if p not in have), key=lambda p: (pairs[p] or "9999-99-99", state["recorders"][p[0]], p[1]))
    for p in new:
        nmax += 1; have[p] = f"route_{nmax:03d}"
    state["routes"] = sorted(([a, b, al] for (a, b), al in have.items()), key=lambda r: int(r[2].rsplit("_", 1)[1]))
    return have


# ---------------------------------------------------------------- geometry
def hav(lat1, lon1, lat2, lon2):
    p = np.pi / 180.0
    a = np.sin((lat2 - lat1) * p / 2) ** 2 + np.cos(lat1 * p) * np.cos(lat2 * p) * np.sin((lon2 - lon1) * p / 2) ** 2
    return 2 * EARTH_R * np.arcsin(np.sqrt(np.minimum(1.0, a)))

def shift(lon, lat, dx, dy):
    k = EARTH_R * math.pi / 180.0
    return lon + dx / (k * math.cos(lat * math.pi / 180.0)), lat + dy / k

def rdp(xy, eps):
    """Ramer–Douglas–Peucker on planar points (point-to-segment distance) → kept indices, endpoints always kept."""
    n = len(xy)
    if n <= 2: return list(range(n))
    keep = [False] * n; keep[0] = keep[-1] = True
    stack = [(0, n - 1)]
    while stack:
        a, b = stack.pop()
        if b <= a + 1: continue
        ax, ay = xy[a]; bx, by = xy[b]; dx, dy = bx - ax, by - ay; l2 = dx * dx + dy * dy
        dmax, imax = -1.0, -1
        for i in range(a + 1, b):
            px, py = xy[i]
            u = 0.0 if l2 == 0 else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / l2))
            d = math.hypot(px - (ax + u * dx), py - (ay + u * dy))
            if d > dmax: dmax, imax = d, i
        if dmax > eps:
            keep[imax] = True; stack.append((imax, b)); stack.append((a, imax))
    return [i for i in range(n) if keep[i]]

def dedupe(seq):
    out = []
    for p in seq:
        if not out or p != out[-1]: out.append(p)
    return out

def build_zones(state, endpoints):
    """greedy: the raw endpoint with the most others within ZONE_LINK_M (≥ ZONE_MIN_N) seeds a zone of those points, repeat.
    A zone found before (centre within ZONE_LINK_M) keeps its persisted radius/offset; a new one gets keyed ones."""
    zones = state.setdefault("zones", [])
    if len(endpoints) == 0: return zones, 0
    E = np.asarray(endpoints, float)
    adj = hav(E[:, 1][:, None], E[:, 0][:, None], E[:, 1][None, :], E[:, 0][None, :]) <= ZONE_LINK_M
    alive = np.ones(len(E), bool); found = 0
    while True:
        cnt = (adj & alive[None, :]).sum(1) * alive
        i = int(np.argmax(cnt))
        if cnt[i] < ZONE_MIN_N: break
        mem = adj[i] & alive; alive &= ~mem; found += 1
        c = (float(E[mem, 0].mean()), float(E[mem, 1].mean()))
        if any(hav(z["centre"][1], z["centre"][0], c[1], c[0]) <= ZONE_LINK_M for z in zones): continue
        zid = f"z{len(zones) + 1:02d}"; salt = state["salt"]
        r = ZONE_R_M[0] + (ZONE_R_M[1] - ZONE_R_M[0]) * hu(salt, "zone", zid, "radius")
        ang, rad = 2 * math.pi * hu(salt, "zone", zid, "angle"), ZONE_OFFSET_M * math.sqrt(hu(salt, "zone", zid, "dist"))
        zones.append({"id": zid, "centre": [round(c[0], 6), round(c[1], 6)], "n_endpoints": int(mem.sum()), "radius_m": round(r, 1),
                      "offset_m": [round(rad * math.cos(ang), 1), round(rad * math.sin(ang), 1)]})
    return zones, found

def zone_discs(state):
    """→ [(lon, lat, radius_m)] with the secret offset applied."""
    out = []
    for z in state.get("zones", []):
        lon, lat = shift(z["centre"][0], z["centre"][1], z["offset_m"][0], z["offset_m"][1])
        out.append((lon, lat, float(z["radius_m"])))
    return out

def owner_discs(S, E, discs):
    """the zones that contain this route's raw start or end (they own it); routes merely passing through a zone keep their
    geometry there, since a through-road says nothing about where anyone starts or stops."""
    return [z for z in discs if hav(S[1], S[0], z[1], z[0]) < z[2] + MARGIN_M or hav(E[1], E[0], z[1], z[0]) < z[2] + MARGIN_M]

def trim_m(state, alias, end, literal):
    return TRIM_M if literal else TRIM_M + TRIM_JITTER_M * hu(state["salt"], "trim", alias, end)

def allowed(lon, lat, S, E, dS, dE, discs, margin):
    ok = (hav(lat, lon, S[1], S[0]) >= dS + margin) & (hav(lat, lon, E[1], E[0]) >= dE + margin)
    for zl, zt, zr in discs: ok = ok & (hav(lat, lon, zt, zl) >= zr + margin)
    return ok

def cut_route(pts, dS, dE, discs):
    """raw [[lon, lat], …] → published [[lon, lat], …] at DP, or (None, reason). The longest stretch whose every point (and
    every STEP_M sample in between) is ≥ dS/dE + margin in a straight line from the raw start/end (which implies the same
    along the road) and outside every zone that owns the route."""
    P = np.asarray(dedupe([[float(p[0]), float(p[1])] for p in pts]), float)
    if len(P) < 2: return None, "fewer than 2 raw points"
    discs = owner_discs(P[0], P[-1], discs)
    cum = np.concatenate([[0.0], np.cumsum(hav(P[:-1, 1], P[:-1, 0], P[1:, 1], P[1:, 0]))])
    if cum[-1] < MIN_KEEP_M: return None, "shorter than 1 km"
    s = np.union1d(np.arange(0.0, cum[-1], STEP_M), cum)
    lon, lat = np.interp(s, cum, P[:, 0]), np.interp(s, cum, P[:, 1])
    ok = allowed(lon, lat, P[0], P[-1], dS, dE, discs, MARGIN_M)
    best, i, n = None, 0, len(s)
    while i < n:
        if not ok[i]: i += 1; continue
        j = i
        while j + 1 < n and ok[j + 1]: j += 1
        if best is None or s[j] - s[i] > best[2]: best = (i, j, s[j] - s[i])
        i = j + 1
    if best is None or best[2] < MIN_KEEP_M: return None, "less than 1 km left after trimming"
    i, j, _ = best
    a, b = s[i], s[j]
    line = [[lon[i], lat[i]]] + [P[k].tolist() for k in range(len(P)) if a < cum[k] < b] + [[lon[j], lat[j]]]
    line = dedupe([[round(float(x), DP), round(float(y), DP)] for x, y in line])
    line = [line[k] for k in rdp(line, RDP_DEG)]
    if len(line) < 2: return None, "fewer than 2 points after rounding"
    return line, None

def reduce_track(rows):
    """track.json pts [[t, lat, lon, alt, speed, bearing], …] → [[t, lat3, lon3], …]. The 1 Hz points are first thinned on their
    precise positions (RDP PRE_RDP_DEG ≈ 20 m) so that rounding does not turn a straight road into a ~100 m staircase (which also
    inflated the "km driven" readout by up to ~30 %); then rounded to DP, runs of identical points collapsed to one (the median
    t of the run), then RDP_DEG on the rounded points."""
    rows = [p for p in rows if isinstance(p, list) and len(p) >= 3 and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in p[:3])]
    rows = [rows[k] for k in rdp([(float(p[2]), float(p[1])) for p in rows], PRE_RDP_DEG)]
    r = [[p[0], round(float(p[1]), DP), round(float(p[2]), DP)] for p in rows]
    out, i = [], 0
    while i < len(r):
        j = i
        while j + 1 < len(r) and r[j + 1][1:] == r[i][1:]: j += 1
        ts = [r[k][0] for k in range(i, j + 1)]; m = len(ts)
        tm = ts[m // 2] if m % 2 else round((ts[m // 2 - 1] + ts[m // 2]) / 2.0, 2)
        out.append([tm, r[i][1], r[i][2]]); i = j + 1
    keep = rdp([(p[2], p[1]) for p in out], RDP_DEG)
    return [out[k] for k in keep]

def track_problem(raw_rows, pub_rows, route_pts, discs):
    """why a clip track must not be published (None = fine): any raw or published point within TRACK_GUARD_M of the route's
    raw start/end, or inside a zone that owns the route (raw points with the construction margin, published points without)."""
    S, E = route_pts[0], route_pts[-1]; own = owner_discs(S, E, discs)
    for rows, margin in ((raw_rows, MARGIN_M), (pub_rows, 0.0)):
        if not rows: continue
        lat = np.array([p[1] for p in rows], float); lon = np.array([p[2] for p in rows], float)
        if ((hav(lat, lon, S[1], S[0]) < TRACK_GUARD_M) | (hav(lat, lon, E[1], E[0]) < TRACK_GUARD_M)).any(): return "near its route's start/end"
        if own and not allowed(lon, lat, S, E, -1e12, -1e12, own, margin).all(): return "inside an endpoint zone of its route"
    return None

def bbox_lonlat(lonlat):
    if not lonlat: return None
    return [min(p[0] for p in lonlat), min(p[1] for p in lonlat), max(p[0] for p in lonlat), max(p[1] for p in lonlat)]


# ---------------------------------------------------------------- scrub (safety net over every rewritten string)
class Scrubber:
    def __init__(self, rec_alias, route_alias):
        self.map = dict(rec_alias)
        names = {}
        for (r, n), al in route_alias.items(): names.setdefault(n, set()).add(al)
        for n, als in names.items(): self.map[n] = als.pop() if len(als) == 1 else "route_redacted"
        toks = sorted(self.map, key=len, reverse=True)
        self.rx = re.compile("|".join(re.escape(t) for t in toks)) if toks else None
        self.hits = 0

    def s(self, v):
        o = v
        if self.rx is not None: v = self.rx.sub(lambda m: self.map[m.group(0)], v)
        v = TSROUTE_RX.sub(r"\1", v)
        v = HEXROUTE_RX.sub("route_redacted", v)
        v = DATETIME_RX.sub(r"\1", v)
        v = re.sub(r"\b([Rr]ecorder) rec-([A-Z]+)\b", r"\1 \2", v)
        if v != o: self.hits += 1
        return v

    def __call__(self, o):
        if isinstance(o, dict): return {self.s(k) if isinstance(k, str) else k: self(v) for k, v in o.items()}
        if isinstance(o, list): return [self(v) for v in o]
        if isinstance(o, str): return self.s(o)
        return o


# ---------------------------------------------------------------- transform
def transform(snap, state, opts):
    """(snapshot {rel: bytes}, state, flags) → ({rel: bytes | None (= delete)}, report). Mutates state only to add aliases/zones."""
    J = {rel: json.loads(b) for rel, b in snap.items()}
    idx, dg, rm = J["index.json"], J.get("dongles.json"), J.get("routes_map.json")
    clips = idx["clips"]; ids = [c["id"] for c in clips]
    metas = {cid: J.get(os.path.join(cid, "meta.json")) for cid in ids}
    # aliases
    order = [g["dongle"] for g in (dg or {}).get("dongles", [])] + [g["dongle"] for g in (rm or {}).get("dongles", [])]
    order += [c["dongle"] for c in clips] + [m["dongle"] for m in metas.values() if m and m.get("dongle")]
    rec = assign_recorders(state, order)
    pairs = {}
    for g in (rm or {}).get("dongles", []):
        for r in g.get("routes", []): pairs.setdefault((g["dongle"], r["route"]), r.get("date"))
    for c in clips: pairs.setdefault((c["dongle"], c["route"]), (c.get("start_eastern") or "")[:10] or None)
    for m in metas.values():
        if m and m.get("dongle") and m.get("route"): pairs.setdefault((m["dongle"], m["route"]), (m.get("start_eastern") or "")[:10] or None)
    ral = assign_routes(state, pairs)
    scrub = Scrubber(rec, ral)
    # zones (persisted in every mode, applied unless --literal-spec)
    raw_routes = {}
    ends = []
    for g in (rm or {}).get("dongles", []):
        for r in g.get("routes", []):
            pts = r.get("pts") or r.get("coords") or []
            raw_routes[(g["dongle"], r["route"])] = pts
            if len(pts) >= 2: ends += [pts[0], pts[-1]]
    _, n_zone_clusters = build_zones(state, ends)
    discs = [] if opts["literal"] else zone_discs(state)
    out, rep = {}, {"recorders": {}, "withheld": [], "drop_reasons": {}, "zones": len(discs), "zone_clusters": n_zone_clusters}

    # routes_map.json
    if rm is not None:
        o = copy.deepcopy(rm); n_pts = 0; allp = []
        groups = []
        for g in o["dongles"]:
            kept = []; al_rec = rec[g["dongle"]]; stat = rep["recorders"].setdefault(al_rec, {"kept": 0, "dropped": 0})
            for r in g["routes"]:
                al = ral[(g["dongle"], r["route"])]
                line, why = cut_route(r.get("pts") or r.get("coords") or [], trim_m(state, al, "start", opts["literal"]),
                                      trim_m(state, al, "end", opts["literal"]), discs)
                if line is None:
                    stat["dropped"] += 1; rep["drop_reasons"][why] = rep["drop_reasons"].get(why, 0) + 1; continue
                stat["kept"] += 1
                nr = {k: v for k, v in r.items() if k not in ("pts", "coords")}
                nr["route"] = al; nr["n"] = len(line); nr["pts"] = line
                kept.append(nr); n_pts += len(line); allp += line
            g["dongle"] = al_rec; g["n_routes"] = len(kept); g["routes"] = kept
            if kept: groups.append(g)
        o["dongles"] = groups
        o["crs"] = "WGS84 [lon, lat] 3 dp"
        o["simplify_tolerance_deg"] = RDP_DEG
        o["source"] = (str(o.get("source") or "") + "; privacy: recorders and routes pseudonymised, the first and last >= 1 km of every route "
                       "removed (more around frequently used start/end points), routes with < 1 km left dropped, positions rounded "
                       "to 3 dp (~100 m) and re-simplified (RDP 0.0005 deg)").lstrip("; ")
        o["bbox"] = bbox_lonlat(allp)
        o["n_routes"] = sum(len(g["routes"]) for g in groups); o["n_points"] = n_pts
        o["privacy"] = {"transform": TRANSFORM, "spec": "literal" if opts["literal"] else "default"}
        out["routes_map.json"] = dumps(scrub(o))

    # dongles.json
    if dg is not None:
        o = copy.deepcopy(dg)
        for g in o.get("dongles", []): g["dongle"] = rec[g["dongle"]]
        o["privacy"] = {"transform": TRANSFORM, "note": "recorder ids pseudonymised"}
        out["dongles.json"] = dumps(scrub(o))

    # per clip: track.json, signals.json, meta.json
    withheld, keep_req = set(opts["withhold"]) & set(ids), set(opts["keep_track"]) & set(ids)
    sizes, shas = {}, {}
    for c in clips:
        cid = c["id"]; key = (c["dongle"], c["route"])
        tp = os.path.join(cid, "track.json")
        tr = J.get(tp)
        if tr is not None and (c.get("files") or {}).get("track"):
            raw_pts = [p for p in tr.get("pts", []) if isinstance(p, list) and len(p) >= 3]
            pts = reduce_track(raw_pts)
            rpts = raw_routes.get(key)
            if cid in opts["withhold"]: why = "requested"
            elif not rpts or len(rpts) < 2: why = "route not in the map"
            else: why = track_problem(raw_pts, pts, rpts, discs)
            if why and cid in keep_req and why != "requested": why = None
            if why:
                withheld.add(cid); rep["withheld"].append((cid, why)); out[tp] = None
            else:
                t = copy.deepcopy(tr)
                t["pts"] = pts; t["bbox"] = bbox_lonlat([[p[2], p[1]] for p in pts]); t.pop("lka_on", None)
                t["privacy"] = {"transform": TRANSFORM, "note": "thinned (RDP 0.0002 deg), positions rounded to 3 dp (~100 m), repeats "
                                "collapsed, RDP 0.0005 deg; altitude, speed, bearing and lka_on dropped"}
                out[tp] = dumps(scrub(t))
        elif tr is not None:
            withheld.add(cid); out[tp] = None
        sp = os.path.join(cid, "signals.json")
        if sp in J:
            s = copy.deepcopy(J[sp]); s.pop("t0_route_s", None)
            s["privacy"] = {"transform": TRANSFORM}
            out[sp] = dumps(scrub(s))
        fp = os.path.join(cid, "frames.json")
        if fp in J:
            fo = copy.deepcopy(J[fp]); fr = fo.get("frames") or []
            keep = [f for f in fr if isinstance(f, dict) and f.get("msg") and not SENSITIVE_MSG_RX.search(str(f["msg"]))
                    and not any(SENSITIVE_SIG_RX.search(str(k)) for k in (f.get("signals") or {}))]
            fo["frames"] = keep
            fo["privacy"] = {"transform": TRANSFORM, "note": "only DBC-decoded frames; clock, position, odometer and identity "
                             "messages removed", "frames_removed": len(fr) - len(keep)}
            out[fp] = dumps(scrub(fo))
            rep.setdefault("frames_removed", {})[cid] = len(fr) - len(keep)
        for rel in (tp, sp, fp):
            if out.get(rel) is not None: sizes[rel], shas[rel] = len(out[rel]), sha256b(out[rel])
        m = metas.get(cid)
        if m is not None:
            m = copy.deepcopy(m)
            m["dongle"] = rec[m["dongle"]]; m["route"] = ral[(metas[cid]["dongle"], metas[cid]["route"])]
            for k in [k for k in m if k.startswith(("t_route", "segments"))] + ["rel_path", "entry_hash", "where_latlon"]: m.pop(k, None)
            dec = m.get("decoder") or {}
            for ps in dec.get("per_segment") or []:
                ps.pop("file_prefix", None); ps.pop("seg", None)
            vid = m.get("video") or {}
            vid.pop("t_video0_first_seg", None); vid.pop("source", None)
            for al in vid.get("alignment") or []:
                for k in ("seg", "ffprobe_start_time", "sof_s"): al.pop(k, None)
            files, by, sh = m.setdefault("files", {}), m.setdefault("bytes", {}), m.setdefault("sha256", {})
            if cid in withheld:
                if "track" in files: files["track"] = None
                by.pop("track", None); sh.pop("track", None)
            for k, rel in (("track", tp), ("signals", sp), ("frames", fp)):
                if rel in sizes: by[k], sh[k] = sizes[rel], shas[rel]
            m.setdefault("privacy", {})["transform"] = TRANSFORM
            out[os.path.join(cid, "meta.json")] = dumps(scrub(m), meta=True)

    # index.json (total_bytes needs every other file's final size)
    o = copy.deepcopy(idx)
    for c in o["clips"]:
        c["dongle"], c["route"] = rec[c["dongle"]], ral[(c["dongle"], c["route"])]
        if c.get("start_eastern"): c["start_eastern"] = str(c["start_eastern"])[:10]
        for k in ("where_latlon", "t_route", "segments"): c.pop(k, None)
        if c["id"] in withheld: c.setdefault("files", {})["track"] = None
        for k in ("signals", "frames"):
            rp = os.path.join(c["id"], k + ".json")
            if rp in sizes and isinstance(c.get("bytes"), dict) and k in c["bytes"]: c["bytes"][k] = sizes[rp]
    o["privacy"] = {"transform": TRANSFORM, "spec": "literal" if opts["literal"] else "default",
                    "note": "recorders and routes pseudonymised, times cut to dates, GPS rounded to 3 dp (~100 m), route-map ends trimmed",
                    "tracks_withheld": sorted(withheld), "tracks_kept_on_request": sorted(keep_req)}
    o = scrub(o)
    others = 0
    for rel in bundle_files():
        if rel == "index.json": continue
        if rel in out:
            others += len(out[rel]) if out[rel] is not None else 0
        else:
            others += os.path.getsize(os.path.join(BUNDLE, rel))
    for rel, b in out.items():   # outputs not yet on disk (first run of a new clip file) still count
        if b is not None and not os.path.exists(os.path.join(BUNDLE, rel)) and rel != "index.json": others += len(b)
    total = others
    for _ in range(10):
        o["total_bytes"] = total
        b = dumps(o)
        if others + len(b) == total: break
        total = others + len(b)
    out["index.json"] = dumps(o)
    rep["scrub_hits"] = scrub.hits
    return out, rep


# ---------------------------------------------------------------- snapshot handling
def read_snapshot(): return read_jsons(RAW_DIR) if os.path.isdir(RAW_DIR) else {}

def write_snapshot(snap):
    private_dirs()
    for rel, b in snap.items(): write_if_changed(os.path.join(RAW_DIR, rel), b, private=True)
    for root, dirs, fs in os.walk(RAW_DIR):
        for f in fs:
            rel = os.path.relpath(os.path.join(root, f), RAW_DIR)
            if rel not in snap: os.remove(os.path.join(root, f))
        for d in dirs: os.chmod(os.path.join(root, d), 0o700)

def reconcile(bundle, snap, refresh):
    """compare the bundle's JSONs with the snapshot. Unmarked files must equal their snapshot copy; marked files are ours.
    → the snapshot to transform (refreshed when allowed). Raises Refused."""
    clips_now = set(clip_ids_of(bundle.get("index.json", b"{}"))) if not marked(bundle.get("index.json", b"{}")) else None
    foreign, gone = [], []
    for rel, b in sorted(bundle.items()):
        if is_transformed_rel(rel) and marked(b):
            if rel not in snap: foreign.append(rel)
            continue
        if snap.get(rel) != b: foreign.append(rel)
    for rel in sorted(snap):
        if rel in bundle: continue
        top = rel.split(os.sep)[0]
        if os.path.basename(rel) == "track.json" and os.path.isdir(os.path.join(BUNDLE, top)): continue  # withheld track
        gone.append(rel)
    if not foreign and not gone: return snap, []
    if not refresh:
        raise Refused(f"the bundle differs from the private snapshot ({len(foreign)} changed/new, {len(gone)} missing: "
                      f"{', '.join((foreign + gone)[:6])}{' …' if len(foreign + gone) > 6 else ''}); "
                      "if this is a new pipeline export, re-run with --refresh-snapshot")
    new = dict(snap)
    for rel in foreign:
        if is_transformed_rel(rel) and marked(bundle[rel]):
            raise Refused(f"{rel} is already transformed but has no raw copy in the snapshot; restore the pipeline export first")
        new[rel] = bundle[rel]
    for rel in gone:
        top = rel.split(os.sep)[0]
        if os.sep in rel and clips_now is not None and top not in clips_now: new.pop(rel, None)
        elif os.sep not in rel: new.pop(rel, None)
        else: raise Refused(f"{rel} is missing from the bundle; restore it or re-export the clip")
    if clips_now is not None:  # drop snapshot folders of clips the new export no longer lists
        for rel in list(new):
            if os.sep in rel and rel.split(os.sep)[0] not in clips_now: new.pop(rel)
    return new, foreign + gone


# ---------------------------------------------------------------- commands
def write_deny(state):
    toks = sorted(set(state.get("recorders", {})) | {r[1] for r in state.get("routes", [])})
    private_dirs()
    write_if_changed(DENY_FILE, ("\n".join(toks) + "\n").encode("ascii"), private=True)
    return len(toks)

def write_sums():
    lines = [f"{sha256b(open(os.path.join(BUNDLE, rel), 'rb').read())}  {rel}" for rel in bundle_files()]
    b = ("\n".join(sorted(lines, key=lambda s: s.split("  ", 1)[1])) + "\n").encode("ascii")
    return write_if_changed(os.path.join(BUNDLE, "SHA256SUMS"), b)

def cmd_apply(a):
    opts = {"literal": a.literal_spec, "withhold": a.withhold or [], "keep_track": a.keep_track or []}
    if not os.path.exists(os.path.join(BUNDLE, "index.json")):
        print(f"no bundle at {os.path.relpath(BUNDLE, PATHS['repo'])}", file=sys.stderr); return 2
    bundle = read_jsons(BUNDLE)
    snap = read_snapshot()
    idx_marked = marked(bundle["index.json"])
    if not snap:
        if idx_marked:
            print("bundle is already transformed and there is no private snapshot: nothing to do"); return 0
        mixed = [rel for rel, b in bundle.items() if is_transformed_rel(rel) and marked(b)]
        if mixed: raise Refused(f"raw index.json next to transformed files ({', '.join(mixed[:4])}); restore the pipeline export first")
        snap = dict(bundle); write_snapshot(snap)
        print(f"snapshot: {len(snap)} raw JSON files saved to the private state")
    else:
        snap, changed = reconcile(bundle, snap, a.refresh_snapshot)
        if changed:
            write_snapshot(snap); print(f"snapshot refreshed: {len(changed)} file(s)")
    state = load_state(create=True)
    out, rep = transform(snap, state, opts)
    save_state(state); n_tok = write_deny(state)
    n_w = n_d = 0
    for rel, b in sorted(out.items()):
        p = os.path.join(BUNDLE, rel)
        if b is None:
            if os.path.exists(p): os.remove(p); n_d += 1
        elif write_if_changed(p, b): n_w += 1
    n_w += write_sums()
    for al, st in sorted(rep["recorders"].items()):
        print(f"route map {al}: kept {st['kept']} of {st['kept'] + st['dropped']} routes (dropped {st['dropped']})")
    mode = "literal spec (no jitter, no zones)" if opts["literal"] else "%d endpoint zone(s)" % rep["zones"]
    print(f"route map: {sum(s['kept'] for s in rep['recorders'].values())} of {sum(s['kept'] + s['dropped'] for s in rep['recorders'].values())} "
          f"routes kept; drop reasons {rep['drop_reasons'] or '{}'}; {mode}")
    for cid, why in rep["withheld"]: print(f"clip track withheld: {cid} ({why})")
    fr_rm = rep.get("frames_removed") or {}
    if fr_rm: print(f"CAN frames removed (undecoded or sensitive): {sum(fr_rm.values())} across {len(fr_rm)} clip(s)")
    print(f"scrub safety net rewrote {rep['scrub_hits']} string(s); {n_w} file(s) written, {n_d} deleted; deny list: {n_tok} tokens")
    return 0 if self_check(verbose=True) else 1


def count_tokens(b, toks):
    """exact occurrences of any token in b. Route names (8hex--10hex, YYYY-MM-DD--HH-MM-SS) are found via their '--';
    everything else with bytes.count."""
    routes = {t for t in toks if re.fullmatch(rb"[0-9a-f]{8}--[0-9a-f]{10}|\d{4}-\d{2}-\d{2}--\d{2}-\d{2}-\d{2}", t)}
    n = sum(b.count(t) for t in toks - routes)
    i = b.find(b"--")
    while i != -1:
        if b[max(0, i - 8):i + 12] in routes or b[max(0, i - 10):i + 10] in routes: n += 1
        i = b.find(b"--", i + 1)
    return n

def _walk_nums(o, under, bad, path=""):
    if isinstance(o, dict):
        for k, v in o.items(): _walk_nums(v, under or k in COORD_KEYS, bad, f"{path}.{k}")
    elif isinstance(o, list):
        for v in o: _walk_nums(v, under, bad, path)
    elif under and isinstance(o, _Lit) and _decimals(o) > DP:
        bad.append(path)

class _Lit(str):
    pass

def _decimals(lit):
    mant, _, exp = lit.lower().partition("e")
    frac = mant.split(".", 1)[1] if "." in mant else ""
    return max(0, len(frac) - (int(exp) if exp else 0))

def self_check(verbose=True):
    """→ True when the published bundle passes every privacy rule. Prints rule names and counts only."""
    fails = []
    def fail(msg): fails.append(msg)
    state, snap = load_state(create=False), read_snapshot()
    if state is None or not snap:
        print("check: private state or snapshot missing; cannot verify", file=sys.stderr); return False
    rels = bundle_files()
    data = {rel: open(os.path.join(BUNDLE, rel), "rb").read() for rel in rels}
    idx = json.loads(data["index.json"])
    mk = idx.get("privacy") or {}
    if not marked(data["index.json"]): fail("index.json has no privacy marker")
    literal = mk.get("spec") == "literal"
    keep_req = set(mk.get("tracks_kept_on_request") or [])
    # 1. markers + writer format
    for rel in rels:
        if not rel.endswith(".json"): continue
        if is_transformed_rel(rel) and not marked(data[rel]): fail(f"{rel}: privacy marker missing")
        try:
            if dumps(json.loads(data[rel]), meta=rel.endswith("meta.json")) != data[rel]: fail(f"{rel}: not in the pipeline's JSON format")
        except ValueError: fail(f"{rel}: invalid JSON")
    # 2. raw tokens anywhere under can/ (bytes, frames.json included) and in the page's own text files
    rec_raw = list(state.get("recorders", {}))
    toks = {t.encode() for t in rec_raw + [r[1] for r in state.get("routes", [])]}
    prefixes = [t[:8].lower().encode() for t in rec_raw if len(t) > 8]
    page_text = [os.path.join(PAGE_DIR, "index.html")] + [os.path.join(PAGE_DIR, "static", f) for f in sorted(os.listdir(os.path.join(PAGE_DIR, "static")))
                                                          if f.endswith((".js", ".css", ".html", ".json", ".txt"))]
    n_tok = 0
    for name, b in list(data.items()) + [(os.path.relpath(p, PAGE_DIR), open(p, "rb").read()) for p in page_text]:
        n_tok += count_tokens(b, toks)
        if name.endswith((".json", ".js", ".css", ".html", ".txt")):
            masked = FRAMES_DATA_RX.sub(b'"data":""', b).lower() if name.endswith("frames.json") else b.lower()
            n_tok += sum(masked.count(p) for p in prefixes)
    if n_tok: fail(f"raw recorder ids / route names (or id prefixes) found: {n_tok} occurrence(s)")
    # 3. coordinates ≤ 3 dp, no time of day
    n_dp, n_tod = 0, 0
    for rel in rels:
        if rel.endswith(".json"):
            bad = []; _walk_nums(json.loads(data[rel], parse_float=_Lit), False, bad)
            n_dp += len(bad)
        if rel.endswith((".json", "SHA256SUMS")):
            txt = data[rel].decode("utf8", "replace")
            n_tod += len(re.findall(r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}", txt)) + len(TSROUTE_RX.findall(txt))
    if n_dp: fail(f"coordinates with more than {DP} decimals: {n_dp}")
    if n_tod: fail(f"time-of-day values: {n_tod}")
    # 3b. CAN frames: only decoded, non-sensitive messages (undecoded payloads may carry clock/odometer/identity data)
    n_fr_bad = 0
    for rel in rels:
        if not rel.endswith("frames.json"): continue
        for f in json.loads(data[rel]).get("frames") or []:
            if (not f.get("msg") or SENSITIVE_MSG_RX.search(str(f.get("msg")))
                    or any(SENSITIVE_SIG_RX.search(str(k)) for k in (f.get("signals") or {}))): n_fr_bad += 1
    if n_fr_bad: fail(f"frames.json: {n_fr_bad} undecoded or sensitive CAN frame(s)")
    # 4. route map geometry against the raw ends, the keyed trims and the zones
    rev = {r[2]: (r[0], r[1]) for r in state.get("routes", [])}
    recs = state.get("recorders", {}); rec_rev = {v: k for k, v in recs.items()}
    srm = json.loads(snap["routes_map.json"]) if "routes_map.json" in snap else {"dongles": []}
    raw_routes = {(g["dongle"], r["route"]): (r.get("pts") or r.get("coords") or []) for g in srm["dongles"] for r in g["routes"]}
    discs = [] if literal else zone_discs(state)
    n_pt_bad = n_chord_bad = n_alias_bad = 0
    pub = {}
    if "routes_map.json" in data:
        rm = json.loads(data["routes_map.json"])
        for g in rm.get("dongles", []):
            for r in g.get("routes", []):
                pair = rev.get(r.get("route"))
                if pair is None or recs.get(pair[0]) != g.get("dongle") or pair not in raw_routes: n_alias_bad += 1; continue
                pub[r["route"]] = g["dongle"]
                raw = raw_routes[pair]; S, E = raw[0], raw[-1]
                dS, dE = trim_m(state, r["route"], "start", literal), trim_m(state, r["route"], "end", literal)
                P = np.asarray(r["pts"], float); own = owner_discs(S, E, discs)
                n_pt_bad += int((~allowed(P[:, 0], P[:, 1], S, E, dS, dE, own, 0.0)).sum())
                for k in range(len(P) - 1):   # chords, sampled every STEP_M
                    L = float(hav(P[k, 1], P[k, 0], P[k + 1, 1], P[k + 1, 0])); u = np.linspace(0, 1, max(2, int(L // STEP_M) + 2))
                    q = P[k][None, :] * (1 - u)[:, None] + P[k + 1][None, :] * u[:, None]
                    n_chord_bad += int((~allowed(q[:, 0], q[:, 1], S, E, dS, dE, own, 0.0)).sum())
                if r.get("n") != len(r["pts"]): fail(f"routes_map {r['route']}: n ≠ number of points")
        if rm.get("n_routes") != sum(len(g["routes"]) for g in rm["dongles"]) or rm.get("n_points") != sum(len(r["pts"]) for g in rm["dongles"] for r in g["routes"]):
            fail("routes_map.json: n_routes / n_points do not match the routes")
        if any(g.get("n_routes") != len(g["routes"]) for g in rm["dongles"]): fail("routes_map.json: per-recorder n_routes mismatch")
        allp = [p for g in rm["dongles"] for r in g["routes"] for p in r["pts"]]
        if allp and rm.get("bbox") != bbox_lonlat(allp): fail("routes_map.json: bbox is not the bbox of the published points")
    if n_pt_bad: fail(f"route-map points inside a trim radius or an owning endpoint zone: {n_pt_bad}")
    if n_chord_bad: fail(f"route-map segments passing inside a trim radius or an owning endpoint zone: {n_chord_bad} sample(s)")
    # 5. clip tracks vs their route's raw ends; withheld clips really withheld
    sidx = json.loads(snap["index.json"]); sclip = {c["id"]: c for c in sidx["clips"]}
    for c in idx["clips"]:
        cid = c["id"]; s = sclip.get(cid)
        if s is None: fail(f"{cid}: not in the snapshot"); continue
        if (recs.get(s["dongle"]), rev.get(c["route"])) != (c["dongle"], (s["dongle"], s["route"])): n_alias_bad += 1
        tp = os.path.join(cid, "track.json"); has = tp in data; ft = (c.get("files") or {}).get("track")
        if bool(ft) != has: fail(f"{cid}: files.track and track.json disagree")
        if cid in (mk.get("tracks_withheld") or []) and (has or ft): fail(f"{cid}: withheld track still published")
        if not has: continue
        raw = raw_routes.get((s["dongle"], s["route"]))
        if not raw: fail(f"{cid}: track published but its route is not in the snapshot map"); continue
        stp = [p for p in json.loads(snap.get(tp, b'{"pts":[]}')).get("pts", []) if isinstance(p, list) and len(p) >= 3]
        why = track_problem(stp, json.loads(data[tp]).get("pts", []), raw, discs)
        if why and cid not in keep_req: fail(f"{cid}: published track {why}")
    # 6. aliases consistent across index.html, dongles.json, routes_map.json, index.json
    html = open(os.path.join(PAGE_DIR, "index.html"), encoding="utf8").read()
    cards = re.findall(r'data-dongle="([^"]*)"', html)
    labels = re.findall(r'<span class="rec__id[^"]*">([^<]*)</span>', html)
    dset = [g["dongle"] for g in json.loads(data["dongles.json"]).get("dongles", [])] if "dongles.json" in data else []
    if cards != dset: fail("index.html #rec-grid cards and dongles.json recorders differ")
    if [f"Recorder {x[4:]}" for x in cards] != labels: fail("index.html .rec__id labels do not match the card aliases")
    if not set(pub.values()) <= set(cards): fail("routes_map.json names a recorder that has no card")
    if not {c["dongle"] for c in idx["clips"]} <= set(cards): fail("index.json names a recorder that has no card")
    if any(a not in rec_rev for a in cards): fail("index.html card alias unknown to the private state")
    if n_alias_bad: fail(f"aliases inconsistent with the private map: {n_alias_bad}")
    for cid in [c["id"] for c in idx["clips"]]:
        mp = os.path.join(cid, "meta.json")
        if mp in data:
            m = json.loads(data[mp]); c = next(x for x in idx["clips"] if x["id"] == cid)
            if (m.get("dongle"), m.get("route")) != (c["dongle"], c["route"]): fail(f"{cid}: meta.json aliases differ from index.json")
    # 7. SHA256SUMS
    sp = os.path.join(BUNDLE, "SHA256SUMS")
    if not os.path.exists(sp): fail("SHA256SUMS missing")
    else:
        b = open(sp, "rb").read().decode("ascii", "replace")
        lines = b.split("\n")
        if lines[-1] != "" : fail("SHA256SUMS: no trailing newline")
        lines = [l for l in lines if l]
        listed = [l.split("  ", 1)[1] if "  " in l else "" for l in lines]
        if listed != sorted(listed): fail("SHA256SUMS: not sorted by path")
        if sorted(listed) != rels: fail(f"SHA256SUMS: lists {len(listed)} files, the bundle has {len(rels)}")
        n_bad = sum(1 for l in lines if "  " in l and (l.split("  ", 1)[1] not in data or sha256b(data[l.split("  ", 1)[1]]) != l.split("  ", 1)[0]))
        if n_bad: fail(f"SHA256SUMS: {n_bad} digest(s) do not verify")
    if "total_bytes" in idx and idx["total_bytes"] != sum(len(v) for v in data.values()):
        fail("index.json total_bytes is not the bundle size")
    if verbose:
        for f in fails: print(f"FAIL {f}")
        n_routes = len(pub)
        print(f"check: {'ok' if not fails else f'{len(fails)} problem(s)'} · {len(rels)} files · {n_routes} published routes · "
              f"{len(discs)} zone(s) · tracks withheld: {', '.join(mk.get('tracks_withheld') or []) or 'none'}")
    return not fails


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    pa = sub.add_parser("apply", help="transform the bundle in place (idempotent)")
    pa.add_argument("--refresh-snapshot", action="store_true", help="accept a new raw pipeline export as the snapshot")
    pa.add_argument("--literal-spec", action="store_true", help="trim exactly 1 km, no keyed jitter, no endpoint zones")
    pa.add_argument("--withhold", action="append", metavar="ID", help="withhold this clip's GPS track (repeatable)")
    pa.add_argument("--keep-track", action="append", metavar="ID", help="publish this clip's track even if it comes near its route's ends")
    sub.add_parser("check", help="verify the published bundle against the private state")
    a = ap.parse_args()
    try:
        if a.cmd == "apply": sys.exit(cmd_apply(a))
        sys.exit(0 if self_check() else 1)
    except Refused as e:
        print(f"refused: {e}", file=sys.stderr); sys.exit(2)


if __name__ == "__main__":
    main()
