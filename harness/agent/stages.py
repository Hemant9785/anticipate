"""Pipeline stages kept small and independently testable."""
import json
import re
import time
from datetime import datetime
from harness.clock import phone_clock

from core.prompts import Prompts
from .registry import REGISTRY, validate_arguments
from .prompts_p2 import TOOL_PLANNER, OBSERVER


def trace_stage(trace, stage, input_data, fn, llm=None):
    before = getattr(llm, "calls", 0) if llm else 0
    start = time.perf_counter()
    output = fn()
    trace.append({"stage":stage,"input":input_data,"output":output,"ms":round((time.perf_counter()-start)*1000,2),"llm_calls":getattr(llm,"calls",0)-before if llm else 0})
    return output


class TopicMonitor:
    def __init__(self,llm): self.llm=llm
    def run(self, query, current_topic="General", history="", topics=None, now=""):
        try:
            prompt=Prompts.TOPIC_MONITOR.format(current_topic=current_topic,conversation_history=history[-1000:],existing_topics=", ".join(topics or []),new_message=query)+"\nNow: "+phone_clock.label(now or None)
            return self.llm.chat_json([{"role":"user","content":prompt}])
        except Exception:
            return {"is_same_topic":True,"is_returning_topic":False,"new_topic":current_topic or query[:48],"reason":"Topic check fallback"}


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
            if not value and m.get("facts"): value=json.dumps(m.get("facts"),ensure_ascii=False)
            if value:
                pieces.append(str(value))
                if not m.get("profile"): assistant_pieces.append(str(value))
        assistant_content="\n".join(assistant_pieces)
        memory_content="\n".join(pieces) or "There is no relevant information in memory."
        if history:  # the original reactive path also has the running conversation available to planning
            recent="\nRecent conversation (this chat):\n"+str(history)[-1500:]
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
            return {"answerable":False,"memory_sufficient":False,"memory_context":memory_content,"search_queries":[],"reason":"Planning failed: "+str(exc)[:300],"error":str(exc)[:300],"fresh_memories":fresh,"memory_content":memory_content,"assistant_memory_content":assistant_content}


class ToolPlanner:
    def __init__(self,llm): self.llm=llm
    def run(self,query,memories,now,hints=None,reason=""):
        catalog=[{k:v for k,v in x.items() if k!="parameters"} | {"params":x["parameters"]} for x in REGISTRY.values()]
        prompt=json.dumps({"now":phone_clock.label(now or None),"question":query,"hints":hints or [],"reason":str(reason)[:300],"memory":json.dumps(memories,ensure_ascii=False),"tools":catalog},ensure_ascii=False)
        try:
            result=self.llm.chat_json([{"role":"system","content":TOOL_PLANNER},{"role":"user","content":prompt}])
            if not isinstance(result,dict) or not isinstance(result.get("steps"),list):
                raise ValueError("Plan steps must be an array of at most five objects")
            steps=result["steps"]
            # Small models leave stray words in the array; they are not steps. Every real step is still checked.
            if any(isinstance(step,dict) for step in steps): steps=[step for step in steps if not isinstance(step,str)]
            if len(steps)>5: raise ValueError("Plan steps must be an array of at most five objects")
            valid=[]; seen_ids=set()
            for step in steps:
                if not isinstance(step,dict): raise ValueError("Plan step must be an object")
                sid=step.get("id")
                if not isinstance(sid,str) or not re.fullmatch(r"s\w+",sid) or sid in seen_ids:
                    raise ValueError("Step IDs must be unique reference identifiers")
                error=validate_arguments(step.get("tool"),step.get("args"))
                if error: raise ValueError(error)
                deps=step.get("depends_on",[])
                if not isinstance(deps,list) or any(not isinstance(d,str) or d not in seen_ids for d in deps):
                    raise ValueError("Dependencies must name earlier steps")
                refs=[m.group(1) for text in _argument_strings(step["args"]) for m in re.finditer(r"\{\{(s\w+)\.([\w.]+)\}\}",text)]
                if any(ref not in seen_ids for ref in refs): raise ValueError("References must name earlier steps")
                deps=list(dict.fromkeys(deps+refs))
                valid.append({"id":sid,"tool":step["tool"],"args":step["args"],"depends_on":deps})
                seen_ids.add(sid)
            return {"steps":valid}
        except Exception as exc:
            return {"steps":[],"error":"Invalid tool plan: "+str(exc)}


class ActionGate:
    def __init__(self,auto_approve=False): self.auto_approve=auto_approve is True
    def classify(self,tool):
        kind=REGISTRY.get(tool,{}).get("kind")
        return {"kind":kind,"requires_confirmation":kind=="outward" or (kind=="write_self" and not self.auto_approve)}
    async def approve(self,step,request_confirmation,egress=None):
        cls=self.classify(step["tool"])
        if cls["requires_confirmation"] or egress:
            card={"tool":step["tool"],"args":step["args"],"kind":"egress" if egress else cls["kind"]}
            if egress: card["egress"]=egress
            return await request_confirmation(card)
        return {"decision":"approve","args":step["args"]}


def _argument_strings(value):
    if isinstance(value,str): yield value
    elif isinstance(value,dict):
        for item in value.values(): yield from _argument_strings(item)
    elif isinstance(value,list):
        for item in value: yield from _argument_strings(item)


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
    def run_step(self,step,outputs,prepared=False):
        missing=[]
        args=step["args"] if prepared else substitute_refs(step["args"],outputs,missing)
        error=("Unresolved references: "+", ".join(missing)) if missing else (validate_arguments(step["tool"],args) if step["tool"] in REGISTRY else None)
        if error: return {"ok":False,"error":error}
        for attempt in range(2):
            result=self.tools[step["tool"]](**args)
            label=REGISTRY.get(step["tool"],{}).get("data_class","public")
            result={**result,"data_class":label,"private":label=="private"}
            if result.get("ok"): return result
        return result


class Observer:
    def __init__(self,llm): self.llm=llm
    def run(self,query,results,now=""):
        text=json.dumps({"now":phone_clock.label(now or None),"question":query,"results":json.dumps(results,ensure_ascii=False)[:6000]},ensure_ascii=False)
        try: return self.llm.chat_json([{"role":"system","content":OBSERVER},{"role":"user","content":text}])
        except Exception: return {"facts":[]}
