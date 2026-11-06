"""Measure gavi_core.FileReader in a fresh child process; output JSON."""

import argparse
import json
import math
import os
import random
import subprocess
import sys
import time


def peak_memory_bytes() -> int:
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        class Counters(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        psapi = ctypes.WinDLL("psapi", use_last_error=True)
        kernel.GetCurrentProcess.restype = wintypes.HANDLE
        psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(Counters), wintypes.DWORD]
        psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
        counters = Counters()
        counters.cb = ctypes.sizeof(counters)
        if not psapi.GetProcessMemoryInfo(kernel.GetCurrentProcess(), ctypes.byref(counters), counters.cb):
            raise ctypes.WinError(ctypes.get_last_error())
        return counters.PeakWorkingSetSize
    import resource
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return int(rss if sys.platform == "darwin" else rss * 1024)


def measure(args: argparse.Namespace) -> dict:
    import gavi_core

    start = time.perf_counter_ns()
    reader = gavi_core.FileReader(args.path)
    open_ms = (time.perf_counter_ns() - start) / 1e6
    size = reader.size
    start = time.perf_counter_ns()
    first = reader.read(0, min(args.read_size, size))
    first_read_ms = (time.perf_counter_ns() - start) / 1e6
    if len(first) != min(args.read_size, size):
        raise RuntimeError("short first read")
    rng = random.Random(args.seed)
    samples = []
    total = 0
    for _ in range(args.reads):
        offset = rng.randrange(size) if size else 0
        length = min(args.read_size, size - offset)
        start = time.perf_counter_ns()
        data = reader.read(offset, length)
        samples.append((time.perf_counter_ns() - start) / 1e6)
        if len(data) != length:
            raise RuntimeError(f"short read at {offset}: expected {length}, got {len(data)}")
        total += len(data)
    samples.sort()
    return {
        "path": os.path.abspath(args.path), "file_size_bytes": size,
        "open_ms": open_ms, "first_read_ms": first_read_ms,
        "first_read_bytes": len(first), "random_reads": args.reads,
        "random_read_size_bytes": args.read_size, "random_read_bytes_total": total,
        "random_latency_median_ms": (samples[(len(samples) - 1) // 2] + samples[len(samples) // 2]) / 2,
        "random_latency_p95_ms": samples[math.ceil(len(samples) * 0.95) - 1],
        "peak_process_rss_bytes": peak_memory_bytes(), "seed": args.seed,
    }


def positive(value: str) -> int:
    number = int(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("must be positive")
    return number


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", help="file to measure")
    parser.add_argument("--reads", type=positive, default=100)
    parser.add_argument("--read-size", type=positive, default=4096)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.worker:
        print(json.dumps(measure(args), ensure_ascii=False))
        return
    command = [sys.executable, os.path.abspath(__file__), args.path, "--reads", str(args.reads),
               "--read-size", str(args.read_size), "--seed", str(args.seed), "--worker"]
    result = subprocess.run(command, text=True, encoding="utf-8", capture_output=True, check=False)
    if result.returncode:
        sys.stderr.write(result.stderr)
        raise SystemExit(result.returncode)
    print(json.dumps(json.loads(result.stdout), indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
