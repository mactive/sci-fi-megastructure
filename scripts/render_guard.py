#!/usr/bin/env python3
"""Bounded Blender jobs with process-footprint monitoring and PNG checkpoints."""
import argparse
import ctypes as ct
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import signal
import struct
import subprocess
import sys
import time
import zlib

GIB = 1024**3
POLL = 0.25
LIMIT = 40
BATCH = 4
EDGES = {"720p": 1280, "1080p": 1920, "4k": 3840}
WORKER = Path(__file__).resolve().with_name("render_batch.py")


class Stop(RuntimeError):
    """Stop this invocation. No retry without a deliberate new launch."""


class MacMemory:
    """Darwin rusage_info_v0. Includes the footprint missing from plain RSS."""

    def __init__(self):
        self.lib = ct.CDLL(None, use_errno=True)
        self.proc = ct.CDLL("/usr/lib/libproc.dylib", use_errno=True)

    def used(self, pid):
        # UUID followed by ten uint64 fields. ri_phys_footprint is at offset 72.
        info = (ct.c_uint64 * 12)()
        if self.proc.proc_pid_rusage(pid, 0, ct.byref(info)):
            raise OSError(ct.get_errno(), "proc_pid_rusage")
        return info[9] / GIB

    def pressure(self):
        level = ct.c_int()
        size = ct.c_size_t(ct.sizeof(level))
        if self.lib.sysctlbyname(b"kern.memorystatus_vm_pressure_level",
                                 ct.byref(level), ct.byref(size), None, 0):
            raise OSError(ct.get_errno(), "cannot read macOS memory pressure")
        if level.value not in (1, 2, 4):
            raise Stop(f"Unknown macOS pressure level {level.value}")
        return {1: "normal", 2: "warning", 4: "critical"}[level.value]


class LinuxMemory:
    """RSS plus swap from procfs. Dedicated GPU memory is outside this metric."""

    @staticmethod
    def fields(path):
        values = {}
        for line in path.read_text().splitlines():
            name, _, value = line.partition(":")
            if name in {"VmRSS", "VmSwap", "MemAvailable", "MemTotal"}:
                values[name] = int(value.split()[0])
        return values

    def used(self, pid):
        fields = self.fields(Path(f"/proc/{pid}/status"))
        if "VmRSS" not in fields:
            raise ProcessLookupError(pid)
        return (fields["VmRSS"] + fields.get("VmSwap", 0)) / 1024**2

    def pressure(self):
        fields = self.fields(Path("/proc/meminfo"))
        if not {"MemAvailable", "MemTotal"} <= fields.keys():
            raise Stop("Cannot read Linux available memory")
        return "warning" if fields["MemAvailable"] < fields["MemTotal"] * 0.05 else "normal"


def monitor():
    if sys.platform == "darwin":
        return MacMemory()
    if sys.platform.startswith("linux"):
        return LinuxMemory()
    raise Stop("Memory guard requires macOS or Linux. No Blender process started.")


def frames(spec):
    """Accept 1,4,12-15. Limit individual ranges to Blender's frame domain."""
    selected = set()
    for token in spec.split(","):
        left, sep, right = token.strip().partition("-")
        start, end = int(left), int(right) if sep else int(left)
        if not 0 <= start <= end <= 1048574:
            raise ValueError(f"Invalid range {token!r}")
        selected.update(range(start, end + 1))
    return sorted(selected)


def frame_path(folder, n):
    return folder / f"frame_{n:07d}.png"


def png_ok(path, size):
    """Check Blender PNG framing, dimensions, CRCs and decompressed row count."""
    if path.is_symlink():
        raise Stop(f"Refusing symlink {path}")
    if not path.is_file():
        return False
    try:
        with path.open("rb") as f:
            if f.read(8) != b"\x89PNG\r\n\x1a\n":
                return False
            stream = zlib.decompressobj()
            remaining = None
            while True:
                length, tag = struct.unpack(">I4s", f.read(8))
                if length > 64 * 1024**2:
                    return False
                data = f.read(length)
                if len(data) != length or struct.unpack(">I", f.read(4))[0] != zlib.crc32(tag + data):
                    return False
                if tag == b"IHDR":
                    if remaining is not None:
                        return False
                    w, h, depth, mode, compression, flt, interlace = struct.unpack(">IIBBBBB", data)
                    if (w, h) != tuple(size) or depth not in (8, 16) or mode not in (0, 2, 4, 6):
                        return False
                    if compression or flt or interlace:
                        return False
                    channels = {0: 1, 2: 3, 4: 2, 6: 4}[mode]
                    remaining = (1 + w * channels * (depth // 8)) * h
                elif remaining is None:
                    return False
                elif tag == b"IDAT":
                    while data:
                        chunk = stream.decompress(data, min(remaining + 1, 1024**2))
                        remaining -= len(chunk)
                        if remaining < 0 or stream.unused_data:
                            return False
                        data = stream.unconsumed_tail
                elif tag == b"IEND":
                    return length == 0 and stream.eof and remaining == 0 and not f.read(1)
    except (struct.error, zlib.error):
        return False


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024**2), b""):
            digest.update(block)
    return digest.hexdigest()


def atomic_json(path, obj):
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{time.time_ns()}")
    with tmp.open("x", encoding="utf-8") as f:
        json.dump(obj, f, sort_keys=True, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def initialize(folder, identity):
    manifest = folder / "job.json"
    if manifest.is_file():
        if json.loads(manifest.read_text()) != identity:
            raise Stop("Project, worker, revision or render settings changed. Use a new output directory.")
    else:
        if any(p.name not in {".guard.lock", "PAUSE", ".DS_Store"} for p in folder.iterdir()):
            raise Stop("Choose an empty output directory. Existing files have no matching job.json.")
        atomic_json(manifest, identity)


def missing_frames(folder, numbers, edge):
    layout = folder / "size.json"
    if not layout.exists():
        if any(folder.glob("frame_*.png")):
            raise Stop("Missing size.json. Existing frames left untouched.")
        return numbers
    size = json.loads(layout.read_text())
    if len(size) != 2 or max(size) != edge or min(size) <= 0:
        raise Stop("Unexpected checkpoint dimensions. Use a new output directory.")
    missing = []
    for n in numbers:
        path = frame_path(folder, n)
        if png_ok(path, size):
            continue
        if path.exists():
            path.rename(path.with_suffix(f".{time.time_ns()}.partial"))
        missing.append(n)
    return missing


def stop_child(child):
    # Only signal the process we started. Never search for other Blender instances.
    # Blender can defer SIGINT until a whole batch has finished. The worker
    # publishes only complete PNGs, so a short TERM grace period is enough.
    for sig, seconds in ((signal.SIGTERM, 0.20), (signal.SIGKILL, 5.0)):
        if child.poll() is not None:
            return
        child.send_signal(sig)
        try:
            child.wait(timeout=seconds)
            return
        except subprocess.TimeoutExpired:
            pass
    raise Stop("Blender did not exit. Do not start a second render.")


def run_batch(cmd, folder, lock, memory, limit, timeout, batch):
    state = memory.pressure()
    if state != "normal":
        raise Stop(f"System memory pressure {state}. No Blender process started.")
    peak = 0.0
    label = ",".join(map(str, batch))
    with (folder / "blender.log").open("ab", buffering=0) as log, \
            (folder / "memory.tsv").open("a", buffering=1) as trace:
        if not trace.tell():
            print("time\tpid\tframes\tGiB\tpressure\tevent", file=trace)
        child = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT,
                                 pass_fds=(lock.fileno(),), start_new_session=True)
        try:
            last_progress = time.monotonic()
            last_bytes = os.fstat(log.fileno()).st_size
            while child.poll() is None:
                try:
                    used = memory.used(child.pid)
                    state = memory.pressure()
                except OSError:
                    if child.poll() is not None:
                        break
                    raise
                peak = max(used, peak)
                now = time.strftime("%Y-%m-%dT%H:%M:%S")
                event = "sample"
                if used >= limit:
                    event = "memory-limit"
                elif state != "normal":
                    event = "system-pressure"
                length = os.fstat(log.fileno()).st_size
                if length != last_bytes:
                    last_progress, last_bytes = time.monotonic(), length
                if timeout and time.monotonic() - last_progress > timeout:
                    event = "no-progress"
                print(now, child.pid, label, f"{used:.3f}", state, event, sep="\t", file=trace)
                if event != "sample":
                    raise Stop(f"{event} at {used:.2f} GiB, pressure={state}")
                time.sleep(POLL)
        finally:
            stop_child(child)
            print(time.strftime("%Y-%m-%dT%H:%M:%S"), child.pid, label,
                  f"{peak:.3f}", state, f"exit={child.returncode}", sep="\t", file=trace)
            print(f"Batch {label} | peak {peak:.2f} GiB | exit {child.returncode}", flush=True)
        if child.returncode:
            raise Stop("Blender exited unexpectedly. Inspect blender.log before resuming.")


def parser():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("blend", type=Path)
    p.add_argument("--output", required=True, type=Path, help="Dedicated checkpoint directory")
    p.add_argument("--frames", type=frames, required=True, help="Frame IDs, e.g. 1,17,29 or 1-8")
    p.add_argument("--resolution", type=str.lower, choices=EDGES, default="1080p")
    p.add_argument("--batch-size", type=int, default=BATCH)
    p.add_argument("--limit-gib", type=float, default=LIMIT, help="Sampled stop threshold (default 40)")
    p.add_argument("--samples", type=int, help="Optional Cycles sample override")
    p.add_argument("--device", type=str.upper, choices=("SCENE", "CPU", "METAL", "CUDA", "OPTIX", "HIP", "ONEAPI"), default="SCENE")
    p.add_argument("--blender", default=shutil.which("blender") or "/Applications/Blender.app/Contents/MacOS/Blender")
    p.add_argument("--revision", default="", help="Change output directory when external assets change")
    p.add_argument("--timeout", type=int, default=600, help="Seconds without log progress. 0 disables.")
    return p


def run(args):
    memory = monitor()
    import fcntl
    if not math.isfinite(args.limit_gib) or args.limit_gib <= 0 or args.batch_size < 1:
        raise Stop("Use a positive finite limit and batch size.")
    if args.timeout < 0 or (args.samples is not None and args.samples < 1):
        raise Stop("Invalid timeout or sample count.")
    blend = args.blend.expanduser().resolve(strict=True)
    if blend.suffix.lower() != ".blend" or not blend.is_file():
        raise Stop("Expected a Blender project.")
    executable = shutil.which(os.path.expanduser(args.blender))
    if not executable:
        raise Stop("Blender not found. Specify --blender with the executable path.")
    folder = args.output.expanduser().resolve()
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / ".guard.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Stop("This output directory is already rendering.") from None
        if (folder / "PAUSE").exists():
            raise Stop("PAUSE present. Move it away before resuming.")
        stamp = blend.stat()
        edge = EDGES[args.resolution]
        settings = {"edge": edge, "device": args.device, "samples": args.samples}
        identity = dict(settings, blend=sha256(blend), worker=sha256(WORKER), revision=args.revision)
        initialize(folder, identity)
        todo = missing_frames(folder, args.frames, edge)
        print(f"{len(todo)} missing of {len(args.frames)} | {args.limit_gib:g} GiB | batch {args.batch_size}", flush=True)
        for start in range(0, len(todo), args.batch_size):
            if (folder / "PAUSE").exists():
                raise Stop("Paused between batches.")
            stat = blend.stat()
            if (stat.st_size, stat.st_mtime_ns) != (stamp.st_size, stamp.st_mtime_ns):
                raise Stop("Project changed while rendering. Use a new output directory.")
            batch = todo[start:start + args.batch_size]
            job = dict(settings, folder=str(folder), frames=batch, parent=os.getpid())
            cmd = [executable, "-b", "--disable-autoexec", str(blend),
                   "--python-exit-code", "1", "-P", str(WORKER), "--", json.dumps(job)]
            run_batch(cmd, folder, lock, memory, args.limit_gib, args.timeout, batch)
            if missing_frames(folder, batch, edge):
                raise Stop("Missing or invalid PNG after rendering. Inspect blender.log.")
        print("All requested frames verified.")


def interrupted(*_):
    raise KeyboardInterrupt


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, interrupted)
    try:
        run(parser().parse_args())
    except (Stop, OSError, ValueError, KeyboardInterrupt) as exc:
        reason = str(exc).rstrip(".") or "interrupted"
        print(f"Stopped: {reason}. No automatic restart.", file=sys.stderr)
        sys.exit(2)
