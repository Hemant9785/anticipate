import json
import pytest

from harness.agent.loops import put, rows
from harness.agent.maintenance import clear_data
from harness.apps.store import PhoneStore


class Coll:
    def __init__(self, ids):self.ids=list(ids)
    def get(self,**k):return {"ids":list(self.ids)}
    def delete(self,ids):self.ids=[i for i in self.ids if i not in ids]


class Facts:
    def __init__(self):self.items=["a","b"];self.cleared=False
    def clear(self):self.items=[];self.cleared=True


class FakeMem:
    def __init__(self,tmp):
        import sqlite3
        self.vector_store=type("V",(),{"_knowledge":Coll(["k1","k2"]),"_conversations":Coll(["c1"]),"_preferences":Coll([])})()
        self._fact_store=Facts();self._profile_store=Facts()
        self.db=tmp/"ki.db"
        with sqlite3.connect(self.db) as c:
            c.execute("CREATE TABLE knowledge (id TEXT)");c.execute("INSERT INTO knowledge VALUES ('k1')")
        self._knowledge_index=type("K",(),{"db_path":self.db})()
        self._conversations={"t":1};self.current_topic="t";self.current_messages=[1];self.saved=0
    def get_all_facts(self):return self._fact_store.items
    def _save_conversations(self):self.saved+=1


class Idle:
    interactions=[1];deliveries=[1];last_trace=[1];last_run_at="x"


def make(tmp_path):
    store=PhoneStore(tmp_path/"phone.db")
    with store._conn() as c:c.execute("CREATE TABLE IF NOT EXISTS sessions (id TEXT PRIMARY KEY, data TEXT NOT NULL)");c.execute("INSERT INTO sessions VALUES('s','[]')")
    put(store,"open_loops",{"id":"l1","contact":"Rohan"});put(store,"proposed_artifacts",{"id":"p1"})
    return store


def count(store,table):
    with store._conn() as c:return c.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def test_phone_empty_leaves_apps_empty_and_clears_loops(tmp_path):
    store=make(tmp_path);assert store.list("messages")["items"]
    clear_data(["phone_empty"],store)
    assert all(store.list(a)["items"]==[] for a in store.APPS)
    assert rows(store,"open_loops")==[] and count(store,"sessions")==1


def test_phone_seed_restores_seed(tmp_path):
    store=make(tmp_path);store.clear_all()
    clear_data(["phone_seed"],store)
    assert store.list("messages")["items"] and rows(store,"open_loops")==[]


def test_memory_clear_in_place(tmp_path):
    store=make(tmp_path);mem=FakeMem(tmp_path)
    out=clear_data(["memory"],store,mem)
    assert mem.vector_store._knowledge.ids==[] and mem.vector_store._conversations.ids==[]
    assert mem._fact_store.cleared and mem._profile_store.cleared and mem._conversations=={} and mem.saved==1
    assert out["cleared"]["memory"]["knowledge_index"]==1
    assert store.list("messages")["items"] and rows(store,"open_loops")  # untouched


def test_chat_and_agent_state_scopes(tmp_path):
    store=make(tmp_path);idle=Idle()
    clear_data(["chat"],store);assert count(store,"sessions")==0 and rows(store,"open_loops")
    clear_data(["agent_state"],store,idle=idle)
    assert rows(store,"open_loops")==[] and rows(store,"proposed_artifacts")==[] and idle.interactions==[]
    assert store.list("messages")["items"]


def test_all_clears_everything(tmp_path):
    store=make(tmp_path);mem=FakeMem(tmp_path)
    out=clear_data(["all"],store,mem,Idle())
    assert all(store.list(a)["items"]==[] for a in store.APPS)
    assert count(store,"sessions")==0 and mem._fact_store.cleared and "memory" in out["cleared"]


def test_unknown_or_empty_scopes_rejected(tmp_path):
    store=make(tmp_path)
    with pytest.raises(ValueError):clear_data(["bogus"],store)
    with pytest.raises(ValueError):clear_data([],store)


def test_memory_scope_without_memory_is_safe(tmp_path):
    assert clear_data(["memory"],make(tmp_path),None)["cleared"]["memory"]=={"available":False}


def test_fresh_scope_wipes_state_and_reseeds_phone(tmp_path):
    store=make(tmp_path);store.clear_all()
    mem=FakeMem(tmp_path)
    out=clear_data(["fresh"],store,mem)
    assert set(out["scopes"])=={"phone_seed","memory","chat","agent_state"}
    assert store.list("messages")["items"]                      # phone re-seeded, not empty
    assert rows(store,"open_loops")==[] and rows(store,"proposed_artifacts")==[]
    assert count(store,"sessions")==0 and mem.get_all_facts()==[]


def test_fresh_start_forgets_recent_turns_used_by_the_predictor(tmp_path):
    store=make(tmp_path)
    with store._conn() as c:
        c.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
        c.execute("INSERT OR REPLACE INTO meta VALUES('recent_turns', ?)", (json.dumps([{"query":"best Galaxy S25 price","answer":"..."}]),))
    clear_data(["fresh"],store,FakeMem(tmp_path))
    with store._conn() as c:
        assert c.execute("SELECT COUNT(*) FROM meta WHERE key='recent_turns'").fetchone()[0]==0


def test_fresh_start_clears_all_suggestion_state(tmp_path):
    from harness.clock import phone_clock
    from harness.suggest.state import SuggestState, TABLES

    store = make(tmp_path)
    state = SuggestState(store)
    suggestion = {"id": "s1", "key": "calendar+cron", "title": "Schedule briefing"}
    from harness.suggest.topics import TopicCounter
    topics = TopicCounter(store, lambda texts, kind: [[1, 0] for _ in texts])
    topics.observe({"new_topic": "Schedule"})
    state.note_shown(suggestion)
    state.record_feedback(suggestion, "dislike")
    state.tick()
    from datetime import datetime  # compare with a tolerance: two clock reads can straddle a second boundary
    muted_at = datetime.fromisoformat(state.list_muted()[0]["muted_at"])
    assert abs((phone_clock.now() - muted_at).total_seconds()) < 5

    out = clear_data(["fresh"], store)

    assert all(out["cleared"]["agent_state"][table] == 1 for table in TABLES)
    assert all(count(store, table) == 0 for table in TABLES)
    assert state.recent_log() == {"suggestions": [], "clusters": [], "feedback": []}
    assert state.list_muted() == []
    assert count(store, "suggest_topics") == 0
    assert state.allowed("calendar+cron")
    assert store.list("messages")["items"]
