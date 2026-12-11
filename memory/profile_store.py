"""
用户画像存储。

基于 JSON 文件存储用户画像信息。
"""

from harness.debug import recorder as debug
import json
from copy import deepcopy
from datetime import datetime
from typing import Any, Dict, List, Optional

from memory.json_storage import atomic_write_json, path_lock, store_access

from core.config import StorageConfig
from core.models import (
    PROFILE_LIST_FIELDS, PROFILE_SCALAR_FIELDS, UserProfile,
    canonical_profile_text as _canonical_text,
)


def _entry_key(value: str) -> str:
    # Word order and synonyms carry meaning; only the model may consolidate them.
    return _canonical_text(value).casefold()


def _deduplicate(items: List[str]) -> List[str]:
    result, seen = [], set()
    for item in items:
        text = _canonical_text(item)
        key = _entry_key(text)
        if key and key not in seen:
            result.append(text)
            seen.add(key)
    return result


class ProfileStore:
    """
    用户画像存储。

    使用 JSON 文件存储用户画像，支持：
    - 创建/获取画像
    - 增量更新画像字段
    - 格式化为 Prompt 文本
    """

    def __init__(self, user_id: str, storage_config: StorageConfig):
        """
        初始化画像存储。

        Args:
            user_id: 用户 ID
            storage_config: 存储配置
        """
        self.user_id = user_id
        self.storage_config = storage_config
        self.file_path = storage_config.get_profile_path(user_id)
        self._profile: Optional[UserProfile] = None
        with path_lock(self.file_path):
            self._load()

    def _load(self) -> None:
        """从文件加载画像"""
        self._profile = None
        self._load_error = None
        if self.file_path.exists():
            try:
                with open(self.file_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    self._profile = UserProfile.from_dict(data)
                    for name in PROFILE_LIST_FIELDS:
                        setattr(self._profile, name, _deduplicate(getattr(self._profile, name)))
            except (ValueError, KeyError, TypeError, AttributeError) as exc:
                self._load_error = exc

    def _save(self) -> None:
        if self._load_error is not None:
            raise ValueError("Cannot overwrite an unreadable profile file") from self._load_error
        if self._profile:
            atomic_write_json(self.file_path, self._profile.to_dict())

    @store_access
    def get(self) -> UserProfile:
        """
        获取用户画像。

        如果画像不存在，创建一个空画像。

        Returns:
            用户画像
        """
        if not self._profile:
            self._profile = UserProfile(user_id=self.user_id)
            self._save()
        return self._profile

    @store_access
    @debug.record_step('ProfileSave', store='profile')
    def save(self, profile: UserProfile) -> None:
        """
        保存用户画像。

        Args:
            profile: 要保存的画像
        """
        for name in PROFILE_SCALAR_FIELDS:
            if not isinstance(getattr(profile, name), str):
                raise ValueError(f"{name} must be a string")
        for name in PROFILE_LIST_FIELDS:
            value = getattr(profile, name)
            if not isinstance(value, list) or any(not isinstance(item, str) or not item.strip() for item in value):
                raise ValueError(f"{name} must contain only nonempty strings")
        self._profile = deepcopy(profile)
        for name in PROFILE_LIST_FIELDS:
            setattr(self._profile, name, _deduplicate(getattr(self._profile, name)))
        self._profile.updated_at = datetime.now().isoformat()
        self._save()

    @staticmethod
    def _validate_values(updates: Dict[str, Any]) -> List[tuple]:
        """Keep valid fields/entries from extractor output; never persist malformed data."""
        if not isinstance(updates, dict):
            raise ValueError("Profile updates must be an object")
        operations = []
        for name, raw in updates.items():
            if name not in PROFILE_SCALAR_FIELDS + PROFILE_LIST_FIELDS:
                debug.note("Profile field rejected", {"field":name,"value":raw,"reason":"Unknown profile field"})
                continue
            if isinstance(raw, list) and any(isinstance(item, dict) and "op" in item for item in raw):
                for item in raw:
                    if isinstance(item, dict) or isinstance(item, str):
                        operations.extend(ProfileStore._validate_values({name: item}))
                    else:debug.note("Profile field rejected", {"field":name,"value":item,"reason":"Operation must be an object or string"})
                continue
            is_list = name in PROFILE_LIST_FIELDS
            explicit = isinstance(raw, dict)
            change = dict(raw) if explicit else {"op": "append" if is_list else "replace", "value": raw}
            if not explicit and (raw is None or raw == "" or raw == []):
                debug.note("Profile field ignored", {"field":name,"reason":"Legacy empty value means no change"})
                continue  # Legacy empty values still mean no change.
            if set(change) - {"op", "value", "confidence", "source"}:
                debug.note("Profile field rejected", {"field":name,"value":raw,"reason":"Unknown operation fields"})
                continue
            op = change.get("op")
            if not isinstance(op, str) or op not in {"append", "replace", "remove", "clear"} or (op == "append" and not is_list):
                debug.note("Profile field rejected", {"field":name,"value":raw,"reason":"Unsupported operation for this field"})
                continue
            if "confidence" in change or "source" in change:
                if change.get("confidence") not in ("confirmed", "inferred") or not isinstance(change.get("source"), str) or not change["source"].strip():
                    debug.note("Profile field rejected", {"field":name,"value":raw,"reason":"Invalid confidence or missing evidence source"})
                    continue
            value = change.get("value")
            if op == "clear":
                if value is not None:
                    debug.note("Profile field rejected", {"field":name,"value":raw,"reason":"Clear requires a null value"})
                    continue
            elif is_list:
                if isinstance(value, str):
                    value = [value]  # Existing callers may append a single string.
                if not isinstance(value, list):
                    debug.note("Profile field rejected", {"field":name,"value":raw,"reason":"Expected a string or list"})
                    continue
                cleaned = _deduplicate([item for item in value if isinstance(item, str) and item.strip()])
                if value and not cleaned:
                    debug.note("Profile field rejected", {"field":name,"value":raw,"reason":"No valid nonempty strings"})
                    continue  # An invalid replacement must not accidentally clear a field.
                value = cleaned
            elif not isinstance(value, str):
                debug.note("Profile field rejected", {"field":name,"value":raw,"reason":"Expected a string"})
                continue
            elif op == "remove" and not value.strip():
                debug.note("Profile field rejected", {"field":name,"value":raw,"reason":"Cannot remove an empty value"})
                continue
            else:
                value = value.strip()
            operations.append((name, {**change, "value": value}))
        return operations

    @store_access
    @debug.record_step('ProfileWrite', store='profile')
    def update(self, updates: Dict[str, Any]) -> UserProfile:
        """Legacy strings/lists append or set; field objects support append/replace/remove/clear.

        Example: {"goals": {"op": "remove", "value": ["old goal"]}}.
        Extractors also provide confidence (confirmed/inferred) and source (user evidence).
        """
        operations = self._validate_values(updates)
        if not operations:
            return self.get()
        profile = deepcopy(self.get())
        for name, change in operations:
            op, value = change["op"], change["value"]
            is_list = name in PROFILE_LIST_FIELDS
            current = getattr(profile, name)
            old_values = current if is_list else [current]
            records = profile.profile_evidence.get(name, [])
            records = [r for r in records if isinstance(r, dict) and isinstance(r.get("value"), str)] if isinstance(records, list) else []
            if change.get("confidence") == "inferred" and op != "append":
                # Values without evidence are legacy confirmed information.
                inferred_keys = {_entry_key(r["value"]) for r in records if r.get("confidence") == "inferred"}
                confirmed_keys = {_entry_key(v) for v in old_values if v} - inferred_keys
                replacement_keys = {_entry_key(v) for v in value} if is_list and op == "replace" else set()
                protected = bool(confirmed_keys - replacement_keys) if is_list else bool(confirmed_keys)
                if op != "replace" or protected:
                    debug.note("Profile write rejected", {"field":name,"change":change,"reason":"Inferred update cannot erase confirmed evidence"})
                    continue
            if is_list:
                current = _deduplicate(current)
                if op == "append":
                    new_value = _deduplicate(current + value)
                elif op == "replace":
                    new_value = value
                elif op == "remove":
                    removed = {_entry_key(item) for item in value}
                    new_value = [item for item in current if _entry_key(item) not in removed]
                else:
                    new_value = []
            else:
                new_value = "" if op == "clear" or (op == "remove" and _entry_key(current) == _entry_key(value)) else (value if op == "replace" else current)
            setattr(profile, name, new_value)
            retained = {_entry_key(item) for item in (new_value if is_list else [new_value]) if item}
            records = [r for r in records if _entry_key(r["value"]) in retained]
            if op in {"append", "replace"}:
                for item in (value if is_list else [value]):
                    matching = [r for r in records if _entry_key(r["value"]) == _entry_key(item)]
                    already_confirmed = any(r.get("confidence") == "confirmed" for r in matching) or (not matching and _entry_key(item) in {_entry_key(v) for v in old_values if v})
                    if change.get("confidence") == "inferred" and already_confirmed:
                        continue
                    # A legacy duplicate must not erase evidence already retained.
                    if "confidence" not in change and matching:
                        continue
                    records = [r for r in records if _entry_key(r["value"]) != _entry_key(item)]
                    if "confidence" in change and item:
                        canonical = next(v for v in (new_value if is_list else [new_value]) if _entry_key(v) == _entry_key(item))
                        records.append({"value": canonical, "confidence": change["confidence"], "source": change["source"]})
            if records:
                profile.profile_evidence[name] = records
            else:
                profile.profile_evidence.pop(name, None)
        profile.updated_at = datetime.now().isoformat()
        self._profile = profile
        self._save()
        return profile

    def add_interest(self, interest: str) -> None:
        """
        添加兴趣。

        Args:
            interest: 兴趣描述
        """
        if interest:
            self.update({"interests": [interest]})

    def add_goal(self, goal: str) -> None:
        """
        添加目标。

        Args:
            goal: 目标描述
        """
        if goal:
            self.update({"goals": [goal]})

    def add_trait(self, trait: str) -> None:
        """
        添加特点。

        Args:
            trait: 特点描述
        """
        if trait:
            self.update({"traits": [trait]})

    def add_challenge(self, challenge: str) -> None:
        """
        添加挑战。

        Args:
            challenge: 挑战描述
        """
        if challenge:
            self.update({"challenges": [challenge]})

    def add_research_topic(self, topic: str) -> None:
        """
        添加调研主题到历史记录。

        Args:
            topic: 调研主题
        """
        if topic:
            self.update({"research_history": [topic]})

    def get_research_history(self) -> List[str]:
        """
        获取调研历史主题列表。

        Returns:
            调研历史主题列表
        """
        profile = self.get()
        return profile.research_history

    @store_access
    def exists(self) -> bool:
        """
        检查画像是否存在且有内容。

        Returns:
            画像是否有实际内容
        """
        if not self._profile:
            return False

        return bool(
            self._profile.role
            or self._profile.interests
            or self._profile.goals
            or self._profile.traits
            or self._profile.challenges
        )

    def format_for_prompt(self) -> str:
        """
        格式化画像为 Prompt 文本。

        Returns:
            格式化的画像文本
        """
        profile = self.get()
        return profile.to_prompt_text()

    @store_access
    def clear(self) -> None:
        """清空画像"""
        self._profile = UserProfile(user_id=self.user_id)
        self._save()

    def get_interests(self) -> List[str]:
        """
        获取用户兴趣列表。

        Returns:
            兴趣列表
        """
        profile = self.get()
        return profile.interests

    def get_goals(self) -> List[str]:
        """
        获取用户目标列表。

        Returns:
            目标列表
        """
        profile = self.get()
        return profile.goals
