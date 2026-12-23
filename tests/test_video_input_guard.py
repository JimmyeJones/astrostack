"""ffmpeg and ffprobe follow nothing a capture file points at.

A capture is whatever landed in a ``*_video/`` folder. Without an input guard,
a playlist-style file with a video extension — an ``ffconcat`` list or an HLS
list named ``clip.mp4`` — makes ffmpeg open the paths or URLs inside it: other
local files, or the network, and the app must stay offline (full audit
2026-11-26, backend.md finding 14). Every run on a user's file now carries
:data:`seestack.video.ffmpeg.INPUT_GUARD`.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from seestack.video import ffmpeg_available, iter_frames, probe_video
from seestack.video.ffmpeg import INPUT_GUARD
from tests.videosynth import lunar_video

pytestmark = pytest.mark.skipif(
    not ffmpeg_available(),
    reason="ffmpeg/ffprobe not installed (bundled in the Docker image; see AGENTS.md §7)",
)


def _concat_list(path, entry: str):
    path.write_text(f"ffconcat version 1.0\nfile '{entry}'\n")
    return path


def test_a_concat_list_named_mp4_does_not_open_the_file_it_names(tmp_path):
    lunar_video(tmp_path / "elsewhere.mp4", n_frames=3, w=64, h=48)
    evil = _concat_list(tmp_path / "clip.mp4", "elsewhere.mp4")
    with pytest.raises(ValueError):
        probe_video(evil)
    # The decoder too, given the size up front so the probe is skipped.
    frames = list(iter_frames(evil, width=64, height=48, pix_fmt="yuv420p"))
    assert frames == []


def test_a_list_pointing_at_the_network_is_refused(tmp_path):
    evil = _concat_list(tmp_path / "clip.mov", "http://127.0.0.1:9/x.mp4")
    with pytest.raises(ValueError):
        probe_video(evil)
    hls = tmp_path / "clip.mkv"
    hls.write_text("#EXTM3U\n#EXT-X-TARGETDURATION:1\n#EXTINF:1,\n"
                   "http://127.0.0.1:9/x.ts\n#EXT-X-ENDLIST\n")
    with pytest.raises(ValueError):
        probe_video(hls)


@pytest.mark.parametrize("suffix", [".mp4", ".mov", ".m4v", ".mkv", ".avi"])
def test_every_real_container_the_app_accepts_still_reads(tmp_path, suffix):
    from seestack.video.discover import VIDEO_EXTENSIONS

    assert suffix in VIDEO_EXTENSIONS
    clip = lunar_video(tmp_path / f"real{suffix}", n_frames=3, w=64, h=48)
    info = probe_video(clip)
    assert (info.width, info.height) == (64, 48)
    frames = [f for f in iter_frames(clip) if f is not None]
    assert len(frames) == 3 and frames[0].shape == (48, 64, 3)


def test_the_guard_is_on_both_command_lines(monkeypatch, tmp_path):
    import subprocess

    from seestack.video import ffmpeg as ff

    clip = lunar_video(tmp_path / "real.mp4", n_frames=2, w=64, h=48)
    seen: list[list[str]] = []
    real_run, real_popen = subprocess.run, subprocess.Popen

    def run(cmd, *a, **k):
        seen.append(list(cmd))
        return real_run(cmd, *a, **k)

    def popen(cmd, *a, **k):
        seen.append(list(cmd))
        return real_popen(cmd, *a, **k)

    monkeypatch.setattr(ff.subprocess, "run", run)
    monkeypatch.setattr(ff.subprocess, "Popen", popen)
    list(iter_frames(clip))
    tools = {Path(c[0]).name for c in seen}
    assert tools == {"ffprobe", "ffmpeg"}, seen
    for cmd in seen:
        i = cmd.index(str(clip))
        joined = " ".join(cmd[:i])
        assert " ".join(INPUT_GUARD) in joined, cmd
