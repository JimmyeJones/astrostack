"""Bundled "try it with a sample image" onboarding dataset.

A brand-new owner who installs AstroStack before their first clear night lands
on an empty app with nothing to do — every screen stays blank until real Seestar
frames arrive. This module builds a small, *generated* (nothing ships in the
image) demo target so a newcomer can walk the real journey — QC → stack → edit →
export — on real-looking data, then remove it in one click.

Design choices that keep it safe and self-contained:

* The subs are generated on demand from a tiny star-field writer (a slim,
  production copy of the test synthesiser), so the repo/image carry no binary
  fixtures.
* They are written *inside the target's own directory* (``sample_subs/``), so
  deleting the target with ``remove_files=True`` cleans up everything — source
  subs, Stage-1 cache and project DB — leaving no orphaned files.
* Each frame's WCS is injected directly (the true, known solution for the
  synthetic sky) instead of relying on ASTAP, so the demo is stackable on any
  install regardless of whether plate-solving is set up yet.
* The whole thing is additive and opt-in: it exists only after the user taps
  "Try it", uses the normal ingest/QC path, and touches no config/DB-schema/
  on-disk/default/API contract.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Literal

import numpy as np

from seestack.core.cache import CacheManager
from seestack.io.ingest import ingest_files
from seestack.io.library import Library
from seestack.io.project import Project
from seestack.io.scanner import run_qc_and_solve

# The reserved display name for the demo target. Detection (is-the-sample-loaded,
# which-target-to-remove) keys on this exact name, so keep it stable — an older
# install that already loaded a sample must stay recognisable after an upgrade.
SAMPLE_TARGET_NAME = "Sample: Orion Nebula (M42)"

# The second, opt-in demo: the same sky shot as a 2×2 **mosaic**, which is how
# the owner actually shoots (AGENTS.md §1). It is a separate target with its own
# reserved name — the one above stays byte-for-byte what the Dashboard's "Try it"
# button loads — and both are swept away by the same remove.
#
# Why it exists: every surface gated on *no coverage* (the union canvas, coverage
# levelling, per-panel photometric normalisation, the uncovered-fraction note,
# the depth map, Auto's border trim) is structurally invisible on the single
# field above, whose canvas has no uncovered pixel and one coverage plateau. A
# real mosaic bug therefore survives any number of clean passes over the field
# sample — which is exactly what happened to D1 (Auto cropping a mosaic to its
# overlap band) through twenty sweeps and three audits.
SAMPLE_MOSAIC_TARGET_NAME = "Sample: M42 mosaic (2×2)"

# The third, opt-in demo: the same 2×2 mosaic shot with **full-size panels**, so
# its union canvas is larger than the editor's proxy cap and the live preview is
# finally a *decimated* one.
#
# Why it exists: ``seestack/edit/proxy.py`` strides above ``PROXY_MAX_PX`` (1920),
# and both demos above are far below it — the field sample is 480 px wide and the
# mosaic's union canvas ~907 px — so ``get_proxy`` returns ``proxy_scale == 1.0``
# on each. Everything the editor gates on a decimated proxy is therefore
# structurally unreachable by any pass over them: the five preview↔export
# advisories (sharpen/deconvolution/denoise/hot-pixels/star-reduction), the
# preview-scale caption, and the whole of "Check it at full size" — its button,
# its modal, its navigator and its split comparison. The owner's own mosaics are
# ~3494×2470 and up, i.e. that is his everyday state, and it was the tooling's
# permanent blind spot.
SAMPLE_BIG_TARGET_NAME = "Sample: M42 mosaic (2×2, full size)"

# The fourth, opt-in demo: one ordinary single field shot **many hundreds of
# times**, so a pass finally holds the owner's *magnitude* rather than his shape.
#
# Why it exists: every sample above is six subs per pointing, and the owner's
# library is 104 targets with 5,477 subs on one of them and **35,894** on
# another. So every surface whose cost is a function of *how much he has* had
# only ever been exercised at a size where nothing can go wrong — and the dogfood
# probe could not see it either, because it measures **page height**, and the
# frames table that carried v0.455.2 lives inside a ``mah="65vh"`` scroll
# container whose height is by construction independent of its rows. That defect
# — one DOM row per sub, ~121,000 nodes on his 5,477-sub target — had to be found
# by reading the code and measuring in jsdom, which is exactly the evidence this
# demo exists to produce instead.
#
# **Read this before believing a "deep" pass:** what it reproduces is the number
# of *rows*, not the size of a picture. Its sensor is deliberately a third of the
# others' (see ``_DEEP_WIDTH``) because generation and QC are per-frame and the
# whole point is to afford hundreds of them — so the surfaces that scale with the
# frame **count** are genuinely exercised, and the ones that scale with *pixels*
# are not. Use ``big`` for those.
SAMPLE_DEEP_TARGET_NAME = "Sample: M42 (deep, many subs)"

# The fifth, opt-in demo: a pair of targets on a patch of sky whose season is
# ending, so ``/tonight``'s "Shoot these before they're gone" card has something
# to say. Two names rather than one because the card is about what the loss
# *costs*, which is a function of depth — see the ``_CLOSING_*`` block below.
SAMPLE_CLOSING_SHALLOW_TARGET_NAME = "Sample: season closing (just started)"
SAMPLE_CLOSING_DEEP_TARGET_NAME = "Sample: season closing (hours in)"
SAMPLE_CLOSING_TARGET_NAMES = (
    SAMPLE_CLOSING_SHALLOW_TARGET_NAME,
    SAMPLE_CLOSING_DEEP_TARGET_NAME,
)

# The sixth, opt-in demo: the same 2×2 mosaic shot the way the owner actually
# shoots one — **every sub dithered and every night re-framed** — so its coverage
# depths are a *continuum* rather than a handful of flat plateaus.
#
# Why it exists, and it is the narrowest "why" of the six. Every mosaic above
# puts its panels on a fixed grid and points every sub of a panel at exactly the
# same place, so each panel interior is flat, one depth holds a large share of
# the canvas, and ``coverage_trim.panel_coverage_level`` always finds its
# plateau. The owner's mosaics are the same handful of pointings revisited across
# many nights, each sub dithered and each night re-framed, on a union canvas two
# or three frame-widths across — so every panel edge lands somewhere new on every
# visit and the depth climbs in hundreds of small steps.
#
# That shape is where D1's **fourth and fifth** instalments live (v0.492.62 and
# v0.492.63: the plateau search falling through to the peak on a continuum, and
# then *finding* one at the panel-overlap band because its tolerance is relative
# to the depth it tests at). Both had to be reproduced on hand-rolled fixtures,
# and the fifth's own write-up records why: *"``webapp/sample_data.py``'s mosaic
# carries one fixed pointing error per panel, not per sub, so its panel interiors
# are flat and it finds a plateau — the dogfood tool cannot reach this class of
# bug either, for exactly the reason the fixtures could not."* This demo is that
# sentence closed. Its canvas stays **under** the editor's proxy cap on purpose,
# so it differs from the small mosaic in *pointing discipline alone* — the scale
# question is what ``big`` is for.
SAMPLE_DITHERED_TARGET_NAME = "Sample: M42 mosaic (2×2, dithered nights)"

#: Which demo to load / ask about. ``"field"`` is the default everywhere, so an
#: existing caller (and the Dashboard button) is unchanged.
SampleShape = Literal["field", "mosaic", "big", "deep", "dithered",
                     "closing"]

# Subfolder (inside the target dir) that holds the generated source subs, so a
# ``remove_files=True`` delete of the target sweeps them away too.
_SAMPLE_SUBDIR = "sample_subs"

# A modest, showpiece-plausible configuration: a handful of dithered subs of one
# bright target. Small + few so generation + QC finish in a second or two.
_N_SUBS = 6
_WIDTH = 480
_HEIGHT = 320
_N_STARS = 55
_PIXSCALE_ARCSEC = 5.0
# M42 centre (deg) — the demo pretends to be the Orion Nebula.
_RA_CENTER_DEG = 83.82
_DEC_CENTER_DEG = -5.39

# The deep sample (see ``SAMPLE_DEEP_TARGET_NAME``): many subs of one pointing.
#
# The count is what the demo is *for*. 1,200 is four times the frames table's
# render window (``frontend/src/frameWindow.ts``: 300) and an order of magnitude
# past anything this tooling has ever held, while costing about two minutes:
# generation + ingest + QC is per-frame and measured at ~0.09 s on a 160×120
# frame against ~0.41 s on the field sample's 480×320, which is the entire reason
# the sensor is smaller rather than a claim that the owner's is.
_DEEP_N_SUBS = 1200
_DEEP_WIDTH = 160
_DEEP_HEIGHT = 120
_DEEP_N_STARS = 14
# One sub every two minutes from 21:00, which is a plausible session and — unlike
# the field sample's ``22:{10 + index:02d}`` — stays a valid clock past sub 49.
_DEEP_START_HOUR = 21
_DEEP_CADENCE_S = 120

# The fifth, opt-in demo (see ``SAMPLE_CLOSING_TARGET_NAMES``): a **pair** of
# targets sitting on a patch of sky whose observing season is about to end.
#
# Why it exists. Everything else in this module is fixed sky — both mosaics and
# the deep session sit at M 42 — and a season closes as a function of the
# target's right ascension against the *date*, so no fixture, and no observing
# site, can make M 42 leave the sky in the eight weeks ahead. The card that names
# closing targets ("Shoot these before they're gone", ``/api/plan/closing``) was
# therefore the last prescriptive card on ``/tonight`` that no dogfood pass had
# ever rendered: it is pinned by jsdom alone, and the one bug found in it so far
# (v0.476.0) had to be read out of the code.
#
# Why a *pair*, and why one patch of sky. The card's whole job is to say what the
# season ending will *cost*, which is a function of how much the owner already
# has on each target — so one row cannot exercise it. Both targets sit on
# essentially the same sky deliberately: then the only thing that differs between
# the two rows is depth, which is exactly the axis the endpoint ranks and caps by,
# and neither row's placement can be blamed for the order they come out in.
#
# …but NOT on the *identical* position, which is the one thing the first build of
# this shape got wrong and a dogfood pass caught immediately. Two targets whose
# centres agree to within ``library.SAME_OBJECT_TOL_DEG`` (0.1°) are, correctly,
# what the merge nudge exists to find — so a `--closing` pass raised **"Same
# object in more than one folder?"** on the Library wall, an owner-facing warning
# about nothing, in every screenshot and every page-height baseline the pass takes.
# A flag must seed the state it is *for* and no other. One degree of declination
# is ten times that tolerance and about a thousandth of the sky's daily turn, so
# the two still share a season and a placement to within a minute of dark time.
_CLOSING_WIDTH = _DEEP_WIDTH
_CLOSING_HEIGHT = _DEEP_HEIGHT
_CLOSING_N_STARS = _DEEP_N_STARS

# "Just started" vs "well along": one short first session against 1.5 h. The
# numbers are what the demo is for — a spread wide enough that the card's
# "you have N on it" clause reads differently on the two rows — and the frames
# are the deep sample's cheap 160x120 sensor for the same reason it is, so the
# whole shape costs a few seconds rather than a few minutes.
_CLOSING_SHALLOW_SUBS = 6
_CLOSING_SHALLOW_EXPTIME_S = 10.0
_CLOSING_DEEP_SUBS = 180
_CLOSING_DEEP_EXPTIME_S = 30.0

# When the demo's session starts, and the download gap between its subs — so the
# cadence follows the exposure rather than being a constant that would make a 30 s
# sub look like a 2-minute one.
_CLOSING_START_HOUR = 21
_CLOSING_GAP_S = 5.0

#: How far apart in declination the pair's two targets sit — see the block above.
#: Ten times ``seestack.io.library.SAME_OBJECT_TOL_DEG``, so the merge nudge reads
#: them as two objects; small enough that both keep the same season and the same
#: minutes above the altitude floor.
_CLOSING_DEC_OFFSET_DEG = 1.0


@dataclass(frozen=True)
class SampleStatus:
    """Whether the demo target exists, and a couple of facts for the UI."""

    loaded: bool
    safe: str | None = None
    n_frames: int = 0


_FWHM_PX = 4.0
_STAR_SIGMA = _FWHM_PX / 2.3548
_STAR_BOX = max(7, int(np.ceil(_STAR_SIGMA * 6)))


def _star_catalog(
    *, seed: int, width: int, height: int, n_stars: int,
) -> list[tuple[int, int, float]]:
    """``(x, y, peak)`` for one patch of synthetic sky, in *sky-pixel* coordinates.

    Split out of :func:`_make_star_field` so a mosaic's panels can render **the
    same sky** — each panel is a window onto this one catalog, so the stars in an
    overlap really are the same stars. Without that, an overlap holds two
    unrelated star fields and nothing that measures a mosaic's seams (the union
    canvas, per-panel photometry, the overlap itself) is being exercised at all.

    The draw order is the original's exactly — position, position, peak, per star
    — so the single-field sample generated through this comes out bit-identical
    to the one every prior baseline was measured on.
    """
    rng_stars = np.random.default_rng(seed)
    half = _STAR_BOX // 2
    stars: list[tuple[int, int, float]] = []
    for _ in range(n_stars):
        cx = int(rng_stars.integers(half + 4, width - half - 4))
        cy = int(rng_stars.integers(half + 4, height - half - 4))
        peak = float(rng_stars.uniform(2000, 30000))
        stars.append((cx, cy, peak))
    return stars


def _render_star_field(
    stars: list[tuple[int, int, float]],
    *,
    noise_seed: int,
    star_shift: tuple[float, float],
    origin: tuple[int, int] = (0, 0),
    signal_scale: float = 1.0,
    sky_scale: float = 1.0,
    frame: tuple[int, int] | None = None,
) -> np.ndarray:
    """Render one sub: the window of ``stars`` this frame points at, uint16.

    ``origin`` is the frame's top-left corner in the catalog's sky-pixel grid (a
    mosaic panel's pointing); ``star_shift`` is the sub-pixel dither on top of
    it. ``signal_scale`` / ``sky_scale`` dim the stars and lift the sky the way a
    hazy night does — multiplicative on the signal, additive on the sky, which is
    the one thing per-frame photometric normalisation cannot fix from inside a
    single panel.

    ``frame`` is the sensor size in pixels, defaulting to the two demos' shared
    small one. The full-size mosaic passes its own, and the default keeps every
    frame the other two write bit-identical.
    """
    width, height = frame if frame is not None else (_WIDTH, _HEIGHT)
    rng_noise = np.random.default_rng(noise_seed)
    img = rng_noise.normal(
        loc=1000.0 * sky_scale, scale=50.0, size=(height, width)
    ).astype(np.float32)

    box, half = _STAR_BOX, _STAR_BOX // 2
    sigma = _STAR_SIGMA
    sx, sy = star_shift
    ox, oy = origin
    yy, xx = np.indices((box, box))
    for cx, cy, peak in stars:
        kernel = (peak * signal_scale) * np.exp(
            -((xx - half - sx) ** 2 + (yy - half - sy) ** 2) / (2 * sigma * sigma)
        )
        x0, y0 = cx - half - ox, cy - half - oy
        # A panel's edge cuts stars in half — clip the paste rather than dropping
        # them, or every panel border would be a suspiciously star-free strip.
        xa, ya = max(0, x0), max(0, y0)
        xb, yb = min(width, x0 + box), min(height, y0 + box)
        if xb <= xa or yb <= ya:
            continue
        img[ya:yb, xa:xb] += kernel[ya - y0 : yb - y0, xa - x0 : xb - x0]

    return np.clip(img, 0, 65535).astype(np.uint16)


def _make_star_field(
    *,
    seed: int,
    noise_seed: int,
    star_shift: tuple[float, float],
) -> np.ndarray:
    """A Bayer (RGGB) mosaic of Gaussian stars on a noisy sky, uint16.

    A slim production copy of ``tests/synth.make_star_field``: shared star
    positions (``seed``) with an independent noise draw (``noise_seed``) and a
    sub-pixel ``star_shift`` so a set of frames reads as a genuinely *dithered*
    session — stacking them then visibly averages the noise down (~√N).
    """
    stars = _star_catalog(seed=seed, width=_WIDTH, height=_HEIGHT, n_stars=_N_STARS)
    return _render_star_field(stars, noise_seed=noise_seed, star_shift=star_shift)


def _write_sample_fits(path: Path, *, index: int, star_shift: tuple[float, float]) -> None:
    """Write one Seestar-like sub with headers (no WCS — injected in the DB)."""
    from astropy.io import fits

    data = _make_star_field(seed=42, noise_seed=100 + index, star_shift=star_shift)
    hdu = fits.PrimaryHDU(data=data)
    hdu.header["BAYERPAT"] = "RGGB"
    hdu.header["EXPTIME"] = 10.0
    hdu.header["GAIN"] = 80.0
    hdu.header["CCD-TEMP"] = -10.0
    # Space the subs a few minutes apart so night/session views read naturally.
    hdu.header["DATE-OBS"] = f"2024-11-15T22:{10 + index:02d}:00.000"
    hdu.header["INSTRUME"] = "Seestar S50"
    hdu.header["OBJECT"] = "M42 (sample)"
    hdu.writeto(path, overwrite=True)


def _frame_wcs(
    star_shift: tuple[float, float],
    *,
    origin: tuple[int, int] = (0, 0),
    window: tuple[int, int] | None = None,
    frame: tuple[int, int] | None = None,
    center: tuple[float, float] | None = None,
):
    """The true WCS for a frame dithered by ``star_shift`` on the sensor.

    The stars moved by ``(dx, dy)`` on the sensor but stayed put on the sky, so
    the reference pixel moves with them — exactly the pairing the stacker needs
    to reproject the dithered subs back onto a common grid.

    ``origin`` / ``window`` extend the same idea to a mosaic: the sky centre
    (``crval``) is the centre of the whole ``window``, and a panel whose top-left
    corner sits at ``origin`` in that window sees it that many pixels off to one
    side. A single field is ``origin=(0, 0)`` with the window equal to the frame,
    which reproduces the original expression exactly.

    ``center`` is the sky the whole thing points at, defaulting to M 42 so every
    existing sample is byte-identical. Only the ``"closing"`` demo passes one: the
    sky position at which a season is ending is a function of the *date* the pass
    runs, so that shape's coordinates are chosen by its caller rather than fixed
    here (see :func:`_load_closing_sample`).
    """
    from astropy.wcs import WCS

    dx, dy = star_shift
    ox, oy = origin
    frame_w, frame_h = frame if frame is not None else (_WIDTH, _HEIGHT)
    win_w, win_h = window if window is not None else (frame_w, frame_h)
    ra0, dec0 = center if center is not None else (_RA_CENTER_DEG, _DEC_CENTER_DEG)
    w = WCS(naxis=2)
    w.wcs.ctype = ["RA---TAN", "DEC--TAN"]
    w.wcs.crval = [ra0, dec0]
    w.wcs.crpix = [win_w / 2 + 0.5 - ox + dx, win_h / 2 + 0.5 - oy + dy]
    w.wcs.cdelt = [-_PIXSCALE_ARCSEC / 3600.0, _PIXSCALE_ARCSEC / 3600.0]
    return w


def _wcs_header_text(
    star_shift: tuple[float, float],
    *,
    origin: tuple[int, int] = (0, 0),
    window: tuple[int, int] | None = None,
    frame: tuple[int, int] | None = None,
    center: tuple[float, float] | None = None,
) -> str:
    """:func:`_frame_wcs` as the header text the project DB stores."""
    return str(
        _frame_wcs(star_shift, origin=origin, window=window, frame=frame,
                   center=center)
        .to_header(relax=True)
    )


def _frame_center_deg(
    star_shift: tuple[float, float],
    *,
    origin: tuple[int, int] = (0, 0),
    window: tuple[int, int] | None = None,
    frame: tuple[int, int] | None = None,
    center: tuple[float, float] | None = None,
) -> tuple[float, float]:
    """Where *this frame's* centre points, in RA/Dec degrees.

    A mosaic's panels are different patches of sky, and every per-panel decision
    in the engine (QC grading, photometric normalisation, the panel labels
    themselves) clusters the frames by exactly this pair — so a mosaic sample
    whose subs all recorded the mosaic's centre would cluster as one pointing and
    exercise none of it.
    """
    frame_w, frame_h = frame if frame is not None else (_WIDTH, _HEIGHT)
    w = _frame_wcs(star_shift, origin=origin, window=window, frame=frame,
                   center=center)
    ra, dec = w.wcs_pix2world([[(frame_w - 1) / 2, (frame_h - 1) / 2]], 0)[0]
    return float(ra), float(dec)


# --- the 2×2 mosaic sample -------------------------------------------------
#
# Panels step 82 % of a frame, so neighbours share ~18 % — a Seestar mosaic's own
# shape. On top of that each panel carries a small pointing error, which is what
# makes the union canvas **ragged**: the bounding box of four jittered rectangles
# has uncovered corners, so the sample finally has NaN "no coverage" pixels to
# reason about. Deliberately integers, not a random draw: the sample must be the
# same picture on every install and in every test run.
_MOSAIC_STEP_FRAC = 0.82
_MOSAIC_JITTER_PX: tuple[tuple[int, int], ...] = ((0, 0), (12, -14), (-14, 10), (8, 14))
# Panel order is (col, row): top-left, top-right, bottom-left, bottom-right.
_MOSAIC_GRID: tuple[tuple[int, int], ...] = ((0, 0), (1, 0), (0, 1), (1, 1))
# **Uneven depth, deliberately** (AGENTS.md §1): one panel got clouded out after
# three subs. A mosaic whose panels are all equally deep reads as "nothing to
# level" and every per-panel surface stays quiet.
_MOSAIC_PANEL_SUBS: tuple[int, ...] = (6, 6, 6, 3)
# …and one panel was shot through haze: its stars are dimmer *and* its sky is
# brighter. Multiplicative on the signal, so it is the one thing per-frame
# photometric normalisation cannot fix from inside the panel (it gain-matches
# each sub against its own panel's median, and a wholly hazy panel is its own
# median) — the open "match each panel's gain from the overlaps" item.
_MOSAIC_HAZY_PANEL = 1
_MOSAIC_HAZE_SIGNAL = 0.85
_MOSAIC_HAZE_SKY = 1.08
# The thin panel was shot on the following night, so the sample also has a
# genuine two-night history the session/night surfaces can render.
_MOSAIC_NIGHTS = ("2024-11-15", "2024-11-15", "2024-11-15", "2024-11-16")
# Stars per sky window rather than per frame: the window is ~3.6× a frame's area,
# so this keeps the on-sky star density the single-field sample already has.
_MOSAIC_N_STARS = 200
_MOSAIC_SUBDIR = "sample_mosaic_subs"

# The full-size mosaic's own sensor. Everything else about it — the 2×2 grid, the
# 82 % step, the uneven depth, the hazy panel, the two nights — is the small
# mosaic's exactly, so the two differ in *scale alone* and a finding on one is a
# question about the other.
#
# 1050×700 is chosen as about the **smallest** 3:2 panel that puts the union
# canvas past the editor's whole-canvas cap (``seestack.edit.proxy.PROXY_MAX_PX``,
# 1920 since v0.516.0 — it was 1500, and 900×600 panels landed at 1686×1144 under
# it). It lands at about 1968×1336, i.e. ``proxy_scale`` 2 — the gentlest decimation
# there is, and the one a run this size actually gets. Going bigger costs
# stacking time quadratically for no new *kind* of coverage: at scale 2 every
# proxy-gated surface is already speaking.
_BIG_FRAME_W = 1050
_BIG_FRAME_H = 700
# Stars per sky window rather than per frame, matching the small mosaic's on-sky
# density (~3.6e-4 stars/px) over a window ~3.5× the area.
_BIG_N_STARS = 950
_BIG_SUBDIR = "sample_big_subs"


# --- the dithered mosaic sample's own pointing discipline -------------------
#
# Eleven nights, two subs a panel a visit: the owner's own cadence scaled down by
# about ten (his #1109 report is 876 subs over 11 re-framed nights on a 2×2), so
# a dogfood pass costs one short stack rather than an hour. The two spreads are
# what make the depths a continuum, and they are **measured, not guessed** — over
# 50 seeds of this layout, 48 present a phantom plateau at 1.5–1.9× the median
# covered depth and one declines outright, i.e. the shape reproduces both of the
# two dithered cases `tests/shapes.py` distinguishes. Dropping either spread to a
# few pixels puts the canvas straight back on plateaus: measured at a 2 % sub
# dither and a 10 % re-frame, every seed finds a level, and most find it *at* the
# median.
#
# ``panel_last_night`` is the uneven depth every mosaic demo here carries
# (AGENTS.md §1 — a mosaic whose panels are equally deep leaves every per-panel
# surface quiet): the fourth panel was clouded out after the sixth night, which
# is this shape's version of the blocky demos' 6/6/6/3.
#
# The offsets are drawn from a fixed seed rather than written out as 78 integer
# pairs, for the same reason the star catalogue is: ``np.random.default_rng``'s
# stream is stable, so the sample is the same picture on every install and in
# every test run, and the parameters above stay readable as parameters.
#
# ⚠️ **WHAT THIS DEMO CANNOT VOUCH FOR, and it is not a bug in the app: its
# per-panel *pointing* split collapses, so every surface that clusters subs by
# where they pointed is silent on it** — the depth map (`/mosaic-map`) answers
# nothing at all, and "How's my stack?" says "about 14 % of this picture is a
# thin edge … Trim border" where the blocky demo says "part of this mosaic is
# thinner than the rest … it evens out as you keep shooting". Compare the two on
# one `--mosaic --dithered` pass; the blocky one is the designed control.
#
# **Why, measured.** `pointings.pointing_groups` separates panels by
# single-linkage at `PANEL_LINK_DIST_DEG` (0.25°), whose own comment reasons that
# "a dither nudges a pointing by arc-minutes (≲0.1°), while even the tightest
# mosaic steps adjacent panels by roughly half a field of view (~0.5°)". This
# demo's sensor is 480x320 at 5"/px, i.e. a **0.667° frame** stepping 0.547° —
# only a 2.2x margin — while a real S30's 2.1° field steps 1.72°, a 6.9x one. So
# the demo under-represents that margin by 3.1x, exactly the ratio of the two
# frames, and a re-frame big enough to make the depths a continuum is also big
# enough to chain one panel to the next. The two properties do not overlap at
# this size, measured at `sub_dither_frac` 0.10 over the night spread:
#
#     night re-frame   in degrees   coverage   pointing clusters / map
#       +-2% of frame     0.013     plateau          4   2x2
#       +-5%              0.033     plateau          3   2x2 (3 panels)
#      +-10%              0.067     plateau          2   1x2
#      +-15%              0.100     plateau          2   1x2
#      +-20%              0.133     PHANTOM          1   none
#      +-30% (shipped)    0.200     PHANTOM          1   none
#
# The coverage shape is what nothing else in the repo could produce, so that is
# what this demo is for; the pointing split is live on `--mosaic`, which is one
# flag away. The limit is asserted by a test rather than remembered, so a future
# run reads the silence as designed rather than as a regression — and the lead it
# raises (what happens on a *real* install whose nightly re-framing exceeds
# 0.25°) is filed in `docs/IMPROVEMENTS.md` under "Bugs (fix these first)".
_DITHERED_NIGHTS = 11
_DITHERED_SUBS_PER_NIGHT = 2
_DITHERED_NIGHT_SPREAD_FRAC = 0.30
_DITHERED_SUB_DITHER_FRAC = 0.10
_DITHERED_LAYOUT_SEED = 43
_DITHERED_PANEL_LAST_NIGHT = (11, 11, 11, 6)
_DITHERED_FIRST_NIGHT = date(2024, 11, 5)


@dataclass(frozen=True)
class _DitherPlan:
    """How a *dithered* mosaic demo's subs are pointed, night by night.

    ``night_spread_frac`` is how far the whole raster was re-framed between
    visits and ``sub_dither_frac`` how far each sub moved within one, both as
    fractions of a frame and both drawn as integers from ``seed``.
    ``panel_last_night[i]`` is the first night panel ``i`` was *not* shot on.
    """

    nights: int
    subs_per_night: int
    night_spread_frac: float
    sub_dither_frac: float
    seed: int
    first_night: date
    panel_last_night: tuple[int, ...]


_DITHER_PLAN = _DitherPlan(
    nights=_DITHERED_NIGHTS,
    subs_per_night=_DITHERED_SUBS_PER_NIGHT,
    night_spread_frac=_DITHERED_NIGHT_SPREAD_FRAC,
    sub_dither_frac=_DITHERED_SUB_DITHER_FRAC,
    seed=_DITHERED_LAYOUT_SEED,
    first_night=_DITHERED_FIRST_NIGHT,
    panel_last_night=_DITHERED_PANEL_LAST_NIGHT,
)
# Stars per sky window rather than per frame, matching the small mosaic's on-sky
# density (~3.6e-4 stars/px) over this shape's larger union canvas.
_DITHERED_N_STARS = 350
_DITHERED_SUBDIR = "sample_dithered_subs"


@dataclass(frozen=True)
class _MosaicSample:
    """One mosaic demo: its reserved name, its sensor, and where its subs live.

    The two instances below differ **only** in scale — same grid, same step, same
    uneven depth, same hazy panel — so the full-size one is the small one's own
    picture shot with a bigger sensor, not a second fixture with its own habits.
    """

    shape: SampleShape
    name: str
    subdir: str
    frame_w: int
    frame_h: int
    n_stars: int
    noise_base: int
    object_name: str
    notes: str
    #: The per-sub pointing discipline, for the dithered demo. ``None`` is the
    #: blocky one both demos above have — one fixed pointing per panel, which is
    #: what keeps their generated pixels byte-for-byte unchanged.
    dither: _DitherPlan | None = None
    #: Stride between panels in the per-sub noise seed. It must exceed a panel's
    #: sub count or two panels would share a noise draw; 20 is what both blocky
    #: demos were built with, so leaving it alone keeps their pixels identical.
    noise_stride: int = 20

    @property
    def frame(self) -> tuple[int, int]:
        return (self.frame_w, self.frame_h)


_MOSAIC_SMALL = _MosaicSample(
    shape="mosaic",
    name=SAMPLE_MOSAIC_TARGET_NAME,
    subdir=_MOSAIC_SUBDIR,
    frame_w=_WIDTH,
    frame_h=_HEIGHT,
    n_stars=_MOSAIC_N_STARS,
    noise_base=500,
    object_name="M42 mosaic (sample)",
    notes="A generated demo mosaic — remove it any time from the Dashboard.",
)

_MOSAIC_BIG = _MosaicSample(
    shape="big",
    name=SAMPLE_BIG_TARGET_NAME,
    subdir=_BIG_SUBDIR,
    frame_w=_BIG_FRAME_W,
    frame_h=_BIG_FRAME_H,
    n_stars=_BIG_N_STARS,
    # A different noise stream from the small mosaic's, so nothing about the two
    # is accidentally shared beyond the star catalog's seed.
    noise_base=900,
    object_name="M42 mosaic (sample, full size)",
    notes="A generated full-size demo mosaic — remove it any time from the "
          "Dashboard.",
)

_MOSAIC_DITHERED = _MosaicSample(
    shape="dithered",
    name=SAMPLE_DITHERED_TARGET_NAME,
    subdir=_DITHERED_SUBDIR,
    # The small mosaic's sensor exactly: this demo differs from it in pointing
    # discipline and nothing else, so a finding on one is a question about the
    # other. (Scale is `big`'s question, and this canvas stays under the proxy
    # cap so the two cannot be confused.)
    frame_w=_WIDTH,
    frame_h=_HEIGHT,
    n_stars=_DITHERED_N_STARS,
    # Its own noise stream again, and far enough from the other two that no sub
    # of any demo shares a draw with a sub of another.
    noise_base=1300,
    object_name="M42 mosaic (sample, dithered nights)",
    notes="A generated demo mosaic shot across eleven re-framed nights — "
          "remove it any time from the Dashboard.",
    dither=_DITHER_PLAN,
    # A panel here holds up to `nights * subs_per_night` = 22 subs, so the blocky
    # demos' stride of 20 would make two panels share a noise draw.
    noise_stride=40,
)

_MOSAIC_SAMPLES: dict[str, _MosaicSample] = {
    _MOSAIC_SMALL.shape: _MOSAIC_SMALL,
    _MOSAIC_BIG.shape: _MOSAIC_BIG,
    _MOSAIC_DITHERED.shape: _MOSAIC_DITHERED,
}


@dataclass(frozen=True)
class _MosaicPanel:
    """One panel of the mosaic sample: where it points and how it was shot."""

    index: int
    origin: tuple[int, int]
    n_subs: int
    signal_scale: float
    sky_scale: float
    night: str
    #: Where each sub of this panel pointed, and each one's ``DATE-OBS``, for the
    #: dithered demo. ``None`` ⇒ every sub used the panel's own ``origin`` and a
    #: clock derived from ``night``, which is the blocky discipline both other
    #: mosaics have — so their generated pixels *and* headers are unchanged.
    sub_origins: tuple[tuple[int, int], ...] | None = None
    sub_dates: tuple[str, ...] | None = None

    def sub_origin(self, sub: int) -> tuple[int, int]:
        """Where sub ``sub`` of this panel pointed, in catalog pixel coordinates."""
        return self.origin if self.sub_origins is None else self.sub_origins[sub]

    def sub_date(self, sub: int) -> str:
        """``DATE-OBS`` for sub ``sub`` of this panel.

        The fall-through is the two blocky demos' own expression, kept verbatim
        so their headers do not move; a panel there is one night's work, so the
        minute is the sub's place in a panel-major sequence.
        """
        if self.sub_dates is not None:
            return self.sub_dates[sub]
        return f"{self.night}T22:{10 + self.index * 12 + sub:02d}:00.000"


def _mosaic_layout(cfg: _MosaicSample = _MOSAIC_SMALL,
                   ) -> tuple[list[_MosaicPanel], tuple[int, int]]:
    """The panels and the sky window they tile, in catalog pixel coordinates.

    The pointing jitter scales with the sensor, so the union canvas's *ragged*
    fraction is the same on both mosaics — a bigger sample must be a bigger
    picture of the same thing, not a tidier one.

    A demo carrying a :class:`_DitherPlan` is laid out by
    :func:`_dithered_layout` instead: there a panel is not one pointing but one
    pointing *per sub*.
    """
    if cfg.dither is not None:
        return _dithered_layout(cfg)
    step_x = int(round(cfg.frame_w * _MOSAIC_STEP_FRAC))
    step_y = int(round(cfg.frame_h * _MOSAIC_STEP_FRAC))
    jitter = [
        (int(round(jx * cfg.frame_w / _WIDTH)), int(round(jy * cfg.frame_h / _HEIGHT)))
        for jx, jy in _MOSAIC_JITTER_PX
    ]
    raw = [
        (col * step_x + jx, row * step_y + jy)
        for (col, row), (jx, jy) in zip(_MOSAIC_GRID, jitter, strict=True)
    ]
    min_x = min(x for x, _ in raw)
    min_y = min(y for _, y in raw)
    origins = [(x - min_x, y - min_y) for x, y in raw]
    window = (
        max(x for x, _ in origins) + cfg.frame_w,
        max(y for _, y in origins) + cfg.frame_h,
    )
    panels = [
        _MosaicPanel(
            index=i,
            origin=origins[i],
            n_subs=_MOSAIC_PANEL_SUBS[i],
            signal_scale=_MOSAIC_HAZE_SIGNAL if i == _MOSAIC_HAZY_PANEL else 1.0,
            sky_scale=_MOSAIC_HAZE_SKY if i == _MOSAIC_HAZY_PANEL else 1.0,
            night=_MOSAIC_NIGHTS[i],
        )
        for i in range(len(origins))
    ]
    return panels, window


def _dithered_layout(cfg: _MosaicSample,
                     ) -> tuple[list[_MosaicPanel], tuple[int, int]]:
    """The owner's own mosaic discipline: every sub pointed somewhere new.

    The same 2×2 grid at the same :data:`_MOSAIC_STEP_FRAC` overlap as the blocky
    demos, revisited over :attr:`_DitherPlan.nights` nights — the whole raster
    re-framed between visits, each sub dithered within one. The union canvas is
    therefore the bounding box of *every sub's* footprint rather than of four,
    and the per-pixel depth climbs in many small steps instead of sitting on a
    handful of levels: the shape ``coverage_trim.panel_coverage_level``'s
    continuum branches exist for, and the one no fixture in this repo could
    produce (see :data:`SAMPLE_DITHERED_TARGET_NAME`).

    Draw order is (night, panel, sub) and a panel the plan says was not shot that
    night takes no draws at all, so the stream — and the sample — is fixed.
    """
    plan = cfg.dither
    assert plan is not None  # only called for a demo that carries one
    step_x = int(round(cfg.frame_w * _MOSAIC_STEP_FRAC))
    step_y = int(round(cfg.frame_h * _MOSAIC_STEP_FRAC))
    rng = np.random.default_rng(plan.seed)
    # Per panel: (x, y, DATE-OBS) for each of its subs, in the order they were
    # shot, before the canvas origin is normalised to (0, 0).
    raw: list[list[tuple[int, int, str]]] = [[] for _ in _MOSAIC_GRID]
    for night in range(plan.nights):
        night_x = int(round(
            rng.uniform(-plan.night_spread_frac, plan.night_spread_frac) * cfg.frame_w))
        night_y = int(round(
            rng.uniform(-plan.night_spread_frac, plan.night_spread_frac) * cfg.frame_h))
        when = plan.first_night + timedelta(days=night)
        for i, (col, row) in enumerate(_MOSAIC_GRID):
            if night >= plan.panel_last_night[i]:
                continue
            for sub in range(plan.subs_per_night):
                dx = int(round(
                    rng.uniform(-plan.sub_dither_frac, plan.sub_dither_frac) * cfg.frame_w))
                dy = int(round(
                    rng.uniform(-plan.sub_dither_frac, plan.sub_dither_frac) * cfg.frame_h))
                # Five minutes a sub through one evening, panel-major within the
                # night, so the clock stays a valid time whatever the cadence is
                # and the nights' frames never interleave.
                minute = 5 + (i * plan.subs_per_night + sub) * 5
                raw[i].append((
                    col * step_x + night_x + dx,
                    row * step_y + night_y + dy,
                    f"{when.isoformat()}T21:{minute:02d}:00.000",
                ))
    min_x = min(x for shots in raw for x, _, _ in shots)
    min_y = min(y for shots in raw for _, y, _ in shots)
    panels = []
    for i, shots in enumerate(raw):
        origins = tuple((x - min_x, y - min_y) for x, y, _ in shots)
        dates = tuple(when for _, _, when in shots)
        panels.append(_MosaicPanel(
            index=i,
            # The panel's nominal pointing is its first visit's — what anything
            # asking "where is panel i?" means, and the blocky demos' `origin`.
            origin=origins[0],
            n_subs=len(origins),
            signal_scale=_MOSAIC_HAZE_SIGNAL if i == _MOSAIC_HAZY_PANEL else 1.0,
            sky_scale=_MOSAIC_HAZE_SKY if i == _MOSAIC_HAZY_PANEL else 1.0,
            night=dates[0][:10],
            sub_origins=origins,
            sub_dates=dates,
        ))
    window = (
        max(x for panel in panels for x, _ in panel.sub_origins) + cfg.frame_w,
        max(y for panel in panels for _, y in panel.sub_origins) + cfg.frame_h,
    )
    return panels, window


def _write_mosaic_fits(
    path: Path,
    *,
    stars: list[tuple[int, int, float]],
    panel: _MosaicPanel,
    sub: int,
    noise_seed: int,
    star_shift: tuple[float, float],
    cfg: _MosaicSample = _MOSAIC_SMALL,
) -> None:
    """Write one sub of one mosaic panel (no WCS — injected in the DB)."""
    from astropy.io import fits

    data = _render_star_field(
        stars,
        noise_seed=noise_seed,
        star_shift=star_shift,
        origin=panel.sub_origin(sub),
        signal_scale=panel.signal_scale,
        sky_scale=panel.sky_scale,
        frame=cfg.frame,
    )
    hdu = fits.PrimaryHDU(data=data)
    hdu.header["BAYERPAT"] = "RGGB"
    hdu.header["EXPTIME"] = 10.0
    hdu.header["GAIN"] = 80.0
    hdu.header["CCD-TEMP"] = -10.0
    hdu.header["DATE-OBS"] = panel.sub_date(sub)
    # The owner's scope (AGENTS.md §1 — an S30, not the S50 the older sample
    # names), with the focal length that says so to anything deriving the model
    # from the frame rather than trusting the string.
    hdu.header["INSTRUME"] = "Seestar S30"
    hdu.header["FOCALLEN"] = 150.0
    hdu.header["OBJECT"] = cfg.object_name
    hdu.writeto(path, overwrite=True)


def _dither_offsets(n: int) -> list[tuple[float, float]]:
    """A small spiral-ish dither pattern, first frame un-shifted (the reference)."""
    pattern = [
        (0.0, 0.0), (2.0, 1.0), (-1.5, 2.0), (-2.0, -1.5),
        (1.0, -2.0), (2.5, 2.5), (-2.5, 1.5), (0.5, -2.5),
    ]
    return [pattern[i % len(pattern)] for i in range(n)]


def sample_target_name(shape: SampleShape = "field") -> str:
    """The reserved display name for one demo shape.

    ``"closing"`` is the one shape that is a *pair* of targets, and this answers
    with the first of them — the shallow one, which is the row its card names
    first. Callers that need both use :data:`SAMPLE_CLOSING_TARGET_NAMES`.
    """
    if shape == "deep":
        return SAMPLE_DEEP_TARGET_NAME
    if shape == "closing":
        return SAMPLE_CLOSING_SHALLOW_TARGET_NAME
    cfg = _MOSAIC_SAMPLES.get(shape)
    return cfg.name if cfg is not None else SAMPLE_TARGET_NAME


def get_sample_status(lib: Library, shape: SampleShape = "field") -> SampleStatus:
    """Report whether the demo target exists (by its reserved display name)."""
    if shape == "closing":
        return _closing_sample_status(lib)
    entry = lib.find_target_by_name(sample_target_name(shape))
    if entry is None:
        return SampleStatus(loaded=False)
    try:
        proj = Project.open(lib.target_dir(entry))
    except Exception:  # noqa: BLE001 — a half-removed target reads as "not loaded"
        return SampleStatus(loaded=False)
    try:
        n_frames = sum(1 for _ in proj.iter_frames())
    finally:
        proj.close()
    return SampleStatus(loaded=True, safe=entry.safe_name, n_frames=n_frames)


def load_sample(
    lib: Library,
    shape: SampleShape = "field",
    *,
    center: tuple[float, float] | None = None,
) -> SampleStatus:
    """Create the demo target from generated subs, run QC, inject WCS.

    Idempotent: if the sample already exists it is returned unchanged rather than
    duplicated, so a double-tap is harmless. ``shape="mosaic"`` builds the second,
    opt-in demo (a separate target) and ``shape="big"`` the third, full-size one;
    the default is the single field the Dashboard's "Try it" button has always
    loaded.

    ``center`` is the sky position, and is **only** accepted for
    ``shape="closing"``, which requires it: every other shape is fixed sky on
    purpose (its generated pixels are pinned bit-identical), while a target whose
    season is ending is one whose right ascension depends on today's date. Passing
    it anywhere else raises rather than being quietly ignored, so a caller cannot
    believe it moved a sample that did not move.
    """
    if shape == "deep":
        return _load_deep_sample(lib)
    if shape == "closing":
        if center is None:
            raise ValueError(
                "shape='closing' needs a sky centre: where a season is ending "
                "depends on the date, so the caller chooses it "
                "(seestack.nightplan.closing_sky_position)")
        return _load_closing_sample(lib, center=center)
    if center is not None:
        raise ValueError(f"shape={shape!r} has a fixed sky centre; 'center' is "
                         "only for shape='closing'")
    cfg = _MOSAIC_SAMPLES.get(shape)
    if cfg is not None:
        return _load_mosaic_sample(lib, cfg)
    existing = get_sample_status(lib)
    if existing.loaded:
        return existing

    entry, proj = lib.create_target(
        SAMPLE_TARGET_NAME, ra_deg=_RA_CENTER_DEG, dec_deg=_DEC_CENTER_DEG,
        notes="A generated demo target — remove it any time from the Dashboard.",
    )
    try:
        sample_dir = lib.target_dir(entry) / _SAMPLE_SUBDIR
        sample_dir.mkdir(parents=True, exist_ok=True)
        offsets = _dither_offsets(_N_SUBS)
        for i, shift in enumerate(offsets):
            _write_sample_fits(sample_dir / f"sample_{i:03d}.fit", index=i, star_shift=shift)

        cache = CacheManager(lib.target_dir(entry))
        sources = sorted(sample_dir.glob("*.fit"))
        for _ in ingest_files(proj, cache, sources, copy_to_cache=True):
            pass

        # QC only — the frames' true WCS is injected below, so ASTAP is not needed
        # (and won't solve synthetic star fields on most installs anyway).
        run_qc_and_solve(proj, run_qc=True, run_solve=False, serial=True)

        # Pair each frame with the true solution for its dither so it stacks.
        frames = sorted(proj.iter_frames(), key=lambda f: f.source_path)
        for frame, shift in zip(frames, offsets):
            if frame.id is None:
                continue
            proj.update_frame(
                frame.id,
                wcs_json=_wcs_header_text(shift),
                ra_center_deg=_RA_CENTER_DEG,
                dec_center_deg=_DEC_CENTER_DEG,
                pixscale_arcsec=_PIXSCALE_ARCSEC,
                width_px=_WIDTH,
                height_px=_HEIGHT,
                bayer_pattern="RGGB",
            )
        n_frames = sum(1 for _ in proj.iter_frames())
    finally:
        proj.close()

    # Publish the frames to the *library* row, exactly as a scan does
    # (``scanner.py`` ends with the same call). Without it the sample's subs
    # exist only inside its project DB: the Library card reads "0/0 frames" with
    # no integration, the Dashboard's frame/integration tiles stay at zero, and
    # the Tonight planner ranks the demo as "you haven't captured any of it yet"
    # — the newcomer's first screen contradicting the sample it just made for
    # them. Cheap (one project re-open, once, on an explicit user action) and
    # idempotent, so the early-return above needs nothing.
    lib.refresh_target_stats(entry.safe_name)

    return SampleStatus(loaded=True, safe=entry.safe_name, n_frames=n_frames)


def _load_mosaic_sample(lib: Library, cfg: _MosaicSample = _MOSAIC_SMALL) -> SampleStatus:
    """Build one 2×2 mosaic demo: four overlapping panels of one shared sky.

    Same machinery as the single field — generate → ingest → QC → inject the true
    WCS — with three differences that are the whole point of it: the panels are
    windows onto **one** star catalog (so an overlap really holds the same
    stars), their depth is uneven, and one of them was shot through haze.

    ``cfg`` picks the sensor and the pointing discipline: the small mosaic, the
    full-size one whose union canvas is past the editor's proxy cap, or the
    dithered one whose every sub points somewhere new (``cfg.dither``, laid out
    by :func:`_dithered_layout`) so its coverage depths are a continuum.
    """
    existing = get_sample_status(lib, shape=cfg.shape)
    if existing.loaded:
        return existing

    panels, window = _mosaic_layout(cfg)
    stars = _star_catalog(
        seed=42, width=window[0], height=window[1], n_stars=cfg.n_stars,
    )

    entry, proj = lib.create_target(
        cfg.name, ra_deg=_RA_CENTER_DEG, dec_deg=_DEC_CENTER_DEG,
        notes=cfg.notes,
    )
    try:
        sample_dir = lib.target_dir(entry) / cfg.subdir
        sample_dir.mkdir(parents=True, exist_ok=True)
        # Filenames sort panel-major, so the ingested frames pair back up with
        # this list by sorted source path — the same pairing the field sample uses.
        plan: list[tuple[_MosaicPanel, int, tuple[float, float]]] = []
        for panel in panels:
            for sub, shift in enumerate(_dither_offsets(panel.n_subs)):
                path = sample_dir / f"sample_p{panel.index}_{sub:03d}.fit"
                _write_mosaic_fits(
                    path, stars=stars, panel=panel, sub=sub,
                    noise_seed=cfg.noise_base + panel.index * cfg.noise_stride + sub,
                    star_shift=shift, cfg=cfg,
                )
                plan.append((panel, sub, shift))

        cache = CacheManager(lib.target_dir(entry))
        sources = sorted(sample_dir.glob("*.fit"))
        for _ in ingest_files(proj, cache, sources, copy_to_cache=True):
            pass

        run_qc_and_solve(proj, run_qc=True, run_solve=False, serial=True)

        frames = sorted(proj.iter_frames(), key=lambda f: f.source_path)
        # Non-strict, like the single-field loop above: a sub that failed to
        # ingest must leave the rest pairing correctly, not raise.
        for frame, (panel, sub, shift) in zip(frames, plan, strict=False):
            if frame.id is None:
                continue
            origin = panel.sub_origin(sub)
            ra, dec = _frame_center_deg(
                shift, origin=origin, window=window, frame=cfg.frame)
            proj.update_frame(
                frame.id,
                wcs_json=_wcs_header_text(
                    shift, origin=origin, window=window, frame=cfg.frame),
                ra_center_deg=ra,
                dec_center_deg=dec,
                pixscale_arcsec=_PIXSCALE_ARCSEC,
                width_px=cfg.frame_w,
                height_px=cfg.frame_h,
                bayer_pattern="RGGB",
            )
        n_frames = sum(1 for _ in proj.iter_frames())
    finally:
        proj.close()

    lib.refresh_target_stats(entry.safe_name)
    return SampleStatus(loaded=True, safe=entry.safe_name, n_frames=n_frames)


# ---- generated calibration frames (dogfood tooling only) -------------------
#
# Nothing in the running app calls these: ``POST /api/sample`` writes *lights*
# into the library and has no business putting folders into anybody's
# ``incoming/``. They exist so ``scripts/agent-dogfood.sh --calibration`` can put
# a scratch install into the one state no pass has ever been in — holding a
# master dark and a master flat — without hand-rolling FITS in a shell heredoc,
# exactly as ``--incoming-lag`` reuses ``_write_sample_fits``.
#
# Why that state matters: every calibration surface in this app (the masters
# list, ``/api/calibration/incoming``'s one-click offer, the defect census, the
# per-target suggestions, ``auto_bind_calibration``, and the "darks were applied"
# branch of the health vocabulary) has only ever been photographed empty, and the
# health card tells the owner on *every* stack that adding darks is the single
# biggest cleanup available to him. The app has been pushing him toward a state
# its own tooling has never once occupied.

#: Frames per generated calibration folder. Above ``discover.MIN_FRAMES`` (5) so
#: the folder is actually offered, and small enough that a pass stays quick.
_CAL_N_FRAMES = 6

#: The sensor pedestal the lights already carry. ``_render_star_field`` draws its
#: sky at 1000 ADU, so a dark at this level leaves ~400 ADU of genuine sky behind
#: once it is subtracted — a physically sensible split rather than a number that
#: would drive the stack negative.
_CAL_BIAS_ADU = 600.0

#: Read noise on a single dark, in ADU. Well under the lights' own 50, so the
#: median of six frames is a clean pedestal rather than something that would add
#: grain to every calibrated sub.
_CAL_DARK_SIGMA = 8.0

#: Fixed-pattern hot pixels planted in every dark frame, as a fraction of the
#: sensor's pixels, and how far above the pedestal they sit. Fixed positions
#: across the set is what *makes* them hot pixels rather than noise, and it is
#: what the defect census reads a master dark for.
#:
#: **Read this before believing a calibrated sample picture:** the sample's
#: *lights* carry no hot pixels (their pixels are pinned bit-identical by the
#: baselines every earlier pass was measured on, and v0.386.0's parity test), so
#: repairing these costs the lights a few interpolated pixels and gains them
#: nothing. That is fine for what the flag is for — putting the defect census and
#: its repair offer in front of a browser — and dishonest if read as "calibration
#: improved this picture". The script says so in its own output.
_CAL_HOT_PIXEL_FRAC = 0.0002
_CAL_HOT_PIXEL_ADU = 12000.0

#: Corner falloff of the generated flat, as a fraction of the centre level.
#: Deliberately *gentle*: the sample's lights are drawn with no vignette at all,
#: so dividing by a strongly vignetted flat would brighten their corners by the
#: same amount and put an artefact into the picture that no real install has.
#: Five percent is enough for the flat to be a real flat and small enough that
#: the final gradient pass absorbs it.
_CAL_FLAT_VIGNETTE = 0.05

#: Level the flat is drawn at. Flats are shot to about half well depth.
_CAL_FLAT_ADU = 30000.0
_CAL_FLAT_SIGMA = 120.0


def _calibration_frame(kind: str, *, index: int,
                       frame: tuple[int, int]) -> np.ndarray:
    """One generated calibration frame's raw Bayer pixels, uint16.

    ``kind`` is the FITS frame kind (``"dark"``/``"bias"``/``"flat"``). Every
    frame of a set shares its fixed pattern (hot pixels, vignette) and draws its
    own noise, which is exactly the structure a median combine exists to exploit.
    """
    width, height = frame
    rng = np.random.default_rng(9_000 + index)
    if kind == "flat":
        yy, xx = np.indices((height, width))
        # Radius normalised so the *corner* is 1.0, i.e. the falloff constant
        # means what it says whatever the sensor's aspect ratio.
        cx, cy = (width - 1) / 2.0, (height - 1) / 2.0
        r2 = ((xx - cx) ** 2 + (yy - cy) ** 2) / (cx * cx + cy * cy)
        img = _CAL_FLAT_ADU * (1.0 - _CAL_FLAT_VIGNETTE * r2)
        img = img + rng.normal(0.0, _CAL_FLAT_SIGMA, size=(height, width))
        return np.clip(img, 0, 65535).astype(np.uint16)

    img = rng.normal(_CAL_BIAS_ADU, _CAL_DARK_SIGMA, size=(height, width))
    if kind == "dark":
        n_hot = max(1, int(round(width * height * _CAL_HOT_PIXEL_FRAC)))
        # A separate, index-independent stream: the hot pixels must land in the
        # *same* places in every frame of the set or they are not a fixed
        # pattern, and a median combine would erase them.
        hot = np.random.default_rng(4242)
        ys = hot.integers(0, height, size=n_hot)
        xs = hot.integers(0, width, size=n_hot)
        img[ys, xs] += _CAL_HOT_PIXEL_ADU
    return np.clip(img, 0, 65535).astype(np.uint16)


def write_sample_calibration_frames(
    folder: Path | str, kind: str, *, n: int = _CAL_N_FRAMES,
    frame: tuple[int, int] | None = None,
) -> int:
    """Write ``n`` generated calibration frames of ``kind`` into ``folder``.

    ``kind`` is ``"dark"``, ``"flat"`` or ``"bias"``. The headers match the
    sample lights' own acquisition (same sensor size, ``EXPTIME``, ``GAIN``,
    ``CCD-TEMP``, ``BAYERPAT``) so a master built from them is a *matching*
    master — a mismatched one is refused by the registry, which would leave the
    pass in the empty state it is trying to escape. A flat is the exception on
    exposure, as a real one is: it is shot short.

    Every frame declares itself with ``IMAGETYP``, because that card — never the
    folder's name — is the only thing :mod:`seestack.calibrate.discover` will
    classify a folder from. Returns the number of files written.
    """
    from astropy.io import fits

    if kind not in ("dark", "flat", "bias"):
        raise ValueError(f"kind must be dark/flat/bias, not {kind!r}")
    size = frame if frame is not None else (_WIDTH, _HEIGHT)
    out = Path(folder)
    out.mkdir(parents=True, exist_ok=True)
    exptime = {"dark": 10.0, "bias": 0.0, "flat": 2.0}[kind]
    for i in range(n):
        hdu = fits.PrimaryHDU(data=_calibration_frame(kind, index=i, frame=size))
        hdu.header["IMAGETYP"] = kind.capitalize()
        hdu.header["BAYERPAT"] = "RGGB"
        hdu.header["EXPTIME"] = exptime
        hdu.header["GAIN"] = 80.0
        hdu.header["CCD-TEMP"] = -10.0
        hdu.header["DATE-OBS"] = f"2024-11-15T21:{30 + i:02d}:00.000"
        hdu.header["INSTRUME"] = "Seestar S50"
        hdu.writeto(out / f"{kind}_{i:03d}.fit", overwrite=True)
    return n


# --- the deep sample -------------------------------------------------------


def _deep_date_obs(index: int) -> str:
    """``DATE-OBS`` for sub ``index`` of the deep session.

    Real arithmetic rather than the field sample's minute-field interpolation:
    that one is correct for six subs and would write ``22:60:00`` at sub 50.
    """
    from datetime import datetime, timedelta

    start = datetime(2024, 11, 15, _DEEP_START_HOUR, 0, 0)
    return (start + timedelta(seconds=_DEEP_CADENCE_S * index)).strftime(
        "%Y-%m-%dT%H:%M:%S.000")


def _write_deep_fits(
    path: Path, *, index: int, star_shift: tuple[float, float],
    stars: list[tuple[int, int, float]],
) -> None:
    """One sub of the deep session — the small sensor, a real clock, no WCS.

    ``stars`` is passed in rather than drawn per frame: the catalog is the same
    sky for every sub (that is what makes them a *session*) and drawing it once
    keeps 1,200 frames to one catalog rather than 1,200 identical ones.
    """
    from astropy.io import fits

    data = _render_star_field(
        stars, noise_seed=100 + index, star_shift=star_shift,
        frame=(_DEEP_WIDTH, _DEEP_HEIGHT),
    )
    hdu = fits.PrimaryHDU(data=data)
    hdu.header["BAYERPAT"] = "RGGB"
    hdu.header["EXPTIME"] = 10.0
    hdu.header["GAIN"] = 80.0
    hdu.header["CCD-TEMP"] = -10.0
    hdu.header["DATE-OBS"] = _deep_date_obs(index)
    hdu.header["INSTRUME"] = "Seestar S50"
    hdu.header["OBJECT"] = "M42 (sample)"
    hdu.writeto(path, overwrite=True)


def _load_deep_sample(lib: Library, *, n_subs: int | None = None) -> SampleStatus:
    """Build the deep demo: one pointing, ``n_subs`` subs, QC'd and solved.

    Shaped like :func:`load_sample`'s single field — same sky centre, same dither
    pattern, same inject-the-true-WCS step, so the target behaves like an
    ordinary solved one everywhere — and different only in the two things the
    demo is about: how many subs it has, and how cheap each one is.
    """
    # Read at call time, not bound as a default: the constant is what a caller
    # (and the suite) overrides, and a default argument would freeze it at import.
    n_subs = _DEEP_N_SUBS if n_subs is None else n_subs
    existing = get_sample_status(lib, shape="deep")
    if existing.loaded:
        return existing

    entry, proj = lib.create_target(
        SAMPLE_DEEP_TARGET_NAME, ra_deg=_RA_CENTER_DEG, dec_deg=_DEC_CENTER_DEG,
        notes="A generated demo target — remove it any time from the Dashboard.",
    )
    frame = (_DEEP_WIDTH, _DEEP_HEIGHT)
    try:
        sample_dir = lib.target_dir(entry) / _SAMPLE_SUBDIR
        sample_dir.mkdir(parents=True, exist_ok=True)
        stars = _star_catalog(
            seed=42, width=_DEEP_WIDTH, height=_DEEP_HEIGHT, n_stars=_DEEP_N_STARS)
        offsets = _dither_offsets(n_subs)
        for i, shift in enumerate(offsets):
            _write_deep_fits(
                sample_dir / f"deep_{i:05d}.fit", index=i, star_shift=shift,
                stars=stars)

        cache = CacheManager(lib.target_dir(entry))
        sources = sorted(sample_dir.glob("*.fit"))
        for _ in ingest_files(proj, cache, sources, copy_to_cache=True):
            pass

        run_qc_and_solve(proj, run_qc=True, run_solve=False, serial=True)

        frames = sorted(proj.iter_frames(), key=lambda f: f.source_path)
        for db_frame, shift in zip(frames, offsets):
            if db_frame.id is None:
                continue
            ra, dec = _frame_center_deg(shift, frame=frame)
            proj.update_frame(
                db_frame.id,
                wcs_json=_wcs_header_text(shift, frame=frame),
                ra_center_deg=ra,
                dec_center_deg=dec,
                pixscale_arcsec=_PIXSCALE_ARCSEC,
                width_px=_DEEP_WIDTH,
                height_px=_DEEP_HEIGHT,
                bayer_pattern="RGGB",
            )
        n_frames = sum(1 for _ in proj.iter_frames())
    finally:
        proj.close()

    lib.refresh_target_stats(entry.safe_name)
    return SampleStatus(loaded=True, safe=entry.safe_name, n_frames=n_frames)


def _closing_date_obs(index: int, *, exptime_s: float) -> str:
    """``DATE-OBS`` for one sub of a closing demo's session.

    Cadence follows the exposure (plus :data:`_CLOSING_GAP_S` of download), so the
    deep half's 180 subs read as one plausible evening rather than as a session
    whose frames are four times further apart than they are long.

    Dated on the *mosaic* sample's night rather than today's, like every other
    shape here: a demo claiming to have been shot tonight would put itself at the
    top of every "recent activity" surface and quietly change what the rest of a
    dogfood pass is looking at.
    """
    from datetime import datetime, timedelta

    start = datetime(2024, 11, 15, _CLOSING_START_HOUR, 0, 0)
    cadence = float(exptime_s) + _CLOSING_GAP_S
    return (start + timedelta(seconds=cadence * index)).strftime(
        "%Y-%m-%dT%H:%M:%S.000")


def _write_closing_fits(
    path: Path, *, index: int, star_shift: tuple[float, float],
    stars: list[tuple[int, int, float]], exptime_s: float,
) -> None:
    """One sub of a closing demo's session — the small sensor, no WCS.

    The only thing that differs between the pair's two targets is ``exptime_s``
    and how many of these there are: the sky, the catalog and the noise seeds are
    shared, because depth is the single variable the demo exists to vary.
    """
    from astropy.io import fits

    data = _render_star_field(
        stars, noise_seed=100 + index, star_shift=star_shift,
        frame=(_CLOSING_WIDTH, _CLOSING_HEIGHT),
    )
    hdu = fits.PrimaryHDU(data=data)
    hdu.header["BAYERPAT"] = "RGGB"
    hdu.header["EXPTIME"] = float(exptime_s)
    hdu.header["GAIN"] = 80.0
    hdu.header["CCD-TEMP"] = -10.0
    hdu.header["DATE-OBS"] = _closing_date_obs(index, exptime_s=exptime_s)
    hdu.header["INSTRUME"] = "Seestar S50"
    hdu.header["OBJECT"] = "season closing (sample)"
    hdu.writeto(path, overwrite=True)


def _closing_sample_status(lib: Library) -> SampleStatus:
    """The pair's status: loaded only when **both** targets are there.

    Half a pair is not the demo — the card it exists to light up needs two rows of
    different depth — so a partly-removed pair reads as not loaded and a reload
    rebuilds the missing half.
    """
    total = 0
    for name in SAMPLE_CLOSING_TARGET_NAMES:
        entry = lib.find_target_by_name(name)
        if entry is None:
            return SampleStatus(loaded=False)
        try:
            proj = Project.open(lib.target_dir(entry))
        except Exception:  # noqa: BLE001 — a half-removed target reads as "not loaded"
            return SampleStatus(loaded=False)
        try:
            total += sum(1 for _ in proj.iter_frames())
        finally:
            proj.close()
    first = lib.find_target_by_name(SAMPLE_CLOSING_SHALLOW_TARGET_NAME)
    return SampleStatus(
        loaded=True, safe=first.safe_name if first else None, n_frames=total)


def _load_one_closing_target(
    lib: Library, *, name: str, center: tuple[float, float], n_subs: int,
    exptime_s: float,
) -> int:
    """Build one half of the closing pair. Returns its frame count."""
    entry, proj = lib.create_target(
        name, ra_deg=float(center[0]), dec_deg=float(center[1]),
        notes="A generated demo target — remove it any time from the Dashboard.",
    )
    frame = (_CLOSING_WIDTH, _CLOSING_HEIGHT)
    try:
        sample_dir = lib.target_dir(entry) / _SAMPLE_SUBDIR
        sample_dir.mkdir(parents=True, exist_ok=True)
        stars = _star_catalog(
            seed=42, width=_CLOSING_WIDTH, height=_CLOSING_HEIGHT,
            n_stars=_CLOSING_N_STARS)
        offsets = _dither_offsets(n_subs)
        for i, shift in enumerate(offsets):
            _write_closing_fits(
                sample_dir / f"closing_{i:05d}.fit", index=i, star_shift=shift,
                stars=stars, exptime_s=exptime_s)

        cache = CacheManager(lib.target_dir(entry))
        for _ in ingest_files(proj, cache, sorted(sample_dir.glob("*.fit")),
                              copy_to_cache=True):
            pass
        run_qc_and_solve(proj, run_qc=True, run_solve=False, serial=True)

        frames = sorted(proj.iter_frames(), key=lambda f: f.source_path)
        # ``strict=False`` is today's behaviour spelled out: one frame per offset by
        # construction, and a sub QC could not read is simply not annotated.
        for db_frame, shift in zip(frames, offsets, strict=False):
            if db_frame.id is None:
                continue
            ra, dec = _frame_center_deg(shift, frame=frame, center=center)
            proj.update_frame(
                db_frame.id,
                wcs_json=_wcs_header_text(shift, frame=frame, center=center),
                ra_center_deg=ra,
                dec_center_deg=dec,
                pixscale_arcsec=_PIXSCALE_ARCSEC,
                width_px=_CLOSING_WIDTH,
                height_px=_CLOSING_HEIGHT,
                bayer_pattern="RGGB",
            )
        n_frames = sum(1 for _ in proj.iter_frames())
    finally:
        proj.close()
    lib.refresh_target_stats(entry.safe_name)
    return n_frames


def _load_closing_sample(
    lib: Library, *, center: tuple[float, float],
) -> SampleStatus:
    """Build the closing demo: two targets on one patch of sky, different depths.

    ``center`` is chosen by the caller because the answer depends on the date —
    :func:`seestack.nightplan.closing_sky_position` asks ``season_closing`` itself
    where such a target would have to sit, so the demo and the card it lights up
    cannot come to different conclusions. The deeper of the two sits
    :data:`_CLOSING_DEC_OFFSET_DEG` north of it, for the reason in the block above
    the constant: on the identical position the merge nudge is right to call them
    one object, and a dogfood flag must seed the state it is for and no other.

    Neither target is stacked. The card reads the *library registry* (position and
    kept exposure), which ``refresh_target_stats`` fills, so a stack would cost a
    dogfood pass a minute and — for everything this flag was built to photograph —
    change nothing on the screen under test.

    **One clause of that card is therefore out of reach of this flag, deliberately
    and on the record.** "What you already have on it" is read per *panel* where
    the target's newest stack spans more than one field
    (``ClosingTarget.field_fulls``, ``frontend/src/closingSeason.ts``), and
    field-fulls is measured off a stack run's canvas — so with nothing stacked the
    pair always exercises the single-field wording. Pinned instead by
    ``closingSeason.test.ts`` and ``tests/webapp/test_plan.py``. A pass that wanted
    to *photograph* the mosaic wording would have to stack one of the two onto a
    union canvas, which is a minute of pass time and a new page-height baseline for
    ``/tonight``; recorded here rather than done so the next run chooses knowingly.
    """
    existing = _closing_sample_status(lib)
    if existing.loaded:
        return existing
    ra, dec = float(center[0]), float(center[1])
    plan = (
        (SAMPLE_CLOSING_SHALLOW_TARGET_NAME, _CLOSING_SHALLOW_SUBS,
         _CLOSING_SHALLOW_EXPTIME_S, (ra, dec)),
        (SAMPLE_CLOSING_DEEP_TARGET_NAME, _CLOSING_DEEP_SUBS,
         _CLOSING_DEEP_EXPTIME_S, (ra, dec + _CLOSING_DEC_OFFSET_DEG)),
    )
    for name, n_subs, exptime_s, at in plan:
        if lib.find_target_by_name(name) is not None:
            continue                    # already there — rebuild only what's missing
        _load_one_closing_target(
            lib, name=name, center=at, n_subs=n_subs, exptime_s=exptime_s)
    return _closing_sample_status(lib)


def remove_sample(lib: Library) -> bool:
    """Delete the demo targets and their generated files.

    Removes **every** shape — one "remove the sample" action, whichever demos the
    user asked for — and returns False only when none existed.
    """
    removed = False
    names = [sample_target_name(shape)
             for shape in ("field", "mosaic", "big", "deep", "dithered")]
    # The closing demo is a pair, so it contributes both of its names rather than
    # the one ``sample_target_name`` answers with — otherwise one remove would
    # leave the deeper half of it behind in the library for good.
    names.extend(SAMPLE_CLOSING_TARGET_NAMES)
    for name in names:
        entry = lib.find_target_by_name(name)
        if entry is None:
            continue
        removed = lib.delete_target(entry.safe_name, remove_files=True) or removed
    return removed
