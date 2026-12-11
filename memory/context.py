"""Bound complete memory records using existing embeddings, with no generative calls."""
import json
from harness.debug import recorder as debug


CONTEXT_CHARS = 12000
PROFILE_CHARS = 4000
OMITTED = "More memory exists; only records fitting the context budget are shown."


def render_context(items):
    parts = []
    for item in items:
        if item.get("facts"):
            parts.append("User-mentioned facts:\n" + json.dumps(item["facts"], ensure_ascii=False))
        elif item.get("profile"):
            parts.append("User profile:\n" + item["profile"])
        elif item.get("content"):
            parts.append(item["content"])
    return "\n\n".join(parts)


def _pack(selected):
    facts = [json.loads(i["content"]) for i in selected if i["kind"] == "fact"]
    profiles = [i["content"] for i in selected if i["kind"] == "profile"]
    result = ([{"facts": facts}] if facts else [])
    if profiles:
        result.append({"profile": "\n".join(profiles)})
    result.extend({"id": i["id"], "content": i["content"], "metadata": i.get("metadata", {})}
                  for i in selected if i["kind"] not in {"fact", "profile"})
    return result


def _fits(items, budget):
    return (max(len(render_context(_pack(items))), len(json.dumps(_pack(items), ensure_ascii=False))) <= budget
            and len("\n".join(i["content"] for i in items if i["kind"] == "profile")) <= PROFILE_CHARS)


def retrieve_context(memory, query, budget=CONTEXT_CHARS):
    candidates, seen = [], set()

    def add(ident, kind, content, **extra):
        if ident in seen or not content:
            return
        seen.add(ident)
        candidates.append({"id": ident, "kind": kind, "content": content, **extra})

    for fact in memory.get_all_facts():
        data = fact.to_dict() if hasattr(fact, "to_dict") else dict(fact)
        entity = data.get("entity", "").strip().lower()
        add("fact:" + entity, "fact", json.dumps(data, ensure_ascii=False))
    profile = memory.get_user_profile()
    if hasattr(profile, "to_prompt_dict"):
        for name, value in profile.to_prompt_dict().items():
            for entry in value if isinstance(value, list) else [value]:
                add(f"profile:{name}:{entry.strip().casefold()}", "profile", f"{name}: {entry}" if entry else "")
    elif profile is not None:
        add("profile", "profile", profile.to_prompt_text())
    search = getattr(memory, "search_active_knowledge", None)
    for hit in search(None, None) if search else []:
        metadata = hit.get("metadata") or {}
        content = metadata.get("full_content") or hit.get("content", "")
        metadata = {key: value for key, value in metadata.items() if key != "full_content"}
        # Source identity takes priority; content is only a fallback for old hits.
        if metadata.get("app") == "conversations" and metadata.get("source_id"):
            ident = "conversation:" + str(metadata["source_id"])
        else:
            ident = "knowledge:" + str(hit.get("id") or json.dumps([metadata, content], sort_keys=True, ensure_ascii=False))
        add(ident, "knowledge", content, metadata=metadata)
    vector = getattr(memory, "_vector_store", None)
    search = getattr(memory, "search_conversations", None)
    conversations = getattr(memory, "_conversations", None)
    for conv in conversations.values() if conversations is not None else (search(query, 4) if search else []):
        data = {"topic": conv.topic, "summary": conv.summary or getattr(conv, "running_summary", ""),
                "key_info": getattr(conv, "key_info", []), "preferences": getattr(conv, "user_preferences", [])}
        if not data["summary"]:
            data["messages"] = [m.to_dict() for m in getattr(conv, "messages", [])]
        add("conversation:" + conv.topic, "conversation", "Relevant conversations:\n" + json.dumps(data, ensure_ascii=False))
    if hasattr(vector, "context_records"):
        for hit in vector.context_records("conversations"):
            meta = hit.get("metadata") or {}
            ident = "conversation:" + str(meta.get("topic") or hit["id"])
            add(ident, "conversation", "Relevant conversations:\n" + hit.get("content", ""), metadata=meta)
    search = getattr(vector, "search_preferences", None)
    preferences = vector.context_records("preferences") if hasattr(vector, "context_records") else (search(query, 4) if search else [])
    for hit in preferences:
        content = hit.get("content", "")
        add("preference:" + str(hit.get("id") or content), "preference", "User preferences:\n" + content)
    temporal = getattr(memory, "temporal_context_for_query", None)
    time_context = temporal(query) if temporal else None
    if time_context:
        add("temporal", "temporal", time_context)
    # Small stores are complete and require no ranking or embedding requests.
    if _fits(candidates, budget):
        debug.note("Memory budget decision", {"candidates":len(candidates),"selected":len(candidates),"budget":budget,"path":"complete store; no ranking"})
        return _pack(candidates)
    candidates.sort(key=lambda item: item["id"])
    try:
        order = vector.rank_context(query, [item["content"] for item in candidates])
        candidates = [candidates[index] for index in order]
    except Exception as exc:
        debug.note("Memory ranking fallback", {"reason":str(exc),"path":"stable identity order"})
        # Stable identity order also works when embeddings are unavailable.
        pass
    selected = []
    notice = {"content": OMITTED, "source": "context_status"}
    notice_size = len(json.dumps(notice)) + 2
    available = max(0, budget - notice_size)
    for item in candidates:
        if _fits(selected + [item], available):
            selected.append(item)
    result = _pack(selected)
    debug.note("Memory budget decision", {"candidates":len(candidates),"selected":len(selected),"budget":budget,"omitted":[i["id"] for i in candidates if i not in selected]})
    if budget >= notice_size + 2:
        result.append(notice)
    return result
