"""Assemble Seedance clips on one timeline and preserve the source's first frame."""

from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor
import fcntl
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re
import shutil
from tempfile import TemporaryDirectory
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from uuid import uuid4
import wave

from . import media


FPS = 30
SAMPLE_RATE = 48_000
CHANNELS = 2
SAMPLE_BYTES = 2 * CHANNELS
SAMPLES_PER_FRAME = SAMPLE_RATE // FPS
TTS_ENDPOINT = "https://openspeech.bytedance.com/api/v3/tts/unidirectional/sse"
STOCK_VOICE = "zh_female_vv_uranus_bigtts"
STOCK_VOICE_PATTERN = re.compile(r"zh_(?:female|male)_[a-z0-9_]+_bigtts\Z")
CLONED_VOICE_PATTERN = re.compile(r"S_[A-Za-z0-9_-]+\Z")


def voice_settings(choice: str | None, voice_key: str | None) -> tuple[str, str | None]:
    """Return the audio mode and speaker for the portal's voice choice."""
    selected = choice or "auto"
    if not isinstance(selected, str):
        raise ValueError("配音模式需要是文本")
    if selected in {"auto", "default"}:
        return ("doubao", STOCK_VOICE) if voice_key else ("local", None)
    if selected in {"local", "macos", "macos_say"}:
        return "local", None
    if selected in {"seedance", "seedance_native", "native"}:
        return "seedance_native", None
    if selected in {"doubao", "volc", "expressive", "doubao_vv"}:
        selected = f"volc:{STOCK_VOICE}"
    speaker = selected.removeprefix("volc:").removeprefix("doubao:")
    if not (STOCK_VOICE_PATTERN.fullmatch(speaker)
            or (selected.startswith("volc:") and CLONED_VOICE_PATTERN.fullmatch(speaker))):
        raise ValueError("请选择本地试听、Seedance 原声或豆包音色")
    if not voice_key:
        raise ValueError("豆包配音需要单独的语音 API Key")
    return "doubao", speaker


def _dialogue(shot: dict) -> str:
    value = shot.get("dialogue")
    return value.strip() if isinstance(value, str) else ""


def _doubao_pcm(text: str, direction: str, speaker: str, key: str, *, performance: dict | None = None) -> bytes:
    is_clone = bool(CLONED_VOICE_PATTERN.fullmatch(speaker))
    additions = {"context_texts": [direction]} if direction else {}
    audio_params = {"format": "pcm", "sample_rate": SAMPLE_RATE}
    if is_clone and performance:
        audio_params["loudness_rate"] = performance["loudnessRate"]
        tagged_text = f'<cot text={performance["style"]}>{text}</cot>'
        if len(tagged_text) < 64 and not re.search(r"[<>]", text):
            text = tagged_text
            additions["use_tag_parser"] = True
    payload = {
        "user": {"uid": "local-video-studio"},
        "req_params": {
            "text": text,
            "speaker": speaker,
            **({"model": "seed-tts-2.0-expressive"} if is_clone else {}),
            "audio_params": audio_params,
            "additions": json.dumps(additions, ensure_ascii=False),
        },
    }
    request = Request(
        TTS_ENDPOINT,
        data=json.dumps(payload, ensure_ascii=False).encode(),
        headers={
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
            "X-Api-Key": key,
            "X-Api-Resource-Id": "seed-icl-2.0" if is_clone else "seed-tts-2.0",
            "X-Api-Request-Id": str(uuid4()),
        },
        method="POST",
    )
    chunks = bytearray()
    complete = False
    try:
        with urlopen(request, timeout=40) as response:
            for line in response:
                if not line.startswith(b"data:"):
                    continue
                event = json.loads(line[5:].strip())
                code = event.get("code", 0)
                if code == 45000030:
                    raise ValueError("当前豆包项目尚未授权所选配音模型，请在豆包语音开通管理中检查")
                if code not in {0, 20000000}:
                    raise ValueError(f"豆包语音返回错误码 {code}")
                if event.get("data"):
                    chunks.extend(base64.b64decode(event["data"], validate=True))
                if len(chunks) > 30 * SAMPLE_RATE * 2:
                    raise ValueError("单句配音过长，请压缩口播后重试")
                if code == 20000000:
                    complete = True
                    break
    except HTTPError as error:
        raise ValueError(f"豆包语音 HTTP {error.code}，请检查语音权限及音色") from None
    except (URLError, TimeoutError) as error:
        raise ValueError("豆包语音连接未完成，请核对服务后再试") from error
    if not complete or not chunks:
        raise ValueError("豆包语音未返回完整配音")
    return bytes(chunks)


def _speech_pcm(input_args: tuple, *, tempo: float = 1) -> bytes:
    # Trim the quiet edges while preserving pauses within the read.
    edge = "silenceremove=start_periods=1:start_duration=0.035:start_threshold=-49dB"
    filters = f"{edge},areverse,{edge},areverse"
    if tempo != 1:
        filters += f",atempo={tempo:.6f}"
    return media.ffmpeg(
        *input_args,
        "-vn", "-af", filters, "-ar", str(SAMPLE_RATE), "-ac", str(CHANNELS),
        "-f", "s16le", "-",
    )


def _prepare_line(
    folder: Path, index: int, shot: dict, mode: str, speaker: str | None, key: str | None,
) -> Path | None:
    dialogue = _dialogue(shot)
    if not dialogue:
        return None
    destination = folder / f"line-{index:03}.pcm"
    if destination.is_file() and destination.stat().st_size:
        return destination
    direction_value = shot.get("delivery")
    direction = direction_value.strip() if isinstance(direction_value, str) else ""
    with TemporaryDirectory(prefix="voice-line-", dir=folder) as temporary:
        temporary_path = Path(temporary)
        if mode == "doubao":
            if not speaker or not key:
                raise ValueError("豆包语音缺少音色或 API Key")
            source = temporary_path / "voice-provider.pcm"
            source.write_bytes(_doubao_pcm(dialogue, direction, speaker, key,
                                           performance=shot.get("voicePerformance")))
            args = ("-f", "s16le", "-ar", str(SAMPLE_RATE), "-ac", "1", "-i", source)
        else:
            source = temporary_path / "voice-local.aiff"
            voice = os.getenv("LAB_CREATIVE_MACOS_VOICE", "Tingting")
            media.run("/usr/bin/say", "-v", voice, "-r", "175", "-o", source, "--", dialogue)
            args = ("-i", source)
        pcm = _speech_pcm(args)
        if not pcm or not any(pcm):
            raise ValueError(f"镜头 {index + 1} 没有得到可用配音")
        ready = temporary_path / "voice-ready.pcm"
        ready.write_bytes(pcm)
        ready.replace(destination)
    return destination


def voice_cache_folder(folder, shots, mode, speaker):
    cache_key = sha256(json.dumps(
        [mode, speaker, os.getenv("LAB_CREATIVE_MACOS_VOICE"), [
            [_dialogue(shot), shot.get("delivery"), *([shot["voicePerformance"]] if shot.get("voicePerformance") else [])]
            for shot in shots
        ]],
        ensure_ascii=False, separators=(",", ":"), sort_keys=True,
    ).encode()).hexdigest()
    return folder / "voice-cache" / cache_key


def prepare_voice(
    folder: Path, shots: list[dict], voice_choice: str | None = None, *, voice_key: str | None = None,
) -> dict:
    """Prepare dialogue clips independently from video generation and reuse completed clips."""
    mode, speaker = voice_settings(voice_choice, voice_key)
    if mode == "seedance_native":
        return {"mode": mode, "lines": [None] * len(shots)}
    cache_folder = voice_cache_folder(folder, shots, mode, speaker)
    cache_folder.mkdir(parents=True, exist_ok=True)
    with (cache_folder / ".lock").open("a") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        with ThreadPoolExecutor(max_workers=3 if mode == "local" else 2) as pool:
            work = [
                pool.submit(_prepare_line, cache_folder, index, shot, mode, speaker, voice_key)
                for index, shot in enumerate(shots)
            ]
            lines = [item.result() for item in work]
    return {"mode": mode, "lines": lines}


def _frame_count(shot: dict, *, max_seconds: int = 5) -> int:
    value = shot.get("durationSeconds", shot.get("expectedDurationSeconds"))
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("分镜需要指定有效时长")
    seconds = float(value)
    if not math.isfinite(seconds) or not 0 < seconds <= max_seconds:
        raise ValueError(f"分镜时长须大于 0 且不超过 {max_seconds} 秒")
    return max(1, round(seconds * FPS))


def _first_pixels(path: Path) -> bytes:
    return media.ffmpeg("-i", path, "-map", "0:v:0", "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-")


def _encode_segment(
    clip: Path, first_frame: Path | None, width: int, height: int, length: int, index: int, folder: Path,
) -> Path:
    destination = folder / f"shot-{index:03}.mp4"
    encoding = (
        "-an", "-c:v", "libx264rgb", "-crf", "0", "-pix_fmt", "rgb24",
        "-preset", "veryfast", "-threads", "3", "-r", str(FPS),
        "-video_track_timescale", "90000", "-frames:v", str(length), destination,
    )
    normalize = (
        f"fps={FPS},scale={width}:{height}:force_original_aspect_ratio=increase,"
        f"crop={width}:{height},setsar=1,format=rgb24,"
        f"tpad=stop_mode=clone:stop_duration=0.10,trim=end_frame={length},setpts=N/({FPS}*TB)"
    )
    if index or first_frame is None:
        media.ffmpeg("-i", clip, "-map", "0:v:0", "-vf", normalize, *encoding)
    elif length == 1:
        media.ffmpeg("-framerate", str(FPS), "-i", first_frame, "-vf", "setsar=1,format=rgb24", *encoding)
    else:
        replace_opening = (
            "[0:v:0]setsar=1,format=rgb24,trim=end_frame=1,setpts=PTS-STARTPTS[original];"
            f"[1:v:0]{normalize},trim=start_frame=1,setpts=PTS-STARTPTS[animation];"
            f"[original][animation]concat=n=2:v=1:a=0,setpts=N/({FPS}*TB),format=rgb24[out]"
        )
        media.ffmpeg("-framerate", str(FPS), "-i", first_frame, "-i", clip,
                     "-filter_complex_threads", "1", "-filter_complex", replace_opening,
                     "-map", "[out]", *encoding)
    _, video, _ = media.inspect_video(destination)
    if int(video.get("nb_frames", 0)) != length:
        raise ValueError(f"镜头 {index + 1} 的生成视频过短，无法覆盖计划时段")
    return destination


def _native_audio(clip: Path, seconds: float) -> bytes:
    metadata = media.probe(clip)
    if not any(stream.get("codec_type") == "audio" for stream in metadata["streams"]):
        return b""
    return media.ffmpeg("-i", clip, "-map", "0:a:0", "-t", f"{seconds:.6f}",
                        "-ar", str(SAMPLE_RATE), "-ac", str(CHANNELS), "-f", "s16le", "-")


def _paced_line(raw_path: Path, limit: int, index: int) -> bytes:
    value = raw_path.read_bytes()
    sample_count = len(value) // SAMPLE_BYTES
    if sample_count <= limit:
        return value
    speed = sample_count / max(1, limit) * 1.025
    if speed > 1.18:
        raise ValueError(f"镜头 {index + 1} 的配音长于画面，请缩短口播或延长分镜")
    paced = media.ffmpeg("-f", "s16le", "-ar", str(SAMPLE_RATE), "-ac", str(CHANNELS), "-i", raw_path,
                         "-af", f"atempo={speed:.6f}", "-f", "s16le", "-")
    if len(paced) > limit * SAMPLE_BYTES:
        raise ValueError(f"镜头 {index + 1} 的配音长于画面，请缩短口播或延长分镜")
    return paced


def _timeline_audio(
    shots: list[dict], clips: list[Path], frames: list[int], voice: dict, directory: Path, *,
    preserve_speed: bool = False,
) -> tuple[Path, Path, list[dict], int]:
    output = directory / "creative-voice.wav"
    subtitles = directory / "creative-captions.srt"
    timings, captions = [], []
    clock = 0
    with wave.open(str(output), "wb") as wav:
        wav.setparams((CHANNELS, SAMPLE_BYTES // CHANNELS, SAMPLE_RATE, 0, "NONE", "not compressed"))
        for index, (shot, clip, frame_length, speech_path) in enumerate(
            zip(shots, clips, frames, voice["lines"], strict=True)
        ):
            length = frame_length * SAMPLES_PER_FRAME
            end = clock + length
            lead = min(SAMPLE_RATE // 10, length // 8)
            tail = min(SAMPLE_RATE // 10, length // 8)
            text = _dialogue(shot)
            if voice["mode"] == "seedance_native":
                sound = _native_audio(clip, length / SAMPLE_RATE)
                if text and not sound:
                    raise ValueError(f"镜头 {index + 1} 没有 Seedance 原声，请改用独立配音")
                track = sound[:length * SAMPLE_BYTES].ljust(length * SAMPLE_BYTES, b"\0")
                caption_start, caption_end = clock + lead, end
            elif speech_path:
                if preserve_speed:
                    sound = speech_path.read_bytes()
                    spoken = len(sound) // SAMPLE_BYTES
                    if spoken > length:
                        raise ValueError(f"第 {index+1} 镜口播超过模型可生成时长")
                    lead = min(lead, (length - spoken) // 2)
                else:
                    sound = _paced_line(speech_path, length - lead - tail, index)
                caption_start = clock + lead
                caption_end = caption_start + len(sound) // SAMPLE_BYTES
                track = (bytes(lead * SAMPLE_BYTES) + sound).ljust(length * SAMPLE_BYTES, b"\0")
            else:
                track = bytes(length * SAMPLE_BYTES)
                caption_start, caption_end = clock, end
            wav.writeframes(track)
            if text:
                captions.append(
                    f"{len(captions) + 1}\n"
                    f"{media.srt_time(caption_start)} --> {media.srt_time(caption_end)}\n"
                    f"{' '.join(text.splitlines())}\n"
                )
            timings.append({
                "id": shot.get("id", shot.get("shotId", str(index + 1))),
                "startSeconds": clock / SAMPLE_RATE,
                "endSeconds": end / SAMPLE_RATE,
                "speechStartSeconds": caption_start / SAMPLE_RATE,
                "speechEndSeconds": caption_end / SAMPLE_RATE,
            })
            clock = end
    subtitles.write_text("\n".join(captions), encoding="utf-8")
    return output, subtitles, timings, clock


def build_audio_plan(folder: Path, shots: list[dict], voice: dict, *, max_seconds: int) -> dict:
    frames = []
    for index, (shot, line) in enumerate(zip(shots, voice["lines"], strict=True), 1):
        speech_samples = line.stat().st_size // SAMPLE_BYTES if line else 0
        required_frames = math.ceil((speech_samples + SAMPLE_RATE // 5) / SAMPLES_PER_FRAME) if line else 0
        if speech_samples > max_seconds * SAMPLE_RATE:
            raise ValueError(f"第 {index} 镜口播超过模型单镜 {max_seconds} 秒上限")
        planned_frames = max(_frame_count(shot, max_seconds=max_seconds), required_frames)
        frames.append(min(planned_frames, max_seconds * FPS))
    audio, captions, timings, clock = _timeline_audio(shots, [None] * len(shots), frames, voice, folder,
                                                       preserve_speed=True)
    with wave.open(str(audio), "rb") as master:
        for timing, frame_count, line in zip(timings, frames, voice["lines"], strict=True):
            samples = frame_count * SAMPLES_PER_FRAME
            data = master.readframes(samples)
            if line is None:
                continue
            name = f"{timing['id']}.wav"
            with wave.open(str(folder / name), "wb") as reference:
                reference.setparams((CHANNELS, SAMPLE_BYTES // CHANNELS, SAMPLE_RATE, 0, "NONE", "not compressed"))
                reference.writeframes(data.ljust(2 * SAMPLE_RATE * SAMPLE_BYTES, b"\0"))
            timing.update(referenceAudio=name, sha256=media.file_hash(folder / name))
    return {"audio":audio.name, "captions":captions.name, "sha256":media.file_hash(audio),
            "captionsSha256":media.file_hash(captions), "durationSeconds":clock / SAMPLE_RATE, "timings":timings}


def assemble(
    folder: Path, first_frame: Path | None, clips: list[Path], shots: list[dict],
    voice_choice: str | None = None, *, voice_key: str | None = None, frozen_audio: tuple | None = None,
    max_seconds: int = 5, frame_size: tuple[int, int] | None = None,
) -> dict:
    """Assemble in shot order, honoring an opening frame only for legacy drafts."""
    if not shots or len(clips) != len(shots):
        raise ValueError("须等所有分镜生成完成后再拼接")
    folder = Path(folder).resolve()
    opening = Path(first_frame).resolve() if first_frame and frozen_audio is None else None
    clips = [Path(clip).resolve() for clip in clips]
    frames = [_frame_count(shot, max_seconds=max_seconds) for shot in shots]
    if opening or frame_size is None:
        visual = media.probe(opening or clips[0])["streams"][0]
        frame_size = visual["width"], visual["height"]
    width, height = frame_size
    source_pixels = _first_pixels(opening) if opening else None
    if source_pixels is not None and len(source_pixels) != width * height * 3:
        raise ValueError("原片首帧图无法按原始画布大小解码")
    voice = prepare_voice(folder, shots, voice_choice, voice_key=voice_key) if frozen_audio is None else {"mode":"doubao"}
    with TemporaryDirectory(prefix="creative-edit-", dir=folder) as temporary:
        staging = Path(temporary)
        with ThreadPoolExecutor(max_workers=2) as pool:
            pending = [
                pool.submit(_encode_segment, clip, opening, width, height, frames[index], index, staging)
                for index, clip in enumerate(clips)
            ]
            if frozen_audio is None:
                audio, captions, timings, clock = _timeline_audio(shots, clips, frames, voice, staging)
            else:
                recorded_audio, recorded_captions, timings = frozen_audio
                clock = sum(frames) * SAMPLES_PER_FRAME
                with wave.open(str(recorded_audio), "rb") as wav:
                    if wav.getframerate() != SAMPLE_RATE or wav.getnframes() != clock:
                        raise ValueError("冻结口播的长度与分镜时间轴不一致")
                audio = Path(shutil.copyfile(recorded_audio, staging / "creative-voice.wav"))
                captions = Path(shutil.copyfile(recorded_captions, staging / "creative-captions.srt"))
            segments = [item.result() for item in pending]
        manifest = staging / "ordered-clips.txt"
        manifest.write_text(
            "".join(
                f"file '{segment.name}'\nduration {frame_length / FPS:.9f}\n"
                for segment, frame_length in zip(segments, frames, strict=True)
            ),
            encoding="utf-8",
        )
        master = staging / "creative-master.mp4"
        preview = staging / "creative-preview.mp4"
        media.ffmpeg(
            "-f", "concat", "-safe", "1", "-i", manifest, "-i", audio,
            "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
            "-video_track_timescale", "90000", "-movflags", "+faststart", master,
        )
        if source_pixels is not None and _first_pixels(master) != source_pixels:
            raise ValueError("导出首帧未能保留原片像素，已停止交付")
        preview_size = min(1, 1280 / max(width, height))
        preview_width = max(2, int(width * preview_size) // 2 * 2)
        preview_height = max(2, int(height * preview_size) // 2 * 2)
        preview_scale = f"scale={preview_width}:{preview_height}"
        style = "FontName=PingFang SC,FontSize=16,Outline=2,Shadow=0,MarginV=29,Alignment=2"
        preview_filters = preview_scale
        if captions.stat().st_size:
            preview_filters += f",subtitles=creative-captions.srt:force_style='{style}'"
        media.ffmpeg(
            "-i", master, "-vf", preview_filters, "-map", "0:v:0", "-map", "0:a:0",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", "19", "-preset", "veryfast",
            "-c:a", "copy", "-movflags", "+faststart", preview.name, cwd=staging,
        )
        for output in (master, preview, captions, audio):
            output.replace(folder / output.name)
    return {
        "preview": preview.name, "mp4": master.name, "captions": captions.name, "audio": audio.name,
        "durationSeconds": clock / SAMPLE_RATE, "firstFramePixelMatch": source_pixels is not None,
        **({"firstFramePixelSha256":sha256(source_pixels).hexdigest()} if source_pixels is not None else {}),
        "shotTimings": timings,
        "voiceMode": voice["mode"],
    }
