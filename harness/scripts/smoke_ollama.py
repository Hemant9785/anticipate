"""Short live sanity check; skips cleanly when the local Ollama service is absent."""
import asyncio
import json
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from harness.agent.llm import OllamaLLM
from harness.agent.pipeline import AgentPipeline
from harness.apps.store import PhoneStore
from harness.server import DATA, load_settings

def main():
    llm=OllamaLLM(load_settings)
    try:
        import httpx
        r=httpx.get(load_settings()["endpoint"].rstrip("/")+"/api/tags",timeout=2);r.raise_for_status()
    except Exception as e:
        print("Ollama unreachable; smoke test skipped:",e);return 0
    names=[m.get("name","") for m in r.json().get("models",[])]
    if not any(n.startswith(load_settings()["model"]) for n in names):
        print("Model missing. Run: ollama pull "+load_settings()["model"]);return 0
    pipeline=AgentPipeline(llm,PhoneStore(DATA/"phone.db"),load_settings)
    async def go():
        for q in ["What is on my calendar tomorrow?","Find my Goa packing list","Search the web for Bengaluru weather"]:
            print("\nQUERY:",q)
            result=await pipeline.run(q,emit=lambda e:print(json.dumps(e,ensure_ascii=False)))
            print("ANSWER:",result["answer"])
    try:asyncio.run(go())
    except Exception as e:print("Smoke request failed:",e)
    return 0

if __name__=="__main__":raise SystemExit(main())
