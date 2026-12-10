"""Incoming reply classification, proposal staging, and mock-clock nudges."""
import uuid,re,json
from harness.clock import phone_clock
from harness.agent.loops import rows,put
from harness.agent.prompts_p2 import REPLY_CLASSIFIER

def on_incoming_message(store,llm,message,notify=lambda x:None):
    if message.get("direction")!="incoming":return []
    made=[]
    for loop in rows(store,"open_loops"):
        if loop.get("status")!="open" or loop.get("contact","").lower()!=str(message.get("contact","")).lower():continue
        try:
            out=llm.chat_json([{"role":"system","content":REPLY_CLASSIFIER},{"role":"user","content":json.dumps({"now":phone_clock.label(),"intent":loop.get("intent",""),"sent":loop.get("sent_message",""),"reply":message.get("body","")},ensure_ascii=False)}])
            outcome=out.get("outcome","unrelated").lower()
        except Exception:
            text=message.get("body","").lower();outcome="yes" if re.search(r"\b(yes|sure|i'm in|im in|okay|ok)\b",text) else "no" if re.search(r"\b(no|can't|cannot)\b",text) else "unrelated";out={"detail":message.get("body",""),"extracted":{}}
        if outcome not in {"yes","no","maybe","question","unrelated"}:outcome="unrelated"
        loop["last_classification"]={"outcome":outcome,"detail":out.get("detail",""),"message_id":message.get("id")}
        notify({"id":uuid.uuid4().hex,"type":"reply_classification","text":loop.get("contact","Contact")+" reply classified as "+outcome+": "+str(out.get("detail", "")),"loop_id":loop["id"],"created_at":phone_clock.iso()})
        if outcome!="unrelated":loop["status"]="replied"
        put(store,"open_loops",loop)
        if outcome=="unrelated":continue
        if outcome in {"yes","no"}:
            dates=re.findall(r"\d{4}-\d{2}-\d{2}",loop.get("source_query",""));extracted=out.get("extracted",{}) or {}
            if not dates:
                month_match=re.search(r"\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+(\d{1,2})",loop.get("source_query",""),re.I)
                if month_match:
                    try:
                        from datetime import datetime
                        dates=[datetime.strptime(f"{month_match.group(1)} {month_match.group(2)} {phone_clock.now().year}","%b %d %Y").date().isoformat()]
                    except Exception:pass
            if not dates and extracted.get("date"):dates=[str(extracted["date"])]
            title=(loop.get("topic") or "Trip")+" with "+loop["contact"]
            payload={"title":title,"date":dates[0] if dates else "","start_time":extracted.get("time") or "09:00","end_time":"18:00","location":"","notes":out.get("detail","")}
            kind="calendar_event" if outcome=="yes" else "note"
            if payload["date"]:  # a date that already passed on the phone clock means "next occurrence"
                try:
                    from datetime import datetime
                    d=datetime.strptime(payload["date"],"%Y-%m-%d").date()
                    while d<phone_clock.now().date():d=d.replace(year=d.year+1)
                    payload["date"]=d.isoformat()
                except Exception:pass
            if kind=="note":payload={"title":title,"body":f"{loop['contact']} replied {outcome}: {out.get('detail','')}. Follow up on plans."}
        else:kind="message_draft";payload={"to":loop["contact"],"body":"Thanks for letting me know. What dates work for you?"}
        summary=f"{loop['contact']} said {outcome} to {loop.get('topic') or 'your plan'}. "+("Add it to your calendar?" if kind=="calendar_event" else "Review this suggestion?")
        artifact={"id":uuid.uuid4().hex,"loop_id":loop["id"],"kind":kind,"payload":payload,"summary":summary,"status":"proposed","created_at":phone_clock.iso(),"classification":loop["last_classification"]}
        loop["linked_artifact_hint"]=artifact["id"];put(store,"open_loops",loop)
        put(store,"proposed_artifacts",artifact);made.append(artifact);notify({"id":artifact["id"],"type":"proposed","text":summary,"artifact_id":artifact["id"],"created_at":phone_clock.iso()})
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

