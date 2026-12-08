"""Generate winget 1.6.0 manifest files for a gaviEditor GitHub Release."""

from __future__ import annotations

import argparse
from pathlib import Path

PACKAGE_ID = "Seohd99.GaviEditor"
MANIFEST_VERSION = "1.6.0"


def build_manifests(version: str, setup_url: str, setup_sha256: str) -> dict[str, str]:
    sha_upper = setup_sha256.strip().upper()
    if len(sha_upper) != 64 or any(ch not in "0123456789ABCDEF" for ch in sha_upper):
        raise ValueError(f"Expected 64-character hex SHA-256, got: {setup_sha256!r}")

    version_yaml = (
        f"PackageIdentifier: {PACKAGE_ID}\n"
        f"PackageVersion: {version}\n"
        "DefaultLocale: ko-KR\n"
        "ManifestType: version\n"
        f"ManifestVersion: {MANIFEST_VERSION}\n"
    )

    installer_yaml = (
        f"PackageIdentifier: {PACKAGE_ID}\n"
        f"PackageVersion: {version}\n"
        "InstallerType: inno\n"
        "Scope: user\n"
        "UpgradeBehavior: install\n"
        "Installers:\n"
        "  - Architecture: x64\n"
        f"    InstallerUrl: {setup_url}\n"
        f"    InstallerSha256: {sha_upper}\n"
        "ManifestType: installer\n"
        f"ManifestVersion: {MANIFEST_VERSION}\n"
    )

    ko_locale_yaml = (
        f"PackageIdentifier: {PACKAGE_ID}\n"
        f"PackageVersion: {version}\n"
        "PackageLocale: ko-KR\n"
        "Publisher: gaviEditor contributors\n"
        "PublisherUrl: https://github.com/Seohd99/GaviEditor\n"
        "PublisherSupportUrl: https://github.com/Seohd99/GaviEditor/issues\n"
        "PackageName: gaviEditor\n"
        "PackageUrl: https://github.com/Seohd99/GaviEditor\n"
        "License: MIT\n"
        "LicenseUrl: https://github.com/Seohd99/GaviEditor/blob/main/LICENSE\n"
        "ShortDescription: Windows를 위한 빠르고 가벼운 오픈소스 대용량 텍스트·CSV 에디터\n"
        "Description: >-\n"
        "  Rust 코어 엔진과 PySide6 UI를 분리해 대용량 텍스트·로그·CSV 파일을\n"
        "  제한된 청크 단위로 빠르게 읽고 편집하는 Windows 데스크톱 에디터입니다.\n"
        "Tags:\n"
        "  - text-editor\n"
        "  - csv\n"
        "  - large-files\n"
        "  - rust\n"
        "  - pyside6\n"
        "ManifestType: defaultLocale\n"
        f"ManifestVersion: {MANIFEST_VERSION}\n"
    )

    en_locale_yaml = (
        f"PackageIdentifier: {PACKAGE_ID}\n"
        f"PackageVersion: {version}\n"
        "PackageLocale: en-US\n"
        "Publisher: gaviEditor contributors\n"
        "PublisherUrl: https://github.com/Seohd99/GaviEditor\n"
        "PublisherSupportUrl: https://github.com/Seohd99/GaviEditor/issues\n"
        "PackageName: gaviEditor\n"
        "PackageUrl: https://github.com/Seohd99/GaviEditor\n"
        "License: MIT\n"
        "LicenseUrl: https://github.com/Seohd99/GaviEditor/blob/main/LICENSE\n"
        "ShortDescription: A fast, lightweight, open-source large text and CSV editor for Windows\n"
        "Description: >-\n"
        "  A Windows desktop editor built with a Rust core engine and PySide6 UI\n"
        "  for opening and editing multi-gigabyte text, log, and CSV files in bounded chunks.\n"
        "Tags:\n"
        "  - text-editor\n"
        "  - csv\n"
        "  - large-files\n"
        "  - rust\n"
        "  - pyside6\n"
        "ManifestType: locale\n"
        f"ManifestVersion: {MANIFEST_VERSION}\n"
    )

    return {
        f"{PACKAGE_ID}.yaml": version_yaml,
        f"{PACKAGE_ID}.installer.yaml": installer_yaml,
        f"{PACKAGE_ID}.locale.ko-KR.yaml": ko_locale_yaml,
        f"{PACKAGE_ID}.locale.en-US.yaml": en_locale_yaml,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", required=True, help="Package version without leading 'v', e.g. 0.1.0-alpha.2")
    parser.add_argument("--setup-url", required=True, help="HTTPS URL to the GitHub Release Inno Setup .exe asset")
    parser.add_argument("--setup-sha256", required=True, help="64-char hex SHA-256 checksum of the setup .exe")
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=None,
        help="Output directory (defaults to dist/winget/manifests/s/Seohd99/GaviEditor/<version>)",
    )
    args = parser.parse_args()

    out_dir = args.out_dir
    if out_dir is None:
        out_dir = Path("dist") / "winget" / "manifests" / "s" / "Seohd99" / "GaviEditor" / args.version
    out_dir.mkdir(parents=True, exist_ok=True)

    manifests = build_manifests(args.version, args.setup_url, args.setup_sha256)
    for filename, content in manifests.items():
        (out_dir / filename).write_text(content, encoding="utf-8", newline="\n")

    print(f"Generated {len(manifests)} winget manifests in: {out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
