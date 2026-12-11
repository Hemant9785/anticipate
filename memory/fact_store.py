"""
用户事实存储。

基于 JSON 文件存储用户提到的事实/实体信息。
"""

from harness.debug import recorder as debug
import json
from copy import deepcopy
from datetime import datetime
from typing import Any, Dict, List, Optional

from memory.json_storage import atomic_write_json, path_lock, store_access

from core.config import StorageConfig
from core.models import UserFact


class FactStore:
    """
    用户事实存储。

    使用 JSON 文件存储用户提到的事实信息，支持：
    - 添加/获取事实
    - 按实体名称查找和更新
    - 格式化为 Prompt 文本
    """

    def __init__(self, user_id: str, storage_config: StorageConfig):
        """
        初始化事实存储。

        Args:
            user_id: 用户 ID
            storage_config: 存储配置
        """
        self.user_id = user_id
        self.storage_config = storage_config
        self.file_path = storage_config.get_facts_path(user_id)
        self._facts: Dict[str, UserFact] = {}  # key: entity name (normalized)
        with path_lock(self.file_path):
            self._load()

    def _normalize_entity_name(self, name: str) -> str:
        """标准化实体名称（用于去重和查找）"""
        return name.strip().lower()

    def _load(self) -> None:
        """从文件加载事实"""
        self._facts = {}
        self._load_error = None
        if self.file_path.exists():
            try:
                with open(self.file_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    self._facts = {key: UserFact.from_dict(value)
                                   for key, value in data.get("facts", {}).items()}
            except (ValueError, KeyError, TypeError, AttributeError) as exc:
                self._load_error = exc

    def _save(self) -> None:
        """保存事实到文件"""
        if self._load_error is not None:
            raise ValueError("Cannot overwrite an unreadable facts file") from self._load_error
        data = {
            "user_id": self.user_id,
            "facts": {
                key: fact.to_dict()
                for key, fact in self._facts.items()
            },
            "last_updated": datetime.now().isoformat(),
        }
        atomic_write_json(self.file_path, data)

    @store_access
    @debug.record_step('FactStored', store='facts')
    def add_fact(self, fact: UserFact) -> None:
        """
        添加或更新事实。

        如果实体已存在，合并属性；否则添加新实体。

        Args:
            fact: 要添加的事实
        """
        key = self._normalize_entity_name(fact.entity)

        if key in self._facts:
            # 已存在：合并属性
            existing = self._facts[key]
            existing.merge_attributes(fact.attributes)
            from memory.lifecycle import combine_metadata
            existing.metadata = combine_metadata(existing.metadata, fact.metadata, merge=True)
            # 更新其他可能变化的字段
            if fact.relationship and not existing.relationship:
                existing.relationship = fact.relationship
            if fact.entity_type != "other" and existing.entity_type == "other":
                existing.entity_type = fact.entity_type
        else:
            # 新实体
            self._facts[key] = deepcopy(fact)

        self._save()

    @store_access
    @debug.record_step('FactsValidation', store='facts')
    def add_facts_from_extraction(
        self,
        facts_data: List[Dict[str, Any]],
        source_topic: str = "",
    ) -> int:
        """
        从 LLM 提取结果批量添加事实。

        Args:
            facts_data: LLM 提取的事实列表，每项包含:
                - entity: str
                - entity_type: str (可选)
                - attributes: Dict[str, str] (可选)
                - relationship: str (可选)
            source_topic: 来源话题

        Returns:
            添加的事实数量
        """
        count = 0
        for fact_dict in facts_data:
            if not isinstance(fact_dict, dict) or not isinstance(fact_dict.get("entity"), str):
                debug.note("Fact rejected", {"fact":fact_dict,"reason":"Fact must have a string entity"})
                continue
            entity = fact_dict["entity"].strip()
            if not entity:
                debug.note("Fact rejected", {"fact":fact_dict,"reason":"Empty entity"})
                continue

            fact = UserFact(
                entity=entity,
                entity_type=fact_dict.get("entity_type", "other"),
                attributes=fact_dict.get("attributes", {}),
                relationship=fact_dict.get("relationship", ""),
                source_topic=source_topic,
                metadata=UserFact.provenance(fact_dict),
            )
            self.add_fact(fact)
            count += 1

        return count

    @store_access
    def get_fact(self, entity: str) -> Optional[UserFact]:
        """
        获取指定实体的事实。

        Args:
            entity: 实体名称

        Returns:
            事实对象，或 None
        """
        key = self._normalize_entity_name(entity)
        return deepcopy(self._facts.get(key))

    @store_access
    def get_all_facts(self) -> List[UserFact]:
        """
        获取所有事实。

        Returns:
            所有事实列表
        """
        return deepcopy(list(self._facts.values()))

    @store_access
    def get_facts_by_type(self, entity_type: str) -> List[UserFact]:
        """
        按类型获取事实。

        Args:
            entity_type: 实体类型 (person/place/organization/event/other)

        Returns:
            指定类型的事实列表
        """
        return [
            fact for fact in self._facts.values()
            if fact.entity_type == entity_type
        ]

    @store_access
    def format_for_prompt(self) -> str:
        """
        格式化所有事实为 Prompt 文本。

        保留不同实体；名称或关系相似不足以证明是同一个人。

        Returns:
            格式化的事实文本
        """
        if not self._facts:
            return ""

        # Format stored identities without guessing aliases.
        facts_for_prompt = list(self._facts.values())
        if not facts_for_prompt:
            return ""

        lines = []

        # 按类型分组
        by_type: Dict[str, List[UserFact]] = {}
        for fact in facts_for_prompt:
            t = fact.entity_type
            if t not in by_type:
                by_type[t] = []
            by_type[t].append(fact)

        # 格式化输出
        type_labels = {
            "person": "People",
            "place": "Places",
            "organization": "Organizations",
            "event": "Events",
            "other": "Other",
        }

        for entity_type, facts in by_type.items():
            label = type_labels.get(entity_type, entity_type)
            lines.append(f"[{label}]")
            for fact in facts:
                lines.append(f"  - {fact.to_prompt_text()}")

        return "\n".join(lines)

    @store_access
    def exists(self) -> bool:
        """
        检查是否有存储的事实。

        Returns:
            是否有事实
        """
        return bool(self._facts)

    @store_access
    def clear(self) -> None:
        """清空所有事实"""
        self._facts = {}
        self._save()

    @store_access
    def remove_fact(self, entity: str) -> bool:
        """
        删除指定实体的事实。

        Args:
            entity: 实体名称

        Returns:
            是否成功删除
        """
        key = self._normalize_entity_name(entity)
        if key in self._facts:
            del self._facts[key]
            self._save()
            return True
        return False
