"""Shared provenance and literal-copy checks at outbound execution boundaries."""
import re
import unicodedata
from memory.lifecycle import source_refs
from .registry import REGISTRY

REF = re.compile(r"\{\{(s\w+)\.([\w.]+)\}\}")
EMAIL = re.compile(r"(?<![\w.+@-])[\w.+-]+@(?:[\w-]+\.)+[\w-]+(?![\w@-])")
DIGITS = re.compile(r"(?<!\w)\+?\d(?:[\W_]*\d)*(?!\w)")


def _tokens(value):
    # Preserve Unicode word characters, including combining marks within a word.
    # Python's bare \w would split e.g. a Devanagari word at its vowel marks.
    tokens = []
    token = ""
    for char in unicodedata.normalize("NFC", str(value)).casefold():
        if char.isalnum() or char == "_" or (token and unicodedata.category(char).startswith("M")):
            token += char
        elif token:
            tokens.append(token)
            token = ""
    if token:
        tokens.append(token)
    return tokens


def _identifiers(value):
    """Shape only: whole email addresses or >=9 digits, ignoring separators.

    Nine digits excludes short quantities and eight-digit compact dates. This is
    deliberately a length heuristic, not a phone/account/topic classifier.
    """
    emails = {m.group().casefold() for m in EMAIL.finditer(value)}
    numbers = {"".join(str(int(c)) for c in m.group() if c.isdecimal())
               for m in DIGITS.finditer(value)}
    return emails, {number for number in numbers if len(number) >= 9}


def _ordinary_tokens(value):
    """Keep identifier spans as phrase boundaries; retain ordinary quantities."""
    spans = [m.span() for m in EMAIL.finditer(value)]
    spans.extend(m.span() for m in DIGITS.finditer(value)
                 if sum(c.isdecimal() for c in m.group()) >= 9)
    tokens = []
    end = 0
    for start, stop in sorted(spans):
        if start < end:
            continue
        tokens.extend(_tokens(value[end:start]))
        tokens.append(None)
        end = stop
    tokens.extend(_tokens(value[end:]))
    return tokens


def private_text_match(outbound, values):
    """Shared chat/ActionGate/idle matching; never match a scalar substring.

    Require a whole multi-token value, three consecutive tokens from one value
    (a mere pair from a longer text is ordinary language), an identifying shape,
    or the longer-query overlap rule. Numeric runs use the shape rule alone.
    Individual values stay separate so unrelated fields cannot create a phrase.
    """
    outbound = str(outbound)
    values = [str(value) for value in values if str(value).strip()]
    emails, numbers = _identifiers(outbound)
    # Shapes are compared whole; fragments of an address/number are not phrases.
    def phrases(tokens):
        return {run for run in zip(tokens, tokens[1:], tokens[2:])
                if all(run) and not all(token.isdecimal() for token in run)}
    outgoing = _ordinary_tokens(outbound)
    outgoing_phrases = phrases(outgoing)
    for value in values:
        source_emails, source_numbers = _identifiers(value)
        # A number may be written with or without its country prefix.
        if emails & source_emails or any(a.endswith(b) or b.endswith(a) for a in numbers for b in source_numbers):
            return True
        source = _ordinary_tokens(value)
        whole = len(source) >= 2 and all(source) and not all(t.isdecimal() for t in source) and any(
            outgoing[i:i + len(source)] == source for i in range(len(outgoing) - len(source) + 1))
        if whole or outgoing_phrases.intersection(phrases(source)):
            return True
    return private_overlap(" ".join(t for t in outgoing if t),
                           " ".join(t for value in values for t in _ordinary_tokens(value) if t))


def texts(value):
    """Yield data strings, excluding dictionary keys and provenance labels."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            if key not in {"private", "data_class", "metadata", "source_refs"}:
                yield from texts(item)
    elif isinstance(value, list):
        for item in value:
            yield from texts(item)


def private_overlap(query, private_text):
    """Queries of at least five tokens with >=60% covered by private source tokens."""
    tokens = _tokens(query)
    source = set(_tokens(private_text))
    shared = [t for t in tokens if t in source]
    return (len(tokens) >= 5 and len(set(shared)) >= 2
            and any(not t.isdecimal() for t in shared) and len(shared) / len(tokens) >= .6)


def is_private(value):
    """Use stored labels and known source schemas, never topic or content words."""
    if not isinstance(value, dict): return False
    meta=value.get("metadata")
    tags={**value, **(meta if isinstance(meta,dict) else {})}
    if value.get("private") is True or value.get("data_class")=="private" or tags.get("private") is True or tags.get("data_class")=="private":
        return True
    private_apps={spec["app"] for spec in REGISTRY.values() if spec["data_class"]=="private"}
    return any(ref.get("app") in private_apps for ref in source_refs(tags))


def private_records(items):
    """Unpack fact bundles without losing the individual records' provenance."""
    for item in items or []:
        if hasattr(item,"to_dict"): item=item.to_dict()
        if not isinstance(item,dict): continue
        if is_private(item): yield item
        for fact in item.get("facts",[]) if isinstance(item.get("facts"),list) else []:
            yield from private_records([fact])


def private_copy(outbound, record):
    """Compare record data with the shared matcher, without topic classifiers."""
    data={k:v for k,v in record.items() if k not in {
        "id","entity_type","relationship","source_topic","source","app","source_id",
        "created_at","updated_at","expires_at","tier","ok","step","tool","args"}}
    values=[value for value in texts(data) if value.strip()]
    return private_text_match(outbound, values)


def check_egress(tool, original_args, prepared_args, outputs, registry, memories=()):
    if registry.get(tool, {}).get("egress") not in {"external", "outward"}:
        return None
    sources = []
    for value in texts(original_args):
        for match in REF.finditer(value):
            sid = match.group(1)
            if is_private(outputs.get(sid, {})) and sid not in sources:
                sources.append(sid)
    reason = "Reference substituted from private tool output"
    # Also catch literal copies, including private text in an outward message body.
    outbound = prepared_args.get("query" if tool == "web_search" else "body", "")
    # Every outbound argument is data, including recipient/address fields.
    outgoing=list(texts(prepared_args))
    if not sources:
        for sid, result in outputs.items():
            if is_private(result) and any(private_copy(value,result) for value in outgoing):
                sources.append(sid)
        reason = "Outgoing data copied from private tool output"
    memory_sources=[]
    for index,record in enumerate(private_records(memories)):
        if any(private_copy(value,record) for value in outgoing):
            memory_sources.append(str(record.get("id") or record.get("entity") or "memory:"+str(index)))
    if not sources and not memory_sources:
        return None
    result={"source_step": sources[0] if sources else memory_sources[0], "source_steps": sources, "tool": tool,
            "reason": reason if sources else "Outgoing data copied from private memory", "text": outbound, "args": prepared_args}
    if memory_sources: result["source_memories"]=memory_sources
    return result


def private_memory_texts(memory):
    """Read data values from explicitly private records or known private app sources."""
    if not memory:
        return []
    out = []
    def collect(value):
        if hasattr(value, "to_dict"):
            value = value.to_dict()
        if not isinstance(value, dict):
            return
        for record in private_records([value]):
            data=record.get("attributes") if "entity" in record else record
            out.extend(value for value in texts(data) if value.strip())
            if record.get("entity"): out.append(record["entity"])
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
