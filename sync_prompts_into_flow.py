"""Copy the prompt texts from core/prompts.py (and the two inline prompts in
memory/memory_update_agent.py) into agent_flow.html, so the click-modal shows
them verbatim.  Re-run after editing prompts:  python sync_prompts_into_flow.py
"""
import ast, json, re, pathlib

ROOT = pathlib.Path(__file__).resolve().parent
HTML = ROOT / "agent_flow.html"

NODE_TO_PROMPT = {
    "TM": "TOPIC_MONITOR", "PL": "PLANNING", "NP": "CONVERSATION_NEED_PREDICTION",
    "AS": "ASSISTANT", "IP": "INCREMENTAL_PROFILE_EXTRACTION", "SP": "SEARCH_PLANNING",
    "CS": "CONTENT_SUMMARY", "MC": "MEMORY_CRITIC", "RPR": "RESEARCH_TOPIC_PREDICTION",
    "RE": "RESEARCH_VALUE_EVALUATION", "PS": "PUSH_SCORE", "SIM": "USER_SIMULATOR",
    "RG": "REPORT_GENERATION", "IC": "INITIATIVE_CHECK", "MX": "MEMORY_EXTRACTION",
    "PE": "PROFILE_EXTRACTION", "X1": "DUPLICATE_DECISION", "X2": "KNOWLEDGE_MERGE",
    "X3": "TOPIC_SUMMARY_UPDATE", "X4": "STALE_INFO_CHECK",
    "X5": "SIMULATOR_PROFILE_GENERATION", "X6": "SIMULATOR_QUERY_GENERATION",
    "X7": "SIMULATOR_PUSH_REACTION",
}


def placeholders(text):
    return sorted(set(re.findall(r"(?<!\{)\{([a-z_][a-z0-9_]*)\}(?!\})", text)))


# ---- core/prompts.py : class Prompts, string constants --------------------
src = (ROOT / "core" / "prompts.py").read_text(encoding="utf-8")
tree = ast.parse(src)
consts = {}
for cls in tree.body:
    if isinstance(cls, ast.ClassDef) and cls.name == "Prompts":
        for st in cls.body:
            if (isinstance(st, ast.Assign) and isinstance(st.value, ast.Constant)
                    and isinstance(st.value.value, str)):
                consts[st.targets[0].id] = (st.value.value, st.lineno, st.end_lineno)

data = {}
for node, name in NODE_TO_PROMPT.items():
    text, a, b = consts[name]          # KeyError = the prompt was renamed: fix the map
    data[node] = {"name": name, "file": "core/prompts.py", "lines": [a, b],
                  "text": text, "vars": placeholders(text)}

# ---- memory/memory_update_agent.py : inline prompts (f-strings) ------------
mu_path = ROOT / "memory" / "memory_update_agent.py"
mu_src = mu_path.read_text(encoding="utf-8")
mu_tree = ast.parse(mu_src)
parts = []
for fn in ast.walk(mu_tree):
    if isinstance(fn, ast.FunctionDef) and fn.name in ("_llm_decide_duplicate", "_llm_merge"):
        for st in ast.walk(fn):
            if (isinstance(st, ast.Assign) and isinstance(st.targets[0], ast.Name)
                    and st.targets[0].id == "prompt"):
                seg = ast.get_source_segment(mu_src, st.value)
                seg = re.sub(r'^f?"""', "", seg)
                seg = re.sub(r'"""$', "", seg)
                parts.append((fn.name, st.lineno, st.end_lineno, seg))
parts.sort(key=lambda p: p[1])
data["MU"] = {
    "name": "MemoryUpdateAgent inline prompts (not in prompts.py)",
    "file": "memory/memory_update_agent.py",
    "lines": [parts[0][1], parts[-1][2]],
    "text": "\n\n".join(f"# ---- {n}  (lines {a}-{b}) ----\n{t}" for n, a, b, t in parts),
    "vars": [],
}

blob = json.dumps(data, ensure_ascii=False).replace("<", "\\u003c")
html = HTML.read_text(encoding="utf-8")
new, n = re.subn(r"/\*PROMPTS_BEGIN\*/.*?/\*PROMPTS_END\*/",
                 lambda m: "/*PROMPTS_BEGIN*/" + blob + "/*PROMPTS_END*/", html, flags=re.S)
assert n == 1, "marker not found in agent_flow.html"
HTML.write_text(new, encoding="utf-8")
print(f"embedded {len(data)} prompts into {HTML.name}")
