#!/usr/bin/env python3
"""tools/pass4_validate.py - rule validators for Pass 4 reads (GT / SM / SS / SP), no model, no network.

Why (28 Nov 2026 web research): BlueprintAgent (arXiv 2609.07362, abstract only read) lets engineering-constraint
validators raise a conflict on one entity and then asks the model to re-read only that region; its reported Beam F1 is
0.994 against 0.301 for one zero-shot read and 0.820 for a fixed pipeline. This file is the VALIDATOR half only. The
"re-read" half needs the model on a rented card and is not built. Each flag carries a `revisit` hint (file, mark, grid
refs) = what a re-read request would need.

    python tools/pass4_validate.py --demo                 # self-check, synthetic data only
    python tools/pass4_validate.py --house 03บ้าน_เล็ก_2ชั้น_01 [--dir json_แก้ไขแล้ว]   # flags of one house
    python tools/pass4_validate.py --eval                 # 40 GT houses: flags on clean data + fault injection

Rules (R = what it checks; every numeric range is MY choice unless a source is named):
  S1 section size   beam width 100-800 mm, height 150-1500; column 100-1000          (own range)
  S2 bar size       RB in {6,9,12,15,16,19,20,25}; DB in {10,12,16,20,22,25,28,32,36,40} (repo tables + sizes seen in GT)
  S3 bar count      beam top and bottom >= 2; rectangular column >= 4                (column: repo note, วสท. 1008-38)
  S4 stirrup        spacing 50-400 mm; stirrup dia <= main-bar dia                    (own range)
  S5 grade vs type  RB with SR24; DB with SD30/SD40/SD50                              (repo convention)
  S6 column ratio   As/(b*h) >= 1 %                                                   (repo note, วสท. 1008-38)
  P0 ref format     the ref is not a plain point ref (e.g. an offset like D-4+1.20): INFO only, not counted as an error
  P1 refs resolve   both grid refs exist in the house grid master
  P2 span = grid    span_length_m within 0.06 m of the grid distance
  P3 axis-aligned   a beam runs along one grid line (diagonal = flag)
  P4 overlap        two beams on the same grid line overlapping by more than 0.05 m
  P5 mark has spec  every beam mark has a spec (specs{} or a schedule row) somewhere in the house
Not checked: the picture. A wrong ref that is still a real grid point with a consistent span passes every rule.
"""
import argparse
import copy
import glob
import json
import math
import os
import random
import re
import sys
from collections import Counter, defaultdict

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GT = os.path.join(ROOT, "json_แก้ไขแล้ว")
RB_SIZES = {6, 9, 12, 15, 16, 19, 20, 25}   # 16 and 20 added: they occur 121x / 11x in the 40 GT houses (S2 was too strict)
DB_SIZES = {10, 12, 16, 20, 22, 25, 28, 32, 36, 40}
REF_RE = re.compile(r"^\s*([^\d'\s\-]+'*)\s*-?\s*(\d+'*)\s*$")


def _norm_ref(s):
    return s.replace("′", "'").replace("’", "'") if isinstance(s, str) else s


def make_grid(grid):
    """grid master dict -> (x_pos by id, y_pos by id)"""
    xs = {l["id"]: l["pos_m"] for l in (grid or {}).get("x_lines", []) if isinstance(l.get("pos_m"), (int, float))}
    ys = {l["id"]: l["pos_m"] for l in (grid or {}).get("y_lines", []) if isinstance(l.get("pos_m"), (int, float))}
    return xs, ys


def resolve(ref, xs, ys):
    """'E1' / "D'2" -> (x_m, y_m) or None. Letters+primes = row (y), digits+primes = column (x)."""
    ref = _norm_ref(ref)
    m = REF_RE.match(ref or "")
    if not m:
        return None
    row, col = m.group(1), m.group(2)
    if row in ys and col in xs:
        return xs[col], ys[row]
    return None


def _flag(out, file, scope, key, rule, msg, **hint):
    out.append(dict(file=file, scope=scope, key=key, rule=rule, msg=msg, revisit=dict(file=file, **hint)))


def check_spec(out, file, mark, sp):
    """one section spec: beam {main_bar:{top,bottom}} or column {main_bar:{count,dia_mm,type}}"""
    if not isinstance(sp, dict):
        return
    w, h = sp.get("width_mm"), sp.get("height_mm")
    mb = sp.get("main_bar")
    is_beam = isinstance(mb, dict) and ("top" in mb or "bottom" in mb)
    is_col = isinstance(mb, dict) and "count" in mb
    lim_w, lim_h = ((100, 800), (150, 1500)) if is_beam else ((100, 1000), (100, 1000))
    for name, v, lim in (("width_mm", w, lim_w), ("height_mm", h, lim_h)):
        if isinstance(v, (int, float)) and not lim[0] <= v <= lim[1]:
            _flag(out, file, "spec", mark, "S1", f"{name} {v} นอกช่วง {lim[0]}-{lim[1]}", mark=mark, field=name)
    bars = []
    if is_beam:
        for pos in ("top", "bottom"):
            b = mb.get(pos)
            if isinstance(b, dict):
                bars.append((pos, b))
                if isinstance(b.get("count"), int) and b["count"] < 2:
                    _flag(out, file, "spec", mark, "S3", f"เหล็ก{pos} {b['count']} เส้น (< 2)", mark=mark, field=f"main_bar.{pos}.count")
    elif is_col:
        bars.append(("main", mb))
        if isinstance(mb.get("count"), int) and mb["count"] < 4:
            _flag(out, file, "spec", mark, "S3", f"เสามีเหล็ก {mb['count']} เส้น (< 4)", mark=mark, field="main_bar.count")
        if all(isinstance(x, (int, float)) for x in (w, h, mb.get("count"), mb.get("dia_mm"))) and w and h:
            rho = mb["count"] * math.pi / 4 * mb["dia_mm"] ** 2 / (w * h)
            if rho < 0.01:
                _flag(out, file, "spec", mark, "S6", f"As/(b*h) = {rho*100:.2f} % (< 1 %)", mark=mark, field="main_bar")
    for pos, b in bars:
        d, t = b.get("dia_mm"), b.get("type")
        sizes = RB_SIZES if t == "RB" else DB_SIZES if t == "DB" else None
        if isinstance(d, (int, float)) and sizes and d not in sizes:
            _flag(out, file, "spec", mark, "S2", f"{t}{d} ไม่อยู่ในชุดขนาดมาตรฐาน", mark=mark, field=f"main_bar.{pos}.dia_mm")
    st = sp.get("stirrup")
    if isinstance(st, dict):
        s = st.get("spacing_mm")
        if isinstance(s, (int, float)) and not 50 <= s <= 400:
            _flag(out, file, "spec", mark, "S4", f"ระยะปลอก {s} มม. นอกช่วง 50-400", mark=mark, field="stirrup.spacing_mm")
        md = [b.get("dia_mm") for _, b in bars if isinstance(b.get("dia_mm"), (int, float))]
        if isinstance(st.get("dia_mm"), (int, float)) and md and st["dia_mm"] > max(md):
            _flag(out, file, "spec", mark, "S4", f"ปลอกโต {st['dia_mm']} มม. กว่าเหล็กหลัก {max(md)}", mark=mark, field="stirrup.dia_mm")
    g = sp.get("steel_grade")
    types = {b.get("type") for _, b in bars if b.get("type")}
    if isinstance(g, str) and types and re.match(r"^S[RD]-?\d+[A-Za-z]*$", g.strip()):
        if "DB" in types and not re.match(r"SD", g):
            _flag(out, file, "spec", mark, "S5", f"เหล็ก DB แต่เกรด {g}", mark=mark, field="steel_grade")
        if "RB" in types and not re.match(r"SR", g):
            _flag(out, file, "spec", mark, "S5", f"เหล็ก RB แต่เกรด {g}", mark=mark, field="steel_grade")


def check_plan(out, file, doc, xs, ys, known_marks=None):
    """a plan file: elements with grid_ref_start/end (beams) + specs{}"""
    specs = doc.get("specs")
    segs = []
    for i, e in enumerate(doc.get("elements") or []):
        if e.get("element_type") != "beam" or not e.get("grid_ref_start") or not e.get("grid_ref_end"):
            continue
        mark = e.get("element_id")
        a, b = resolve(e["grid_ref_start"], xs, ys), resolve(e["grid_ref_end"], xs, ys)
        hint = dict(mark=mark, index=i, start=e["grid_ref_start"], end=e["grid_ref_end"])
        if any(_norm_ref(r) in xs or _norm_ref(r) in ys for r in (e["grid_ref_start"], e["grid_ref_end"])):
            continue            # a bare line id (e.g. "2"): a line, not a point - nothing to resolve
        if known_marks is not None and doc.get("pattern") in ("beam_plan", "tie_beam_plan") and mark not in known_marks:
            _flag(out, file, "element", f"{mark}#{i}", "P5", f"หมายเลข {mark} ไม่มีสเปกที่ไหนในบ้านนี้", **hint)
        if not a or not b:
            miss = [r for r, p in ((e["grid_ref_start"], a), (e["grid_ref_end"], b)) if not p]
            odd = [r for r in miss if not REF_RE.match(_norm_ref(r) or "")]
            if odd:
                _flag(out, file, "element", f"{mark}#{i}", "P0", f"อ้างอิงรูปแบบที่ไม่ใช่จุดกริดปกติ: {', '.join(odd)}", **hint)
            if len(odd) < len(miss):
                _flag(out, file, "element", f"{mark}#{i}", "P1", f"อ้างจุดกริดที่ไม่มีใน grid master: {', '.join(r for r in miss if r not in odd)}", **hint)
            continue
        same_row, same_col = abs(a[1] - b[1]) < 1e-6, abs(a[0] - b[0]) < 1e-6
        if not (same_row or same_col):
            _flag(out, file, "element", f"{mark}#{i}", "P3", "คานเฉียง ไม่อยู่บนเส้นกริดเส้นเดียว", **hint)
            continue
        dist = abs(a[0] - b[0]) if same_row else abs(a[1] - b[1])
        sp = e.get("span_length_m")
        if isinstance(sp, (int, float)) and abs(sp - dist) > 0.06:
            _flag(out, file, "element", f"{mark}#{i}", "P2", f"span {sp} ม. ไม่ตรงกริด {dist:.2f} ม.", **hint)
        line = ("y", round(a[1], 3)) if same_row else ("x", round(a[0], 3))
        lo, hi = sorted((a[0], b[0])) if same_row else sorted((a[1], b[1]))
        segs.append((line, lo, hi, mark, i, hint))
    by_line = defaultdict(list)
    for s in segs:
        by_line[s[0]].append(s)
    for line, lst in by_line.items():
        for x in range(len(lst)):
            for y in range(x + 1, len(lst)):
                ov = min(lst[x][2], lst[y][2]) - max(lst[x][1], lst[y][1])
                if ov > 0.05:
                    _flag(out, file, "element", f"{lst[y][3]}#{lst[y][4]}", "P4",
                          f"ทับ/ซ้ำกับ {lst[x][3]}#{lst[x][4]} บนเส้นเดียวกัน {ov:.2f} ม.", **lst[y][5])


def check_doc(doc, file, xs, ys, known_marks=None):
    out = []
    pat = doc.get("pattern")
    if pat in ("beam_plan", "tie_beam_plan") and isinstance(doc.get("specs"), dict):
        for mark, sp in doc["specs"].items():
            if isinstance(sp, dict) and isinstance(sp.get("main_bar"), dict) and "top" in sp["main_bar"]:
                check_spec(out, file, mark, sp)            # beam specs only (footings / columns in a plan file are not checked)
    if pat in ("schedule", "section", "beam_section", "column_section"):
        for e in doc.get("elements") or []:
            mid = e.get("element_id") if isinstance(e, dict) else None
            if isinstance(mid, str) and mid and e.get("level") and "ทับหลัง" not in mid and e.get("element_type") in ("beam", "column")                     and isinstance(e.get("main_bar"), dict):
                check_spec(out, file, f"{mid}@{e.get('level')}", e)
    if pat in ("beam_plan", "tie_beam_plan", "etc_plan", "roof_frame_plan"):
        check_plan(out, file, doc, xs, ys, known_marks)
    seen, uniq = set(), []
    for f in out:                                              # top and bottom bars of one spec raise the same flag twice
        k = (f["rule"], f["key"], f["msg"])
        if k not in seen:
            seen.add(k); uniq.append(f)
    return uniq


def load_house(path):
    """-> (grid xs, ys, [(filename, doc)])"""
    gf = glob.glob(os.path.join(path, "*gridline.json"))
    xs = ys = {}
    if gf:
        xs, ys = make_grid(json.load(open(gf[0], encoding="utf-8")).get("grid"))
    docs = []
    for f in sorted(glob.glob(os.path.join(path, "*.json"))):
        try:
            docs.append((os.path.basename(f), json.load(open(f, encoding="utf-8"))))
        except Exception:
            pass
    return xs, ys, docs


def known_marks(docs):
    """every mark that has a spec somewhere in the house: specs{} keys + schedule / section row ids"""
    ks = set()
    for _, d in docs:
        if isinstance(d, dict):
            ks |= set((d.get("specs") or {}).keys())
            if d.get("pattern") in ("schedule", "section", "beam_section", "column_section"):
                ks |= {e.get("element_id") for e in d.get("elements") or [] if isinstance(e, dict) and e.get("element_id")}
    return ks


def validate_house(path):
    xs, ys, docs = load_house(path)
    known = known_marks(docs)
    out = []
    for fn, d in docs:
        if isinstance(d, dict):
            out += check_doc(d, fn, xs, ys, known)
    return out, xs, ys, docs


# ---------------- evaluation ----------------

def _houses(root):
    return sorted(d for d in glob.glob(os.path.join(root, "*")) if os.path.isdir(d) and glob.glob(os.path.join(d, "*gridline.json")))


def eval_clean(root=GT, show=3):
    tot = Counter(); ex = defaultdict(list); n_el = n_sp = 0
    for h in _houses(root):
        out, xs, ys, docs = validate_house(h)
        for fn, d in docs:
            if isinstance(d, dict):
                n_sp += len(d.get("specs") or {})
                n_el += sum(1 for e in (d.get("elements") or []) if e.get("element_type") == "beam" and e.get("grid_ref_start"))
        for f in out:
            tot[f["rule"]] += 1
            if len(ex[f["rule"]]) < show:
                ex[f["rule"]].append(f"{os.path.basename(h)[:24]} {f['file'][-34:]} {f['key']}: {f['msg']}")
    return dict(houses=len(_houses(root)), beam_elements=n_el, specs=n_sp, flags=dict(tot), examples=dict(ex))


def inject(doc, kind, rng, xs, ys):
    """-> (modified deep copy, scope, key) or None. One fault per call."""
    d = copy.deepcopy(doc)
    els = [(i, e) for i, e in enumerate(d.get("elements") or []) if e.get("element_type") == "beam" and e.get("grid_ref_start") and e.get("grid_ref_end")
           and resolve(e["grid_ref_start"], xs, ys) and resolve(e["grid_ref_end"], xs, ys)]
    specs = d.get("specs") if isinstance(d.get("specs"), dict) else {}
    beam_specs = [k for k, v in specs.items() if isinstance(v.get("main_bar"), dict) and "top" in v["main_bar"]]
    if (kind.startswith("P") or kind.startswith("SILENT")) and not els or kind[:2] in ("S1", "S2", "S3", "S4", "S5") and not beam_specs:
        return None
    if kind == "P1_bad_ref":
        i, e = rng.choice(els); e["grid_ref_end"] = "Z9"; return d, "element", f"{e['element_id']}#{i}"
    if kind == "P2_span_off":
        i, e = rng.choice(els); e["span_length_m"] = round((e.get("span_length_m") or 3.0) + rng.choice([-1, 1]) * 0.5, 2); return d, "element", f"{e['element_id']}#{i}"
    if kind == "P3_diagonal":
        i, e = rng.choice(els); a = resolve(e["grid_ref_start"], xs, ys)
        cands = [r for r in list(xs) if False]
        pts = [(rid, cid) for rid, y in ys.items() for cid, x in xs.items() if abs(x - a[0]) > 0.5 and abs(y - a[1]) > 0.5]
        if not pts: return None
        rid, cid = rng.choice(pts); e["grid_ref_end"] = f"{rid}{cid}"; return d, "element", f"{e['element_id']}#{i}"
    if kind == "P4_duplicate":
        i, e = rng.choice(els); d["elements"].append(copy.deepcopy(e)); return d, "element", f"{e['element_id']}#{len(d['elements'])-1}"
    if kind == "P5_no_spec":
        i, e = rng.choice(els)
        if e["element_id"] not in specs: return None
        del d["specs"][e["element_id"]]; return d, "element", f"{e['element_id']}#{i}"
    if kind == "SILENT_one_bay_shift":
        # endpoint moved to ANOTHER real grid point on the same line and the span recomputed: consistent lie
        i, e = rng.choice(els); a, b = resolve(e["grid_ref_start"], xs, ys), resolve(e["grid_ref_end"], xs, ys)
        same_row = abs(a[1] - b[1]) < 1e-6
        row, col = REF_RE.match(e["grid_ref_end"]).groups()
        others = [cid for cid, x in xs.items() if cid != col and (not same_row or True)]
        if not others: return None
        cid = rng.choice(others); e["grid_ref_end"] = f"{row}{cid}"
        nb = resolve(e["grid_ref_end"], xs, ys)
        if not nb or abs(nb[1] - a[1]) > 1e-6: return None
        e["span_length_m"] = round(abs(nb[0] - a[0]), 2); return d, "element", f"{e['element_id']}#{i}"
    m = rng.choice(beam_specs); sp = d["specs"][m]
    if kind == "S3_one_bar": sp["main_bar"]["top"]["count"] = 1
    elif kind == "S4_spacing": sp["stirrup"]["spacing_mm"] = rng.choice([20, 900])
    elif kind == "S2_odd_dia": sp["main_bar"]["bottom"]["dia_mm"] = 13
    elif kind == "S1_section": sp["width_mm"] = rng.choice([20, 5000])
    elif kind == "S5_grade": sp["steel_grade"] = "SR24" if sp["main_bar"]["top"].get("type") == "DB" else "SD40"
    else: return None
    return d, "spec", m


FAULTS = ["P1_bad_ref", "P2_span_off", "P3_diagonal", "P4_duplicate", "P5_no_spec",
          "S1_section", "S2_odd_dia", "S3_one_bar", "S4_spacing", "S5_grade", "SILENT_one_bay_shift"]


def eval_inject(root=GT, per_kind=150, seed=2811):
    rng = random.Random(seed)
    pool = []
    for h in _houses(root):
        xs, ys, docs = load_house(h)
        for fn, d in docs:
            if isinstance(d, dict) and d.get("pattern") in ("beam_plan", "tie_beam_plan") and d.get("elements"):
                pool.append((fn, d, xs, ys, known_marks(docs)))
    res = {}
    for kind in FAULTS:
        tried = caught = 0
        for _ in range(per_kind * 4):
            if tried >= per_kind: break
            fn, d, xs, ys, km = rng.choice(pool)
            r = inject(d, kind, rng, xs, ys)
            if not r: continue
            md, scope, key = r
            km_after = km - {key.split("#")[0]} if kind == "P5_no_spec" else km
            before = {(f["rule"], f["key"]) for f in check_doc(d, fn, xs, ys, km)}
            after = check_doc(md, fn, xs, ys, km_after)
            new = [f for f in after if (f["rule"], f["key"]) not in before]
            tried += 1
            caught += any(f["key"] == key or (scope == "spec" and f["key"] == key) for f in new)
        res[kind] = (caught, tried)
    return res


def demo():
    xs, ys = {"1": 0.0, "2": 3.0, "3": 7.0}, {"A": 0.0, "B": 4.0}
    ok = dict(pattern="beam_plan", specs={"B1": dict(width_mm=200, height_mm=400, main_bar=dict(top=dict(count=2, dia_mm=12, type="RB"), bottom=dict(count=2, dia_mm=12, type="RB")),
                                                   stirrup=dict(dia_mm=6, spacing_mm=200), steel_grade="SR24")},
              elements=[dict(element_id="B1", element_type="beam", grid_ref_start="A1", grid_ref_end="A2", span_length_m=3.0),
                        dict(element_id="B1", element_type="beam", grid_ref_start="A2", grid_ref_end="A3", span_length_m=4.0)])
    km = {"B1"}
    assert check_doc(ok, "t.json", xs, ys, km) == [], "clean case must give no flag"
    def one(mut):
        d = copy.deepcopy(ok); mut(d); return {f["rule"] for f in check_doc(d, "t.json", xs, ys, km)}
    cases = [("P1", lambda d: d["elements"][0].update(grid_ref_end="Z9")),
             ("P2", lambda d: d["elements"][0].update(span_length_m=3.6)),
             ("P3", lambda d: d["elements"][0].update(grid_ref_end="B2")),
             ("P4", lambda d: d["elements"].append(dict(d["elements"][0]))),
             ("P5", lambda d: d["elements"][0].update(element_id="B9")),
             ("S1", lambda d: d["specs"]["B1"].update(width_mm=20)),
             ("S2", lambda d: d["specs"]["B1"]["main_bar"]["top"].update(dia_mm=13)),
             ("S3", lambda d: d["specs"]["B1"]["main_bar"]["top"].update(count=1)),
             ("S4", lambda d: d["specs"]["B1"]["stirrup"].update(spacing_mm=900)),
             ("S5", lambda d: d["specs"]["B1"].update(steel_grade="SD40"))]
    for rule, mut in cases:
        got = one(mut)
        assert rule in got, f"{rule} not raised: {got}"
    col = dict(pattern="schedule", elements=[dict(element_id="C1", element_type="column", level="L1", width_mm=150, height_mm=150,
                                                   main_bar=dict(count=4, dia_mm=12, type="RB"), stirrup=dict(dia_mm=6, spacing_mm=200))])
    assert check_doc(col, "c.json", xs, ys) == []
    col["elements"][0]["main_bar"]["dia_mm"] = 6
    assert {f["rule"] for f in check_doc(col, "c.json", xs, ys)} == {"S6"}, "column under 1 % must raise S6"
    assert resolve("D'''2", {"2": 1.0}, {"D'''": 2.0}) == (1.0, 2.0) and resolve("A''''''''3", {"3": 1}, {"A''''''''": 1}) == (1, 1)
    print("pass4_validate demo OK: clean case silent, 10 plan/spec rules + column ratio each raised, prime refs resolve")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--demo", action="store_true")
    ap.add_argument("--house")
    ap.add_argument("--dir", default=GT)
    ap.add_argument("--eval", action="store_true")
    a = ap.parse_args()
    if a.demo:
        return demo()
    if a.house:
        out, *_ = validate_house(os.path.join(a.dir, a.house))
        for f in out:
            print(f"{f['rule']} {f['file'][-40:]} {f['key']}: {f['msg']}")
        print(len(out), "flags")
        return
    if a.eval:
        c = eval_clean()
        print("CLEAN (human-corrected GT):", c["houses"], "houses,", c["beam_elements"], "beam elements,", c["specs"], "specs")
        print(" flags:", c["flags"])
        for r, lst in sorted(c["examples"].items()):
            for x in lst: print(f"   {r} {x}")
        print("FAULT INJECTION (seeded, on real beam-plan files):")
        for k, (ca, tr) in eval_inject().items():
            print(f"   {k:24} caught {ca}/{tr}")
        return
    ap.print_help()


if __name__ == "__main__":
    main()
