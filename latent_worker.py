"""Turns songs into latents and latents back into songs, in the separation engine's Python.

The app runs this with the separation engine's interpreter (it already has
torch, with CUDA where there is a GPU), the way it runs separator_worker.py,
and passes one job as JSON: every song of a download goes through one
process, so torch, the model and any compiled code are loaded once.

    {"model": "dac" | "ace" | "m2l", "device": "gpu" | "cpu" | "auto", "ffmpeg": path,
     "encoder": [ffmpeg output options, e.g. "-codec:a", "libmp3lame", "-b:a", "192k"],
     "items": [{"action": "encode" | "decode" | "roundtrip", "input": song or latent file,
                "latent": latent file to write, "output": song to write, "title": name}, ...]}

Events go to stdout, one JSON object per line: item (which song), stage,
progress, log, item_done, item_error, done, and error (with "missing": the
packages the engine lacks, for the app to install). Everything the libraries
print goes to stderr.

Three models:

* ``dac``: Descript Audio Codec 44.1 kHz (MIT). Each channel -> 9 code
  numbers (0-1023) 86 times a second, ~15 kbps for stereo; stored as int16
  codes [2, 9, frames]. A GAN codec trained to reproduce its input, so of
  the three it stays by far the closest to the original (waveform SNR ~14
  dB on the test clip, against ~5 for ace and ~1 for m2l). Weights:
  descript/dac_44khz (transformers layout, 300 MB), checked bit-for-bit
  against transformers' DacModel.
* ``ace``: the ACE-Step 1.5 music VAE (MIT; an Oobleck autoencoder, the
  Stable Audio design). 48 kHz stereo -> 64 numbers 25 times a second.
  Weights: ACE-Step/Ace-Step1.5, vae/ (337 MB), checked against diffusers'
  AutoencoderOobleck.
* ``m2l``: Sony CSL's Music2Latent (CC BY-NC 4.0). 44.1 kHz stereo -> 64
  numbers about 10.8 times a second; a consistency-model decoder that
  re-synthesises the sound (it adds noise, seeded here so a latent always
  decodes the same way).

Speed (measured on an RTX 5070 Ti, 60 s of music, per pass):
* Decoders run in float16: 58-63 dB from float32, far below what any of the
  models change. DAC encodes in float32 (float16 flips ~6% of its codes);
  ACE encodes in float16 (40 dB from float32).
* torch.compile fuses the Snake activations, which are memory bound: about
  2x on encoders, 3-4x on float16 decoders. Warming it up costs ~1 s per
  decoder and ~3.5 s per encoder per process (more the very first time;
  the kernels are cached in TORCHINDUCTOR_CACHE_DIR), so it is used only when
  a job has enough audio to win: COMPILE_DECODER_S / COMPILE_ENCODER_S.
  Every compiled call has the same shape (windows are slid inside the song
  rather than cut short at its ends), so nothing recompiles. Anything that
  fails falls back to plain PyTorch. AQD_NO_COMPILE=1 turns it off.
* No intermediate WAV: audio is piped into ffmpeg on a thread of its own, so
  the next song's GPU work overlaps this song's MP3 encode.

A latent file is a torch file holding a dict (``torch.load(...,
weights_only=True)`` reads it): format "aqd-latent", version, model, kind,
latents, sample_rate, samples (the song's length), title. Files from
~/latent-test (m2l_tui.py's ``_latent.pt``: latents, sample_rate, channels)
are read as Music2Latent.
"""

import json
import math
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path

_events = sys.stdout
sys.stdout = sys.stderr
_emit_lock = threading.Lock()

FORMAT = "aqd-latent"
VERSION = 1

ACE_REPO = "ACE-Step/Ace-Step1.5"
ACE_FILE = "vae/diffusion_pytorch_model.safetensors"
ACE_RATE = 48000
ACE_HOP = 1920  # samples per latent frame: 2*4*4*6*10
ACE_CHUNK_FRAMES = 125  # 5 s per pass: ~1.7 GB of GPU memory at most, no slower than 10 s
ACE_CONTEXT_FRAMES = 32  # 1.3 s each side of a chunk, cropped off again

DAC_REPO = "descript/dac_44khz"
DAC_FILE = "model.safetensors"
DAC_RATE = 44100
DAC_HOP = 512
DAC_CODEBOOKS = 9
DAC_CHUNK_FRAMES = 431  # 5 s: ~1.3 GB of GPU memory at most
DAC_CONTEXT_FRAMES = 64  # 0.75 s each side

M2L_RATE = 44100
M2L_HOP = 4096
M2L_SLICE_S = 6.0
M2L_OVERLAP_S = 1.0  # 1 s: 22% faster than 2 s, seams no worse (measured)

# Seconds of audio in a job before compiling pays for its warm-up. Measured
# on a 213 s song: a compiled float16 decoder, warm-up included, was no faster
# than the plain one (warm-up ~2.5 s per process, ~10 s the very first time),
# so it is for playlists and long mixes.
COMPILE_DECODER_S = 600
COMPILE_ENCODER_S = 900

PACKAGES = ("numpy", "soundfile", "huggingface_hub", "safetensors")


def emit(event, **data):
    with _emit_lock:
        _events.write(json.dumps({"event": event, **data}) + "\n")
        _events.flush()


def stage(text):
    emit("stage", text=text)


class Progress:
    """Progress events, at most ten a second."""

    def __init__(self, start=0.0, span=1.0):
        self.start, self.span, self.last = start, span, 0.0

    def __call__(self, fraction):
        now = time.monotonic()
        if now - self.last >= 0.1 or fraction >= 1:
            self.last = now
            emit("progress", fraction=round(self.start + self.span * max(0.0, min(1.0, fraction)), 4))


def quiet(fraction):
    pass


# -- audio in and out ----------------------------------------------------------


def read_audio(ffmpeg, path, rate):
    """Any file ffmpeg can read -> float32 [2, n] at ``rate``."""
    import numpy as np

    result = subprocess.run(
        [ffmpeg, "-v", "error", "-i", str(path), "-map", "0:a:0", "-ac", "2", "-ar", str(rate), "-f", "f32le", "-"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    if result.returncode != 0:
        raise RuntimeError(f"ffmpeg could not read {Path(path).name}: {result.stderr.decode(errors='replace').strip()}")
    audio = np.frombuffer(result.stdout, dtype=np.float32).reshape(-1, 2).T
    if audio.shape[1] == 0:
        raise RuntimeError(f"{Path(path).name} has no sound in it.")
    return np.ascontiguousarray(audio)


def media_seconds(ffmpeg, path):
    """A song's length from its header (ffprobe beside ffmpeg), or None."""
    probe = Path(ffmpeg).with_name("ffprobe" + Path(ffmpeg).suffix)
    try:
        out = subprocess.run([str(probe), "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
                             capture_output=True, text=True, timeout=20).stdout
        return float(out.strip())
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


class Stream:
    """Audio piped into ffmpeg as it is decoded, so encoding the MP3 overlaps the GPU work.

    Only for decoders that never go over full scale (DAC ends in tanh); the
    others are turned down to fit first, which needs the whole song.
    """

    def __init__(self, ffmpeg, rate, output, encoder, title):
        command = [ffmpeg, "-v", "error", "-y", "-f", "f32le", "-ar", str(rate), "-ac", "2", "-i", "pipe:0",
                   *encoder]
        if title:
            command += ["-metadata", f"title={title}"]
        command.append(str(output))
        self.output = output
        self.process = subprocess.Popen(command, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
        self.chunks = queue.Queue()
        self.error = None
        self.thread = threading.Thread(target=self._feed, daemon=True)
        self.thread.start()

    def write(self, audio):
        """float32 [2, n]: queued, so the GPU never waits for the encoder."""
        import numpy as np

        self.chunks.put(np.ascontiguousarray(audio.T, dtype=np.float32).tobytes())

    def _feed(self):
        while True:
            chunk = self.chunks.get()
            if chunk is None:
                break
            if self.error is None:
                try:
                    self.process.stdin.write(chunk)
                except (BrokenPipeError, OSError) as error:
                    self.error = error
        try:
            self.process.stdin.close()
        except OSError:
            pass

    def close(self, done):
        """Finish on a thread of its own; ``done(error or None)`` when the file is written."""

        def finish():
            self.thread.join()
            problem = self.process.stderr.read().decode(errors="replace").strip()
            if self.process.wait() != 0:
                done(f"ffmpeg could not write {Path(self.output).name}: {problem or self.error}")
            else:
                done(None)

        self.chunks.put(None)
        closer = threading.Thread(target=finish, daemon=True)
        closer.start()
        return closer

    def abort(self):
        self.chunks.put(None)
        self.process.kill()


class Writer:
    """Encodes finished audio with ffmpeg on a thread, so the GPU can go on to the next song.

    ``done(error)`` is called on that thread when the file is written (or
    could not be).
    """

    def __init__(self):
        self.jobs = queue.Queue()
        self.thread = threading.Thread(target=self._work, daemon=True)
        self.thread.start()

    def add(self, ffmpeg, audio, rate, output, encoder, title, done):
        self.jobs.put((ffmpeg, audio, rate, output, encoder, title, done))

    def finish(self):
        self.jobs.put(None)
        self.thread.join()

    def _work(self):
        while True:
            job = self.jobs.get()
            if job is None:
                return
            ffmpeg, audio, rate, output, encoder, title, done = job
            try:
                self._encode(ffmpeg, audio, rate, output, encoder, title)
                done(None)
            except Exception as error:  # reported per song
                done(f"{type(error).__name__}: {error}")

    @staticmethod
    def _encode(ffmpeg, audio, rate, output, encoder, title):
        import numpy as np

        peak = float(np.max(np.abs(audio))) if audio.size else 0.0
        if peak > 0.999:  # a decoder can overshoot a loud master a little: turn it down, never clip
            audio = audio * (0.999 / peak)
            emit("log", text=f"Turned {title or 'it'} down {20 * math.log10(peak / 0.999):.1f} dB: "
                             "the decoder went over full scale.", level="info")
        command = [ffmpeg, "-v", "error", "-y", "-f", "f32le", "-ar", str(rate), "-ac", "2", "-i", "pipe:0",
                   *encoder]
        if title:
            command += ["-metadata", f"title={title}"]
        command.append(str(output))
        process = subprocess.Popen(command, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            process.stdin.write(np.ascontiguousarray(audio.T, dtype=np.float32).tobytes())
            process.stdin.close()
        except BrokenPipeError:
            pass
        problem = process.stderr.read().decode(errors="replace").strip()
        if process.wait() != 0:
            raise RuntimeError(f"ffmpeg could not write {Path(output).name}: {problem}")


def pick_device(want):
    import torch

    if want == "cpu" or not torch.cuda.is_available():
        return "cpu"
    if want == "auto":
        free, _ = torch.cuda.mem_get_info()
        if free < 1.5 * 1024 ** 3:
            emit("log", text=f"Only {free / 1024 ** 3:.1f} GB of GPU memory free: using the CPU.", level="warning")
            return "cpu"
    return "cuda"


# -- compiling -----------------------------------------------------------------


def can_compile(device):
    if device != "cuda" or os.environ.get("AQD_NO_COMPILE") == "1":
        return False
    try:
        import triton  # noqa: F401
    except ImportError:
        return False
    import shutil
    return any(shutil.which(c) for c in ("cc", "gcc", "clang", "cl"))


class Compiled:
    """A module run through torch.compile, falling back to itself (for good) if that fails."""

    def __init__(self, module, label):
        import torch

        self.module, self.label = module, label
        self.compiled = torch.compile(module, dynamic=False)
        self.failed = False

    def __call__(self, x):
        import torch

        if not self.failed:
            try:
                return self.compiled(x)
            except torch.cuda.OutOfMemoryError:
                raise
            except Exception as error:
                self.failed = True
                emit("log", text=f"Running the {self.label} uncompiled: {type(error).__name__}: {str(error)[:200]}",
                     level="warning")
        return self.module(x)


# -- ACE-Step 1.5 VAE (Oobleck) -------------------------------------------------


def build_ace():
    import torch
    from torch import nn

    class Snake(nn.Module):
        def __init__(self, dim):
            super().__init__()
            self.alpha = nn.Parameter(torch.zeros(1, dim, 1))
            self.beta = nn.Parameter(torch.zeros(1, dim, 1))

        def forward(self, x):
            alpha, beta = self.alpha.exp(), self.beta.exp()  # stored as logs
            return x + (beta + 1e-9).reciprocal() * torch.sin(alpha * x).pow(2)

    def conv(cin, cout, k, stride=1, dilation=1, padding=0, bias=True):
        return nn.Conv1d(cin, cout, k, stride=stride, dilation=dilation, padding=padding, bias=bias)

    class Residual(nn.Module):
        def __init__(self, dim, dilation):
            super().__init__()
            self.snake1 = Snake(dim)
            self.conv1 = conv(dim, dim, 7, dilation=dilation, padding=3 * dilation)
            self.snake2 = Snake(dim)
            self.conv2 = conv(dim, dim, 1)

        def forward(self, x):
            y = self.conv2(self.snake2(self.conv1(self.snake1(x))))
            trim = (x.shape[-1] - y.shape[-1]) // 2
            if trim > 0:
                x = x[..., trim:-trim]
            return x + y

    class EncoderBlock(nn.Module):
        def __init__(self, cin, cout, stride):
            super().__init__()
            self.res_unit1, self.res_unit2, self.res_unit3 = (Residual(cin, d) for d in (1, 3, 9))
            self.snake1 = Snake(cin)
            self.conv1 = conv(cin, cout, 2 * stride, stride=stride, padding=math.ceil(stride / 2))

        def forward(self, x):
            return self.conv1(self.snake1(self.res_unit3(self.res_unit2(self.res_unit1(x)))))

    class DecoderBlock(nn.Module):
        def __init__(self, cin, cout, stride):
            super().__init__()
            self.snake1 = Snake(cin)
            self.conv_t1 = nn.ConvTranspose1d(cin, cout, 2 * stride, stride=stride, padding=math.ceil(stride / 2))
            self.res_unit1, self.res_unit2, self.res_unit3 = (Residual(cout, d) for d in (1, 3, 9))

        def forward(self, x):
            return self.res_unit3(self.res_unit2(self.res_unit1(self.conv_t1(self.snake1(x)))))

    hidden, mults, strides = 128, [1, 1, 2, 4, 8, 16], [2, 4, 4, 6, 10]

    class Encoder(nn.Module):
        def __init__(self):
            super().__init__()
            self.conv1 = conv(2, hidden, 7, padding=3)
            self.block = nn.ModuleList(
                EncoderBlock(hidden * mults[i], hidden * mults[i + 1], s) for i, s in enumerate(strides)
            )
            self.snake1 = Snake(hidden * mults[-1])
            self.conv2 = conv(hidden * mults[-1], 128, 3, padding=1)  # mean and scale, 64 each

        def forward(self, x):
            x = self.conv1(x)
            for block in self.block:
                x = block(x)
            return self.conv2(self.snake1(x))

    class Decoder(nn.Module):
        def __init__(self):
            super().__init__()
            n = len(strides)
            self.conv1 = conv(64, hidden * mults[-1], 7, padding=3)
            self.block = nn.ModuleList(
                DecoderBlock(hidden * mults[n - i], hidden * mults[n - i - 1], s)
                for i, s in enumerate(reversed(strides))
            )
            self.snake1 = Snake(hidden)
            self.conv2 = conv(hidden, 2, 7, padding=3, bias=False)

        def forward(self, x):
            x = self.conv1(x)
            for block in self.block:
                x = block(x)
            return self.conv2(self.snake1(x))

    class VAE(nn.Module):
        def __init__(self):
            super().__init__()
            self.encoder, self.decoder = Encoder(), Decoder()

    return VAE()


def fold_weight_norm(state):
    """weight_g/weight_v pairs -> plain weights (weight norm over every dim but the first)."""
    out = {}
    for key, value in state.items():
        if key.endswith(".weight_v"):
            continue
        if key.endswith(".weight_g"):
            base = key[: -len("_g")]
            v = state[base + "_v"].float()
            norm = v.flatten(1).norm(dim=1).view(-1, *([1] * (v.dim() - 1)))
            out[base] = value.float() * v / norm
        else:
            out[key] = value.float()
    return out


class Chunked:
    """Encoding and decoding a whole song a few seconds at a time.

    Each pass sees context either side of its chunk, cropped off again, so
    the joins are seamless (checked: the same as one pass, to float
    precision) while memory stays bounded. Every pass is the same size: at
    the ends of a song the window slides inside it instead of shrinking,
    which gives compiled code one shape to deal with.
    """

    chunk_frames = 250
    context_frames = 32
    encode_half = False  # float16 while encoding (decoding always is, on the GPU)

    def _windows(self, frames):
        """(core start, core end, window start, window end) in frames."""
        width = self.chunk_frames + 2 * self.context_frames
        for a in range(0, frames, self.chunk_frames):
            b = min(a + self.chunk_frames, frames)
            if frames <= width:
                yield a, b, 0, frames
            else:
                s = min(max(a - self.context_frames, 0), frames - width)
                yield a, b, s, s + width

    def _autocast(self, half):
        torch = self.torch
        return torch.autocast("cuda", dtype=torch.float16, enabled=half and self.device == "cuda")

    def _encode_chunks(self, x, frames, run, progress):
        """x: [batch, channels, frames*hop] -> run() outputs cropped and joined on the last axis."""
        torch, hop = self.torch, self.hop
        parts = []
        windows = list(self._windows(frames))
        with torch.inference_mode(), self._autocast(self.encode_half):
            for i, (a, b, s, e) in enumerate(windows):
                z = run(x[..., s * hop: e * hop].to(self.device, non_blocking=True))
                parts.append(z[..., a - s: b - s])
                progress((i + 1) / len(windows))
        return torch.cat(parts, dim=-1).cpu()

    def _decode_chunks(self, z, run, progress, sink=None):
        """z: [batch, dims, frames] -> [batch, channels, frames*hop] (float32, on the CPU).

        ``sink(part)`` gets each finished piece as it is made, in order.
        """
        torch, hop = self.torch, self.hop
        frames = z.shape[-1]
        z = z.to(self.device)
        parts = []
        windows = list(self._windows(frames))
        with torch.inference_mode(), self._autocast(True):
            for i, (a, b, s, e) in enumerate(windows):
                y = run(z[..., s:e])
                part = y[..., (a - s) * hop: (b - s) * hop].float().cpu()
                parts.append(part)
                if sink is not None:
                    sink(part)
                progress((i + 1) / len(windows))
        return torch.cat(parts, dim=-1)

    def _pad(self, audio):
        torch, hop = self.torch, self.hop
        n = audio.shape[1]
        frames = math.ceil(n / hop)
        x = torch.zeros(2, frames * hop)
        x[:, :n] = torch.from_numpy(audio)
        if self.device == "cuda":
            x = x.pin_memory()
        return x, frames

    def _long_enough(self, frames):
        return frames > self.chunk_frames + 2 * self.context_frames

    def prepare(self, seconds, device):
        """Compile what this much audio will repay; plain PyTorch otherwise."""
        self.run_encoder, self.run_decoder = self.encoder_module, self.decoder_module
        if not can_compile(device):
            return
        if seconds >= COMPILE_DECODER_S:
            self.run_decoder = Compiled(self.decoder_module, f"{self.label} decoder")
        if seconds >= COMPILE_ENCODER_S:
            self.run_encoder = Compiled(self.encoder_module, f"{self.label} encoder")


def load_weights(module_builder, state, device):
    """Build the network without its random start (meta tensors), then take ``state`` as its weights."""
    import torch

    with torch.device("meta"):
        model = module_builder()
    model.load_state_dict(state, strict=True, assign=True)
    return model.to(device).eval()


class AceVAE(Chunked):
    rate, hop, name, label = ACE_RATE, ACE_HOP, "ace", "ACE-Step"
    chunk_frames, context_frames = ACE_CHUNK_FRAMES, ACE_CONTEXT_FRAMES
    encode_half = True

    def __init__(self, device):
        import torch
        from huggingface_hub import hf_hub_download
        from safetensors.torch import load_file

        stage("Loading the ACE-Step VAE")
        path = hf_hub_download(ACE_REPO, ACE_FILE)
        self.torch, self.device = torch, device
        self.model = load_weights(build_ace, fold_weight_norm(load_file(path, device=device)), device)
        self.encoder_module = lambda x: self.model.encoder(x)[:, :64]  # the mean: deterministic
        self.decoder_module = self.model.decoder
        self.prepare(0, device)

    def encode(self, audio, progress):
        """float32 [2, n] -> [64, frames] float32."""
        x, frames = self._pad(audio)
        run = self.run_encoder if self._long_enough(frames) else self.encoder_module
        return self._encode_chunks(x[None], frames, run, progress)[0].float()

    def decode(self, z, samples, progress):
        """[64, frames] -> float32 [2, samples]."""
        run = self.run_decoder if self._long_enough(z.shape[-1]) else self.decoder_module
        y = self._decode_chunks(z[None].float(), run, progress)
        return y[0, :, :samples].numpy()


# -- Descript Audio Codec (44.1 kHz) ----------------------------------------------------


def build_dac():
    import torch
    from torch import nn

    class Snake(nn.Module):
        def __init__(self, dim):
            super().__init__()
            self.alpha = nn.Parameter(torch.ones(1, dim, 1))

        def forward(self, x):
            return x + (self.alpha + 1e-9).reciprocal() * torch.sin(self.alpha * x).pow(2)

    class Residual(nn.Module):
        def __init__(self, dim, dilation):
            super().__init__()
            self.snake1 = Snake(dim)
            self.conv1 = nn.Conv1d(dim, dim, 7, dilation=dilation, padding=3 * dilation)
            self.snake2 = Snake(dim)
            self.conv2 = nn.Conv1d(dim, dim, 1)

        def forward(self, x):
            y = self.conv2(self.snake2(self.conv1(self.snake1(x))))
            trim = (x.shape[-1] - y.shape[-1]) // 2
            if trim > 0:
                x = x[..., trim:-trim]
            return x + y

    class EncoderBlock(nn.Module):
        def __init__(self, dim, stride):
            super().__init__()
            self.res_unit1, self.res_unit2, self.res_unit3 = (Residual(dim // 2, d) for d in (1, 3, 9))
            self.snake1 = Snake(dim // 2)
            self.conv1 = nn.Conv1d(dim // 2, dim, 2 * stride, stride=stride, padding=math.ceil(stride / 2))

        def forward(self, x):
            return self.conv1(self.snake1(self.res_unit3(self.res_unit2(self.res_unit1(x)))))

    class DecoderBlock(nn.Module):
        def __init__(self, cin, cout, stride):
            super().__init__()
            self.snake1 = Snake(cin)
            self.conv_t1 = nn.ConvTranspose1d(cin, cout, 2 * stride, stride=stride, padding=math.ceil(stride / 2))
            self.res_unit1, self.res_unit2, self.res_unit3 = (Residual(cout, d) for d in (1, 3, 9))

        def forward(self, x):
            return self.res_unit3(self.res_unit2(self.res_unit1(self.conv_t1(self.snake1(x)))))

    class Encoder(nn.Module):
        def __init__(self):
            super().__init__()
            self.conv1 = nn.Conv1d(1, 64, 7, padding=3)
            self.block = nn.ModuleList(EncoderBlock(64 * 2 ** (i + 1), s) for i, s in enumerate((2, 4, 8, 8)))
            self.snake1 = Snake(1024)
            self.conv2 = nn.Conv1d(1024, 1024, 3, padding=1)

        def forward(self, x):
            x = self.conv1(x)
            for block in self.block:
                x = block(x)
            return self.conv2(self.snake1(x))

    class Decoder(nn.Module):
        def __init__(self):
            super().__init__()
            self.conv1 = nn.Conv1d(1024, 1536, 7, padding=3)
            self.block = nn.ModuleList(
                DecoderBlock(1536 // 2 ** i, 1536 // 2 ** (i + 1), s) for i, s in enumerate((8, 8, 4, 2))
            )
            self.snake1 = Snake(96)
            self.conv2 = nn.Conv1d(96, 1, 7, padding=3)

        def forward(self, x):
            x = self.conv1(x)
            for block in self.block:
                x = block(x)
            return torch.tanh(self.conv2(self.snake1(x)))

    class Quantizer(nn.Module):
        def __init__(self):
            super().__init__()
            self.in_proj = nn.Conv1d(1024, 8, 1)
            self.out_proj = nn.Conv1d(8, 1024, 1)
            self.codebook = nn.Embedding(1024, 8)

    class Quantizers(nn.Module):
        def __init__(self):
            super().__init__()
            self.quantizers = nn.ModuleList(Quantizer() for _ in range(DAC_CODEBOOKS))

        def encode(self, z):
            """[b, 1024, t] -> codes [b, 9, t]: residual vector quantisation, cosine nearest code."""
            codes = []
            for q in self.quantizers:
                e = nn.functional.normalize(q.in_proj(z).transpose(1, 2), dim=-1)  # [b, t, 8]
                book = nn.functional.normalize(q.codebook.weight, dim=-1)
                index = (e @ book.T).argmax(-1)  # unit vectors: nearest = largest dot product
                z = z - q.out_proj(q.codebook(index).transpose(1, 2))
                codes.append(index)
            return torch.stack(codes, 1)

        def decode(self, codes):
            return sum(q.out_proj(q.codebook(codes[:, i]).transpose(1, 2)) for i, q in enumerate(self.quantizers))

    class DAC(nn.Module):
        def __init__(self):
            super().__init__()
            self.encoder, self.decoder, self.quantizer = Encoder(), Decoder(), Quantizers()

    return DAC()


class DescriptCodec(Chunked):
    """Each channel separately (the model is mono): codes [2, 9, frames], int16."""

    rate, hop, name, label = DAC_RATE, DAC_HOP, "dac", "DAC"
    chunk_frames, context_frames = DAC_CHUNK_FRAMES, DAC_CONTEXT_FRAMES

    def __init__(self, device):
        import torch
        from huggingface_hub import hf_hub_download
        from safetensors.torch import load_file

        stage("Loading the Descript codec")
        path = hf_hub_download(DAC_REPO, DAC_FILE)
        self.torch, self.device = torch, device
        self.model = load_weights(build_dac, load_file(path, device=device), device)
        self.encoder_module = self.model.encoder
        self.decoder_module = self.model.decoder
        self.prepare(0, device)

    def encode(self, audio, progress):
        x, frames = self._pad(audio)
        encoder = self.run_encoder if self._long_enough(frames) else self.encoder_module
        run = lambda c: self.model.quantizer.encode(encoder(c))  # codes: float32 throughout
        return self._encode_chunks(x[:, None], frames, run, progress).to(self.torch.int16)

    streams = True  # tanh at the end: never over full scale

    def decode(self, codes, samples, progress, sink=None):
        torch = self.torch
        decoder = self.run_decoder if self._long_enough(codes.shape[-1]) else self.decoder_module

        def run(c):
            with torch.autocast("cuda", enabled=False):
                z = self.model.quantizer.decode(c.long())
            return decoder(z)

        written = [0]

        def to_sink(part):  # [2, 1, n] -> [2, n], never past the song's end
            take = min(part.shape[-1], samples - written[0])
            if take > 0:
                sink(part[:, 0, :take].numpy())
                written[0] += take

        y = self._decode_chunks(codes, run, progress, to_sink if sink else None)  # [2, 1, n]
        return y[:, 0, :samples].numpy()


# -- Music2Latent ----------------------------------------------------------------


def best_shift(a, b, max_lag):
    """Samples to drop from the front of ``b`` (negative: to add) to line it up with ``a``."""
    import numpy as np

    n = min(len(a), len(b))
    if n < 2:
        return 0
    x = a[:n] - a[:n].mean()
    y = b[:n] - b[:n].mean()
    size = 1 << int(np.ceil(np.log2(2 * n)))
    corr = np.fft.irfft(np.fft.rfft(y, size) * np.conj(np.fft.rfft(x, size)), size)
    lags = np.concatenate([np.arange(n), np.arange(-(n - 1), 0)])
    peaks = np.concatenate([corr[:n], corr[size - n + 1:]])
    keep = np.abs(lags) <= max_lag
    return int(lags[keep][np.argmax(peaks[keep])])


class Music2Latent:
    rate, hop, name, label = M2L_RATE, M2L_HOP, "m2l", "Music2Latent"

    def __init__(self, device):
        import torch
        from music2latent.inference import EncoderDecoder

        stage("Loading Music2Latent")
        self.torch, self.device = torch, device
        self.model = EncoderDecoder(device=torch.device(device))

    def prepare(self, seconds, device):
        pass  # its own code: left as it is

    def _np(self, value):
        torch = self.torch
        return value.detach().float().cpu().numpy() if torch.is_tensor(value) else value

    def encode(self, audio, progress):
        """float32 [2, n] -> [2, 64, frames]; the encoder chunks the song itself."""
        progress(0.0)
        z = self.model.encode(audio, max_waveform_length=int(M2L_SLICE_S * self.rate))
        progress(1.0)
        return self.torch.from_numpy(self._np(z)).float()

    def decode(self, z, samples, progress):
        """[2, 64, frames] -> float32 [2, samples].

        Decoded in overlapping 6 s slices, in float16 (as close to float32 as
        two float32 runs are to each other: the decoder adds noise). The
        decoder trims a varying number of samples off each slice, so each new
        slice is lined up against the audio already decoded where they
        overlap, then cross-faded in; no original is needed. The noise is
        seeded, so a latent decodes the same way every time.
        """
        import numpy as np

        torch = self.torch
        torch.manual_seed(0)
        z = z.numpy() if hasattr(z, "numpy") else z
        hop, rate = self.hop, self.rate
        frames = z.shape[-1]
        total = max(samples, frames * hop)
        per = max(1, round(M2L_SLICE_S * rate / hop))
        step = max(1, per - round(M2L_OVERLAP_S * rate / hop))
        overlap = (per - step) * hop
        out = np.zeros((2, total), np.float32)
        weight = np.zeros(total, np.float32)
        slices = list(range(0, max(frames - (per - step), 1), step)) or [0]
        for i, a in enumerate(slices):
            b = min(a + per, frames)
            with torch.autocast("cuda", dtype=torch.float16, enabled=self.device == "cuda"):
                y = self._np(self.model.decode(z[:, :, a:b])).astype(np.float32)
            if y.ndim == 1:
                y = np.stack([y, y])
            y = y[:2] if y.shape[0] <= 2 else y.T[:2]
            s0 = a * hop
            if i and overlap:
                done = out[:, s0: s0 + overlap] / np.maximum(weight[s0: s0 + overlap], 1e-8)
                shift = best_shift(done.mean(axis=0), y[:, :overlap].mean(axis=0), hop // 2)
                if shift > 0:
                    y = y[:, shift:]
                elif shift < 0:
                    y = np.concatenate([np.zeros((2, -shift), np.float32), y], axis=1)
            m = min(y.shape[1], total - s0, (b - a) * hop)
            ramp = np.ones(m, np.float32)
            fade = min(overlap, m)
            if i and fade:
                ramp[:fade] = np.linspace(0.0, 1.0, fade, dtype=np.float32)
            if i < len(slices) - 1 and fade:
                ramp[m - fade:] = np.minimum(ramp[m - fade:], np.linspace(1.0, 0.0, fade, dtype=np.float32))
            out[:, s0: s0 + m] += y[:, :m] * ramp
            weight[s0: s0 + m] += ramp
            progress((i + 1) / len(slices))
        return (out / np.maximum(weight, 1e-8))[:, :samples]


MODELS = {"dac": DescriptCodec, "ace": AceVAE, "m2l": Music2Latent}
HOPS = {"dac": DAC_HOP, "ace": ACE_HOP, "m2l": M2L_HOP}


# -- latent files -----------------------------------------------------------------


def save_latent(path, model, z, samples, title):
    import torch

    torch.save({"format": FORMAT, "version": VERSION, "model": model.name,
                "kind": "codes" if model.name == "dac" else "continuous", "latents": z.contiguous(),
                "sample_rate": model.rate, "samples": int(samples), "title": title or ""}, str(path))


def load_latent(path):
    import torch

    data = torch.load(str(path), map_location="cpu", weights_only=True)
    if not isinstance(data, dict) or "latents" not in data:
        raise RuntimeError(f"{Path(path).name} is not a latent file.")
    z = data["latents"]
    if not torch.is_tensor(z):
        z = torch.as_tensor(z)
    model = data.get("model")
    if model not in MODELS:  # the m2l TUI's files carry no model name
        model = "ace" if z.dim() == 2 else "m2l"
    if model != "dac":
        z = z.float()
    samples = int(data.get("samples") or z.shape[-1] * HOPS[model])
    return model, z, samples, data.get("title") or ""


# -- the job ----------------------------------------------------------------------


def shrinking(model, work):
    """Run ``work``; if the GPU runs out of memory, halve the chunks and go again."""
    import torch

    while True:
        try:
            return work()
        except torch.cuda.OutOfMemoryError:
            torch.cuda.empty_cache()
            chunk = getattr(model, "chunk_frames", 0)
            if chunk < 32:
                raise
            model.chunk_frames = chunk // 2
            model.prepare(0, model.device)  # new shapes: uncompiled from here on
            emit("log", text=f"The GPU ran short of memory: going on in {chunk // 2 * model.hop / model.rate:.1f} s pieces.",
                 level="warning")


def missing_packages(models):
    import importlib.util

    wanted = list(PACKAGES) + (["music2latent"] if "m2l" in models else [])
    return [name for name in wanted if importlib.util.find_spec(name) is None]


def run(job):
    items = job["items"]
    ffmpeg, encoder = job["ffmpeg"], job.get("encoder") or ["-codec:a", "pcm_s16le"]

    # Which models: decoding, each latent file names its own.
    wanted = {job["model"]} if any(item["action"] != "decode" for item in items) else set()
    latents_in = {}
    for index, item in enumerate(items):
        if item["action"] == "decode":
            try:
                latents_in[index] = load_latent(item["input"])
                wanted.add(latents_in[index][0])
            except Exception as error:
                latents_in[index] = error
    missing = missing_packages(wanted)
    if missing:
        emit("error", message=f"The separation engine lacks {', '.join(missing)}.", missing=missing)
        return

    import torch

    # (cudnn.benchmark stays off: its autotuning cost ~27 s on the first pass of every process.)
    device = pick_device(job.get("device", "auto"))
    seconds = 0.0  # how much audio, to decide on compiling
    for index, item in enumerate(items):
        found = latents_in.get(index)
        if isinstance(found, tuple):
            seconds += found[2] / {"dac": DAC_RATE, "ace": ACE_RATE, "m2l": M2L_RATE}[found[0]]
        elif item["action"] != "decode":
            seconds += media_seconds(ffmpeg, item["input"]) or 0.0

    models = {}

    def model_for(name):
        if name not in models:
            models[name] = MODELS[name](device)
            models[name].prepare(seconds, device)
        return models[name]

    writer = Writer()
    closers = []
    for index, item in enumerate(items):
        action, title = item["action"], item.get("title") or ""
        emit("item", index=index, total=len(items), title=title)
        started = time.monotonic()
        try:
            if action == "decode":
                found = latents_in[index]
                if isinstance(found, Exception):
                    raise found
                name, z, samples, _ = found
                model = model_for(name)
            else:
                model = model_for(job["model"])
                stage("Reading the song")
                audio = read_audio(ffmpeg, item["input"], model.rate)
                samples = audio.shape[1]
                stage("Encoding")
                z = shrinking(model, lambda: model.encode(audio, Progress(0.0, 0.4 if action == "roundtrip" else 1.0)))
                save_latent(item["latent"], model, z, samples, title)
            info = {"index": index, "model": model.name, "device": device, "shape": list(z.shape),
                    "seconds": samples / model.rate, "latent": item.get("latent")}
            if action == "encode":
                emit("item_done", took=time.monotonic() - started, **info)
                continue
            def done(error, info=info, item=item, started=started):
                if error:
                    emit("item_error", index=info["index"], message=error)
                else:
                    emit("item_done", output=item["output"], took=time.monotonic() - started, **info)

            stage("Decoding")
            progress = Progress(0.4, 0.6) if action == "roundtrip" else Progress()
            streamed = False
            if getattr(model, "streams", False):
                stream = Stream(ffmpeg, model.rate, item["output"], encoder, title)
                try:
                    model.decode(z, samples, progress, sink=stream.write)
                    closers.append(stream.close(done))
                    streamed = True
                except torch.cuda.OutOfMemoryError:
                    stream.abort()  # half a song written: start again, in smaller pieces
                    torch.cuda.empty_cache()
                except Exception:
                    stream.abort()
                    raise
            if not streamed:
                audio = shrinking(model, lambda: model.decode(z, samples, progress))
                writer.add(ffmpeg, audio, model.rate, item["output"], encoder, title, done)
            stage("Saving")
        except Exception as error:
            if isinstance(error, torch.cuda.OutOfMemoryError):
                torch.cuda.empty_cache()
            emit("item_error", index=index, message=f"{type(error).__name__}: {error}")
    writer.finish()
    for closer in closers:
        closer.join()
    emit("done", device=device)


def main():
    cache = os.environ.get("AQD_COMPILE_CACHE")
    if cache:
        os.environ.setdefault("TORCHINDUCTOR_CACHE_DIR", cache)
    try:
        run(json.loads(sys.argv[1]))
    except Exception as error:  # the app shows this as the job's failure
        import traceback

        traceback.print_exc()
        emit("error", message=f"{type(error).__name__}: {error}")
        sys.exit(1)


if __name__ == "__main__":
    main()
