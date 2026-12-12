"""Localize the Windows .NET build outputs without changing the upstream documentation sources."""

import copy
import csv
import hashlib
import json
import re
import subprocess
import xml.etree.ElementTree as ET
import zipfile
from collections import Counter
from pathlib import Path
from tempfile import NamedTemporaryFile

CATALOGS = Path(__file__).resolve().parent
API_ASSEMBLIES = ("GodotSharp", "GodotSharpEditor")
HAN = re.compile(r"[㐀-鿿]")
WORDS = re.compile(r"[A-Za-z]{2,}")
DIAGNOSTIC_ID = re.compile(r'\bid:\s*"(GD\d+)"')
DIAGNOSTIC = re.compile(
    r'(new DiagnosticDescriptor\(id:\s*"(?P<id>GD\d+)",\s+title:\s*)(\$?"[^\n]*"),'
    r'(\s+messageFormat:\s*)(\$?"[^\n]*"),'
    r'(\s+category:[^\n]*\s+DiagnosticSeverity\.[^\n]*\s+isEnabledByDefault:[^\n]*\s*)'
    r'(\$?"[^\n]*")(?=,\s+helpLinkUri:)'
)
PLACEHOLDERS = re.compile(r"\{(\d+)(?:[^{}]*)\}")
CACHED_NAME = re.compile(r"Cached name for the '([^']+)' (method|property|signal)\.")
OBSOLETE = re.compile(r'\[Obsolete\(("(?:\\.|[^"\\])*")')
BLOCK_TAGS = ("para", "item", "description", "term")
CODE_TAGS = ("c", "code", "see", "seealso", "paramref", "typeparamref", "inheritdoc")


def load_strings() -> dict:
    return json.loads((CATALOGS / "strings.zh_Hans.json").read_text(encoding="utf-8"))


def write_if_changed(path: Path, content: str) -> None:
    if not path.exists() or path.read_text(encoding="utf-8") != content:
        path.write_text(content, encoding="utf-8", newline="\n")


def prepare_sources(root: Path, output: Path) -> Path:
    strings = load_strings()
    destination = output / "dotnet-docs" / "generated-sources"
    destination.mkdir(parents=True, exist_ok=True)
    generator = root / "modules/mono/editor/Godot.NET.Sdk/Godot.SourceGenerators/Common.cs"
    source = generator.read_text(encoding="utf-8-sig")
    translated_ids = set()

    def replace_diagnostic(match: re.Match) -> str:
        diagnostic_id = match["id"]
        if diagnostic_id not in strings["diagnostics"]:
            return match[0]
        title, message, description = strings["diagnostics"][diagnostic_id]
        for group, localized in ((3, title), (5, message), (7, description)):
            if Counter(PLACEHOLDERS.findall(match[group])) != Counter(PLACEHOLDERS.findall(localized)):
                raise RuntimeError(f"Formatting placeholders do not match in {diagnostic_id}.")
        translated_ids.add(diagnostic_id)
        title, message, description = (json.dumps(text, ensure_ascii=False) for text in (title, message, description))
        return f"{match[1]}{title},{match[4]}{message},{match[6]}{description}"

    localized = DIAGNOSTIC.sub(replace_diagnostic, source)
    write_if_changed(destination / "Common.cs", localized)
    diagnostic_ids = set(DIAGNOSTIC_ID.findall(source))
    write_if_changed(
        destination / "diagnostics.json",
        json.dumps({"translated": sorted(translated_ids), "fallback": sorted(diagnostic_ids - translated_ids)}, indent=2),
    )

    extensions = root / "modules/mono/glue/GodotSharp/GodotSharp/Core/StringExtensions.cs"
    source = extensions.read_text(encoding="utf-8-sig")
    for english, chinese in strings["obsolete"].items():
        source = source.replace(f"[Obsolete({json.dumps(english)})]", f"[Obsolete({json.dumps(chinese, ensure_ascii=False)})]")
    write_if_changed(destination / "StringExtensions.cs", source)
    print(f"Godot diagnostics localized: {len(translated_ids)}/{len(diagnostic_ids)}", flush=True)
    return destination


def localize_generated_obsolete(root: Path) -> None:
    translations = load_strings()["obsolete"]

    def replace_message(match: re.Match) -> str:
        try:
            original = json.loads(match[1])
        except json.JSONDecodeError:
            return match[0]
        if original in translations:
            return f"[Obsolete({json.dumps(translations[original], ensure_ascii=False)}"
        return match[0]

    for assembly in API_ASSEMBLIES:
        generated = root / "modules/mono/glue/GodotSharp" / assembly / "Generated"
        for path in generated.rglob("*.cs"):
            content = path.read_text(encoding="utf-8")
            localized = OBSOLETE.sub(replace_message, content)
            if content != localized:
                path.write_text(localized, encoding="utf-8", newline="\n")


def source_hash(section: ET.Element) -> str:
    section = copy.deepcopy(section)
    section.tail = None
    xml = ET.canonicalize(ET.tostring(section, encoding="unicode"), strip_text=True)
    return hashlib.sha256(xml.encode("utf-8")).hexdigest()


def section_key(section: ET.Element) -> tuple:
    return (
        section.tag,
        section.get("name") or section.get("cref") or section.get("href"),
    )


def translate_generated(section: ET.Element, strings: dict) -> None:
    for block in section.iter():
        text = " ".join((block.text or "").split())
        if not text or block.tag in CODE_TAGS:
            continue
        field = CACHED_NAME.fullmatch(text)
        if field:
            block.text = strings[f"Cached name for the '{{0}}' {field[2]}."].format(field[1])
        elif text in strings:
            block.text = strings[text] + (" " if len(block) else "")


def read_prose(element: ET.Element) -> str:
    text = [element.text or ""]
    for child in element:
        if child.tag not in CODE_TAGS:
            text.append(read_prose(child))
        text.append(child.tail or "")
    return " ".join("".join(text).split())


def prose_blocks(section: ET.Element):
    block_children = [child for child in section if child.tag in BLOCK_TAGS]
    if not block_children:
        yield read_prose(section)
        return
    for child in block_children:
        yield from prose_blocks(child)


def member_group(member_id: str) -> str:
    if ".#ctor" in member_id:
        return "constructor"
    if ".op_" in member_id:
        return "operator"
    return {"T": "type", "M": "method", "P": "property", "F": "field", "E": "event"}[member_id[0]]


def add_generated_docs(members: ET.Element, entries: dict, names: dict, strings: dict) -> None:
    for member_id, details in names.items():
        if member_id in entries or details["hidden"]:
            continue
        signal = re.fullmatch(r"M:(.+)\.EmitSignal([A-Z][^(]*)(?:\(.*\))?", member_id)
        color = re.fullmatch(r"P:Godot\.Colors\.(\w+)", member_id)
        if signal and (event_id := f"E:{signal[1]}.{signal[2]}") in names:
            member = ET.SubElement(members, "member", {"name": member_id})
            summary = ET.SubElement(member, "summary")
            summary.text, tail = strings["Emits the {0} signal."].split("{0}")
            ET.SubElement(summary, "see", {"cref": event_id}).tail = tail
        elif color:
            member = ET.SubElement(members, "member", {"name": member_id})
            summary = ET.SubElement(member, "summary")
            summary.text, tail = strings["Gets the predefined color {0}."].split("{0}")
            reference = ET.SubElement(summary, "c")
            reference.text, reference.tail = color[1], tail
        else:
            continue
        entries[member_id] = member


def localize_xml(data: bytes, names: dict, translations: dict, strings: dict, include_report: bool):
    root = ET.fromstring(data)
    members = root.find("members")
    entries = {member.get("name"): member for member in members.findall("member")}
    report = []
    matched = set()

    for member_id, overlay in translations.items():
        member = entries.get(member_id)
        if member is None:
            if member_id not in names:
                continue
            member = ET.SubElement(members, "member", {"name": member_id})
            entries[member_id] = member
        matched.add(member_id)
        for section in overlay:
            key = section_key(section)
            original = next((child for child in member if section_key(child) == key), None)
            expected = section.get("source-sha256")
            localized = copy.deepcopy(section)
            localized.attrib.pop("source-sha256", None)
            details = names.get(member_id)
            parameter_group = {"param": "parameters", "typeparam": "typeParameters"}.get(section.tag)
            if details and parameter_group and section.get("name") not in details[parameter_group]:
                if include_report:
                    report.append((member_id, "stale_translation", section.tag, f"Unknown name: {section.get('name')}"))
                continue
            if original is not None and source_hash(original) == source_hash(localized):
                continue
            if expected and (original is None or source_hash(original) != expected):
                if include_report:
                    report.append((member_id, "stale_translation", section.tag, read_prose(original) if original is not None else ""))
                continue
            if original is not None:
                index = list(member).index(original)
                member.remove(original)
                member.insert(index, localized)
            else:
                member.append(localized)

    for member in entries.values():
        for section in member:
            translate_generated(section, strings)
    add_generated_docs(members, entries, names, strings)

    if include_report:
        for member_id, member in entries.items():
            for section in member:
                for prose in prose_blocks(section):
                    if len(WORDS.findall(prose)) >= 2 and not HAN.search(prose):
                        name = section.get("name")
                        report.append((member_id, "english", f"{section.tag}:{name}" if name else section.tag, prose))
                for code in section.iter("code"):
                    for comment in re.findall(r"(?<![:/])//\s+([^\n]+)", code.text or ""):
                        if len(WORDS.findall(comment)) >= 2 and not HAN.search(comment):
                            report.append((member_id, "english", "example:code_comment", comment.strip()))
        for member_id, item in names.items():
            if member_id not in entries:
                inherited = item.get("inherited")
                state = "inherited" if inherited else "missing_hidden" if item["hidden"] else "missing"
                report.append((member_id, state, "", inherited or ""))
            elif not item["hidden"] and entries[member_id].find("inheritdoc") is None:
                member = entries[member_id]
                for tag, reference, field in (("param", "paramref", "parameters"), ("typeparam", "typeparamref", "typeParameters")):
                    documented = {node.get("name") for node in (*member.iter(tag), *member.iter(reference))}
                    for name in item[field]:
                        if name not in documented:
                            report.append((member_id, "missing_detail", f"{tag}:{name}", ""))
                if item["hasReturn"] and member.find("returns") is None:
                    # A return value may still be described in the summary.
                    report.append((member_id, "no_returns_tag", "returns", ""))
            obsolete = item.get("obsolete")
            if obsolete and len(WORDS.findall(obsolete)) >= 2 and not HAN.search(obsolete):
                report.append((member_id, "english", "ObsoleteAttribute", obsolete))

    return ET.tostring(root, encoding="utf-8", xml_declaration=True), report, matched


def replace_package_files(path: Path, replacements: dict[str, bytes]) -> None:
    with NamedTemporaryFile(dir=path.parent, suffix=".nupkg", delete=False) as stream:
        temporary = Path(stream.name)
    try:
        with zipfile.ZipFile(path) as source, zipfile.ZipFile(temporary, "w") as output:
            for item in source.infolist():
                if item.filename == ".signature.p7s":
                    raise RuntimeError(f"Cannot localize a signed package: {path}")
                output.writestr(item, replacements[item.filename] if item.filename in replacements else source.read(item))
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def localize_sdk(path: Path, strings: dict) -> list[str]:
    replacements = {}
    fallback = []
    with zipfile.ZipFile(path) as package:
        for name in package.namelist():
            if not name.endswith((".props", ".targets")):
                continue
            original = package.read(name)
            root = ET.fromstring(original, parser=ET.XMLParser(target=ET.TreeBuilder(insert_comments=True)))
            changed = False
            for element in root.iter():
                if element.tag not in ("Error", "Warning", "Message") or "Text" not in element.attrib:
                    continue
                english = element.get("Text")
                if english in strings:
                    element.set("Text", strings[english])
                    changed = True
                else:
                    fallback.append(english)
            if changed:
                replacements[name] = ET.tostring(root, encoding="utf-8", xml_declaration=True)
    if replacements:
        replace_package_files(path, replacements)
    return fallback


def localize_build(root: Path, output: Path, feed: Path, stamp: str, version: str) -> Path:
    working = output / "dotnet-docs"
    api = root / "bin/GodotSharp/Api"
    inventory_text = subprocess.check_output(
        [
            "dotnet", "run", "--project", str(CATALOGS / "Inventory.csproj"),
            "--artifacts-path", str(working / "inventory"), "-v:q", "--", str(api / "Debug"),
        ],
        cwd=root,
        encoding="utf-8",
    )
    inventory = json.loads(inventory_text)
    catalog = ET.parse(CATALOGS / "members.zh_Hans.xml").getroot()
    translations = {entry.get("name"): entry for entry in catalog.findall("member")}
    if len(translations) != len(catalog.findall("member")):
        raise RuntimeError("The documentation catalog contains duplicate member IDs.")
    strings = load_strings()
    counts = {}
    matched = set()
    report_path = working / f"{version}-{stamp}.csv"
    with report_path.open("w", encoding="utf-8-sig", newline="") as file:
        report = csv.writer(file)
        report.writerow(("assembly", "id", "kind", "status", "section", "text"))
        for assembly in API_ASSEMBLIES:
            path = feed / f"{assembly}.{version}.nupkg"
            with zipfile.ZipFile(path) as package:
                entry, = (name for name in package.namelist() if name.endswith(f"/{assembly}.xml"))
                localized, rows, used = localize_xml(
                    package.read(entry), inventory[assembly], translations, strings["generated"], True
                )
            matched.update(used)
            replace_package_files(path, {entry: localized})
            for configuration in ("Debug", "Release"):
                xml = api / configuration / f"{assembly}.xml"
                localized, _, _ = localize_xml(
                    xml.read_bytes(), inventory[assembly], translations, strings["generated"], False
                )
                xml.write_bytes(localized)
            report.writerows((assembly, member_id, member_group(member_id), status, section, prose)
                            for member_id, status, section, prose in rows)
            counts[assembly] = Counter(status for _, status, _, _ in rows)
        for member_id in sorted(translations.keys() - matched):
            report.writerow(("", member_id, member_group(member_id), "unused_translation", "", ""))
        sdk = feed / f"Godot.NET.Sdk.{version}.nupkg"
        for message in localize_sdk(sdk, strings["sdk"]):
            report.writerow(("Godot.NET.Sdk", "", "diagnostic", "english", "", message))
        diagnostics = json.loads((working / "generated-sources/diagnostics.json").read_text(encoding="utf-8"))
        for diagnostic in diagnostics["fallback"]:
            report.writerow(("Godot.SourceGenerators", diagnostic, "diagnostic", "english", "", ""))
        for template in (root / "modules/mono/editor/script_templates").glob("*/*.cs"):
            for comment in re.findall(r"^[ \t]*// (?:meta-description: )?(.+)$", template.read_text(encoding="utf-8"), re.M):
                if not comment.startswith("meta-") and comment not in strings["templates"]:
                    report.writerow(("C# templates", template.parent.name + "/" + template.name, "template", "english", "", comment))
    print(f"Documentation fallback report: {report_path}", flush=True)
    for assembly, summary in counts.items():
        print(f"{assembly}: {dict(summary)}", flush=True)
    return report_path
