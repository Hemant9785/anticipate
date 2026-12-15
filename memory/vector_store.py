"""
ChromaDB 向量存储。

提供基于 ChromaDB 的向量存储功能，支持三种类型的集合：
- knowledge: 知识库
- conversations: 对话摘要
- preferences: 用户偏好
"""

from harness.debug import recorder as debug
import uuid
import json
from datetime import datetime
from typing import Any, Dict, List, Optional

import chromadb
from chromadb.config import Settings as ChromaSettings

from core.config import StorageConfig


class VectorStore:
    """
    ChromaDB 向量存储。

    使用 ChromaDB 的默认 embedding 函数 (sentence-transformers)。
    支持知识库、对话记录、用户偏好三种类型的向量存储。
    """

    def __init__(self, user_id: str, storage_config: StorageConfig, embedding_function=None):
        """
        初始化向量存储。

        Args:
            user_id: 用户 ID
            storage_config: 存储配置
        """
        self.user_id = user_id
        self.storage_config = storage_config
        self.persist_dir = str(storage_config.get_vector_db_path(user_id))

        # 初始化 ChromaDB 客户端
        self.client = chromadb.PersistentClient(
            path=self.persist_dir,
            settings=ChromaSettings(anonymized_telemetry=False),
        )

        identity = getattr(embedding_function, "memory_identity", None)
        if identity:
            self._open_embedding_space(identity, embedding_function)
            return

        # 创建/获取集合
        collection_options = {"embedding_function": embedding_function} if embedding_function else {}
        self._knowledge = self.client.get_or_create_collection(
            name="knowledge",
            metadata={"description": "知识库存储"},
            **collection_options,
        )

        self._conversations = self.client.get_or_create_collection(
            name="conversations",
            metadata={"description": "对话记录存储"},
            **collection_options,
        )

        self._preferences = self.client.get_or_create_collection(
            name="preferences",
            metadata={"description": "用户偏好存储"},
            **collection_options,
        )

    def _open_embedding_space(self, identity, embedding_function):
        """Re-embed copies on a model change; retain every previous collection.

        Legacy collections have unknown embedding provenance. Read their documents
        without querying them, then publish a new space only after all copies succeed.
        """
        from pathlib import Path
        from memory.json_storage import atomic_write_json, path_lock
        manifest = Path(self.persist_dir) / "embedding_space.json"
        kinds = ("knowledge", "conversations", "preferences")
        with path_lock(manifest):
            active = json.loads(manifest.read_text(encoding="utf-8")) if manifest.exists() else {}
            if active.get("identity") == identity:
                for kind in kinds:
                    setattr(self, "_" + kind, self.client.get_collection(
                        name=active["collections"][kind], embedding_function=embedding_function))
                return
            names = {kind: kind + "_" + uuid.uuid4().hex for kind in kinds}
            for kind in kinds:
                target = self.client.get_or_create_collection(name=names[kind], embedding_function=embedding_function)
                source_name = active.get("collections", {}).get(kind, kind)
                # get_or_create also handles a brand new store with no legacy space.
                source = self.client.get_or_create_collection(name=source_name)
                records = source.get(include=["documents", "metadatas"])
                for offset in range(0, len(records["ids"]), 100):
                    end = offset + 100
                    target.upsert(ids=records["ids"][offset:end], documents=records["documents"][offset:end],
                                  metadatas=[meta or {"type":kind} for meta in records["metadatas"][offset:end]])
                setattr(self, "_" + kind, target)
            atomic_write_json(manifest, {"identity":identity,"collections":names})

    def context_records(self, collection: str) -> List[Dict[str, Any]]:
        """Read complete candidates without embedding a query."""
        data = getattr(self, "_" + collection).get(include=["documents", "metadatas"])
        return [{"id": ident, "content": content, "metadata": meta or {}}
                for ident, content, meta in zip(data["ids"], data["documents"], data["metadatas"])]

    def rank_context(self, query: str, contents: List[str], with_scores=False):
        """Cosine rank with the same embedding function as the memory collections."""
        import math
        # Reuse embeddings of unchanged records across turns; discard stale entries.
        embed = self._knowledge._embedding_function
        previous = getattr(self, "_context_embeddings", {})
        missing = list(dict.fromkeys(text for text in contents if text not in previous))
        vectors = embed(input=[query] + missing)
        if len(vectors) != len(missing) + 1:
            raise ValueError("Incomplete context embeddings")
        cached = {text: previous[text] for text in contents if text in previous}
        cached.update(zip(missing, vectors[1:]))
        target = vectors[0]
        def unit(vector):
            length = math.sqrt(sum(float(x) ** 2 for x in vector))
            if not math.isfinite(length) or length == 0:
                raise ValueError("Invalid context embedding")
            return [float(x) / length for x in vector]
        target = unit(target)
        scores = []
        normalized = {}
        for text in contents:
            vector = unit(cached[text])
            if len(vector) != len(target):
                raise ValueError("Inconsistent context embedding dimensions")
            normalized[text] = vector
            scores.append(sum(a * b for a, b in zip(target, vector)))
        self._context_embeddings = cached
        self._context_vectors = normalized
        order = sorted(range(len(contents)), key=lambda i: -scores[i])
        return [(i, scores[i]) for i in order] if with_scores else order

    def context_similarity(self, first: str, second: str) -> float:
        """Compare already ranked records without another embedding request."""
        vectors = self._context_vectors
        return sum(a * b for a, b in zip(vectors[first], vectors[second]))

    # ==================== 查询方法 ====================

    def search_knowledge(
        self,
        query: str,
        n_results: int = 5,
        topic_filter: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """
        搜索知识库。

        Args:
            query: 搜索查询
            n_results: 返回结果数量
            topic_filter: 可选的话题过滤

        Returns:
            匹配的知识列表，每项包含 content, metadata, distance
        """
        if self._knowledge.count() == 0:
            return []

        where_filter = None
        if topic_filter:
            where_filter = {"topic": topic_filter}

        results = self._knowledge.query(
            query_texts=[query],
            n_results=min(n_results, self._knowledge.count()),
            where=where_filter,
        )

        return self._format_results(results)

    def search_conversations(
        self,
        query: str,
        n_results: int = 5,
    ) -> List[Dict[str, Any]]:
        """
        搜索对话记录。

        Args:
            query: 搜索查询
            n_results: 返回结果数量

        Returns:
            匹配的对话列表
        """
        if self._conversations.count() == 0:
            return []

        results = self._conversations.query(
            query_texts=[query],
            n_results=min(n_results, self._conversations.count()),
        )

        return self._format_results(results)

    def search_preferences(
        self,
        query: str,
        n_results: int = 5,
    ) -> List[Dict[str, Any]]:
        """
        搜索用户偏好。

        Args:
            query: 搜索查询
            n_results: 返回结果数量

        Returns:
            匹配的偏好列表
        """
        if self._preferences.count() == 0:
            return []

        results = self._preferences.query(
            query_texts=[query],
            n_results=min(n_results, self._preferences.count()),
        )

        return self._format_results(results)

    def get_knowledge_by_id(self, doc_id: str) -> Optional[Dict[str, Any]]:
        """
        根据 ID 获取知识条目。

        Args:
            doc_id: 文档 ID

        Returns:
            知识条目，或 None
        """
        try:
            results = self._knowledge.get(ids=[doc_id])
            if results and results.get("documents"):
                return {
                    "id": doc_id,
                    "content": results["documents"][0],
                    "metadata": results.get("metadatas", [{}])[0],
                }
        except Exception:
            pass
        return None

    # ==================== 写入方法 (仅供 MemoryUpdateAgent 调用) ====================

    @debug.record_step('KnowledgeWrite', store='knowledge')
    def add_knowledge(
        self,
        doc_id: str,
        content: str,
        metadata: Dict[str, Any],
    ) -> None:
        """
        添加知识到知识库。

        Args:
            doc_id: 文档 ID
            content: 文档内容 (用于 embedding)
            metadata: 元数据
        """
        # 过滤 metadata，只保留标量类型
        filtered_metadata = self._filter_metadata(metadata)
        filtered_metadata["timestamp"] = datetime.now().isoformat()
        filtered_metadata["type"] = "knowledge"

        self._knowledge.add(
            ids=[doc_id],
            documents=[content],
            metadatas=[filtered_metadata],
        )

    @debug.record_step('ConversationIndexWrite', store='conversations')
    def add_conversation(
        self,
        doc_id: str,
        content: str,
        metadata: Dict[str, Any],
    ) -> None:
        """
        添加对话记录。

        Args:
            doc_id: 文档 ID
            content: 对话摘要内容
            metadata: 元数据
        """
        filtered_metadata = self._filter_metadata(metadata)
        filtered_metadata["timestamp"] = datetime.now().isoformat()
        filtered_metadata["type"] = "conversation"

        self._conversations.add(
            ids=[doc_id],
            documents=[content],
            metadatas=[filtered_metadata],
        )

    def refresh_conversation(self, topic: str, content: str, metadata: Dict[str, Any]) -> None:
        """Replace a topic's derived index only after its new embedding succeeds.

        Old UUID-based vectors remain readable until that topic is next saved.
        """
        doc_id = "conversation_" + str(uuid.uuid5(uuid.NAMESPACE_URL, topic))
        self.update(doc_id, content, {**metadata, "topic": topic, "type": "conversation"}, "conversations")
        old = self._conversations.get(where={"topic": topic}, include=["metadatas"])
        obsolete = [ident for ident in old["ids"] if ident != doc_id]
        if obsolete:
            self._conversations.delete(ids=obsolete)

    @debug.record_step('PreferenceWrite', store='profile')
    def add_preference(
        self,
        doc_id: str,
        content: str,
        metadata: Dict[str, Any],
    ) -> None:
        """
        添加用户偏好。

        Args:
            doc_id: 文档 ID
            content: 偏好描述
            metadata: 元数据
        """
        filtered_metadata = self._filter_metadata(metadata)
        filtered_metadata["timestamp"] = datetime.now().isoformat()
        filtered_metadata["type"] = "preference"

        self._preferences.add(
            ids=[doc_id],
            documents=[content],
            metadatas=[filtered_metadata],
        )

    @debug.record_step("MemoryDelete")
    def delete(self, doc_id: str, collection: str) -> bool:
        """
        从指定集合中删除文档。

        Args:
            doc_id: 文档 ID
            collection: 集合名称 ("knowledge" | "conversations" | "preferences")

        Returns:
            是否删除成功
        """
        try:
            col = self._get_collection(collection)
            if col:
                col.delete(ids=[doc_id])
                debug.handoff(debug.current_step.get(), "output", "store:"+collection, {"deleted":doc_id})
                return True
        except Exception:
            pass
        return False

    @debug.record_step('KnowledgeUpdate', store='knowledge')
    def update(
        self,
        doc_id: str,
        content: str,
        metadata: Dict[str, Any],
        collection: str,
    ) -> bool:
        """
        更新文档。

        Use Chroma upsert so embedding failure leaves the existing document intact.

        Args:
            doc_id: 文档 ID
            content: 新内容
            metadata: 新元数据
            collection: 集合名称

        Returns:
            是否更新成功
        """
        col = self._get_collection(collection)
        if col is None:
            raise ValueError(f"Unknown collection: {collection}")
        filtered_metadata = self._filter_metadata(metadata)
        filtered_metadata["timestamp"] = datetime.now().isoformat()
        filtered_metadata["updated"] = True
        col.upsert(ids=[doc_id], documents=[content], metadatas=[filtered_metadata])
        return True

    # ==================== 统计方法 ====================

    def get_stats(self) -> Dict[str, int]:
        """
        获取各集合的文档数量统计。

        Returns:
            各集合的文档数量
        """
        return {
            "knowledge": self._knowledge.count(),
            "conversations": self._conversations.count(),
            "preferences": self._preferences.count(),
        }

    # ==================== 私有方法 ====================

    def _get_collection(self, name: str):
        """根据名称获取集合"""
        if name == "knowledge":
            return self._knowledge
        elif name == "conversations":
            return self._conversations
        elif name == "preferences":
            return self._preferences
        return None

    def _filter_metadata(self, metadata: Dict[str, Any]) -> Dict[str, Any]:
        """
        过滤 metadata，只保留 ChromaDB 支持的标量类型。

        Args:
            metadata: 原始元数据

        Returns:
            过滤后的元数据
        """
        filtered = {}
        for key, value in metadata.items():
            if isinstance(value, (str, int, float, bool)):
                # 限制字符串长度以避免 ChromaDB 限制
                if isinstance(value, str) and len(value) > 10000:
                    filtered[key] = debug.truncate(value, "Knowledge metadata: "+key, stop=10000)
                    filtered[f"{key}_truncated"] = True
                else:
                    filtered[key] = value
        return filtered

    def _format_results(self, results: Dict) -> List[Dict[str, Any]]:
        """
        格式化 ChromaDB 查询结果。

        Args:
            results: ChromaDB 原始查询结果

        Returns:
            格式化后的结果列表
        """
        formatted = []
        if results and results.get("documents"):
            docs = results["documents"][0] if results["documents"] else []
            ids = results["ids"][0] if results.get("ids") else []
            metas = results["metadatas"][0] if results.get("metadatas") else []
            distances = results["distances"][0] if results.get("distances") else []

            for i, doc in enumerate(docs):
                formatted.append({
                    "id": ids[i] if i < len(ids) else None,
                    "content": doc,
                    "metadata": metas[i] if i < len(metas) else {},
                    "distance": distances[i] if i < len(distances) else None,
                })

        return formatted
