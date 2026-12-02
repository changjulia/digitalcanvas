"""Persisted projects for the Codex-directed reference-to-commerce workflow."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from hashlib import sha256
from io import BytesIO
import json
import math
import os
import re
from subprocess import SubprocessError

from PIL import Image

from . import media, pipeline, seedance

PROJECTS = pipeline.DATA / "creative"
VOICE_ASSETS = pipeline.DATA / "assets" / "voices"
ANALYSIS_MODEL = "doubao-seed-2-1-pro-260915"
VOICE_OPTIONS = {"seedance_native", "local", "volc:zh_female_vv_uranus_bigtts"}
MAX_SHOTS = 40
VISUAL_ASSETS = {"background":"纯场景背景", "turnaround":"角色三视图"}
VOICE_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="creative-voice")
VOICE_WORK = {}


def _require(condition, code, message, status=422):
    pipeline.require(condition, code, message, status)


def _json_object(value):
    _require(isinstance(value, dict), "invalid_creative_request", "请求必须是 JSON 对象", 400)
    return value


def _folder(task_id):
    _require(isinstance(task_id, str) and re.fullmatch(r"creative_[0-9a-f]{24}", task_id),
             "creative_not_found", "找不到创作项目", 404)
    folder = PROJECTS / task_id
    _require((folder / "state.json").is_file(), "creative_not_found", "找不到创作项目", 404)
    return folder


def _read(folder):
    return pipeline.read_json(folder / "state.json")


def _save(folder, state):
    pipeline.save_json(folder / "state.json", state)


def _text(value, limit=1800):
    return pipeline.clean_text(value, limit)


def _first_frame_path(folder, state):
    path = pipeline.ancestry(folder, state["reference"]["firstFrame"])
    _require(media.file_hash(path) == state["reference"]["firstFrameSha256"], "first_frame_changed",
             "冻结的对标首帧发生变化，请从原片重新创建项目")
    return path


def _audio_plan(state):
    plan = state.get("audioPlan") or {}
    return plan if plan.get("draftHash") == (state.get("draft") or {}).get("hash") else {}


def _media_routes(state):
    ref = state.get("reference") or {}
    if ref.get("firstFrame"):
        assets = {"first-frame": ref["firstFrame"], "source": ref.get("sourceVideo"),
                  "scene": ref.get("sceneFrame") or ref["firstFrame"],
                  "character": ref.get("characterFrame") or ref["firstFrame"]}
    else:
        assets = {}
    for role, asset in (state.get("visualAssets") or {}).items():
        if role in VISUAL_ASSETS:
            assets[role] = asset["file"]
    if state.get("productAsset"):
        assets["product"] = state["productAsset"]["file"]
    plan = _audio_plan(state)
    if plan:
        assets["voice-draft"] = f"{plan['folder']}/{plan['audio']}"
    revision = (state.get("production") or {}).get("folder")
    if revision:
        for shot in state.get("shots", []):
            if shot.get("clip"):
                assets[f"shot-{shot['id']}"] = f"{revision}/{shot.get('reviewClip') or shot['clip']}"
        for route, name in {"preview": "preview", "mp4": "mp4", "captions": "captions", "audio": "audio"}.items():
            value = (state.get("artifact") or {}).get(name)
            if value:
                assets[route] = f"{revision}/{value}"
    return {key: value for key, value in assets.items() if value}


def public_state(state):
    task_id = state["taskId"]
    prefix = f"/api/creative/{task_id}/media/"
    routes = _media_routes(state)
    public = {key:state.get(key) for key in ("taskId", "status", "analysisShots", "analysisMode",
                                            "analysisWarning", "assetSuggestions", "draft", "error", "review")}
    public["audioReferenceMaxSeconds"] = seedance.max_duration()
    public["visualAssets"] = {
        role: {**{key: asset[key] for key in ("name", "width", "height", "origin")}, "url":prefix + role}
        for role, asset in (state.get("visualAssets") or {}).items() if role in VISUAL_ASSETS
    }
    if "product" in routes:
        public["productAsset"] = {key:state["productAsset"][key] for key in ("name", "width", "height")}
        public["productAsset"]["url"] = prefix + "product"
    if "voice-draft" in routes:
        plan = _audio_plan(state)
        public["audioPlan"] = {"audioUrl":prefix + "voice-draft", "durationSeconds":plan["durationSeconds"],
                               "timings":[{k:shot[k] for k in ("id", "startSeconds", "endSeconds",
                                                              "speechStartSeconds", "speechEndSeconds")}
                                          for shot in plan["timings"]]}
    reference = state.get("reference")
    if reference:
        public["reference"] = {key:reference.get(key) for key in
                               ("url", "name", "width", "height", "durationSeconds", "firstFrameSha256", "characterNeedsConfirmation")}
        for output, route in {"firstFrameUrl": "first-frame", "sourceVideoUrl": "source",
                              "sceneUrl": "scene", "characterUrl": "character"}.items():
            if route in routes:
                public["reference"][output] = prefix + route
    public["shots"] = [{**{key:shot.get(key) for key in ("id", "status", "providerTaskId", "providerRequestId", "error")},
                         **({"previewUrl":prefix + "shot-" + shot["id"]} if "shot-" + shot["id"] in routes else {})}
                        for shot in state.get("shots", [])]
    production = state.get("production") or {}
    public["firstShotGate"] = production.get("firstShotGate")
    if state["status"] == "awaiting_first_shot":
        public["firstShotRevision"] = production["hash"]
    if state.get("artifact"):
        public["artifact"] = {key:state["artifact"].get(key) for key in
                              ("durationSeconds", "firstFramePixelMatch", "artifactSha256")}
        public["artifact"]["previewUrl"] = prefix + "preview"
        if state["status"] == "accepted":
            public["artifact"]["downloadUrl"] = prefix + "mp4"
            public["artifact"]["captionsUrl"] = prefix + "captions"
            public["artifact"]["audioUrl"] = prefix + "audio"
    return public


def list_projects():
    PROJECTS.mkdir(exist_ok=True, parents=True)
    paths = sorted(PROJECTS.glob("*/state.json"), key=lambda path:path.stat().st_mtime, reverse=True)
    items = []
    for path in paths[:30]:
        state = pipeline.read_json(path)
        items.append({**public_state(state),
                      "product": (state.get("draft") or {}).get("product") or (state.get("reference") or {}).get("name") or "未命名创作"})
    return items


def get(task_id):
    return public_state(_read(_folder(task_id)))


def list_voice_assets():
    assets = []
    for manifest in sorted(VOICE_ASSETS.glob("*/asset.json")):
        asset_id = manifest.parent.name
        if not re.fullmatch(r"[a-z0-9-]+", asset_id) or not manifest.with_name("reference.wav").is_file():
            continue
        record = pipeline.read_json(manifest)
        asset = {key:record[key] for key in ("id", "name", "durationSeconds", "source", "repeatCount")}
        asset["audioUrl"] = f"/api/voice-assets/{asset_id}/audio"
        registration = record.get("registration")
        if registration and registration.get("status") in {"ready", "active"}:
            asset["speakerId"] = registration["speakerId"]
        assets.append(asset)
    return assets


def voice_asset_audio(asset_id):
    pipeline.ancestry(VOICE_ASSETS, f"{asset_id}/asset.json")
    return pipeline.ancestry(VOICE_ASSETS, f"{asset_id}/reference.wav")


def _validate_voice_choice(choice):
    _require(isinstance(choice, str), "voice_choice_invalid", "请选择可用的配音方式")
    if choice in VOICE_OPTIONS:
        return
    _require(choice.startswith("volc:") and any(
        asset.get("speakerId") == choice.removeprefix("volc:") for asset in list_voice_assets()
    ), "voice_choice_invalid", "请选择已注册的豆包复刻音色")


def _save_reference_image(task_id, data, name, role, *, origin="upload"):
    product = role == "product"
    label = "商品图" if product else VISUAL_ASSETS[role]
    try:
        with Image.open(BytesIO(data)) as image:
            extension = {"JPEG":"jpg", "PNG":"png"}.get(image.format)
            width, height = image.size
            _require(extension and width * height <= 16_000_000, f"{role}_image_invalid",
                     f"请选择合适大小的 JPG 或 PNG {label}")
            image.verify()
    except (OSError, ValueError, Image.DecompressionBombError):
        raise pipeline.Invalid(f"{role}_image_invalid", f"{label}无法读取，请选择 JPG 或 PNG") from None
    folder = _folder(task_id)
    digest = sha256(data).hexdigest()
    filename = f"{role}-{digest[:16]}.{extension}"
    display_name = _text(name, 120).rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
    with pipeline.job_lock(folder):
        state = _read(folder)
        _require(state.get("reference") and state["status"] in {"draft", "blocked", "rejected"},
                 f"{role}_asset_not_editable", "请先完成拆解，并等待当前生产结束", 409)
        if not product:
            _require(digest != state["reference"].get("firstFrameSha256"), "creative_visual_asset_invalid",
                     f"{label}需上传独立图片")
        final_path = folder / filename
        if not final_path.is_file() or media.file_hash(final_path) != digest:
            temporary = final_path.with_suffix(".part")
            temporary.write_bytes(data)
            temporary.replace(final_path)
        asset = {"file":filename, "name":display_name or label, "sha256":digest, "width":width, "height":height}
        if product:
            state["productAsset"] = asset
        else:
            state.setdefault("visualAssets", {})[role] = {**asset, "origin":origin}
        _save(folder, state)
        return public_state(state)


def save_product_image(task_id, data, name):
    return _save_reference_image(task_id, data, name, "product")


def save_visual_asset(task_id, data, name, role, origin="upload"):
    _require(role in VISUAL_ASSETS and origin in {"upload", "generated_reference"},
             "visual_asset_invalid", "请选择有效的角色或场景资产", 400)
    return _save_reference_image(task_id, data, name, role, origin=origin)


def media_path(task_id, route):
    folder = _folder(task_id)
    state = _read(folder)
    if route in {"mp4", "captions", "audio"}:
        _require(state["status"] == "accepted", "review_required", "导出前请通过人工验收", 409)
    path = _media_routes(state).get(route)
    _require(path, "creative_media_not_found", "素材尚未生成", 404)
    resolved = pipeline.ancestry(folder, path)
    if route == "mp4":
        _require(state["review"]["artifactSha256"] == media.file_hash(resolved),
                 "creative_artifact_changed", "母版内容与人工验收的版本不一致", 409)
    return resolved


def create(body):
    body = _json_object(body)
    url = _text(body.get("referenceUrl"), 8192)
    file = _text(body.get("referenceFile"), 500)
    key = _text(body.get("idempotencyKey"), 120)
    _require(bool(url) ^ bool(file), "reference_required", "请粘贴一条对标视频链接，或上传一个视频")
    _require(key, "idempotency_key_required", "缺少发起标识，请刷新后重试")
    if file:
        pipeline.video_path(file)
    scope = pipeline.digest(["creative", key])[:24]
    task_id = "creative_" + scope
    inputs = {"url": url, "file": file, "name": _text(body.get("referenceName"), 160)}
    folder = PROJECTS / task_id
    with pipeline.job_lock(folder):
        if (folder / "state.json").is_file():
            state = _read(folder)
            _require(state["input"] == inputs, "creative_idempotency_conflict", "同一个发起标识对应另一份原片", 409)
            if state["status"] == "blocked" and not state.get("reference"):
                state.update(status="analyzing", error=None)
                _save(folder, state)
        else:
            state = {"taskId":task_id, "schemaVersion":"lingshu-seedance-creative.v1", "status":"analyzing",
                     "input":inputs, "analysisShots":[], "draft":None, "shots":[], "error":None, "review":None}
            _save(folder, state)
    return {"taskId":task_id, "status":state["status"]}


def _error(error, stage):
    if hasattr(error, "code"):
        record = {"stage":stage,"code":error.code,"message":str(error)}
        if getattr(error, "request_id", None):
            record["requestId"] = error.request_id
        return record
    return {"stage":stage,"code":f"{stage}_media_error","message":"本地处理未完成，请检查输入媒体或服务日志"}


def stage_error(task_id, stage, error):
    folder = _folder(task_id)
    with pipeline.job_lock(folder):
        state = _read(folder)
        if state["status"] in {"analyzing", "producing"}:
            state.update(status="blocked", error=_error(error, stage))
            _save(folder, state)
        return {"taskId":task_id, "status":state["status"], "terminal":True}


def analyze(task_id):
    from . import reference

    folder = _folder(task_id)
    # A separate lock serializes expensive work. State is unlocked while processing
    # so the portal can display the current checkpoint.
    with pipeline.job_lock(folder / "analysis-lease"):
        state = _read(folder)
        if state["status"] != "analyzing":
            return {"taskId":task_id,"status":state["status"]}
        try:
            inputs = state["input"]
            video = pipeline.video_path(inputs["file"]) if inputs["file"] else None
            local_source = reference.ingest_reference(folder, video, inputs["url"])
            prepared = reference.prepare_reference(local_source, folder)
            prepared.setdefault("sourceVideo", local_source.name)
            prepared.setdefault("firstFrameSha256", media.file_hash(folder / prepared["firstFrame"]))
            prepared.update(url=inputs["url"], name=inputs["name"] or ("待分析的视频链接" if inputs["url"] else "本地对标原片"))
            task_model = os.getenv("LAB_ARK_ANALYSIS_MODEL", ANALYSIS_MODEL)
            key, base = seedance.credentials()
            try:
                analyzed = reference.analyze_reference(prepared, folder, api_key=key,
                                                       model=task_model, base_url=base)
            except (pipeline.Invalid, seedance.SeedanceError, ValueError, OSError, SubprocessError) as error:
                analyzed = {**prepared, "analysisWarning":"语义分析未完成，可以请 Codex 分析原片或填写分镜段落。"}
                if hasattr(error, "code"):
                    analyzed["analysisWarning"] += str(error)
            suggestions = analyzed.get("assetSuggestions") or {}
            asset_data = reference.prepare_reference_assets(folder, prepared, character_box=suggestions.get("characterBox"))
            prepared.update(_normalize_asset_names(asset_data))
            with pipeline.job_lock(folder):
                state = _read(folder)
                state.update(status="draft", reference=prepared, analysisShots=analyzed.get("analysisShots", []),
                             analysisMode=analyzed.get("analysisMode", "local_evidence"), assetSuggestions=suggestions,
                             analysisWarning=analyzed.get("analysisWarning"), error=None)
                _save(folder, state)
            return {"taskId":task_id,"status":state["status"]}
        except (pipeline.Invalid, ValueError, OSError, SubprocessError) as error:
            return stage_error(task_id, "reference-analysis", error)


def _normalize_asset_names(assets):
    result = dict(assets)
    result["sceneFrame"] = result.get("sceneFrame") or result.get("scene") or result.get("sceneImage")
    result["characterFrame"] = result.get("characterFrame") or result.get("character") or result.get("characterImage")
    return result


def submit_analysis(task_id, body):
    """Attach Codex's direct observations while keeping the source timing immutable."""
    from . import reference

    folder = _folder(task_id)
    with pipeline.job_lock(folder):
        state = _read(folder)
        _require(state.get("reference") and state["status"] == "draft",
                 "creative_analysis_not_editable", "原片就绪且处于草稿时才能保存分析", 409)
        prepared = {**state["reference"], "analysisShots":state["analysisShots"]}
        try:
            report = reference.merge_analysis(prepared, body, mode="codex")
            assets = reference.prepare_reference_assets(folder, prepared, report["assetSuggestions"].get("characterBox"))
        except reference.ReferenceError as error:
            raise pipeline.Invalid(error.code, str(error)) from None
        state["reference"].update(_normalize_asset_names(assets))
        state.update(analysisShots=report["analysisShots"], assetSuggestions=report["assetSuggestions"],
                     analysisMode=report["analysisMode"], analysisWarning=None)
        _save(folder,state)
        return public_state(state)


def _clean_analysis(items, original):
    from .reference import ANALYSIS_ELEMENTS, format_analysis

    _require(isinstance(items, list) and len(items) == len(original), "analysis_shots_invalid", "请保留分析镜头和时间轴")
    cleaned = []
    for incoming, base in zip(items, original, strict=True):
        _require(isinstance(incoming, dict) and incoming.get("id") == base["id"],
                 "analysis_shot_mismatch", "分析段落需要与已冻结的分镜编号一致")
        paragraph = _text(incoming.get("paragraph"))
        structured = incoming.get("elements")
        clean_elements = {name:_text(structured.get(name),480) for name, _ in ANALYSIS_ELEMENTS} if isinstance(structured,dict) else {}
        new_dialogue = _text(incoming.get("dialogue",base.get("dialogue")),1500)
        if clean_elements and all(clean_elements.values()):
            item = {**base,"elements":clean_elements,"dialogue":new_dialogue}
            cleaned.append({**item,"paragraph":format_analysis([item])})
            continue
        if paragraph == base.get("paragraph"):
            cleaned.append(base)
            continue
        prefix = re.match(r"^\[?\d{1,2}:\d{2}(?:\.\d{1,3})?\s*[–—-]\s*\d{1,2}:\d{2}(?:\.\d{1,3})?\]?\s+", paragraph)
        _require(prefix, "analysis_timestamp_missing", "每段分析请保留原始开始和结束时间戳")
        summary = paragraph[prefix.end():]
        required_labels = [label.split("／")[0] for _, label in ANALYSIS_ELEMENTS]
        provisional = not base.get("elements")
        _require(not provisional or all(label in summary for label in required_labels),
                 "analysis_elements_incomplete", "请填写角色、场景、景别、运镜、动作、台词、光色、叙事八项")
        original_prefix = base["paragraph"].split(" ", 1)[0]
        cleaned.append({**base, "paragraph":f"{original_prefix} {summary}"})
    return cleaned


def _validate_shots(items, *, audio_driven=False):
    _require(isinstance(items, list) and 1 <= len(items) <= MAX_SHOTS, "creative_shots_invalid", "请保留 1 至 40 个制作分镜")
    shots = []
    max_seconds = seedance.max_duration() if audio_driven else 5
    for i, shot in enumerate(items, 1):
        _require(isinstance(shot, dict), "creative_shot_invalid", f"第 {i} 个分镜格式有误")
        try:
            duration = float(shot.get("durationSeconds"))
        except (ValueError, TypeError):
            duration = 0
        prompt = _text(shot.get("prompt"), 3500)
        _require(math.isfinite(duration) and 0.25 <= duration <= max_seconds and prompt, "creative_shot_incomplete",
                 f"第 {i} 镜需填写提示词，时长需在 0.25～{max_seconds} 秒")
        include_product = shot.get("useProductReference") is True
        _require(audio_driven or i > 1 or not include_product,
                 "first_shot_product_reference", "首镜仅使用锁定的原片首帧")
        voice_performance = shot.get("voicePerformance")
        if voice_performance is not None:
            _require(isinstance(voice_performance, dict), "voice_performance_invalid", f"第 {i} 镜的配音参数格式有误")
            style = voice_performance.get("style")
            loudness = voice_performance.get("loudnessRate")
            _require(isinstance(style, str) and re.fullmatch(r"\w{1,24}", style)
                     and type(loudness) is int and -50 <= loudness <= 100,
                     "voice_performance_invalid", f"第 {i} 镜的配音语气或音量无效")
            voice_performance = {"style":style, "loudnessRate":loudness}
        shots.append({"id":f"s{i:02}", "referenceShotId":_text(shot.get("referenceShotId"), 80),
                      "durationSeconds":round(duration, 3), "dialogue":_text(shot.get("dialogue"), 160),
                      "delivery":_text(shot.get("delivery"), 180), "prompt":prompt,
                      **({"voicePerformance":voice_performance} if voice_performance else {}),
                      **({"useProductReference":True} if include_product else {})})
    return shots


def _dialogue_delivery(dialogue, previous_delivery=""):
    if not dialogue:
        return ""

    if re.search(r"别动|不许动|我的[！!]|别抢|还给我", dialogue):
        direction = "像当场护住自己的东西，开头轻提，制止的话短促有劲。强调归属，尾字干脆收住。"
    elif re.search(r"多亏|幸好|好在|还好", dialogue):
        direction = "像松了一口气后亲昵地分享。开头带一点笑，提到品名时咬字清楚，转折后稍放软，尾音轻轻上扬。"
    elif re.search(r"[？！?!].*算了", dialogue, re.DOTALL):
        direction = "开头的情绪只冲一下，停一拍。说到放弃时声量立刻降下来，像嘟囔一句就作罢。"
    elif re.search(r"还得|偏要|又要|自己来", dialogue):
        direction = "用小声自言自语的口吻，第一句轻带过，逗号后微停。强调后半句的新动作，尾句压低，带一点无奈的笑意。"
    elif re.search(r"给我备|给我买|家里备|给我准备", dialogue):
        direction = "开头平实地交代习惯，稍顿再说谁给自己准备了东西。后半句放软，带一点亲近和得意。"
    elif re.search(r"商品卡|购物车|链接|下单", dialogue):
        direction = "像给朋友顺手指路，品名和入口说清楚，语速平稳，结尾带一点笑意。"
    elif "？" in dialogue or "?" in dialogue:
        direction = "带一点现场反应的疑惑，重读疑问的重点，在问句末尾轻轻上扬。"
    elif "！" in dialogue or "!" in dialogue:
        direction = "起句有反应，语气短促有力，在情绪词上稍加重，尾句及时收住。"
    else:
        direction = "像在现场和熟人说话，随短句自然断开，把这一句的新信息说清楚，尾音自然落下。"
    voice = re.match(r"(同一位[^，。]{0,24}(?:男声|女声|童声|声线))(?=[，。]|$)", previous_delivery)
    return (voice[1] + "。" if voice else "沿用本片已选声线。") + direction


def _sync_dialogue_edits(previous, shots, input_shots, *, recovered=False):
    history = list(previous.get("dialogueEdits", []))
    previous_shots = previous.get("shots", [])
    by_id = {shot["id"]: shot for shot in previous_shots}
    changes = []
    for index, (shot, raw) in enumerate(zip(shots, input_shots, strict=True), 1):
        source_id = raw.get("id")
        old = by_id.get(source_id if isinstance(source_id, str) and source_id else shot["id"])
        if old is None:
            if not shot["delivery"]:
                shot["delivery"] = _dialogue_delivery(shot["dialogue"])
            continue
        dialogue_changed = shot["dialogue"] != old["dialogue"]
        delivery_changed = shot["delivery"] != old["delivery"]
        performance_changed = shot.get("voicePerformance") != old.get("voicePerformance")
        if not (dialogue_changed or delivery_changed or performance_changed):
            continue
        if (dialogue_changed or delivery_changed) and not performance_changed:
            shot.pop("voicePerformance", None)
        change = {"shotNumber":index}
        if dialogue_changed:
            if delivery_changed:
                change["submittedDelivery"] = shot["delivery"]
            shot["delivery"] = _dialogue_delivery(shot["dialogue"], old["delivery"])
        else:
            change["kind"] = "delivery"
        for key, version in (("before", old), ("after", shot)):
            change[key] = {field:version[field] for field in ("dialogue", "delivery", "voicePerformance")
                           if field in version}
        changes.append(change)
    if changes:
        history.append({"savedAt":datetime.now(timezone.utc).isoformat(), "changes":changes,
                        **({"recovered":True} if recovered else {})})
    return history


def _write_script(state, product, points, notes, *, audio_driven=False):
    shots = state["analysisShots"]
    _require(shots, "analysis_missing", "先完成原片拆解")
    mode = state.get("analysisMode") or ""
    manual = [shot for shot in shots if shot.get("manualEdited")]
    _require(mode.startswith(("ark", "codex")) or len(manual) == len(shots), "semantic_analysis_missing",
             "当前只有切点证据，先补全八要素的分镜段落，再生成新稿")
    token, base = seedance.credentials()
    _require(token, "analysis_key_missing", "需要已配置的方舟模型权限来生成带货新稿，也可手动填写分镜")
    script_input = {"product":product,"sellingPoints":points,"rewriteNotes":notes,
                    "assets":state.get("assetSuggestions"),"hasProductImage":bool(state.get("productAsset")),"referenceShots":[
                        {k:s.get(k) for k in ("id","startSeconds","endSeconds","paragraph","dialogue")} for s in shots]}
    visual_direction = ("所有镜头保持相同角色和场景。一般在 5 秒内，长句用实测口播决定时长。"
                        if audio_driven else "首镜固定保留对标首帧。后续延用相同角色与场景，每个镜头最长 5 秒。")
    instructions = (
        "你是 Codex 主创作 Agent 的编剧 Sub Agent。根据时间段和参考对白轻改，不要整篇重写。"
        "商品仅使用给出的卖点，原片无对白的镜头可以保留无对白。"
        + visual_direction +
        "严格按时间轴顺序。"
        "对白口语简短、避免播音腔，给出可表演的 delivery 和独立视频 prompt（景别、运动、动作、场景和光线）。"
        "hasProductImage 为真时，只给需要明确展示商品的后续镜头设置 useProductReference 为真。"
        '只输出 JSON 对象 {"shots":[{"referenceShotId":"...","durationSeconds":4,'
        '"dialogue":"...","delivery":"...","prompt":"...","useProductReference":false}]}。每个对标镜头写一镜，必要时可增加最多两镜商品内容。'
    )
    request = {"model":os.getenv("LAB_ARK_SCRIPT_MODEL", ANALYSIS_MODEL), "thinking":{"type":"disabled"},
               "messages":[{"role":"system","content":instructions},
                           {"role":"user","content":pipeline.canonical(script_input)}],
               "response_format":{"type":"json_object"}}
    try:
        response = seedance.request(base, token, "/chat/completions", request)
        content = response["choices"][0]["message"]["content"]
        return _validate_shots(json.loads(content)["shots"], audio_driven=audio_driven)
    except seedance.SeedanceError as error:
        raise pipeline.Invalid("creative_script_provider_failed", str(error), 502) from None
    except (ValueError, KeyError, IndexError, TypeError):
        raise pipeline.Invalid("creative_script_provider_invalid", "编剧服务未返回可用分镜", 502) from None


def _draft_hash(draft):
    fields = [draft[key] for key in ("product", "sellingPoints", "storyNotes", "voiceChoice", "shots")]
    if draft.get("videoMode") == "audio_reference":
        fields.append("audio_reference")
    return pipeline.digest(fields)


def save_draft(task_id, body):
    from . import reference

    body = _json_object(body)
    folder = _folder(task_id)
    with pipeline.job_lock(folder):
        state = _read(folder)
        _require(state.get("reference") and state["status"] not in {"analyzing", "producing", "awaiting_first_shot"},
                 "creative_draft_not_editable", "请等待当前分析或生产完成", 409)
        product = _text(body.get("product"), 60)
        points = pipeline.text_list(body.get("sellingPoints", []), 6, 150)
        notes = _text(body.get("storyNotes"), 3500)
        previous = state.get("draft") or {}
        if "draftHash" in body:
            _require(body["draftHash"] == previous.get("hash"), "creative_draft_changed",
                     "草稿已有更新。当前输入仍在页面上，请先保留后再重新打开项目。", 409)
        voice_choice = body.get("voiceChoice", previous.get("voiceChoice", "seedance_native"))
        _validate_voice_choice(voice_choice)
        video_mode = body.get("videoMode", previous.get("videoMode", "first_frame"))
        _require(video_mode in ("first_frame", "audio_reference"), "video_mode_invalid", "请选择视频生成方式")
        audio_driven = video_mode == "audio_reference"
        if "analysisShots" in body:
            revised = _clean_analysis(body["analysisShots"], state["analysisShots"])
            state["analysisShots"] = [
                {**shot, "manualEdited": bool(shot.get("manualEdited") or shot["paragraph"] != old.get("paragraph"))}
                for shot, old in zip(revised, state["analysisShots"], strict=True)]
        if "characterBox" in body:
            raw = body["characterBox"]
            if isinstance(raw, dict):
                try:
                    x, y, width, height = (float(raw[k]) for k in ("x", "y", "width", "height"))
                    raw = [x, y, x + width, y + height]
                except (ValueError, TypeError, KeyError):
                    raise pipeline.Invalid("character_crop_invalid", "角色框需要在首帧内绘制") from None
            try:
                asset_data = reference.prepare_reference_assets(folder, state["reference"], character_box=raw)
            except reference.ReferenceError as error:
                raise pipeline.Invalid(error.code, str(error)) from None
            state["reference"].update(_normalize_asset_names(asset_data))
            state["assetSuggestions"] = {**(state.get("assetSuggestions") or {}), "characterBox":raw}
        if body.get("analysisOnly") is True:
            _save(folder,state)
            return public_state(state)
        _require(product and points, "creative_brief_incomplete", "填写商品与至少一条卖点后再保存新稿")
        _require(not audio_driven or voice_choice.startswith("volc:"), "audio_reference_requires_doubao",
                 "口播驱动画面需要选择豆包配音")
        history = previous.get("dialogueEdits", [])
        if "shots" in body:
            shots = _validate_shots(body["shots"], audio_driven=audio_driven)
            history = _sync_dialogue_edits(previous, shots, body["shots"])
        else:
            shots = _write_script(state, product, points, notes, audio_driven=audio_driven)
        _require(state.get("productAsset") or not any(shot.get("useProductReference") for shot in shots),
                 "product_image_missing", "请先登记商品参考图，再绑定商品镜头")
        draft = {"product":product,"sellingPoints":points,"storyNotes":notes,"voiceChoice":voice_choice,
                 "shots":shots, "videoMode":video_mode, **({"dialogueEdits":history} if history else {})}
        draft["hash"] = _draft_hash(draft)
        state.update(draft=draft, status="draft", error=None, review=None)
        _save(folder, state)
        return public_state(state)


def prepare_audio(task_id, body):
    from . import creative_media

    body = _json_object(body)
    folder = _folder(task_id)
    with pipeline.job_lock(folder):
        state = _read(folder)
        draft = state.get("draft") or {}
        _require(state["status"] in {"draft", "blocked"} and draft.get("videoMode") == "audio_reference",
                 "audio_reference_not_editable", "请先保存口播驱动画面的草稿", 409)
        _require(body.get("draftHash") == draft["hash"], "creative_draft_changed", "草稿已有更新，请重新打开项目", 409)
        if _audio_plan(state):
            return public_state(state)
        _require(any(shot["dialogue"] for shot in draft["shots"]), "audio_dialogue_missing", "请先填写至少一句口播")
        key = _tts_key()
        _require(key, "tts_key_missing", "当前豆包音色需要配置豆包语音 API Key")
        revision = "audio-" + draft["hash"][:24]
        target = folder / revision
        target.mkdir(exist_ok=True)
        try:
            voice = creative_media.prepare_voice(folder, draft["shots"], draft["voiceChoice"], voice_key=key)
            plan = creative_media.build_audio_plan(target, draft["shots"], voice, max_seconds=seedance.max_duration())
        except (ValueError, OSError, RuntimeError, SubprocessError) as error:
            raise pipeline.Invalid("audio_preparation_failed", str(error)) from None
        for shot, timing in zip(draft["shots"], plan["timings"], strict=True):
            shot["durationSeconds"] = round(timing["endSeconds"] - timing["startSeconds"], 3)
        draft["hash"] = _draft_hash(draft)
        state.update(audioPlan={**plan, "draftHash":draft["hash"], "folder":revision}, status="draft", error=None)
        _save(folder, state)
        return public_state(state)


def start(task_id, body):
    body = _json_object(body)
    folder = _folder(task_id)
    with pipeline.job_lock(folder):
        state = _read(folder)
        _require(state.get("draft"), "creative_draft_missing", "请先保存带货新稿和分镜")
        _require(body.get("authorized") is True, "creative_authorization_required",
                 "请确认对标素材允许本次生成，并确认发起 Seedance 请求")
        if state["status"] in {"awaiting_review", "accepted", "rejected"}:
            return {"taskId":task_id,"status":state["status"],"execute":False}
        previous = state.get("production") or {}
        if state["status"] == "awaiting_first_shot":
            _require(body.get("approveFirstShot") == previous["hash"], "first_shot_approval_required",
                     "请先在画布预览并确认当前版本的第一镜", 409)
            preview = state["shots"][0]
            clip = pipeline.ancestry(folder / previous["folder"], preview["clip"])
            _require(media.file_hash(clip) == preview["sha256"], "seedance_clip_changed", "第一镜文件已发生变化", 409)
            previous["firstShotGate"] = "approved"
            state.update(status="producing", error=None)
            _save(folder, state)
            return {"taskId":task_id,"status":state["status"],"execute":True}
        if state["status"] == "producing" and "approveFirstShot" in body:
            return {"taskId":task_id,"status":state["status"],"execute":False}
        _require("approveFirstShot" not in body, "first_shot_approval_unavailable", "当前没有待确认的首镜", 409)
        ref = state["reference"]
        draft = state["draft"]
        _validate_voice_choice(draft["voiceChoice"])
        audio_driven = draft.get("videoMode") == "audio_reference"
        plan = _audio_plan(state)
        _require(not audio_driven or plan, "audio_plan_missing", "请先生成完整口播与时间轴")
        _require(audio_driven or len(draft["shots"]) == 1 or not ref.get("characterNeedsConfirmation"),
                 "character_asset_required", "请先从首帧框选角色，后续镜头需要独立的角色参考")
        key, _ = seedance.credentials()
        _require(key, "seedance_key_missing", "Seedance API Key 尚未配置")
        if draft["voiceChoice"].startswith("volc:"):
            _require(bool(_tts_key()), "tts_key_missing", "当前豆包音色需要配置豆包语音 API Key")
        first_frame = None if audio_driven else _first_frame_path(folder, state)
        images = _scene_and_character(folder, state, audio_driven)
        product_index = next((i for i, shot in enumerate(draft["shots"]) if shot.get("useProductReference")), None)
        product_hash = None
        if product_index is not None:
            _product_path(folder, state)
            product_hash = state["productAsset"]["sha256"]
        production_hash = pipeline.digest([draft["hash"], *([media.file_hash(first_frame)] if first_frame else []),
                                          *[media.file_hash(path) for path in images], seedance.model(),
                                          *([plan["sha256"]] if plan else []),
                                          *([product_hash] if product_hash else [])])
        if previous.get("hash") == production_hash:
            _require(not any(shot.get("status") in {"unknown", "failed", "submitting"} for shot in state["shots"]),
                     "seedance_reconciliation_required", "已有不确定或失败的 Seedance 提交。请先在方舟对账，避免重复生成。", 409)
        else:
            # Validate the Seedance references before sending any billable request.
            if audio_driven:
                _audio_output(folder, plan, "audio", "sha256")
                _audio_output(folder, plan, "captions", "captionsSha256")
                for timing in plan["timings"]:
                    if timing.get("referenceAudio"):
                        _audio_output(folder, timing, "referenceAudio", "sha256", revision=plan["folder"])
            _shot_payload(folder, state, 0, verify_frozen=False)
            if len(draft["shots"]) > 1:
                _shot_payload(folder, state, 1, verify_frozen=False)
            if product_index is not None and product_index != 1:
                _shot_payload(folder, state, product_index, verify_frozen=False)
            previous = {"hash":production_hash, "folder":"render-" + production_hash[:18],
                        "voiceStatus":"ready" if audio_driven else "pending", "model":seedance.model(),
                        "refHashes":[media.file_hash(path) for path in images], "productHash":product_hash}
            (folder / previous["folder"]).mkdir(exist_ok=True)
            state["shots"] = [{"id":shot["id"],"status":"queued","operationId":pipeline.digest([production_hash, shot["id"]])}
                              for shot in draft["shots"]]
        if body.get("firstShotOnly") is True and previous.get("firstShotGate") != "approved":
            previous["firstShotGate"] = "pending"
        state.update(production=previous,status="producing",error=None,artifact=None,review=None)
        _save(folder, state)
        return {"taskId":task_id,"status":state["status"],"execute":True}


def _tts_key():
    key = os.getenv("LAB_DOUYIN_TTS_KEY", "").strip()
    if key:
        return key
    path = pipeline.DATA / "credentials" / "doubao-tts.key"
    return (path.read_text(encoding="utf-8").strip() or None) if path.is_file() else None


def _prepare_voice(task_id, production_hash):
    from . import creative_media

    folder = _folder(task_id)
    state = _read(folder)
    draft = state["draft"]
    version = state["production"]
    failure = None
    try:
        creative_media.prepare_voice(folder / version["folder"], draft["shots"],
                                     draft["voiceChoice"], voice_key=_tts_key())
    except (ValueError, OSError, RuntimeError, SubprocessError) as error:
        failure = _error(error, "voice")
    with pipeline.job_lock(folder):
        state = _read(folder)
        if state["production"]["hash"] == production_hash:
            state["production"].update(voiceStatus="failed" if failure else "ready", voiceError=failure)
            _save(folder, state)


def start_voice(task_id):
    folder = _folder(task_id)
    with pipeline.job_lock(folder):
        state = _read(folder)
        if state["status"] != "producing":
            return {"taskId":task_id}
        production = state["production"]
        key = (task_id, production["hash"])
        handle = VOICE_WORK.get(key)
        if state["draft"]["voiceChoice"] == "seedance_native":
            production["voiceStatus"] = "ready"
            _save(folder, state)
        elif production["voiceStatus"] != "ready" and not (handle and not handle.done()):
            production.update(voiceStatus="preparing", voiceError=None)
            _save(folder, state)
            VOICE_WORK[key] = VOICE_EXECUTOR.submit(_prepare_voice, task_id, production["hash"])
    return {"taskId":task_id}


def _advance_reply(task_id, *, done=False, terminal=False):
    return {"taskId":task_id,"readyToCompose":done,"terminal":terminal}


def _block_locked(folder, state, error, stage):
    state.update(status="blocked", error=_error(error, stage))
    _save(folder, state)
    return _advance_reply(state["taskId"], terminal=True)


def _product_path(folder, state):
    asset = state.get("productAsset")
    _require(asset, "product_image_missing", "请先登记商品参考图")
    path = pipeline.ancestry(folder, asset["file"])
    _require(media.file_hash(path) == asset["sha256"], "product_image_changed", "登记的商品图内容发生变化")
    return path


def _scene_and_character(folder, state, audio_driven):
    ref = state["reference"]
    if not audio_driven:
        return [pipeline.ancestry(folder, ref.get(name) or ref["firstFrame"])
                for name in ("sceneFrame", "characterFrame")]
    assets = state.get("visualAssets") or {}
    paths = []
    for role, label in VISUAL_ASSETS.items():
        _require(role in assets, "creative_visual_asset_missing", f"请先在「角色与场景」保存{label}")
        asset = assets[role]
        path = pipeline.ancestry(folder, asset["file"])
        _require(media.file_hash(path) == asset["sha256"] and asset["sha256"] != ref.get("firstFrameSha256"),
                 "creative_visual_asset_invalid", f"{label}需使用独立且与登记内容一致的图片")
        paths.append(path)
    return paths


def _audio_output(folder, record, field, digest_field, *, revision=None):
    path = pipeline.ancestry(folder, f"{revision or record['folder']}/{record[field]}")
    _require(media.file_hash(path) == record[digest_field], "creative_audio_changed", "冻结的配音文件发生变化")
    return path


def _shot_payload(folder, state, index, *, verify_frozen=True):
    draft = state["draft"]
    reference = state["reference"]
    audio_driven = draft.get("videoMode") == "audio_reference"
    suggestions = state.get("assetSuggestions") or {}
    asset_text = " ".join(str(suggestions.get(key, "")) for key in ("scene", "character")).strip()[:700]
    first = index == 0 and not audio_driven
    refs = [_first_frame_path(folder, state)] if first else _scene_and_character(folder, state, audio_driven)
    if not first and verify_frozen and state.get("production", {}).get("refHashes"):
        _require([media.file_hash(path) for path in refs] == state["production"]["refHashes"],
                 "creative_asset_changed", "冻结的场景或角色素材发生变化，请重新保存稿件")
    if not first and draft["shots"][index].get("useProductReference"):
        product_path = _product_path(folder, state)
        if verify_frozen:
            _require(state["production"].get("productHash") == state["productAsset"]["sha256"],
                     "creative_asset_changed", "冻结的商品素材发生变化，请重新保存稿件")
        refs.append(product_path)
    plan = _audio_plan(state)
    audio_ref = None
    if plan:
        timing = plan["timings"][index]
        if timing.get("referenceAudio"):
            audio_ref = _audio_output(folder, timing, "referenceAudio", "sha256", revision=plan["folder"])
    return seedance.build_payload(draft["shots"][index], refs, (reference["width"],reference["height"]),
                                  draft["voiceChoice"], first=first, asset_text=asset_text, audio_ref=audio_ref,
                                  character_turnaround=audio_driven)


def advance(task_id):
    """Advance only the earliest unfinished shot; repeat through the n8n Wait node."""
    folder = _folder(task_id)
    with pipeline.job_lock(folder):
        state = _read(folder)
        if state["status"] != "producing":
            return _advance_reply(task_id, terminal=True)
        version = state["production"]
        if version.get("voiceStatus") == "failed":
            state.update(status="blocked", error=version.get("voiceError"))
            _save(folder, state)
            return _advance_reply(task_id, terminal=True)
        first = state["shots"][0]
        if version.get("firstShotGate") == "pending" and first["status"] == "done":
            stage = f"seedance-{first['id']}"
            try:
                plan = _audio_plan(state)
                if plan:
                    audio = _audio_output(folder, plan, "audio", "sha256")
                    directory = folder / version["folder"]
                    target = pipeline.ancestry(directory, first["clip"])
                    preview = target.with_name(f"{first['id']}-review.mp4")
                    seconds = plan["timings"][0]["endSeconds"]
                    media.ffmpeg("-i", target, "-i", audio, "-t", f"{seconds:.6f}", "-map", "0:v:0", "-map", "1:a:0",
                                 "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
                                 "-c:a", "aac", "-movflags", "+faststart", preview)
                    first["reviewClip"] = preview.name
                state["status"] = "awaiting_first_shot"
                _save(folder, state)
                return _advance_reply(task_id, terminal=True)
            except (pipeline.Invalid, ValueError, OSError, SubprocessError) as error:
                return _block_locked(folder, state, error, stage)
        cursor = next(((idx, shot) for idx, shot in enumerate(state["shots"]) if shot["status"] != "done"), None)
        if cursor is None:
            return _advance_reply(task_id, done=version["voiceStatus"] == "ready")
        index, shot = cursor
        target = folder / version["folder"] / f"{shot['id']}.mp4"
        stage = f"seedance-{shot['id']}"
        try:
            if shot["status"] in {"submitting", "unknown", "failed"}:
                raise pipeline.Invalid("seedance_reconciliation_required", "当前镜头已有待对账的提交，请先核对方舟任务")
            provider_task = shot.get("providerTaskId")
            if not provider_task:
                _require(seedance.model() == version.get("model"), "seedance_model_changed", "方舟模型配置改变，请创建新稿后重新生成")
                payload = _shot_payload(folder, state, index)
                shot.update(status="submitting", error=None)
                _save(folder, state)
                try:
                    provider_task, request_id = seedance.create(payload)
                except seedance.SeedanceError as error:
                    shot.update(status="unknown" if error.uncertain else "queued", error=_error(error,stage),
                                providerRequestId=error.request_id)
                    return _block_locked(folder, state, error, stage)
                shot.update(status="generating", providerTaskId=provider_task, providerRequestId=request_id)
                _save(folder, state)
                return _advance_reply(task_id)
            result = seedance.status(provider_task)
            status = result.get("status")
            if status in {"queued", "running", "pending"}:
                return _advance_reply(task_id)
            if status in {"failed", "expired", "cancelled", "canceled"}:
                shot.update(status="failed", error={"code":"seedance_failed","message":f"Seedance 镜头状态为 {status}"})
                raise pipeline.Invalid("seedance_failed", f"第 {index+1} 镜的 Seedance 状态为 {status}，已有回执")
            video_url = (result.get("content") or {}).get("video_url")
            _require(status == "succeeded" and isinstance(video_url, str), "seedance_output_missing",
                     "已有 Seedance 回执，产物尚无有效下载地址")
            if not target.is_file():
                seedance.download(video_url,target)
            media.inspect_video(target)
            shot.update(status="done",clip=target.name,sha256=media.file_hash(target), error=None)
            _save(folder, state)
            return _advance_reply(task_id)
        except (pipeline.Invalid, seedance.SeedanceError, ValueError, OSError, SubprocessError) as error:
            return _block_locked(folder, state, error, stage)


def compose(task_id):
    from . import creative_media

    folder = _folder(task_id)
    with pipeline.job_lock(folder / "composition-lease"):
        state = _read(folder)
        if state["status"] != "producing":
            return {"taskId":task_id,"status":state["status"]}
        try:
            draft = state["draft"]
            staged = folder / state["production"]["folder"]
            clips = []
            for shot in state["shots"]:
                clip = pipeline.ancestry(staged, shot["clip"])
                _require(media.file_hash(clip) == shot["sha256"], "seedance_clip_changed", "已生成镜头文件发生变化")
                clips.append(clip)
            frozen_audio = None
            if draft.get("videoMode") == "audio_reference":
                plan = _audio_plan(state)
                _require(plan, "audio_plan_missing", "找不到冻结的完整口播")
                frozen_audio = (_audio_output(folder, plan, "audio", "sha256"),
                                _audio_output(folder, plan, "captions", "captionsSha256"), plan["timings"])
            ref = state["reference"]
            first_frame = None if frozen_audio else _first_frame_path(folder, state)
            result = creative_media.assemble(staged, first_frame, clips,
                                             draft["shots"], draft["voiceChoice"], voice_key=_tts_key(),
                                             frozen_audio=frozen_audio, frame_size=(ref["width"], ref["height"]),
                                             max_seconds=seedance.max_duration() if frozen_audio else 5)
            result["artifactSha256"] = media.file_hash(staged / result["mp4"])
            with pipeline.job_lock(folder):
                state = _read(folder)
                state.update(status="awaiting_review", artifact=result, error=None, review=None)
                _save(folder,state)
            return {"taskId":task_id,"status":"awaiting_review"}
        except (pipeline.Invalid, ValueError, OSError, RuntimeError, SubprocessError) as error:
            return stage_error(task_id,"composition",error)


def review(task_id, body):
    body = _json_object(body)
    decision = body.get("decision")
    note = _text(body.get("note"), 900)
    _require(decision in {"accepted","rejected"} and (decision != "rejected" or note),
             "creative_review_invalid", "请选择通过，或填写退回原因")
    folder = _folder(task_id)
    with pipeline.job_lock(folder):
        state = _read(folder)
        _require(state["status"] == "awaiting_review" and state.get("artifact"),
                 "creative_review_unavailable", "成片尚未到人工验收，或当前版本已经完成验收", 409)
        path = pipeline.ancestry(folder, _media_routes(state)["mp4"])
        sha = state["artifact"]["artifactSha256"]
        _require(body.get("artifactSha256") == sha and media.file_hash(path) == sha,
                 "creative_artifact_changed", "成片版本发生变化，请重新打开预览", 409)
        state.update(status=decision,review={"decision":decision,"note":note,"artifactSha256":sha})
        _save(folder,state)
        return public_state(state)
