import hashlib
import os
import shutil
import ssl
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.skipif(sys.platform != "win32", reason="portable bundle targets Windows")
def test_collect_portable_license_files(tmp_path):
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen")
    internal = tmp_path / "_internal"
    internal.mkdir()
    (internal / "sample.dll").write_bytes(b"sample binary")
    subprocess.run([sys.executable, str(ROOT / "scripts" / "collect_licenses.py"), str(tmp_path)],
                   cwd=ROOT, env=env, check=True, capture_output=True, timeout=60)
    assert (tmp_path / "LICENSE.txt").read_bytes() == (ROOT / "LICENSE").read_bytes()
    for name in ("GPL-3.0.txt", "LGPL-3.0.txt", "Python-LICENSE.txt"):
        assert (tmp_path / "licenses" / name).stat().st_size > 1000
    manifest = (tmp_path / "THIRD_PARTY.md").read_text(encoding="utf-8")
    assert "PySide6" in manifest and "CPython" in manifest and "pyo3 " in manifest
    assert list((tmp_path / "licenses" / "rust").glob("pyo3-*/LICENSE*"))
    inventory = (tmp_path / "BUNDLED_BINARIES.sha256").read_text(encoding="utf-8")
    assert f"{hashlib.sha256(b'sample binary').hexdigest()}  _internal/sample.dll" in inventory


@pytest.mark.skipif(sys.platform != "win32" or ssl.OPENSSL_VERSION_INFO[0] != 3,
                    reason="OpenSSL 3 Windows bundle required")
def test_collect_matching_python_openssl_license(tmp_path):
    internal = tmp_path / "_internal"
    internal.mkdir()
    for name in ("libcrypto-3-x64.dll", "libssl-3-x64.dll"):
        source = Path(sys.base_prefix) / "DLLs" / name
        if not source.is_file():
            pytest.skip("Python OpenSSL DLLs are not present")
        shutil.copy2(source, internal / name)
    subprocess.run([sys.executable, str(ROOT / "scripts" / "collect_licenses.py"), str(tmp_path)],
                   cwd=ROOT, check=True, capture_output=True, timeout=60)
    assert (tmp_path / "licenses" / "openssl" / "LICENSE.txt").read_bytes() == (
        ROOT / "licenses" / "openssl-3.5.9" / "LICENSE.txt").read_bytes()
    assert ssl.OPENSSL_VERSION in (tmp_path / "THIRD_PARTY.md").read_text(encoding="utf-8")
    if ssl.OPENSSL_VERSION.split()[1] == "3.5.9":
        assert (tmp_path / "licenses" / "openssl" / "README-3.5.9.md").is_file()
