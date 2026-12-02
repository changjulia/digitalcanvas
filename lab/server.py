"""Same-origin portal and loopback services consumed by built-in n8n nodes."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
import os
from pathlib import Path
import re
import subprocess
import traceback
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request, urlopen
from uuid import uuid4

from . import creative, demo, media, pipeline

PORT = int(os.getenv("LAB_PORT", "8786"))
N8N = os.getenv("LAB_N8N_URL", "http://127.0.0.1:5679").rstrip("/")
STATIC = pipeline.ROOT / "portal"
MAX_UPLOAD = 250 * 1024 * 1024


def forward(path, body):
    request = Request(f"{N8N}/webhook/{path}", data=pipeline.canonical(body).encode(),
                      headers={"Content-Type": "application/json"})
    try:
        with urlopen(request, timeout=25) as response:
            return response.status, json.load(response)
    except HTTPError as error:
        try:
            detail = json.load(error)
        except (ValueError, OSError):
            detail = {}
        if error.code == 404:
            raise pipeline.Invalid("n8n_workflow_unavailable", "请先导入并启用本地 n8n 工作流", 503) from error
        raise pipeline.Invalid(detail.get("code", "n8n_request_failed"), detail.get("message", "n8n 调用未完成"), error.code) from error
    except (URLError, TimeoutError) as error:
        raise pipeline.Invalid("n8n_unavailable", "本地 n8n 暂时不可用，请检查运行状态", 503) from error


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        self.handle_request(self.get)

    def do_POST(self):
        self.handle_request(self.post)

    def do_HEAD(self):
        self.handle_request(self.get)

    def handle_request(self, callback):
        try:
            origin = self.headers.get("Origin")
            pipeline.require(not origin or origin in {f"http://127.0.0.1:{PORT}", f"http://localhost:{PORT}"},
                             "origin_mismatch", "仅接受本地门户请求", 403)
            callback(urlsplit(self.path))
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except pipeline.Invalid as error:
            # A rejected upload can leave an unread body on the connection.
            self.close_connection = True
            self.send_json(error.status, {"code": error.code, "message": str(error)})
        except (ValueError, UnicodeError):
            self.close_connection = True
            self.send_json(400, {"code": "invalid_request", "message": "无效的请求内容"})
        except Exception:
            traceback.print_exc()
            self.close_connection = True
            self.send_json(500, {"code": "local_server_error", "message": "本地处理服务出错，请查看终端日志"})

    def send_json(self, status, data):
        payload = pipeline.canonical(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(payload)

    def json_body(self):
        length = int(self.headers.get("Content-Length", "0"))
        pipeline.require(0 < length <= 128_000, "invalid_json_size", "请求大小无效", 400)
        return json.loads(self.rfile.read(length))

    def serve_file(self, path, *, download=None):
        size = path.stat().st_size
        start, end = 0, size - 1
        status = 200
        requested = self.headers.get("Range")
        if requested:
            match = re.fullmatch(r"bytes=(\d*)-(\d*)", requested.strip())
            pipeline.require(match and any(match.groups()), "range_invalid", "视频读取区间无效", 416)
            if match[1]:
                start = int(match[1])
                end = min(size - 1, int(match[2])) if match[2] else size - 1
            else:
                start = max(0, size - int(match[2]))
            pipeline.require(start <= end and start < size, "range_invalid", "视频读取区间超出文件", 416)
            status = 206
        self.send_response(status)
        self.send_header("Content-Type", mimetypes.guess_type(path.name)[0] or "application/octet-stream")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        self.send_header("Cache-Control", "no-cache")
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        if download:
            self.send_header("Content-Disposition", f'attachment; filename="{download}"')
        self.end_headers()
        if self.command == "HEAD":
            return
        with path.open("rb") as handle:
            handle.seek(start)
            remaining = end - start + 1
            while remaining:
                data = handle.read(min(remaining, 256 * 1024))
                if not data:
                    break
                self.wfile.write(data)
                remaining -= len(data)

    def get(self, url):
        path = url.path
        if path in {"/", "/app.js", "/styles.css"}:
            return self.serve_file(STATIC / ("index.html" if path == "/" else path[1:]))
        if path in {"/canvas.js", "/canvas.css"}:
            assets = pipeline.ROOT / ".local" / "portal-assets"
            return self.serve_file(pipeline.ancestry(assets, path[1:]))
        if path == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
            return
        if path == "/api/demo":
            return self.send_json(200, demo.brief())
        if path == "/internal/demo":
            return self.send_json(200, {**demo.brief(), "idempotencyKey": uuid4().hex})
        if path == "/health":
            return self.send_json(200, {"status": "ok"})
        if path == "/api/creative":
            return self.send_json(200, creative.list_projects())
        if path == "/api/voice-assets":
            return self.send_json(200, creative.list_voice_assets())
        voice_route = re.fullmatch(r"/api/voice-assets/([a-z0-9-]+)/audio", path)
        if voice_route:
            return self.serve_file(creative.voice_asset_audio(voice_route[1]))
        creative_path = re.fullmatch(r"/api/creative/([^/]+)(?:/media/([A-Za-z0-9-]+))?", path)
        if creative_path:
            task, route = creative_path.groups()
            if not route:
                return self.send_json(200, creative.get(task))
            file = creative.media_path(task, route)
            extension = {"mp4":"mp4", "captions":"srt", "audio":"wav"}.get(route)
            return self.serve_file(file, download=f"lingshu-{task}.{extension}" if extension else None)
        if path == "/api/jobs":
            pipeline.JOBS.mkdir(parents=True, exist_ok=True)
            tasks = sorted(pipeline.JOBS.glob("*/state.json"), key=lambda item: item.stat().st_mtime, reverse=True)
            summaries = []
            for task in tasks[:30]:
                data = pipeline.read_json(task)
                summaries.append({**pipeline.identity(data), "status": data["status"],
                                  "product": data["brief"]["product"], "demo": data["brief"]["demo"]})
            return self.send_json(200, summaries)
        match = re.fullmatch(r"/api/jobs/([^/]+)(?:/(preview|mp4|srt|wav))?", path)
        if match:
            folder = pipeline.job_folder(match[1])
            state = pipeline.read_json(folder / "state.json")
            if not match[2]:
                return self.send_json(200, state)
            pipeline.require("render" in state["nodes"], "artifact_not_ready", "成片还没有生成", 404)
            artifact = pipeline.from_node(state, "render")
            if match[2] == "preview":
                return self.serve_file(pipeline.verified(folder, artifact["artifact"]))
            pipeline.require(state["status"] == "accepted", "review_required", "导出前请通过人工质检", 409)
            key = {"mp4": "artifact", "srt": "captions", "wav": "audio"}[match[2]]
            return self.serve_file(pipeline.verified(folder, artifact[key]), download=f"lingshu-{state['taskId']}.{match[2]}")
        raise pipeline.Invalid("not_found", "页面不存在", 404)

    def upload(self, params):
        name = params.get("name", [""])[0]
        suffix = Path(name).suffix.lower()
        pipeline.require(suffix in pipeline.VIDEO_SUFFIXES, "video_required", "请选择 MP4、MOV、WebM 或 MKV 视频", 400)
        length = int(self.headers.get("Content-Length", "0"))
        pipeline.require(0 < length <= MAX_UPLOAD, "invalid_upload_size", "单个视频需大于 0 且不超过 250 MB", 413)
        folder = pipeline.INPUTS / pipeline.TENANT / "uploads"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{uuid4().hex}{suffix}"
        temporary = path.with_name(f"{path.name}.part")
        try:
            with temporary.open("wb") as handle:
                while length:
                    chunk = self.rfile.read(min(1024 * 1024, length))
                    pipeline.require(chunk, "upload_incomplete", "上传中断，请重新选择视频", 400)
                    handle.write(chunk)
                    length -= len(chunk)
            try:
                duration, _, _ = media.inspect_video(temporary)
            except (ValueError, OSError, subprocess.SubprocessError) as error:
                raise pipeline.Invalid("video_unreadable", "视频无法读取，请换一个有效文件") from error
            sha = media.file_hash(temporary)
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
        return self.send_json(201, {"file": f"uploads/{path.name}", "name": Path(name).name,
                                    "sha256": sha, "durationSeconds": round(duration, 2)})

    def post(self, url):
        path = url.path
        if path == "/api/uploads":
            return self.upload(parse_qs(url.query))
        product_path = re.fullmatch(r"/api/creative/([^/]+)/product-image", path)
        visual_path = re.fullmatch(r"/api/creative/([^/]+)/visual-asset/(background|turnaround)", path)
        if product_path or visual_path:
            length = int(self.headers.get("Content-Length", "0"))
            code_prefix, label = ("product_image", "商品图") if product_path else ("visual_asset", "参考图")
            pipeline.require(0 < length <= 10 * 1024 * 1024, f"{code_prefix}_size", f"{label}须小于 10 MB", 413)
            query = parse_qs(url.query)
            name = query.get("name", [""])[0]
            data = self.rfile.read(length)
            pipeline.require(len(data) == length, f"{code_prefix}_incomplete", f"{label}上传不完整", 400)
            result = (creative.save_product_image(product_path[1], data, name) if product_path else
                      creative.save_visual_asset(visual_path[1], data, name, visual_path[2],
                                                 query.get("origin", ["upload"])[0]))
            return self.send_json(201, result)
        body = self.json_body()
        if path == "/api/creative":
            status, result = forward("creative/analyze", body)
            return self.send_json(status,result)
        creative_path = re.fullmatch(r"/api/creative/([^/]+)/(analysis|draft|audio-plan|produce|review)", path)
        if creative_path:
            task, action = creative_path.groups()
            if action == "draft":
                return self.send_json(200, creative.save_draft(task,body))
            if action == "analysis":
                return self.send_json(200, creative.submit_analysis(task,body))
            if action == "audio-plan":
                return self.send_json(200, creative.prepare_audio(task,body))
            pipeline.require(isinstance(body, dict), "invalid_creative_request", "请求必须是 JSON 对象", 400)
            status, result = forward(f"creative/{action}", {**body,"taskId":task})
            return self.send_json(status,result)
        if path.startswith("/internal/creative/"):
            return self.creative_stage(path.rsplit("/",1)[-1],body)
        if path == "/internal/create":
            try:
                data = pipeline.create(body)
            except pipeline.Invalid as error:
                # Relay preflight errors through the normal Respond to Webhook node.
                return self.send_json(200, {"code": error.code, "message": str(error), "httpStatus": error.status})
            return self.send_json(200, {**data, "httpStatus": 202})
        if path == "/internal/review":
            try:
                return self.send_json(200, {**pipeline.review(body), "httpStatus": 200})
            except pipeline.Invalid as error:
                return self.send_json(200, {"code": error.code, "message": str(error), "httpStatus": error.status})
        if path.startswith("/internal/stages/"):
            return self.send_json(200, pipeline.run_stage(path.rsplit("/", 1)[-1], body))
        if path in {"/api/jobs", "/api/review"}:
            status, result = forward("video-sop/start" if path == "/api/jobs" else "video-sop/review", body)
            return self.send_json(status, result)
        raise pipeline.Invalid("not_found", "接口不存在", 404)

    def creative_stage(self, stage, body):
        result = None
        task = body.get("taskId") if isinstance(body,dict) else None
        status = 200
        commands = {"analyze":creative.analyze, "voice":creative.start_voice,
                    "advance":creative.advance, "compose":creative.compose}
        if stage in commands:
            return self.send_json(200, commands[stage](task))
        try:
            if stage == "create":
                result = creative.create(body)
                status = 202
                result["execute"] = result["status"] == "analyzing"
            elif stage == "start":
                result = creative.start(task,body)
                status = 202
            elif stage == "review":
                result = creative.review(task,body)
            else:
                raise pipeline.Invalid("creative_stage_unknown", "创作节点不存在",404)
        except pipeline.Invalid as error:
            result = {"code":error.code,"message":str(error),"execute":False}
            status = error.status
        return self.send_json(200,{**result,"httpStatus":status})


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
