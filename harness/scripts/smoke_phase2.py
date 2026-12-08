"""Real-model Rohan invite/reply/proposal smoke. Run manually; may take several minutes."""
import asyncio,json,sys,tempfile
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
from harness.agent.llm import OllamaLLM
from harness.agent.pipeline import AgentPipeline
from harness.agent.hooks import configure,on_incoming_message,open_loops,proposed_artifacts
from harness.apps.store import PhoneStore
from harness.clock import phone_clock
from harness.server import load_settings

def main():
    llm=OllamaLLM(load_settings);store=PhoneStore(Path(tempfile.gettempdir())/"proact-phase2-smoke.db")
    with store._conn() as c:
        for table in ("items","open_loops","proposed_artifacts","idle_queue","prediction_report"):c.execute("DELETE FROM "+table)
    pipeline=AgentPipeline(llm,store,load_settings,memory=None)
    configure(store,llm,lambda x:print("NOTIFICATION",json.dumps(x,ensure_ascii=False)),memory=None)
    async def approve(card):print("CONFIRM",json.dumps(card,ensure_ascii=False));return {"decision":"approve","args":card["args"]}
    async def go():
        result=await pipeline.run("Invite Rohan to Goa on 2026-12-20 and ask if he can join",emit=lambda e:print("TRACE",json.dumps(e,ensure_ascii=False)),request_confirmation=approve)
        print("ANSWER",result["answer"]);print("LOOPS",json.dumps(open_loops(),ensure_ascii=False))
    try:
        import httpx
        response=httpx.get(load_settings()["endpoint"].rstrip("/")+"/api/tags",timeout=2);response.raise_for_status()
    except Exception as exc:print("Ollama unavailable:",exc);return 0
    asyncio.run(go())
    sent=next((x for x in store.list("messages")["items"] if x.get("direction")=="outgoing"),None)
    if not sent:print("No approved outgoing invite was created; inspect trace above.");return 1
    message={"id":"smoke-reply","contact":sent["contact"],"body":"Yes, I'm in!","direction":"incoming","timestamp":phone_clock.iso()}
    store.create("messages",message)
    artifacts=on_incoming_message(message)
    print("CLASSIFIED/PROPOSED",json.dumps(artifacts,ensure_ascii=False))
    print("CALENDAR REMAINS UNCHANGED UNTIL ACCEPT:",json.dumps(store.list("calendar")["items"],ensure_ascii=False))
    print("PROPOSALS",json.dumps(proposed_artifacts(),ensure_ascii=False))
    return 0
if __name__=="__main__":raise SystemExit(main())
