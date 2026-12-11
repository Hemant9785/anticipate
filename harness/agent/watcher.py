"""Incoming reply classification, proposal staging, and mock-clock nudges."""
import uuid,json
from datetime import datetime
from harness.clock import phone_clock
from harness.agent.loops import rows,put
from harness.agent.prompts_p2 import REPLY_CLASSIFIER
from harness.debug import recorder as debug

def _date_time(value,format):
    """Validate model fields without guessing or repairing their meaning."""
    if not isinstance(value,str):return ""
    try:
        parsed=datetime.strptime(value,format)
        return value if parsed.strftime(format)==value else ""
    except ValueError:return ""


@debug.record_step("IncomingReply", skip=("store","llm","notify"))
def on_incoming_message(store,llm,message,notify=lambda x:None):
    debug.handoff("store:phone app", "message", "IncomingReply", message)
    if message.get("direction")!="incoming":return []
    made=[]
    for loop in rows(store,"open_loops"):
        if loop.get("status")!="open" or loop.get("contact","").lower()!=str(message.get("contact","")).lower():continue
        seen=loop.get("reply_message_ids",[])
        if message.get("id") and message["id"] in seen:continue
        try:
            out=llm.chat_json([{"role":"system","content":REPLY_CLASSIFIER},{"role":"user","content":json.dumps({"now":phone_clock.label(),"intent":loop.get("intent",""),"source_query":loop.get("source_query",""),"sent":loop.get("sent_message",""),"previous_reply":loop.get("last_reply",""),"previous_classification":loop.get("last_classification"),"reply":message.get("body","")},ensure_ascii=False)}])
            outcome=out.get("outcome","unrelated")
            if outcome not in {"yes","no","maybe","question","unrelated"}:outcome="unrelated";out={}
        except Exception:
            outcome="unrelated";out={}
        resolved=out.get("resolved") is True and outcome!="unrelated"
        loop["last_classification"]={"outcome":outcome,"resolved":resolved,"detail":out.get("detail",""),"message_id":message.get("id")}
        loop["last_reply"]=message.get("body","")
        if message.get("id"):loop["reply_message_ids"]=[*seen,message["id"]]
        notify({"id":uuid.uuid4().hex,"type":"reply_classification","text":loop.get("contact","Contact")+" reply classified as "+outcome+": "+str(out.get("detail", "")),"loop_id":loop["id"],"created_at":phone_clock.iso()})
        if resolved:loop["status"]="replied"
        put(store,"open_loops",loop)
        if outcome=="unrelated":continue
        if resolved and outcome in {"yes","no"}:
            extracted=out.get("extracted",{})
            if not isinstance(extracted,dict):extracted={}
            title=(loop.get("topic") or "Plan")+" with "+loop["contact"]
            payload={"title":title,"date":_date_time(extracted.get("date"),"%Y-%m-%d"),"start_time":_date_time(extracted.get("time"),"%H:%M"),"end_time":_date_time(extracted.get("end_time"),"%H:%M"),"location":"","notes":out.get("detail","")}
            kind="calendar_event" if outcome=="yes" else "note"
            if kind=="note":payload={"title":title,"body":f"{loop['contact']} replied {outcome}: {out.get('detail','')}. Follow up on plans."}
        else:kind="message_draft";payload={"to":loop["contact"],"body":"Thanks for letting me know. Could you clarify your answer?"}
        summary=f"{loop['contact']} said {outcome} to {loop.get('topic') or 'your plan'}. "+("Add it to your calendar?" if kind=="calendar_event" else "Review this suggestion?")
        artifact={"id":uuid.uuid4().hex,"loop_id":loop["id"],"kind":kind,"payload":payload,"summary":summary,"status":"proposed","created_at":phone_clock.iso(),"classification":loop["last_classification"]}
        loop["linked_artifact_hint"]=artifact["id"];put(store,"open_loops",loop)
        put(store,"proposed_artifacts",artifact);made.append(artifact);notify({"id":artifact["id"],"type":"proposed","text":summary,"artifact_id":artifact["id"],"created_at":phone_clock.iso()})
        debug.handoff("IncomingReply", "output", "store:proposals", artifact)
        debug.handoff("IncomingReply", "output", "screen", summary)
    return made

def check_timeouts(store,notify=lambda x:None):
    made=[]
    for loop in rows(store,"open_loops"):
        if loop.get("status")!="open" or loop.get("nudged"):continue
        from datetime import datetime
        try:elapsed=(phone_clock.now()-datetime.fromisoformat(loop["created_at"])).total_seconds()
        except Exception:continue
        if elapsed < int(loop.get("follow_up_after_hours",24))*3600:continue
        loop["nudged"]=True;put(store,"open_loops",loop)
        a={"id":uuid.uuid4().hex,"loop_id":loop["id"],"kind":"message_draft","payload":{"to":loop["contact"],"body":"Hi, just checking in when you have a chance."},"summary":f"{loop['contact']} hasn't replied in {loop.get('follow_up_after_hours',24)}h. Send a gentle nudge?","status":"proposed","created_at":phone_clock.iso(),"classification":{"outcome":"timeout"}}
        loop["linked_artifact_hint"]=a["id"];put(store,"open_loops",loop)
        put(store,"proposed_artifacts",a);made.append(a);notify({"id":a["id"],"type":"proposed","text":a["summary"],"artifact_id":a["id"],"created_at":phone_clock.iso()})
    return made

