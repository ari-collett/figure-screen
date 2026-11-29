#!/usr/bin/env python3
"""
figure_screen.py - a small, honest pre-screen for image reuse in papers.

What it does
------------
1. Pulls every raster image embedded in a PDF, with the page it sits on, its
   pixel dimensions, its byte hash, and where it is placed on the page.
2. Reports byte-identical embedded streams (the same file placed twice).
3. Reports same-pixel-size pairs whose whole-image correlation is high.
4. Reports GRANULARITY: which pages carry one big flattened figure raster
   (where this screen cannot see individual panels) and which carry separate
   panel images. This is the part most tools leave out. A screen that cannot
   see inside a figure will return zero flags on a duplicated panel and that
   zero must not be read as clean.
5. Guards a known false-positive class: one oversized artboard image cropped
   differently by two placement rects looks like duplication and is not.

It can also compare a folder of already-separated panel images, which is the
case where the screen can actually do its job.

What it does NOT do
-------------------
- No rescaled, cropped, rotated, re-encoded, flipped or recolored duplicates.
- No vector (PDF-drawn) panel reuse.
- No supplement or cross-paper reuse.
- No panel-level reuse inside a single flattened figure raster.
- No verdict. A hit is a candidate for a human eye; a miss is not a clean bill.

Usage
-----
    python figure_screen.py paper.pdf --out out/
    python figure_screen.py --panels path/to/panel_images/ --out out/
    python figure_screen.py paper.pdf --panels panels/ --out out/

Output: out/screen.json (all numbers) and out/pair_*.png (side-by-side crops,
page numbers in the filename, unlabeled on purpose).

Requires: pymupdf, numpy, pillow.
"""
import argparse
import hashlib
import io
import itertools
import json
import os
import sys

import numpy as np
import pymupdf
from PIL import Image

EXACT = "exact"
CORR = "corr"


def _gray(data):
    try:
        return Image.open(io.BytesIO(data)).convert("L")
    except Exception:
        return None


def _unit(im):
    a = np.asarray(im, dtype=np.float64)
    a = a - a.mean()
    n = np.linalg.norm(a)
    return a / n if n else None


def pdf_rasters(doc):
    items = []
    for pno in range(len(doc)):
        page = doc[pno]
        box = page.rect
        for info in page.get_images(full=True):
            xref = info[0]
            try:
                d = doc.extract_image(xref)
            except Exception:
                continue
            rects = page.get_image_rects(xref)
            r0 = rects[0] if rects else None
            outside = bool(r0) and (
                r0.x0 < -1 or r0.y0 < -1 or r0.x1 > box.width + 1 or r0.y1 > box.height + 1
            )
            items.append(
                dict(
                    source="pdf",
                    page=pno + 1,
                    xref=xref,
                    w=d["width"],
                    h=d["height"],
                    ext=d.get("ext"),
                    nbytes=len(d["image"]),
                    sha=hashlib.sha256(d["image"]).hexdigest()[:16],
                    rect=[round(v, 1) for v in r0] if r0 else None,
                    placements=len(rects),
                    artboard_outside_page=outside,
                    img=_gray(d["image"]),
                )
            )
    return items


def dir_rasters(path):
    items = []
    for name in sorted(os.listdir(path)):
        p = os.path.join(path, name)
        if not os.path.isfile(p):
            continue
        try:
            raw = open(p, "rb").read()
            im = Image.open(io.BytesIO(raw)).convert("L")
        except Exception:
            continue
        items.append(
            dict(
                source="file",
                page=None,
                name=name,
                xref=None,
                w=im.width,
                h=im.height,
                ext=os.path.splitext(name)[1].lstrip(".").lower(),
                nbytes=len(raw),
                sha=hashlib.sha256(raw).hexdigest()[:16],
                rect=None,
                placements=1,
                artboard_outside_page=False,
                img=im,
            )
        )
    return items


def granularity(items, npages):
    """Classify each page that carries a raster at all.

    page-with-one-big-raster: exactly one placed raster and it covers a
        large share of the page. Whatever panels it contains are invisible to
        this screen.
    page-with-several-rasters: two or more separately placed rasters, so
        panel-level comparison is possible on that page.
    """
    pages = {}
    for it in items:
        if it["page"] is None:
            continue
        pages.setdefault(it["page"], []).append(it)
    flat, multi, other = [], [], []
    for p in sorted(pages):
        got = pages[p]
        placed = [i for i in got if i["rect"]]
        if len(got) == 1 and got[0]["placements"] >= 1:
            area = 0.0
            if got[0]["rect"]:
                r = got[0]["rect"]
                area = (r[2] - r[0]) * (r[3] - r[1])
            flat.append({"page": p, "n_rasters": 1, "placed_area_pt2": round(area)})
        elif len(got) >= 2:
            multi.append({"page": p, "n_rasters": len(got)})
        else:
            other.append({"page": p, "n_rasters": len(got)})
    return {
        "figure_pages_total": len(pages),
        "pages_one_raster": len(flat),
        "pages_several_rasters": len(multi),
        "pages_one_raster_detail": flat,
        "pages_several_rasters_detail": multi,
        "note": (
            "pages_one_raster = pages whose only raster is a single image. Any reuse "
            "between panels inside that image is INVISIBLE to this screen. "
            "pages_several_rasters = pages where panels were embedded separately and "
            "panel-level comparison is possible."
        ),
    }


def artboard_pairs(items):
    """Pairs of rasters that are the same artboard cropped differently.

    Detected by: identical pixel size + at least one placement rect that runs
    outside the page box, or a byte-identical stream placed more than once.
    """
    out = []
    for a, b in itertools.combinations(items, 2):
        if a["sha"] == b["sha"]:
            continue
        if (a["w"], a["h"]) != (b["w"], b["h"]):
            continue
        if a["artboard_outside_page"] or b["artboard_outside_page"]:
            if a["img"] is None or b["img"] is None:
                continue
            va, vb = _unit(a["img"]), _unit(b["img"])
            if va is None or vb is None:
                continue
            c = float((va * vb).sum())
            if c >= 0.90:
                out.append({"corr": round(c, 4), "a": _ident(a), "b": _ident(b),
                            "why": "same-size raster with a placement rect outside the page box: "
                                   "one artboard cropped differently"})
    return out


def _ident(it):
    d = {"source": it["source"], "px": f"{it['w']}x{it['h']}", "sha": it["sha"]}
    if it["page"] is not None:
        d["page"] = it["page"]
        d["xref"] = it["xref"]
    else:
        d["file"] = it["name"]
    return d


def screen(items, min_px=2500, thresh=0.90, save_pairs=None, max_pairs=8):
    by_sha = {}
    for it in items:
        by_sha.setdefault(it["sha"], []).append(it)
    exact = [
        {"sha": k, "n": len(v), "where": [_ident(i) for i in v]}
        for k, v in by_sha.items()
        if len(v) > 1
    ]

    cands = []
    for a, b in itertools.combinations(items, 2):
        if a["sha"] == b["sha"]:
            continue
        if (a["w"], a["h"]) != (b["w"], b["h"]):
            continue
        if a["w"] * a["h"] < min_px:
            continue
        if a["img"] is None or b["img"] is None:
            continue
        va, vb = _unit(a["img"]), _unit(b["img"])
        if va is None or vb is None:
            continue
        c = float((va * vb).sum())
        if c >= thresh:
            cands.append((c, a, b))
    cands.sort(key=lambda t: -t[0])

    artboards = artboard_pairs(items)
    art_keys = {(x["a"]["sha"], x["b"]["sha"]) for x in artboards}
    kept = [t for t in cands if (t[1]["sha"], t[2]["sha"]) not in art_keys]

    saved = []
    if save_pairs:
        os.makedirs(save_pairs, exist_ok=True)
        for n, (c, a, b) in enumerate(kept[:max_pairs]):
            W = max(a["w"], b["w"])
            H = a["h"] + b["h"] + 10
            cv = Image.new("L", (W, H), 255)
            cv.paste(a["img"], (0, 0))
            cv.paste(b["img"], (0, a["h"] + 10))
            s = min(2.0, 1600 / max(W, H))
            tag_a = f"p{a['page']}" if a["page"] else a.get("name", "img")
            tag_b = f"p{b['page']}" if b["page"] else b.get("name", "img")
            fn = os.path.join(save_pairs, f"pair{n:02d}_corr{c:.2f}_{tag_a}__{tag_b}.png")
            cv.resize((int(W * s), int(H * s)), Image.LANCZOS).save(fn)
            saved.append(os.path.basename(fn))

    return {
        "exact_byte_groups": exact,
        "correlation_candidates": [
            {"corr": round(c, 4), "a": _ident(a), "b": _ident(b)} for c, a, b in kept
        ],
        "artboard_false_positives_removed": artboards,
        "pairs_saved": saved,
        "params": {"min_px": min_px, "corr_threshold": thresh},
    }


LIMITS = (
    "A hit is a candidate for a human eye, not a verdict. A miss is not a clean bill. "
    "Missed by construction: rescaled, cropped, rotated, flipped or re-encoded copies; "
    "vector-drawn panels; supplement and cross-paper reuse; and any reuse between panels "
    "inside a single flattened figure raster (see granularity.pages_one_raster)."
)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("pdf", nargs="?", help="paper PDF")
    ap.add_argument("--panels", help="directory of already-separated panel images")
    ap.add_argument("--out", default="screen_out", help="output directory")
    ap.add_argument("--min-px", type=int, default=2500, help="ignore rasters smaller than this many pixels")
    ap.add_argument("--corr", type=float, default=0.90, help="whole-raster correlation threshold")
    ap.add_argument("--max-pairs", type=int, default=8, help="how many side-by-side crops to save")
    args = ap.parse_args(argv)

    if not args.pdf and not args.panels:
        ap.error("give a PDF, --panels DIR, or both")
    os.makedirs(args.out, exist_ok=True)

    items = []
    npages = 0
    if args.pdf:
        if not os.path.exists(args.pdf):
            print(f"no such file: {args.pdf}")
            return 2
        if not os.path.isfile(args.pdf):
            print(f"not a file: {args.pdf}")
            return 2
        try:
            doc = pymupdf.open(args.pdf)
        except Exception as exc:
            print(f"could not open {args.pdf} as a PDF: {type(exc).__name__}: {exc}")
            return 2
        if doc.needs_pass:
            print(f"{args.pdf} is password-protected; unlock it first.")
            return 2
        npages = len(doc)
        items += pdf_rasters(doc)
    if args.panels:
        items += dir_rasters(args.panels)

    if not items:
        print("no raster images found. A vector-only PDF has nothing for this screen to compare.")
        return 2

    big = [i for i in items if i["w"] * i["h"] >= args.min_px]
    res = screen(items, min_px=args.min_px, thresh=args.corr,
                 save_pairs=args.out, max_pairs=args.max_pairs)

    report = {
        "input": {"pdf": args.pdf, "panels": args.panels, "pdf_pages": npages or None},
        "rasters_total": len(items),
        "rasters_above_min_px": len(big),
        "granularity": granularity(items, npages) if args.pdf else None,
        "screen": res,
        "limits": LIMITS,
    }
    path = os.path.join(args.out, "screen.json")
    with open(path, "w") as f:
        json.dump(report, f, indent=1)

    print(f"{len(items)} rasters ({len(big)} at or above {args.min_px} px)")
    if report["granularity"]:
        g = report["granularity"]
        print(
            "figure pages: {figure_pages_total} | one flattened raster: {pages_one_raster} | "
            "several separate rasters: {pages_several_rasters}".format(**g)
        )
        if g["pages_one_raster"]:
            print(
                f"  !! {g['pages_one_raster']} page(s) carry a single flattened raster: "
                "panel-level reuse inside them is invisible to this screen."
            )
    print(f"exact byte-identical groups: {len(res['exact_byte_groups'])}")
    print(f"size-matched correlation candidates >= {args.corr}: {len(res['correlation_candidates'])}")
    for c in res["correlation_candidates"][:10]:
        print(f"  corr {c['corr']:.3f}  {c['a'].get('page', c['a'].get('file'))} / {c['b'].get('page', c['b'].get('file'))}  {c['a']['px']}")
    if res["artboard_false_positives_removed"]:
        print(f"artboard-crop false positives removed: {len(res['artboard_false_positives_removed'])}")
    print(f"wrote {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())