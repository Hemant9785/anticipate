"""Shared provenance and literal-copy checks at outbound execution boundaries."""
import re

REF = re.compile(r"\{\{(s\w+)\.([\w.]+)\}\}")


def texts(value):
    """Yield data strings, excluding dictionary keys and provenance labels."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            if key not in {"private", "data_class"}:
                yield from texts(item)
    elif isinstance(value, list):
        for item in value:
            yield from texts(item)


def private_overlap(query, private_text):
    """Queries of at least five tokens with >=60% covered by private source tokens."""
    tokens = re.findall(r"\w+", str(query).casefold())
    source = set(re.findall(r"\w+", str(private_text).casefold()))
    shared = [t for t in tokens if t in source]
    return len(tokens) >= 5 and len(shared) / len(tokens) >= .6


def check_egress(tool, original_args, prepared_args, outputs, registry):
    if registry.get(tool, {}).get("egress") not in {"external", "outward"}:
        return None
    sources = []
    for value in texts(original_args):
        for match in REF.finditer(value):
            sid = match.group(1)
            if outputs.get(sid, {}).get("private") and sid not in sources:
                sources.append(sid)
    reason = "Reference substituted from private tool output"
    # Also catch literal copies, including private text in an outward message body.
    outbound = prepared_args.get("query" if tool == "web_search" else "body", "")
    if not sources:
        for sid, result in outputs.items():
            if result.get("private") and private_overlap(outbound, " ".join(texts(result))):
                sources.append(sid)
        reason = "Literal query has >=5 tokens and >=60% overlap with private tool output"
    if not sources:
        return None
    return {"source_step": sources[0], "source_steps": sources, "tool": tool,
            "reason": reason, "text": outbound, "args": prepared_args}


def private_memory_texts(memory):
    """Read private/notes-tagged facts and knowledge, without using untagged data."""
    if not memory:
        return []
    out = []
    def collect(value):
        if hasattr(value, "to_dict"):
            value = value.to_dict()
        if not isinstance(value, dict):
            return
        meta = value.get("metadata")
        attrs = value.get("attributes")
        tags = {**(attrs if isinstance(attrs,dict) else {}), **value,
                **(meta if isinstance(meta,dict) else {})}
        labels = " ".join(str(tags.get(k, "")) for k in
                          ("app", "source", "source_type", "source_topic", "source_topics", "data_class", "sensitivity", "entity_type"))
        if tags.get("private") is True or re.search(r"private|personal|secret|notes?", labels, re.I):
            out.append(" ".join(texts(value)))
    try:
        for fact in memory.get_all_facts():
            collect(fact)
    except Exception:
        pass
    try:
        found = memory.vector_store._knowledge.get(include=["documents", "metadatas"])
        for doc, meta in zip(found.get("documents", []), found.get("metadatas", [])):
            collect({"content": doc, "metadata": meta})
    except Exception:
        pass
    return out
