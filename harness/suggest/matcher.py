"""Fast embedding-only capability suggestions. No tools or LLMs are invoked."""
import json
import math
import re
import uuid
from pathlib import Path

from harness.clock import phone_clock

import hashlib

from .catalog import catalog_hash, combo_texts, load_catalog
from .embed import cosine


NEUTRAL = "_neutral"
TRIGGERS = {"email_trigger", "message_trigger"}

DEFAULTS = {
    "nearest_examples": 15,
    "top_k": 4,
    "min_sim": 0.55,
    "margin": 0.02,
    "cue_bonus": 0.05,
    "max_cue_bonus": 0.10,
    "show_threshold": 0.50,
}

# Anchor verbs to a request, not a past-tense mention or the noun "schedule".
_WRITE = re.compile(
    r"(?:^|[.!?;]\s*|\band\s+)(?:please\s+)?"
    r"(?:(?:can|could|would|will)\s+you\s+|i\s+(?:want|need)\s+(?:you\s+)?to\s+)?"
    r"(?:please\s+)?(?:add|create|set|delete|remove|send|save|schedule|cancel|"
    r"write|update|edit|move|reschedule|text|wake\s+me|turn\s+(?:on|off)|remind\s+me\s+to)\b",
    re.I,
)
# A question or lookup request about the user's own data is already a use of that tool.
_ASK = re.compile(r"(?:^|[.!?;]\s*)(?:please\s+)?(?:what|when|where|who|which|how many|how much|do i|did|does|is|are|am i|have i|any|show|list|check|find|tell me|can you (?:tell|show|check|find))\b", re.I)
_WATCH = re.compile(r"\b(?:whenever|when|let me know|notify me|alert me|every time|keep me posted|tell me if|watch|monitor|keep an eye|follow)\b", re.I)
_SUBJECT = re.compile(r"\b(?:from|about|subject|sender|topic|mentioning)\s+\w+|\bwhen\s+\w+\s+(?:texts|emails|messages)\b", re.I)


def _phrase_in(phrase, message):
    return re.search(r"(?<!\w)" + re.escape(phrase) + r"(?!\w)", message) is not None


def _valid_vectors(vectors, count):
    return (isinstance(vectors, list) and len(vectors) == count
            and (not vectors or (isinstance(vectors[0], list) and len(vectors[0]) > 0))
            and all(isinstance(v, list) and len(v) == len(vectors[0])
                    and all(type(n) in {int, float} and math.isfinite(n) for n in v) for v in vectors))


class VectorIndex:
    """Minimal in-memory index; replace this boundary to use another backend."""
    def __init__(self, capability_ids, vectors):
        self.entries = list(zip(capability_ids, vectors))

    def nearest(self, vector, limit):
        return sorted(((capability_id, cosine(vector, example)) for capability_id, example in self.entries),
                      key=lambda hit: hit[1], reverse=True)[:limit]


class CapabilityMatcher:
    def __init__(self, embed_fn, catalog=None, cache_path=None, config=None, neutral=None):
        self.embed_fn = embed_fn
        self.catalog = load_catalog() if catalog is None else catalog
        self.cache_path = Path(cache_path) if cache_path is not None else None
        self.config = {**DEFAULTS, **(config or {})}
        # Default chit-chat anchors only accompany the real catalog; a custom catalog opts in via `neutral`.
        self.neutral = list(neutral) if neutral is not None else (self._load_neutral() if catalog is None else [])
        self.index = None
        self._hash = None

    @staticmethod
    def _load_neutral():
        """Plain-conversation anchors: when the nearest example is chit-chat, stay silent."""
        try:
            data = json.loads((Path(__file__).parent / "neutral.json").read_text(encoding="utf-8"))
            return [x for x in data if isinstance(x, str) and x.strip()]
        except (OSError, ValueError):
            return []

    def build_index(self):
        digest = catalog_hash(self.catalog)
        if self.neutral:  # chit-chat anchors are part of the cached vectors
            digest = hashlib.sha256((digest + "|" + chr(10).join(self.neutral)).encode("utf-8")).hexdigest()
        if self.index is not None and self._hash == digest:
            return
        # Hashes ignore catalog ordering, so cached vector ordering must too.
        examples = [(item["id"], text) for item in sorted(self.catalog, key=lambda item: item["id"])
                    for text in item["examples"]] + [(NEUTRAL, text) for text in self.neutral]
        vectors = None
        if self.cache_path is not None:
            try:
                saved = json.loads(self.cache_path.read_text(encoding="utf-8"))
                if saved.get("version") == 1 and saved.get("catalog_hash") == digest and _valid_vectors(saved.get("vectors"), len(examples)):
                    vectors = saved["vectors"]
            except (OSError, ValueError, AttributeError):
                pass
        if vectors is None:
            vectors = self.embed_fn([text for _, text in examples], "document") if examples else []
            if not _valid_vectors(vectors, len(examples)):
                raise ValueError("Invalid document embeddings")
            if self.cache_path is not None:
                # A missing/unwritable cache must not stop suggestions. Replace atomically.
                temporary = self.cache_path.with_name(self.cache_path.name + "." + uuid.uuid4().hex + ".tmp")
                try:
                    self.cache_path.parent.mkdir(parents=True, exist_ok=True)
                    temporary.write_text(json.dumps({"version": 1, "catalog_hash": digest, "vectors": vectors}), encoding="utf-8")
                    temporary.replace(self.cache_path)
                except OSError:
                    pass
                finally:
                    try:
                        temporary.unlink(missing_ok=True)
                    except OSError:
                        pass
        self.index = VectorIndex([capability_id for capability_id, _ in examples], vectors)
        self._hash = digest

    def embed_query(self, message):
        vectors = self.embed_fn([message], "query")
        if not _valid_vectors(vectors, 1):
            raise ValueError("Invalid query embedding")
        return vectors[0]

    def match(self, message, vector=None, gates=None, now=None):
        self.build_index()
        vector = self.embed_query(message) if vector is None else vector
        lowered = " ".join(message.casefold().split())
        by_id = {item["id"]: item for item in self.catalog}
        scores = {}
        for capability_id, similarity in self.index.nearest(vector, self.config["nearest_examples"]):
            scores[capability_id] = max(scores.get(capability_id, -1.0), similarity)
        neutral_score = scores.pop(NEUTRAL, -1.0)
        best_capability = max(scores.values(), default=-1.0)
        neutral_wins = neutral_score >= best_capability
        ranked = []
        for capability_id, similarity in scores.items():
            hits = [cue for cue in by_id[capability_id]["cues"] if _phrase_in(cue, lowered)]
            hits += [pat for pat in by_id[capability_id].get("cue_patterns", []) if re.search(pat, lowered)]
            score = similarity + min(self.config["max_cue_bonus"], len(hits) * self.config["cue_bonus"])
            # Explicit schedule/trigger wording is evidence on its own: a connector (cron, email/message
            # trigger) with a cue hit is not dropped for a weak semantic score.
            explicit = bool(hits) and by_id[capability_id]["role"] == "connector"
            if score >= self.config["min_sim"] or explicit:
                ranked.append({"id": capability_id, "score": max(score, self.config["min_sim"]) if explicit else score,
                               "cue_hits": hits})
        ranked.sort(key=lambda hit: (-hit["score"], hit["id"]))
        keep = ranked[:self.config["top_k"]]
        ranked = keep + [hit for hit in ranked[self.config["top_k"]:] if hit["cue_hits"] and by_id[hit["id"]]["role"] == "connector"]
        primaries = [hit for hit in ranked if by_id[hit["id"]]["role"] == "primary"]
        top_primary = primaries[0]["id"] if primaries else None
        imperative = bool(_WRITE.search(lowered))
        # Include explicit tool names/cues even if retrieval truncated that capability.
        asking = bool(_ASK.search(lowered)) and not imperative
        engaged = imperative or asking
        direct_use = sorted(item["id"] for item in self.catalog if engaged and item["kind"] == "tool"
                            and (scores.get(item["id"], -1.0) >= self.config["min_sim"]
                                 or _phrase_in(item["name"].casefold(), lowered)
                                 or any(_phrase_in(cue, lowered) for cue in item["cues"])))
        # "Check my calendar every morning" asks to SCHEDULE a use, so the question form is not a plain use.
        scheduled = any(hit["cue_hits"] for hit in ranked if by_id[hit["id"]]["role"] == "connector" and hit["id"] not in TRIGGERS)
        familiarity = getattr(gates, "familiarity", None)
        allowed = getattr(gates, "allowed", None)
        eligible = []
        # Margin compares alternatives of the same role. A connector complements a
        # primary; it must not compete against that primary's retrieval score.
        for role in ("primary", "connector"):
            group = [hit for hit in ranked if by_id[hit["id"]]["role"] == role]
            if role == "primary" and len(group) > 1 and group[0]["score"] - group[1]["score"] < self.config["margin"]:
                continue
            for hit in group:
                if hit["id"] in direct_use and (imperative or not scheduled):
                    continue
                if neutral_wins and not hit["cue_hits"]:
                    continue
                if role == "connector" and not (hit["cue_hits"] or (hit["id"] in TRIGGERS and _SUBJECT.search(lowered))):
                    continue
                usage = familiarity(hit["id"]) if callable(familiarity) else 0.0
                final = hit["score"] * (1 - max(0.0, min(1.0, usage)))
                if final >= self.config["show_threshold"]:
                    eligible.append({**hit, "score": final})
        eligible.sort(key=lambda hit: (-hit["score"], hit["id"]))
        primaries = [hit for hit in eligible if by_id[hit["id"]]["role"] == "primary"]
        connectors = [hit for hit in eligible if by_id[hit["id"]]["role"] == "connector"]
        selections = []
        # A trigger (email/message) is its own suggestion, never a partner of a phone-app primary.
        triggers = [hit for hit in connectors if hit["id"] in TRIGGERS and (hit["cue_hits"] or (_SUBJECT.search(lowered) and _WATCH.search(lowered)))]
        triggers.sort(key=lambda hit: (not hit["cue_hits"], -hit["score"], hit["id"]))
        crons = [hit for hit in connectors if hit["id"] not in TRIGGERS and hit["cue_hits"]]
        solid = primaries
        if triggers:
            selections = [(triggers[0],)]
        elif crons and solid:
            selections = [(solid[0], crons[0])]
        else:
            # A capability the user already has (e.g. web search) is only worth mentioning as an automation partner.
            # Only the best match is ever suggested; a lower-ranked capability must not take its place.
            selections = [(hit,) for hit in primaries[:1] if by_id[hit["id"]].get("suggest_alone", True)]
        suggestions = []
        turn_id = uuid.uuid4().hex
        created_at = phone_clock.iso() if now is None else (now if isinstance(now, str) else now.isoformat())
        for selection in selections:
            ids = sorted(hit["id"] for hit in selection)
            key = "+".join(ids)
            if callable(allowed) and not allowed(key):
                continue
            primary = next((by_id[hit["id"]] for hit in selection if by_id[hit["id"]]["role"] == "primary"), None)
            connector = next((by_id[hit["id"]] for hit in selection if by_id[hit["id"]]["role"] == "connector"), None)
            if primary and connector:
                title, reason = combo_texts(primary, connector)
            else:
                template = connector or primary
                context = {"name": template["name"], "capability": template["name"], "primary": template["name"],
                           "connector": template["name"], "description": template["description"]}
                title, reason = template["title_template"].format(**context), template["reason_template"].format(**context)
            suggestions.append({"id": uuid.uuid4().hex, "key": key, "capabilities": ids,
                                "title": title, "reason": reason,
                                "confidence": min(1.0, max(0.0, min(hit["score"] for hit in selection))),
                                "source": "match", "turn_id": turn_id, "created_at": created_at})
        return {"vector": vector, "ranked": ranked, "direct_use": direct_use, "suggestions": suggestions,
                "top_primary": top_primary, "is_read": bool(top_primary and by_id[top_primary]["read_type"] and not imperative)}
