"""Background & gradient operations — thin wrappers over existing seestack.bg code.

All three register with ``additive_field=True``, and that is a claim about the
engine code they wrap, checked rather than assumed: every one of them subtracts a
fitted sky model and does nothing else — ``final_gradient`` does
``out[..., c] - bg`` per channel (and ``- sky`` in the channel-matching tail),
``coverage_leveling`` does ``out[..., c][region] -= offset`` per coverage level,
and ``subtract_background`` documents itself as returning the input minus a
per-channel 2-D fit. Nothing here scales, warps or reorders a pixel.

That is what lets the pipeline record ``after − before`` and replay it onto a
*window* of the same picture instead of re-fitting there — a mesh fitted on a
512×512 crop is a fit of the crop, not of the picture. See
:meth:`seestack.edit.registry.EditContext.replay_field`. If one of these ops ever
gains a non-additive step, drop its flag in the same commit.
"""

from __future__ import annotations

import numpy as np

from seestack.edit.registry import EditContext, EditParam, OpSpec, register


def _scaled_box(ctx: EditContext, px: int, minimum: int = 16) -> int:
    """A full-res box/mesh size expressed in *this render's* pixels.

    ``box_size`` (and ``dilate_px``) are full-resolution pixel measures. On the
    decimated live-preview proxy a box of ``px`` full-res pixels covers
    ``proxy_scale`` times more of the scene, so the gradient mesh would be
    estimated at a coarser physical scale in the preview than in the export.
    Shrinking it by ``proxy_scale`` keeps the mesh at the same physical scale
    (preview↔export parity), floored so ``Background2D`` still gets a sane box
    with a few cells across the (small) proxy. On the export (``proxy_scale ==
    1``) this is a no-op, so the exported result is unchanged.
    """
    return max(minimum, round(ctx.scaled_px(px)))


def _subtract(rgb: np.ndarray, params: dict, ctx: EditContext) -> np.ndarray:
    from seestack.bg.per_frame import BackgroundOptions, subtract_background

    opts = BackgroundOptions(
        box_size=_scaled_box(ctx, int(params.get("box_size", 128))),
        # The object-mask dilation is a full-res pixel measure too; scale it by
        # proxy_scale (floor 0 so a small dilation can vanish on a heavy proxy) so
        # the sky fit masks the same physical halo preview↔export, exactly as
        # box_size and _final_gradient's dilate_px already do.
        dilate_object_mask_px=_scaled_box(ctx, 4, minimum=0),
        mode=str(params.get("mode", "per_channel")),
        enabled=True,
        # Lets the object detector scale its own internal full-res pixel measures
        # (the minimum detection area, the extended-structure block) the same way,
        # so preview and export mask the same structure.
        proxy_scale=float(ctx.proxy_scale),
    )
    # for_image_size (called inside subtract_background) floors box_size further
    # for tiny images, so the mesh always tiles the proxy.
    # Pass an errors collector so a failed fit *surfaces* in the editor instead of
    # silently returning the input (or partially subtracting and colour-shifting).
    errors: list[str] = []
    out = subtract_background(rgb, opts, use_gpu=ctx.use_gpu, errors=errors)
    if errors:
        raise RuntimeError("; ".join(errors))
    return out


def _final_gradient(rgb: np.ndarray, params: dict, ctx: EditContext) -> np.ndarray:
    from seestack.bg.final_gradient import FinalGradientOptions, remove_final_gradient

    if bool(params.get("dark_sky_anchor", False)):
        # The finished look on a nebula-filled frame: fit the gradient through the
        # real sky only — a lower envelope of tile medians, per channel — instead
        # of through everything the object mask misses, which on such a frame is
        # mostly faint nebula (audit 2026-11-26, editor §2 item 2; measured in
        # ``finished_look.sky_envelope``). The surface is a whole-picture fit, so
        # it goes through ``ctx.fit``; it is resolution-free, so a preview and its
        # export subtract the same one. Nothing else of the shipped fit runs.
        from seestack.edit.finished_look import (
            DARK_TILE_PX,
            sky_envelope,
            subtract_sky_envelope,
        )

        src = rgb
        env = ctx.fit("sky_envelope",
                      lambda: sky_envelope(src, ctx.scaled_px(DARK_TILE_PX)))
        if env is None:
            raise RuntimeError("gradient fit failed: too little sky to anchor on")
        return subtract_sky_envelope(rgb, env)

    opts = FinalGradientOptions(
        enabled=True,
        mode=str(params.get("mode", "luminance")),
        box_size=_scaled_box(ctx, int(params.get("box_size", 256))),
        detect_sigma=float(params.get("detect_sigma", 2.5)),
        # dilate_px is a full-res pixel measure too — scale it (floor 0 so a
        # small full-res dilation can legitimately vanish on a heavy proxy).
        dilate_px=_scaled_box(ctx, int(params.get("dilate_px", 16)), minimum=0),
        match_channels=bool(params.get("match_channels", True)),
        # Lets the object detector scale its own internal full-res pixel
        # measures the same way, so preview and export mask the same structure.
        proxy_scale=float(ctx.proxy_scale),
    )
    # Surface a failed gradient fit in the editor rather than silently returning
    # the input (Background2D failure is this op's most likely real failure).
    errors: list[str] = []
    out = remove_final_gradient(rgb, opts, errors=errors)
    if errors:
        raise RuntimeError("; ".join(errors))
    return out


def _level_coverage(rgb: np.ndarray, params: dict, ctx: EditContext) -> np.ndarray:
    if ctx.coverage is None:
        return rgb  # nothing to level against (single-field image)
    # The coverage map is captured at the image's native geometry; if an earlier
    # geometry op (crop/rotate/resize) already changed the frame shape, we can't
    # align them, so skip rather than crash the whole render.
    if ctx.coverage.shape[:2] != rgb.shape[:2]:
        return rgb
    from seestack.bg.coverage_leveling import level_by_coverage

    # Pass the proxy scale so the per-level pixel-count floor is measured in
    # full-res-equivalent pixels: the live-preview proxy is strided, so without
    # this a mosaic panel would be leveled in the full-res export yet skipped in
    # the preview (a visible preview↔export panel-step mismatch).
    # Bin the panels by how many subs actually cover each pixel when the run
    # recorded that, rather than by the weighted coverage map: with quality
    # weighting on (the walk-away default) a Σ-weights bin splits one real panel
    # across several levels along weight boundaries, and each half then gets its
    # sky pushed to zero separately — a step-generating mechanism inside the very
    # pass meant to remove steps. Shape-guarded like `ctx.coverage` above, and
    # `None` on every pre-existing run falls back to exactly today's binning.
    frame_cov = ctx.frame_coverage
    if frame_cov is not None and frame_cov.shape[:2] != rgb.shape[:2]:
        frame_cov = None
    return level_by_coverage(
        rgb, ctx.coverage, frame_coverage=frame_cov,
        object_sigma=float(params.get("object_sigma", 2.0)),
        # The object-mask dilation is a full-res pixel measure too — scale it by
        # proxy_scale (floor 0 so a small dilation can vanish on a heavy proxy)
        # so the sky fit masks the same physical halo preview↔export, exactly as
        # the sibling background.subtract op already does. Left unscaled, a ×4
        # proxy dilated by the hardcoded 4 masks a 16-full-res-px halo vs 4 px on
        # the export, feeding a different sky population into each level's median.
        dilate_object_mask_px=_scaled_box(ctx, 4, minimum=0),
        proxy_scale=ctx.proxy_scale)


_MODE = ["per_channel", "luminance"]

register(OpSpec(
    id="background.subtract", label="Background subtract", group="background", glossary="background-flattening",
    stage="linear", apply=_subtract, proxy_safe=True, additive_field=True,
    help="Subtract a per-tile sky model to flatten gradients and vignetting.",
    params=[
        EditParam("mode", "Mode", "enum", default="per_channel", options=_MODE,
                  option_labels={"per_channel": "Per channel", "luminance": "Luminance"},
                  help="Per channel for star fields; luminance for emission nebulae."),
        EditParam("box_size", "Box size", "int", default=128, min=32, max=512, step=16,
                  group="advanced",
                  help="Tile size (px) for the sky model. Larger follows only broad "
                       "gradients; smaller can over-fit and eat real signal."),
    ],
))

register(OpSpec(
    id="background.final_gradient", label="Gradient removal", group="background", glossary="background-flattening",
    stage="linear", apply=_final_gradient, proxy_safe=True, additive_field=True,
    help="Object-masked gradient removal — protects stars/nebulosity while flattening sky.",
    params=[
        EditParam("mode", "Mode", "enum", default="luminance", options=_MODE,
                  option_labels={"per_channel": "Per channel", "luminance": "Luminance"},
                  help="Per channel corrects a colour cast in the gradient; luminance "
                       "flattens brightness only (safest for emission nebulae)."),
        EditParam("box_size", "Box size", "int", default=256, min=64, max=1024, step=32,
                  group="advanced",
                  help="Tile size (px) for the gradient model. Larger follows only "
                       "broad gradients; smaller can over-fit and eat real signal."),
        EditParam("detect_sigma", "Object σ", "float", default=2.5, min=1.0, max=6.0,
                  step=0.1, group="advanced",
                  help="How aggressively to mask off stars/nebulosity before fitting "
                       "the sky. Lower masks more; higher lets more into the fit."),
        EditParam("dilate_px", "Mask dilate (px)", "int", default=16, min=0, max=64, step=2,
                  group="advanced",
                  help="Grow the object mask by this many pixels so faint halos around "
                       "bright stars aren't treated as sky."),
        EditParam("match_channels", "Remove the gradient's colour", "bool", default=True,
                  group="advanced",
                  help="In Luminance mode, also flatten each colour's own gradient — "
                       "light pollution tints one side of the frame differently, and "
                       "without this the sky ends up green on one side and magenta on "
                       "the other. Off = flatten brightness only."),
        EditParam("dark_sky_anchor", "Fit through the real sky only", "bool",
                  default=False, group="advanced",
                  help="Fit the gradient only through the darkest patches of real "
                       "sky, colour by colour, instead of everything the object "
                       "mask misses. For a frame that is mostly nebula, where the "
                       "ordinary fit mistakes faint nebula for sky and turns the "
                       "real sky teal. Off = as before."),
    ],
))

register(OpSpec(
    id="background.level_coverage", label="Coverage leveling", group="background", glossary="coverage-map",
    stage="linear", apply=_level_coverage, proxy_safe=True, additive_field=True,
    help="Equalize sky across mosaic panels with different frame coverage.",
    params=[
        EditParam("object_sigma", "Object σ", "float", default=2.0, min=1.0, max=5.0,
                  step=0.1, group="advanced",
                  help="How aggressively to mask off real signal before measuring each "
                       "panel's sky. Lower masks more; higher lets more into the estimate."),
    ],
))
