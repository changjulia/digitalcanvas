"""Regenerate the two importable n8n workflows. No external or community nodes."""
import json
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

OUT = Path(__file__).resolve().parents[1] / "workflows"
HOST = "http://127.0.0.1:8786"


def node(name, kind, version, x, y, parameters=None, **extra):
    return {"id": str(uuid5(NAMESPACE_URL, f"lingshu-video-lab/{name}")), "name": name,
            "type": f"n8n-nodes-base.{kind}", "typeVersion": version, "position": [x, y],
            "parameters": parameters or {}, **extra}


def http(name, route, x, y, body=None):
    params = {"method": "POST" if body else "GET", "url": HOST + route, "options": {"timeout": 200000}}
    if body:
        params.update(sendBody=True, specifyBody="json", jsonBody=body)
    return node(name, "httpRequest", 4.2, x, y, params)


def webhook(name, path, x, y):
    return node(name, "webhook", 2.1, x, y,
                {"httpMethod": "POST", "path": path, "responseMode": "responseNode", "options": {}},
                webhookId=str(uuid5(NAMESPACE_URL, path)))


def respond(name, x, y):
    return node(name, "respondToWebhook", 1.4, x, y, {
        "respondWith": "json", "responseBody": "={{ $json }}",
        "options": {"responseCode": "={{ $json.httpStatus }}"},
    })


def workflow(name, identifier, nodes, connection_list, filename, *, false_routes=()):
    connections = {}
    for path in connection_list:
        for source, target in zip(path[:-1], path[1:], strict=True):
            name_from, name_to = source["name"], target["name"]
            if name_from not in connections:
                connections[name_from] = {"main": [[]]}
            connections[name_from]["main"][0].append({"node": name_to, "type": "main", "index": 0})
    for source, target in false_routes:
        outputs = connections.setdefault(source["name"], {"main": [[]]})["main"]
        outputs.append([{"node":target["name"], "type":"main", "index":0}])
    definition = {"id": identifier, "name": name, "active": False, "nodes": nodes, "connections": connections,
                  "settings": {"executionOrder": "v1", "saveManualExecutions": True}}
    (OUT / filename).write_text(json.dumps(definition, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


manual = node("手动调试", "manualTrigger", 1, 0, 240)
entrance = webhook("门户发起", "video-sop/start", 0, 0)
load_example = http("载入原创带货样例", "/internal/demo", 240, 240)
create = http("01 创建任务并冻结参考", "/internal/create", 480, 0, "={{ JSON.stringify($json.body ?? $json) }}")
ack = respond("返回任务身份", 720, 0)
valid_task = node("已创建任务", "if", 2.2, 960, 0, {"conditions": {
    "options": {"caseSensitive": True, "leftValue": "", "typeValidation": "strict", "version": 2},
    "conditions": [{"id": "has-task-id", "leftValue": "={{ Boolean($json.taskId) }}", "rightValue": "",
                    "operator": {"type": "boolean", "operation": "true", "singleValue": True}}],
    "combinator": "and"}, "options": {}})
stages = [
    ("02 对标分析", "reference-analysis"),
    ("03 绑定参考证据", "source-binding"),
    ("04A 脚本拆解", "script-breakdown"),
    ("04B 新稿与分镜合同", "content-contract"),
    ("05 匹配授权视频", "asset-supply"),
    ("06 物化视频并冻结计划", "materialize"),
    ("07 制作准入", "production-admission"),
    ("08 预算与操作身份", "budget"),
    ("09 配音、字幕与时间线", "voice-captions"),
    ("10 渲染成片并待人工质检", "render"),
]
processors = [http(name, f"/internal/stages/{slug}", 1200 + (i % 5) * 260, 0 if i < 5 else 320,
                   "={{ JSON.stringify({taskId: $json.taskId, runId: $json.runId, jobId: $json.jobId}) }}")
              for i, (name, slug) in enumerate(stages)]
workflow("灵枢 · 短剧带货创作 SOP", "LingshuVideoSop1",
         [entrance, manual, load_example, create, ack, valid_task, *processors],
         [[entrance, create, ack, valid_task, *processors], [manual, load_example, create]], "video-sop.json")

review_entry = webhook("门户提交人工结论", "video-sop/review", 0, 0)
review = http("11 保存人工质检结论", "/internal/review", 260, 0, "={{ JSON.stringify($json.body) }}")
reply = respond("返回审核结果", 520, 0)
workflow("灵枢 · 人工质检与导出", "LingshuVideoReview", [review_entry, review, reply],
         [[review_entry, review, reply]], "video-review.json")


def gate(name, expression, x, y):
    return node(name,"if",2.2,x,y,{"conditions":{"options":{"caseSensitive":True,"leftValue":"",
                "typeValidation":"strict","version":2},"conditions":[{"id":str(uuid5(NAMESPACE_URL,name)),
                "leftValue":expression,"rightValue":"","operator":{"type":"boolean","operation":"true",
                "singleValue":True}}],"combinator":"and"},"options":{}})


post_body = "={{ JSON.stringify($json.body) }}"
task_body = "={{ JSON.stringify({taskId: $json.taskId}) }}"

source_entry = webhook("Codex 主 Agent 接收原片", "creative/analyze", 0, 0)
source_create = http("原片接入 Sub Agent", "/internal/creative/create", 240, 0, post_body)
source_reply = respond("返回项目身份", 480, 0)
source_gate = gate("需要拆解原片", "={{ Boolean($json.execute) }}", 720, 0)
source_analysis = http("拆解与角色场景 Sub Agent", "/internal/creative/analyze", 960, 0, task_body)
analysis_path = [source_entry, source_create, source_reply, source_gate, source_analysis]
workflow("灵枢 · Codex 原片拆解", "LingshuCreativeAnalyze", analysis_path, [analysis_path], "creative-analyze.json")

production_entry = webhook("Codex 主 Agent 发起生成", "creative/produce", 0, 0)
freeze = http("冻结新稿和角色场景", "/internal/creative/start", 240, 0, post_body)
production_reply = respond("返回执行身份", 480, 0)
production_gate = gate("可以启动本轮生成", "={{ Boolean($json.execute) }}", 720, 0)
voice_start = http("配音 Sub Agent 并发准备", "/internal/creative/voice", 960, 0, task_body)
advance_shot = http("Seedance Sub Agent 推进当前镜头", "/internal/creative/advance", 1200, 0, task_body)
continue_work = gate("任务可以继续", "={{ !$json.terminal }}", 1440, 0)
all_ready = gate("镜头及配音均已就绪", "={{ Boolean($json.readyToCompose) }}", 1680, 0)
wait_shot = node("等待当前镜头或配音", "wait", 1.1, 1680, 260, {"resume":"timeInterval","amount":8,"unit":"seconds"})
compose = http("合成 Sub Agent 按时间轴拼接", "/internal/creative/compose", 1920, 0, task_body)
production_path = [production_entry, freeze, production_reply, production_gate, voice_start, advance_shot,
                   continue_work, all_ready, compose]
workflow("灵枢 · Codex 逐镜生成与合成", "LingshuCreativeProduce", [*production_path, wait_shot],
         [production_path, [wait_shot,advance_shot]], "creative-produce.json", false_routes=[(all_ready,wait_shot)])

human_entry = webhook("提交成片人工结论", "creative/review", 0, 0)
human_review = http("记录人工结论", "/internal/creative/review", 260, 0, post_body)
human_reply = respond("返回验收结果", 520, 0)
human_path = [human_entry,human_review,human_reply]
workflow("灵枢 · 复刻成片人工验收", "LingshuCreativeReview", human_path, [human_path], "creative-review.json")
