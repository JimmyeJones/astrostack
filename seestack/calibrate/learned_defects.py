"""
A hot/dead-pixel map learned from the run's own lights — for an owner with no darks.

Roadmap 1.0, M2 item 2 (audit ``engine.md`` I-3). Without a master dark the
defect repair in :mod:`seestack.calibrate.defects` never runs, and the always-on
per-frame suppression works *after* the bilinear debayer has already smeared each
hot photosite into a coloured 3×3 blob. As the field drifts across the sensor
those blobs land somewhere new on the sky in every sub, and κ-σ cannot reject a
residue that is several frames deep per pixel — so they stack into coloured
"walking-noise" trails.

**Method.** A hot pixel is hot in every sub, wherever the scope pointed; a star
lands on a given photosite only while the field happens to sit there. So for a
bounded, spread-out sample of the run's raw (un-debayered, unaligned) subs:

1. In each sub, every CFA phase is compared with the 3×3 median of its own
   same-colour neighbours, in units of that sub's robust noise. A photosite is an
   *outlier in that sub* when it stands ``LEARN_SIGMA`` above (hot) or below
   (dead) that, **and** its eight immediate neighbours — the other colours around
   it — are not lit with it. A star's light spreads over its neighbours, so a
   star core fails the second test even before the sample has a chance to move.
2. Per photosite, count the subs in which it was an outlier. A photosite that is
   an outlier in more than ``LEARN_MIN_SHARE`` (half) of the sample is a defect.

Step 2 is exactly a per-photosite **median** test — "the median over subs of the
photosite's isolated excess is above ``LEARN_SIGMA``" is the same statement as
"more than half the subs put it above ``LEARN_SIGMA``" — computed with one
``uint16`` counter per photosite instead of holding the sample in memory. That is
why the build costs ~two frame-sized planes per worker however many subs it
reads, never the ~1.2 GB a literal 150-sub median of a 1080×1920 sensor would.

**Not dithered?** If the field barely moved across the sample, a star sits on the
same photosites in most subs and step 2 cannot tell it from a defect. The sample's
own plate solves say how far the sky moved; when some part of the sensor saw the
same sky (within ``STILL_PX``) in more than half of the sample, the map is
**refused** (no repair at all, said in the log) rather than risk repairing
stars away. Seestar subs normally drift (alt-az field rotation and tracking
creep), and a mosaic's panels move the sky a whole field.

**Repair** reuses :class:`~seestack.calibrate.defects.DefectMap`, which replaces
each defect with the median of its working same-colour neighbours in the raw
Bayer data, before debayer, in every pass that reads subs (it rides on
``CalibrationMasters.apply_raw``).

**Cache.** The map is cached in the target's own ``cache/`` folder, keyed by the
exact sample (frame ids and file sizes/mtimes), the sensor shape and this
module's parameters, so a re-stack of the same subs reuses it and adding a night
rebuilds it. Nothing is ever written next to the subs themselves — ``incoming/``
is read-only.

**Temperature.** Dark current, and so a warm pixel's brightness, rises with
sensor temperature. One map per run is built today (the bucket is always
``"all"``); :func:`temperature_bucket` is the hook for one map per temperature
range, which also needs ``apply_raw`` to pick the map by the sub's own
temperature. R3/R5 on his data decide whether that is worth it.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import numpy as np

if TYPE_CHECKING:
    from seestack.calibrate.defects import DefectMap
    from seestack.io.project import FrameRow

log = logging.getLogger(__name__)

#: Bump when anything below changes what a map contains: it is part of the cache key.
LEARN_VERSION = 1
#: Per-sub outlier threshold, in that sub's robust noise units. Noise alone cannot
#: pass "4σ, isolated, in half of ≥8 subs" (P(z>4) ≈ 3e-5 per sub); a 4σ warm
#: photosite can still stack into a visible trail when the drift is slow.
LEARN_SIGMA = 4.0
#: A photosite must be an isolated outlier in more than this share of the sample.
LEARN_MIN_SHARE = 0.5
#: An outlier's eight neighbours must each be below this fraction of its excess.
ISOLATION = 1.0 / 3.0
#: Most subs read to learn the map (the cost is ~0.1–0.2 s each).
MAX_SAMPLE = 150
#: Fewest subs a map is learned from; below this the median means too little.
MIN_SAMPLE = 8
#: A map flagging more than this share of the sensor has latched onto structure
#: and is refused. Real sensors sit at 1e-5..1e-3; stricter than the dark-based
#: ceiling because lights carry far more structure than a dark.
MAX_LEARNED_FRACTION = 0.005
#: The sky must move more than this (sensor px) between most of the sample.
STILL_PX = 1.5

CACHE_DIRNAME = "hot_pixel_map"

_RING = np.array([[1, 1, 1], [1, 0, 1], [1, 1, 1]], dtype=bool)


def photosite_outliers(raw: np.ndarray, sigma: float = LEARN_SIGMA
                       ) -> tuple[np.ndarray, np.ndarray]:
    """``(hot, dead)`` isolated photosite outliers of one raw CFA sub.

    The R5 census's test (``seestack.diag.hot_pixels``) with the threshold as a
    parameter, NaN-safe noise, and the isolation test done on the neighbours' own
    same-colour excess (see below).
    """
    from scipy.ndimage import maximum_filter, median_filter, minimum_filter

    raw = np.asarray(raw, dtype=np.float32)
    bg = np.empty_like(raw)
    noise = np.full(raw.shape, np.inf, dtype=np.float32)
    for dy in (0, 1):
        for dx in (0, 1):
            plane = raw[dy::2, dx::2]
            if min(plane.shape) < 3:
                bg[dy::2, dx::2] = plane
                continue
            med = median_filter(plane, size=3, mode="nearest")
            resid = plane - med
            finite = resid[np.isfinite(resid)]
            mad = (float(np.median(np.abs(finite - np.median(finite)))) * 1.4826
                   if finite.size else 0.0)
            bg[dy::2, dx::2] = med
            if np.isfinite(mad) and mad > 0:
                noise[dy::2, dx::2] = mad
    excess = raw - bg
    # The neighbours are judged by *their own* excess over *their own* colour's
    # sky. Comparing their raw values with this photosite's sky (what the R5
    # census does) reads every blue photosite as "not isolated" — its red and
    # green neighbours sit far above blue sky — so a blue hot pixel was never
    # found. A star lifts its neighbours' excess; a hot photosite does not.
    nb_max = maximum_filter(excess, footprint=_RING, mode="nearest")
    nb_min = minimum_filter(excess, footprint=_RING, mode="nearest")
    with np.errstate(invalid="ignore"):
        hot = (excess > sigma * noise) & (nb_max < excess * ISOLATION)
        dead = (excess < -sigma * noise) & (nb_min > excess * ISOLATION)
    return hot, dead


def temperature_bucket(frames: Sequence[FrameRow]) -> str:  # noqa: ARG001
    """Which temperature bucket a map is learned for. Always ``"all"`` today.

    The hook for per-temperature maps (see the module docstring). Part of the
    cache file name and key, so adding buckets later cannot reuse an "all" map.
    """
    return "all"


def _night_key(frame: FrameRow) -> str:
    ts = frame.timestamp_utc or ""
    if len(ts) >= 13:
        # A night runs evening→morning: shift by 12 h so it is one date.
        try:
            from datetime import datetime, timedelta

            dt = datetime.fromisoformat(ts.replace("Z", "+00:00")[:19])
            return (dt - timedelta(hours=12)).date().isoformat()
        except ValueError:
            pass
    return ts[:10]


def pick_sample(frames: Sequence[FrameRow], max_n: int = MAX_SAMPLE) -> list[FrameRow]:
    """Up to ``max_n`` subs spread across the run's nights, then across each night.

    Round-robin over nights (each night's subs evenly spaced in time), so one long
    night cannot crowd out the others and a sample never clusters in one stretch
    of a session — the sky must move across the sample for the median to work.
    Deterministic for a given frame list (the cache key depends on it).
    """
    frames = list(frames)
    if len(frames) <= max_n:
        return sorted(frames, key=lambda f: (f.timestamp_utc or "", f.id or 0))
    nights: dict[str, list[FrameRow]] = {}
    for f in sorted(frames, key=lambda f: (f.timestamp_utc or "", f.id or 0)):
        nights.setdefault(_night_key(f), []).append(f)
    groups = [nights[k] for k in sorted(nights)]
    # Allocate quotas round-robin, then pick evenly spaced within each night.
    quota = [0] * len(groups)
    left = max_n
    while left > 0:
        progressed = False
        for i, g in enumerate(groups):
            if left and quota[i] < len(g):
                quota[i] += 1
                left -= 1
                progressed = True
        if not progressed:
            break
    out: list[FrameRow] = []
    for g, q in zip(groups, quota, strict=True):
        if q <= 0:
            continue
        idx = np.unique(np.round(np.linspace(0, len(g) - 1, q)).astype(int))
        out.extend(g[i] for i in idx)
    return out


def sky_motion(frames: Sequence[FrameRow], shape: tuple[int, int]) -> float | None:
    """The largest share of the sample that saw the *same sky* on one photosite.

    A 9×9 grid of points across the first sub's sensor is carried to the sky and
    back onto every other sub's sensor through the subs' own plate solves. For
    each point, the largest cluster of subs that put it within ``STILL_PX`` of
    one another's position; the worst point's share is returned. A cluster, not
    a spread about the median: two still mosaic panels put a star on one
    photosite in exactly half the subs, which a median-based measure reads as
    "moved". ``None`` when fewer than two subs carry a usable solve.

    Paired with the strict majority in :func:`learn_defect_mask` this is what
    makes the map star-safe: a star can be counted in at most this share of the
    subs, so if the share is at most one half it can never reach a strict
    majority. (A field-rotation pivot that falls between grid points leaves a
    still disc of radius ~STILL_PX/θ around it — a few px for a degree of
    rotation — where the isolation test is the only guard.)
    """
    from astropy.wcs.utils import pixel_to_pixel

    from seestack.io.wcs_io import wcs_from_text

    wcss = []
    for f in frames:
        try:
            w = wcs_from_text(f.wcs_json) if f.wcs_json else None
        except Exception:  # noqa: BLE001
            w = None
        if w is not None and w.has_celestial:
            wcss.append(w)
    if len(wcss) < 2:
        return None
    h, w = shape
    gx, gy = np.meshgrid(np.linspace(0.02, 0.98, 9) * w, np.linspace(0.02, 0.98, 9) * h)
    px, py = gx.ravel(), gy.ravel()
    ref = wcss[0]
    pos = np.full((len(wcss), px.size, 2), np.nan)
    pos[0, :, 0], pos[0, :, 1] = px, py
    for k, wk in enumerate(wcss[1:], start=1):
        try:
            x, y = pixel_to_pixel(ref, wk, px, py)
            pos[k, :, 0], pos[k, :, 1] = x, y
        except Exception:  # noqa: BLE001
            continue
    worst = 0.0
    for j in range(px.size):
        pts = pos[:, j, :]
        pts = pts[np.all(np.isfinite(pts), axis=1)]
        if len(pts) < 2:
            continue
        d = np.hypot(pts[:, None, 0] - pts[None, :, 0], pts[:, None, 1] - pts[None, :, 1])
        share = float((d <= STILL_PX).sum(axis=1).max()) / len(pts)
        worst = max(worst, share)
    return worst


@dataclass(frozen=True)
class LearnedDefects:
    """What a learning run found (``mask`` is ``None`` when it refused)."""

    mask: np.ndarray | None
    n_used: int
    n_hot: int = 0
    n_dead: int = 0
    reason: str = ""          # why there is no map, when there is none
    from_cache: bool = False
    cancelled: bool = False   # stopped by the user: never cached

    @property
    def n_defects(self) -> int:
        return int(self.n_hot + self.n_dead)


def learn_defect_mask(
    frames: Sequence[FrameRow],
    shape: tuple[int, int],
    *,
    max_workers: int = 4,
    cancel: Callable[[], bool] | None = None,
    progress: Callable[[int, int], None] | None = None,
) -> LearnedDefects:
    """Count isolated outliers over ``frames`` (already a bounded sample).

    Reads each sub's raw mosaic once; memory is two ``uint16`` counters plus a
    few frame-sized temporaries per worker (``max_workers`` capped at 4). The
    ``cancel`` callable is polled after every sub; a cancelled build returns no
    map (``cancelled=True``) rather than raising.
    """
    from seestack.io.fits_loader import load_seestar_raw
    from seestack.io.project import readable_frame_path

    h, w = shape
    hot_n = np.zeros((h, w), dtype=np.uint16)
    dead_n = np.zeros((h, w), dtype=np.uint16)

    def one(frame: FrameRow):
        path = readable_frame_path(frame)
        if not path:
            return None
        try:
            raw, _ = load_seestar_raw(path, debayer=False, out_dtype=np.float32)
        except Exception as exc:  # noqa: BLE001 — a bad sub just isn't counted
            log.debug("hot-pixel map: could not read %s: %s", path, exc)
            return None
        if raw.ndim != 2 or raw.shape != (h, w):
            return None
        return photosite_outliers(raw)

    used = 0
    done = 0
    workers = max(1, min(int(max_workers), 4))
    with ThreadPoolExecutor(max_workers=workers) as ex:
        from seestack.stack.stacker import _imap_bounded

        for _item, fu in _imap_bounded(ex, one, list(frames), workers):
            done += 1
            res = fu.result()
            if res is not None:
                hot, dead = res
                hot_n += hot
                dead_n += dead
                used += 1
            if progress is not None:
                progress(done, len(frames))
            if cancel is not None and cancel():
                # Stop reading; the stack's own passes see the same cancel and
                # return a cancelled result, which is how run_stack ends a run.
                return LearnedDefects(None, used, reason="cancelled", cancelled=True)
    if used < MIN_SAMPLE:
        return LearnedDefects(None, used, reason=f"only {used} readable sub(s); "
                              f"needs {MIN_SAMPLE}")
    # Strictly more than LEARN_MIN_SHARE of the subs (see ``sky_motion``).
    need = max(2, int(np.floor(LEARN_MIN_SHARE * used)) + 1)
    hot = hot_n >= need
    dead = (dead_n >= need) & ~hot
    n = int(hot.sum() + dead.sum())
    if n > MAX_LEARNED_FRACTION * h * w:
        return LearnedDefects(None, used, reason=(
            f"{n} photosites ({100.0 * n / (h * w):.2f}% of the sensor) is too many "
            "to be credible as sensor defects"))
    return LearnedDefects(hot | dead, used, n_hot=int(hot.sum()), n_dead=int(dead.sum()))


def _cache_key(sample: Sequence[FrameRow], shape: tuple[int, int], bucket: str) -> str:
    h = hashlib.sha256()
    h.update(json.dumps({
        "v": LEARN_VERSION, "sigma": LEARN_SIGMA, "share": LEARN_MIN_SHARE,
        "iso": ISOLATION, "max_frac": MAX_LEARNED_FRACTION, "still": STILL_PX,
        "shape": list(shape), "bucket": bucket,
    }, sort_keys=True).encode())
    for f in sample:
        h.update(f"{f.id}|{f.source_path}|{f.source_size_bytes}|{f.source_mtime}\n".encode())
    return h.hexdigest()


def cache_path(project_dir: Path, bucket: str = "all") -> Path:
    return Path(project_dir) / "cache" / CACHE_DIRNAME / f"map-{bucket}.npz"


def _read_cache(path: Path, key: str, shape: tuple[int, int]) -> LearnedDefects | None:
    try:
        with np.load(path, allow_pickle=False) as z:
            meta = json.loads(str(z["meta"]))
            if meta.get("key") != key or tuple(meta.get("shape", ())) != tuple(shape):
                return None
            if not meta.get("has_map"):
                return LearnedDefects(None, int(meta.get("n_used", 0)),
                                      reason=str(meta.get("reason", "")), from_cache=True)
            bits = z["bits"]
        mask = np.unpackbits(bits)[: shape[0] * shape[1]].reshape(shape).astype(bool)
        return LearnedDefects(mask, int(meta["n_used"]), n_hot=int(meta["n_hot"]),
                              n_dead=int(meta["n_dead"]), from_cache=True)
    except FileNotFoundError:
        return None
    except Exception as exc:  # noqa: BLE001 — a damaged cache is simply rebuilt
        log.info("hot-pixel map cache unreadable (%s); rebuilding", exc)
        return None


def _write_cache(path: Path, key: str, shape: tuple[int, int],
                 learned: LearnedDefects) -> None:
    meta: dict[str, Any] = {"key": key, "shape": list(shape), "n_used": learned.n_used,
                            "has_map": learned.mask is not None,
                            "n_hot": learned.n_hot, "n_dead": learned.n_dead,
                            "reason": learned.reason, "version": LEARN_VERSION}
    bits = (np.packbits(learned.mask.ravel()) if learned.mask is not None
            else np.zeros(0, dtype=np.uint8))
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        with open(tmp, "wb") as fh:
            np.savez_compressed(fh, meta=np.array(json.dumps(meta)), bits=bits)
        os.replace(tmp, path)
    except OSError as exc:  # a read-only or full library still stacks
        log.info("hot-pixel map not cached (%s)", exc)


def learned_defect_map_for_run(
    project_dir: Path | None,
    frames: Sequence[FrameRow],
    shape: tuple[int, int],
    *,
    max_workers: int = 4,
    cancel: Callable[[], bool] | None = None,
    progress: Callable[[int, int], None] | None = None,
) -> tuple[DefectMap | None, LearnedDefects]:
    """The run's learned defect map (or ``None``) and what was found.

    Samples the frames, checks the sky moved across the sample, reuses the
    target's cached map when the sample is unchanged, else learns and caches it.
    """
    from seestack.calibrate.defects import DefectMap

    frames = [f for f in frames if (f.width_px is None or f.height_px is None)
              or (int(f.height_px), int(f.width_px)) == tuple(shape)]
    sample = pick_sample(frames)
    if len(sample) < MIN_SAMPLE:
        return None, LearnedDefects(None, len(sample), reason=(
            f"only {len(sample)} sub(s); a map needs {MIN_SAMPLE}"))
    bucket = temperature_bucket(sample)
    key = _cache_key(sample, shape, bucket)
    path = cache_path(project_dir, bucket) if project_dir is not None else None
    learned = _read_cache(path, key, shape) if path is not None else None
    if learned is None:
        still = sky_motion(sample, shape)
        if still is not None and still > LEARN_MIN_SHARE:
            learned = LearnedDefects(None, 0, reason=(
                f"the sky barely moved between these subs ({100 * still:.0f}% saw the "
                "same sky on one spot), so stars cannot be told from hot pixels"))
        else:
            learned = learn_defect_mask(sample, shape, max_workers=max_workers,
                                        cancel=cancel, progress=progress)
        if path is not None and not learned.cancelled:
            _write_cache(path, key, shape, learned)
    if learned.mask is None:
        log.warning("Hot-pixel map from the subs: not used — %s", learned.reason)
        return None, learned
    log.info("Hot-pixel map from %d subs%s: %d hot + %d dead photosite(s) repaired "
             "before debayer", learned.n_used, " (cached)" if learned.from_cache else "",
             learned.n_hot, learned.n_dead)
    return DefectMap.from_mask(learned.mask), learned
