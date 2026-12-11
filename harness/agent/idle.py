"""Read-only idle-time anticipation pipeline."""
from harness.debug import recorder as debug
import json, uuid, time
import asyncio
from datetime import datetime, timedelta
from core.prompts import Prompts
from harness.agent.llm import llm_coordinator, active_idle_llm
from harness.agent.registry import REGISTRY
from harness.agent.stages import trace_stage
from harness.clock import phone_clock
from .candidates import route_prediction, validate_candidate
from .egress import private_text_match, private_memory_texts
from .work_queue import Queue
from .idle_control import CycleLLM, IdlePause
from harness.debug import recorder as debug

_clock_janitor=None
def _install_clock_janitor():
    """Run the active memory sweep immediately after mock-clock changes."""
    if getattr(phone_clock,"_harness_janitor_installed",False): return
    original_advance,original_set,original_reset=phone_clock.advance,phone_clock.set,phone_clock.reset
    def after(result):
        if _clock_janitor:
            try:_clock_janitor()
            except Exception:pass
        return result
    phone_clock.advance=lambda **kwargs:after(original_advance(**kwargs))
    phone_clock.set=lambda value:after(original_set(value))
    phone_clock.reset=lambda:after(original_reset())
    phone_clock._harness_janitor_installed=True

class Critic:
    def __init__(self,llm): self.llm=llm
    def run(self,memory):
        try:
            from agents.memory_critic import MemoryCriticAgent
            from core.config import Config
            from harness.agent.pipeline import _MemoryLLM
            return MemoryCriticAgent(Config().agents.memory_critic,_MemoryLLM(self.llm)).run("Recent phone activity",debug.truncate(memory, 'Critic.run: memory[:1800]', start=None, stop=1800))
        except Exception:return {}
class Predictor:
    STEERING = "Predict information that will be useful next (for example weather, prices, logistics, or availability). Never ask for things the user already knows or that appear in recent interactions. Return at most 3 candidates."
    def __init__(self,llm): self.llm=llm; self.dropped=[]
    def run(self,interactions,topics,history,profile):
        try:
            from agents.research_predictor import ResearchTopicPredictor
            from core.config import Config
            from harness.agent.pipeline import _MemoryLLM
            out=ResearchTopicPredictor(Config().agents.research_predictor,_MemoryLLM(self.llm)).run(
                user_profile_text=profile or "Unknown",
                recent_interactions=debug.truncate(json.dumps(debug.truncate(interactions, 'Predictor.run: interactions[-5:]', start=-5, stop=None),ensure_ascii=False), 'Predictor.run: json.dumps(interactions[-5:],ensure_ascii=False)[:1500]', start=None, stop=1500)+"\n"+self.STEERING,
                recent_topics=debug.truncate(topics, 'Predictor.run: topics[-5:]', start=-5, stop=None),
                research_history=[str(x.get("topic",x)) if isinstance(x,dict) else str(x) for x in debug.truncate(history, 'Predictor.run: history[-15:]', start=-15, stop=None)],
            )
            candidates=[]
            self.dropped=[]
            predictions=out.get("predictions",[])
            if not isinstance(predictions,list):
                self.dropped.append({"reason":"Predictions must be an array"});return []
            for x in debug.truncate(predictions, 'Predictor.run: predictions[:3]', start=None, stop=3):
                candidate, reason=route_prediction(x)
                if reason: self.dropped.append({"candidate":x,"reason":reason})
                else: candidates.append(candidate)
            return candidates
        except Exception:return []
class Prefilter:
    def run(self,candidates,history,knowledge,recent_interactions=None,private_texts=None):
        import re
        self.dropped=[]; out=[]; seen=set()
        def toks(value): return set(re.findall(r"[\w]+",str(value).casefold()))
        # Time-bounded pending/done dedupe is owned by Queue, not all-time report history.
        prior=[json.dumps(x,ensure_ascii=False) if isinstance(x,dict) else str(x) for x in (recent_interactions or [])]
        for c in candidates:
            reason=validate_candidate(c)
            if not reason and c["confidence"]<.4: reason="Low confidence"
            if not reason and c["tool"]=="web_search" and private_text_match(c["args"]["query"],private_texts or []):
                reason="Private-sourced query: idle egress prohibited"
            if not reason:
                topic=c["topic"].strip(); ct=toks(c["query"])
                if topic.casefold() in seen: reason="Duplicate candidate"
                elif any(ct and len(ct & toks(x))/len(ct)>.8 for x in prior): reason="Already in recent interactions"
                elif any(self.covers(c, record) for record in history): reason="Fresh research covers this request"
            if reason:
                self.dropped.append({"candidate":c,"reason":reason}); continue
            out.append(c); seen.add(topic.casefold())
        return debug.truncate(out, 'Prefilter.run: out[:3]', start=None, stop=3)

    @staticmethod
    def covers(candidate, record):
        """Only a timestamped, successfully completed tool request proves coverage.

        Topic mentions and legacy reports without provenance prove nothing.
        Exact structured arguments are deliberately conservative about coverage.
        """
        # App data can change inside its TTL; mutations retire memory snapshots,
        # whereas research reports are retained as history.
        if candidate["tool"] != "web_search":return False
        if not isinstance(record,dict) or record.get("coverage") != {"tool":candidate["tool"],"args":candidate["args"]}:
            return False
        try:
            now=phone_clock.now()
            created=datetime.fromisoformat(record["created_at"])
            expires=datetime.fromisoformat(record["expires_at"])
            return created <= now < expires
        except (KeyError,TypeError,ValueError):return False
class Evaluator:
    def __init__(self,llm):self.llm=llm
    def run(self,c,knowledge,history,profile):
        try:
            p=Prompts.RESEARCH_VALUE_EVALUATION.format(existing_knowledge=debug.truncate(json.dumps(knowledge), 'Evaluator.run: json.dumps(knowledge)[:800]', start=None, stop=800),research_history=debug.truncate(json.dumps(debug.truncate(history, 'Evaluator.run: history[-10:]', start=-10, stop=None)), 'Evaluator.run: json.dumps(history[-10:])[:500]', start=None, stop=500),topic=c["topic"],topic_confidence=c.get("confidence",0),topic_reason=c.get("reason",""),topic_source="phase2_predictor",user_profile=debug.truncate(profile, 'Evaluator.run: profile[:500]', start=None, stop=500))+"\nNow: "+phone_clock.label()
            return self.llm.chat_json([{"role":"user","content":p}])
        except Exception:return {}
class PrefetchExecutor:
    def __init__(self,tools,memory,store,llm=None,check=None):
        self.tools,self.memory,self.store,self.llm=tools,memory,store,llm
        self.check=check or (lambda:None)
    @debug.record_step('ResearchReportWrite', store='knowledge')
    def _write_report(self,report,source_id,metadata=None):
        if not self.memory:return
        from core.models import MemoryUpdateRequest,UpdateType
        from datetime import timedelta
        import hashlib
        content=report["summary"]
        key=hashlib.sha256(json.dumps(["idle-report",report.get("app","web"),source_id or report["topic"]],sort_keys=True).encode("utf-8")).hexdigest()
        result=self.memory.submit_update(MemoryUpdateRequest(update_type=UpdateType.ADD_KNOWLEDGE,source="harness_idle_report",user_id="asha",data={
            "content":content,"summary":debug.truncate(content, 'PrefetchExecutor._write_report: content[:500]', start=None, stop=500),"topic":report["topic"],"title":"Idle research report","source_url":"web_search",
            "metadata":metadata or {"tier":"volatile","expires_at":(phone_clock.now()+timedelta(hours=6)).isoformat(),"app":report.get("app","web"),"data_class":report.get("data_class","public"),"source_id":str(source_id or report["topic"]),"idempotency_key":key}
        }))
        if not result.success:raise RuntimeError(result.message)
    def run(self,c):
        self.check()
        tool=c.get("tool")
        if REGISTRY.get(tool,{}).get("kind")!="read":raise ValueError("Idle executor only permits registry kind=read")
        args=c.get("args",{})
        private_texts=private_memory_texts(self.memory)
        def unsafe(query):return private_text_match(query,private_texts)
        if tool=="web_search" and unsafe(args.get("query",c.get("query",""))):
            return {"result":{"ok":False},"report":None,"dropped":True,"reason":"Private-sourced query: idle egress prohibited"}
        if c.get("kind")=="search" and tool=="web_search":
            from agents.search_planner import SearchPlannerAgent
            from agents.report_generator import ReportGeneratorAgent
            from core.config import Config
            from core.models import SearchSource
            from harness.agent.pipeline import _MemoryLLM
            profile=self.memory.get_user_profile() if self.memory else None
            adapter=_MemoryLLM(self.llm)
            plan=SearchPlannerAgent(Config().agents.search_planner,adapter).run(c.get("topic", ""),c.get("reason", "Anticipated useful information"),profile)
            self.check()
            query_items=debug.truncate(plan.get("queries",[]), 'PrefetchExecutor.run: plan.get("queries",[])[:2]', start=None, stop=2)
            if not query_items:query_items=[{"query":c.get("query") or c.get("topic", ""),"purpose":"Find current information"}]
            results=[];sources=[];dropped=[]
            for qi in query_items:
                self.check()
                query=qi.get("query") if isinstance(qi,dict) else str(qi)
                if not query:continue
                if unsafe(query):
                    debug.note("Idle egress decision", {"query":query,"decision":"dropped private rewritten query"})
                    dropped.append({"query":query,"reason":"Private-sourced rewritten query: idle egress prohibited"});continue
                with debug.step("Tool: web_search", {"query":query,"max_results":5}, kind="tool") as sid:
                    debug.handoff("SearchPlanner", "queries", sid, query)
                    result={**self.tools["web_search"](query=query,max_results=5),"private":False,"data_class":"public"}
                    debug.output(sid,result)
                    for item in result.get("results",[]):
                        debug.handoff(sid, "results", "ReportGenerator", item.get("snippet", ""))
                self.check()
                results.append(result)
                if not result.get("ok"):continue
                for item in result.get("results",[]):
                    sources.append(SearchSource(url=item.get("url", ""),title=item.get("title", ""),snippet=item.get("snippet", "")))
            if not any(x.get("ok") for x in results):return {"result":{"ok":False,"results":results},"report":None,"dropped":bool(dropped),"reason":dropped[0]["reason"] if dropped else "Search failed"}
            summary=ReportGeneratorAgent(Config().agents.report_generator,adapter).run(c.get("topic", ""),sources,profile)
            source_urls=[{"title":x.title,"url":x.url} for x in sources]
            result={"ok":True,"results":[x for x in results if x.get("ok")],"source_ref":source_urls,"private":False,"data_class":"public","egress_drops":dropped}
            complete=bool(sources) and len(results)==len(query_items) and all(x.get("ok") is True for x in results) and not dropped
            source_id="|".join(x.url for x in debug.truncate(sources, 'PrefetchExecutor.run: sources[:4]', start=None, stop=4)) or c.get("topic", "")
        else:
            self.check()
            with debug.step("Tool: "+tool, args, kind="tool") as sid:
                debug.handoff("Prefetch", "args", sid, args)
                result=self.tools[tool](**args)
                debug.output(sid,result)
                debug.handoff(sid,"output","Prefetch",result)
            self.check()
            result={**result,"private":REGISTRY[tool]["data_class"]=="private","data_class":REGISTRY[tool]["data_class"]}
            if not result.get("ok"):return {"result":result,"report":None}
            content=debug.truncate(json.dumps(result.get("data",result),ensure_ascii=False), 'PrefetchExecutor.run: json.dumps(result.get("data",result),ensure_ascii=False)[:2200]', start=None, stop=2200)
            summary=content
            if self.llm:
                try:summary=debug.truncate(self.llm.chat([{"role":"user","content":Prompts.CONTENT_SUMMARY.format(url=tool,content=content)}]), 'PrefetchExecutor.run: self.llm.chat([{"role":"user","content":Prompts.CONTENT_SUMMARY.format(url=tool,content=content)}])[:900]', start=None, stop=900)
                except Exception:pass
            source_id=result.get("source_ref",tool)
            source_urls=[source_id]
            complete=True
        self.check()
        report={"id":uuid.uuid4().hex,"topic":c.get("topic"),"summary":summary,"sources":source_urls,"created_at":phone_clock.iso(),"app":REGISTRY[tool]["app"],"data_class":REGISTRY[tool]["data_class"],
                "coverage":{"tool":tool,"args":args} if complete else None,"expires_at":(phone_clock.now()+timedelta(seconds=REGISTRY[tool]["freshness_seconds"])).isoformat()}
        if self.memory:
            try:
                from .observations import snapshots
                observations,errors=snapshots([{"text":summary,"tier":"volatile","source_step":"idle"}],
                                             [{**result,"tool":tool,"step":"idle","args":args}])
                if not observations:raise RuntimeError("; ".join(errors) or "Empty report")
                self._write_report(report,source_id,observations[0][1])
                report["memory_saved"]=True
            except Exception as e:
                report["memory_saved"]=False;report["memory_error"]=str(e)
        with self.store._conn() as db:db.execute("INSERT INTO prediction_report(id,data) VALUES(?,?)",(report["id"],json.dumps(report)))
        debug.handoff("ReportGenerator" if c.get("kind")=="search" else "Prefetch", "output", "store:research reports", report)
        return {"result":result,"report":report}
class PushScore:
    def __init__(self,llm):self.llm=llm
    def run(self,summary,topic,context="",interactions=0,seconds=0,interests=""):
        try:
            p=Prompts.PUSH_SCORE.format(current_context=debug.truncate(context, 'PushScore.run: context[:500]', start=None, stop=500),recent_interaction_count=interactions,report_summary=debug.truncate(summary, 'PushScore.run: summary[:700]', start=None, stop=700),report_topic=topic,seconds_since_last_interaction=seconds,user_interests=debug.truncate(interests, 'PushScore.run: interests[:300]', start=None, stop=300))
            v=self.llm.chat_json([{"role":"user","content":p}]);return max(0,min(100,float(v.get("value",0))-float(v.get("cost",0))+50))
        except Exception:return 0

def delivery_decision(score,push_threshold=70,queue_threshold=40):
    return "push" if score>=push_threshold else "queue" if score>=queue_threshold else "drop"

class IdlePipeline:
    def __init__(self,llm,store,pipeline,settings_provider,notify):
        self.llm,self.store,self.pipeline,self.settings_provider,self.notify=llm,store,pipeline,settings_provider,notify
        self.running=False;self.cancel_requested=False;self.last_trace=[];self.last_run_at=None;self.interactions=[];self.deliveries=[];self.last_activity=phone_clock.now()
        self.queue=Queue(store);self.queue.recover()
        self._stopped=asyncio.Event();self._stopped.set()
        global _clock_janitor
        _clock_janitor=self._sweep_expired
        _install_clock_janitor()
    def _load_turns(self):
        try:
            with self.store._conn() as db:
                row=db.execute("SELECT value FROM meta WHERE key='recent_turns'").fetchone()
            self.interactions=debug.truncate(json.loads(row[0]), 'IdlePipeline._load_turns: json.loads(row[0])[-20:]', start=-20, stop=None) if row else []
        except Exception: pass
    def _sweep_expired(self):
        memory=self.pipeline.memory
        if not memory:return 0
        try:
            from memory.lifecycle import retire_volatile
            return retire_volatile(memory,now=phone_clock.now())
        except Exception:return 0
    @debug.record_run("idle research")
    async def run(self):
        if llm_coordinator.maintenance_active:return {"ok":False,"error":"Data maintenance in progress"}
        if self.running:return {"ok":False,"error":"Idle run already active"}
        self._stopped.clear()
        self.running=True;self.cancel_requested=False;trace=[];self.last_trace=trace
        settings=self.settings_provider(); reports=[]; processed=0; current=None
        max_items=max(1,int(settings.get("idle_max_items",2)))
        def check():
            if self.cancel_requested or llm_coordinator.maintenance_active:raise IdlePause("Cancelled")
            if llm_coordinator.chat_active or llm_coordinator.user_event.is_set():raise IdlePause("Chat active")
        model=CycleLLM(self.llm,check,max(0,int(settings.get("idle_max_llm_calls",12))))
        def stage(name,inp,fn):
            check()
            token=active_idle_llm.set(model)
            try:result=trace_stage(trace,name,inp,fn,model)
            finally:active_idle_llm.reset(token)
            check()
            return result
        async def run_stage(name,inp,fn):
            result=await llm_coordinator.idle_stage(lambda:stage(name,inp,fn),check)
            if result is None:raise IdlePause("Chat active")
            await asyncio.sleep(0)
            check()
            return result
        def note(name,output):
            debug.note(name,output)
            trace.append({"stage":name,"input":{},"output":output,"ms":0,"llm_calls":0})
        try:
            check();self._load_turns();self._sweep_expired();self.queue.expire()
            profile="";knowledge=[];mem=""
            if self.pipeline.memory:
                try:
                    facts=self.pipeline.memory.get_all_facts()
                    mem=debug.truncate(json.dumps(facts,default=str), 'IdlePipeline.run: json.dumps(facts,default=str)[:1800]', start=None, stop=1800)
                    profile=self.pipeline.memory.get_user_profile().to_prompt_text()
                    knowledge=[str(x) for x in facts]
                    # The same ACTIVE/expiry-aware path as reactive retrieval.
                    knowledge += [x.get("content","") for x in self.pipeline._retrieve("Recent phone activity") if isinstance(x,dict)]
                except Exception:pass
            private_texts=private_memory_texts(self.pipeline.memory)

            async def drain():
                nonlocal processed,current
                while processed<max_items:
                    check()
                    current=self.queue.pop()
                    if current is None:return
                    c=current["candidate"]
                    reason=validate_candidate(c)
                    if reason:
                        self.queue.finish(current["id"],"dropped",reason=reason)
                        note("Queue",{"id":current["id"],"status":"dropped","reason":reason})
                        current=None;processed+=1;continue
                    try:
                        pref=current.get("prefetch")
                        if not pref:
                            def prefetch():
                                result=PrefetchExecutor(self.pipeline.tools,self.pipeline.memory,self.store,model,check).run(c)
                                self.queue.save(current["id"],prefetch=result)
                                return result
                            pref=await run_stage("Prefetch",c,prefetch)
                        if not pref.get("report"):
                            status="dropped" if pref.get("dropped") else "failed"
                            self.queue.finish(current["id"],status,reason=pref.get("reason","Prefetch failed"))
                            current=None;processed+=1;continue
                        rep=pref["report"]
                        push=current.get("push_score")
                        if push is None:
                            def push_score():
                                score=PushScore(model).run(rep["summary"],rep["topic"],json.dumps(self.history()),len(self.interactions),self.idle_seconds(),profile)
                                self.queue.save(current["id"],push_score=score)
                                return score
                            push=await run_stage("PushScore",rep,push_score)
                            debug.handoff("Prefetch", "report", "PushScore", rep["summary"])
                        check()
                        thresholds=self.settings_provider()
                        decision=delivery_decision(push,int(thresholds.get("push_threshold",70)),int(thresholds.get("queue_threshold",40)))
                        delivery={"id":current["id"],"topic":rep["topic"],"summary":rep["summary"],"score":push,"decision":decision,"created_at":phone_clock.iso()}
                        def deliver():
                            check()
                            with self.store._conn() as db:
                                db.execute("INSERT OR REPLACE INTO idle_delivery(id,data) VALUES(?,?)",(delivery["id"],json.dumps(delivery)))
                            self.deliveries.append(delivery)
                            if decision=="push":self.notify({**delivery,"text":"By the way: "+rep["summary"],"type":"idle_push"})
                            self.queue.finish(current["id"],"done")
                            return {"decision":decision,"score":push}
                        stage("Delivery",rep,deliver)
                        debug.handoff("PushScore", "output", "Delivery", push)
                        debug.handoff("Delivery", "output", "store:idle deliveries", delivery)
                        if decision=="push":debug.handoff("Delivery", "output", "screen", delivery)
                        reports.append(delivery)
                    except Exception as exc:
                        self.queue.finish(current["id"],"failed",reason=str(exc))
                        note("Queue",{"id":current["id"],"status":"failed","reason":str(exc)})
                    processed+=1;current=None

            # Resume old work before spending any calls on new predictions.
            await drain()
            if processed>=max_items:return {"ok":True,"trace":trace,"reports":reports,"llm_calls":model.calls}
            mem=debug.truncate(mem+"\nRecent interactions: "+json.dumps(debug.truncate(self.interactions, 'IdlePipeline.run: self.interactions[-3:]', start=-3, stop=None),ensure_ascii=False), 'IdlePipeline.run: (mem+"\\nRecent interactions: "+json.dumps(self.interactions[-3:],ensure_ascii=False))[:2000]', start=None, stop=2000)
            critic=await run_stage("Critic",{"memory":mem},lambda:Critic(model).run(mem))
            debug.handoff("store:facts", "facts", "Critic", mem)
            turns=debug.truncate(self.interactions, 'IdlePipeline.run: self.interactions[-5:]', start=-5, stop=None)
            recent_topics=list(dict.fromkeys(t.get("topic") for t in turns if isinstance(t,dict) and t.get("topic")))
            predictor=Predictor(model)
            candidates=await run_stage("Predictor",{"interactions":turns,"recent_topics":recent_topics,"research_history":debug.truncate(self.research_history(), 'IdlePipeline.run: self.research_history()[:15]', start=None, stop=15),"user_profile":profile},lambda:predictor.run(turns,recent_topics,self.research_history(),profile))
            debug.handoff("store:profile", "profile", "Predictor", profile)
            if predictor.dropped:note("PredictorDrops",{"dropped":predictor.dropped})
            gaps=critic.get("knowledge_gaps",[]) if isinstance(critic,dict) else []
            for gap in debug.truncate(gaps, 'IdlePipeline.run: gaps[:2]', start=None, stop=2):
                if isinstance(gap,dict):
                    query=gap.get("search_query") or gap.get("description","")
                    if query:candidates.append({"topic":query,"kind":"search","query":query,"tool":"web_search","args":{"query":query},"confidence":.6,"reason":gap.get("description","")})
            prefilter=Prefilter()
            debug.handoff("Critic", "knowledge_gaps", "Prefilter", gaps)
            debug.handoff("Predictor", "output", "Prefilter", candidates)
            candidates=stage("Prefilter",{"candidates":candidates},lambda:prefilter.run(candidates,self.research_history(),knowledge,debug.truncate(self.interactions, 'IdlePipeline.run: self.interactions[-5:]', start=-5, stop=None),private_texts))
            if prefilter.dropped:note("PrefilterDrops",{"dropped":prefilter.dropped})
            threshold=int(settings.get("evaluator_threshold",40))
            # Evaluate and enqueue all candidates before the priority-ordered drain.
            for c in candidates:
                debug.handoff("Prefilter", "output", "Evaluator", c)
                ev=await run_stage("Evaluator",c,lambda c=c:Evaluator(model).run(c,knowledge,self.research_history(),profile))
                score=float(ev.get("score",0) or 0)
                debug.note("Research decision", {"score":score,"threshold":threshold,"research":not (score<threshold or ev.get("should_research") is False)})
                if score<threshold or ev.get("should_research") is False:continue
                stage("Queue",c,lambda c=c,score=score:self.queue.push(c,score))
            await drain()
            return {"ok":True,"trace":trace,"reports":reports,"llm_calls":model.calls}
        except IdlePause as exc:
            debug.outcome("paused")
            if current:
                # Delivery may have committed immediately before cancellation.
                item=next((x for x in self.queue.list() if x["id"]==current["id"]),None)
                if item and item["status"]=="running":self.queue.finish(current["id"],"pending",pause_reason=str(exc))
            note("Paused",{"reason":str(exc),"llm_calls":model.calls})
            return {"ok":False,"paused":True,"trace":trace,"reports":reports,"llm_calls":model.calls}
        finally:
            self.last_run_at=phone_clock.iso();self.running=False
            self._stopped.set()
    async def wait_stopped(self):
        await self._stopped.wait()
    def history(self):return debug.truncate(self.interactions, 'IdlePipeline.history: self.interactions[-5:]', start=-5, stop=None)
    def research_history(self):
        with self.store._conn() as db:return [json.loads(x[0]) for x in db.execute("SELECT data FROM prediction_report ORDER BY rowid DESC LIMIT 20").fetchall()]
    def idle_seconds(self):
        return max(0,(phone_clock.now()-self.last_activity).total_seconds())
    def state(self):
        with self.store._conn() as db:deliveries=[json.loads(x[0]) for x in db.execute("SELECT data FROM idle_delivery ORDER BY rowid DESC LIMIT 50").fetchall()]
        return {"running":self.running and not self.cancel_requested,"trace":self.last_trace,"queue":self.queue.list(),"reports":self.research_history(),"deliveries":deliveries,"last_run_at":self.last_run_at,"idle_seconds":self.idle_seconds()}
    def _still_fresh(self,d,hours=6):
        try:
            from datetime import datetime,timedelta
            return phone_clock.now()-datetime.fromisoformat(d.get("created_at"))<=timedelta(hours=hours)
        except Exception:return False

    def take_inline(self,query):
        tokens={x.lower() for x in query.split() if len(x)>3};out=[]
        with self.store._conn() as db:
            db.execute("BEGIN IMMEDIATE")
            rows=db.execute("SELECT id,data FROM idle_delivery ORDER BY rowid").fetchall()
            for ident,raw in rows:
                d=json.loads(raw);overlap=tokens & {x.lower() for x in d.get("topic","").split() if len(x)>3}
                if d.get("decision")=="queue" and not d.get("delivered_at") and overlap and self._still_fresh(d):
                    d["delivered_at"]=phone_clock.iso();out.append(d)
                    db.execute("UPDATE idle_delivery SET data=? WHERE id=?",(json.dumps(d),ident))
        return out
