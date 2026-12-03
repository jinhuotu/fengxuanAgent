"""成果向量使用独立的 Qdrant 集合，复用文档的客户端和嵌入模型。"""
from collections.abc import Sequence

from qdrant_client import QdrantClient, models
from qdrant_client.http.exceptions import UnexpectedResponse

from app.core.config import get_settings
from app.core.plan import ARTIFACT_COLLECTION_SUFFIX
from app.models.plan import PlanArtifactChunk
from app.rag import vector_index
from app.rag.vector_index import UPSERT_BATCH, VectorHit


# 做什么：解析成果集合名称，并防止与文档集合重名
# 入参：无，从统一配置取集合名
# 返回：成果集合名；与文档集合重名时抛配置错误
def artifact_collection() -> str:
    settings = get_settings()
    name = settings.qdrant_artifact_collection or f"{settings.qdrant_collection}{ARTIFACT_COLLECTION_SUFFIX}"
    if name == settings.qdrant_collection:
        raise ValueError("成果向量集合不能与知识库向量集合重名")
    return name


# 做什么：创建成果集合，并允许另一并发请求先建好
# 入参：客户端和已校验的集合名
# 返回：无；创建后仍查不到集合时抛原始异常
def _create_artifact_collection(qdrant: QdrantClient, name: str) -> None:
    try:
        qdrant.create_collection(name, vectors_config=models.VectorParams(
            size=get_settings().embedding_dim, distance=models.Distance.COSINE,
        ))
    except UnexpectedResponse:
        # 首次写入可能同时建集合，只有确认集合已出现才继续。
        if not qdrant.collection_exists(name):
            raise


# 做什么：创建成果集合和用于过滤的归属索引
# 入参：可注入的 Qdrant 客户端
# 返回：无；创建或索引失败时抛原始异常
def ensure_artifact_collection(client: QdrantClient | None = None) -> None:
    qdrant = client or vector_index.get_client()
    name = artifact_collection()
    if not qdrant.collection_exists(name):
        _create_artifact_collection(qdrant, name)
    for field_name in ("owner_id", "artifact_id"):
        qdrant.create_payload_index(name, field_name=field_name, field_schema=models.PayloadSchemaType.INTEGER)


# 做什么：生成切片向量，按切片编号分批写入成果集合
# 入参：归属用户、成果编号、已提交的切片和可选客户端
# 返回：写入点数；模型或 Qdrant 故障时抛原始异常
def upsert_artifact_chunks(
    owner_id: int, artifact_id: int, chunk_rows: Sequence[PlanArtifactChunk], client: QdrantClient | None = None,
) -> int:
    if not chunk_rows:
        return 0
    qdrant = client or vector_index.get_client()
    name = artifact_collection()
    ensure_artifact_collection(qdrant)
    contents = [chunk.content for chunk in chunk_rows]
    vectors = vector_index.embed_passages(contents)
    points = [
        models.PointStruct(id=chunk.id, vector=vector, payload={
            "owner_id": owner_id, "artifact_id": artifact_id,
            "chunk_id": chunk.id, "chunk_index": chunk.chunk_index,
        })
        for chunk, vector in zip(chunk_rows, vectors, strict=True)
    ]
    for start in range(0, len(points), UPSERT_BATCH):
        qdrant.upsert(name, points=points[start:start + UPSERT_BATCH], wait=True)
    return len(points)


# 做什么：删除某成果所有向量
# 入参：成果编号和可选客户端
# 返回：无；集合不存在直接返回，Qdrant 异常向上抛出
def delete_artifact_vectors(artifact_id: int, client: QdrantClient | None = None) -> None:
    qdrant = client or vector_index.get_client()
    name = artifact_collection()
    if not qdrant.collection_exists(name):
        return
    selector = models.FilterSelector(filter=models.Filter(must=[
        models.FieldCondition(key="artifact_id", match=models.MatchValue(value=artifact_id)),
    ]))
    qdrant.delete(name, points_selector=selector, wait=True)


# 做什么：清理指定旧切片的点，保留并发请求写入的新点
# 入参：旧切片编号集合和可选客户端
# 返回：无；编号为空或集合不存在直接返回
def delete_artifact_chunk_vectors(chunk_ids: Sequence[int], client: QdrantClient | None = None) -> None:
    if not chunk_ids:
        return
    qdrant = client or vector_index.get_client()
    name = artifact_collection()
    if qdrant.collection_exists(name):
        qdrant.delete(name, points_selector=models.PointIdsList(points=list(chunk_ids)), wait=True)


# 做什么：按用户和计划成果编号收窄向量召回
# 入参：用户编号、问题向量、候选上限、成果编号序列和可选客户端
# 返回：切片编号和原始相似度；无成果编号或集合不存在时为空
def search_artifact_vectors(
    owner_id: int, query_vector: list[float], limit: int, artifact_ids: Sequence[int], client: QdrantClient | None = None,
) -> list[VectorHit]:
    if not artifact_ids:
        return []
    qdrant = client or vector_index.get_client()
    name = artifact_collection()
    if not qdrant.collection_exists(name):
        return []
    owner_filter = models.Filter(must=[
        models.FieldCondition(key="owner_id", match=models.MatchValue(value=owner_id)),
        models.FieldCondition(key="artifact_id", match=models.MatchAny(any=list(artifact_ids))),
    ])
    hits = qdrant.query_points(
        name, query=query_vector, limit=limit, with_payload=False, with_vectors=False, query_filter=owner_filter,
    ).points
    return [VectorHit(chunk_id=int(hit.id), score=float(hit.score)) for hit in hits]
