"""Small new-schema fixture catalogs; independent of shipped cards."""
CATALOG = [
    {"id": "a", "name": "Available", "status": "available", "tools": ["notes_get"],
     "short_desc": "Read and organize the notes relevant to the user's ongoing work.",
     "ideas": ["Review ongoing work", "Summarize project notes", "Find outstanding tasks"],
     "prompt_if_selected": "Read the relevant notes before proposing changes. Ask for missing details and preserve private information."},
    {"id": "b", "name": "Planned", "status": "planned", "tools": [], "always_include": True,
     "short_desc": "Specify a recurring workflow that saves repeated manual effort for the user.",
     "ideas": ["Specify a recurring review", "Describe a scheduled summary", "Define the result to deliver"],
     "prompt_if_selected": "Write a clear specification of the recurring workflow. Ask for missing details and never claim it is set up."},
]
VERDICT = {"pattern": "Repeated review", "suggest": True, "capabilities": ["a", "b"],
           "user_msg": "Would a recurring review help?", "agent_prompt": "Specify a recurring review of my project notes."}


class FakeLLM:
    def __init__(self, verdict=None):
        self.verdict = VERDICT.copy() if verdict is None else verdict
        self.calls = []

    def chat_json(self, messages, before_call=None):
        if before_call: before_call()
        self.calls.append(messages)
        return self.verdict


class Embeddings:
    def __init__(self):
        self.calls = []

    def __call__(self, texts, kind):
        self.calls.append((texts, kind))
        return [[1.0, 0.0] for _ in texts]
