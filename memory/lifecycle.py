"""Metadata and retirement rules shared by knowledge writers and the harness."""
from harness.debug import recorder as debug
import hashlib
import json
from datetime import datetime

from core.models import KnowledgeStatus


def canonical_app(app):
    # Stored schema aliases, not user-text classification.
    return {"alarm": "alarms", "reminder": "reminders", "web_search": "web"}.get(app, app)


def source_refs(metadata):
    raw = metadata.get("source_refs", [])
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (ValueError, TypeError):
            raw = []
    refs = [dict(r) for r in raw if isinstance(r, dict)] if isinstance(raw, list) else []
    if metadata.get("app"):
        ref = {k: metadata[k] for k in ("app", "source_id", "idempotency_key") if metadata.get(k)}
        refs.append(ref)
    unique = {}
    for ref in refs:
        ref["app"] = canonical_app(ref.get("app", ""))
        unique[json.dumps(ref, sort_keys=True)] = ref
    return list(unique.values())


def combine_metadata(*items, merge=False):
    """Keep taint/provenance; merged knowledge expires at its earliest input expiry.

    Replacement may extend an explicitly supplied expiry. Missing fields inherit
    the old value. Legacy metadata without lifecycle fields remains readable.
    """
    result = {}
    refs = []
    for item in items:
        result.update(item)
        refs.extend(source_refs(item))
    if any(item.get("data_class") == "private" or item.get("private") for item in items):
        result["data_class"] = "private"
    if any(item.get("tier") == "volatile" for item in items):
        result["tier"] = "volatile"
    if merge:
        expiries = [item["expires_at"] for item in items if item.get("expires_at")]
        if expiries:
            result["expires_at"] = min(expiries, key=lambda value: datetime.fromisoformat(value).astimezone())
    if refs:
        unique = {json.dumps(ref, sort_keys=True): ref for ref in refs}
        result["source_refs"] = json.dumps(list(unique.values()), sort_keys=True)
        identities = {(canonical_app(item["app"]), item.get("source_id")) for item in items if item.get("app")}
        if len(identities) > 1:
            for key in ("app", "source_id", "idempotency_key"):
                result.pop(key, None)
    return result


def retire_volatile(memory, *, app=None, source_id=None, now=None):
    """Retire only volatile vectors and their hashes; retain SQLite history.

    A complete successful vector read also lets the expiry sweep reconcile old
    active SQLite orphans. Failed reads/deletes never retire an index record.
    """
    vector = memory.vector_store
    index = getattr(memory, "knowledge_index", None)
    found = vector._knowledge.get(include=["documents", "metadatas"])
    present = set(found.get("ids", []))
    retired = 0
    for ident, meta in zip(found.get("ids", []), found.get("metadatas", [])):
        meta = meta or {}
        if meta.get("tier") != "volatile":
            continue
        if app is not None:
            matches = any(r.get("app") == canonical_app(app) and
                          (source_id is None or r.get("scope") == "query" or str(r.get("source_id", "")) == str(source_id))
                          for r in source_refs(meta))
        else:
            try:
                expiry = datetime.fromisoformat(meta["expires_at"]) if meta.get("expires_at") else None
                if expiry is not None and expiry.tzinfo is None and now is not None:
                    expiry = expiry.replace(tzinfo=now.tzinfo)
                matches = bool(now and expiry and expiry <= now)
            except (ValueError, TypeError):
                matches = False
        if matches and vector.delete(ident, "knowledge") is not False:
            if index:
                index.update_status(ident, KnowledgeStatus.DEPRECATED.value)
            retired += 1
    if now is not None and index:
        for record in index.get_all(status=KnowledgeStatus.ACTIVE.value, limit=-1):
            if record["id"] not in present:
                index.update_status(record["id"], KnowledgeStatus.DEPRECATED.value)
        # Repair a vector whose SQLite insert failed in an earlier write. Never
        # reactivate intentionally merged/deprecated records.
        for ident, meta, content in zip(found.get("ids", []), found.get("metadatas", []), found.get("documents", [])):
            if (meta or {}).get("tier", "durable") not in {"durable", "volatile"}:
                continue
            if index.get_by_id(ident) is None and vector.get_knowledge_by_id(ident) is not None:
                meta = meta or {}
                text = meta.get("full_content") or content
                index.insert({"id": ident, "content_hash": hashlib.sha256(text.encode("utf-8")).hexdigest(),
                              "topic": meta.get("topic", ""), "source_url": meta.get("source_url", ""),
                              "source_type": meta.get("source_type", "web_search"), "summary_preview": debug.truncate(content, 'Knowledge repair preview', stop=200)})
    return retired
