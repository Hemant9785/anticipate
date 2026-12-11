"""Build current-state snapshots from executed tool provenance, never topic words."""
import hashlib
import json
from datetime import timedelta

from harness.clock import phone_clock
from memory.lifecycle import canonical_app
from .registry import REGISTRY


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def _identities(node):
    ids = set()
    if isinstance(node, dict):
        for key, value in node.items():
            if key in {"id", "url"} and isinstance(value, str) and value:
                ids.add(value)
            elif isinstance(value, (dict, list)):
                ids.update(_identities(value))
    elif isinstance(node, list):
        for value in node:
            ids.update(_identities(value))
    return ids


def snapshots(facts, results):
    """Consolidate all supported facts per source item in this observation.

    Without an item ID, use the executed tool/arguments as snapshot identity.
    Generated wording and transient plan-step IDs never determine stored identity.
    """
    sources = []
    for result in results:
        spec = REGISTRY.get(result.get("tool"))
        if result.get("ok") is not True or not spec:
            continue
        payload = {k: v for k, v in result.items() if k not in {"args", "step", "tool"}}
        sources.append((result, spec, _identities(payload)))
    groups, errors = {}, []
    for fact in facts if isinstance(facts, list) else []:
        if not isinstance(fact, dict) or not isinstance(fact.get("tier"), str) or fact["tier"] not in {"durable", "volatile"}:
            errors.append("Unknown or missing memory tier")
            continue
        text = fact.get("text")
        if not isinstance(text, str) or not text.strip():
            continue
        ident = fact.get("id") or fact.get("source_id") or ""
        step = fact.get("source_step")
        if not isinstance(ident, str) or (step is not None and not isinstance(step, str)) or not isinstance(fact.get("app", ""), str):
            errors.append("Malformed observation provenance")
            continue
        # Older observer replies used source_id for the plan step.
        if not fact.get("id") and any(ident == r.get("step") for r, _, _ in sources):
            step, ident = ident, ""
        candidates = [s for s in sources if (not step or s[0].get("step") == step)
                      and (not ident or ident in s[2])]
        if not step and not ident and fact.get("app"):
            candidates = [s for s in candidates if s[1]["app"] == canonical_app(fact["app"])]
        if len(candidates) != 1:
            errors.append("Observation has unresolved tool provenance")
            continue
        result, spec, ids = candidates[0]
        app = spec["app"]
        if not ident and len(ids) == 1 and app != "web":
            ident = next(iter(ids))
        source_id = ident or "read:" + _digest([result["tool"], result.get("args", {})])
        key = _digest(["snapshot", app, source_id])
        try:
            ttl = max(1, min(int(fact.get("ttl_seconds", spec["freshness_seconds"])), spec["freshness_seconds"]))
        except (ValueError, TypeError, OverflowError):
            ttl = spec["freshness_seconds"]
        refs = [{"app": app, "source_id": source_id, "scope": "item" if ident else "query"}]
        if not ident:
            refs.extend({"app": app, "source_id": i} for i in sorted(ids))
        metadata = {"tier": "volatile", "app": app, "source_id": source_id,
                    "idempotency_key": key, "source_refs": json.dumps(refs, sort_keys=True),
                    "data_class": "private" if result.get("private") or spec["data_class"] == "private" else "public",
                    "expires_at": (phone_clock.now() + timedelta(seconds=ttl)).isoformat()}
        group = groups.setdefault(key, {"texts": {}, "metadata": metadata})
        group["texts"].setdefault(" ".join(text.casefold().split()), text.strip())
        if metadata["data_class"] == "private":
            group["metadata"]["data_class"] = "private"
        group["metadata"]["expires_at"] = min(group["metadata"]["expires_at"], metadata["expires_at"])
    return [("\n".join(g["texts"][k] for k in sorted(g["texts"])), g["metadata"]) for g in groups.values()], errors
