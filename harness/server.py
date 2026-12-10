"""FastAPI entry point for the local phone assistant harness."""
import asyncio
import json
import logging
import uuid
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
from harness.agent.llm import llm_coordinator
from harness.agent.loops import rows,put
from harness.agent.watcher import check_timeouts
from harness.agent import maintenance
from harness.suggest.service import SuggestService

BASE=Path(__file__).resolve().parent
DATA=BASE/"data"; DATA.mkdir(exist_ok=True)
SETTINGS_PATH=DATA/"settings.json"
DEFAULT={"endpoint":"http://localhost:11434","model":"gemma4:e4b","embedding_model":"nomic-embed-text","temperature":0.3,"num_ctx":8192,"auto_approve_write_self":False,"idle_auto":False,"idle_after_seconds":20,"idle_max_items":2,"idle_max_llm_calls":12,"push_threshold":70,"queue_threshold":40,"evaluator_threshold":40,"suggest_enabled":True,"suggest_topic_returns":2,"suggest_top_k":4,"suggest_recent_messages":6,"suggest_cooldown_messages":10,"suggest_pattern_max_chars":1000,"suggest_user_msg_max_chars":240,"suggest_agent_prompt_max_chars":4000}

def load_settings():
    try:return {**DEFAULT,**json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))}
    except Exception:
        SETTINGS_PATH.write_text(json.dumps(DEFAULT,indent=2),encoding="utf-8")
        return DEFAULT.copy()

def save_settings(data):
    current=load_settings();current.update(data);SETTINGS_PATH.write_text(json.dumps(current,indent=2),encoding="utf-8");return current

store=PhoneStore(DATA/"phone.db")
with store._conn() as c:
    c.execute("CREATE TABLE IF NOT EXISTS sessions (id TEXT PRIMARY KEY, data TEXT NOT NULL)")
llm=OllamaLLM(load_settings)
pipeline=AgentPipeline(llm,store,load_settings)
app=FastAPI(title="ProAct Phone Harness")
app.mount("/ui",StaticFiles(directory=str(BASE/"ui"),html=True),name="ui")
pending={}; notifications=[]; fired_ids=set(); last_clock=phone_clock.iso()
idle=IdlePipeline(llm,store,pipeline,load_settings,lambda n:notifications.append(n))
from harness.agent import hooks
hooks.configure(store,llm,lambda n:notifications.append(n),idle,pipeline.memory)
last_activity=phone_clock.now()
suggest=None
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
    asyncio.create_task(service.warm())
    asyncio.create_task(idle_worker())

class ConfirmBody(BaseModel):
    decision:str
    args:dict|None=None

class IncomingBody(BaseModel):
    contact:str
    body:str

@app.get("/")
def root():return FileResponse(BASE/"ui"/"index.html")

@app.get("/api/settings")
def get_settings():return {**load_settings(),"status":ollama_status(),"embedding_warning":getattr(pipeline.memory,"embedding_warning","") if pipeline.memory else "Memory stores unavailable"}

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
def put_settings(data:dict):
    if "suggest_enabled" in data and type(data["suggest_enabled"]) is not bool:raise HTTPException(400,"suggest_enabled must be a boolean")
    for key in ("suggest_topic_returns","suggest_top_k","suggest_recent_messages","suggest_cooldown_messages","suggest_pattern_max_chars","suggest_user_msg_max_chars","suggest_agent_prompt_max_chars"):
        minimum=0 if key=="suggest_cooldown_messages" else 1
        if key in data and (type(data[key]) is not int or data[key]<minimum or (key=="suggest_top_k" and data[key]>10)):
            raise HTTPException(400,key+" must be an integer in range")
    if "temperature" in data and not 0<=float(data["temperature"])<=2:raise HTTPException(400,"temperature must be between 0 and 2")
    if "num_ctx" in data and int(data["num_ctx"])<512:raise HTTPException(400,"num_ctx must be at least 512")
    for key in ("push_threshold","queue_threshold","evaluator_threshold"):
        if key in data and not 0<=int(data[key])<=100:raise HTTPException(400,key+" must be 0-100")
    if "idle_after_seconds" in data and int(data["idle_after_seconds"])<1:raise HTTPException(400,"idle_after_seconds must be positive")
    for key in ("idle_max_items","idle_max_llm_calls"):
        if key in data and (type(data[key]) is not int or data[key]<1):raise HTTPException(400,key+" must be a positive integer")
    return {**save_settings(data),"status":ollama_status()}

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
def incoming(body:IncomingBody):
    track_activity()
    mark=len(notifications)
    result=store.create("messages",{"contact":body.contact,"body":body.body,"direction":"incoming","timestamp":phone_clock.iso()})
    if not result.get("ok"):raise HTTPException(400,result.get("error"))
    artifacts=hooks.on_incoming_message(message=result.get("item",{}))
    notification={"id":uuid.uuid4().hex,"text":"New message from "+body.contact,"app":"messages","fired_at":phone_clock.iso()}
    notifications.append(notification)
    watcher=[n for n in notifications[mark:] if n.get("type") in ("reply_classification","proposed")]
    return {**result,"notification":notification,"proposed":artifacts,"classifications":[x.get("classification") for x in artifacts],"watcher":watcher}

@app.get("/api/clock")
def clock_get():return {**phone_clock.get(),"notifications":notifications[-20:]}

def check_due():
    now=phone_clock.now()
    for app_name,field in (("reminders","due_datetime"),("alarms","time")):
        for item in store.list(app_name)["items"]:
            if item["id"] in fired_ids:continue
            try:
                due=datetime.fromisoformat(item[field]) if app_name=="reminders" else now.replace(hour=int(item[field][:2]),minute=int(item[field][3:]),second=0,microsecond=0)
                if due.tzinfo is None:due=due.astimezone()
                if due<=now:
                    fired_ids.add(item["id"]);notifications.append({"id":item["id"],"text":item.get("text",item.get("label","Alarm")),"app":app_name,"fired_at":phone_clock.iso()})
            except Exception:pass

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

async def _run_chat_pipeline(query,session_id,emit,request_confirmation,on_topic=None):
    # Pipeline stages use synchronous LLM clients. Keep them off the server loop
    # so suggestions, SSE and confirmation requests progress during generation.
    loop=asyncio.get_running_loop()
    async def publish(event):
        return await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(emit(event),loop))
    async def confirm(card):
        return await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(request_confirmation(card),loop))
    async def topic_hook(topic_result,query):
        if on_topic:
            return await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(on_topic(topic_result,query),loop))
    return await asyncio.to_thread(lambda:asyncio.run(pipeline.run(query,session_id,publish,confirm,on_topic=topic_hook)))

async def _settle_suggestion(task):
    if task is None:return
    if not task.done():task.cancel()
    try:await task
    except asyncio.CancelledError:pass
    except Exception:logger.exception("Suggestion task failed; chat is unaffected")

@app.post("/api/chat")
async def chat(data:dict):
    query=str(data.get("message","")).strip();session_id=str(data.get("session_id") or "default")
    if not query:raise HTTPException(400,"message required")
    track_activity()
    model_status=ollama_status()
    if not model_status.get("reachable"):raise HTTPException(503,"Ollama not reachable. Start Ollama or check the endpoint in Settings, then retry.")
    if not model_status.get("model_available"):raise HTTPException(503,model_status.get("warning","Selected Ollama model is unavailable."))
    queue=asyncio.Queue()
    async def emit(e):await queue.put(e)
    async def request_confirmation(card):
        confirm_id=uuid.uuid4().hex
        future=asyncio.get_running_loop().create_future();pending[confirm_id]=future
        await queue.put({"type":"confirmation","id":confirm_id,"card":card})
        try:return await asyncio.wait_for(future,timeout=300)
        except asyncio.TimeoutError:return {"decision":"reject"}
        finally:pending.pop(confirm_id,None)
    async def work():
        await llm_coordinator.chat_begin()
        suggestion_task=None;service=None;turn_id=uuid.uuid4().hex
        try:
            try:
                service=get_suggest_service()
            except Exception:logger.exception("Could not start suggestion sidecar")
            async def on_topic(topic_result,query):
                nonlocal suggestion_task
                if service is not None:
                    suggestion_task=asyncio.create_task(service.on_topic(topic_result,query,turn_id,emit,
                        getattr(pipeline.memory,"current_topic",None)))
            result=await _run_chat_pipeline(query,session_id,emit,request_confirmation,on_topic)
            await _settle_suggestion(suggestion_task)
            if service is not None:
                try:await service.on_turn_finished(turn_id,result.get("tools_used",[]),emit)
                except Exception:logger.exception("Suggestion completion failed; chat is unaffected")
            with store._conn() as c:
                row=c.execute("SELECT data FROM sessions WHERE id=?",(session_id,)).fetchone();items=json.loads(row[0]) if row else []
                items.extend([{"role":"user","content":query,"timestamp":phone_clock.iso()},{"role":"assistant","content":result["answer"],"timestamp":phone_clock.iso(),"trace":result["trace"]}])
                c.execute("INSERT OR REPLACE INTO sessions(id,data) VALUES(?,?)",(session_id,json.dumps(items[-200:],ensure_ascii=False)))
        except Exception as e:await queue.put({"type":"error","error":str(e)})
        finally:
            await _settle_suggestion(suggestion_task)
            try:
                if service is not None:service._shown.pop(turn_id,None)
            except Exception:logger.exception("Could not forget suggestion turn")
            llm_coordinator.chat_end()
            await queue.put({"type":"done"})
    async def stream():
        task=asyncio.create_task(work())
        while True:
            event=await queue.get()
            if event["type"]=="done":yield "data: {\"type\":\"done\"}\n\n";break
            yield "data: "+json.dumps(event,ensure_ascii=False)+"\n\n"
        await task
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

@app.post("/api/proposed/{artifact_id}/{action}")
def proposed_action(artifact_id:str,action:str,data:dict|None=None):
    a=next((x for x in hooks.proposed_artifacts() if x["id"]==artifact_id),None)
    if not a:raise HTTPException(404,"Artifact not found")
    if a.get("status")!="proposed":raise HTTPException(409,"Artifact is no longer proposed")
    if action=="edit":
        a["payload"]=(data or {}).get("payload",a["payload"]);a["status"]="proposed";hooks.update_record("proposed_artifacts",a);return {"ok":True,"item":a}
    if action=="dismiss":
        a["status"]="dismissed";hooks.update_record("proposed_artifacts",a);hooks.sync_staging_pointers();return {"ok":True,"item":a}
    if action!="accept":raise HTTPException(400,"Unknown action")
    if a["kind"]=="message_draft":return {"ok":False,"requires_confirmation":True,"message":"Message drafts need the normal outward confirmation.","payload":a["payload"]}
    kind=a["kind"];payload=a["payload"]
    if kind=="calendar_event":
        tool="calendar_create_event"
        if not payload.get("date"):raise HTTPException(400,"Add an event date before accepting")
    elif kind=="note":tool="notes_create"
    elif kind=="reminder":tool="reminder_create"
    else:raise HTTPException(400,"Unsupported proposed artifact")
    result=pipeline.tools[tool](**payload)
    if not result.get("ok"):raise HTTPException(400,result.get("error","Action failed"))
    a["status"]="accepted";a["result"]=result;hooks.update_record("proposed_artifacts",a)
    loop=next((x for x in hooks.open_loops() if x["id"]==a["loop_id"]),None)
    if loop:loop["status"]="closed";hooks.update_record("open_loops",loop)
    hooks.sync_staging_pointers()
    try:
        if pipeline.memory:pipeline.memory.add_facts([{"entity":loop.get("contact","Trip") if loop else "Trip","entity_type":"event","attributes":{"status":"confirmed","summary":a["summary"]}}],source_topic=loop.get("topic","Follow-up") if loop else "Follow-up")
    except Exception:pass
    return {"ok":True,"item":a,"result":result}

@app.post("/api/proposed/{artifact_id}/send-confirmed")
def send_proposed_draft(artifact_id:str,data:dict):
    a=next((x for x in hooks.proposed_artifacts() if x["id"]==artifact_id),None)
    if not a or a.get("status")!="proposed":raise HTTPException(404,"Draft not found")
    if a.get("kind")!="message_draft" or data.get("confirmed") is not True:raise HTTPException(400,"Explicit outward confirmation required")
    payload=data.get("payload",a["payload"])
    result=pipeline.tools["messages_send"](**payload)
    if not result.get("ok"):raise HTTPException(400,result.get("error","Send failed"))
    a["status"]="accepted";a["result"]=result;hooks.update_record("proposed_artifacts",a)
    loop=next((x for x in hooks.open_loops() if x["id"]==a["loop_id"]),None)
    if loop:loop["status"]="closed";hooks.update_record("open_loops",loop)
    hooks.sync_staging_pointers()
    return {"ok":True,"item":a,"result":result}

@app.delete("/api/apps/{name}")
def app_clear(name):
    track_activity()
    if name not in store.APPS:raise HTTPException(404,"Unknown app")
    return store.clear_all(name)

@app.post("/api/data/clear")
def data_clear(data:dict):
    scopes=data.get("scopes") or []
    if not isinstance(scopes,list):raise HTTPException(400,"scopes must be a list")
    if llm_coordinator.chat_active or pending:raise HTTPException(409,"A chat turn is running; wait for it to finish")
    if idle.running:idle.cancel_requested=True
    global fired_ids
    if "fresh" in scopes:phone_clock.reset()  # seed dates are relative to the clock, so reset it first
    try:result=maintenance.clear_data(scopes,store,pipeline.memory,idle)
    except ValueError as e:raise HTTPException(400,str(e))
    sc=set(result["scopes"])
    if sc&{"agent_state","phone_seed","phone_empty"}:get_suggest_service().clear()
    if sc&{"phone_seed","phone_empty","agent_state"}:
        fired_ids=set();hooks.sync_staging_pointers()
    if "agent_state" in sc or "phone_seed" in sc or "phone_empty" in sc:notifications.clear()
    track_activity()
    return result

@app.post("/api/reset")
def reset():
    global fired_ids,notifications
    store.reset();fired_ids=set();notifications=[]
    get_suggest_service().clear()
    with store._conn() as c:
        for table in ("idle_queue","prediction_report","idle_delivery","open_loops","proposed_artifacts"):c.execute(f"DELETE FROM {table}")
    idle.interactions=[];idle.deliveries=[];idle.last_trace=[];hooks.sync_staging_pointers();track_activity()
    return {"ok":True}

def run():
    import uvicorn
    uvicorn.run("harness.server:app",host="127.0.0.1",port=8800,reload=False)
