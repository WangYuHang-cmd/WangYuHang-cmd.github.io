#!/usr/bin/env python3
"""DriveDNA page · section 02 "Signature": each matched driver pair as one synchronised side-by-side road video (cut → detect → blur → compose).

  drivedna_pair_video.py --private DIR --raw DIR [--kits final1 final3 final4] [--crf 28] [--no-sheets]
  drivedna_pair_video.py --build-only --private DIR --raw DIR      build and write the review sheets only (nothing enters the page)
  drivedna_pair_video.py --publish-only --private DIR              copy the clips built in DIR into the page and integrate them
  drivedna_pair_video.py --integrate-only          re-apply the page integration from the published media (no private inputs)

Per kit (<DriveDNA>/figs_making/finalN/meta.json: gi = the two window indices, onset = the two curve-entry indices at 10 Hz) and side A / B:
  cut        the forward camera (qcamera: 526×330 H.264, 20 fps, 60-s segments) over exactly [t_on − 8.0, t_on + 8.0) s with t_on = window t0 + onset/10,
             the anchor of signals_pair_finalN.json. Segment k = k_min + ⌊t/60⌋ at offset t mod 60 from that segment's first frame, the convention of
             figs_making/make_candidates.py frame(); output frame i (20 fps, 320 frames) is the first source frame presented at or after t_on − 8.0 + i/20
             (frame-accurate: decode and drop, never a keyframe snap), segments are concatenated when the window crosses a boundary.
             Alignment check: output frame 150 (−0.5 s) must be identical to ffmpeg's frame-accurate seek (-i … -ss) at entry − 0.5 s. The kit still
             frame_{A,B}.jpg is scored too (SSIM / PSNR at −0.5 s and where it matches best): it was cut with -ss before -i, which on these MPEG-TS
             files (keyframe every 15 frames) lands on or just before the next keyframe, 0–0.75 s late.
  detect     YOLO11x (COCO) on every frame of each side: licence plates of close vehicles by the rule of vtt_plate_scan.py, imported rather than copied
             (same weights, classes, confidence, minimum width, plate band, gap bridging); persons (confidence ≥ PERSON_CONF) whose box is at least
             PERSON_HMIN of the frame height — a face that might be recognisable at 526×330 — are blurred whole (box + PERSON_PAD), same gap bridging.
             (At the VTT confidence of 0.25 the person class fires on road signs and sandy verges; none of these clips shows a person.)
  blur       the feathered Gaussian of vtt_export.blur_boxes_image (sigma 6–14 px), detector boxes held ±DILATE frames; MANUAL holds hand-placed boxes.
  compose    A | B → 1052×330 with a 2-px dark divider, H.264 yuv420p CRF 28 (stepped up while over the 2 MB cap), +faststart, no audio, no metadata;
             poster = the composite at the anchor (t = 0, 8.0 s into the clip), JPEG ≤ 60 KB.
  integrate  pairs.json (+video, +poster, −frames); signals_pair_finalN.json and preview.json on the clip clock (t = 0 … 15.9 s, anchor at 8.0 s), so video
             time equals signal time (proj.js 1.0.0 assumes t0 = 0 when a paused video is seeked and in its range slider); manifest items (kind clip, review
             carried only while the media are unchanged), files, budget; SHA256SUMS. The kit still frames are deleted once nothing references them.
Inputs read at run time and never written out: the DriveDNA project ($PROJPIPE_DRIVEDNA, default <drive>/DriveDNA) and the raw camera tree (--raw or
$PROJPIPE_RAW_CAMERA, laid out <model>/<driver>/<route>/<k>--qcamera.ts). Private intermediates (resolved sources, unblurred cuts, detector tables, review
sheets every 0.5 s) go to --private or $PROJPIPE_PRIVATE (chmod 700). Printed: kits, sides, frame counts, scores — no ids, routes, times of day or paths.
Runs in the openpilot venv (ultralytics + CUDA, PyAV, pandas, Pillow). Mark the clips reviewed with review.py, then run --integrate-only for the checksums.
drivedna_export.py rebuilds pairs.json, the pair signals and the manifest from the server kit (stills, anchor clock): re-apply this page step afterwards
with --publish-only --private DIR (or --integrate-only while the manifest still holds the clip items) and review the clips again."""
import argparse, datetime, glob, json, os, shutil, subprocess, sys
import numpy as np
HERE = os.path.dirname(os.path.abspath(__file__)); sys.path.insert(0, HERE)
from common import PATHS, CAPS, write_json, sha256_file, ffprobe, num, entry_hash, carry_review, lqip

KITS = ("final1", "final3", "final4"); SIDES = ("A", "B")
FPS, PRE, POST = 20, 8.0, 8.0
N_OUT = int(round((PRE + POST) * FPS)); ANCHOR_I = int(round(PRE * FPS))       # 320 frames = 16.0 s; the anchor (curve entry) is frame 160
STILL_DT = -0.5; STILL_I = ANCHOR_I + int(round(STILL_DT * FPS))                  # the kit stills were taken at entry − 0.5 s → frame 150
W1, H1, DIV = 526, 330, 2                                                         # one side's frame; dark divider width (px) at the seam
PERSON, PERSON_CONF, PERSON_HMIN, PERSON_PAD, DILATE = 0, 0.5, 0.10, 0.15, 2
MANUAL = {}   # {(kit, side): [[t0_s, t1_s, x0, y0, x1, y1], …]} hand-placed boxes in side pixels over clip seconds, for anything the detector misses
TB = 90000    # MPEG-TS clock: frame selection compares ticks, as ffmpeg does
REPO = PATHS["repo"]; PAGE = os.path.join(REPO, "drivedna"); DATA = os.path.join(PAGE, "static", "data"); MEDIA = os.path.join(PAGE, "static", "media")
DRIVEDNA = os.environ.get("PROJPIPE_DRIVEDNA", os.path.join(PATHS["drive"], "DriveDNA"))
TODAY = datetime.date.today().isoformat()


# ---------------------------------------------------------------- resolve (private)
_W = _K = None
def resolve(kit, raw):
    """→ {side: {t_on, a, k_min, segs: [[k, path], …]}} from the kit meta, the window index and the segment table (raw values stay in memory / --private)."""
    global _W, _K
    import pandas as pd
    if _W is None:
        _W = pd.read_parquet(os.path.join(DRIVEDNA, "data", "segments", "windows.parquet")).reset_index(drop=True)
        _K = {(r.model, r.driver, r.route): int(r.k_min) for r in pd.read_parquet(os.path.join(DRIVEDNA, "data", "segments", "segments.parquet")).itertuples()}
    j = json.load(open(os.path.join(DRIVEDNA, "figs_making", kit, "meta.json"))); out = {}
    for s, side in enumerate(SIDES):
        r = _W.iloc[int(j["gi"][s])]; km = _K[(r.model, r.driver, r.route)]
        assert r.model_canon == j["model"] and r.driver == j["drivers"][s], (kit, side, "window row does not match the kit meta")
        t_on = float(r.t0) + int(j["onset"][s]) / 10.0; a = t_on - PRE
        segs = list(range(km + int(a // 60), km + int((t_on + POST - 1e-6) // 60) + 1))
        out[side] = {"t_on": t_on, "a": a, "k_min": km, "segs": [[k, os.path.join(raw, r.model, r.driver, r.route, f"{k}--qcamera.ts")] for k in segs]}
        missing = [k - km for k, p in out[side]["segs"] if not os.path.exists(p)]
        assert not missing, (kit, side, f"camera segment(s) +{missing} missing under --raw")
    return out


# ---------------------------------------------------------------- cut
def decode(path, lo, hi):
    """frames of one segment whose presentation time from the segment's first frame (ffmpeg's -ss reference) lies in [lo, hi] s → [(ticks, rgb)]."""
    import av
    out = []
    with av.open(path) as c:
        st = c.streams.video[0]; tb = st.time_base; start = int(st.start_time * tb * TB) if st.start_time is not None else None   # exact ticks of the first frame
        for fr in c.decode(st):
            if fr.pts is None: continue
            ticks = int(fr.pts * tb * TB)
            if start is None: start = ticks
            rel = ticks - start
            if lo * TB <= rel <= hi * TB: out.append((rel, fr.to_ndarray(format="rgb24")))
    return out

def cut(R):
    """→ (frames[N_OUT] rgb, selected source times in drive seconds, duplicates). Frame i = first frame at or after round(a + i/20, 2) on the drive clock."""
    src = []
    for k, path in R["segs"]:
        base = 60 * (k - R["k_min"]); lo, hi = R["a"] - base - 0.5, R["a"] + PRE + POST - base + 0.5
        src += [(base * TB + rel, im) for rel, im in decode(path, lo, hi)]
    src.sort(key=lambda x: x[0]); ticks = np.array([s[0] for s in src], np.int64)
    frames, taus, picks = [], [], []
    for i in range(N_OUT):
        tgt = int(round(round(R["a"] + i / FPS, 2) * TB))                    # the stills' -ss was printed with 2 decimals
        j = int(np.searchsorted(ticks, tgt, side="left")); assert j < len(src), "window runs past the last decoded frame"
        frames.append(src[j][1]); taus.append(ticks[j] / TB); picks.append(j)
    return frames, taus, len(picks) - len(set(picks))

def ssim(a, b):
    import cv2
    a = cv2.cvtColor(a, cv2.COLOR_RGB2GRAY).astype(np.float64); b = cv2.cvtColor(b, cv2.COLOR_RGB2GRAY).astype(np.float64)
    g = lambda x: cv2.GaussianBlur(x, (11, 11), 1.5); C1, C2 = (0.01 * 255) ** 2, (0.03 * 255) ** 2
    ma, mb = g(a), g(b); va, vb, cov = g(a * a) - ma * ma, g(b * b) - mb * mb, g(a * b) - ma * mb
    return float((((2 * ma * mb + C1) * (2 * cov + C2)) / ((ma * ma + mb * mb + C1) * (va + vb + C2))).mean())

def psnr(a, b):
    mse = float(((a.astype(np.float64) - b.astype(np.float64)) ** 2).mean()); return 99.0 if mse == 0 else 10 * np.log10(255 ** 2 / mse)

def align(kit, side, R, frames):
    """(1) the cut's frame at −0.5 s vs ffmpeg's frame-accurate output seek (decode from the segment start, drop what precedes -ss) at entry − 0.5 s:
    must be identical; (2) the kit still: similarity at −0.5 s and its best match in the cut (−0.5 s … +1.0 s)."""
    from PIL import Image
    tt = R["t_on"] + STILL_DT; seg = dict((k, p) for k, p in R["segs"])[R["k_min"] + int(tt // 60)]
    raw = subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-i", seg, "-ss", f"{tt % 60:.2f}", "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], capture_output=True, check=True).stdout
    ref = np.frombuffer(raw, np.uint8).reshape(H1, W1, 3)
    still = np.asarray(Image.open(os.path.join(DRIVEDNA, "figs_making", kit, f"frame_{side}.jpg")).convert("RGB"))
    sc = [(ssim(frames[i], still), psnr(frames[i], still)) for i in range(STILL_I, STILL_I + 31)]; b = int(np.argmax([x[0] for x in sc]))
    return {"exact_psnr_db": round(psnr(frames[STILL_I], ref), 1), "still_ssim": round(sc[0][0], 4), "still_psnr_db": round(sc[0][1], 2),
            "still_at_s": round(STILL_DT + b / FPS, 2), "still_best_ssim": round(sc[b][0], 4), "still_best_psnr_db": round(sc[b][1], 2)}


# ---------------------------------------------------------------- detect (vtt_plate_scan.py rule) + persons
def bridge(boxes, gap):
    """detector flicker: frames inside a gap of ≤ gap frames between detections take the boxes of both neighbours (vtt_plate_scan.scan)."""
    idx = sorted(boxes)
    for a, b in zip(idx, idx[1:]):
        if 1 < b - a <= gap + 1:
            for i in range(a + 1, b): boxes[i] = boxes[a] + boxes[b]
    return boxes

def detect(frames, model):
    import vtt_plate_scan as V
    plates, persons, vehs = {}, {}, {}
    bgr = [np.ascontiguousarray(f[:, :, ::-1]) for f in frames]               # ultralytics reads numpy frames as BGR (cv2), like the VTT scan
    for s in range(0, len(bgr), 32):
        batch = bgr[s:s + 32]
        for k, r in enumerate(model.predict(batch, imgsz=640, conf=0.25, classes=V.VEH, device=0, half=True, verbose=False)):
            for xyxy in r.boxes.xyxy.cpu().numpy():
                x0, y0, x1, y1 = [float(v) for v in xyxy]; vehs.setdefault(s + k, []).append([round(x0), round(y0), round(x1), round(y1)])
                b = V.face_box(x0, y0, x1, y1, W1, H1, V.WMIN)
                if b: plates.setdefault(s + k, []).append(b)
        for k, r in enumerate(model.predict(batch, imgsz=640, conf=PERSON_CONF, classes=[PERSON], device=0, half=True, verbose=False)):
            for xyxy in r.boxes.xyxy.cpu().numpy():
                x0, y0, x1, y1 = [float(v) for v in xyxy]; w, h = x1 - x0, y1 - y0
                if h >= PERSON_HMIN * H1:
                    persons.setdefault(s + k, []).append([int(max(0, x0 - PERSON_PAD * w)), int(max(0, y0 - PERSON_PAD * h)), int(min(W1, x1 + PERSON_PAD * w)), int(min(H1, y1 + PERSON_PAD * h))])
    return bridge(plates, V.GAP), bridge(persons, V.GAP), vehs

def blur_boxes(img, boxes, feather=4):
    """vtt_export.blur_boxes_image on a numpy RGB frame: feathered Gaussian (sigma a tenth of the box height, 6–14 px) over each pixel box."""
    from PIL import Image, ImageDraw, ImageFilter
    im = Image.fromarray(img); W, H = im.size
    for x0, y0, x1, y1 in boxes:
        x0, y0, x1, y1 = max(0, int(x0)), max(0, int(y0)), min(W, int(x1)), min(H, int(y1))
        if x1 - x0 < 2 or y1 - y0 < 2: continue
        reg = im.crop((x0, y0, x1, y1)).filter(ImageFilter.GaussianBlur(min(14.0, max(6.0, 0.1 * (y1 - y0)))))
        m = Image.new("L", reg.size, 0); ImageDraw.Draw(m).rectangle((feather, feather, reg.width - 1 - feather, reg.height - 1 - feather), fill=255)
        im.paste(reg, (x0, y0), m.filter(ImageFilter.GaussianBlur(feather / 2)))
    return np.asarray(im)

def boxes_at(i, per, manual):
    return [b for j in range(i - DILATE, i + DILATE + 1) for b in per.get(j, [])] + [m[2:6] for m in manual if m[0] <= i / FPS <= m[1]]


# ---------------------------------------------------------------- compose
def encode(frames, dst, crf):
    H, W = frames[0].shape[:2]; tmp = dst + ".part.mp4"
    p = subprocess.Popen(["ffmpeg", "-y", "-v", "error", "-nostdin", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}", "-r", str(FPS), "-i", "-",
                          "-map_metadata", "-1", "-c:v", "libx264", "-preset", "slow", "-crf", str(crf), "-g", "40", "-pix_fmt", "yuv420p",
                          "-movflags", "+faststart", "-an", tmp], stdin=subprocess.PIPE)
    for f in frames: p.stdin.write(np.ascontiguousarray(f).tobytes())
    p.stdin.close(); assert p.wait() == 0, "ffmpeg encode failed"
    os.replace(tmp, dst)

def jpeg_cap(img, dst, cap, q0=86):
    from PIL import Image
    im = Image.fromarray(img); q = q0
    while True:
        im.save(dst, "JPEG", quality=q, optimize=True, progressive=True)
        if os.path.getsize(dst) <= cap or q <= 40: return q
        q -= 4

def sheets(kit, comp, outdir, per_sheet=3):
    """private review sheets: the published composite every 0.5 s (and the last frame), three per sheet at native size, clip time printed beside."""
    from PIL import Image, ImageDraw
    idx = list(range(0, N_OUT, FPS // 2)) + [N_OUT - 1]; W, H = comp[0].shape[1], comp[0].shape[0]; paths = []
    for s in range(0, len(idx), per_sheet):
        ch = idx[s:s + per_sheet]; S = Image.new("RGB", (W, len(ch) * (H + 18)), (235, 235, 235)); d = ImageDraw.Draw(S)
        for k, i in enumerate(ch):
            y = k * (H + 18); d.text((4, y + 3), f"{kit}  frame {i}  video {i / FPS:5.2f} s  (anchor {i / FPS - PRE:+.2f} s)   A left | B right", fill=(0, 0, 0)); S.paste(Image.fromarray(comp[i]), (0, y + 18))
        p = os.path.join(outdir, f"{kit}_review_{s // per_sheet:02d}.jpg"); S.save(p, quality=92); paths.append(p)
    return paths

def zooms(kit, side, frames_out, per, manual, outdir, step=10, scale=3, pad=0.6):
    """private: every blurred region of the published side frames on the 0.5-s grid, padded and enlarged ×3 (check that no character survives)."""
    from PIL import Image, ImageDraw
    tiles = []
    for i in range(0, N_OUT, step):
        for b in boxes_at(i, per, manual):
            x0, y0, x1, y1 = b; w, h = x1 - x0, y1 - y0
            c = (max(0, int(x0 - pad * w)), max(0, int(y0 - pad * h)), min(W1, int(x1 + pad * w)), min(H1, int(y1 + pad * h)))
            t = Image.fromarray(frames_out[i]).crop(c); t = t.resize((t.width * scale, t.height * scale), Image.NEAREST); ImageDraw.Draw(t).text((3, 3), f"{side} f{i} {i / FPS:.1f}s", fill=(255, 255, 0)); tiles.append(t)
    if not tiles: return []
    paths = []; cols = 4
    for s in range(0, len(tiles), 12):
        ch = tiles[s:s + 12]; cw = max(t.width for t in ch); rh = max(t.height for t in ch); rows = (len(ch) + cols - 1) // cols
        S = Image.new("RGB", (cols * (cw + 6), rows * (rh + 6)), (40, 40, 40))
        for k, t in enumerate(ch): S.paste(t, ((k % cols) * (cw + 6), (k // cols) * (rh + 6)))
        p = os.path.join(outdir, f"{kit}_{side}_zoom_{s // 12:02d}.jpg"); S.save(p, quality=92); paths.append(p)
    return paths

def build(kit, raw, priv, model, crf0, with_sheets):
    R = resolve(kit, raw); json.dump(R, open(os.path.join(priv, f"{kit}_resolved.json"), "w"), indent=1); os.chmod(os.path.join(priv, f"{kit}_resolved.json"), 0o600)
    sides, st = {}, {"alignment": {}, "plates": {}, "persons": {}, "boundary_duplicates": {}}
    for side in SIDES:
        frames, taus, dup = cut(R[side]); al = align(kit, side, R[side], frames)
        err = max(abs(t - (R[side]["a"] + i / FPS)) for i, t in enumerate(taus))
        print(f"  cut   {kit} {side}: {len(frames)} frames, {len(R[side]['segs'])} segment(s), frame lag ≤ {err * 1000:.0f} ms, boundary duplicates {dup} | −0.5 s: "
              f"ffmpeg frame-accurate seek PSNR {al['exact_psnr_db']:.1f} dB | kit still SSIM {al['still_ssim']:.4f} / {al['still_psnr_db']:.2f} dB, "
              f"matches best at {al['still_at_s']:+.2f} s (SSIM {al['still_best_ssim']:.4f} / {al['still_best_psnr_db']:.2f} dB)")
        assert al["exact_psnr_db"] >= 50, (kit, side, "the cut's frame at −0.5 s differs from ffmpeg's frame-accurate seek")
        plates, persons, vehs = detect(frames, model); manual = MANUAL.get((kit, side), [])
        per = {i: plates.get(i, []) + persons.get(i, []) for i in set(plates) | set(persons)}
        out = [blur_boxes(f, boxes_at(i, per, manual)) if boxes_at(i, per, manual) else f for i, f in enumerate(frames)]
        nb = sum(1 for i in range(N_OUT) if boxes_at(i, per, manual))
        print(f"  blur  {kit} {side}: vehicles in {len(vehs)} frames; plate boxes in {len(plates)} frames ({sum(map(len, plates.values()))}), persons ≥ {PERSON_HMIN:.0%} H in {len(persons)} frames "
              f"({sum(map(len, persons.values()))}), manual {len(manual)} → {nb} of {N_OUT} frames blurred")
        json.dump({"plates": plates, "persons": persons, "vehicles": vehs, "manual": manual}, open(os.path.join(priv, f"{kit}_{side}_boxes.json"), "w"))
        encode(frames, os.path.join(priv, f"{kit}_{side}_cut_unblurred.mp4"), 12)
        if with_sheets: zooms(kit, side, out, per, manual, priv)
        sides[side] = out
        st["alignment"][side] = al; st["boundary_duplicates"][side] = dup
        st["plates"][side] = {"frames": len(plates), "boxes": sum(map(len, plates.values()))}; st["persons"][side] = {"frames": len(persons), "boxes": sum(map(len, persons.values()))}
        st.setdefault("blurred_frames", {})[side] = nb; st.setdefault("manual", {})[side] = len(manual)
    comp = []
    for a, b in zip(sides["A"], sides["B"]):
        c = np.concatenate([a, b], axis=1); c[:, W1 - DIV // 2:W1 + DIV - DIV // 2] = (6, 10, 20); comp.append(c)
    dst = os.path.join(priv, f"pair_{kit}.mp4"); crf = crf0
    while True:
        encode(comp, dst, crf)
        if os.path.getsize(dst) <= CAPS["video_bytes"]: break
        assert crf < 36, (kit, "composite still over the video cap at CRF 36"); crf += 2
    q = jpeg_cap(comp[ANCHOR_I], os.path.join(priv, f"pair_{kit}_poster.jpg"), CAPS["poster_bytes"])
    st.update({"crf": crf, "poster_quality": q, "bytes": os.path.getsize(dst)})
    print(f"  mp4   {kit}: 1052×330, {N_OUT} frames @ {FPS} fps, CRF {crf}, {os.path.getsize(dst) / 1e6:.2f} MB · poster q{q} {os.path.getsize(os.path.join(priv, f'pair_{kit}_poster.jpg')) / 1e3:.1f} KB")
    if with_sheets: sheets(kit, comp, priv)
    json.dump(st, open(os.path.join(priv, f"{kit}_stats.json"), "w"), indent=1)
    return st


# ---------------------------------------------------------------- integrate (public files only)
def on_clip_clock(sig, pid):
    """signals/1 on the video's clock: t = i/hz from 0, the anchor event at PRE s; idempotent."""
    hz, n = sig["hz"], sig["n"]; shift = -float(sig["cols"]["t"][0])
    if abs(shift) > 1e-9:
        sig["cols"]["t"] = [num(i / hz, 1) for i in range(n)]
        for e in sig.get("events") or []: e["t"] = num(e["t"] + shift, 2)
    sig["t0"] = 0.0
    sig["media"] = {"video": f"static/media/{pid}.mp4", "poster": f"static/media/{pid}_poster.jpg", "t0_video_s": 0.0, "aspect": "526/165"}
    sig.setdefault("meta", {})["clock"] = f"t = seconds from the clip start (video time); the anchor (curve entry) is at {PRE:g} s, frames run −{PRE:g}…+{POST:g} s around it"
    return sig

def integrate(stats=None):
    def media(name): p = os.path.join(MEDIA, name); return {"path": "static/media/" + name, "sha256": sha256_file(p), "bytes": os.path.getsize(p)}
    mpath = os.path.join(DATA, "manifest.json"); man = json.load(open(mpath)); files = man["files"]; old_items = {it["id"]: it for it in man["items"]}
    pairs = json.load(open(os.path.join(DATA, "pairs.json"))); stills = []
    for c in pairs["clips"]:
        pid = c["id"]; stills += c.pop("frames", []) + [f"static/media/{pid}_{s}.jpg" for s in SIDES]      # the kit stills (also when an earlier run kept them)
        assert os.path.exists(os.path.join(MEDIA, pid + ".mp4")) and os.path.exists(os.path.join(MEDIA, pid + "_poster.jpg")), (pid, "video / poster not built yet")
        c["video"] = f"static/media/{pid}.mp4"; c["poster"] = f"static/media/{pid}_poster.jpg"
        sp = os.path.join(PAGE, c["src"]); n, h = write_json(sp, on_clip_clock(json.load(open(sp)), pid)); files[os.path.basename(sp)[:-5]].update({"sha256": h, "bytes": n})
    n, h = write_json(os.path.join(DATA, "pairs.json"), pairs); files["pairs"].update({"sha256": h, "bytes": n})
    sig0 = json.load(open(os.path.join(PAGE, pairs["clips"][0]["src"])))                              # preview = the first 4 s of the default pair (drivedna_export.py recipe)
    n, h = write_json(os.path.join(DATA, "preview.json"), {**{k: v for k, v in sig0.items() if k != "cols"}, "id": "preview", "n": 40, "duration_s": 4.0, "cols": {k: v[:40] for k, v in sig0["cols"].items()}, "events": []})
    files["preview"].update({"sha256": h, "bytes": n})
    items = []
    for c in pairs["clips"]:
        pid = c["id"]; kit = pid.split("_", 1)[1]; files["media_" + pid] = media(pid + ".mp4"); files["img_" + pid + "_poster"] = media(pid + "_poster.jpg")
        pr = ffprobe(os.path.join(MEDIA, pid + ".mp4")); st = (stats or {}).get(kit); prev = old_items.get(pid) or {}
        if st:
            pl = sum(v["boxes"] for v in st["plates"].values()); pe = sum(v["boxes"] for v in st["persons"].values()); man_n = sum(st["manual"].values()); nb = st["blurred_frames"]
            note = (f"forward cameras of two pseudonymous drivers side by side (2 × 526×330, exterior only); licence plates of close vehicles blurred in {nb['A']} + {nb['B']} of "
                    f"{N_OUT} + {N_OUT} frames (YOLO11x, vtt_plate_scan.py rule: {pl} detector boxes{f', {man_n} manual' if man_n else ''}); "
                    + (f"{pe} person boxes blurred" if pe else "no person at an identifiable size"))
            prov = {"source": "driver-pair kit (matched-context figure): forward camera (qcamera 526×330, 20 fps) of each driver, cut −8…+8 s around the curve entry and set side by side",
                    "video": {"codec": pr["codec"], "fps": pr["fps"], "crf": st["crf"]},
                    "alignment": {"cut": "frame-accurate; the frame at −0.5 s is identical to ffmpeg -i … -ss (decode and drop) at entry − 0.5 s",
                                  "exact_psnr_db": [st["alignment"][s]["exact_psnr_db"] for s in SIDES],
                                  "kit_still": {"ssim_at_-0.5s": [st["alignment"][s]["still_ssim"] for s in SIDES], "psnr_db_at_-0.5s": [st["alignment"][s]["still_psnr_db"] for s in SIDES],
                                                "best_match_at_s": [st["alignment"][s]["still_at_s"] for s in SIDES], "best_ssim": [st["alignment"][s]["still_best_ssim"] for s in SIDES],
                                                "note": "the stills were cut with -ss before -i, which on MPEG-TS lands on or just before the next keyframe (every 0.75 s)"}},
                    "blur": {"plates": {s: st["plates"][s] for s in SIDES}, "persons": {s: st["persons"][s] for s in SIDES}, "manual": st["manual"], "script": "tools/projpipe/drivedna_pair_video.py"}}
        else:   # --integrate-only: keep what the last build recorded
            assert prev.get("kind") == "clip", (pid, "no build stats and no earlier clip item: run the full build first")
            note, prov = prev["privacy"]["note"], prev["provenance"]
        it = {"id": pid, "kind": "clip", "title": c["title"], "files": {"video": c["video"], "poster": c["poster"], "signals": c["src"]},
              "bytes": {"video": pr["bytes"], "poster": os.path.getsize(os.path.join(MEDIA, pid + "_poster.jpg"))}, "first_view": pid == pairs["default"], "duration_s": num(pr["duration"], 2),
              "key_moment": {"t": PRE, "label": "curve entry (anchor)"}, "poster_lqip": lqip(os.path.join(MEDIA, pid + "_poster.jpg")),
              "privacy": {"kind": "road", "source_pixels": True, "manual_review": "pending", "reviewed_by": None, "reviewed_at": None, "note": note}, "provenance": prov,
              "entry_hash": entry_hash({"id": pid, "kind": "clip", "video": files["media_" + pid]["sha256"], "poster": files["img_" + pid + "_poster"]["sha256"], "note": note})}
        items.append(it)
    items = carry_review(items, mpath); ids = {it["id"] for it in items}
    man["items"] = items + [it for it in man["items"] if it["id"] not in ids]
    refd = {f["path"] for k, f in files.items() if not (k.startswith("img_") and f["path"] in stills)}
    for it in man["items"]: refd |= set((it.get("files") or {}).values())
    html = open(os.path.join(PAGE, "index.html"), encoding="utf8").read()
    for s in sorted(set(stills)):                                                                     # the kit stills: gone once nothing references them
        if s in refd or os.path.basename(s) in html: continue
        for k in [k for k, f in files.items() if f["path"] == s]: del files[k]
        if os.path.exists(os.path.join(PAGE, s)): os.remove(os.path.join(PAGE, s)); print(f"  rm    {s}")
    first = sum(files[k]["bytes"] for k in ("pairs", "embedding", "preview", os.path.basename(pairs["clips"][0]["src"])[:-5]) if k in files)
    first += sum(it["bytes"].get("image", it["bytes"].get("poster", 0)) for it in man["items"] if it.get("first_view"))
    man["budget"].update({"used_first_view": first, "used_total": sum(os.path.getsize(p) for p in glob.glob(os.path.join(MEDIA, "*")))}); man["generated"] = TODAY
    write_json(mpath, man)
    with open(os.path.join(PAGE, "static", "SHA256SUMS"), "w") as fh:
        for p in sorted(glob.glob(os.path.join(DATA, "*.json")) + glob.glob(os.path.join(MEDIA, "*"))): fh.write(f"{sha256_file(p)}  {os.path.relpath(p, os.path.join(PAGE, 'static'))}\n")
    print(f"  page  pairs.json + {len(pairs['clips'])} signals on the clip clock · manifest {len(files)} files / {len(man['items'])} items · media {man['budget']['used_total'] / 1e6:.1f} MB · "
          f"first view {first / 1e6:.2f} MB · review: " + ", ".join(f"{it['id']} {it['privacy']['manual_review']}" for it in items))


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--private", default=os.environ.get("PROJPIPE_PRIVATE")); ap.add_argument("--raw", default=os.environ.get("PROJPIPE_RAW_CAMERA"))
    ap.add_argument("--kits", nargs="+", default=list(KITS), choices=KITS); ap.add_argument("--crf", type=int, default=28)
    ap.add_argument("--no-sheets", action="store_true"); ap.add_argument("--integrate-only", action="store_true")
    ap.add_argument("--build-only", action="store_true", help="build into --private and stop (review the sheets, then --publish-only)")
    ap.add_argument("--publish-only", action="store_true", help="copy the clips built in --private into the page and integrate them"); A = ap.parse_args()
    if A.integrate_only: integrate(); return
    if not A.private or not (A.raw or A.publish_only): sys.exit("drivedna_pair_video.py: --private DIR and --raw DIR (or PROJPIPE_PRIVATE / PROJPIPE_RAW_CAMERA) are required for a build")
    os.makedirs(A.private, exist_ok=True); os.chmod(A.private, 0o700)
    if A.publish_only: publish(A.private, A.kits, {}); return
    try:
        import vtt_plate_scan as V
        from ultralytics import YOLO
        import torch
    except ImportError as e: sys.exit(f"drivedna_pair_video.py: {e.name} is missing — the plate pass cannot run, nothing was published")
    if not os.path.exists(V.WEIGHTS): sys.exit("drivedna_pair_video.py: the YOLO11x weights of vtt_plate_scan.py (VTT_YOLO) are missing — nothing was published")
    if not torch.cuda.is_available(): sys.exit("drivedna_pair_video.py: no CUDA device for the plate pass — nothing was published")
    model = YOLO(V.WEIGHTS); stats = {}
    for kit in A.kits:
        print(f"== {kit}"); stats[kit] = build(kit, A.raw, A.private, model, A.crf, not A.no_sheets)
    if not A.build_only: publish(A.private, A.kits, stats)                                            # publish only once every kit has been built

def publish(priv, kits, stats):
    for kit in KITS:                                                                                  # the recorded stats of every built kit
        p = os.path.join(priv, f"{kit}_stats.json")
        if kit not in stats and os.path.exists(p): stats[kit] = json.load(open(p))
    for kit in kits:
        assert kit in stats, (kit, "not built in --private yet")
        for f in (f"pair_{kit}.mp4", f"pair_{kit}_poster.jpg"): shutil.copyfile(os.path.join(priv, f), os.path.join(MEDIA, f))
    integrate(stats)

if __name__ == "__main__": main()
