"""Regression tests for the opening frame, serial Seedance jobs, and review gate."""
import base64
from email.message import Message
from io import BytesIO
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
import wave

from PIL import Image

from lab import creative, creative_media, media, pipeline, seedance


class CreativeFlow(unittest.TestCase):
    def test_seedance_captures_ark_request_id_on_input_rejection(self):
        headers = Message()
        headers["X-Request-Id"] = "header-request-123"
        body = BytesIO(json.dumps({"error": {"code": "InputAudioSensitiveContentDetected",
            "message": "The request failed because the input audio may contain sensitive information.Request ID: body-request-456."}}).encode())
        rejection = HTTPError(seedance.BASE + seedance.TASKS, 400, "Bad Request", headers, body)
        with patch.object(seedance.OPENER, "open", side_effect=rejection), \
             self.assertRaises(seedance.SeedanceError) as result:
            seedance.request(seedance.BASE, "fixture-key", seedance.TASKS, {})
        self.assertEqual(result.exception.request_id, "body-request-456")
        self.assertEqual(creative._error(result.exception, "seedance-s01")["requestId"], "body-request-456")

    def test_audio_first_mode_reuses_frozen_recording_and_unlocks_opening_frame(self):
        task = "creative_" + "1" * 24
        with TemporaryDirectory() as run, patch.object(creative, "PROJECTS", Path(run).resolve()), \
             patch.object(creative, "_tts_key", return_value="fixture-voice-key"), \
             patch.object(seedance, "credentials", return_value=("fixture-video-key", seedance.BASE)):
            folder = Path(run).resolve() / task
            folder.mkdir()
            first = folder / "first.png"
            Image.new("RGB", (360, 640), "red").save(first)
            clip = folder / "fixture.mp4"
            media.ffmpeg("-f", "lavfi", "-i", "color=c=blue:s=360x640:r=30:d=8",
                         "-c:v", "libx264", "-pix_fmt", "yuv420p", clip)
            creative._save(folder, {"taskId":task, "status":"draft", "shots":[], "reference":{
                "firstFrame":"first.png", "firstFrameSha256":media.file_hash(first),
                "width":360, "height":640, "sceneFrame":"first.png", "characterFrame":"first.png",
            }})
            draft = creative.save_draft(task, {"product":"测试商品", "sellingPoints":["测试卖点"],
                "voiceChoice":"volc:zh_female_vv_uranus_bigtts","videoMode":"audio_reference",
                "shots":[{"dialogue":"开场。","durationSeconds":1,"prompt":"测试镜头"}]})["draft"]
            line = folder / "line.pcm"
            line.write_bytes(b"\x01\x02" * (creative_media.SAMPLE_RATE * 13))
            with patch.object(creative_media, "prepare_voice", return_value={"mode":"doubao","lines":[line]}) as tts:
                ready = creative.prepare_audio(task, {"draftHash":draft["hash"]})
                self.assertEqual(ready["audioPlan"]["durationSeconds"], 6.7)
                self.assertAlmostEqual(ready["audioPlan"]["timings"][0]["speechEndSeconds"]
                                       - ready["audioPlan"]["timings"][0]["speechStartSeconds"], 6.5)
                self.assertEqual(creative.prepare_audio(task, {"draftHash":ready["draft"]["hash"]}), ready)
                with self.assertRaisesRegex(pipeline.Invalid, "纯场景背景"):
                    creative.start(task, {"authorized":True})
                with self.assertRaisesRegex(pipeline.Invalid, "独立图片"):
                    creative.save_visual_asset(task, first.read_bytes(), "original.png", "background")
                for role, color in (("background", "gray"), ("turnaround", "orange")):
                    asset = BytesIO()
                    Image.new("RGB", (360, 640), color).save(asset, format="PNG")
                    creative.save_visual_asset(task, asset.getvalue(), role + ".png", role, "generated_reference")
                first.unlink()
                self.assertTrue(creative.start(task, {"authorized":True, "firstShotOnly":True})["execute"])
                creative.start_voice(task)
                state = creative._read(folder)
                payload = creative._shot_payload(folder, state, 0)
                self.assertEqual([item["role"] for item in payload["content"][1:]],
                                 ["reference_image", "reference_image", "reference_audio"])
                self.assertIn("同一角色的正面、侧面和背面", payload["content"][0]["text"])
                for item, role in zip(payload["content"][1:3], ("background", "turnaround"), strict=True):
                    image = base64.b64decode(item["image_url"]["url"].split(",", 1)[1])
                    self.assertEqual(image, creative.media_path(task, role).read_bytes())
                self.assertTrue(payload["generate_audio"])
                self.assertEqual(payload["duration"], 7)
                timing, = state["audioPlan"]["timings"]
                reference = folder / state["audioPlan"]["folder"] / timing["referenceAudio"]
                with wave.open(str(reference), "rb") as wav:
                    self.assertEqual(wav.getnframes() / wav.getframerate(), 6.7)
                with patch.object(seedance, "create", return_value=("fixture-audio-1", "fixture-request-1")), \
                     patch.object(seedance, "status", return_value={"status":"succeeded", "content":{"video_url":"fixture"}}), \
                     patch.object(seedance, "download", side_effect=lambda _, target: shutil.copyfile(clip, target)):
                    creative.advance(task)
                    creative.advance(task)
                self.assertTrue(creative.advance(task)["terminal"])
                paused = creative.get(task)
                self.assertEqual(paused["status"], "awaiting_first_shot")
                self.assertEqual(paused["shots"][0]["providerRequestId"], "fixture-request-1")
                review_clip = creative.media_path(task, "shot-" + paused["shots"][0]["id"])
                self.assertTrue(any(stream["codec_type"] == "audio" for stream in media.probe(review_clip)["streams"]))
                self.assertTrue(creative.start(task, {"authorized":True, "approveFirstShot":paused["firstShotRevision"]})["execute"])
                self.assertTrue(creative.advance(task)["readyToCompose"])
                self.assertEqual(creative.compose(task)["status"], "awaiting_review")
                self.assertEqual(tts.call_count, 1)
            final = creative._read(folder)
            self.assertFalse(final["artifact"]["firstFramePixelMatch"])
            master = folder / final["production"]["folder"] / final["artifact"]["mp4"]
            self.assertEqual(creative_media._first_pixels(master), creative_media._first_pixels(clip))

    def test_cloned_speaker_uses_its_dedicated_resource_and_delivery(self):
        speaker = "S_TestVoice42"
        self.assertEqual(creative_media.voice_settings(f"volc:{speaker}", "test-key"), ("doubao", speaker))
        with self.assertRaisesRegex(ValueError, "API Key"):
            creative_media.voice_settings(f"volc:{speaker}", None)
        self.assertEqual(creative_media.voice_settings("seedance_native", None), ("seedance_native", None))
        with patch.object(creative_media, "urlopen", return_value=BytesIO(
            b'data: {"code": 0, "data": "AQI="}\n\ndata: {"code": 20000000}\n\n'
        )) as send:
            pcm = creative_media._doubao_pcm("等等我！", "说得短促一点。", speaker, "test-key")
        self.assertEqual(pcm, b"\x01\x02")
        request = send.call_args.args[0]
        self.assertEqual(request.get_header("X-api-resource-id"), "seed-icl-2.0")
        params = json.loads(request.data)["req_params"]
        self.assertEqual(params["model"], "seed-tts-2.0-expressive")
        self.assertEqual(params["speaker"], speaker)
        self.assertEqual(params["text"], "等等我！")
        self.assertEqual(json.loads(params["additions"])["context_texts"], ["说得短促一点。"])

    def test_cloned_speaker_sends_a_quiet_performance_as_audio_parameters(self):
        performance = {"style":"小声委屈地嘀咕", "loudnessRate":-40}
        with patch.object(creative_media, "urlopen", return_value=BytesIO(
            b'data: {"code": 20000000, "data": "AQI="}\n\n'
        )) as send:
            creative_media._doubao_pcm("外面好安静。", "用气声自言自语。", "S_TestVoice42", "test-key",
                                      performance=performance)
        params = json.loads(send.call_args.args[0].data)["req_params"]
        self.assertEqual(params["audio_params"]["loudness_rate"], -40)
        self.assertEqual(params["text"], "<cot text=小声委屈地嘀咕>外面好安静。</cot>")
        self.assertTrue(json.loads(params["additions"])["use_tag_parser"])

    def test_saved_dialogue_updates_only_its_shot_and_records_the_edit(self):
        task = "creative_" + "0" * 24
        with TemporaryDirectory() as run, patch.object(creative, "PROJECTS", Path(run)):
            folder = Path(run) / task
            folder.mkdir()
            creative._save(folder, {"taskId":task, "status":"draft", "reference":{"name":"local.mp4"}})
            brief = {"product":"测试商品", "sellingPoints":["测试卖点"]}
            shots = [
                {"durationSeconds":2, "prompt":"开场动作", "dialogue":"开始了。", "delivery":"平静说话"},
                {"durationSeconds":2, "prompt":"低头看一眼", "dialogue":"刷子呢？", "delivery":"同一位中文青年男声，短促疑惑。"},
                {"durationSeconds":2, "prompt":"抬头", "dialogue":"好吧。", "delivery":"轻声应答"},
            ]
            original = creative.save_draft(task, {**brief, "shots":shots})["draft"]
            first, second, third = original["shots"]
            line = "等等我！……算了。"
            revised = creative.save_draft(task, {**brief, "draftHash":original["hash"],
                "shots":[first, third, {**second, "dialogue":line}]})["draft"]
            self.assertEqual(revised["shots"][0], first)
            self.assertEqual(revised["shots"][1]["delivery"], third["delivery"])
            updated = revised["shots"][2]
            self.assertEqual(updated["dialogue"], line)
            self.assertTrue(updated["delivery"].startswith("同一位中文青年男声。"))
            self.assertIn("停一拍", updated["delivery"])
            changes = revised["dialogueEdits"][0]["changes"]
            self.assertEqual(changes, [{
                "shotNumber":3,
                "before":{"dialogue":second["dialogue"], "delivery":second["delivery"]},
                "after":{"dialogue":line, "delivery":updated["delivery"]},
            }])
            with self.assertRaises(pipeline.Invalid):
                creative.save_draft(task, {**brief, "draftHash":original["hash"], "shots":original["shots"]})
            unchanged = creative.save_draft(task, {**brief, "draftHash":revised["hash"],
                "shots":revised["shots"]})["draft"]
            self.assertEqual(unchanged["dialogueEdits"], revised["dialogueEdits"])

    def test_two_shots_rejoin_in_order_and_first_frame_is_exact(self):
        with TemporaryDirectory() as run:
            root = Path(run).resolve()
            assets = root / "input" / "local"
            assets.mkdir(parents=True)
            reference = assets / "original.mp4"
            media.ffmpeg("-f", "lavfi", "-i", "color=c=blue:s=360x640:r=30:d=4",
                         "-c:v", "libx264", "-pix_fmt", "yuv420p", reference)
            jobs = []
            downloads = []
            provider_counts = {}

            def create_shot(payload):
                jobs.append(payload)
                return f"fixture-{len(jobs)}", None

            def poll(task_id):
                provider_counts[task_id] = provider_counts.get(task_id, 0) + 1
                if provider_counts[task_id] == 1:
                    return {"status":"running"}
                return {"status":"succeeded", "content":{"video_url":f"https://sample.volces.com/{task_id}.mp4"}}

            def download(url, path):
                downloads.append(url)
                shutil.copyfile(reference, path)

            with patch.object(creative, "PROJECTS",root / "projects"), patch.object(pipeline,"INPUTS",root / "input"), \
                 patch.object(seedance,"credentials",return_value=("fixture-key",seedance.BASE)), \
                 patch("lab.reference.analyze_reference",side_effect=lambda result, *_, **__:result), \
                 patch.object(seedance,"create",side_effect=create_shot), patch.object(seedance,"status",side_effect=poll), \
                 patch.object(seedance,"download",side_effect=download):
                task = creative.create({"referenceFile":"original.mp4", "idempotencyKey":"fixture"})["taskId"]
                self.assertEqual(creative.analyze(task)["status"],"draft")
                prepared = creative._read(creative._folder(task))
                self.assertTrue(prepared["reference"]["characterNeedsConfirmation"])
                paragraphs = creative.get(task)["analysisShots"]
                self.assertLessEqual(max(item["endSeconds"]-item["startSeconds"] for item in paragraphs),5)
                self.assertNotIn("downloadUrl", creative.get(task).get("artifact",{}))
                product = BytesIO()
                Image.new("RGB", (360, 360), "yellow").save(product, format="JPEG")
                creative.save_product_image(task, product.getvalue(), "product.jpg")
                self.assertEqual(creative.media_path(task, "product").read_bytes(), product.getvalue())
                with self.assertRaises(pipeline.Invalid):
                    creative._validate_shots([{"durationSeconds":1.2,"prompt":"开场","useProductReference":True}])
                creative.save_draft(task,{"product":"测试商品","sellingPoints":["测试卖点"],
                    "characterBox":{"x":0.12,"y":0.15,"width":0.3,"height":0.4},
                    "shots":[{"durationSeconds":1.2,"prompt":"开场动作"},
                             {"durationSeconds":1.7,"prompt":"同一场景的下一镜","useProductReference":True}]})
                creative.start(task,{"authorized":True,"firstShotOnly":True})
                creative.start_voice(task)
                self.assertFalse(creative.advance(task)["readyToCompose"])
                self.assertFalse(creative.advance(task)["readyToCompose"])
                self.assertEqual(len(jobs),1)
                self.assertFalse(creative.advance(task)["readyToCompose"])
                self.assertEqual(len(downloads),1)
                self.assertTrue(creative.advance(task)["terminal"])
                paused = creative.get(task)
                self.assertEqual(paused["status"],"awaiting_first_shot")
                self.assertTrue(creative.advance(task)["terminal"])
                self.assertEqual(len(jobs),1)
                with self.assertRaisesRegex(pipeline.Invalid,"确认当前版本"):
                    creative.start(task,{"authorized":True})
                with self.assertRaisesRegex(pipeline.Invalid,"确认当前版本"):
                    creative.start(task,{"authorized":True,"approveFirstShot":"stale-review"})
                creative.start(task,{"authorized":True,"approveFirstShot":paused["firstShotRevision"]})
                self.assertFalse(creative.advance(task)["readyToCompose"])
                self.assertEqual(len(jobs),2)
                self.assertEqual([item["role"] for item in jobs[0]["content"][1:]],["first_frame"])
                self.assertEqual([item["role"] for item in jobs[1]["content"][1:]],["reference_image"]*3)
                first_bytes = base64.b64decode(jobs[0]["content"][1]["image_url"]["url"].split(",",1)[1])
                self.assertEqual(first_bytes, (creative._folder(task)/prepared["reference"]["firstFrame"]).read_bytes())
                self.assertNotEqual(jobs[1]["content"][1]["image_url"]["url"],jobs[1]["content"][2]["image_url"]["url"])
                self.assertTrue(jobs[1]["content"][3]["image_url"]["url"].startswith("data:image/jpeg;base64,"))
                self.assertFalse(creative.advance(task)["readyToCompose"])
                self.assertFalse(creative.advance(task)["readyToCompose"])
                self.assertTrue(creative.advance(task)["readyToCompose"])
                self.assertEqual(creative.compose(task)["status"],"awaiting_review")
                self.assertTrue(creative.get(task)["artifact"]["firstFramePixelMatch"])
                self.assertNotIn("downloadUrl",creative.get(task)["artifact"])
                sha = creative.get(task)["artifact"]["artifactSha256"]
                with self.assertRaises(pipeline.Invalid):
                    creative.review(task,{"decision":"accepted","artifactSha256":"stale"})
                self.assertEqual(creative.review(task,{"decision":"accepted","artifactSha256":sha})["status"],"accepted")
                self.assertTrue(creative.media_path(task,"mp4").is_file())


if __name__ == "__main__":
    unittest.main()
