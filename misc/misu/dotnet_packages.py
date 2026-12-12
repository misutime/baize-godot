"""Validate and publish the source-versioned packages used by local Godot projects."""

import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

PACKAGE_IDS = ("Godot.NET.Sdk", "GodotSharp", "GodotSharpEditor", "Godot.SourceGenerators")


def validate_packages(directory: Path, version: str) -> tuple[Path, ...]:
    packages = tuple(directory / f"{package_id}.{version}.nupkg" for package_id in PACKAGE_IDS)
    for package_id, path in zip(PACKAGE_IDS, packages):
        if not path.is_file():
            raise RuntimeError(f"Missing staged NuGet package: {path}")
        with zipfile.ZipFile(path) as archive:
            errors = archive.testzip()
            if errors:
                raise RuntimeError(f"Corrupt entry in {path.name}: {errors}")
            spec = ET.fromstring(archive.read(f"{package_id}.nuspec"))
        identity = spec.findtext("./{*}metadata/{*}id")
        actual_version = spec.findtext("./{*}metadata/{*}version")
        if (identity, actual_version) != (package_id, version):
            raise RuntimeError(f"Unexpected NuGet identity in {path.name}: {identity}/{actual_version}")
    return packages


def publish(feed: Path, version: str, packages: tuple[Path, ...]) -> tuple[Path, ...]:
    if feed.resolve() != feed:
        raise RuntimeError(f"Unexpected local NuGet feed path: {feed}")
    feed.mkdir(parents=True, exist_ok=True)

    # Repacking can change ZIP metadata and invalidate hashes in packages.lock.json.
    # Publish the SDK last so it only becomes available after its dependencies.
    moved = []
    try:
        for package in reversed(packages):
            for source in (package.with_suffix(".snupkg"), package):
                destination = feed / source.name
                if destination.exists() or not source.is_file():
                    continue
                source.rename(destination)
                moved.append((source, destination))
        return validate_packages(feed, version)
    except Exception:
        for source, destination in reversed(moved):
            destination.rename(source)
        raise
