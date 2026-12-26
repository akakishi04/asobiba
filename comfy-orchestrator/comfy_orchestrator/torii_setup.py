"""Provision a private Windows CUDA runtime and ToriiGate weights on demand."""
import hashlib
import json
from pathlib import Path
import re
import shutil
import tempfile
import urllib.request
import zipfile

MODEL = "ToriiGate-0.5.Q6_K.gguf"
VISION = "ToriiGate-0.5.mmproj-f16.gguf"
REPO = "mradermacher/ToriiGate-0.5-GGUF"
HOME = Path(__file__).resolve().parents[1] / ".cache" / "torii"


def metadata(url):
    with urllib.request.urlopen(url, timeout=45) as response:
        return json.load(response)


def download(url, dest, expected):
    if not re.fullmatch("[a-f0-9]{64}", expected):
        raise ValueError(f"Missing SHA256 for {dest.name}")
    if dest.is_file():
        with dest.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() == expected:
                return
        raise ValueError(f"Existing file differs, move it aside first: {dest}")
    print(f"Downloading {dest.name}", flush=True)
    digest = hashlib.sha256()
    with tempfile.TemporaryDirectory(dir=dest.parent) as folder:
        tmp = Path(folder) / "download"
        with urllib.request.urlopen(url, timeout=180) as source, tmp.open("wb") as out:
            while block := source.read(4 << 20):
                out.write(block)
                digest.update(block)
        if digest.hexdigest() != expected:
            raise ValueError(f"SHA256 mismatch: {dest.name}")
        tmp.rename(dest)


def install(home=HOME):
    home.mkdir(parents=True, exist_ok=True)
    lock = home / "versions.json"
    if not lock.exists():
        release = metadata("https://api.github.com/repos/ggml-org/llama.cpp/releases/latest")
        tag = release["tag_name"]
        if not re.fullmatch(r"b[0-9]+", tag):
            raise ValueError("Unexpected llama.cpp release")
        assets = {a["name"]: a for a in release["assets"]}
        suffix = "-bin-win-cuda-12.4-x64.zip"
        archives = {}
        for name in (f"llama-{tag}" + suffix, "cudart-llama" + suffix):
            archives[name] = assets[name]["digest"].removeprefix("sha256:")
        info = metadata(f"https://huggingface.co/api/models/{REPO}?blobs=true")
        weights = {f["rfilename"]: f["lfs"]["sha256"] for f in info["siblings"]
                   if f["rfilename"] in (MODEL, VISION)}
        if set(weights) != {MODEL, VISION}:
            raise ValueError("Model metadata unavailable")
        with lock.open("x", encoding="utf-8") as out:
            json.dump(dict(tag=tag, revision=info["sha"], archives=archives, weights=weights), out, indent=2)
    spec = json.loads(lock.read_text(encoding="utf-8"))
    tag = spec["tag"]
    print("llama.cpp", tag, "ToriiGate", spec["revision"])
    runtime = home / "bin"
    if not runtime.exists():
        with tempfile.TemporaryDirectory(dir=home) as folder:
            target = Path(folder) / "bin"
            target.mkdir()
            for name, sha in spec["archives"].items():
                if Path(name).name != name or not name.endswith(".zip"):
                    raise ValueError("Invalid archive name")
                archive = Path(folder) / name
                download(f"https://github.com/ggml-org/llama.cpp/releases/download/{tag}/{name}", archive, sha)
                with zipfile.ZipFile(archive) as z:
                    for item in z.infolist():
                        leaf = Path(item.filename).name
                        if leaf == "llama-server.exe" or leaf.lower().endswith(".dll"):
                            with z.open(item) as src, (target / leaf).open("wb") as dst:
                                shutil.copyfileobj(src, dst)
            if not (target / "llama-server.exe").exists() or not list(target.glob("cudart*.dll")):
                raise ValueError("CUDA runtime incomplete")
            target.rename(runtime)
    for name in (MODEL, VISION):
        download(f"https://huggingface.co/{REPO}/resolve/{spec['revision']}/{name}",
                 home / name, spec["weights"][name])
