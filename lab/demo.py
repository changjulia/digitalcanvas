"""Create a fully original, deterministic media fixture for local workflow debugging."""
from pathlib import Path
import shutil

from PIL import Image, ImageDraw, ImageFont

from . import media, pipeline

DIR = pipeline.INPUTS / pipeline.TENANT / "demo"
FONT = Path("/System/Library/Fonts/STHeiti Medium.ttc")
CARDS = [
    ("慌乱早晨", "便当袋里全湿了", "consumer_demo", "#ce8069", "A"),
    ("同事救场", "等等，先别塞回去", "general", "#76639a", "B"),
    ("商品入戏", "把盖子扣好再放进去", "product", "#3b847d", "A"),
    ("使用演示", "通勤路上也能带着走", "consumer_demo", "#b08252", "B"),
    ("收尾转场", "下一站，去上班", "general", "#5b779c", "A"),
]


def draw_card(path, index, reference):
    heading, subline, _, accent, role = CARDS[index]
    canvas = Image.new("RGB", (720, 1280), "#101925" if reference else "#0c2025")
    draw = ImageDraw.Draw(canvas)
    font = lambda size: ImageFont.truetype(str(FONT), size)
    draw.rounded_rectangle((58, 173, 662, 1100), radius=46, fill="#182a33" if reference else "#16363b",
                           outline="#78939a", width=2)
    draw.ellipse((88, 405, 632, 948), fill=accent)
    draw.ellipse((137, 454, 583, 899), outline="#e4f1e9", width=2)
    draw.text((96, 215), "对标练习" if reference else "通勤小剧场", fill="#b9d0cd", font=font(26))
    draw.text((96, 282), heading, fill="#fbf8e7", font=font(73))
    draw.text((96, 378), subline, fill="#cce0d8", font=font(29))
    if index in (2, 3):
        draw.ellipse((254, 810, 496, 864), fill="#27454b")
        draw.rounded_rectangle((249, 567, 471, 823), radius=46, fill="#dae6d4", outline="#263c43", width=8)
        draw.rounded_rectangle((240, 532, 480, 609), radius=13, fill="#27383c")
        draw.rounded_rectangle((286, 514, 442, 548), radius=14, fill="#1a292e")
        draw.rectangle((280, 681, 444, 732), fill="#9dbcab")
        draw.text((304, 689), "一扣", fill="#263b3c", font=font(26))
    else:
        draw.rounded_rectangle((178, 569, 543, 822), radius=72, fill="#e6dec5", outline="#43454f", width=9)
        draw.arc((256, 500, 461, 650), 180, 360, fill="#e6dec5", width=16)
        draw.line((188, 709, 530, 709), fill="#887c69", width=5)
        draw.rounded_rectangle((250, 664, 472, 764), radius=25, fill="#324c56")
        draw.text((314, 688), f"{role}组", fill="#efe8da", font=font(40))
    draw.line((95, 976, 624, 976), fill="#779c9b", width=2)
    draw.text((96, 1001), "调试样片 · 原创动态分镜" if not reference else "本地对标测试 · 原创素材",
              fill="#b9d0cd", font=font(25))
    canvas.save(path)


def build():
    if (DIR / "catalog.json").exists() and (DIR / "reference.json").exists():
        return
    DIR.mkdir(parents=True, exist_ok=True)
    temp = DIR / "build"
    temp.mkdir(exist_ok=True)
    catalog, observations, references = [], [], []
    for index, (title, intent, kind, _, _) in enumerate(CARDS):
        for is_reference in (True, False):
            img = temp / f"art-{index}.png"
            draw_card(img, index, is_reference)
            duration = 3 if is_reference else 10
            name = f"ref-{index}.mp4" if is_reference else f"material-{index + 1}.mp4"
            output = (temp if is_reference else DIR) / name
            motion = "scale=2160:3840,zoompan=z='1+0.00022*on':x='iw/2-iw/zoom/2':y='ih/2-ih/zoom/2':d=300:s=720x1280:fps=30"
            media.ffmpeg("-threads", "2", "-filter_threads", "2", "-i", img, "-vf", motion, "-t", str(duration),
                         "-an", "-c:v", "libx264", "-threads", "2", "-preset", "ultrafast", "-crf", "24",
                         "-pix_fmt", "yuv420p", output)
            if is_reference:
                references.append(f"file '{name}'")
                observations.append({"referenceShotId": f"ref-{index + 1}", "startSeconds": index * 3,
                                     "endSeconds": (index + 1) * 3,
                                     "observation": f"{title}｜{intent}", "materialType": kind if index != 4 else "unknown"})
            else:
                catalog.append({"file": f"demo/{name}", "sha256": media.file_hash(output), "label": title,
                                "materialType": kind, "authorized": True, "tenantId": pipeline.TENANT})
    manifest = temp / "concat.txt"
    manifest.write_text("\n".join(references) + "\n", encoding="utf-8")
    ref = DIR / "reference.mp4"
    media.ffmpeg("-f", "concat", "-safe", "1", "-i", manifest, "-c", "copy", ref)
    pipeline.save_json(DIR / "catalog.json", catalog)
    pipeline.save_json(DIR / "reference.json", {"sourceSha256": media.file_hash(ref), "shots": observations})
    shutil.rmtree(temp)


def brief():
    return {"demo": True, "reference": "demo/reference.mp4", "product": "一扣通勤杯",
            "sellingPoints": ["翻盖一扣就合上", "窄杯身好放进通勤包"],
            "audience": "", "offer": "这次出门记得带好。想看这只杯子，点商品卡。",
            "durationSeconds": 22, "replacements": "通勤包=日常包", "authorized": True,
            "referenceNotes": "", "assets": []}


if __name__ == "__main__":
    build()
