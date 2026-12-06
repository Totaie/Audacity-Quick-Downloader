"""The Latents tab: songs into latents, latents back into songs.

A latent is what an audio autoencoder squeezes a song into: a short list of
numbers per moment, that its decoder turns back into sound. The heavy work
runs in latent_worker.py with the separation engine's Python (it already has
PyTorch, on the GPU where there is one), the way separations do; this module
starts it, relays its progress, and can stop it. One worker runs a whole job
(every song of a playlist), so PyTorch and the model load once.

Three models, from faithful to inventive:

* Descript codec (DAC 44.1 kHz, MIT): 9 code numbers per channel 86 times a
  second, about 15 kbps for stereo. Closest to the original by far.
* ACE-Step VAE (ACE-Step 1.5's music VAE, MIT): 64 numbers 25 times a
  second, 48 kHz stereo. The latent space music generators work in.
* Music2Latent (Sony CSL, CC BY-NC 4.0): 64 numbers per channel about 11
  times a second. Its decoder re-creates the song rather than rebuilding it.

Measured on the same 15 s clip (waveform SNR, higher is closer): DAC 14 dB,
ACE-Step 5 dB, Music2Latent 1 dB.

The tab is optional (Settings: "Latents tab"); nothing here runs, and nothing
is added to the engine, until it is used.
"""

import json
import os
import queue
import subprocess
import sys
import threading
from pathlib import Path

import separation
from formats import COVER_ART, ENCODERS
from utils import Cancelled, find_ffmpeg, run_quiet

PROJECT_DIR = Path(__file__).resolve().parent
WORKER = PROJECT_DIR / "latent_worker.py"

MODELS = {
    "dac": {"label": "Descript codec", "short": "DAC"},
    "ace": {"label": "ACE-Step VAE", "short": "ACE-Step"},
    "m2l": {"label": "Music2Latent", "short": "Music2Latent"},
}
MODES = {"encode": "Encode", "roundtrip": "Round trip"}

# What the worker may find missing from the engine, and how to add it.
# music2latent's own requirements (torch, numpy, soundfile, huggingface_hub)
# are all there, so it goes in without them rather than risk moving the
# engine's versions.
INSTALL = {"safetensors": ["safetensors"], "music2latent": ["--no-deps", "music2latent"]}

LATENT_SUFFIXES = {".pt", ".latent"}


class LatentError(Exception):
    pass


def label(model):
    return MODELS.get(model, {}).get("label", model)


def short(model):
    return MODELS.get(model, {}).get("short", model)


def is_latent_file(path):
    path = Path(path)
    return path.is_file() and path.suffix.lower() in LATENT_SUFFIXES


def latent_files(path):
    """The latent files a file or folder holds, in name order."""
    path = Path(path)
    if path.is_file():
        return [path] if is_latent_file(path) else []
    if path.is_dir():
        return sorted((p for p in path.rglob("*") if is_latent_file(p)), key=lambda p: str(p).lower())
    return []


def song_name(latent_path):
    """"Song (DAC).latent.pt" -> "Song (DAC)"; "Song_latent.pt" -> "Song"."""
    name = Path(latent_path).name
    for ending in (".latent.pt", "_latent.pt", ".latent", ".pt"):
        if name.lower().endswith(ending):
            return name[: -len(ending)]
    return Path(name).stem


def compile_cache():
    """Where torch.compile keeps the kernels it builds, so later runs start warm."""
    if sys.platform == "win32" and os.environ.get("LOCALAPPDATA"):
        base = Path(os.environ["LOCALAPPDATA"])
    else:
        base = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    return base / "AudacityQuickDownloader" / "compiled-latents"


def encoder_options(audio_format, bitrate):
    return [part.format(bitrate=bitrate) for part in ENCODERS[audio_format]]


def _no_window():
    if sys.platform == "win32":
        return {"creationflags": subprocess.CREATE_NO_WINDOW}
    return {}


def _environment(device):
    environment = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1",
                       AQD_COMPILE_CACHE=str(compile_cache()))
    if device == "cpu":
        environment["CUDA_VISIBLE_DEVICES"] = ""
    return environment


def install(missing, log):
    """Add what the worker said the engine lacks."""
    python = str(separation.engine_python())
    for name in missing:
        arguments = INSTALL.get(name, [name])
        log(f"Adding {name} to the separation engine (once) ...", "info")
        result = subprocess.run(
            [python, "-m", "pip", "install", "--disable-pip-version-check", "--quiet", *arguments],
            capture_output=True, text=True, errors="replace", **_no_window(),
        )
        if result.returncode != 0:
            tail = (result.stdout + result.stderr).strip().splitlines()[-1:] or ["pip failed"]
            raise LatentError(f"Could not install {name}: {tail[0]}")


def run(items, model, reporter, on_item, device="auto", audio_format="mp3", bitrate="192"):
    """Run a job's songs through the worker.

    ``items``: dicts with action (encode, decode or roundtrip), input, latent
    (to write), output (song to write) and title. ``on_item(index, result,
    error)`` is called on this (the job's) thread as each song finishes, with
    the worker's item_done event or an error message. Raises Cancelled if the
    job's cancel event is set, LatentError if the worker cannot run at all.
    """
    if separation.engine_info() is None:
        raise LatentError(
            "Latents run on the separation engine's PyTorch: set the engine up in Settings (Ctrl+S) first."
        )
    job = {
        "model": model,
        "device": {"gpu": "cuda"}.get(device, device),
        "ffmpeg": find_ffmpeg(),
        "encoder": encoder_options(audio_format, bitrate),
        "items": [{key: str(value) if isinstance(value, Path) else value for key, value in item.items()}
                  for item in items],
    }
    for attempt in range(2):
        missing = _run_once(job, reporter, on_item, device)
        if not missing:
            return
        if attempt:
            raise LatentError(f"The engine still lacks {', '.join(missing)} after installing it.")
        reporter.stage("Adding the model's packages")
        reporter.progress(None)
        install(missing, reporter.log)


def _run_once(job, reporter, on_item, device):
    """One worker run; returns the packages it reported missing, if any."""
    try:
        process = subprocess.Popen(
            [str(separation.engine_python()), str(WORKER), json.dumps(job)],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=_environment(device), **_no_window(),
        )
    except OSError as error:
        raise LatentError(f"Could not start the latent worker: {error}")

    finished = queue.Queue()  # (index, result, error), handed to on_item on the job's thread
    problem, missing, errors, total = [], [], [], len(job["items"])

    def read_events():
        for raw in process.stdout:
            try:
                event = json.loads(raw.decode("utf-8", errors="replace"))
            except ValueError:
                continue
            kind = event.get("event")
            if kind == "item":
                reporter.item(event["index"] + 1, total, event.get("title"))
            elif kind == "stage":
                reporter.stage(event["text"])
                reporter.progress(None)
            elif kind == "progress":
                reporter.progress(event.get("fraction"))
            elif kind == "log":
                reporter.log(event.get("text", ""), event.get("level", "info"))
            elif kind == "item_done":
                finished.put((event["index"], event, None))
            elif kind == "item_error":
                finished.put((event["index"], None, event.get("message", "unknown error")))
            elif kind == "error":
                missing.extend(event.get("missing") or [])
                problem.append(event.get("message", "unknown error"))

    def read_errors():  # drained so a chatty library can never block the worker
        for raw in process.stderr:
            errors.append(raw.decode("utf-8", errors="replace").rstrip())
            del errors[:-40]

    readers = [threading.Thread(target=f, daemon=True) for f in (read_events, read_errors)]
    for reader in readers:
        reader.start()
    cancel = reporter.cancel_event or threading.Event()

    def hand_over():
        while not finished.empty():
            on_item(*finished.get_nowait())

    while process.poll() is None:
        hand_over()
        if cancel.wait(0.2):
            process.kill()
            process.wait()
            raise Cancelled()
    for reader in readers:
        reader.join(5)
    hand_over()
    if missing:
        return missing
    if problem:
        raise LatentError(problem[0])
    if process.returncode != 0:
        last = next((line for line in reversed(errors) if line.strip()), f"exit code {process.returncode}")
        raise LatentError(f"The latent worker stopped: {last}")
    return []


def retag(path, tags_from, title, audio_format):
    """Copy ``tags_from``'s tags (and cover, where the format holds one) onto ``path``, without re-encoding.

    Best effort: the song is already saved, and a failure only costs its tags.
    """
    path, tags_from = Path(path), Path(tags_from)
    temporary = path.with_name(f"{path.stem}.tagging{path.suffix}")
    base = [find_ffmpeg(), "-v", "error", "-y", "-i", str(path), "-i", str(tags_from)]
    finish = ["-c:a", "copy", "-map_metadata", "1", "-metadata", f"title={title}"]
    if audio_format == "mp3":
        finish += ["-id3v2_version", "3"]
    attempts = [base + ["-map", "0:a"] + finish + [str(temporary)]]
    if audio_format in COVER_ART:
        attempts.insert(0, base + ["-map", "0:a", "-map", "1:v?", "-c:v", "copy", "-disposition:v", "attached_pic"]
                        + finish + [str(temporary)])
    for command in attempts:
        if run_quiet(command).returncode == 0 and temporary.exists():
            temporary.replace(path)
            return True
    temporary.unlink(missing_ok=True)
    return False


def describe(result):
    """"2×9×18351 for 215 s" style summary of a worker result."""
    shape = "×".join(str(n) for n in result.get("shape", []))
    seconds = result.get("seconds") or 0
    return f"{shape} for {seconds:.0f} s" if shape else f"{seconds:.0f} s"
