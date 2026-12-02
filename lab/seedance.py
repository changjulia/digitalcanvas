"""Direct Volcengine Ark Seedance requests. Credentials never enter n8n or the portal."""
import base64
from io import BytesIO
import json
import math
import os
import re
import sys
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from PIL import Image, ImageOps

from . import pipeline

BASE = "https://ark.cn-beijing.volces.com/api/v3"
PLAN_BASE = "https://ark.cn-beijing.volces.com/api/plan/v3"
TASKS = "/contents/generations/tasks"
DEFAULT_MODEL = "doubao-seedance-2-0-260128"
CONFIG = pipeline.DATA / "credentials"
MAX_DOWNLOAD = 250 * 1024 * 1024


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


OPENER = build_opener(NoRedirect())


def credentials():
    key = os.getenv("LAB_ARK_API_KEY", "").strip()
    base_url = os.getenv("LAB_ARK_BASE_URL", "").rstrip("/")
    if not key and (CONFIG / "seedance.key").is_file():
        key = (CONFIG / "seedance.key").read_text(encoding="utf-8").strip()
    if not base_url and (CONFIG / "seedance-base").is_file():
        base_url = (CONFIG / "seedance-base").read_text(encoding="utf-8").strip()
    base_url = base_url or BASE
    pipeline.require(base_url in {BASE, PLAN_BASE}, "seedance_base_invalid", "Seedance 需使用受支持的火山方舟官方接口")
    return key, base_url


def model():
    return os.getenv("LAB_SEEDANCE_MODEL", DEFAULT_MODEL)


def max_duration():
    return 30 if model().startswith("doubao-seedance-2-5-") else 15


def _error_detail(error):
    try:
        body = json.loads(error.read(32768))
    except (ValueError, OSError):
        return {}
    detail = body.get("error") if isinstance(body, dict) else None
    return detail if isinstance(detail, dict) else {}


def _request_id(headers, detail):
    detail = detail if isinstance(detail, dict) else {}
    message = detail.get("message")
    match = re.search(r"(?<!\w)request\s+id\s*[:：]\s*([A-Za-z0-9_-]{8,160})\b", message, re.I) if isinstance(message, str) else None
    values = [match.group(1) if match else None, detail.get("request_id"), detail.get("requestId"),
              *(headers.get(key) for key in ("X-Request-Id", "X-Top-Request-Id", "Request-Id", "X-Tt-Logid"))]
    return next((value for value in values if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{8,160}", value)), None)


class SeedanceError(Exception):
    def __init__(self, code, message, *, uncertain=False, request_id=None):
        super().__init__(message)
        self.code = code
        self.uncertain = uncertain
        self.request_id = request_id


def request(base, token, route, payload=None, *, include_request_id=False):
    response = Request(base + route, data=json.dumps(payload, ensure_ascii=False).encode() if payload is not None else None,
                       headers={"Content-Type": "application/json", "Authorization": "Bearer " + token})
    try:
        with OPENER.open(response, timeout=40) as handle:
            body = json.loads(handle.read(1_000_000))
            return (body, _request_id(handle.headers, body)) if include_request_id else body
    except HTTPError as error:
        detail = _error_detail(error)
        code = re.sub(r"[^a-zA-Z0-9._-]", "", str(detail.get("code", "")))[:100]
        uncertain = payload is not None and (error.code >= 500 or error.code in {408, 425})
        suffix = f" {code}" if code else ""
        raise SeedanceError(f"seedance_http_{error.code}", f"火山方舟返回 HTTP {error.code}{suffix}",
                            uncertain=uncertain, request_id=_request_id(error.headers or {}, detail)) from None
    except (URLError, TimeoutError, OSError, ValueError):
        raise SeedanceError("seedance_transport_failed", "火山方舟网络请求未返回可验证结果",
                            uncertain=payload is not None) from None


def image_content(path, role):
    with Image.open(path) as image:
        width, height = image.size
        acceptable = (300 <= min(width, height) and max(width, height) <= 6000
                      and 0.4 <= width / height <= 2.5 and path.stat().st_size < 30_000_000)
        pipeline.require(acceptable or role == "reference_image", "seedance_first_frame_spec",
                         "原片首帧须至少 300×300 像素，且宽高比在 0.4～2.5，首镜直接使用原始首帧")
        if acceptable:
            image_bytes = path.read_bytes()
            image_format = (image.format or "png").lower()
        else:
            # Subsequent shots can use a derived crop. The opening PNG is never adjusted.
            canvas = (max(512, round(512 * min(2.5,width / height))),
                      max(512, round(512 * min(2.5,height / width))))
            derived = ImageOps.pad(image.convert("RGB"), canvas, Image.Resampling.LANCZOS, color=(32,32,32))
            buffer = BytesIO()
            derived.save(buffer, format="PNG")
            image_bytes = buffer.getvalue()
            image_format = "png"
    encoded = base64.b64encode(image_bytes).decode("ascii")
    return {"type": "image_url", "image_url": {"url": f"data:image/{image_format};base64," + encoded}, "role": role}


def ratio(width, height):
    choices = {"16:9": 16 / 9, "4:3": 4 / 3, "1:1": 1, "3:4": 3 / 4, "9:16": 9 / 16, "21:9": 21 / 9}
    return min(choices, key=lambda item: abs(math.log((width / height) / choices[item])))


def build_payload(shot, refs, frame_size, voice_choice, *, first, asset_text="", audio_ref=None,
                  character_turnaround=False):
    prompt = shot["prompt"].strip()
    if first:
        prompt += "\n从所给首帧连续起动，保持初始构图、主角外观、背景、光线和空间关系。不要添加字幕、水印或画面文字。"
        content = [image_content(refs[0], "first_frame")]
    else:
        if character_turnaround:
            prompt += ("\n图1是纯背景，参考场景布局、材质、色彩和光线。图2从左到右是同一角色的正面、侧面和背面。"
                       "画面保留同一角色的单个实例，保持体态、五官、配色和显著识别特征。根据本镜脚本重新构图。")
        else:
            prompt += ("\n图1是同一空间的场景参考，图2是同一角色的身份参考。延续同一角色外观、背景、色彩和光线；"
                       "根据这一镜的描述重新构图。")
        prompt += "不要添加字幕、水印或画面文字。"
        if asset_text:
            prompt += "\n" + asset_text
        if len(refs) > 2:
            prompt += "\n图3只参考实体商品及其包装配色和造型。在图1的场景里展示它，勿复用图3的版面、背景或宣传标题。"
        content = [image_content(path, "reference_image") for path in refs]
    native_voice = voice_choice == "seedance_native"
    if native_voice:
        if shot.get("dialogue"):
            prompt += f'\n同一位中文说话人，日常自然、带呼吸和停顿，\u8bed气：{shot.get("delivery") or "像朋友随口讲述"}。准确说：「{shot["dialogue"]}」。避免配乐压过语音。'
        else:
            prompt += "\n这一镜没有台词，保留自然环境声。"
    if audio_ref:
        pipeline.require(not first, "seedance_audio_reference_mode", "口播参考需使用全模态参考模式")
        encoded = base64.b64encode(audio_ref.read_bytes()).decode("ascii")
        content.append({"type":"audio_url", "audio_url":{"url":"data:audio/wav;base64," + encoded},
                        "role":"reference_audio"})
        prompt += ("\n按音频1已录好的对白、停顿和情绪驱动角色反应。看得见嘴部时，发声时轻微张合，"
                   "停顿时自然闭嘴。动作配合音频时机，保留角色自然的嘴部结构。")
    duration = max(4, math.ceil(shot["durationSeconds"]))
    return {"model": model(), "content": [{"type": "text", "text": prompt}, *content],
            "duration": duration, "ratio": ratio(*frame_size), "resolution": "720p",
            "generate_audio": native_voice or audio_ref is not None, "watermark": False}


def create(payload):
    key, base = credentials()
    pipeline.require(key, "seedance_key_missing", "Seedance API Key 尚未配置")
    result, request_id = request(base, key, TASKS, payload, include_request_id=True)
    task_id = result.get("id") if isinstance(result, dict) else None
    if not isinstance(task_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{3,160}", task_id):
        raise SeedanceError("seedance_receipt_missing", "火山方舟未返回可识别的任务 ID，请先对账",
                            uncertain=True, request_id=request_id)
    return task_id, request_id


def status(task_id):
    key, base = credentials()
    pipeline.require(key, "seedance_key_missing", "Seedance API Key 尚未配置")
    return request(base, key, f"{TASKS}/{quote(task_id, safe='')}")


def download(url, destination):
    parts = urlsplit(url)
    host = (parts.hostname or "").rstrip(".")
    pipeline.require(parts.scheme == "https" and parts.username is None and parts.password is None
                     and host.endswith(".volces.com"), "seedance_output_location_invalid",
                     "Seedance 产物地址不属于受支持的火山引擎域名")
    partial = destination.with_suffix(".part")
    try:
        with OPENER.open(Request(url), timeout=55) as response, partial.open("wb") as target:
            total = 0
            while chunk := response.read(1024 * 1024):
                total += len(chunk)
                pipeline.require(total <= MAX_DOWNLOAD, "seedance_output_too_large", "生成片段大小超出本地限制")
                target.write(chunk)
            pipeline.require(total > 0, "seedance_output_empty", "Seedance 返回空视频")
        partial.replace(destination)
    except (URLError, TimeoutError, OSError):
        raise SeedanceError("seedance_download_failed", "已有 Seedance 回执，下载未完成，可以续查同一任务") from None
    finally:
        partial.unlink(missing_ok=True)


def store_credential(name, value):
    CONFIG.mkdir(exist_ok=True, parents=True, mode=0o700)
    CONFIG.chmod(0o700)
    destination = CONFIG / name
    temporary = CONFIG / f".{name}.new"
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "w") as handle:
            handle.write(value + "\n")
        temporary.replace(destination)
    finally:
        temporary.unlink(missing_ok=True)


def configure():
    token = re.sub(r"^Bearer\s+", "", sys.stdin.read().strip(), flags=re.IGNORECASE)
    if not re.fullmatch(r"[A-Za-z0-9_.:-]{16,200}", token):
        print("Clipboard does not contain a single API token.")
        return 2
    for base in (BASE, PLAN_BASE):
        try:
            request(base, token, TASKS + "?page_size=1")
        except SeedanceError as error:
            print(f"{'Ark' if base == BASE else 'Ark Agent Plan'} read-only check: {error}")
            continue
        store_credential("seedance.key", token)
        store_credential("seedance-base", base)
        print(f"{'Ark' if base == BASE else 'Ark Agent Plan'} authenticated. No generation was submitted.")
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(configure() if sys.argv[1:] == ["configure"] else 2)
