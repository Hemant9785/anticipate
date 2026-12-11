"""Select and render compact memory using existing embeddings, without LLM calls."""
import json
import re
from difflib import SequenceMatcher
from datetime import datetime
from harness.clock import phone_clock
from harness.debug import recorder as debug


CONTEXT_CHARS = 4000
PROFILE_CHARS = 1000
MAX_USER_ITEMS = 8
MAX_RESEARCH = 3
MAX_RELATED_TOPICS = 2
FALLBACK_ITEMS = 2
SUMMARY_CHARS = 500
REPLY_CHARS = 500
MIN_RELEVANCE = 0.5
DUPLICATE_SIMILARITY = 0.96
TEXT_SIMILARITY = 0.9
STALE_NOTE = "Memory may be out of date; use web search or the phone's apps for current information."
LIVE_SOURCE_NOTE = "Phone apps are live sources; use saved research when it already covers the question."


def memory_as_of(item):
    """Use saved timestamps only; undated records retain their current wording."""
    if not isinstance(item,dict): return ""
    meta=item.get("metadata") if isinstance(item.get("metadata"),dict) else {}
    for value in (item.get("updated_at"),item.get("created_at"),meta.get("updated_at"),
                  meta.get("created_at"),meta.get("saved_at"),meta.get("timestamp")):
        if not value: continue
        try:
            saved=datetime.fromisoformat(str(value).replace("Z","+00:00"))
            zone=phone_clock.now().tzinfo
            if saved.tzinfo is None: saved=saved.replace(tzinfo=zone)
            saved=saved.astimezone(zone)
            period="am" if saved.hour<12 else "pm"
            return f"As of {saved.day} {saved:%B %Y}, {saved.hour % 12 or 12}:{saved:%M:%S} {period}: "
        except (ValueError,TypeError,OverflowError,OSError): continue
    return ""


def shorten(text, limit):
    text = str(text).strip()
    if len(text) <= limit:
        return text
    ends = list(re.finditer(r"[.!?\u3002\uff01\uff1f](?=\s|$)", text[:limit]))
    if ends:
        return text[:ends[-1].end()]
    return text[:limit - 1].rsplit(" ", 1)[0] + "\u2026"


def last_exchange(messages):
    rows = [m if isinstance(m, dict) else m.to_dict() for m in messages]
    for index in range(len(rows) - 1, -1, -1):
        if rows[index].get("role") == "user":
            reply = next((m.get("content", "") for m in rows[index + 1:] if m.get("role") == "assistant"), "")
            return "User: " + str(rows[index].get("content", "")) + ("\nAssistant: " + shorten(reply, REPLY_CHARS) if reply else "")
    return ""


def fact_text(fact):
    text = str(fact.get("entity", ""))
    if fact.get("relationship"):
        text += " (" + fact["relationship"] + ")"
    attributes = fact.get("attributes") or {}
    if attributes:
        text += ": " + ", ".join(f"{key} {value}" for key, value in attributes.items())
    return text


def _normal(text):
    return " ".join(re.findall(r"\w+", str(text).casefold()))


def _repeat(first, second):
    a, b = _normal(first), _normal(second)
    if re.findall(r"\d+", a) != re.findall(r"\d+", b): return False
    return a == b or SequenceMatcher(None, a, b).ratio() >= TEXT_SIMILARITY


def active(item, now):
    meta = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
    if meta.get("tier") in {"staged", "pointer", "procedure"} or str(item.get("id", "")).startswith("staged_"):
        return False
    expiry = meta.get("expires_at")
    if expiry:
        try:
            saved = datetime.fromisoformat(expiry)
            if saved.tzinfo is None: saved = saved.replace(tzinfo=now.tzinfo)
            return saved >= now
        except (ValueError, TypeError):
            return False
    return True


def render_context(items):
    if isinstance(items, str):
        return items
    topics, about, research = [], [], []
    for item in items or []:
        if item.get("facts"):
            about.extend((fact_text(fact), memory_as_of(fact) + fact_text(fact), False) for fact in item["facts"])
        elif item.get("profile"):
            about.extend((line, memory_as_of(item) + line, True) for line in item["profile"].splitlines() if line)
        elif item.get("kind") == "conversation":
            label = "Current topic" if item.get("current") else "Related earlier topic"
            text = label + ": " + item["topic"]
            if item.get("summary"): text += "\nSummary: " + item["summary"]
            if item.get("exchange"): text += "\nLast exchange:\n" + item["exchange"]
            topics.append(text)
        elif item.get("content") or item.get("summary"):
            research.append(memory_as_of(item) + str(item.get("content") or item["summary"]))
    unique = []
    for plain, line, profile in about:
        if not any((_repeat(plain, old[0]) if profile else _normal(plain) == _normal(old[0])) for old in unique):
            unique.append((plain, line))
    return "\n".join(topics + (["About the user:\n" + "\n".join("- " + line for _, line in unique)] if unique else [])
                     + (["Saved research:\n" + "\n".join("- " + line for line in research)] if research else []))


def _pack(rows):
    result = []
    facts = [i["fact"] for i in rows if i["kind"] == "fact"]
    if facts: result.append({"facts": facts})
    result.extend({"profile": i["content"]} if i["kind"] == "profile" else i for i in rows if i["kind"] != "fact")
    return result


def retrieve_context(memory, query, budget=CONTEXT_CHARS):
    candidates, seen = [], set()
    now = getattr(memory, "_retrieval_clock", phone_clock.now)()

    def add(ident, kind, content, **extra):
        if ident in seen or not content: return
        seen.add(ident)
        candidates.append({"id": ident, "kind": kind, "content": content, **extra})

    for fact in memory.get_all_facts():
        data = fact.to_dict() if hasattr(fact, "to_dict") else dict(fact)
        add("fact:" + data.get("entity", "").strip().casefold(), "fact", fact_text(data), fact=data)
    profile = memory.get_user_profile()
    if hasattr(profile, "to_prompt_dict"):
        for name, value in profile.to_prompt_dict().items():
            for entry in value if isinstance(value, list) else [value]:
                if entry: add(f"profile:{name}:{entry.strip().casefold()}", "profile", str(entry))
    elif profile is not None:
        add("profile", "profile", profile.to_prompt_text())
    vector = getattr(memory, "_vector_store", None)
    search = getattr(memory, "search_active_knowledge", None)
    excluded = []
    for hit in search(None, None) if search else []:
        meta = hit.get("metadata") or {}
        if not active(hit, now):
            excluded.append(str(hit.get("id", ""))); continue
        # Conversation indexes are derived copies, not research.
        if meta.get("app") == "conversations":
            excluded.append(str(hit.get("id", ""))); continue
        content = meta.get("full_content") or hit.get("content", "")
        ident = "knowledge:" + str(hit.get("id") or json.dumps([meta, content], sort_keys=True, ensure_ascii=False))
        add(ident, "knowledge", content, metadata={k: v for k, v in meta.items() if k != "full_content"})
    conversations = getattr(memory, "_conversations", None)
    search = getattr(memory, "search_conversations", None)
    conversations = list(conversations.values()) if conversations is not None else (search(query, MAX_RELATED_TOPICS) if search else [])
    current = getattr(memory, "current_topic", None)
    for conv in conversations:
        summary = getattr(conv, "running_summary", "") or conv.summary
        add("conversation:" + conv.topic, "conversation", summary or conv.topic,
            topic=conv.topic, summary=shorten(summary, SUMMARY_CHARS), current=conv.topic == current,
            exchange=last_exchange(getattr(conv, "messages", [])) if conv.topic == current else "")
    if current and not any(i.get("current") for i in candidates):
        add("conversation:" + current, "conversation", current, topic=current, summary="", current=True, exchange="")
    # Vector conversation documents mix summaries with older turns/key_info;
    # the canonical conversations above are the only topic/history source.
    search = getattr(vector, "search_preferences", None)
    preferences = vector.context_records("preferences") if hasattr(vector, "context_records") else (search(query, MAX_USER_ITEMS) if search else [])
    for hit in preferences:
        add("preference:" + str(hit.get("id") or hit.get("content")), "profile", hit.get("content", ""))
    candidates.sort(key=lambda i: i["id"])
    try:
        ranked = vector.rank_context(query, [i["content"] for i in candidates], with_scores=True) if candidates else []
        ordered = [(candidates[index], score) for index, score in ranked]
        fallback = False
    except Exception as exc:
        debug.note("Memory ranking fallback", {"reason": str(exc), "path": "stable identity order; small caps"})
        ordered = [(i, None) for i in candidates]
        fallback = True
    selected, duplicates = [], []
    counts = {"fact": 0, "profile": 0, "knowledge": 0, "conversation": 0}
    about = []
    # Current topic has priority over ranked optional records.
    ordered.sort(key=lambda row: (not row[0].get("current", False), row[0]["kind"] == "profile"))
    for item, score in ordered:
        kind = item["kind"]
        if kind == "conversation":
            if not item.get("current") and (counts[kind] >= (min(MAX_RELATED_TOPICS, FALLBACK_ITEMS) if fallback else MAX_RELATED_TOPICS)
                                            or score is not None and score < MIN_RELEVANCE): continue
        elif kind == "knowledge":
            if counts[kind] >= (FALLBACK_ITEMS if fallback else MAX_RESEARCH) or score is not None and score < MIN_RELEVANCE: continue
            if any(old["kind"] == kind and (_repeat(item["content"], old["content"]) or
                   not fallback and vector.context_similarity(item["content"], old["content"]) >= DUPLICATE_SIMILARITY) for old in selected):
                duplicates.append(item["id"]); continue
        else:
            if counts["fact"] + counts["profile"] >= MAX_USER_ITEMS: continue
            if kind == "profile" and any(_repeat(item["content"], text) for text in about):
                duplicates.append(item["id"]); continue
            if kind == "profile" and sum(len(i["content"]) for i in selected if i["kind"] == "profile") + len(item["content"]) > PROFILE_CHARS: continue

        if not item.get("current") and len(render_context(_pack(selected + [item]))) > budget: continue
        selected.append(item)
        if kind == "fact":
            fact = item["fact"]
            about.extend([item["content"], fact.get("entity", "")] +
                         [str(value) for value in (fact.get("attributes") or {}).values()] +
                         [f"{key} {value}" for key, value in (fact.get("attributes") or {}).items()])
        elif kind == "profile": about.append(item["content"])
        if not item.get("current"): counts[kind] += 1
    result = _pack(selected) if selected else []
    omitted = [i for i in candidates if i not in selected]
    debug.note("Memory budget decision", {"candidates": len(candidates), "selected": len(selected), "budget": budget,
        "omitted": [i["id"] for i in omitted] + excluded, "topics_omitted": [i["topic"] for i in omitted if i["kind"] == "conversation"],
        "omitted_count": len(omitted) + len(excluded), "duplicates": duplicates,
        "older_messages_omitted": sum(max(0, len(getattr(c, "messages", [])) - (2 if c.topic == current else 0)) for c in conversations)})
    return result
