"""Focused regressions for persisted reference evidence."""
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from lab import media, reference


class ReferenceTest(unittest.TestCase):
    def test_local_urls_fail_before_media_download(self):
        with tempfile.TemporaryDirectory() as directory:
            for url in ("http://127.0.0.1/reference.mp4", "https://[::1]/ref.mp4"):
                with self.subTest(url=url), self.assertRaises(reference.ReferenceError) as error:
                    reference.ingest_reference(Path(directory), None, url)
                self.assertEqual(error.exception.code, "reference_not_public")

    def test_shots_partition_time_without_exceeding_five_seconds(self):
        shots = reference._segments(12_001, [7_111])
        self.assertEqual(shots[0]["startSeconds"], 0)
        self.assertEqual(shots[-1]["endSeconds"], 12.001)
        self.assertEqual([shot["endSeconds"] for shot in shots[:-1]], [shot["startSeconds"] for shot in shots[1:]])
        self.assertTrue(all(round((shot["endSeconds"] - shot["startSeconds"]) * 1000) <= 5000 for shot in shots))
        self.assertIn(7.111, [shot["endSeconds"] for shot in shots])

    def test_semantic_report_keeps_authoritative_timestamps(self):
        prepared = {"analysisShots": reference._segments(1000, [])}
        fields = {key: label for key, label in reference.ANALYSIS_ELEMENTS}
        report = {"shots": [{"id": "ref-1", "elements": fields, "dialogue": "好奇看一眼。", "startSeconds": 0.5}]}
        result = reference.merge_analysis(prepared, report)
        self.assertEqual(result["analysisShots"][0]["startSeconds"], 0)
        self.assertTrue(result["analysisText"].startswith("00:00.000–00:01.000 "))
        self.assertTrue(all(label in result["analysisText"] for label in fields.values()))
        del fields["camera"]
        with self.assertRaises(reference.ReferenceError):
            reference.merge_analysis(prepared, report)

    @unittest.skipUnless(shutil.which(os.getenv("FFMPEG", "ffmpeg")) and shutil.which(os.getenv("FFPROBE", "ffprobe")),
                         "requires FFmpeg and FFprobe")
    def test_scene_and_character_assets_derive_from_unscaled_first_frame(self):
        from PIL import Image
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            original = folder / "original.mp4"
            media.ffmpeg("-f", "lavfi", "-i", "color=red:size=64x48:rate=8:duration=1", "-pix_fmt", "yuv420p", original)
            source = reference.ingest_reference(folder / "project", original, "")
            prepared = reference.prepare_reference(source, source.parent)
            assets = reference.prepare_reference_assets(source.parent, prepared, [0.25, 0.25, 0.75, 0.75])
            frame = source.parent / prepared["firstFrame"]
            self.assertEqual(assets["sceneImageSha256"], media.file_hash(frame))
            self.assertEqual(assets["sceneImage"], prepared["firstFrame"])
            with Image.open(frame) as image, Image.open(source.parent / assets["characterImage"]) as crop:
                self.assertEqual(image.size, (64, 48))
                self.assertEqual(image.crop((16, 12, 48, 36)).tobytes(), crop.tobytes())
            with patch.dict(os.environ, {"LAB_ARK_ANALYSIS_MODEL": ""}):
                self.assertEqual(reference.analyze_reference(prepared, source.parent, api_key=None), prepared)


if __name__ == "__main__":
    unittest.main()
