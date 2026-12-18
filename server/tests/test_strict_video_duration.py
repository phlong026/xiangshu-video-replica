"""真实编码验证交付时长，防止只修改元数据或只裁视频而留下音轨尾包。"""

from __future__ import annotations

import json
import subprocess
import tempfile
from dataclasses import replace
from fractions import Fraction
from pathlib import Path

import pytest

from app.media_tools import MediaValidationFailed, normalize_generated_video, resolve_media_binary


def _probe(path: Path, *, video_packets: bool = False) -> dict:
    return json.loads(
        subprocess.check_output(
            [
                resolve_media_binary("ffprobe"),
                "-v",
                "error",
                *(
                    [
                        "-select_streams",
                        "v:0",
                        "-show_packets",
                        "-show_entries",
                        "packet=pts,duration",
                    ]
                    if video_packets
                    else ["-show_streams", "-show_format"]
                ),
                "-of",
                "json",
                str(path),
            ]
        )
    )


def _source(path: Path, *, seconds: float, audio: bool = True, fps: int = 24) -> bytes:
    command = [
        resolve_media_binary("ffmpeg"),
        "-v",
        "error",
        "-nostdin",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"testsrc2=size=160x96:rate={fps}",
    ]
    if audio:
        command += ["-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000"]
    command += [
        "-t",
        str(seconds),
        "-c:v",
        "libx264",
        "-threads",
        "2",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        str(path),
    ]
    subprocess.run(command, check=True, timeout=30, capture_output=True)
    return path.read_bytes()


@pytest.mark.parametrize(
    ("audio", "fps"),
    [(True, 24), (False, 24), (True, 25), (True, 30), (True, 48), (True, 50), (True, 60)],
)
def test_oversized_result_delivers_exactly_30_seconds(tmp_path: Path, audio: bool, fps: int):
    original_path = tmp_path / "original.mp4"
    original = _source(original_path, seconds=30.675, audio=audio, fps=fps)
    before = _probe(original_path)
    assert float(before["format"]["duration"]) > 30
    if audio and fps == 24:
        assert float(before["format"]["duration"]) == 30.675
        assert int(before["streams"][0]["nb_frames"]) == 736
    normalized = normalize_generated_video(
        original,
        target_width=160,
        target_height=96,
        target_duration_seconds=30,
    )
    assert normalized.transformed
    assert normalized.duration_seconds == 30
    assert original_path.read_bytes() == original
    delivered = tmp_path / "delivered.mp4"
    delivered.write_bytes(normalized.content)
    measured = _probe(delivered)
    assert float(measured["format"]["duration"]) == 30
    video = next(s for s in measured["streams"] if s["codec_type"] == "video")
    assert int(video["nb_frames"]) == fps * 30
    assert Fraction(video["avg_frame_rate"]) == fps
    time_base = Fraction(video["time_base"])
    assert int(video["duration_ts"]) * time_base == 30
    assert video["width"] == 160 and video["height"] == 96
    assert all(float(s["duration"]) == 30 for s in measured["streams"])
    assert len(measured["streams"]) == (2 if audio else 1)
    # 容器时长不能掩盖末帧包时长丢失；每个真实视频包也必须保持恒定帧率。
    packets = _probe(delivered, video_packets=True)["packets"]
    assert len(packets) == fps * 30
    assert {int(p["duration"]) * time_base for p in packets} == {Fraction(1, fps)}
    assert max((int(p["pts"]) + int(p["duration"])) * time_base for p in packets) == 30
    # 归档重试必须复用完全相同的已校验字节。
    replay = normalize_generated_video(
        normalized.content,
        target_width=160,
        target_height=96,
        target_duration_seconds=30,
    )
    assert not replay.transformed
    assert replay.content == normalized.content


def test_short_result_is_rejected_instead_of_frozen_frame_padding(tmp_path: Path):
    original = _source(tmp_path / "short.mp4", seconds=29)
    with pytest.raises(MediaValidationFailed, match="不足目标时长"):
        normalize_generated_video(
            original,
            target_width=160,
            target_height=96,
            target_duration_seconds=30,
        )


@pytest.mark.parametrize("seconds", [29, 30.675])
def test_missing_source_track_duration_still_requires_exact_decoded_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    seconds: float,
):
    from app import media_tools

    original = _source(tmp_path / "source.mp4", seconds=seconds)
    probe = media_tools._probe_generated_geometry

    def without_source_duration(*args, **kwargs):
        measured = probe(*args, **kwargs)
        return replace(measured, video_duration=None) if args[1].name == "source.mp4" else measured

    monkeypatch.setattr(media_tools, "_probe_generated_geometry", without_source_duration)
    if seconds < 30:
        with pytest.raises(MediaValidationFailed, match="时长"):
            normalize_generated_video(
                original, target_width=160, target_height=96, target_duration_seconds=30
            )
    else:
        normalized = normalize_generated_video(
            original, target_width=160, target_height=96, target_duration_seconds=30
        )
        assert normalized.transformed and normalized.duration_seconds == 30


@pytest.mark.parametrize("seconds", [True, 0, 3, 31, 30.5])
def test_invalid_target_duration_fails_before_media_io(seconds):
    with pytest.raises(MediaValidationFailed, match="整数秒"):
        normalize_generated_video(
            b"invalid",
            target_width=160,
            target_height=96,
            target_duration_seconds=seconds,
        )


@pytest.mark.parametrize(
    ("width", "height", "expected"),
    [
        (1920, 1080, (1920, 1080)),
        (1080, 1920, (1080, 1920)),
        (3840, 2160, (1920, 1080)),
        (2160, 3840, (1080, 1920)),
        (2880, 2160, (1440, 1080)),
        (2160, 2160, (1080, 1080)),
        (1280, 720, (1280, 720)),
    ],
)
def test_compatible_video_size_fits_hd_canvas_without_upscaling(width, height, expected):
    """兼容件的画幅上限：长边 ≤1920、短边 ≤1080，等比缩小、不放大、宽高保持偶数。

    竖屏与横屏同等对待——按外接框（宽 ≤1920 且高 ≤1080）收窄会把竖屏 4K 压成
    608×1080。上限取口播接口既有的 1920×1080 画幅约定（用户 2026-12-04 拍板）。
    """
    from app.media_tools import compatible_video_size

    assert compatible_video_size(width, height) == expected


def test_compatible_video_size_rejects_degenerate_dimensions():
    """探测不到有效尺寸时按媒体校验失败上抛，不得除零崩溃成 500。"""
    from app.media_tools import compatible_video_size

    with pytest.raises(MediaValidationFailed, match="尺寸"):
        compatible_video_size(0, 1080)


def test_normalize_rejects_unknown_preset_before_media_io():
    """编码预设只放开已实测过的两档，防止调用方传入成片级慢预设绕回内存问题。"""
    with pytest.raises(MediaValidationFailed, match="资源限制"):
        normalize_generated_video(b"invalid", target_width=160, target_height=96, preset="veryslow")


def _solid_video(width: int, height: int, *, rotate: int | None = None) -> bytes:
    """纯色测试片（编码快、内存小）；给出 rotate 时写成「横向编码 + 旋转元数据」。"""
    with tempfile.TemporaryDirectory(prefix="hd-cap-") as directory:
        base = Path(directory) / "base.mp4"
        subprocess.run(
            [
                resolve_media_binary("ffmpeg"),
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                f"color=c=red:size={width}x{height}:rate=10:duration=1",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                str(base),
            ],
            check=True,
            capture_output=True,
        )
        if rotate is None:
            return base.read_bytes()
        rotated = Path(directory) / "rotated.mp4"
        subprocess.run(
            [
                resolve_media_binary("ffmpeg"),
                "-v",
                "error",
                "-display_rotation",
                str(rotate),
                "-i",
                str(base),
                "-c",
                "copy",
                str(rotated),
            ],
            check=True,
            capture_output=True,
        )
        return rotated.read_bytes()


def _mean_luma_of_left_edge(content: bytes) -> int:
    """画面最左侧 8 列的平均亮度：竖屏内容被塞进横屏画布时这里会是黑边（≈16）。"""
    with tempfile.TemporaryDirectory(prefix="hd-cap-") as directory:
        path = Path(directory) / "out.mp4"
        path.write_bytes(content)
        raw = subprocess.check_output(
            [
                resolve_media_binary("ffmpeg"),
                "-v",
                "error",
                "-i",
                str(path),
                "-vf",
                "crop=8:ih:0:0,scale=1:1",
                "-frames:v",
                "1",
                "-f",
                "rawvideo",
                "-pix_fmt",
                "gray",
                "-",
            ]
        )
        return raw[0]


@pytest.mark.parametrize(
    ("coded", "rotate", "expected"),
    [((3840, 2160), None, (1920, 1080)), ((3840, 2160), 90, (1080, 1920))],
    ids=["landscape-4k", "phone-portrait-4k"],
)
def test_cap_within_hd_fits_display_orientation_without_letterbox(coded, rotate, expected):
    """cap_within_hd 按显示方向把画幅收在长边 ≤1920、短边 ≤1080。

    手机竖拍视频以「横向编码 + 旋转元数据」存储，收窄必须发生在宽高交换之后；
    由调用方预先算好 1080p 再传入，画面会被塞进横屏画布、两侧留黑边。
    """
    if rotate is not None:
        options = subprocess.check_output([resolve_media_binary("ffmpeg"), "-h", "full"])
        if b"display_rotation" not in options:
            pytest.skip("本机 ffmpeg 不支持 -display_rotation，无法构造竖拍测试片")
    normalized = normalize_generated_video(
        _solid_video(*coded, rotate=rotate),
        target_width=coded[0],
        target_height=coded[1],
        cap_within_hd=True,
        preset="veryfast",
    )

    assert (normalized.width, normalized.height) == expected
    assert normalized.transformed is True
    assert _mean_luma_of_left_edge(normalized.content) > 30


def test_cap_within_hd_leaves_small_videos_untouched():
    """不超过上限的视频不因开关而被重编码，保持既有行为。"""
    content = _solid_video(640, 360)

    normalized = normalize_generated_video(
        content, target_width=640, target_height=360, cap_within_hd=True
    )

    assert normalized.transformed is False
    assert normalized.content == content


def test_preset_reaches_the_encoder(monkeypatch: pytest.MonkeyPatch):
    """快预设必须真正传给编码器，而不只是通过参数校验。"""
    from app import media_tools

    commands: list[list[str]] = []
    real_run = media_tools._run_generated_tool

    def recording_run(command: list[str], deadline: float, **kwargs: object) -> bytes:
        commands.append(command)
        return real_run(command, deadline, **kwargs)

    monkeypatch.setattr(media_tools, "_run_generated_tool", recording_run)

    normalize_generated_video(
        _solid_video(3840, 2160),
        target_width=3840,
        target_height=2160,
        cap_within_hd=True,
        preset="veryfast",
    )

    encode = next(command for command in commands if "libx264" in command)
    assert encode[encode.index("-preset") + 1] == "veryfast"
