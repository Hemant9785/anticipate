"""Bake the four-node UI fixture into _sample.html; no build dependencies.

Run from any directory: python harness_flow/preview_sample.py
The production builder owns the full resolver. This small preview supports only
the constant, regex, and function refs used by sample_data.json. It never imports
or executes harness code, and fails on unresolved refs instead of copying text.
"""
from __future__ import annotations

import ast
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent


def resolve_ref(ref: dict) -> dict:
    path = (ROOT / ref["file"]).resolve()
    if not path.is_relative_to(ROOT):
        raise ValueError(f"Reference escapes repository: {ref!r}")
    source = path.read_text(encoding="utf-8")
    scope = ast.parse(source, filename=str(path))
    if ref.get("func"):
        for name in ref["func"].split("."):
            scope = next(node for node in scope.body if getattr(node, "name", None) == name)
        text = "".join(source.splitlines(keepends=True)[scope.lineno - 1:scope.end_lineno])
        return {"text": text, "file": ref["file"], "line_start": scope.lineno, "line_end": scope.end_lineno}
    if ref.get("class"):
        scope = next(node for node in scope.body if isinstance(node, ast.ClassDef) and node.name == ref["class"])
    assignment = next(
        node for node in scope.body
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and any(
            isinstance(target, ast.Name) and target.id == ref["name"]
            for target in (node.targets if isinstance(node, ast.Assign) else [node.target])
        )
    )
    value = assignment.value
    result = {"file": ref["file"], "line_start": assignment.lineno, "line_end": assignment.end_lineno}
    if ref.get("as") == "regex":
        if not isinstance(value, ast.Call) or not isinstance(value.func, ast.Attribute) or value.func.attr != "compile":
            raise ValueError(f"Expected a compiled regex: {ref!r}")
        result["text"] = ast.literal_eval(value.args[0])
        if len(value.args) > 1:
            result["flags"] = ast.unparse(value.args[1])
    else:
        literal = ast.literal_eval(value)
        result["text"] = literal if isinstance(literal, str) else json.dumps(literal, indent=2, ensure_ascii=False)
    return result


def embedded_json(value: object) -> str:
    # Prevent data from terminating the script or being interpreted as markup.
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    for char, escaped in (("&", "\\u0026"), ("<", "\\u003c"), (">", "\\u003e"), ("\u2028", "\\u2028"), ("\u2029", "\\u2029")):
        text = text.replace(char, escaped)
    return text


def build_sample() -> Path:
    flow = json.loads((HERE / "sample_data.json").read_text(encoding="utf-8"))
    scenarios = json.loads((HERE / "sample_scenarios.json").read_text(encoding="utf-8"))
    if len(flow["nodes"]) != 4 or len(scenarios["scenarios"]) != 1:
        raise ValueError("The UI fixture must contain four nodes and one scenario")
    for node in flow["nodes"]:
        for entry in node.get("prompts", []) + node.get("rules", []):
            try:
                entry["resolved"] = resolve_ref(entry["ref"])
            except (StopIteration, KeyError, ValueError, SyntaxError) as error:
                raise ValueError(f"Unresolved sample ref on {node['id']}: {entry.get('ref')!r}") from error
    ids = {node["id"] for node in flow["nodes"]} | {store["id"] for store in flow.get("stores", [])}
    pairs = {(edge["from"], edge["to"]) for edge in flow["edges"]}
    for scenario in scenarios["scenarios"]:
        for step in scenario["steps"]:
            if not set(step.get("active_nodes", [])) <= ids or not set(map(tuple, step.get("active_edges", []))) <= pairs:
                raise ValueError(f"Invalid node or edge in sample step: {step['title']}")
            if step.get("io") and step["io"]["node"] not in ids:
                raise ValueError(f"Invalid I/O node: {step['io']['node']}")
            if not set(step.get("prompt_vars", {})) <= ids:
                raise ValueError("Invalid prompt_vars node")
    template = (HERE / "template.html").read_text(encoding="utf-8")
    replacements = {
        "<!--__CSS__-->": (HERE / "template.css").read_text(encoding="utf-8"),
        "<!--__JS__-->": (HERE / "template.js").read_text(encoding="utf-8"),
        "/*__FLOW_DATA__*/null": embedded_json(flow),
        "/*__SCENARIOS__*/null": embedded_json(scenarios),
    }
    for marker, content in replacements.items():
        if template.count(marker) != 1:
            raise ValueError(f"Expected exactly one template marker: {marker}")
        template = template.replace(marker, content)
    output = HERE / "_sample.html"
    output.write_text(template, encoding="utf-8")
    return output


if __name__ == "__main__":
    print(f"Built {build_sample()}")
