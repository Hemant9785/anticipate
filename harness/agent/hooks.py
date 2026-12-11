"""Phase 2 event hooks configured by the local server."""
from harness.debug import recorder as debug
from harness.agent.loops import create_loop,rows,put
from harness.agent.watcher import on_incoming_message as watch

_store=_llm=_notify=_idle=_memory=None
def configure(store,llm,notify=lambda x:None,idle=None,memory=None):
    global _store,_llm,_notify,_idle,_memory
    _store,_llm,_notify,_idle,_memory=store,llm,notify,idle,memory

def on_turn_end(*args, **kwargs):
    query=kwargs.get("query","");answer=kwargs.get("answer","");trace=kwargs.get("trace",[])
    topic=kwargs.get("topic","")
    try:
        turn={"query":query,"answer":answer,"topic":topic,"created_at":__import__("harness.clock",fromlist=["phone_clock"]).phone_clock.iso()}
        if _idle:_idle.interactions.append(turn)
        if _store:
            with _store._conn() as db:
                row=db.execute("SELECT value FROM meta WHERE key='recent_turns'").fetchone()
                turns=__import__("json").loads(row[0]) if row else []
                turns.append(turn)
                db.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('recent_turns',?)",(__import__("json").dumps(debug.truncate(turns, 'on_turn_end: turns[-20:]', start=-20, stop=None),ensure_ascii=False),))
    except Exception:pass
    if not _store:return None
    try:
        for stage in trace:
            if stage.get("stage")=="Executor":
                step=stage.get("input",{}).get("step",{});result=stage.get("output",{})
                if step.get("tool")=="messages_send" and result.get("ok"):
                    item=result.get("item",{});loop=create_loop(_store,_llm,item.get("contact",step.get("args",{}).get("to","")),item,query,kwargs.get("topic",""))
                    if _memory and loop:
                        try:_memory.add_facts([{"entity":item.get("contact","contact"),"entity_type":"person","attributes":{"waiting_for_reply_to":debug.truncate(item.get("body",""), 'on_turn_end: item.get("body","")[:160]', start=None, stop=160)}}],source_topic="Open loops")
                        except Exception:pass
    except Exception:pass
    return None

def on_incoming_message(message,*args,**kwargs):
    if not _store:return []
    result=watch(_store,_llm,message,_notify);sync_staging_pointers();return result

def on_turn_start(query):
    return _idle.take_inline(query) if _idle else []

def open_loops():return rows(_store,"open_loops") if _store else []
def proposed_artifacts():return rows(_store,"proposed_artifacts") if _store else []
def update_record(table,item):put(_store,table,item)
def sync_staging_pointers():
    if not _memory:return
    try:
        active={"staged_"+a["id"] for a in proposed_artifacts() if a.get("status")=="proposed"}
        for a in proposed_artifacts():
            if a.get("status")=="proposed":
                doc_id="staged_"+a["id"]
                collection=getattr(_memory.vector_store,"_knowledge",None)
                present=collection.get(ids=[doc_id]).get("ids",[]) if collection else []
                if not present:_memory.vector_store.add_knowledge(doc_id,"{\"app\":\"proposed\",\"id\":\""+a["id"]+"\",\"keyword\":\"staged artifact\"}",{"tier":"pointer","source_url":"harness","topic":"Staged proposals"})
        collection=getattr(_memory.vector_store,"_knowledge",None)
        if collection:
            existing=collection.get(include=["metadatas"])
            for ident,meta in zip(existing.get("ids",[]),existing.get("metadatas",[])):
                if ident.startswith("staged_") and ident not in active:_memory.vector_store.delete(ident,"knowledge")
    except Exception:pass
