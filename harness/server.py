"""FastAPI entry point for the local phone assistant harness."""
import asyncio
import json
import logging
import uuid
from contextlib import contextmanager, asynccontextmanager
from datetime import datetime
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from harness.agent.llm import OllamaLLM
from harness.agent.pipeline import AgentPipeline
from harness.agent.registry import REGISTRY
from harness.apps.store import PhoneStore
from harness.clock import phone_clock
from harness.agent.idle import IdlePipeline
from harness.agent.llm import llm_coordinator, finish_thread
from harness.agent.loops import rows,put
from harness.agent.watcher import check_timeouts
from harness.agent import maintenance
from harness.agent.due import DueScheduler
from harness.suggest.service import SuggestService
from harness.settings import validate_settings
from harness.debug import recorder as debug
from harness.paths import DATA

BASE=Path(__file__).resolve().parent
DATA.mkdir(parents=True,exist_ok=True)
SETTINGS_PATH=DATA/"settings.json"
DEFAULT={"debug_trace":True,"endpoint":"http://localhost:11434","model":"gemma4:e4b","embedding_model":"nomic-embed-text","temperature":0.3,"num_ctx":8192,"auto_approve_write_self":False,"idle_auto":False,"idle_after_seconds":20,"idle_max_items":2,"idle_max_llm_calls":12,"push_threshold":70,"queue_threshold":40,"evaluator_threshold":40,"suggest_enabled":True,"suggest_topic_followups":2,"suggest_top_k":4,"suggest_reply_max_chars":4000,"suggest_recent_messages":6,"suggest_cooldown_messages":10,"suggest_pattern_max_chars":1000,"suggest_user_msg_max_chars":240,"suggest_agent_prompt_max_chars":4000}

def load_settings():
    try:
        saved=json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
        return validate_settings(saved,DEFAULT,repair=True)
    except Exception:
        return DEFAULT.copy()

def save_settings(data):
    current=validate_settings(data,DEFAULT,current=load_settings())
    SETTINGS_PATH.write_text(json.dumps(current,indent=2),encoding="utf-8");return current

store=PhoneStore(DATA/"phone.db")
with store._conn() as c:
    c.execute("CREATE TABLE IF NOT EXISTS sessions (id TEXT PRIMARY KEY, data TEXT NOT NULL)")
llm=OllamaLLM(load_settings)
pipeline=AgentPipeline(llm,store,load_settings)
app=FastAPI(title="ProAct Phone Harness")
app.mount("/ui",StaticFiles(directory=str(BASE/"ui"),html=True),name="ui")
pending={}; notifications=[]
due_scheduler=DueScheduler(store,lambda n:notifications.append(n))
worker_tasks=[]
idle=IdlePipeline(llm,store,pipeline,load_settings,lambda n:notifications.append(n))
from harness.agent import hooks
hooks.configure(store,llm,lambda n:notifications.append(n),idle,pipeline.memory)
last_activity=phone_clock.now()
suggest=None
suggestion_turns={}
logger=logging.getLogger(__name__)

def _suggest_context(topic):
    memory=pipeline.memory
    if memory is None:return {}
    conversation=memory.get_conversation(topic)
    messages=list(conversation.messages) if conversation else []
    if getattr(memory,"current_topic",None)==topic:
        messages.extend(getattr(memory,"current_messages",[]))
    return {"user_profile":memory.get_user_profile().to_prompt_text(),
            "recent":[m.content for m in messages if m.role=="user"]}

def get_suggest_service():
    global suggest
    if suggest is None:suggest=SuggestService(store,load_settings,llm=llm,get_context=_suggest_context)
    return suggest

def track_activity():
    global last_activity
    last_activity=phone_clock.now()
    idle.last_activity=last_activity
    if idle.running:idle.cancel_requested=True

async def idle_worker():
    while True:
        await asyncio.sleep(2)
        if llm_coordinator.maintenance_active:continue
        check_timeouts(store,lambda n:notifications.append(n))
        hooks.sync_staging_pointers()
        settings=load_settings()
        idle_s=max(0,(phone_clock.now()-last_activity).total_seconds())
        if settings.get("idle_auto",True) and idle_s>=int(settings.get("idle_after_seconds",20)) and not idle.running and not pending and not llm_coordinator.chat_active and (not idle.last_run_at or (phone_clock.now()-datetime.fromisoformat(idle.last_run_at)).total_seconds()>=60):
            try:await idle.run()
            except Exception:pass

@app.on_event("startup")
async def start_idle_worker():
    service=get_suggest_service()
    due_scheduler.rebase()
    worker_tasks.extend([asyncio.create_task(service.warm()),asyncio.create_task(idle_worker()),asyncio.create_task(due_worker())])

async def due_worker():
    while True:
        await asyncio.sleep(1)
        if not llm_coordinator.maintenance_active:
            try:check_due()
            except Exception:logger.exception("Due check failed")

@app.on_event("shutdown")
async def stop_workers():
    tasks=list(worker_tasks);worker_tasks.clear()
    for task in tasks:task.cancel()
    await asyncio.gather(*tasks,return_exceptions=True)

@asynccontextmanager
async def maintenance_barrier():
    if llm_coordinator.maintenance_active:raise HTTPException(409,"Data maintenance in progress")
    if llm_coordinator.chat_active or pending:raise HTTPException(409,"A chat turn is running; wait for it to finish")
    llm_coordinator.maintenance_active=True
    try:
        idle.cancel_requested=True
        await idle.wait_stopped()
        yield
    finally:
        llm_coordinator.maintenance_active=False

class ConfirmBody(BaseModel):
    decision:str
    args:dict|None=None

class IncomingBody(BaseModel):
    contact:str
    body:str

@app.get("/")
def root():return FileResponse(BASE/"ui"/"index.html")

@app.get("/debug")
def debug_page():return FileResponse(BASE/"ui"/"debug.html")

@app.get("/api/debug/runs")
def debug_runs():return {"runs":debug.safe(debug.recorder.runs)() or []}

@app.get("/api/debug/runs/{id}")
def debug_run(id:str):
    result=debug.safe(debug.recorder.full)(id)
    if result is None:raise HTTPException(404,"Debug run not found")
    return result

@app.delete("/api/debug/runs")
def debug_clear():return debug.safe(debug.recorder.clear)() or {"ok":False}

@app.get("/api/settings")
def get_settings():return {**load_settings(),"status":ollama_status(),"embedding_warning":getattr(pipeline.memory,"embedding_warning","") if pipeline.memory else getattr(pipeline,"memory_error","Memory stores unavailable")}

def ollama_status():
    s=load_settings()
    try:
        r=httpx.get(s["endpoint"].rstrip("/")+"/api/tags",timeout=2)
        if r.is_success:
            names=[m.get("name") for m in r.json().get("models",[])]
            if s["model"] not in names and (s["model"]+":latest") not in names:return {"reachable":True,"model_available":False,"warning":"Model missing. Run: ollama pull "+s["model"]}
            return {"reachable":True,"model_available":True}
    except Exception:pass
    return {"reachable":False,"model_available":False,"warning":"Ollama not reachable"}

@app.put("/api/settings")
async def put_settings(data:dict):
    before=load_settings()
    try: saved=validate_settings(data,DEFAULT,current=before)
    except ValueError as exc: raise HTTPException(400,str(exc)) from exc
    retry=hasattr(pipeline,"retry_memory") and (pipeline.memory is None or any(saved[k]!=before[k] for k in ("endpoint","embedding_model")))
    if retry:
        async with maintenance_barrier():
            save_settings(data)
            try:await finish_thread(pipeline.retry_memory)
            finally:hooks.configure(store,llm,lambda n:notifications.append(n),idle,pipeline.memory)
    else:save_settings(data)
    return get_settings()

@app.get("/api/ollama/models")
def models(endpoint:str):
    try:
        r=httpx.get(endpoint.rstrip("/")+"/api/tags",timeout=5);r.raise_for_status()
        return {"ok":True,"models":[m.get("name") for m in r.json().get("models",[])]}
    except Exception as e:return {"ok":False,"error":str(e),"models":[]}

@app.get("/api/apps/{name}")
def app_list(name):
    result=store.list(name)
    if not result["ok"]:raise HTTPException(404,result["error"])
    return result

@app.post("/api/apps/{name}")
def app_create(name,data:dict):
    track_activity()
    result=store.create(name,data)
    if not result["ok"]:raise HTTPException(400,result["error"])
    if name=="messages" and result.get("item",{}).get("direction")=="incoming":
        with debug.run("incoming contact message",str(data),load_settings().get("debug_trace",True)):
            debug.note("Incoming message",result)
            debug.handoff("Incoming message","item","store:phone app",result["item"])
            artifacts=hooks.on_incoming_message(message=result["item"])
        result["proposed"]=artifacts
        result["classifications"]=[x.get("classification") for x in artifacts]
    return result

@app.put("/api/apps/{name}/{item_id}")
def app_update(name,item_id,data:dict):
    track_activity()
    result=store.update(name,item_id,data)
    if not result["ok"]:raise HTTPException(404 if result.get("error")=="Item not found" else 400,result.get("error"))
    return result

@app.delete("/api/apps/{name}/{item_id}")
def app_delete(name,item_id):
    track_activity()
    result=store.delete(name,item_id)
    if not result["ok"]:raise HTTPException(404,result.get("error"))
    return result

@app.post("/api/phone/send-incoming-message")
@debug.record_run("incoming contact message",settings=load_settings)
def incoming(body:IncomingBody):
    track_activity()
    mark=len(notifications)
    result=store.create("messages",{"contact":body.contact,"body":body.body,"direction":"incoming","timestamp":phone_clock.iso()})
    if not result.get("ok"):raise HTTPException(400,result.get("error"))
    debug.note("Incoming message",result)
    debug.handoff("Incoming message","item","store:phone app",result.get("item",{}))
    artifacts=hooks.on_incoming_message(message=result.get("item",{}))
    notification={"id":uuid.uuid4().hex,"text":"New message from "+body.contact,"app":"messages","fired_at":phone_clock.iso()}
    notifications.append(notification)
    watcher=[n for n in notifications[mark:] if n.get("type") in ("reply_classification","proposed")]
    return {**result,"notification":notification,"proposed":artifacts,"classifications":[x.get("classification") for x in artifacts],"watcher":watcher}

@app.get("/api/clock")
def clock_get():return {**phone_clock.get(),"notifications":notifications[-20:]}

def check_due():
    return due_scheduler.check()

@app.post("/api/clock/advance")
def clock_advance(data:dict):
    allowed={k:int(data[k]) for k in ("hours","days","minutes") if k in data}
    phone_clock.advance(**allowed);check_due();check_timeouts(store,lambda n:notifications.append(n));return {**phone_clock.get(),"notifications":notifications[-20:]}

@app.put("/api/clock")
def clock_set(data:dict):
    if data.get("real"):phone_clock.reset()
    elif data.get("phone_time"):phone_clock.set(data["phone_time"])
    else:raise HTTPException(400,"phone_time or real=true required")
    check_due();check_timeouts(store,lambda n:notifications.append(n));return {**phone_clock.get(),"notifications":notifications[-20:]}

@app.get("/api/memory/{section}")
def memory_view(section,query:str=""):
    memory=pipeline.memory
    if not memory:return {"ok":False,"warning":"Memory stores unavailable (install repository requirements).","items":[]}
    try:
        if section=="profile":return {"ok":True,"profile":memory.get_user_profile().to_dict()}
        if section=="facts":return {"ok":True,"items":[x.to_dict() for x in memory.get_all_facts()]}
        if section in {"volatile","pointers","procedures"}:
            hits=memory.vector_store._knowledge.get(include=["documents","metadatas"])
            items=[]
            for doc,meta in zip(hits.get("documents",[]),hits.get("metadatas",[])):
                if meta.get("tier")==section or (section=="volatile" and meta.get("tier")=="volatile"):
                    entry={"content":doc,"metadata":meta}
                    if meta.get("expires_at"):
                        try:entry["time_to_expiry_seconds"]=max(0,int((datetime.fromisoformat(meta["expires_at"])-phone_clock.now()).total_seconds()))
                        except Exception:pass
                    items.append(entry)
            return {"ok":True,"items":items}
        if section=="search":return {"ok":True,"items":[{"content":x.content,"summary":x.summary} for x in memory.search_knowledge(query,8)]}
        raise HTTPException(404,"Unknown memory section")
    except HTTPException:raise
    except Exception as e:return {"ok":False,"error":str(e),"items":[]}

@app.get("/api/history/{session_id}")
def history(session_id):
    with store._conn() as c:row=c.execute("SELECT data FROM sessions WHERE id=?",(session_id,)).fetchone()
    return {"ok":True,"messages":json.loads(row[0]) if row else []}

@app.post("/api/suggestions/{id}/accept")
def suggestion_accept(id:str,data:dict=None):
    try:return get_suggest_service().accept(id,(data or {}).get("suggestion"))
    except ValueError as e:raise HTTPException(400,str(e))

@app.post("/api/suggestions/{id}/feedback")
def suggestion_feedback(id:str,data:dict):
    try:get_suggest_service().feedback(id,data.get("value"),data.get("suggestion"))
    except ValueError as e:raise HTTPException(400,str(e))
    return {"ok":True}

@app.get("/api/suggestions/muted")
def suggestions_muted():return {"ok":True,"items":get_suggest_service().muted()}

@app.delete("/api/suggestions/muted/{key:path}")
def suggestion_unmute(key:str):
    get_suggest_service().unmute(key)
    return {"ok":True}

@app.get("/api/suggestions/log")
def suggestions_log():return {"ok":True,**get_suggest_service().log()}

async def _run_chat_pipeline(query,session_id,emit,request_confirmation):
    # Pipeline stages use synchronous LLM clients. Keep them off the server loop
    # so SSE and confirmation requests progress during generation.
    loop=asyncio.get_running_loop()
    async def publish(event):
        return await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(emit(event),loop))
    async def confirm(card):
        return await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(request_confirmation(card),loop))
    return await finish_thread(lambda:asyncio.run(pipeline.run(query,session_id,publish,confirm)))

@app.post("/api/chat")
async def chat(data:dict):
    if llm_coordinator.maintenance_active:raise HTTPException(409,"Data maintenance in progress")
    query=str(data.get("message","")).strip();session_id=str(data.get("session_id") or "default")
    if not query:raise HTTPException(400,"message required")
    turn_id=uuid.uuid4().hex
    suggestion_turns[session_id]=turn_id
    def is_current():return suggestion_turns.get(session_id)==turn_id
    track_activity()
    model_status=ollama_status()
    if not model_status.get("reachable"):raise HTTPException(503,"Ollama not reachable. Start Ollama or check the endpoint in Settings, then retry.")
    if not model_status.get("model_available"):raise HTTPException(503,model_status.get("warning","Selected Ollama model is unavailable."))
    queue=asyncio.Queue()
    async def emit(e):
        if e.get("type")!="suggestion" or is_current():await queue.put(e)
    async def request_confirmation(card):
        confirm_id=uuid.uuid4().hex
        future=asyncio.get_running_loop().create_future();pending[confirm_id]=future
        await queue.put({"type":"confirmation","id":confirm_id,"card":card})
        try:return await asyncio.wait_for(future,timeout=300)
        except asyncio.TimeoutError:return {"decision":"reject"}
        finally:pending.pop(confirm_id,None)
    @debug.record_run("chat",settings=load_settings)
    async def work(query=query):
        service=None;chat_released=False;chat_acquired=False
        try:
            with debug.step("Chat model ownership wait",kind="wait") as sid:
                await llm_coordinator.chat_begin();chat_acquired=True
                debug.output(sid,{"acquired":True})
            result=await _run_chat_pipeline(query,session_id,emit,request_confirmation)
            with store._conn() as c:
                row=c.execute("SELECT data FROM sessions WHERE id=?",(session_id,)).fetchone();items=json.loads(row[0]) if row else []
                items.extend([{"role":"user","content":query,"timestamp":phone_clock.iso()},{"role":"assistant","content":result["answer"],"timestamp":phone_clock.iso(),"trace":result["trace"],"debug_run_id":debug.current_run.get()}])
                c.execute("INSERT OR REPLACE INTO sessions(id,data) VALUES(?,?)",(session_id,json.dumps(items[-200:],ensure_ascii=False)))
            debug.handoff("Assistant","output","store:session",result["answer"])
            # Save the reply and release chat ownership before any suggestion work.
            llm_coordinator.chat_end();chat_released=True
            try:
                service=get_suggest_service()
                await service.after_reply(result.get("topic_result") or {},query,turn_id,emit,
                    result.get("previous_topic"),result.get("answer", ""),result.get("tools_used", []),is_current)
            except Exception:logger.exception("Suggestion failed; saved reply is unaffected")
        except Exception as e:
            debug.outcome("error")
            debug.note("Chat failed", {"error":str(e)})
            await queue.put({"type":"error","error":str(e)})
        finally:
            if chat_acquired and not chat_released:llm_coordinator.chat_end()
            await queue.put({"type":"done"})
    async def stream():
        task=asyncio.create_task(work())
        try:
            while True:
                event=await queue.get()
                if event["type"]=="done":yield "data: {\"type\":\"done\"}\n\n";break
                if event["type"]=="suggestion" and not is_current():continue
                yield "data: "+json.dumps(event,ensure_ascii=False)+"\n\n"
            await task
        finally:
            if is_current():suggestion_turns.pop(session_id,None)
    return StreamingResponse(stream(),media_type="text/event-stream",headers={"Cache-Control":"no-cache","X-Accel-Buffering":"no"})

@app.post("/api/confirm/{confirm_id}")
async def confirm(confirm_id,body:ConfirmBody):
    future=pending.get(confirm_id)
    if not future:raise HTTPException(404,"Confirmation expired")
    if future.done():raise HTTPException(409,"Already answered")
    if body.decision not in {"approve","reject","edit"}:raise HTTPException(400,"Invalid decision")
    future.set_result({"decision":"approve" if body.decision=="edit" else body.decision,"args":body.args})
    return {"ok":True}

@app.get("/api/idle/state")
def idle_state():
    return {**idle.state(),"idle_seconds":max(0,(phone_clock.now()-last_activity).total_seconds()),"chat_active":llm_coordinator.chat_active,"confirmation_pending":bool(pending)}

@app.post("/api/idle/run")
async def idle_run():
    if llm_coordinator.maintenance_active:raise HTTPException(409,"Data maintenance in progress")
    if pending:raise HTTPException(409,"A confirmation is pending")
    if llm_coordinator.chat_active:raise HTTPException(409,"Chat turn active")
    return await idle.run()

@app.post("/api/idle/cancel")
def idle_cancel():
    idle.cancel_requested=True
    return {"ok":True}

@app.post("/api/idle/deliveries/{delivery_id}/dismiss")
def dismiss_idle_delivery(delivery_id:str):
    with store._conn() as c:row=c.execute("SELECT data FROM idle_delivery WHERE id=?",(delivery_id,)).fetchone()
    if not row:raise HTTPException(404,"Delivery not found")
    item=json.loads(row[0]);item["decision"]="dismissed"
    with store._conn() as c:c.execute("UPDATE idle_delivery SET data=? WHERE id=?",(json.dumps(item),delivery_id))
    return {"ok":True}

@app.get("/api/notifications")
def get_notifications(since_id:str=""):
    if not since_id:return {"items":notifications[-50:]}
    found=next((i for i,x in enumerate(notifications) if x.get("id")==since_id),-1)
    return {"items":notifications[found+1:] if found>=0 else notifications[-50:]}

@app.get("/api/open-loops")
def get_open_loops():return {"items":hooks.open_loops()}

@app.post("/api/open-loops/{loop_id}/close")
def close_open_loop(loop_id:str):
    item=next((x for x in hooks.open_loops() if x["id"]==loop_id),None)
    if not item:raise HTTPException(404,"Loop not found")
    item["status"]="closed";hooks.update_record("open_loops",item);return {"ok":True,"item":item}

@app.delete("/api/open-loops/{loop_id}")
def delete_open_loop(loop_id:str):
    with store._conn() as c:c.execute("DELETE FROM open_loops WHERE id=?",(loop_id,))
    return {"ok":True}

@app.get("/api/proposed")
def get_proposed():return {"items":hooks.proposed_artifacts()}

@contextmanager
def _claim_proposal(artifact_id):
    """Reserve across threads/processes; do not hold a DB write lock during tools."""
    with store._conn() as c:
        c.execute("BEGIN IMMEDIATE")
        row=c.execute("SELECT data FROM proposed_artifacts WHERE id=?",(artifact_id,)).fetchone()
        if not row:raise HTTPException(404,"Artifact not found")
        original=row[0];a=json.loads(original)
        if a.get("status")!="proposed":raise HTTPException(409,"Artifact is no longer proposed or is being processed")
        claim=json.dumps({**a,"status":"executing","claim_id":uuid.uuid4().hex},ensure_ascii=False)
        c.execute("UPDATE proposed_artifacts SET data=? WHERE id=?",(claim,artifact_id))
    saved=original
    try:
        yield a
        saved=json.dumps(a,ensure_ascii=False)
    finally:
        # Exceptions (including failed tools) restore the original retryable proposal.
        with store._conn() as c:
            c.execute("UPDATE proposed_artifacts SET data=? WHERE id=? AND data=?",(saved,artifact_id,claim))


def _finish_proposal(a,close_loop=True):
    loop=next((x for x in hooks.open_loops() if x["id"]==a["loop_id"]),None)
    if loop and close_loop:loop["status"]="closed";hooks.update_record("open_loops",loop)
    hooks.sync_staging_pointers()
    return loop


@app.post("/api/proposed/{artifact_id}/send-confirmed")
@debug.record_run("proposal send-confirmed",settings=load_settings)
@debug.record_step("ProposalSend")
def send_proposed_draft(artifact_id:str,data:dict):
    with _claim_proposal(artifact_id) as a:
        if a.get("kind")!="message_draft" or data.get("confirmed") is not True:raise HTTPException(400,"Explicit outward confirmation required")
        payload=data.get("payload",a["payload"])
        with debug.step("Tool: messages_send",payload,kind="tool") as sid:
            debug.handoff("store:proposals","payload",sid,payload)
            result=pipeline.tools["messages_send"](**payload)
            debug.output(sid,result)
            debug.handoff(sid,"output","store:phone app",result)
        if not result.get("ok"):raise HTTPException(400,result.get("error","Send failed"))
        a["status"]="accepted";a["result"]=result
    # A clarification or nudge is still awaiting the original answer.
    _finish_proposal(a,close_loop=False)
    return {"ok":True,"item":a,"result":result}


@app.post("/api/proposed/{artifact_id}/{action}")
@debug.record_run("proposal accept",settings=load_settings)
@debug.record_step("ProposalAction")
def proposed_action(artifact_id:str,action:str,data:dict|None=None):
    with _claim_proposal(artifact_id) as a:
        if action=="edit":
            payload=(data or {}).get("payload",a["payload"])
            if not isinstance(payload,dict):raise HTTPException(400,"payload must be an object")
            a["payload"]=payload
        elif action=="dismiss":a["status"]="dismissed"
        elif action=="accept":
            if a["kind"]=="message_draft":return {"ok":False,"requires_confirmation":True,"message":"Message drafts need the normal outward confirmation.","payload":a["payload"]}
            kind=a["kind"];payload=a["payload"]
            if kind=="calendar_event":
                tool="calendar_create_event"
                if not payload.get("date") or not payload.get("start_time"):raise HTTPException(400,"Add an event date and start time before accepting")
            elif kind=="note":tool="notes_create"
            elif kind=="reminder":tool="reminder_create"
            else:raise HTTPException(400,"Unsupported proposed artifact")
            with debug.step("Tool: "+tool,payload,kind="tool") as sid:
                debug.handoff("store:proposals","payload",sid,payload)
                result=pipeline.tools[tool](**payload)
                debug.output(sid,result)
                debug.handoff(sid,"output","store:phone app",result)
            if not result.get("ok"):raise HTTPException(400,result.get("error","Action failed"))
            a["status"]="accepted";a["result"]=result
        else:raise HTTPException(400,"Unknown action")
    if action!="accept":
        hooks.sync_staging_pointers()
        return {"ok":True,"item":a}
    loop=_finish_proposal(a)
    try:
        if pipeline.memory:pipeline.memory.add_facts([{"entity":loop.get("contact","Trip") if loop else "Trip","entity_type":"event","attributes":{"status":"confirmed","summary":a["summary"]}}],source_topic=loop.get("topic","Follow-up") if loop else "Follow-up")
    except Exception:pass
    return {"ok":True,"item":a,"result":result}

@app.delete("/api/apps/{name}")
def app_clear(name):
    track_activity()
    if name not in store.APPS:raise HTTPException(404,"Unknown app")
    result=store.clear_all(name)
    debug.safe(debug.recorder.clear)()
    return result

@app.post("/api/data/clear")
async def data_clear(data:dict):
    scopes=data.get("scopes") or []
    if not isinstance(scopes,list):raise HTTPException(400,"scopes must be a list")
    if not scopes or any(not isinstance(s,str) or s not in maintenance.SCOPES for s in scopes):raise HTTPException(400,"Valid scopes required")
    async with maintenance_barrier():
        if "fresh" in scopes:phone_clock.reset()
        result=maintenance.clear_data(scopes,store,pipeline.memory,idle)
        sc=set(result["scopes"])
        if sc&{"agent_state","phone_seed","phone_empty"}:get_suggest_service().clear()
        if sc&{"phone_seed","phone_empty","agent_state"}:
            due_scheduler.rebase();hooks.sync_staging_pointers();notifications.clear()
        track_activity()
        return result

@app.post("/api/reset")
async def reset():
    await data_clear({"scopes":["phone_seed"]})
    return {"ok":True}

def run():
    import uvicorn
    uvicorn.run("harness.server:app",host="127.0.0.1",port=8800,reload=False)
