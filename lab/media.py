"""Host media operations. All commands use argument arrays."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import wave

FPS = 30
RATE = 48000
WIDTH, HEIGHT = 720, 1280


def file_hash(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def run(*args, cwd=None):
    return subprocess.run(args, cwd=cwd, check=True, capture_output=True, timeout=180).stdout


def ffmpeg(*args, cwd=None):
    return run(os.getenv("FFMPEG", "ffmpeg"), "-hide_banner", "-loglevel", "error",
               "-nostdin", "-y", *args, cwd=cwd)


def probe(path):
    return json.loads(run(os.getenv("FFPROBE", "ffprobe"), "-v", "error", "-of", "json",
                          "-show_streams", "-show_format", path))


def inspect_video(path, *, decode=False):
    info = probe(path)
    video = next((stream for stream in info["streams"]
                  if stream["codec_type"] == "video"
                  and not stream.get("disposition", {}).get("attached_pic")), None)
    duration = float(info.get("format", {}).get("duration", "0"))
    if not video or duration <= 0:
        raise ValueError("Expected a timed video stream")
    if decode:
        ffmpeg("-xerror", "-i", path, "-map", "0:v:0", "-an", "-f", "null", "-")
    return duration, video, info["streams"]


def render_voice(shots, folder):
    """Build a dialogue track once, then measure all boundaries on its sample clock."""
    clock = 0
    timeline = []
    out = folder / "voice.wav"
    tmp = folder / "voice.tmp.wav"
    with wave.open(str(tmp), "wb") as track:
        track.setparams((1, 2, RATE, 0, "NONE", "not compressed"))
        for index, shot in enumerate(shots):
            speaker = shot["speaker"]
            voice = os.getenv(f"LAB_VOICE_{speaker.upper()}", "Tingting" if speaker == "a" else "Meijia")
            spoken = folder / f"line-{index}.aiff"
            pcm = folder / f"line-{index}.wav"
            run("/usr/bin/say", "-v", voice, "-r", "175", "-o", spoken, "--", shot["dialogue"])
            ffmpeg("-i", spoken, "-ac", "1", "-ar", str(RATE), "-c:a", "pcm_s16le", pcm)
            with wave.open(str(pcm), "rb") as file:
                samples = file.getnframes()
                speech = file.readframes(samples)
            if not samples or not any(speech):
                raise ValueError("Speech synthesis returned no audio")
            if samples >= shot["clip"]["maxSamples"]:
                raise ValueError(f"Dialogue exceeds available footage for {shot['shotId']}")
            frame_samples = RATE // FPS
            lead = RATE // 10
            target_samples = round(shot["expectedDurationSeconds"] * FPS) * frame_samples
            raw = max(target_samples, lead + samples + RATE // 4)
            span = ((raw + frame_samples - 1) // frame_samples) * frame_samples
            if span > shot["clip"]["maxSamples"]:
                raise ValueError(f"Measured dialogue timeline exceeds footage for {shot['shotId']}")
            track.writeframes(bytes(lead * 2) + speech + bytes((span - lead - samples) * 2))
            timeline.append({"shotId": shot["shotId"], "startSample": clock, "endSample": clock + span,
                             "captionStartSample": clock + lead, "captionEndSample": clock + lead + samples,
                             "speaker": speaker, "text": shot["dialogue"]})
            clock += span
            spoken.unlink()
            pcm.unlink()
    tmp.replace(out)
    caption = folder / "captions.srt"
    lines = [f"{index}\n{srt_time(item['captionStartSample'])} --> {srt_time(item['captionEndSample'])}\n{item['text']}\n"
             for index, item in enumerate(timeline, 1)]
    caption.write_text("\n".join(lines), encoding="utf-8")
    return {"sampleRate": RATE, "durationSamples": clock, "timeline": timeline,
            "audio": {"file": out.name, "sha256": file_hash(out)},
            "captions": {"file": caption.name, "sha256": file_hash(caption)}}


def srt_time(samples):
    total = round(samples * 1000 / RATE)
    seconds, millis = divmod(total, 1000)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:02}:{minutes:02}:{seconds:02},{millis:03}"


def render(shots, voice, folder):
    tmp = folder / "render-tmp"
    tmp.mkdir(exist_ok=True)
    clips = []
    for index, (shot, timing) in enumerate(zip(shots, voice["timeline"], strict=True)):
        count = (timing["endSample"] - timing["startSample"]) * FPS // RATE
        clip = tmp / f"shot-{index}.mp4"
        ffmpeg("-ss", str(shot["clip"]["startSeconds"]), "-i", folder / shot["clip"]["file"],
               "-an", "-vf", f"fps={FPS},scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=increase,crop={WIDTH}:{HEIGHT},setsar=1",
               "-frames:v", str(count), "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", clip)
        _, stream, _ = inspect_video(clip)
        if int(stream.get("nb_frames", 0)) != count:
            raise ValueError(f"Output has insufficient frames for {shot['shotId']}")
        clips.append(f"file '{clip.name}'")
    (tmp / "clips.txt").write_text("\n".join(clips) + "\n", encoding="utf-8")
    output = folder / "preview.mp4"
    style = "FontName=PingFang SC,FontSize=15,Outline=2,Shadow=0,MarginV=38,Alignment=2"
    ffmpeg("-f", "concat", "-safe", "1", "-i", tmp / "clips.txt", "-i", folder / voice["audio"]["file"],
           "-vf", f"subtitles=captions.srt:force_style='{style}'", "-map", "0:v:0", "-map", "1:a:0",
           "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
           "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", "preview.tmp.mp4", cwd=folder)
    (folder / "preview.tmp.mp4").replace(output)
    shutil.rmtree(tmp)
    return {"file": output.name, "sha256": file_hash(output)}
