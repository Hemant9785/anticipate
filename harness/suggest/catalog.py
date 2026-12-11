"""Validated capability descriptions, retrieval cards and accepted skill messages."""
import hashlib
import json
from pathlib import Path

from harness.agent.registry import REGISTRY


class CatalogError(ValueError):
    pass


def lint_catalog(catalog, registry=None):
    registry = REGISTRY if registry is None else registry
    if not isinstance(catalog, list):
        return ["catalog must be a list"]
    problems, seen = [], set()
    for index, item in enumerate(catalog):
        if not isinstance(item, dict):
            problems.append(str(index) + ": capability must be an object")
            continue
        label = str(item.get("id", index))
        errors = []
        for field in ("id", "name", "short_desc", "prompt_if_selected"):
            if not isinstance(item.get(field), str) or not item[field].strip():
                errors.append(field + " must be a nonempty string")
        ident = item.get("id")
        if isinstance(ident, str):
            if ident in seen:
                errors.append("duplicate capability id " + ident)
            seen.add(ident)
        status = item.get("status")
        if status not in ("available", "planned"):
            errors.append("status must be available or planned")
        values = item.get("tools")
        if not isinstance(values, list) or any(not isinstance(v, str) or not v.strip() for v in values):
            errors.append("tools must be a list of nonempty strings")
        else:
            errors.extend("unknown tool " + v for v in values if v not in registry)
            if status == "available" and not values:
                errors.append("available capability must have tools")
            if status == "planned" and values:
                errors.append("planned capability must have no tools")
        for field, minimum, maximum in (("short_desc", 40, 320), ("prompt_if_selected", 60, 900)):
            if isinstance(item.get(field), str) and not minimum <= len(item[field]) <= maximum:
                errors.append(field + " must be " + str(minimum) + "-" + str(maximum) + " characters")
        ideas = item.get("ideas")
        if not isinstance(ideas, list) or not 3 <= len(ideas) <= 5:
            errors.append("ideas must contain 3-5 directions")
        if isinstance(ideas, list) and any(not isinstance(v, str) or not v.strip() or not 10 <= len(v) <= 140 for v in ideas):
            errors.append("ideas must be nonempty strings of 10-140 characters")
        if "always_include" in item and type(item["always_include"]) is not bool:
            errors.append("always_include must be a boolean")
        problems.extend(label + ": " + error for error in errors)
    return problems


def load_catalog(path=None):
    directory = Path(path) if path is not None else Path(__file__).with_name("catalog")
    catalog = []
    try:
        files = sorted(directory.glob("*.json"))
        if not directory.is_dir() or not files:
            raise CatalogError(str(directory) + ": no capability JSON files")
        for file in files:
            try:
                catalog.append(json.loads(file.read_text(encoding="utf-8")))
            except (OSError, ValueError) as exc:
                raise CatalogError(file.name + ": " + str(exc)) from exc
    except OSError as exc:
        raise CatalogError(str(directory) + ": " + str(exc)) from exc
    problems = lint_catalog(catalog)
    if problems:
        raise CatalogError("; ".join(problems))
    return sorted(catalog, key=lambda c: c["id"])


def catalog_hash(catalog):
    content = json.dumps(sorted(catalog, key=lambda c: c["id"]), sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def retrieval_text(capability):
    return "\n".join([capability["name"], capability["short_desc"], *capability["ideas"]])


def capability_card(capability):
    status = "available now" if capability["status"] == "available" else "planned: hand off"
    text = "- " + capability["id"] + " [" + status + "]: " + capability["short_desc"]
    return " ".join((text + " Ideas: " + "; ".join(capability["ideas"])).split())


def combo_key(ids):
    return "+".join(sorted(set(ids)))


def assemble_message(catalog, capability_ids, task):
    by_id = {item["id"]: item for item in catalog}
    selected = []
    for ident in sorted(set(capability_ids)):
        if ident not in by_id:
            raise CatalogError("unknown capability id " + str(ident))
        selected.append(by_id[ident])
    skills = ["[Skill: " + item["name"] + "]\n" + item["prompt_if_selected"] for item in selected]
    return {"message": "\n\n".join([*skills, "Task: " + task]),
            "executable": all(item["status"] == "available" for item in selected),
            "capabilities": [{field: item[field] for field in ("id", "name", "status")} for item in selected]}
