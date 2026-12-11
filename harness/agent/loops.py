"""SQLite persistence helpers for reply loops and staged artifacts."""
import json,uuid
from harness.clock import phone_clock
from harness.debug import recorder as debug

def rows(store,table):
    with store._conn() as c:return [json.loads(r[0]) for r in c.execute(f"SELECT data FROM {table} ORDER BY rowid DESC").fetchall()]
def put(store,table,item):
    with store._conn() as c:c.execute(f"INSERT OR REPLACE INTO {table}(id,data) VALUES(?,?)",(item["id"],json.dumps(item,ensure_ascii=False)))
    debug.handoff(debug.current_step.get(), "output", "store:"+table, item)
@debug.record_step("ReplyLoop", store="open_loops", skip=("store","llm"))
def create_loop(store,llm,contact,sent,query,topic=""):
    from harness.agent.prompts_p2 import LOOP_INTENT
    try:
        out=llm.chat_json([{"role":"system","content":LOOP_INTENT},{"role":"user","content":json.dumps({"now":phone_clock.label(),"contact":contact,"message":sent.get("body","")},ensure_ascii=False)}])
        if not isinstance(out,dict) or out.get("requires_reply") is not True:return None
        intent=out.get("intent","")
        if not isinstance(intent,str) or not intent.strip():return None
    except Exception:return None
    item={"id":uuid.uuid4().hex,"kind":"awaiting_reply","contact":contact,"sent_message_id":sent.get("id"),"sent_message":sent.get("body",""),"intent":intent,"source_query":query,"topic":topic,"created_at":phone_clock.iso(),"follow_up_after_hours":24,"status":"open","nudged":False,"linked_artifact_hint":None}
    put(store,"open_loops",item);return item
