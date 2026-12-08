"""Deterministic mapping from the original Predictor contract to read-only work.

Candidate required fields: topic (nonempty str), kind ('search'|'lookup'|'watch'),
query (str), tool (registry read-tool name), args (object matching its parameters),
confidence (number 0..1), reason (str). Predictor candidates also retain the original
type ('scenario'|'related') and trigger (str). Unsolicited tool/kind/args are ignored.
"""
import math
import re
from datetime import timedelta

from harness.clock import phone_clock
from .registry import REGISTRY


def validate_candidate(c):
    if not isinstance(c, dict):
        return "Candidate must be an object"
    tool = c.get("tool")
    if not isinstance(tool, str) or tool not in REGISTRY:
        return "Unknown tool"
    if REGISTRY[tool]["kind"] != "read":
        return "Non-read tool rejected"
    if c.get("kind") not in ("search", "lookup", "watch"):
        return "Invalid candidate kind"
    for key in ("topic", "query", "reason"):
        if not isinstance(c.get(key), str) or (key == "topic" and not c[key].strip()):
            return "Invalid " + key
    conf = c.get("confidence")
    if isinstance(conf, bool) or not isinstance(conf, (int, float)) or not math.isfinite(conf) or not 0 <= conf <= 1:
        return "Invalid confidence"
    args = c.get("args")
    schema = REGISTRY[tool]["parameters"]
    if not isinstance(args, dict) or set(args) - set(schema["properties"]) or any(k not in args for k in schema["required"]):
        return "Invalid tool arguments"
    for key, value in args.items():
        spec = schema["properties"][key]
        if spec["type"] == "string" and not isinstance(value, str):
            return "Invalid argument type"
        if spec["type"] == "integer" and (type(value) is not int or not spec.get("minimum", value) <= value <= spec.get("maximum", value)):
            return "Invalid argument range"
    return None


def route_prediction(x):
    if not isinstance(x, dict) or x.get("type") not in ("scenario", "related"):
        return None, "Invalid original prediction type"
    if not all(isinstance(x.get(k), str) for k in ("topic", "reason", "trigger")):
        return None, "Missing original prediction fields"
    topic = x["topic"].strip()
    # Route by the predicted need; trigger supplies context only when the topic is vague.
    phone_words = r"\b(calendars?|schedules?|appointments?|messages?|sms|inbox|notes?|alarms?|reminders?|contacts?)\b"
    text = topic.casefold()
    if not re.search(phone_words, text) and re.search(r"\b(my|mine|phone|check|lookup)\b", text):
        text += " " + x["trigger"].casefold()
    routes = [(r"calendars?|schedules?|appointments?", "calendar_get_events"),
              (r"messages?|sms|inbox|contacts?", "messages_get"),
              (r"notes?", "notes_get"), (r"alarms?", "alarm_get"),
              (r"reminders?", "reminder_get")]
    tools = [tool for pattern, tool in routes if re.search(r"\b(?:" + pattern + r")\b", text)]
    if len(tools) > 1:
        return None, "Ambiguous phone-data lookup; no external fallback"
    tool = tools[0] if tools else "web_search"
    args = {"query": topic} if tool == "web_search" else {}
    if tool == "calendar_get_events":
        day = phone_clock.now().date()
        if re.search(r"\btomorrow\b", text):
            args = {"date": (day + timedelta(days=1)).isoformat()}
        elif re.search(r"\btoday\b", text):
            args = {"date": day.isoformat()}
    c = {k:x[k] for k in ("type", "trigger", "reason", "confidence") if k in x}
    c.update(topic=topic, query=topic, kind="search" if tool == "web_search" else "lookup", tool=tool, args=args)
    error = validate_candidate(c)
    return (None, error) if error else (c, None)
