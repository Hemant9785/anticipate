"""File-backed capability descriptions and offline retrieval diagnostics."""
import hashlib
import json
import re
from pathlib import Path
from string import Formatter

from .embed import cosine


class CatalogError(ValueError):
    pass


def _validate(item):
    strings = ("id", "name", "description", "title_template", "reason_template")
    for field in strings:
        if not isinstance(item.get(field), str) or not item[field].strip():
            raise ValueError(field + " must be a nonempty string")
    if not re.fullmatch(r"[a-z][a-z0-9_]*", item["id"]):
        raise ValueError("id must be a lowercase identifier")
    if item.get("kind") not in {"tool", "suggest_only"}:
        raise ValueError("kind must be tool or suggest_only")
    if item.get("role") not in {"primary", "connector"}:
        raise ValueError("role must be primary or connector")
    for field in ("pair_title_template", "pair_reason_template"):
        if field in item and (not isinstance(item[field], str) or not item[field].strip()):
            raise ValueError(field + " must be a nonempty string when present")
    if "suggest_alone" in item and not isinstance(item["suggest_alone"], bool):
        raise ValueError("suggest_alone must be a boolean")
    for field in ("examples", "cues", "tool_prefixes"):
        values = item.get(field)
        if not isinstance(values, list) or any(not isinstance(v, str) or not v.strip() for v in values):
            raise ValueError(field + " must be a list of nonempty strings")
    if not 5 <= len(item["examples"]) <= 10:
        raise ValueError("examples must contain 5-10 sentences")
    if any(c != c.lower() for c in item["cues"]):
        raise ValueError("cues must be lowercase")
    if type(item.get("read_type")) is not bool:
        raise ValueError("read_type must be boolean")
    if type(item.get("cooldown_messages")) is not int or item["cooldown_messages"] < 0:
        raise ValueError("cooldown_messages must be a nonnegative integer")
    if (item["kind"] == "tool") != bool(item["tool_prefixes"]):
        raise ValueError("tool_prefixes must be nonempty only for tool capabilities")
    if item["id"] in {"cron", "email_trigger", "message_trigger"} and item["role"] != "connector":
        raise ValueError("trigger and cron capabilities must have connector role")
    for field in ("title_template", "reason_template"):
        for _, name, spec, conversion in Formatter().parse(item[field]):
            if name is not None and (name not in {"name", "capability", "primary", "connector", "description"} or spec or conversion):
                raise ValueError(field + " contains an unsupported placeholder")


def load_catalog(path=None):
    directory = Path(path) if path is not None else Path(__file__).with_name("catalog")
    try:
        files = sorted(directory.glob("*.json"))
        if not directory.is_dir() or not files:
            raise CatalogError(str(directory) + ": no capability JSON files")
    except OSError as exc:
        raise CatalogError(str(directory) + ": " + str(exc)) from exc
    catalog, seen = [], set()
    for file in files:
        try:
            item = json.loads(file.read_text(encoding="utf-8"))
            if not isinstance(item, dict):
                raise ValueError("capability must be an object")
            _validate(item)
            if item["id"] in seen:
                raise ValueError("duplicate capability id " + item["id"])
            seen.add(item["id"])
            catalog.append(item)
        except (OSError, ValueError, TypeError) as exc:
            raise CatalogError(file.name + ": " + str(exc)) from exc
    return catalog


def combo_texts(primary, connector):
    """Title and reason for a primary+connector suggestion. A primary can override the connector's wording
    (`pair_title_template`, `pair_reason_template`); otherwise the connector's templates are used."""
    context = {"name": connector["name"], "capability": primary["name"], "primary": primary["name"],
               "connector": connector["name"], "description": connector["description"]}
    title = primary.get("pair_title_template") or connector["title_template"]
    reason = primary.get("pair_reason_template") or connector["reason_template"]
    return title.format(**context), reason.format(**context)


def catalog_hash(catalog):
    content = json.dumps(sorted(catalog, key=lambda c: c["id"]), sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def capability_for_tool(tool_name, catalog=None):
    matches = [(len(prefix), item["id"]) for item in (load_catalog() if catalog is None else catalog)
               if item["kind"] == "tool" for prefix in item["tool_prefixes"] if tool_name.startswith(prefix)]
    return max(matches)[1] if matches else None


def lint_catalog(catalog, embed_fn):
    """Each query example must retrieve its own capability among the same kind."""
    examples = [(item, example) for item in catalog for example in item["examples"]]
    if not examples:
        return []
    texts = [example for _, example in examples]
    documents, queries = embed_fn(texts, "document"), embed_fn(texts, "query")
    if len(documents) != len(texts) or len(queries) != len(texts):
        raise ValueError("Embedding count differs from example count")
    problems = []
    for (owner, example), query in zip(examples, queries):
        scores = {}
        for (candidate, _), vector in zip(examples, documents):
            if candidate["kind"] == owner["kind"]:
                scores[candidate["id"]] = max(scores.get(candidate["id"], -1.0), cosine(query, vector))
        best = max(scores.values())
        winners = sorted(key for key, score in scores.items() if abs(score - best) < 1e-9)
        if winners != [owner["id"]]:
            problems.append(owner["id"] + ": " + repr(example) + " collides with " + ", ".join(winners))
    return problems
