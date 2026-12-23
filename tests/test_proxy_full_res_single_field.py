"""The editor preview of an S30 single field is its full resolution (roadmap M3
item 4; audit 2026-11-26, editor §2 item 5 / defect 8).

Until v0.516.0 the proxy's long side was capped at 1500 px, so every 1920-px S30
frame was strided by 2 and previewed at 960×540, point-sampled — a 1 px sharpen
became 0.5 px and the preview was grainier than the export. Now a canvas up to
one S30 frame is previewed whole, while anything bigger (every mosaic) keeps
exactly the stride it always had and no proxy holds more pixels than the old
rule's largest (1500×1500).
"""
from __future__ import annotations

import json
import math

import numpy as np
import pytest
from astropy.io import fits

from seestack.edit import proxy as P


def _old_step(h: int, w: int) -> int:
    longest = max(h, w)
    return int(math.ceil(longest / 1500)) if longest > 1500 else 1


@pytest.mark.parametrize("shape", [(1080, 1920), (1920, 1080), (1080, 1080), (720, 1280)])
def test_an_s30_single_field_is_previewed_whole(shape):
    assert P.proxy_step(*shape) == 1
    assert _old_step(*shape) in (1, 2)


def test_the_s30_frame_was_halved_before():
    assert _old_step(1080, 1920) == 2          # the defect: 960×540


@pytest.mark.parametrize("h,w", [(h, w) for h in (100, 1079, 1080, 1500, 1501, 1921, 2470, 4000, 9000)
                                 for w in (100, 1500, 1920, 1921, 3494, 12000)])
def test_every_proxy_is_bounded_and_mosaics_keep_their_stride(h, w):
    step = P.proxy_step(h, w)
    ph, pw = -(-h // step), -(-w // step)
    assert ph * pw <= P.PROXY_MAX_AREA          # never more pixels than ever before
    assert max(ph, pw) <= P.PROXY_MAX_PX
    if step > 1:
        # A canvas not previewed whole is strided exactly as it always was.
        assert step == _old_step(h, w)
    else:
        assert max(h, w) <= P.PROXY_MAX_PX and h * w <= P.PROXY_MAX_AREA


def test_the_owner_mosaic_keeps_its_stride():
    assert P.proxy_step(2470, 3494) == 3


def test_build_proxy_keeps_an_s30_frame_whole(tmp_path):
    fp = tmp_path / "stack.fits"
    fits.writeto(fp, np.zeros((3, 1080, 1920), np.float32))
    rgb, scale = P.build_proxy(fp)
    assert scale == 1.0 and rgb.shape == (1080, 1920, 3)


def test_a_proxy_cached_under_the_old_rule_is_rebuilt(tmp_path):
    """Bumping ``PROXY_VERSION`` is what makes an installed library's cached
    960×540 proxies give way to full-resolution ones on first open."""
    fp = tmp_path / "stack.fits"
    cube = np.random.default_rng(0).random((3, 1080, 1920)).astype("float32")
    fits.writeto(fp, cube)
    npy, meta = P._proxy_paths(tmp_path, 7)
    npy.parent.mkdir(parents=True)
    np.save(npy, cube.transpose(1, 2, 0)[::2, ::2])
    meta.write_text(json.dumps({"version": 1, "src_mtime": fp.stat().st_mtime,
                                "proxy_scale": 2.0, "shape": [540, 960, 3]}))
    rgb, scale = P.get_proxy(tmp_path, 7, fp)
    assert scale == 1.0 and rgb.shape == (1080, 1920, 3)
    assert json.loads(meta.read_text())["version"] == P.PROXY_VERSION
