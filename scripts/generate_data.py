"""Generate reproducible local test data without overwriting existing files."""

import argparse
from pathlib import Path

SIZES = {"1MB": 1024**2, "100MB": 100 * 1024**2, "1GB": 1024**3, "10GB": 10 * 1024**3}
PATTERN = "alpha 한글 😀\r\nbeta\ngamma\r".encode()
SMALL = {
    "empty.txt": b"",
    "no-newline.txt": "newline 없는 UTF-8 😀".encode(),
    "mixed-newlines.txt": "first\r\n둘째\nthird\rlast".encode(),
    "invalid-utf8.txt": b"valid\n\xff\xfe\xc3(\r\nend",
    "long-line.txt": b"x" * (1024 * 1024) + b"\nend",
}


def write_pattern(path: Path, size: int) -> None:
    # Exclusive creation is atomic; no flag ever permits replacement.
    with path.open("xb") as output:
        block = PATTERN * (1024 * 1024 // len(PATTERN))
        remaining = size
        while remaining:
            count = min(remaining, len(block))
            chunk = block[:count]
            if count < len(block):
                chunk = chunk.decode("utf-8", errors="ignore").encode("utf-8")
                chunk += b" " * (count - len(chunk))
            output.write(chunk)
            remaining -= len(chunk)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output_dir", type=Path, help="destination directory")
    parser.add_argument("--size", choices=SIZES, help="generate one explicitly selected large file")
    args = parser.parse_args()
    args.output_dir.mkdir(parents=True, exist_ok=True)
    if args.size:
        path = args.output_dir / f"generated-{args.size}.txt"
        write_pattern(path, SIZES[args.size])
        print(f"{path}: {path.stat().st_size} bytes")
    else:
        # Preflight avoids a partially created set when any target already exists.
        paths = [args.output_dir / name for name in SMALL]
        for path in paths:
            if path.exists() or path.is_symlink():
                parser.error(f"refusing to overwrite {path}")
        for path, data in zip(paths, SMALL.values()):
            with path.open("xb") as output:
                output.write(data)
            print(f"{path}: {len(data)} bytes")


if __name__ == "__main__":
    main()
