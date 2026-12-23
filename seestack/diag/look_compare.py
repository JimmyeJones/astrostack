"""Today's Auto next to the opt-in "Finished" look, on the owner's own targets.

Roadmap 1.0, test R8, for M3 ("Auto makes a finished picture"). The finished
look (``seestack.edit.presets.finished_auto_knobs`` and
``seestack.edit.finished_look``) was built and measured on synthetic scenes; it
becomes the default only after the owner has *seen* it on his own pictures and
picked it (AGENTS.md §5). This puts the two side by side in his report, so he
does not have to run anything.

**Method.** Up to :data:`MAX_TARGETS` targets of different kinds, chosen from
what the library already knows — catalogue family (galaxy, nebula, cluster), the
newest stack's mosaic flag and canvas size, and sub counts:

* a galaxy, an emission nebula, the biggest nebula **mosaic**, a star cluster,
  and the **thinnest** target that has a stack; any slot the library cannot fill
  goes to the deepest remaining target.

For each, the newest stack is read **strided** (at most :data:`RENDER_MAX_PX`
on the long side — a memmap view, never the whole canvas), and the one-click
Auto recipe is built and rendered twice, classic and finished, exactly as
``presets.auto_recipe`` builds it for the editor (no taste profile, no border
trim: the comparison is of the two looks, not of his tweaks). It stores:

* two small side-by-side JPEGs (classic left, finished right) as base64 data
  URLs: the whole frame at :data:`OVERVIEW_PX` per half, and a 1:1 detail crop
  of :data:`DETAIL_PX` around the brightest structure;
* :func:`seestack.edit.look_metrics.look_numbers` for each look — sky level,
  sky grain, share of white-clipped stars, blown area and sky colour balance;
* whether the finished look chose its linked (nebula-filled) stretch.

**Read-only and bounded.** Nothing is written anywhere (no proxy cache, no
recipe, nothing under ``incoming/``): the stack and its coverage map are opened
read-only and strided in memory. ``should_stop`` is checked between targets
and between the two renders. Five targets at ~1000 px take well under a minute.

**Privacy.** Catalogue names, numbers and the pictures of his own targets —
which is the point of the comparison and what he asked for. No path, header
value, date or site coordinate.
"""
from __future__ import annotations

import base64
import io
import math
from pathlib import Path
from typing import Any

import numpy as np

from seestack.diag import Diagnostic, DiagnosticStopped

MAX_TARGETS = 5
#: The long side, in pixels, each stack is read at for the comparison.
RENDER_MAX_PX = 1000
#: Long side of each half of the overview picture.
OVERVIEW_PX = 400
#: Side of each half of the 1:1 detail crop.
DETAIL_PX = 200
JPEG_QUALITY = 80
#: A target needs this many accepted subs before it is worth comparing at all.
MIN_SUBS = 5


def _family(entry: Any) -> tuple[str | None, str]:
    """(catalogue family, catalogue name) — the name falls back to the target's
    own library name when the catalogue does not know it."""
    try:
        from seestack.edit.presets import catalog_family
        from seestack.objectinfo import identify_object

        info = identify_object(entry.name, entry.ra_deg, entry.dec_deg)
    except Exception:  # noqa: BLE001 — identification is best-effort
        info = None
    fam = None
    name = str(entry.name)
    if info is not None:
        from seestack.edit.presets import catalog_family

        fam = catalog_family(getattr(info, "type", None))
        name = str(getattr(info, "name", None) or name)
    return fam, name


def _latest_stack(library: Any, entry: Any) -> dict[str, Any] | None:
    """The newest linear stack of ``entry`` that is still on disk, or ``None``."""
    from seestack.stack.output import fits_is_display_space

    try:
        proj = library.open_target(entry.safe_name)
    except Exception:  # noqa: BLE001
        return None
    try:
        for r in proj.iter_stack_runs():
            fp = getattr(r, "fits_path", None)
            if not fp or not Path(fp).exists():
                continue
            try:
                if fits_is_display_space(fp):
                    continue
            except Exception:  # noqa: BLE001
                continue
            return {"fits_path": fp, "is_mosaic": bool(r.is_mosaic),
                    "canvas_px": int((r.canvas_w or 0) * (r.canvas_h or 0)),
                    "n_frames_used": int(r.n_frames_used or 0)}
        return None
    finally:
        proj.close()


def choose_targets(cands: list[dict[str, Any]], k: int = MAX_TARGETS) -> list[dict[str, Any]]:
    """Up to ``k`` candidates of different kinds (see the module docstring).
    Each candidate carries ``family``, ``is_mosaic``, ``canvas_px`` and ``subs``;
    the chosen ones gain a ``kind`` label."""
    left = [c for c in cands if c.get("subs", 0) >= MIN_SUBS]
    chosen: list[dict[str, Any]] = []

    def take(kind: str, pool: list[dict[str, Any]], key) -> None:  # noqa: ANN001
        pool = [c for c in pool if c in left]
        if not pool or len(chosen) >= k:
            return
        best = max(pool, key=key)
        left.remove(best)
        chosen.append({**best, "kind": kind})

    by_subs = lambda c: c.get("subs", 0)  # noqa: E731
    take("galaxy", [c for c in left if c.get("family") == "galaxy"], by_subs)
    take("emission nebula", [c for c in left if c.get("family") == "nebula"
                             and not c.get("is_mosaic")], by_subs)
    take("big nebula mosaic", [c for c in left if c.get("is_mosaic")],
         lambda c: (c.get("family") == "nebula", c.get("canvas_px", 0)))
    take("star cluster", [c for c in left if c.get("family") == "cluster"], by_subs)
    take("faint / thin", list(left), lambda c: -c.get("subs", 0))
    while len(chosen) < k and left:
        take("other", list(left), by_subs)
    return chosen


def _read_strided(fits_path: str) -> tuple[np.ndarray, int, np.ndarray | None]:
    """``(rgb, step, coverage)`` — the stack strided to ≤ :data:`RENDER_MAX_PX`,
    read through a memmap (only the sampled rows are paged in), and its coverage
    map on the same grid when it has one. Read-only."""
    from astropy.io import fits

    from seestack.edit.proxy import load_coverage

    with fits.open(fits_path, memmap=True, mode="readonly") as hdul:
        hdu = next(h for h in hdul if getattr(h, "data", None) is not None)
        data = hdu.data
        if data.ndim == 3:
            h, w = data.shape[1], data.shape[2]
            step = max(1, int(math.ceil(max(h, w) / RENDER_MAX_PX)))
            arr = np.asarray(data[:3, ::step, ::step], dtype=np.float32)
            rgb = np.transpose(arr, (1, 2, 0))
            if rgb.shape[2] == 1:
                rgb = np.repeat(rgb, 3, axis=2)
        else:
            h, w = data.shape
            step = max(1, int(math.ceil(max(h, w) / RENDER_MAX_PX)))
            plane = np.asarray(data[::step, ::step], dtype=np.float32)
            rgb = np.stack([plane, plane, plane], axis=-1)
    rgb = np.ascontiguousarray(rgb, dtype=np.float32)
    cov = None
    try:
        cov = load_coverage(fits_path, step=step)
        if cov is not None and cov.shape[:2] != rgb.shape[:2]:
            cov = None
    except Exception:  # noqa: BLE001 — leveling simply does nothing without it
        cov = None
    return rgb, step, cov


def render_look(rgb: np.ndarray, *, look: str, is_mosaic: bool, step: int,
                coverage: np.ndarray | None,
                catalog_family: str | None) -> tuple[np.ndarray, bool]:
    """One look's one-click Auto render of a strided stack, as displayed
    (``(H, W, 3)`` in [0, 1], NaN = uncovered) — and whether its stretch is the
    linked one."""
    from seestack.edit.pipeline import apply_recipe
    from seestack.edit.presets import auto_recipe
    from seestack.edit.registry import EditContext

    rec = auto_recipe(rgb, is_mosaic=is_mosaic, coverage=coverage if is_mosaic else None,
                      proxy_scale=float(step), catalog_family=catalog_family,
                      look=look)
    linked = any(o.id == "tone.stretch" and o.params.get("linked") for o in rec.ops)
    ctx = EditContext(coverage=coverage, proxy_scale=float(step), is_proxy=True)
    return apply_recipe(rgb, rec, ctx), bool(linked)


def _to_u8(disp: np.ndarray) -> np.ndarray:
    a = np.nan_to_num(np.asarray(disp, dtype=np.float32), nan=0.0)
    return (np.clip(a, 0.0, 1.0) * 255.0 + 0.5).astype(np.uint8)


def _resize(u8: np.ndarray, long_side: int) -> np.ndarray:
    from PIL import Image

    h, w = u8.shape[:2]
    s = long_side / max(h, w)
    if s >= 1.0:
        return u8
    im = Image.fromarray(u8).resize((max(1, round(w * s)), max(1, round(h * s))),
                                    Image.LANCZOS)
    return np.asarray(im)


def _jpeg_data_url(u8: np.ndarray) -> str:
    from PIL import Image

    buf = io.BytesIO()
    Image.fromarray(u8).save(buf, format="JPEG", quality=JPEG_QUALITY, optimize=True)
    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


def _side_by_side(a: np.ndarray, b: np.ndarray, gap: int = 4) -> np.ndarray:
    h = max(a.shape[0], b.shape[0])
    out = np.zeros((h, a.shape[1] + gap + b.shape[1], 3), dtype=np.uint8)
    out[:a.shape[0], :a.shape[1]] = a
    out[:b.shape[0], a.shape[1] + gap:] = b
    return out


def _detail_origin(disp: np.ndarray, side: int) -> tuple[int, int]:
    """Top-left of a ``side`` square centred on the brightest *extended* region
    (a heavily blurred luminance, so one star does not win), kept inside."""
    from scipy.ndimage import uniform_filter

    h, w = disp.shape[:2]
    lum = np.nan_to_num(np.asarray(disp, dtype=np.float32).mean(axis=2), nan=0.0)
    sm = uniform_filter(lum, size=max(3, side // 2))
    y, x = np.unravel_index(int(np.argmax(sm)), sm.shape)
    y0 = int(np.clip(y - side // 2, 0, max(0, h - side)))
    x0 = int(np.clip(x - side // 2, 0, max(0, w - side)))
    return y0, x0


def compare_pictures(classic: np.ndarray, finished: np.ndarray) -> dict[str, str]:
    """The two side-by-side JPEG data URLs for one target."""
    a, b = _to_u8(classic), _to_u8(finished)
    over = _side_by_side(_resize(a, OVERVIEW_PX), _resize(b, OVERVIEW_PX))
    side = min(DETAIL_PX, a.shape[0], a.shape[1])
    y0, x0 = _detail_origin(finished, side)
    det = _side_by_side(a[y0:y0 + side, x0:x0 + side], b[y0:y0 + side, x0:x0 + side])
    return {"overview_jpeg": _jpeg_data_url(over), "detail_jpeg": _jpeg_data_url(det)}


def run(library, *, progress=None, should_stop=None) -> dict[str, Any]:  # noqa: ANN001
    from seestack.edit.look_metrics import look_numbers
    from seestack.edit.presets import LOOK_CLASSIC, LOOK_FINISHED

    def stop() -> None:
        if should_stop is not None and should_stop():
            raise DiagnosticStopped("stopped")

    entries = list(library.list_targets())
    # Rank by sub count first so only the likeliest few are opened at all: the
    # record alone (no stack, no FITS) answers everything the choice needs but
    # the newest stack's mosaic flag and canvas, which are one DB read each.
    entries.sort(key=lambda e: -(e.n_frames_accepted or 0))
    cands: list[dict[str, Any]] = []
    for i, e in enumerate(entries):
        stop()
        if progress is not None:
            progress("choosing targets", i, len(entries))
        if (e.n_frames_accepted or 0) < MIN_SUBS:
            continue
        st = _latest_stack(library, e)
        if st is None:
            continue
        fam, name = _family(e)
        cands.append({"name": name, "family": fam, "subs": int(e.n_frames_accepted or 0),
                      **st})
    chosen = choose_targets(cands)
    out: list[dict[str, Any]] = []
    for i, c in enumerate(chosen):
        stop()
        if progress is not None:
            progress("rendering both looks", i, len(chosen))
        row: dict[str, Any] = {"name": c["name"], "kind": c["kind"],
                               "family": c.get("family") or "unidentified",
                               "subs": c["subs"], "mosaic": bool(c["is_mosaic"])}
        try:
            rgb, step, cov = _read_strided(c["fits_path"])
            row["rendered_px"] = [int(rgb.shape[1]), int(rgb.shape[0])]
            classic, _ = render_look(rgb, look=LOOK_CLASSIC, is_mosaic=c["is_mosaic"],
                                     step=step, coverage=cov,
                                     catalog_family=c.get("family"))
            stop()
            finished, linked = render_look(rgb, look=LOOK_FINISHED,
                                           is_mosaic=c["is_mosaic"], step=step,
                                           coverage=cov, catalog_family=c.get("family"))
            del rgb
            row["finished_used_linked_stretch"] = linked
            row["classic"] = look_numbers(classic)
            row["finished"] = look_numbers(finished)
            row.update(compare_pictures(classic, finished))
        except DiagnosticStopped:
            raise
        except Exception as exc:  # noqa: BLE001 — one target is reported, not fatal
            row["error"] = type(exc).__name__
        out.append(row)
    size = sum(len(r.get("overview_jpeg", "")) + len(r.get("detail_jpeg", "")) for r in out)
    return {
        "how_to_read": ("Each picture is classic Auto on the left and the new "
                        "finished look on the right. Numbers are 0-255 levels: sky = "
                        "sky brightness, grain = sky noise, white_stars_pct = stars "
                        "burnt to pure white, sky_cast = how far the sky is from grey."),
        "candidates": len(cands),
        "targets": out,
        "pictures_bytes": size,
    }


DIAGNOSTIC = Diagnostic(
    name="look_compare",
    version=1,
    question=("How do today's Auto and the new finished look compare on up to five of "
              "the owner's own targets of different kinds? (1.0 roadmap R8, M3)"),
    run=run,
    on_demand=True,
    ready=lambda library: any((e.n_frames_accepted or 0) >= MIN_SUBS
                              for e in library.list_targets()),
)
