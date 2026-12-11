"""One model verdict with structural validation only."""
import json

from .catalog import capability_card, combo_key
from .prompts import CAPABILITY_SUGGESTER
from harness.debug import recorder as debug

DEFAULTS = dict(suggest_pattern_max_chars=1000, suggest_user_msg_max_chars=240,
                suggest_agent_prompt_max_chars=4000)


class Judge:
    def __init__(self, llm):
        self.llm = llm

    @debug.record_step("SuggesterJudge")
    def run(self, inputs):
        try:
            cards = inputs["capabilities"]
            fields = {key: json.dumps(inputs.get(key, ""), ensure_ascii=False)
                      for key in ("topic", "followups", "recent", "user_query", "assistant_response", "tools_used", "user_profile", "declined")}
            fields["now"] = inputs.get("now", "")
            fields["capability_cards"] = "\n".join(capability_card(c) for c in cards)
            for key, value in fields.items():
                debug.handoff("SuggesterRetrieval", "capabilities" if key=="capability_cards" else key, "SuggesterJudge", value)
            options = {"before_call": inputs["before_call"]} if "before_call" in inputs else {}
            result = self.llm.chat_json([{"role": "user", "content": CAPABILITY_SUGGESTER.format(**fields)}], **options)
            if not isinstance(result, dict) or type(result.get("suggest")) is not bool:
                return None
            limits = {**DEFAULTS, **inputs.get("settings", {})}
            for key, setting in (("pattern", "suggest_pattern_max_chars"),
                                 ("user_msg", "suggest_user_msg_max_chars"),
                                 ("agent_prompt", "suggest_agent_prompt_max_chars")):
                if not isinstance(result.get(key), str) or len(result[key]) > limits[setting]:
                    return None
            ids = result.get("capabilities")
            if not isinstance(ids, list) or any(not isinstance(i, str) for i in ids):
                return None
            if result["suggest"]:
                if (not ids or not set(ids).issubset({c["id"] for c in cards})
                        or not all(result[k].strip() for k in ("pattern", "user_msg", "agent_prompt"))
                        or combo_key(ids) in inputs.get("declined", [])):
                    return None
            elif ids or result["user_msg"] or result["agent_prompt"]:
                return None
            return {**result, "capabilities": sorted(set(ids))}
        except Exception:
            return None
