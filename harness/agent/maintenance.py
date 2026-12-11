"""Data-clearing helpers for the harness (phone data, agent memory, chat history, agent state).

Memory is cleared in place through the live MemorySystem object (collections emptied, JSON stores
rewritten) so no file under the running Chroma client is deleted.
"""

SCOPES = ("phone_seed", "phone_empty", "memory", "chat", "agent_state", "all", "fresh")
AGENT_STATE_TABLES = ("idle_queue", "prediction_report", "idle_delivery", "open_loops", "proposed_artifacts",
                      "suggest_topics", "suggest_feedback", "suggest_keys", "suggest_log", "suggest_meta")


def clear_memory(memory):
    """Empty every memory store of a live MemorySystem. Returns counts of what was removed."""
    if memory is None:
        return {"available": False}
    removed = {"available": True}
    vs = memory.vector_store
    for name in ("_knowledge", "_conversations", "_preferences"):
        coll = getattr(vs, name, None)
        if coll is None:
            continue
        ids = coll.get().get("ids", [])
        for i in range(0, len(ids), 500):
            coll.delete(ids=ids[i:i + 500])
        removed[name.strip("_")] = len(ids)
    index = getattr(memory, "_knowledge_index", None)
    if index is not None:
        import sqlite3
        with sqlite3.connect(index.db_path) as conn:
            removed["knowledge_index"] = conn.execute("DELETE FROM knowledge").rowcount
            conn.commit()
    removed["facts"] = len(memory.get_all_facts())
    memory._fact_store.clear()
    memory._profile_store.clear()
    memory._conversations = {}
    memory._conversations_loaded = True
    memory._save_conversations()
    memory.current_topic = None
    memory.current_messages = []
    return removed


def clear_chat(store):
    with store._conn() as c:
        n = c.execute("DELETE FROM sessions").rowcount if _has_table(c, "sessions") else 0
    return {"sessions": n}


def clear_agent_state(store, idle=None):
    removed = {}
    with store._conn() as c:
        for table in AGENT_STATE_TABLES:
            if _has_table(c, table):  # suggestion tables only exist once the suggester has run
                removed[table] = c.execute(f"DELETE FROM {table}").rowcount
        # recent chat turns kept for the idle Predictor live in meta, and must not survive a reset
        if _has_table(c, "meta"):
            removed["recent_turns"] = c.execute("DELETE FROM meta WHERE key='recent_turns'").rowcount
    if idle is not None:
        idle.interactions = []
        idle.deliveries = []
        idle.last_trace = []
        idle.last_run_at = None
    return removed


def _has_table(conn, name):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def clear_data(scopes, store, memory=None, idle=None):
    """Run the requested scopes. 'all' = everything, with the phone apps left EMPTY.
    If both phone_seed and phone_empty are requested, empty wins."""
    scopes = set(scopes or [])
    unknown = scopes - set(SCOPES)
    if unknown:
        raise ValueError("Unknown scope(s): " + ", ".join(sorted(unknown)))
    if not scopes:
        raise ValueError("At least one scope is required")
    if "fresh" in scopes:
        # Fresh start: everything wiped, phone re-seeded (the caller also resets the mock clock first).
        scopes = {"phone_seed", "memory", "chat", "agent_state"}
    elif "all" in scopes:
        scopes = {"phone_empty", "memory", "chat", "agent_state"}
    done = {}
    if "phone_empty" in scopes:
        done["phone_empty"] = store.clear_all()
    elif "phone_seed" in scopes:
        done["phone_seed"] = store.reset()
    if "agent_state" in scopes or "phone_seed" in scopes or "phone_empty" in scopes:
        # Open loops/proposals/idle entries refer to phone items, so they go with a phone wipe.
        done["agent_state"] = clear_agent_state(store, idle)
    if "chat" in scopes:
        done["chat"] = clear_chat(store)
    if "memory" in scopes:
        done["memory"] = clear_memory(memory)
    from harness.debug import recorder as debug
    debug.safe(debug.recorder.clear)()
    return {"ok": True, "scopes": sorted(scopes), "cleared": done}
