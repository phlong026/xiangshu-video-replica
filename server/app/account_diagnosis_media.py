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


@dataclass(frozen=True)
class Frame:
    slot: Literal["opening", "middle", "closing"]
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
        audio = next((row for row in streams if row["codec_type"] == "audio"), None)
        audio_range = None
        if audio is not None:
            audio_origin = _ms(audio.get("start_time"))
            start = max(0, (origin if audio_origin is None else audio_origin) - origin)
            end = min(duration, start + (_ms(audio.get("duration")) or duration - start))
            if end > start:
                audio_range = (start, end)
        subtitles = next((row["index"] for row in streams if row["codec_type"] == "subtitle"), None)
        return VideoTracks(
            int(video["index"]), min(duration, video_start + video_duration), audio_range, subtitles
        )
    except (KeyError, ValueError, TypeError, StopIteration) as exc:
        raise MediaValidationFailed("视频轨道、时长或尺寸无法验证。") from exc


def read_frames(path: Path, tracks: VideoTracks) -> tuple[Frame, ...]:
    # 三段取样只认 showinfo 输出的实际 PTS。寻址位置不能用作证据时间。
    middle = tracks.duration_ms * 0.45 / 1000
    closing = tracks.duration_ms * 0.8 / 1000
    select = "eq(n,0)"
    if tracks.duration_ms >= 1000:
        select += f"+gte(t,{middle})*lt(prev_selected_t,{middle})"
        select += f"+gte(t,{closing})*lt(prev_selected_t,{closing})"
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
            "3",
            "-fps_mode",
            "passthrough",
            "-pix_fmt",
            "rgb24",
            "-start_number",
            "0",
            str(path.parent / "frame-%d.png"),
        ],
    )
    frames: list[Frame] = []
    for index, number in re.findall(
        rb"\bn:\s*(\d+)\s+pts:\s*-?\d+\s+pts_time:\s*([\d.eE+-]+)", trace
    ):
        timestamp = _ms(number.decode("ascii"))
        if timestamp is None or not 0 <= timestamp < tracks.duration_ms:
            continue
        slot: Literal["opening", "middle", "closing"] = "opening"
        if tracks.duration_ms >= 1000:
            if timestamp >= round(closing * 1000):
                slot = "closing"
            elif timestamp >= round(middle * 1000):
                slot = "middle"
            elif timestamp >= tracks.duration_ms / 3:
                continue
        image = path.parent / f"frame-{int(index)}.png"
        if image.is_file() and all(row.slot != slot and row.time_ms != timestamp for row in frames):
            content = image.read_bytes()
            if all(row.image != content for row in frames):
                frames.append(Frame(slot, timestamp, content))
    return tuple(frames)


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
            "24",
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
