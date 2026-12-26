"""Standalone ToriiGate image probe. No existing server is reused or stopped."""
import argparse
import base64
from contextlib import contextmanager
import http.client
import io
import json
import math
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import threading
import time

from .torii_setup import HOME, MODEL, VISION, install

SYSTEM = "You are image captioning expert. Describe user's picture according to requested format and instructions."
PROMPT = """# Captioning format:
Use a compact JSON caption. General covers framing, composition, background and lighting.
Describe each visible character separately, including position, pose, gaze, hair, eyes,
clothing and accessories. Use short English descriptions. Omit guesses and hidden details.
Return {"General":"...", "characters":["..."], "image_effects":"linework, shading, effects"}.
Each array element represents exactly one distinct person, ordered from left to right.
Keep all sentences about a person, including posture, in that same string.
Never use a separate element for a body part, pose or action.
Use an empty array for no characters and an empty string for absent effects.
# Characters on picture:
Do not guess character names."""
SCHEMA = {"type": "object", "properties": {
    "General": {"type": "string"},
    "characters": {"type": "array", "items": {"type": "string"}},
    "image_effects": {"type": "string"}},
    "required": ["General", "characters", "image_effects"], "additionalProperties": False}


def image_url(path):
    from PIL import Image, ImageOps
    if path.stat().st_size > 40 * 1024**2:
        raise ValueError("画像は40MBまでです")
    with Image.open(path, formats=("PNG", "JPEG", "WEBP")) as raw:
        if raw.width * raw.height > 40_000_000:
            raise ValueError("画像が大きすぎます")
        im = ImageOps.exif_transpose(raw)
        ratio = min(1, 2048 / max(im.size), math.sqrt(1_000_000 / (im.width * im.height)))
        im.thumbnail(tuple(max(1, int(x * ratio)) for x in im.size), Image.Resampling.LANCZOS)
        out = Image.new("RGB", im.size, "white")
        rgba = im.convert("RGBA")
        out.paste(rgba, mask=rgba.getchannel("A"))
        buf = io.BytesIO()
        out.save(buf, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


def request(port, key, route, payload=None, timeout=2):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        body = json.dumps(payload).encode() if payload is not None else None
        conn.request("POST" if body else "GET", route, body,
                     {"Authorization": "Bearer " + key, "Content-Type": "application/json"})
        response = conn.getresponse()
        if response.status != 200:
            raise RuntimeError(f"llama-server HTTP {response.status}")
        return json.loads(response.read())
    finally:
        conn.close()


@contextmanager
def server(home, context, layers, timeout, *, model=MODEL, projector=VISION, log_name="server.log"):
    exe = home / "bin" / "llama-server.exe"
    for path in [exe, home / model] + ([home / projector] if projector else []):
        if not path.is_file():
            raise FileNotFoundError(f"{path} がありません。--setup を実行してください")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    key = secrets.token_hex(24)
    args = [str(exe), "--host", "127.0.0.1", "--port", str(port), "--api-key", key,
            "-m", str(home / model),
            "-ngl", str(layers), "-c", str(context), "-np", "1", "--jinja",
            "--reasoning-budget", "0"]
    if projector:
        args.extend(["--mmproj", str(home / projector)])
    with (home / log_name).open("wb") as log:
        proc = subprocess.Popen(args, cwd=exe.parent, stdout=log, stderr=subprocess.STDOUT)
        try:
            end = time.monotonic() + timeout
            while time.monotonic() < end:
                if proc.poll() is not None:
                    raise RuntimeError(f"起動失敗。ログを確認してください {log.name}")
                try:
                    if request(port, key, "/health").get("status") == "ok":
                        break
                except (OSError, RuntimeError, http.client.HTTPException):
                    pass
                time.sleep(.4)
            else:
                raise TimeoutError(f"起動タイムアウト {log.name}")
            yield port, key
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()


def caption(port, key, url, timeout, *, schema=SCHEMA, prompt=PROMPT, validator=None):
    payload = {"model": MODEL, "temperature": 0, "max_tokens": 1536,
               "chat_template_kwargs": {"enable_thinking": False},
               "response_format": {"type": "json_schema", "json_schema": {
                   "name": "anime_caption", "strict": True, "schema": schema}},
               "messages": [{"role": "system", "content": SYSTEM},
                            {"role": "user", "content": [
                                {"type": "image_url", "image_url": {"url": url}},
                                {"type": "text", "text": prompt}]}]}
    reply = request(port, key, "/v1/chat/completions", payload, timeout)
    choice = reply["choices"][0]
    if choice["finish_reason"] != "stop":
        raise ValueError("出力が途中で終了しました")
    data = json.loads(choice["message"]["content"])
    (validator or validate_caption)(data)
    return data, reply.get("timings", {}), reply.get("usage", {})


def validate_caption(data):
    if (not isinstance(data, dict) or set(data) != set(SCHEMA["required"])
            or not isinstance(data["General"], str) or not data["General"].strip()
            or not isinstance(data["characters"], list)
            or not all(isinstance(c, str) and c.strip() for c in data["characters"])
            or not isinstance(data["image_effects"], str)):
        raise ValueError("観察結果の形式が不正です")


@contextmanager
def memory_samples():
    samples = []
    stop = threading.Event()

    def sample():
        try:
            value = subprocess.check_output(
                ["nvidia-smi", "-i", "0", "--query-gpu=memory.used", "--format=csv,noheader,nounits"],
                timeout=3, stderr=subprocess.DEVNULL)
            samples.append(int(value.strip()))
        except (OSError, ValueError, subprocess.SubprocessError):
            return False
        return True

    def monitor():
        while not stop.wait(1) and sample():
            pass

    # Take a synchronous baseline before the server starts.
    if not sample():
        yield samples
        return
    worker = threading.Thread(target=monitor, daemon=True)
    worker.start()
    try:
        yield samples
    finally:
        stop.set()
        worker.join(4)


def batch(home, paths, args):
    """One server per batch, one independent request and file per image."""
    batch_id = time.time_ns()
    failures = 0
    with memory_samples() as samples:
        baseline = samples[0] if samples else None
        print("起動前 GPU 0 (MiB):", baseline, flush=True)
        start = time.monotonic()
        with server(home, args.context, args.gpu_layers, args.timeout) as api:
            ready = time.monotonic()
            print(f"起動完了 {ready-start:.2f}s", flush=True)
            for i, path in enumerate(paths, 1):
                print(f"[{i}/{len(paths)}] {path.name}", flush=True)
                try:
                    url = image_url(path)
                    begin = time.monotonic()
                    data, timings, usage = caption(*api, url, args.timeout)
                    elapsed = time.monotonic() - begin
                except (OSError, ValueError, KeyError, IndexError, RuntimeError,
                        http.client.HTTPException) as error:
                    print(f"解析失敗: {error}", file=sys.stderr)
                    failures += 1
                    continue
                report = {"batch_id": str(batch_id), "index": i, "filename": path.name,
                          "caption": data, "model": MODEL, "projector": VISION,
                          "context": args.context, "gpu_layers_requested": args.gpu_layers,
                          "batch_startup_s": round(ready-start, 3), "inference_s": round(elapsed, 3),
                          "timings": timings, "usage": usage}
                dest = home / f"caption-{batch_id}-{i:03d}.json"
                with dest.open("x", encoding="utf-8") as out:
                    json.dump(report, out, ensure_ascii=False, indent=2)
                print(json.dumps(data, ensure_ascii=False, indent=2))
                print(f"{elapsed:.2f}s / {timings.get('predicted_per_second')} tok/s / 保存先 {dest}")
    peak = max(samples, default=None)
    print("バッチ全体", json.dumps({"total_s": round(time.monotonic()-start, 3),
          "gpu0_baseline_mib": baseline, "gpu0_peak_sampled_mib": peak,
          "gpu0_delta_mib": peak-baseline if baseline is not None else None,
          "success": len(paths)-failures, "failed": failures}))
    if failures:
        raise SystemExit(1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("image", nargs="?", type=Path)
    parser.add_argument("--setup", action="store_true")
    picker = parser.add_mutually_exclusive_group()
    picker.add_argument("--pick", action="store_true")
    picker.add_argument("--pick-many", action="store_true")
    parser.add_argument("--home", type=Path, default=HOME)
    parser.add_argument("--context", type=int, default=8192)
    parser.add_argument("--gpu-layers", type=int, default=99)
    parser.add_argument("--timeout", type=int, default=240)
    args = parser.parse_args()
    home = args.home.resolve()
    if args.setup:
        install(home)
        if not (args.pick or args.pick_many or args.image):
            return
    if args.pick or args.pick_many:
        from tkinter import Tk, filedialog
        root = Tk()
        root.withdraw()
        try:
            choose = filedialog.askopenfilenames if args.pick_many else filedialog.askopenfilename
            path = choose(parent=root, title="解析する画像を選択",
                                              filetypes=[("Images", "*.png *.jpg *.jpeg *.webp")])
        finally:
            root.destroy()
        if not path:
            return
        if args.pick_many:
            return batch(home, list(map(Path, path)), args)
        args.image = Path(path)
    if not args.image:
        parser.error("画像パスまたは --pick を指定してください")
    url = image_url(args.image)
    started = time.monotonic()
    with memory_samples() as samples, server(home, args.context, args.gpu_layers, args.timeout) as api:
        ready = time.monotonic()
        data, timings, usage = caption(*api, url, args.timeout)
        done = time.monotonic()
    report = {"caption": data, "model": MODEL, "projector": VISION,
              "context": args.context, "gpu_layers_requested": args.gpu_layers,
              "startup_s": round(ready-started, 3), "inference_s": round(done-ready, 3),
              "total_s": round(time.monotonic()-started, 3),
              "gpu0_peak_sampled_mib": max(samples, default=None), "timings": timings, "usage": usage}
    dest = home / f"caption-{time.time_ns()}.json"
    with dest.open("x", encoding="utf-8") as out:
        json.dump(report, out, ensure_ascii=False, indent=2)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    print("保存先", dest)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
    except (OSError, ValueError, KeyError, RuntimeError, http.client.HTTPException, IndexError) as error:
        sys.exit(f"ToriiGate: {error}")
