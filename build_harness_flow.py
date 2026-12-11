"""Build the offline harness explorer without importing harness runtime modules.

References are deliberately resolved from source, never from copied prompt text.
Run with --check to validate without writing, or without flags to build the HTML.
"""
from __future__ import annotations

import argparse
import ast
import copy
import json
import re
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
FLOW_DIR = ROOT / "harness_flow"
FLOW_MARKER = "/*__FLOW_DATA__*/null"
SCENARIOS_MARKER = "/*__SCENARIOS__*/null"


class ReferenceError(ValueError):
    """An inventory reference no longer identifies exactly one source value."""


def _unique(items, description):
    if len(items) != 1:
        raise ReferenceError(f"{description}: expected one match, found {len(items)}")
    return items[0]


def _symbol(tree, name):
    parts = name.split(".")
    scope = tree
    for part in parts:
        scope = _unique([n for n in scope.body
                         if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                         and n.name == part], name)
    return scope


def _literal(node, scope):
    """Evaluate only literals and references to other literal assignments; no eval/import."""
    try:
        return ast.literal_eval(node)
    except (ValueError, TypeError):
        pass
    if isinstance(node, ast.Name):
        return _literal(_assignment(scope, node.id).value, scope)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "dict" and not node.args:
        return {kw.arg: _literal(kw.value, scope) for kw in node.keywords if kw.arg is not None}
    if isinstance(node, ast.Dict):
        return {_literal(k, scope): _literal(v, scope) for k, v in zip(node.keys, node.values)}
    if isinstance(node, (ast.List, ast.Set, ast.Tuple)):
        return [_literal(n, scope) for n in node.elts]
    raise ReferenceError(f"Not a safe literal: {ast.dump(node)[:180]}")


def _assignment(scope, name):
    matches = []
    candidates = ast.walk(scope) if isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef)) else scope.body
    for node in candidates:
        targets = node.targets if isinstance(node, ast.Assign) else [node.target] if isinstance(node, ast.AnnAssign) else []
        if any(isinstance(t, ast.Name) and t.id == name for t in targets):
            matches.append(node)
    return _unique(matches, f"assignment {name}")


def _string(node, source):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        # Keep the actual f-string expressions, including slices; do not execute them.
        segment = ast.get_source_segment(source, node)
        match = re.fullmatch(r"[fFrRuU]*(\"\"\"|'''|\"|')(.*)\1", segment, flags=re.S)
        if match:
            return match.group(2)
    raise ReferenceError("Expected a string literal or f-string")


def resolve_ref(ref: dict, root: Path = ROOT) -> dict:
    """Resolve a module/class value, function, inline literal, JSON path or anchored text.

    `assignment` selects a function-local assignment; `contains` alone selects one
    string literal in that function. `start`/`end` are unique literal source anchors
    for JavaScript, which Python's AST cannot parse. All selectors fail on ambiguity.
    """
    try:
        path = (root / ref["file"]).resolve()
        path.relative_to(root.resolve())
        source = path.read_text(encoding="utf-8")
        lines = source.splitlines()
        a, b = 1, len(lines)
        mode = ref.get("as")
        if path.suffix == ".json":
            value = json.loads(source)
            for part in str(ref.get("json_path", "")).split("."):
                if part:
                    value = value[int(part)] if isinstance(value, list) else value[part]
            text = json.dumps(value, ensure_ascii=False, indent=2) if "json_path" in ref else source.rstrip("\n")
        elif "start" in ref:
            start = ref["start"]
            if source.count(start) != 1:
                raise ReferenceError(f"start anchor must occur once: {start!r}")
            offset = source.index(start)
            end = ref["end"]
            if source.count(end) != 1:
                raise ReferenceError(f"end anchor must occur once: {end!r}")
            stop = source.index(end, offset + len(start))
            text = source[offset:stop].rstrip()
            a = source.count("\n", 0, offset) + 1
            b = a + text.count("\n")
        else:
            tree = ast.parse(source, filename=str(path))
            scope = _symbol(tree, ref["func"]) if "func" in ref else _symbol(tree, ref["class"]) if "class" in ref else tree
            if "name" in ref or "assignment" in ref:
                selected = _assignment(scope, ref.get("name", ref.get("assignment")))
                node = selected.value
                a, b = selected.lineno, selected.end_lineno
                if mode == "source":
                    text = ast.get_source_segment(source, selected)
                elif mode == "regex":
                    if not isinstance(node, ast.Call) or not node.args or not isinstance(node.func, ast.Attribute) or node.func.attr != "compile":
                        raise ReferenceError("Expected re.compile")
                    pattern = _string(node.args[0], source)
                    flags = ast.get_source_segment(source, node.args[1]) if len(node.args) > 1 else next((ast.get_source_segment(source, kw.value) for kw in node.keywords if kw.arg == "flags"), "0")
                    text = pattern + "\nFlags: " + flags
                elif isinstance(node, (ast.Constant, ast.JoinedStr)) and mode != "constants":
                    text = _string(node, source)
                else:
                    value = _literal(node, scope)
                    for part in str(ref.get("json_path", "")).split("."):
                        if part:
                            value = value[int(part)] if isinstance(value, list) else value[part]
                    text = json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True,
                                      default=lambda obj: sorted(obj) if isinstance(obj, set) else str(obj))
            elif "message_role" in ref:
                matches = []
                for node in ast.walk(scope):
                    if not isinstance(node, ast.Dict):
                        continue
                    pairs = {key.value: value for key, value in zip(node.keys, node.values)
                             if isinstance(key, ast.Constant) and isinstance(key.value, str)}
                    role = pairs.get("role")
                    if isinstance(role, ast.Constant) and role.value == ref["message_role"] and "content" in pairs:
                        matches.append(pairs["content"])
                node = _unique(matches, f"message role {ref['message_role']}")
                text = ast.get_source_segment(source, node)
                a, b = node.lineno, node.end_lineno
            elif "contains" in ref:
                # Exclude the constant children of JoinedStr to avoid partial f-strings.
                parents = {child: parent for parent in ast.walk(scope) for child in ast.iter_child_nodes(parent)}
                matches = [n for n in ast.walk(scope)
                           if isinstance(n, (ast.Constant, ast.JoinedStr))
                           and not isinstance(parents.get(n), ast.JoinedStr)
                           and (isinstance(n, ast.JoinedStr) or isinstance(n.value, str))
                           and ref["contains"] in _string(n, source)]
                node = _unique(matches, f"literal containing {ref['contains']!r}")
                text = _string(node, source)
                a, b = node.lineno, node.end_lineno
            elif "func" in ref or "class" in ref:
                text = ast.get_source_segment(source, scope)
                a, b = scope.lineno, scope.end_lineno
            else:
                raise ReferenceError("Python refs require name, class, func or anchored excerpt")
        if not text.strip():
            raise ReferenceError("Empty source reference")
        return {"text": text, "file": ref["file"], "line_start": a, "line_end": b}
    except (OSError, SyntaxError, KeyError, TypeError, ValueError, RecursionError) as exc:
        raise ReferenceError(f"Unresolved reference {json.dumps(ref, ensure_ascii=False)}: {exc}") from exc


def placeholders(text: str) -> set[str]:
    """Simple .format names and source f-string expressions, excluding JSON braces."""
    return set(re.findall(r"(?<!\{)\{([A-Za-z_]\w*(?:\.\w+)*(?:\[[^{}\n]+\]|\([^{}\n]*\))?)\}(?!\})", text))


def iter_refs(value, location="root"):
    if isinstance(value, dict):
        if "ref" in value:
            yield location, value
        for key, child in value.items():
            if key != "ref":
                yield from iter_refs(child, location + "." + key)
    elif isinstance(value, list):
        for i, child in enumerate(value):
            yield from iter_refs(child, f"{location}[{i}]")


def load_data(root: Path = ROOT):
    folder = root / "harness_flow"
    flow = json.loads((folder / "flow.json").read_text(encoding="utf-8"))
    scenarios = json.loads((folder / "scenarios.json").read_text(encoding="utf-8"))
    return flow, scenarios


def resolve_data(flow, root: Path = ROOT):
    result = copy.deepcopy(flow)
    for location, entry in iter_refs(result):
        try:
            resolved = resolve_ref(entry["ref"], root)
        except ReferenceError as exc:
            raise ReferenceError(f"{location}: {exc}") from exc
        entry["resolved"] = resolved
        # Both a nested result and flat fields keep simple standalone renderers usable.
        entry.update(resolved)
    return result


def validate(flow, scenarios, root: Path = ROOT):
    """Check structural links and semantic reference contracts before generating."""
    resolved = resolve_data(flow, root)
    nodes = {n["id"]: n for n in resolved["nodes"]}
    stores = {s["id"] for s in resolved["stores"]}
    assert len(nodes) == len(resolved["nodes"]), "Duplicate node IDs"
    assert len(stores) == len(resolved["stores"]) and not stores.intersection(nodes), "Duplicate store IDs"
    lanes = {x["id"] for x in resolved["lanes"]}
    flows = {x["id"] for x in resolved["flows"]}
    edges = {(e["from"], e["to"]) for e in resolved["edges"]}
    for edge in resolved["edges"]:
        assert edge["from"] in nodes.keys() | stores and edge["to"] in nodes.keys() | stores, edge
        assert set(edge["flows"]) <= flows, edge
    for preset in resolved["presets"]:
        assert set(preset["flows"]) <= flows, preset
    for node in nodes.values():
        assert node.get("summary", "").strip(), f"Missing summary: {node['id']}"
        assert node["lane"] in lanes and set(node["flows"]) <= flows, node["id"]
        assert node["origin"] in {"original", "adapted", "new"}, node["id"]
        assert set(node.get("reads", []) + node.get("writes", [])) <= stores, node["id"]
        for prompt in node.get("prompts", []):
            assert prompt.get("ref"), (node["id"], prompt["title"])
            text = prompt["resolved"]["text"]
            declared = {v["name"] for v in prompt.get("variables", []) if v.get("binding", "placeholder") == "placeholder"}
            actual = placeholders(text)
            assert declared == actual, f"{node['id']} / {prompt['title']}: documented {declared}, source {actual}"
            for var in prompt.get("variables", []):
                assert var.get("from", "").strip(), (node["id"], var)
                if var.get("binding") == "json-input":
                    assert re.search(r"\b" + re.escape(var["name"]) + r"\b", text), (node["id"], var)
        for rule in node.get("rules", []):
            assert rule.get("ref") or rule.get("explains", "").strip(), (node["id"], rule)
            assert rule.get("explains", "").strip() and rule.get("limits"), (node["id"], rule)
    journeys = {j["id"]: j for j in resolved.get("journeys", [])}
    assert journeys, "At least one journey is required"
    assert len(journeys) == len(resolved["journeys"]), "Duplicate journey IDs"
    covered = set()
    scenario_ids = {s["id"] for s in scenarios["scenarios"]}
    def check_steps(steps):
        for step in steps:
            assert step["node"] in nodes, step
            assert step.get("title", "").strip() and step.get("what", "").strip(), step
            covered.add(step["node"])
            for branch in step.get("decision", []):
                assert branch.get("label", "").strip(), branch
                assert bool(branch.get("steps")) != bool(branch.get("journey")), branch
                if branch.get("journey"):
                    assert branch["journey"] in journeys, branch
                check_steps(branch.get("steps", []))
    for journey in journeys.values():
        assert journey.get("title", "").strip() and journey.get("description", "").strip(), journey
        assert 1 <= len(journey["steps"]) <= 12, journey["id"]
        assert set(journey.get("scenarios", [])) <= scenario_ids, journey["id"]
        check_steps(journey["steps"])
    assert {n["id"] for n in nodes.values() if n.get("prompts")} <= covered, "Prompt node missing from journeys"
    ids = set()
    for scenario in scenarios["scenarios"]:
        assert scenario["id"] not in ids, "Duplicate scenario ID"
        ids.add(scenario["id"])
        last_calls = 0
        for step in scenario["steps"]:
            assert set(step["active_nodes"]) <= nodes.keys(), (scenario["id"], step["title"])
            assert all(tuple(e) in edges for e in step["active_edges"]), (scenario["id"], step["title"])
            assert step["io"]["node"] in nodes, (scenario["id"], step["title"])
            assert step["llm_calls_so_far"] >= last_calls, (scenario["id"], step["title"])
            last_calls = step["llm_calls_so_far"]
            for ident, values in step.get("prompt_vars", {}).items():
                assert ident in nodes, ident
                names = {v["name"] for p in nodes[ident]["prompts"] for v in p["variables"]}
                assert set(values) <= names, (scenario["id"], ident, set(values) - names)
    for setting in resolved.get("settings", []):
        if setting.get("ref"):
            assert json.loads(setting["text"]) == setting["default"], f"Default drift: {setting['key']}"
    return resolved


def _blob(value):
    return (json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
            .replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e")
            .replace("\u2028", "\\u2028").replace("\u2029", "\\u2029"))


def render(flow, scenarios, folder: Path = FLOW_DIR):
    template = folder / "template.html"
    if not template.exists():
        template = folder / "_placeholder_template.html"
    if not template.exists():
        # In-memory fallback is deliberately not a shipped UI template.
        html = ('<!doctype html><html lang="en"><meta charset="utf-8">'
                '<title>Harness flow data preview</title><h1>Harness flow data preview</h1>'
                '<p>The UI template has not been supplied. Resolved inventory follows.</p><pre id="data"></pre>'
                '<script>const FLOW_DATA=/*__FLOW_DATA__*/null;const SCENARIOS=/*__SCENARIOS__*/null;'
                'document.getElementById("data").textContent=JSON.stringify({FLOW_DATA,SCENARIOS},null,2);</script></html>')
    else:
        html = template.read_text(encoding="utf-8")
    for marker, name, wrapper in (("<!--__CSS__-->", "template.css", "style"), ("<!--__JS__-->", "template.js", "script")):
        asset = folder / name
        if marker in html:
            content = asset.read_text(encoding="utf-8") if asset.exists() else ""
            # A marker within an existing tag needs only the content; otherwise wrap it.
            before = html[:html.index(marker)]
            opened = before.rfind("<" + wrapper) > before.rfind("</" + wrapper + ">")
            html = html.replace(marker, content if opened or not content else f"<{wrapper}>\n{content}\n</{wrapper}>")
        elif asset.exists():
            raise ValueError(f"{asset.name} exists but its inlining marker is missing")
    for marker, value in ((FLOW_MARKER, flow), (SCENARIOS_MARKER, scenarios)):
        if html.count(marker) != 1:
            raise ValueError(f"Expected exactly one {marker} marker")
        html = html.replace(marker, _blob(value))
    if not re.search(r'<meta\s+charset=[\"\']utf-8[\"\']', html, re.I):
        raise ValueError("Template must declare UTF-8")
    return html


def inventory(flow):
    return {"nodes": [n["id"] for n in flow["nodes"]],
            "prompts": [f"{n['id']}: {p['title']}" for n in flow["nodes"] for p in n.get("prompts", [])],
            "rules": [f"{n['id']}: {r['title']}" for n in flow["nodes"] for r in n.get("rules", [])]}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="resolve and validate without writing any files")
    parser.add_argument("--inventory", action="store_true", help="print every node, prompt and rule")
    args = parser.parse_args(argv)
    flow, scenarios = load_data()
    resolved = validate(flow, scenarios)
    html = render(resolved, scenarios)
    listing = inventory(flow)
    if args.inventory:
        print(json.dumps(listing, ensure_ascii=False, indent=2))
    if not args.check:
        (ROOT / "harness_flow.html").write_text(html, encoding="utf-8", newline="\n")
    print(f"{'Checked' if args.check else 'Built'} harness_flow.html: "
          f"{len(listing['nodes'])} nodes, {len(flow['stores'])} stores, {len(flow['edges'])} edges, "
          f"{len(listing['prompts'])} prompt refs, {len(listing['rules'])} rules, {len(scenarios['scenarios'])} scenarios")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
