"""Persistent local execution stages, adapted from the Lingshu video Golden Path."""
from contextlib import contextmanager
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
from urllib.error import URLError
from urllib.request import Request, urlopen

from . import media

ROOT = Path(__file__).resolve().parents[1]
DATA = Path(os.getenv("LAB_DATA", ROOT / ".local")).resolve()
INPUTS = DATA / "inputs"
JOBS = DATA / "jobs"
TENANT = "local"
SCHEMA = "lingshu-n8n-video-lab.v1"
KINDS = {"talking_head", "factory", "product", "consumer_demo", "general"}
NOTE_KINDS = {"人物": "talking_head", "工厂": "factory", "商品": "product", "使用演示": "consumer_demo", "通用": "general"}
VIDEO_SUFFIXES = {".mp4", ".mov", ".m4v", ".webm", ".mkv"}
STAGES = (
    "create", "reference-analysis", "source-binding", "script-breakdown", "content-contract",
    "asset-supply", "materialize", "production-admission", "budget",
    "voice-captions", "render",
)
ROLES = ["冲突钩子", "矛盾加深", "商品入戏", "使用演示", "反转与行动"]


class Invalid(Exception):
    def __init__(self, code, message, status=422):
        super().__init__(message)
        self.code = code
        self.status = status


def require(condition, code, message, status=422):
    if not condition:
        raise Invalid(code, message, status)


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def save_json(path, value):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(canonical(value) + "\n", encoding="utf-8")
    temporary.replace(path)


def ancestry(root, raw):
    require(isinstance(raw, str) and bool(raw), "file_required", "请选择文件")
    candidate = (root / raw).resolve()
    require(candidate.is_relative_to(root) and candidate.is_file(),
            "asset_unavailable", "找不到已上传的文件或该路径超出本地素材目录", 404)
    return candidate


def video_path(relative):
    path = ancestry(INPUTS / TENANT, relative)
    require(path.suffix.lower() in VIDEO_SUFFIXES, "video_required", "参考和制作素材必须是视频")
    return path


def clean_text(value, limit):
    return value.strip()[:limit] if isinstance(value, str) else ""


def text_list(value, count, limit):
    if isinstance(value, str):
        value = value.splitlines()
    require(isinstance(value, list), "invalid_brief", "文本列表格式不正确")
    return [text for item in value[:count] if (text := clean_text(item, limit))]


def normalized(body):
    require(isinstance(body, dict), "invalid_brief", "请求必须是 JSON 对象")
    require(body.get("tenantId", TENANT) == TENANT, "tenant_scope_mismatch", "任务不属于本地工作区", 403)
    product = clean_text(body.get("product"), 40)
    bullets = text_list(body.get("sellingPoints", []), 5, 80)
    key = clean_text(body.get("idempotencyKey"), 100)
    require(product and bullets and key, "brief_incomplete", "需要填写商品、至少一条卖点及幂等键")
    try:
        target = int(body.get("durationSeconds", 22))
    except (TypeError, ValueError) as error:
        raise Invalid("invalid_duration", "成片目标时长需为 10～60 秒") from error
    require(10 <= target <= 60, "invalid_duration", "成片目标时长需为 10～60 秒")
    demo = body.get("demo") is True
    reference = clean_text(body.get("reference"), 300)
    assets = body.get("assets", [])
    require(isinstance(assets, list) and len(assets) <= 40 and all(isinstance(x, dict) for x in assets),
            "invalid_asset_catalog", "素材列表格式不正确或数量超过 40")
    require(demo or body.get("authorized") is True, "rights_confirmation_required", "请确认参考视频及制作素材具备相应用途授权")
    require(demo or not reference.startswith("demo/"), "fixture_scope_mismatch", "调试参考视频仅能用于样例运行")
    require(bool(reference), "reference_required", "请上传对标视频")
    pairs = []
    if isinstance(body.get("replacements"), str):
        for line in body["replacements"].splitlines():
            if not line.strip():
                continue
            old, sep, new = line.partition("=")
            require(sep and old.strip() and new.strip(), "invalid_keyword_mapping", "关键词替换每行使用 原词=新词")
            pairs.append([old.strip()[:50], new.strip()[:50]])
    require(len(pairs) <= 20 and len(set(pair[0] for pair in pairs)) == len(pairs),
            "invalid_keyword_mapping", "关键词替换限 20 行且原词不可重复")
    return {"tenantId": TENANT, "idempotencyKey": key, "product": product, "sellingPoints": bullets,
            "audience": clean_text(body.get("audience"), 100), "offer": clean_text(body.get("offer"), 55),
            "reference": reference, "referenceNotes": text_list(body.get("referenceNotes", []), 16, 180),
            "replacements": pairs, "durationSeconds": target, "assets": assets, "demo": demo,
            "allowExternalCatalog": body.get("allowExternalCatalog") is True}


@contextmanager
def job_lock(folder):
    folder.mkdir(exist_ok=True, parents=True)
    with (folder / ".lock").open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def job_folder(task_id):
    require(isinstance(task_id, str) and re.fullmatch(r"task_[0-9a-f]{24}", task_id),
            "task_not_found", "找不到该任务", 404)
    folder = JOBS / task_id
    require((folder / "state.json").is_file(), "task_not_found", "找不到该任务", 404)
    return folder


def identity(state):
    return {key: state[key] for key in ("taskId", "runId", "jobId")}


def checkpoint(state, stage, result):
    # State is stored with sorted JSON keys, so use declared node order for lineage.
    index = STAGES.index(stage)
    previous = STAGES[index - 1] if index else None
    lineage = state["nodes"][previous]["hash"] if previous else state["inputHash"]
    state["nodes"][stage] = {"inputHash": lineage, "hash": digest(result), "result": result}


def create(body):
    brief = normalized(body)
    token = digest([brief["tenantId"], brief["idempotencyKey"]])[:24]
    task_id = f"task_{token}"
    folder = JOBS / task_id
    with job_lock(folder):
        path = folder / "state.json"
        input_hash = digest(brief)
        if path.exists():
            state = read_json(path)
            require(state["inputHash"] == input_hash, "idempotency_conflict",
                    "相同幂等键已用于另一份输入。新版本请创建新任务。", 409)
        else:
            source = video_path(brief["reference"])
            state = {"schemaVersion": SCHEMA, "taskId": task_id, "runId": f"run_{token}",
                     "jobId": f"job_{token}", "status": "running", "inputHash": input_hash,
                     "brief": brief, "nodes": {}, "error": None, "review": None}
            checkpoint(state, "create", {"reference": brief["reference"], "sourceSha256": media.file_hash(source),
                                          "status": "reference_analysis_pending"})
            save_json(path, state)
        return {**identity(state), "status": state["status"], "demo": brief["demo"]}


def from_node(state, node):
    entry = state["nodes"][node]
    require(digest(entry["result"]) == entry["hash"], "checkpoint_hash_mismatch", "阶段产物摘要不匹配")
    return entry["result"]


def verified(folder, record):
    path = ancestry(folder, record["file"])
    require(media.file_hash(path) == record["sha256"], "artifact_hash_mismatch", "已冻结文件内容发生变化")
    return path


def reference_analysis(state, folder):
    brief = state["brief"]
    path = video_path(brief["reference"])
    frozen = from_node(state, "create")
    require(media.file_hash(path) == frozen["sourceSha256"], "reference_hash_mismatch", "对标视频在创建后改变")
    duration, _, _ = media.inspect_video(path)
    if brief["demo"]:
        evidence = read_json(INPUTS / TENANT / "demo" / "reference.json")
        require(evidence["sourceSha256"] == frozen["sourceSha256"],
                "reference_hash_mismatch", "样例分析与当前参考视频不一致")
        shots = evidence["shots"]
        source_kind = "fixture"
    else:
        shots, source_kind = observed_shots(path, duration, brief["referenceNotes"])
    return {"sourceSha256": frozen["sourceSha256"], "analysisRunId": f"analysis_{state['runId']}",
            "durationSeconds": round(duration, 3), "analysisMode": source_kind, "shots": shots}


def observed_shots(path, duration, notes):
    require(1 <= duration <= 120, "reference_duration_unsupported", "本地对标视频需为 1–120 秒")
    command = [os.getenv("FFMPEG", "ffmpeg"), "-hide_banner", "-nostdin", "-i", str(path), "-an", "-vf",
               "scale=320:-2,select='gt(scene,0.27)',showinfo", "-f", "null", "-"]
    result = subprocess.run(command, check=True, capture_output=True, timeout=160)
    cuts = [float(value) for value in re.findall(rb"pts_time:([0-9.]+)", result.stderr)]
    boundaries = [0.0]
    for cut in cuts:
        if cut - boundaries[-1] >= 1.0 and duration - cut >= 1.0 and len(boundaries) < 8:
            boundaries.append(cut)
    kind = "local_scene_detection"
    if len(boundaries) == 1 and duration >= 8:
        count = min(4, int(duration // 4))
        boundaries = [duration * i / count for i in range(count)]
        kind = "local_estimated_segments"
    boundaries.append(duration)
    shots = []
    for i, (start, end) in enumerate(zip(boundaries[:-1], boundaries[1:], strict=True)):
        observation = notes[i] if i < len(notes) else "本地检测时段；可在项目输入中补充内容观察"
        category = "unknown"
        prefix = re.match(r"^\[([^\]]+)\]\s*", observation)
        if prefix and prefix[1] in NOTE_KINDS:
            category = NOTE_KINDS[prefix[1]]
            observation = observation[prefix.end():] or "根据操作者指定的镜头类型选材"
        shots.append({"referenceShotId": f"ref-{i + 1}", "startSeconds": round(start, 3),
                      "endSeconds": round(end, 3), "materialType": category, "observation": observation})
    return shots, kind


def bind_source(state, folder):
    evidence = from_node(state, "reference-analysis")
    require(evidence["sourceSha256"] == from_node(state, "create")["sourceSha256"],
            "reference_hash_mismatch", "参考来源没有绑定到已冻结的视频")
    ids = [shot["referenceShotId"] for shot in evidence["shots"]]
    require(ids and len(ids) == len(set(ids)), "reference_lineage_invalid", "参考分镜缺失或重复")
    return {"reference": state["brief"]["reference"], "analysisHash": digest(evidence),
            "analysisRunId": evidence["analysisRunId"], "sourceSha256": evidence["sourceSha256"]}


def replacements(text, pairs):
    if not pairs:
        return text
    mapping = dict(pairs)
    pattern = "|".join(re.escape(key) for key in sorted(mapping, key=len, reverse=True))
    return re.sub(pattern, lambda match: mapping[match.group()], text)


def script_breakdown(state, folder):
    evidence = from_node(state, "reference-analysis")
    binding = from_node(state, "source-binding")
    require(digest(evidence) == binding["analysisHash"], "reference_lineage_invalid", "对标分析版本与绑定不一致")
    count = len(evidence["shots"])
    skeleton = []
    for i, ref in enumerate(evidence["shots"]):
        role_index = (i * (len(ROLES) - 1)) // max(count - 1, 1)
        if count > len(ROLES):
            role_index = min(i, len(ROLES) - 2) if i < count - 1 else len(ROLES) - 1
        skeleton.append({**ref, "roleIndex": role_index, "role": ROLES[role_index]})
    return {"analysisHash": binding["analysisHash"], "sourceSha256": binding["sourceSha256"],
            "sourceDurationSeconds": evidence["durationSeconds"], "skeleton": skeleton}


def content_contract(state, folder):
    breakdown = from_node(state, "script-breakdown")
    brief = state["brief"]
    count = len(breakdown["skeleton"])
    product = brief["product"]
    point = brief["sellingPoints"][0]
    remainder = brief["sellingPoints"][1:]
    ending = brief["offer"] or f"想看看{product}，点商品卡了解。"
    first_line = f"{brief['audience']}也遇到过这种麻烦吗？" if brief["audience"] else "等一下，你刚才是不是又弄错了？"
    lines = [first_line, "别急，我也试过。换个办法给你看。",
             f"看，我用的是{product}，{point}。", f"你看，{'，'.join(remainder)}。" if remainder else "这样用，你看，省了一步。",
             ending]
    if count < 5:
        details = f"{product}，{'，'.join(brief['sellingPoints'])}。"
        if count == 1:
            lines[0] = f"{first_line}{details}{ending}"
        elif count == 2:
            lines[4] = details + ending
        else:
            lines[2] = f"看，我用的是{details}"
    shots = []
    for i, ref in enumerate(breakdown["skeleton"]):
        role_index = ref["roleIndex"]
        duration = (ref["endSeconds"] - ref["startSeconds"]) * brief["durationSeconds"] / breakdown["sourceDurationSeconds"]
        material = ref["materialType"] if ref["materialType"] in KINDS else "general"
        shots.append({"shotId": f"shot-{i + 1}", "referenceShotId": ref["referenceShotId"],
                      "materialType": material, "role": ROLES[role_index],
                      "speaker": "a" if i % 2 == 0 else "b",
                      "dialogue": replacements(lines[role_index], brief["replacements"]),
                      "visualIntent": ref["observation"], "expectedDurationSeconds": round(max(1.2, duration), 2),
                      "keywords": [product, ROLES[role_index]]})
    return {"sourceSha256": breakdown["sourceSha256"], "analysisHash": breakdown["analysisHash"],
            "format": "short_drama_commerce", "scriptMode": "local_structure_template",
            "productionShots": shots}


def read_external_catalog(state, shot):
    url = os.getenv("LAB_MATERIAL_CATALOG_URL")
    if not url or not state["brief"]["allowExternalCatalog"]:
        return []
    headers = {"Content-Type": "application/json"}
    if token := os.getenv("LAB_MATERIAL_CATALOG_TOKEN"):
        headers["Authorization"] = f"Bearer {token}"
    payload = {"tenantId": TENANT, "taskId": state["taskId"], "shot": shot}
    try:
        with urlopen(Request(url, data=canonical(payload).encode(), headers=headers), timeout=15) as response:
            records = json.loads(response.read(1_000_001))
    except (URLError, TimeoutError, ValueError) as error:
        raise Invalid("external_catalog_unavailable", "外部素材查询失败，可重新提交同一任务重试", 502) from error
    require(isinstance(records, list), "external_catalog_invalid", "外部素材接口需返回素材记录数组")
    return records


def asset_supply(state, folder):
    brief = state["brief"]
    shots = from_node(state, "content-contract")["productionShots"]
    catalog = brief["assets"]
    if brief["demo"] and not catalog:
        catalog = read_json(INPUTS / TENANT / "demo" / "catalog.json")
    inventory = {}

    def candidate(record, shot):
        if not isinstance(record, dict):
            return None
        relative = record.get("file")
        if not isinstance(relative, str) or relative == brief["reference"]:
            return None
        if not brief["demo"] and relative.startswith("demo/"):
            return None
        if (record.get("tenantId", TENANT) != TENANT or record.get("authorized") is not True
                or record.get("materialType") != shot["materialType"]):
            return None
        if relative not in inventory:
            path = video_path(relative)
            duration, _, _ = media.inspect_video(path)
            actual_sha = media.file_hash(path)
            require(record.get("sha256") == actual_sha, "asset_source_hash_mismatch", "素材与登记时的字节摘要不同")
            inventory[relative] = (duration, actual_sha)
        duration, actual_sha = inventory[relative]
        require(record.get("sha256") == actual_sha, "asset_source_hash_mismatch", "素材登记摘要冲突")
        if duration < shot["expectedDurationSeconds"]:
            return None
        note = str(record.get("label", ""))
        score = sum(word in note for word in shot["keywords"])
        return score, relative, duration, actual_sha, note

    selected = []
    used = set()
    for shot in shots:
        matches = [match for item in catalog if (match := candidate(item, shot))]
        source = "local"
        if not matches:
            matches = [match for item in read_external_catalog(state, shot) if (match := candidate(item, shot))]
            source = "external_catalog"
        require(matches, "authorized_material_missing",
                f"{shot['shotId']} 需要 {shot['materialType']} 授权视频，至少 {shot['expectedDurationSeconds']} 秒")
        _, relative, duration, sha, label = min(matches, key=lambda row: (row[1] in used, -row[0], row[1]))
        used.add(relative)
        selected.append({**shot, "sourceRefs": [{"file": relative, "sha256": sha, "sourceRevision": sha,
                                                 "tenantId": TENANT, "rightsEvidence": "operator_authorized",
                                                 "source": source, "label": label or relative}],
                         "segment": {"startSeconds": 0, "availableSeconds": duration}})
    return {"productionShots": selected}


def materialize(state, folder):
    selected = from_node(state, "asset-supply")["productionShots"]
    ready = []
    for index, shot in enumerate(selected):
        source = shot["sourceRefs"][0]
        original = video_path(source["file"])
        destination = folder / f"source-{index}{original.suffix.lower()}"
        temporary = destination.with_name(f"copy-{destination.name}")
        shutil.copyfile(original, temporary)
        require(media.file_hash(temporary) == source["sha256"], "asset_source_hash_mismatch", "素材物化后摘要不一致")
        duration, _, _ = media.inspect_video(temporary, decode=True)
        temporary.replace(destination)
        ready.append({**shot, "clip": {"file": destination.name, "sha256": source["sha256"], "startSeconds": 0,
                                        "maxSamples": math.floor(duration * media.FPS) * media.RATE // media.FPS}})
    return {"productionShots": ready, "planHash": digest(ready)}


def admission(state, folder):
    frozen = from_node(state, "materialize")
    contract = from_node(state, "content-contract")
    wanted = [shot["referenceShotId"] for shot in contract["productionShots"]]
    require([shot["referenceShotId"] for shot in frozen["productionShots"]] == wanted,
            "reference_lineage_invalid", "渲染计划发生参考分镜错位")
    require(digest(frozen["productionShots"]) == frozen["planHash"],
            "runtime_plan_hash_mismatch", "冻结计划的摘要不一致")
    for shot in frozen["productionShots"]:
        verified(folder, shot["clip"])
    return {"accepted": True, "planHash": frozen["planHash"], "shotCount": len(wanted)}


def budget(state, folder):
    admission_result = from_node(state, "production-admission")
    return {"planHash": admission_result["planHash"], "plannedPaidOperations": [], "estimate": 0,
            "tts": "macos_say", "operationId": digest([state["jobId"], admission_result["planHash"], "voice-captions"])}


def voice_captions(state, folder):
    plan = from_node(state, "materialize")
    permit = from_node(state, "budget")
    require(permit["planHash"] == plan["planHash"], "budget_plan_mismatch", "配音操作与冻结计划不一致")
    return {**media.render_voice(plan["productionShots"], folder), "operationId": permit["operationId"]}


def render(state, folder):
    plan = from_node(state, "materialize")
    voice = from_node(state, "voice-captions")
    for shot in plan["productionShots"]:
        verified(folder, shot["clip"])
    verified(folder, voice["audio"])
    verified(folder, voice["captions"])
    artifact = media.render(plan["productionShots"], voice, folder)
    return {"artifact": artifact, "captions": voice["captions"], "audio": voice["audio"],
            "durationSeconds": voice["durationSamples"] / voice["sampleRate"],
            "timeline": voice["timeline"], "status": "awaiting_review"}


OPERATIONS = {
    "reference-analysis": reference_analysis, "source-binding": bind_source,
    "script-breakdown": script_breakdown,
    "content-contract": content_contract, "asset-supply": asset_supply,
    "materialize": materialize, "production-admission": admission,
    "budget": budget, "voice-captions": voice_captions, "render": render,
}


def run_stage(stage, identifiers):
    require(stage in OPERATIONS and isinstance(identifiers, dict), "invalid_stage", "工作流节点无效")
    folder = job_folder(identifiers.get("taskId"))
    with job_lock(folder):
        path = folder / "state.json"
        state = read_json(path)
        require(identity(state) == {key: identifiers.get(key) for key in identity(state)},
                "execution_identity_mismatch", "任务、执行和作业身份不一致", 409)
        if stage in state["nodes"]:
            from_node(state, stage)
            return {**identity(state), "stage": stage, "status": state["status"]}
        # Initial lab runs had both outputs under the content-contract checkpoint.
        if stage == "script-breakdown" and "content-contract" in state["nodes"]:
            from_node(state, "content-contract")
            return {**identity(state), "stage": stage, "status": state["status"]}
        previous = STAGES[STAGES.index(stage) - 1]
        require(previous in state["nodes"], "stage_order_violation", "前置产物未就绪", 409)
        from_node(state, previous)
        try:
            result = OPERATIONS[stage](state, folder)
        except (Invalid, ValueError, OSError, subprocess.SubprocessError) as error:
            invalid = error if isinstance(error, Invalid) else Invalid(
                f"{stage.replace('-', '_')}_failed",
                f"本地处理未完成：{str(error)[:300]}" if not isinstance(error, subprocess.CalledProcessError)
                else f"本地媒体命令失败：{error.stderr.decode(errors='replace')[-420:].strip()}")
            state["status"] = "blocked"
            state["error"] = {"stage": stage, "code": invalid.code, "message": str(invalid)}
            save_json(path, state)
            raise invalid from (None if invalid is error else error)
        checkpoint(state, stage, result)
        state["status"] = "awaiting_review" if stage == "render" else "running"
        state["error"] = None
        save_json(path, state)
        return {**identity(state), "stage": stage, "status": state["status"]}


def review(payload):
    require(isinstance(payload, dict), "invalid_review", "验收请求必须是 JSON 对象")
    folder = job_folder(payload.get("taskId"))
    decision = payload.get("decision")
    note = clean_text(payload.get("note"), 500)
    require(decision in {"accepted", "rejected"} and (decision != "rejected" or note),
            "invalid_review", "请选择通过，或说明退回原因")
    with job_lock(folder):
        path = folder / "state.json"
        state = read_json(path)
        require("render" in state["nodes"], "review_not_ready", "成片还没有生成", 409)
        artifact = from_node(state, "render")["artifact"]
        require(payload.get("artifactSha256") == artifact["sha256"], "review_artifact_mismatch", "成片已变化，请刷新后重新检查", 409)
        verified(folder, artifact)
        actual = {"decision": decision, "note": note, "artifactSha256": artifact["sha256"]}
        require(state["review"] is None or state["review"] == actual, "review_already_recorded", "当前成片已有人工结论", 409)
        state["review"] = actual
        state["status"] = decision
        save_json(path, state)
    return {**identity(state), "status": decision}
