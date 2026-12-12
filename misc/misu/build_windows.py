#!/usr/bin/env python3
"""Build and verify the Windows x86_64 Godot editor, optionally with .NET."""

import argparse
import datetime
import hashlib
import json
import os
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from tempfile import mkdtemp

import dotnet_packages
from dotnet_docs import localize

ROOT = Path(__file__).resolve().parents[2]
OUTPUT = ROOT / "bin" / "misu"
EXECUTABLE = "godot.windows.editor.x86_64.exe"
RUNTIME_FILES = (EXECUTABLE, "godot.windows.editor.x86_64.console.exe", "D3D12Core.dll", "d3d12SDKLayers.dll")
MANIFEST = OUTPUT / "editor-build.json"
DOTNET_EXECUTABLE = "godot.windows.editor.x86_64.mono.exe"
DOTNET_CONSOLE = "godot.windows.editor.x86_64.mono.console.exe"
DOTNET_FEED = ROOT / "bin/GodotSharp/Tools/nupkgs"
PACKAGE_LOCALES = {"zh_Hans": "zh-hans", "en": "en"}

SMOKE_SCRIPT = """extends SceneTree

func _initialize() -> void:
    call_deferred("_verify")

func _verify() -> void:
    var expect_csharp := "dotnet" in OS.get_cmdline_user_args()
    if not ClassDB.class_exists("GDScript") or ClassDB.class_exists("CSharpScript") != expect_csharp:
        push_error("Script languages do not match the requested editor build.")
        quit(1)
        return
    var node := Node3D.new()
    root.add_child(node)
    node.position = Vector3(1, 2, 3)
    if node.global_position != Vector3(1, 2, 3):
        quit(1)
        return
    var script := GDScript.new()
    script.source_code = "extends RefCounted\\nfunc answer():\\n    return 42\\n"
    if script.reload() != OK:
        quit(1)
        return
    var instance = script.new()
    if instance.answer() != 42:
        quit(1)
        return
    if expect_csharp:
        print("MISU_DOTNET_SMOKE_OK: GDScript execution and CSharpScript registration")
    else:
        print("MISU_NATIVE_SMOKE_OK: GDScript, Node3D, runtime compilation; no CSharpScript")
    quit(0)
"""


def git(*args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=ROOT, encoding="utf-8").strip()


def digest(path: Path) -> str:
    checksum = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            checksum.update(chunk)
    return checksum.hexdigest()


def source_state() -> str:
    checksum = hashlib.sha256(git("rev-parse", "HEAD").encode())
    checksum.update(subprocess.check_output(["git", "diff", "--binary", "HEAD", "--"], cwd=ROOT))
    untracked = subprocess.check_output(["git", "ls-files", "--others", "--exclude-standard", "-z"], cwd=ROOT)
    for name in sorted(filter(None, untracked.split(b"\0"))):
        checksum.update(name + b"\0")
        checksum.update(digest(ROOT / os.fsdecode(name)).encode())
    return checksum.hexdigest()


def run_logged(command: list[str], log: Path, extra_environment: dict[str, str] | None = None) -> None:
    log.parent.mkdir(parents=True, exist_ok=True)
    print(f"Running: {subprocess.list2cmdline(command)}", flush=True)
    print(f"Log: {log}", flush=True)
    environment = os.environ.copy()
    environment.update(PYTHONUTF8="1", PYTHONUNBUFFERED="1", VSLANG="1033")
    if extra_environment:
        environment.update(extra_environment)
    with log.open("w", encoding="utf-8", newline="\n") as stream:
        with subprocess.Popen(
            command,
            cwd=ROOT,
            env=environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        ) as process:
            assert process.stdout is not None
            for line in process.stdout:
                stream.write(line)
                stream.flush()
                print(line, end="", flush=True)
            result = process.wait()
    if result:
        raise RuntimeError(f"Command failed with exit code {result}; see {log}")


def check_dependencies() -> Path:
    if sys.platform != "win32":
        raise RuntimeError("This entry point builds Windows with MSVC; run it from Windows.")
    if (ROOT / "custom.py").exists():
        raise RuntimeError("custom.py can override upstream defaults; inspect it before using this native build entry.")
    local_appdata = os.environ.get("LOCALAPPDATA")
    if not local_appdata:
        raise RuntimeError("LOCALAPPDATA is required to find the official build dependencies.")
    deps = Path(local_appdata) / "Godot" / "build_deps"
    required = {
        "install_d3d12_sdk_windows.py": ("mesa-x86_64-msvc", "agility_sdk"),
        "install_accesskit.py": ("accesskit",),
        "install_angle.py": ("angle-x86_64-msvc",),
    }
    missing = [
        f"python misc/scripts/{installer}"
        for installer, folders in required.items()
        if any(not (deps / folder).is_dir() for folder in folders)
    ]
    if missing:
        raise RuntimeError("Install the missing upstream dependencies first:\n" + "\n".join(missing))
    return deps


def build_dotnet_assemblies(
    console: Path, logs: Path, stamp: str, version_status: str, doc_locale: str, feed: Path
) -> tuple[str, Path | None]:
    glue_command = [str(console), "--headless", "--generate-mono-glue", "modules/mono/glue"]
    environment = {
        "GODOT_VERSION_STATUS": version_status,
        "BAIZE_CSHARP_LOCALIZED_SOURCES": "",
        "BAIZE_CSHARP_NUGET_OUTPUT": str(feed),
    }
    if doc_locale == "zh_Hans":
        glue_command[2:2] = ["--language", doc_locale]
        environment["BAIZE_CSHARP_LOCALIZED_SOURCES"] = str(localize.prepare_sources(ROOT, OUTPUT))
    run_logged(glue_command, logs / f"dotnet-glue-{stamp}.log")
    if doc_locale == "zh_Hans":
        localize.localize_generated_obsolete(ROOT)
    run_logged(
        [
            sys.executable,
            "modules/mono/build_scripts/build_assemblies.py",
            "--godot-output-dir",
            "bin",
            "--godot-platform=windows",
        ],
        logs / f"dotnet-assemblies-{stamp}.log",
        environment,
    )
    properties = ET.parse(ROOT / "modules" / "mono" / "SdkPackageVersions.props")
    package_version = properties.findtext("./PropertyGroup/PackageVersion_Godot_NET_Sdk")
    if package_version is None or not package_version.endswith(f"-{version_status}"):
        raise RuntimeError("The generated Godot .NET SDK version does not match this build.")
    report = localize.localize_build(ROOT, OUTPUT, feed, stamp, package_version) if doc_locale == "zh_Hans" else None
    return package_version, report


def build(jobs: int, dotnet: bool = False, doc_locale: str | None = None) -> None:
    check_dependencies()
    doc_locale = doc_locale or ("zh_Hans" if dotnet else "en")
    staging = Path(mkdtemp(prefix="nuget-", dir=OUTPUT)) if dotnet else None
    try:
        build_editor(jobs, doc_locale, staging)
    finally:
        if staging is not None and staging.resolve().parent == OUTPUT.resolve():
            try:
                shutil.rmtree(staging)
            except OSError as error:
                print(f"Temporary NuGet build files remain in {staging}: {error}", file=sys.stderr)


def build_editor(jobs: int, doc_locale: str, staging: Path | None) -> None:
    dotnet = staging is not None
    if dotnet:
        try:
            sdk = subprocess.check_output(["dotnet", "--version"], cwd=ROOT / "modules" / "mono", text=True).strip()
        except (OSError, subprocess.CalledProcessError) as error:
            raise RuntimeError("Install the .NET SDK required by modules/mono/global.json.") from error
        print(f".NET SDK: {sdk}", flush=True)
    initial_state = source_state()
    executable = ROOT / "bin" / (DOTNET_EXECUTABLE if dotnet else EXECUTABLE)
    runtime_files = (DOTNET_EXECUTABLE, DOTNET_CONSOLE, *RUNTIME_FILES[2:]) if dotnet else RUNTIME_FILES
    log_prefix = "dotnet-" if dotnet else ""
    logs = OUTPUT / "logs"
    command = [
        sys.executable,
        "-m",
        "SCons",
        "platform=windows",
        "target=editor",
        "arch=x86_64",
        f"module_mono_enabled={'yes' if dotnet else 'no'}",
        "module_gdscript_enabled=yes",
        "d3d12=yes",
        "accesskit=yes",
        "angle=yes",
        f"-j{jobs}",
    ]
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    run_logged(command, logs / f"{log_prefix}editor-{stamp}.log", {"BAIZE_CSHARP_DOC_LOCALE": doc_locale})

    enabled = (ROOT / "modules" / "modules_enabled.gen.h").read_text(encoding="utf-8")
    if "#define MODULE_GDSCRIPT_ENABLED" not in enabled or ("#define MODULE_MONO_ENABLED" in enabled) != dotnet:
        raise RuntimeError("Generated module configuration does not match the requested editor build.")
    for name in runtime_files:
        if not (ROOT / "bin" / name).is_file():
            raise RuntimeError(f"Build did not produce the expected runtime file: {name}")
    if staging is not None:
        staged_feed = staging / "packages"
        version_status = f"misu.{PACKAGE_LOCALES[doc_locale]}.g{initial_state[:16]}.local"
        package_version, doc_report = build_dotnet_assemblies(
            ROOT / "bin" / DOTNET_CONSOLE, logs, stamp, version_status, doc_locale, staged_feed
        )
        packages = dotnet_packages.validate_packages(staged_feed, package_version)
    version = subprocess.check_output([str(executable), "--headless", "--version"], cwd=ROOT, encoding="utf-8").strip()
    smoke = OUTPUT / f"{log_prefix}smoke"
    smoke.mkdir(parents=True, exist_ok=True)
    (smoke / "project.godot").write_text(
        'config_version=5\n[application]\nconfig/name="Editor build smoke"\n', encoding="utf-8", newline="\n"
    )
    script = smoke / "native_smoke.gd"
    script.write_text(SMOKE_SCRIPT, encoding="utf-8", newline="\n")
    smoke_command = [str(executable), "--headless", "--path", str(smoke), "--script", str(script)]
    if dotnet:
        smoke_command.extend(("--", "dotnet"))
    run_logged(smoke_command, logs / f"{log_prefix}smoke-{stamp}.log")
    if source_state() != initial_state:
        raise RuntimeError("Source files changed during the build; rerun to verify a consistent source tree.")
    manifest = {
        "source_commit": git("rev-parse", "HEAD"),
        "source_state": initial_state,
        "working_tree_status": git("status", "--porcelain=v1"),
        "engine_version": version,
        "built_at_utc": stamp,
        "command": command,
        "runtime_sha256": {name: digest(ROOT / "bin" / name) for name in runtime_files},
        "validation": "GDScript execution, Node3D transforms, runtime script compilation",
    }
    if staging is not None:
        published = dotnet_packages.publish(DOTNET_FEED, package_version, packages)
        manifest["nuget_version"] = package_version
        manifest["doc_locale"] = doc_locale
        manifest["nuget_sha256"] = {package.name: digest(package) for package in published}
        if doc_report:
            manifest["doc_report"] = doc_report.relative_to(ROOT).as_posix()
        manifest["validation"] += "; CSharpScript registered"
        print(f"Verified four local NuGet packages at {package_version}.", flush=True)
    else:
        manifest["validation"] += "; no CSharpScript"
    manifest_path = MANIFEST.with_name(f"{log_prefix}{MANIFEST.name}")
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    print(f"Verified editor: {version}\nRun: {executable}", flush=True)


def package() -> Path:
    deps = check_dependencies()
    if not MANIFEST.is_file():
        raise RuntimeError("No verified build record exists; run the build action first.")
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    if manifest["source_commit"] != git("rev-parse", "HEAD"):
        raise RuntimeError("HEAD changed after the verified build; rebuild before packaging.")
    if manifest["source_state"] != source_state():
        raise RuntimeError("Source files changed after verification; rebuild before packaging.")
    for name, expected in manifest["runtime_sha256"].items():
        if digest(ROOT / "bin" / name) != expected:
            raise RuntimeError(f"Runtime file changed after verification: {name}")
    agility_license = deps / "agility_sdk" / "LICENSE.txt"
    if not agility_license.is_file():
        raise RuntimeError(f"Missing Agility SDK license: {agility_license}")

    version = manifest["engine_version"].split(".custom_build", 1)[0]
    name = f"godot-{version}-windows.x86_64-{manifest['source_commit'][:10]}"
    archive = OUTPUT / "packages" / f"{name}.zip"
    archive.parent.mkdir(parents=True, exist_ok=True)
    files = {entry: ROOT / "bin" / entry for entry in RUNTIME_FILES}
    files.update({entry: ROOT / entry for entry in ("LICENSE.txt", "COPYRIGHT.txt", "AUTHORS.md")})
    files["licenses/Direct3D12-Agility-SDK-LICENSE.txt"] = agility_license
    files["build-info.json"] = MANIFEST
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as output:
        for entry, source in files.items():
            output.write(source, arcname=f"{name}/{entry}")
        output.writestr(f"{name}/_sc_", "")
    checksum = archive.with_suffix(".zip.sha256")
    checksum.write_text(f"{digest(archive)}  {archive.name}\n", encoding="utf-8", newline="\n")
    print(f"Package: {archive}", flush=True)
    print(f"SHA-256: {checksum}", flush=True)
    return archive


def positive_jobs(value: str) -> int:
    jobs = int(value)
    if jobs < 1:
        raise argparse.ArgumentTypeError("jobs must be positive")
    return jobs


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", nargs="?", choices=("build", "package", "all"), default="build")
    parser.add_argument("--dotnet", action="store_true", help="Build the .NET editor and local NuGet packages")
    parser.add_argument("--doc-locale", choices=("en", "zh_Hans"), help="Language of .NET API documentation (default: zh_Hans)")
    parser.add_argument("--jobs", type=positive_jobs, default=min(os.cpu_count() or 1, 16))
    args = parser.parse_args()
    if args.dotnet and args.action != "build":
        parser.error("--dotnet is supported by the build action")
    if args.doc_locale == "zh_Hans" and not args.dotnet:
        parser.error("--doc-locale zh_Hans requires --dotnet")
    try:
        if sys.platform != "win32":
            raise RuntimeError("This entry point builds Windows with MSVC; run it from Windows.")
        import msvcrt

        OUTPUT.mkdir(parents=True, exist_ok=True)
        with (OUTPUT / "windows-build.lock").open("a+b") as lock:
            lock.seek(0)
            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as error:
                raise RuntimeError("Another Windows editor build or package operation is already running.") from error
            if args.action in ("build", "all"):
                build(args.jobs, args.dotnet, args.doc_locale)
            if args.action in ("package", "all"):
                package()
    except (OSError, RuntimeError, subprocess.CalledProcessError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
