"""Functions used to generate source files during build time"""

import json
import os

import methods


def parse_template(inherits, source, delimiter, translations=None):
    script_template = {
        "inherits": inherits,
        "name": "",
        "description": "",
        "version": "",
        "script": "",
        "space-indent": "4",
    }
    meta_prefix = delimiter + " meta-"
    meta = ["name", "description", "version", "space-indent"]

    with open(source, "r", encoding="utf-8") as f:
        lines = f.readlines()
        for line in lines:
            if line.startswith(meta_prefix):
                line = line[len(meta_prefix) :]
                for m in meta:
                    if line.startswith(m):
                        strip_length = len(m) + 1
                        value = line[strip_length:].strip()
                        if translations and m in ("name", "description"):
                            value = translations.get(value, value)
                        script_template[m] = value
            else:
                if translations and line.lstrip().startswith("// "):
                    comment = line.lstrip()[3:].rstrip("\r\n")
                    if comment in translations:
                        line = line.replace(comment, translations[comment], 1)
                script_template["script"] += line
        if script_template["space-indent"] != "":
            indent = " " * int(script_template["space-indent"])
            script_template["script"] = script_template["script"].replace(indent, "_TS_")
        if script_template["name"] == "":
            script_template["name"] = os.path.splitext(os.path.basename(source))[0].replace("_", " ").title()
        script_template["script"] = (
            script_template["script"].replace('"', '\\"').lstrip().replace("\n", "\\n").replace("\t", "_TS_")
        )
        text_constructor = "String::utf8" if translations else "String"
        return (
            f'{{ String("{script_template["inherits"]}"), '
            + f'{text_constructor}("{script_template["name"]}"), '
            + f'{text_constructor}("{script_template["description"]}"), '
            + f'{text_constructor}("{script_template["script"]}") }},'
        )


def make_templates(target, source, env):
    delimiter = "#"  # GDScript single line comment delimiter by default.
    if source:
        ext = os.path.splitext(str(source[0]))[1]
        if ext == ".cs":
            delimiter = "//"

    parsed_templates = []
    translations = None
    if source and str(source[-1]).endswith(".json"):
        with open(str(source[-1]), encoding="utf-8") as catalog:
            translations = json.load(catalog)["templates"]
        source = source[:-1]

    for filepath in source:
        filepath = str(filepath)
        node_name = os.path.basename(os.path.dirname(filepath))
        parsed_templates.append(parse_template(node_name, filepath, delimiter, translations))

    parsed_template_string = "\n\t".join(parsed_templates)

    with methods.generated_wrapper(str(target[0])) as file:
        file.write(f"""\
#include "core/object/script_language.h"
#include "core/string/ustring.h"

inline constexpr int TEMPLATES_ARRAY_SIZE = {len(parsed_templates)};
static const struct ScriptLanguage::ScriptTemplate TEMPLATES[TEMPLATES_ARRAY_SIZE] = {{
	{parsed_template_string}
}};
""")
