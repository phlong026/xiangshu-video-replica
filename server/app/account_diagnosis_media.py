"""诊断媒体解码。时间戳来自实际解码帧和原作品中的轨道。"""

from __future__ import annotations

import json
import math
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from app.media_tools import MediaToolFailed, MediaValidationFailed, resolve_media_binary

MAX_VIDEO_MS = 180_000
TOOL_TIMEOUT = 25
MAX_SCENE_CUTS = 24
MAX_EXTRA_KEYFRAMES = 4
# 强制使用单文件容器，并禁止 MOV 容器引用其他文件。
MOV_INPUT = (
    "-protocol_whitelist",
    "file,pipe",
    "-f",
    "mov",
    "-enable_drefs",
    "0",
    "-use_absolute_path",
    "0",
)


def video_input(path: Path) -> tuple[str, ...]:
    # 禁止探测器自动选择可读外部资源的播放列表或脚本容器。
    with path.open("rb") as source:
        magic = source.read(4)
    if magic == b"\x1aE\xdf\xa3":
        return ("-protocol_whitelist", "file,pipe", "-f", "matroska")
    return MOV_INPUT


@dataclass(frozen=True)
class VideoTracks:
    stream_index: int
    duration_ms: int
    audio_range_ms: tuple[int, int] | None
    subtitle_index: int | None
    audio_stream_index: int | None = None


@dataclass(frozen=True)
class Frame:
    slot: Literal["opening", "middle", "closing", "keyframe"]
    time_ms: int
    image: bytes


def _tool(tool: str, args: list[str], *, timeout: float = TOOL_TIMEOUT) -> tuple[bytes, bytes]:
    try:
        result = subprocess.run(
            [resolve_media_binary(tool), *args], capture_output=True, timeout=timeout, check=True
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise MediaToolFailed("媒体工具无法完成当前处理。") from exc
    return result.stdout, result.stderr


def _ms(value: object) -> int | None:
    try:
        seconds = float(str(value))
        return round(seconds * 1000) if math.isfinite(seconds) else None
    except (ValueError, OverflowError):
        return None


def probe_video(path: Path) -> VideoTracks:
    raw, _ = _tool(
        "ffprobe",
        [
            "-v",
            "error",
            *video_input(path),
            "-show_entries",
            "format=start_time,duration:stream=index,codec_type,start_time,duration,width,height:"
            "stream_disposition=attached_pic",
            "-of",
            "json",
            str(path),
        ],
    )
    try:
        facts = json.loads(raw)
        streams = facts["streams"]
        origin = _ms(facts["format"].get("start_time")) or 0
        duration = _ms(facts["format"].get("duration")) or 0
        video = next(
            row
            for row in streams
            if row["codec_type"] == "video" and not row.get("disposition", {}).get("attached_pic")
        )
        video_origin = _ms(video.get("start_time"))
        video_start = max(0, (origin if video_origin is None else video_origin) - origin)
        video_duration = _ms(video.get("duration")) or duration - video_start
        max_pixels = 4096 * 4096
        if not (
            0 < duration <= MAX_VIDEO_MS
            and 0 < video_duration
            and 0 < video["width"] * video["height"] <= max_pixels
        ):
            raise ValueError
        audio_range = None
        audio_index = None
        # 诊断沿用探测的首条有效音轨，禁止转码器另选默认或声道更多的流。
        for audio in (row for row in streams if row["codec_type"] == "audio"):
            audio_origin = _ms(audio.get("start_time"))
            start = max(0, (origin if audio_origin is None else audio_origin) - origin)
            end = min(duration, start + (_ms(audio.get("duration")) or duration - start))
            if end > start:
                audio_range = (start, end)
                audio_index = int(audio["index"])
                break
        subtitles = next((row["index"] for row in streams if row["codec_type"] == "subtitle"), None)
        return VideoTracks(
            int(video["index"]),
            min(duration, video_start + video_duration),
            audio_range,
            subtitles,
            audio_index,
        )
    except (KeyError, ValueError, TypeError, StopIteration) as exc:
        raise MediaValidationFailed("视频轨道、时长或尺寸无法验证。") from exc


def _sample_frames(
    path: Path,
    tracks: VideoTracks,
    *,
    select: str,
    limit: int,
    prefix: str,
    exact_times_ms: frozenset[int] | None = None,
) -> tuple[tuple[int, bytes], ...]:
    _, trace = _tool(
        "ffmpeg",
        [
            "-nostdin",
            "-v",
            "info",
            "-xerror",
            "-copyts",
            "-start_at_zero",
            *video_input(path),
            "-threads",
            "2",
            "-max_pixels",
            str(4096 * 4096),
            "-i",
            str(path),
            "-map",
            f"0:{tracks.stream_index}",
            "-an",
            "-sn",
            "-filter_threads",
            "1",
            "-vf",
            f"select='{select}',scale='min(768,iw)':'min(768,ih)'"
            ":force_original_aspect_ratio=decrease,setsar=1,showinfo",
            "-frames:v",
            str(limit),
            "-fps_mode",
            "passthrough",
            "-pix_fmt",
            "rgb24",
            "-start_number",
            "0",
            str(path.parent / f"{prefix}-%d.png"),
        ],
    )
    captured = []
    time_bases: list[tuple[bytes, bytes]] = []
    if exact_times_ms is not None:
        # 只消费解码过滤器的输出。重建过滤链后帧序号和时基可能改写，无法稳定对照 PNG。
        trace = b"\n".join(
            re.findall(rb"(?m)^\[Parsed_showinfo_\d+ @ [^\]\r\n]+\] ([^\r\n]*)", trace)
        )
        time_bases = re.findall(rb"^config in time_base: ([1-9]\d*)/([1-9]\d*)", trace, re.M)
        if len(time_bases) != 1:
            return ()
    for index, pts, number in re.findall(
        rb"\bn:\s*(\d+)\s+pts:\s*(-?\d+)\s+pts_time:\s*([\d.eE+-]+)", trace
    ):
        if exact_times_ms is None:
            timestamp = _ms(number.decode("ascii"))
        else:
            # select 只定位候选。原生整数 PTS 与实际时基须精确等于收据毫秒。
            numerator, denominator = time_bases[0]
            timestamp, remainder = divmod(int(pts) * int(numerator) * 1000, int(denominator))
            if remainder or timestamp not in exact_times_ms:
                continue
        if timestamp is None or not 0 <= timestamp < tracks.duration_ms:
            continue
        image = path.parent / f"{prefix}-{int(index)}.png"
        if image.is_file():
            captured.append((timestamp, image.read_bytes()))
    return tuple(captured)


def read_exact_frames(
    path: Path, tracks: VideoTracks, times_ms: frozenset[int]
) -> tuple[Frame, ...]:
    times_ms = frozenset(time for time in times_ms if 0 <= time < tracks.duration_ms)
    if not times_ms:
        return ()
    select = "+".join(f"eq(pts,round({time}/(1000*TB)))" for time in sorted(times_ms))
    return tuple(
        Frame("keyframe", time, image)
        for time, image in _sample_frames(
            path,
            tracks,
            select=select,
            limit=len(times_ms),
            prefix="format-frame",
            exact_times_ms=times_ms,
        )
    )


def read_frames(path: Path, tracks: VideoTracks) -> tuple[Frame, ...]:
    # 三段取样只认 showinfo 输出的实际 PTS。寻址位置不能用作证据时间。
    middle = tracks.duration_ms * 0.45 / 1000
    closing = tracks.duration_ms * 0.8 / 1000
    select = "eq(n,0)"
    if tracks.duration_ms >= 1000:
        select += f"+gte(t,{middle})*lt(prev_selected_t,{middle})"
        select += f"+gte(t,{closing})*lt(prev_selected_t,{closing})"
    frames: list[Frame] = []
    for timestamp, content in _sample_frames(path, tracks, select=select, limit=3, prefix="frame"):
        slot: Literal["opening", "middle", "closing"] = "opening"
        if tracks.duration_ms >= 1000:
            if timestamp >= round(closing * 1000):
                slot = "closing"
            elif timestamp >= round(middle * 1000):
                slot = "middle"
            elif timestamp >= tracks.duration_ms / 3:
                continue
        if all(row.slot != slot and row.image != content for row in frames):
            frames.append(Frame(slot, timestamp, content))
    return tuple(frames)


def read_keyframes(
    path: Path, tracks: VideoTracks, scene_cuts: tuple[int, ...], anchors: tuple[Frame, ...]
) -> tuple[tuple[Frame, ...], bool]:
    if not scene_cuts:
        return (), False
    boundaries = (0, *sorted(scene_cuts), tracks.duration_ms)
    uncovered = [
        (start, end)
        for start, end in zip(boundaries, boundaries[1:])
        if not any(start <= frame.time_ms < end for frame in anchors)
    ]
    # 短暂出现的板书容易被固定三段取样漏掉，优先补最短的未覆盖镜头。
    selected = sorted(uncovered, key=lambda interval: (interval[1] - interval[0], interval[0]))
    selected = selected[:MAX_EXTRA_KEYFRAMES]
    if not selected:
        return (), bool(uncovered)
    select_parts = []
    for start, end in selected:
        left, right = (start - 0.5) / 1000, (end - 0.5) / 1000
        select_parts.append(
            f"gte(t,{left})*lt(t,{right})*(isnan(prev_selected_t)+lt(prev_selected_t,{left}))"
        )
    frames = tuple(
        Frame("keyframe", timestamp, image)
        for timestamp, image in _sample_frames(
            path,
            tracks,
            select="+".join(select_parts),
            limit=len(selected),
            prefix="keyframe",
        )
    )
    missing = any(
        not any(start <= frame.time_ms < end for frame in frames) for start, end in uncovered
    )
    return frames, missing


def read_scene_times(path: Path, tracks: VideoTracks) -> tuple[int, ...]:
    _, trace = _tool(
        "ffmpeg",
        [
            "-nostdin",
            "-v",
            "info",
            "-xerror",
            "-copyts",
            "-start_at_zero",
            *video_input(path),
            "-threads",
            "2",
            "-max_pixels",
            str(4096 * 4096),
            "-i",
            str(path),
            "-map",
            f"0:{tracks.stream_index}",
            "-an",
            "-sn",
            "-filter_threads",
            "1",
            "-vf",
            "scale=160:-2,select='gt(scene,0.35)',showinfo",
            "-frames:v",
            str(MAX_SCENE_CUTS),
            "-f",
            "null",
            "-",
        ],
    )
    times = (_ms(raw.decode("ascii")) for raw in re.findall(rb"pts_time:([\d.eE+-]+)", trace))
    return tuple(dict.fromkeys(t for t in times if t is not None and 0 < t < tracks.duration_ms))


def _vtt_ms(value: str) -> int:
    parts = value.split(":")
    return sum(
        int(number) * weight for number, weight in zip(parts[:-1][::-1], (60_000, 3_600_000))
    ) + round(float(parts[-1]) * 1000)


def read_subtitles(path: Path, tracks: VideoTracks) -> tuple[tuple[int, int, str], ...]:
    if tracks.subtitle_index is None:
        return ()
    raw, _ = _tool(
        "ffmpeg",
        [
            "-nostdin",
            "-v",
            "error",
            "-copyts",
            "-start_at_zero",
            *video_input(path),
            "-i",
            str(path),
            "-map",
            f"0:{tracks.subtitle_index}",
            "-f",
            "webvtt",
            "-fs",
            "65536",
            "pipe:1",
        ],
    )
    cues = []
    for block in raw.decode("utf-8", errors="replace").split("\n\n"):
        matched = re.search(r"(?m)^([\d:.]+) --> ([\d:.]+)[^\n]*\n([\s\S]+)", block)
        if matched:
            start, end = (_vtt_ms(value) for value in matched.groups()[:2])
            text = re.sub(r"<[^>]+>", "", matched[3]).strip()[:500]
            if 0 <= start < end <= tracks.duration_ms and text:
                cues.append((start, end, text))
    return tuple(dict.fromkeys(cues))[:80]
