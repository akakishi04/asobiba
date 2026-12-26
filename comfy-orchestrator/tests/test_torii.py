import base64
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
import zipfile

from PIL import Image
from comfy_orchestrator import torii as t, torii_setup as setup


class ToriiTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)

    def test_image(self):
        path = self.home / "ref.png"
        Image.new("RGBA", (2000, 1000)).save(path)
        with Image.open(io.BytesIO(base64.b64decode(t.image_url(path).split(",")[1]))) as img:
            self.assertLessEqual(img.width * img.height, 1_000_000)
            self.assertEqual(img.getpixel((0, 0)), (255, 255, 255))

    def test_caption(self):
        data = {"General": "sky", "characters": [], "image_effects": ""}
        choice = {"finish_reason": "stop", "message": {"content": json.dumps(data)}}
        with patch.object(t, "request", return_value={"choices": [choice]}) as call:
            self.assertEqual(t.caption(123, "a", "url", 10)[0], data)
            self.assertEqual(call.call_args.args[2], "/v1/chat/completions")
            choice["finish_reason"] = "length"
            with self.assertRaises(ValueError):
                t.caption(123, "a", "url", 10)
            choice["finish_reason"] = "stop"
            choice["message"]["content"] = "{}"
            with self.assertRaises(ValueError):
                t.caption(123, "a", "url", 10)

    def test_interrupt_cleanup(self):
        (self.home / "bin").mkdir()
        for name in ("bin/llama-server.exe", t.MODEL, t.VISION):
            (self.home / name).touch()
        proc = Mock()
        proc.poll.return_value = None
        with patch.object(t.subprocess, "Popen", return_value=proc) as launch, \
                patch.object(t, "request", return_value={"status": "ok"}):
            with self.assertRaises(KeyboardInterrupt):
                with t.server(self.home, 8192, 99, 10):
                    raise KeyboardInterrupt()
            self.assertIn("127.0.0.1", launch.call_args.args[0])
            proc.terminate.assert_called_once()
            proc.wait.assert_called_once()

    def test_bad_digest(self):
        with patch.object(setup.urllib.request, "urlopen", return_value=io.BytesIO(b"partial")):
            with self.assertRaises(ValueError):
                setup.download("url", self.home / t.MODEL, "0"*64)
        self.assertFalse(list(self.home.iterdir()))

    def test_install_and_reuse(self):
        files = {t.MODEL: b"model", t.VISION: b"vision"}
        for prefix, name in (("llama-b123", "llama-server.exe"), ("cudart-llama", "cudart64_12.dll")):
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as z:
                z.writestr("nested/" + name, b"fixture")
            files[prefix + "-bin-win-cuda-12.4-x64.zip"] = buf.getvalue()
        sums = {k: hashlib.sha256(v).hexdigest() for k, v in files.items()}
        release = {"tag_name": "b123", "assets": [
            {"name": k, "digest": "sha256:" + v} for k, v in sums.items() if k.endswith(".zip")]}
        hf = {"sha": "abc", "siblings": [
            {"rfilename": k, "lfs": {"sha256": sums[k]}} for k in (t.MODEL, t.VISION)]}

        def fetch(url, timeout):
            return io.BytesIO(files[url.split("/")[-1]])

        with patch.object(setup, "metadata", side_effect=[release, hf]), \
                patch.object(setup.urllib.request, "urlopen", side_effect=fetch) as network:
            setup.install(self.home)
            setup.install(self.home)
            self.assertEqual(network.call_count, 4)
        self.assertTrue((self.home / "bin/llama-server.exe").is_file())

    def test_cli_offline(self):
        from contextlib import nullcontext
        import sys
        path = self.home / "image.png"
        Image.new("RGB", (10, 10)).save(path)
        data = {"General": "room", "characters": ["blue hair"], "image_effects": ""}
        response = {"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(data)}}]}
        with patch.object(sys, "argv", ["torii", "--home", str(self.home), str(path)]), \
                patch.object(t, "server", return_value=nullcontext((123, "token"))), \
                patch.object(t, "memory_samples", return_value=nullcontext([2, 3])), \
                patch.object(t, "request", return_value=response), patch("builtins.print"):
            t.main()
        report = json.loads(next(self.home.glob("caption-*.json")).read_text(encoding="utf-8"))
        self.assertEqual(report["caption"], data)
        self.assertEqual(report["gpu0_peak_sampled_mib"], 3)
        self.assertNotIn("base64", str(report))

    def build(self):
        return {"tag_name": "b13718", "prerelease": True, "assets": [
            {"name": prefix + "-bin-win-cuda-12.4-x64.zip", "digest": "sha256:" + "a"*64}
            for prefix in ("llama-b13718", "cudart-llama")]}

    def test_stable_release_points_to_build(self):
        data = b"b13718\n"
        stable = {"tag_name": "v1.2.0", "assets": [
            {"name": "nightly-tag.txt", "digest": "sha256:" + hashlib.sha256(data).hexdigest()}]}
        with patch.object(setup, "metadata", side_effect=[stable, self.build()]) as api, \
                patch.object(setup.urllib.request, "urlopen", return_value=io.BytesIO(data)):
            tag, archives = setup.select_build()
        self.assertEqual(tag, "b13718")
        self.assertEqual(len(archives), 2)
        api.assert_called_with(setup.RELEASES + "/tags/b13718")

    def test_skip_incomplete_build(self):
        broken = self.build()
        broken["assets"][1]["digest"] = None
        with patch.object(setup, "metadata", side_effect=[{"tag_name": "v1.2.0"},
                          [broken, self.build()]]):
            self.assertEqual(setup.select_build()[0], "b13718")

    def test_no_complete_pair_no_lock(self):
        with patch.object(setup, "metadata", side_effect=[{"tag_name": "v1.2.0"}, []]):
            with self.assertRaisesRegex(ValueError, "CUDA"):
                setup.install(self.home)
        self.assertFalse((self.home / "versions.json").exists())

    def test_batch_reuses_server_and_preserves_successes(self):
        from contextlib import nullcontext
        from types import SimpleNamespace
        args = SimpleNamespace(context=8192, gpu_layers=99, timeout=10)
        paths = [Path("a.png"), Path("b.png"), Path("c.png")]
        with patch.object(t, "server", return_value=nullcontext((123, "key"))) as start, \
                patch.object(t, "memory_samples", return_value=nullcontext([80, 100])), \
                patch.object(t, "caption", return_value=({"characters": []}, {}, {})) as infer, \
                patch.object(t, "image_url", side_effect=["first", ValueError("bad"), "last"]), \
                patch("builtins.print"), self.assertRaises(SystemExit) as result:
            t.batch(self.home, paths, args)
        self.assertEqual(result.exception.code, 1)
        start.assert_called_once()
        self.assertEqual(infer.call_count, 2)
        files = sorted(self.home.glob("caption-*.json"))
        self.assertEqual([json.loads(p.read_text(encoding="utf-8"))["index"] for p in files], [1, 3])
