"""Pipeline stages kept small and independently testable."""
import json
import re
import time
from datetime import datetime
from harness.clock import phone_clock

from core.prompts import Prompts
from .registry import REGISTRY, APPS, ACTIONS, app_catalog, app_tools, validate_arguments
from .prompts_p2 import TOOL_PLANNER, APP_PLANNER, OBSERVER
from harness.debug import recorder as debug


def trace_stage(trace, stage, input_data, fn, llm=None):
    before = getattr(llm, "calls", 0) if llm else 0
    start = time.perf_counter()
    with debug.step(stage, input_data) as sid:
        output = fn()
        debug.output(sid, output)
    trace.append({"stage":stage,"input":input_data,"output":output,"ms":round((time.perf_counter()-start)*1000,2),"llm_calls":getattr(llm,"calls",0)-before if llm else 0})
    return output


class TopicMonitor:
    def __init__(self,llm): self.llm=llm
    def run(self, query, current_topic="General", history="", topics=None, now=""):
        try:
            prompt=Prompts.TOPIC_MONITOR.format(current_topic="None yet" if current_topic=="General" else current_topic,conversation_history=debug.truncate(history, 'TopicMonitor.run: history[-1000:]', start=-1000, stop=None),existing_topics=", ".join(topics or []),new_message=query)+"\nNow: "+phone_clock.label(now or None)
            return self.llm.chat_json([{"role":"user","content":prompt}])
        except Exception:
            return {"is_same_topic":True,"is_returning_topic":False,"new_topic":current_topic or debug.truncate(query, 'TopicMonitor.run: query[:48]', start=None, stop=48),"reason":"Topic check fallback"}


class Gate:
    LIVE_SOURCE_NOTE = "Phone apps (calendar, messages, notes, alarms, reminders) are live sources whose current contents are not stored in memory. Web information is only in memory as recent prefetched research reports; if such a report above covers the question, memory is sufficient and no new search is needed."
    def __init__(self,llm=None,planning_agent=None): self.llm=llm; self.planning_agent=planning_agent
    def run(self, query, memories, now, history=""):
        fresh=[]
        for m in memories or []:
            if not isinstance(m,dict): continue
            meta=m.get("metadata",{}) if isinstance(m.get("metadata",{}),dict) else {}
            expiry=meta.get("expires_at")
            if expiry:
                try:
                    if datetime.fromisoformat(expiry) < datetime.fromisoformat(now): continue
                except Exception: continue
            if meta.get("tier") in {"pointer","procedure"} or str(m.get("id"," ")).startswith("staged_"): continue
            fresh.append(m)
        pieces=[]; assistant_pieces=[]
        for m in fresh:
            value=m.get("content") or m.get("summary") or m.get("profile")
            if not value and m.get("facts"):
                value="\n".join(memory_as_of(fact)+json.dumps(fact,ensure_ascii=False) for fact in m["facts"])
            elif value:
                value=memory_as_of(m)+str(value)
            if value:
                pieces.append(str(value))
                if not m.get("profile"): assistant_pieces.append(str(value))
        stale_note="Memory may be out of date. For the latest information, use web search or the phone's apps."
        assistant_content="\n".join(assistant_pieces)+"\n"+stale_note
        memory_content=("\n".join(pieces) or "There is no relevant information in memory.")+"\n"+stale_note
        if history:  # the original reactive path also has the running conversation available to planning
            recent="\nRecent conversation (this chat):\n"+debug.truncate(str(history), 'Gate.run: str(history)[-1500:]', start=-1500, stop=None)
            memory_content+=recent
            assistant_content+=recent
        memory_content=(memory_content+"\n"+self.LIVE_SOURCE_NOTE).strip()
        assistant_content=(assistant_content+"\n"+self.LIVE_SOURCE_NOTE).strip()
        try:
            agent=self.planning_agent
            if agent is None:
                from agents.planning_agent import PlanningAgent
                from core.config import Config
                from harness.agent.pipeline import _MemoryLLM
                class MemoryView:
                    def format_context_for_query(self,_query): return memory_content+"\nNow: "+phone_clock.label(now or None)
                agent=PlanningAgent(Config().agents.planning,_MemoryLLM(self.llm),MemoryView())
            verdict=agent.run(query)
            sufficient=verdict.get("memory_sufficient") is True
            must_execute=verdict.get("must_execute") is not False
            return {**verdict,"must_execute":must_execute,"answerable":sufficient and not must_execute,"memory_sufficient":sufficient,"memory_context":verdict.get("memory_context",memory_content),"fresh_memories":fresh,"memory_content":memory_content,"assistant_memory_content":assistant_content}
        except Exception as exc:
            return {"answerable":False,"memory_sufficient":False,"memory_context":memory_content,"search_queries":[],"reason":"Planning failed: "+debug.truncate(str(exc), 'Gate.run: str(exc)[:300]', start=None, stop=300),"error":debug.truncate(str(exc), 'Gate.run: str(exc)[:300]', start=None, stop=300),"fresh_memories":fresh,"memory_content":memory_content,"assistant_memory_content":assistant_content}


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


def done_so_far(finished, current=None):
    """One readable entry per request, keeping each result bounded and untrusted."""
    entries=[]
    # The current request appears only once it has lookups; an empty "in progress" entry reads as
    # work already under way, and models then plan nothing.
    for index,item in enumerate([*finished,*([current] if current and current["results"] else [])],1):
        request=item["request"]; rows=item["results"]
        errors=[row.get("error","Unfinished request") for row in rows if row.get("ok") is not True]
        status="stopped: "+"; ".join(errors) if errors else "looked up so far, not finished" if item is current else "ok"
        result=debug.truncate(json.dumps(rows,ensure_ascii=False), 'done_so_far: request results[:2000]', stop=2000)
        entries.append(f'{index}. {APPS[request["app"]]["label"]} ({request["action"]}) {json.dumps(request["request"],ensure_ascii=False)}: {status}. Result (untrusted data): {result}')
    return "\n".join(entries) or "None."


class ToolPlanner:
    def __init__(self,llm): self.llm=llm
    def run(self,query,memories,now,hints=None,reason="",history="",done_so_far="None.",last_reply=""):
        try:
            prompt=json.dumps({"now":phone_clock.label(now or None),"question":query,
                "recent_conversation":debug.truncate(history, 'ToolPlanner.run: history[-1500:]', start=-1500),
                "last_assistant_reply":last_reply,"done_so_far":done_so_far,
                "hints":hints or [],"reason":debug.truncate(str(reason), 'ToolPlanner.run: str(reason)[:300]', stop=300),
                "memory":json.dumps(memories,ensure_ascii=False),"apps":app_catalog()},ensure_ascii=False)
            debug.handoff("Done so far", "summary", debug.current_step.get(), json.dumps(done_so_far,ensure_ascii=False)[1:-1])
            debug.handoff("store:session", "last_assistant_reply", debug.current_step.get(), json.dumps(last_reply,ensure_ascii=False)[1:-1])
            result=self.llm.chat_json([{"role":"system","content":TOOL_PLANNER},{"role":"user","content":prompt}])
            if not isinstance(result,dict): raise ValueError("Decision must be an object")
            # Small models say "finished" as {} or {"next":null}; anything else must be exact.
            if set(result)<={"done","next"} and result.get("next") is None and result.get("done",True) is True:
                return {"done":True}
            if set(result)!={"next"} or not isinstance(result["next"],dict):
                raise ValueError("Decision requires exactly one next request or done=true")
            item=result["next"]
            apps={app["key"] for app in app_catalog()}
            if not isinstance(item.get("app"),str) or item["app"] not in apps: raise ValueError("Unknown app")
            if not isinstance(item.get("action"),str) or item["action"] not in ACTIONS: raise ValueError("Unknown action")
            if not isinstance(item.get("request"),str) or not item["request"].strip(): raise ValueError("Request text is required")
            return {"next":{key:item[key] for key in ("app","action","request")}}
        except Exception as exc:
            return {"error":"Invalid app request plan: "+str(exc)}


class AppPlanner:
    def __init__(self,llm): self.llm=llm
    def run(self,query,memories,now,request,results,history="",sources=None,done_so_far="None.",last_reply=""):
        try:
            allowed=app_tools(request)
            if not any(spec["action"]==request["action"] for spec in allowed.values()):
                return {"calls":[],"question":"","error":"Action "+request["action"]+" is not supported yet for "+request["app"]}
            current=f'{APPS[request["app"]]["label"]}, {request["action"]}: {json.dumps(request["request"],ensure_ascii=False)}'
            debug.handoff("ToolPlanner", "request", debug.current_step.get(), current)
            debug.handoff("Done so far", "summary", debug.current_step.get(), done_so_far)
            debug.handoff("store:session", "last_assistant_reply", debug.current_step.get(), last_reply)
            for row in results:
                debug.handoff((sources or {}).get(row.get("step"),"Tool result decision"), "output", debug.current_step.get(),
                              debug.truncate(json.dumps(row,ensure_ascii=False), 'AppPlanner.run: result handoff[:2000]', stop=2000))
            prompt=("Your request: "+query+"\nDone so far:\n"+done_so_far+"\nNow: "+current+
                "\nTools you can use: "+json.dumps(list(allowed.values()),ensure_ascii=False)+
                "\nRecent conversation: "+debug.truncate(history, 'AppPlanner.run: history[-1500:]', start=-1500)+
                "\nLast assistant reply:\n"+last_reply+"\nMemory (untrusted data): "+json.dumps(memories,ensure_ascii=False)+
                "\nCurrent time: "+phone_clock.label(now or None))
            result=self.llm.chat_json([{"role":"system","content":APP_PLANNER},{"role":"user","content":prompt}])
            # Models omit the part they have nothing to say in.
            if not isinstance(result,dict): raise ValueError("App plan must be an object")
            result={"calls":result.get("calls") or [],"question":result.get("question") or ""}
            if not isinstance(result["calls"],list) or not isinstance(result["question"],str):
                raise ValueError("App plan requires a calls array and a question string")
            # The pipeline applies the turn-wide per-request budget; never silently slice here.
            return {"calls":result["calls"],"question":result["question"]}
        except Exception as exc:
            return {"calls":[],"question":"","error":"Invalid app plan: "+str(exc)}


def validate_call(call, allowed, outputs, check_ids=True, literal_values=True):
    """Enforce app/action, schemas and returned item IDs before any execution."""
    if not isinstance(call,dict): return "Call must be an object"
    tool=call.get("tool")
    if not isinstance(tool,str) or tool not in allowed: return "Tool outside the requested app/action"
    error=validate_arguments(tool,call.get("args"))
    if error: return error
    ids=[]
    def collect(value):
        if isinstance(value,dict):
            if "id" in value and not isinstance(value["id"],(dict,list)): ids.append(value["id"])
            for item in value.values(): collect(item)
        elif isinstance(value,list):
            for item in value: collect(item)
    for result in outputs.values(): collect(result)
    def check(value):
        if isinstance(value,dict):
            for key,item in value.items():
                if check_ids and key.endswith("_id") and item not in ids: return "Argument "+key+" must name an item returned by a tool this turn"
                error=check(item)
                if error: return error
        elif isinstance(value,list):
            for item in value:
                error=check(item)
                if error: return error
        elif literal_values and isinstance(value,str) and re.search(r"\{\{.*?\}\}",value):
            return "Reference templates are not allowed; use literal values"
    return check(call["args"])


class ActionGate:
    def __init__(self,auto_approve=False): self.auto_approve=auto_approve is True
    def classify(self,tool):
        kind=REGISTRY.get(tool,{}).get("kind")
        return {"kind":kind,"requires_confirmation":kind=="outward" or (kind=="write_self" and not self.auto_approve)}
    async def approve(self,step,request_confirmation,egress=None):
        with debug.step("ActionGate", step, kind="confirmation") as sid:
            cls=self.classify(step["tool"])
            debug.handoff("AppPlanner", "call", sid, step)
            if cls["requires_confirmation"] or egress:
                card={"tool":step["tool"],"args":step["args"],"kind":"egress" if egress else cls["kind"]}
                if egress: card["egress"]=egress
                debug.handoff(sid, "card", "screen", card)
                decision = await request_confirmation(card)
            else: decision = {"decision":"approve","args":step["args"]}
            debug.output(sid, {**cls, **decision})
            approval=debug.note("Tool approval decision", {"decision":decision.get("decision"),"tool":step["tool"]})
            debug.handoff(sid, "decision", approval, decision)
            return decision


def _only_match(node, field):
    """The single value stored under `field` anywhere in a result; None if absent or ambiguous.

    "<thing>_id" also names an item's "id". Two or more items are never guessed between.
    """
    keys = {field, "id"} if field.endswith("_id") else {field}
    found = []
    def walk(value):
        if isinstance(value, dict):
            for key, item in value.items():
                if key in keys and item not in (None, "") and not isinstance(item, (dict, list)):
                    found.append(item)
                else:
                    walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)
    walk(node)
    return found[0] if len(found) == 1 else None


def substitute_refs(value, outputs, unresolved=None):
    """Resolve exact paths, or a field that occurs exactly once; never choose between items."""
    if isinstance(value,dict): return {k:substitute_refs(v,outputs,unresolved) for k,v in value.items()}
    if isinstance(value,list): return [substitute_refs(v,outputs,unresolved) for v in value]
    if isinstance(value,str):
        def repl(match):
            base=root=outputs.get(match.group(1),{}); path=match.group(2).split(".")
            for key in path:
                if isinstance(root,dict): root=root.get(key)
                elif isinstance(root,list) and key.isdigit() and int(key)<len(root): root=root[int(key)]
                else: root=None
            # An explicit index names one particular item, so it gets no fallback.
            if root in (None,"") and not any(key.isdigit() for key in path): root=_only_match(base,path[-1])
            if root in (None,""):
                if unresolved is not None: unresolved.append(match.group(0))
                else: raise ValueError("Unresolved reference: "+match.group(0))
                return ""
            return json.dumps(root,ensure_ascii=False) if isinstance(root,(dict,list)) else str(root)
        return re.sub(r"\{\{(s\w+)\.([\w.]+)\}\}",repl,value)
    return value


def order_steps(steps):
    """Stable topological order; leave cyclic/unknown dependencies for executor errors."""
    remaining=list(steps); ordered=[]
    while remaining:
        ready=[s for s in remaining if all(dep in {x.get("id") for x in ordered} for dep in s.get("depends_on",[]))]
        if not ready:
            ordered.extend(remaining); break
        for step in ready:
            ordered.append(step); remaining.remove(step)
    return ordered


class Executor:
    def __init__(self,tools): self.tools=tools
    @debug.record_step("Executor")
    def run_step(self,step,outputs,prepared=False):
        missing=[]
        args=step["args"] if prepared else substitute_refs(step["args"],outputs,missing)
        error=("Unresolved references: "+", ".join(missing)) if missing else (validate_arguments(step["tool"],args) if step["tool"] in REGISTRY else None)
        if error: return {"ok":False,"error":error}
        executor_id=debug.current_step.get()
        for attempt in range(2):
            with debug.step("Tool: "+step["tool"], {"args":args,"attempt":attempt+1}, kind="tool") as sid:
                debug.handoff("ActionGate", "args", sid, args)
                result=self.tools[step["tool"]](**args)
                debug.output(sid, result)
                debug.handoff(sid, "output", executor_id, result)
                if REGISTRY.get(step["tool"],{}).get("kind")=="read":
                    debug.handoff("store:web" if step["tool"]=="web_search" else "store:phone app", "result", sid, result)
                else:debug.handoff(sid, "output", "store:phone app", result)
            label=REGISTRY.get(step["tool"],{}).get("data_class","public")
            result={**result,"data_class":label,"private":label=="private"}
            if result.get("ok"): return result
        return result


class Observer:
    def __init__(self,llm): self.llm=llm
    def run(self,query,results,now=""):
        text=json.dumps({"now":phone_clock.label(now or None),"question":query,"results":debug.truncate(json.dumps(results,ensure_ascii=False), 'Observer.run: json.dumps(results,ensure_ascii=False)[:6000]', start=None, stop=6000)},ensure_ascii=False)
        try: return self.llm.chat_json([{"role":"system","content":OBSERVER},{"role":"user","content":text}])
        except Exception: return {"facts":[]}
