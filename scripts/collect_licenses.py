"""Collect locally available license texts and build metadata for a portable folder."""

import argparse
import hashlib
import importlib.metadata
import json
import shutil
import ssl
import subprocess
import sys
from pathlib import Path

from PySide6 import __version__ as pyside_version
from PySide6.QtCore import qVersion

ROOT = Path(__file__).resolve().parents[1]


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="new portable output directory")
    args = parser.parse_args()
    output = args.output.resolve(strict=True)
    licenses = output / "licenses"
    licenses.mkdir(exist_ok=False)
    shutil.copy2(ROOT / "LICENSE", output / "LICENSE.txt")
    for name in ("GPL-3.0.txt", "LGPL-3.0.txt"):
        shutil.copy2(ROOT / "licenses" / name, licenses / name)
    shutil.copy2(Path(sys.base_prefix) / "LICENSE.txt", licenses / "Python-LICENSE.txt")
    runtime_crypto = Path(sys.base_prefix) / "DLLs" / "libcrypto-3-x64.dll"
    bundled_crypto = output / "_internal" / "libcrypto-3-x64.dll"
    runtime_ssl = Path(sys.base_prefix) / "DLLs" / "libssl-3-x64.dll"
    bundled_ssl = output / "_internal" / "libssl-3-x64.dll"
    openssl_line = ""
    if bundled_crypto.is_file():
        if (runtime_crypto.is_file() and runtime_ssl.is_file() and bundled_ssl.is_file() and
                sha256(runtime_crypto) == sha256(bundled_crypto) and sha256(runtime_ssl) == sha256(bundled_ssl) and
                ssl.OPENSSL_VERSION_INFO[0] == 3):
            openssl_dir = licenses / "openssl"
            openssl_dir.mkdir()
            shutil.copy2(ROOT / "licenses" / "openssl-3.5.9" / "LICENSE.txt", openssl_dir / "LICENSE.txt")
            if ssl.OPENSSL_VERSION.split()[1] == "3.5.9":
                shutil.copy2(ROOT / "licenses" / "openssl-3.5.9" / "README.md", openssl_dir / "README-3.5.9.md")
            openssl_line = (f"- Python 런타임과 일치하는 OpenSSL: {ssl.OPENSSL_VERSION}; "
                            "Apache-2.0 원문은 licenses/openssl/LICENSE.txt.\n"
                            "  원본과 빌드 정보: https://www.openssl-library.org/source/ .\n")
        else:
            openssl_line = "- 번들 OpenSSL DLL과 Python 런타임의 출처·버전을 추가 확인해야 합니다.\n"

    binary_files = sorted(p for p in (output / "_internal").rglob("*")
                          if p.is_file() and p.suffix.lower() in (".dll", ".pyd"))
    (output / "BUNDLED_BINARIES.sha256").write_text(
        "".join(f"{sha256(p)}  {p.relative_to(output).as_posix()}\n" for p in binary_files), encoding="utf-8")

    result = subprocess.run(["cargo", "metadata", "--locked", "--format-version", "1",
                             "--manifest-path", str(ROOT / "core" / "Cargo.toml")],
                            capture_output=True, text=True, encoding="utf-8", check=True)
    metadata = json.loads(result.stdout)
    rust_dir = licenses / "rust"
    rust_dir.mkdir()
    rust_lines = []
    for package in sorted((p for p in metadata["packages"] if p["source"]), key=lambda p: p["name"]):
        directory = Path(package["manifest_path"]).parent
        files = [p for p in directory.iterdir() if p.is_file() and
                 p.name.lower().startswith(("license", "copying", "notice"))]
        if not files:
            raise RuntimeError(f"No local license text for {package['name']} {package['version']}")
        destination = rust_dir / f"{package['name']}-{package['version']}"
        destination.mkdir()
        for file in files:
            shutil.copy2(file, destination / file.name)
        rust_lines.append(f"- {package['name']} {package['version']}: {package['license'] or 'see files'}")

    contents = f"""# 제3자 라이선스 정보

이 문서는 빌드 환경에서 수집한 라이선스 정보입니다.
gaviEditor 자체의 라이선스는 같은 폴더의 LICENSE.txt(MIT License)이며, 개인·기업·상업적 환경에서 무료로 사용·수정·배포할 수 있습니다.
이 포터블 배포본은 UI 프레임워크로 PySide6 / Qt (LGPL-3.0)를 동적 링크(`_internal/` 아래 별도 DLL)로 사용하며, 사용하는 Qt 모듈(`QtCore`, `QtGui`, `QtWidgets`, `QtNetwork`)은 모두 LGPL-3.0 대상입니다. 사용자는 LGPL-3.0 조건에 따라 호환되는 Qt/PySide6 라이브러리를 교체해 실행할 수 있습니다.

- CPython {sys.version.split()[0]}: licenses/Python-LICENSE.txt 참조.
- PySide6 {pyside_version}, Shiboken6 {importlib.metadata.version('shiboken6')}, Qt {qVersion()}:
  licenses/LGPL-3.0.txt, licenses/GPL-3.0.txt 및 다음 원본 문서 참조:
  https://doc.qt.io/qtforpython-6/licenses.html
  https://doc.qt.io/qt-6/licensing.html
  https://doc.qt.io/qt-6/licenses-used-in-qt.html
  소스: https://download.qt.io/official_releases/QtForPython/ 및
  https://download.qt.io/official_releases/qt/ .
- PyInstaller {importlib.metadata.version('PyInstaller')}: 빌드 도구. 라이선스:
  https://pyinstaller.org/en/stable/license.html .
{openssl_line}

아래 Rust 목록에는 실행 시 사용하는 의존성 외에 빌드 전용 및 다른 플랫폼
의존성도 포함됩니다. 각 패키지의 라이선스 파일은 licenses/rust/에 있습니다.

{chr(10).join(rust_lines)}

Qt와 Python 바이너리에는 추가 제3자 구성 요소가 포함될 수 있습니다. 이 빌드를
공개 배포하기 전에 실제 포함된 바이너리별 고지와 소스 제공을 추가 확인해야 합니다.
동봉된 BUNDLED_BINARIES.sha256은 DLL과 확장의 목록 및 해시이며 SBOM은 아닙니다.
"""
    (output / "THIRD_PARTY.md").write_text(contents, encoding="utf-8")


if __name__ == "__main__":
    main()
