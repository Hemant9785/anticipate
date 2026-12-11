"""Strict settings updates and non-destructive repair of legacy saved values."""
import math
from urllib.parse import urlsplit


def validate_settings(data, defaults, current=None, repair=False):
    if not isinstance(data, dict):
        if not repair: raise ValueError("Settings must be an object")
        data={}
    data=dict(data)
    if repair and "suggest_topic_returns" in data:
        data.setdefault("suggest_topic_followups",data.pop("suggest_topic_returns"))
    result={**defaults, **(current or {})}
    for key,value in data.items():
        if key not in defaults:
            if not repair: raise ValueError("Unknown setting: "+key)
            result[key]=value  # Preserve old extensions; do not silently erase them.
            continue
        default=defaults[key]
        valid=False
        if type(default) is bool:
            valid=type(value) is bool
            if repair and value in ("true","false"):
                value=value=="true";valid=True
        elif type(default) is int:
            minimum=0 if key=="suggest_cooldown_messages" or key.endswith("_threshold") else 512 if key=="num_ctx" else 1
            maximum=100 if key.endswith("_threshold") else 10 if key=="suggest_top_k" else None
            valid=type(value) is int and value>=minimum and (maximum is None or value<=maximum)
        elif type(default) is float:
            valid=type(value) in (int,float) and 0<=value<=2 and math.isfinite(value)
        elif type(default) is str:
            valid=isinstance(value,str) and bool(value.strip())
            if valid and key=="endpoint":
                try:
                    url=urlsplit(value)
                    valid=url.scheme in {"http","https"} and bool(url.hostname) and bool(url.port is None or url.port>0)
                except ValueError: valid=False
        if not valid:
            if not repair: raise ValueError(key+" has an invalid type or value")
            value=default
        result[key]=value
    if result["queue_threshold"]>result["push_threshold"]:
        if not repair: raise ValueError("queue_threshold must not exceed push_threshold")
        for key in ("queue_threshold","push_threshold"): result[key]=defaults[key]
    return result
