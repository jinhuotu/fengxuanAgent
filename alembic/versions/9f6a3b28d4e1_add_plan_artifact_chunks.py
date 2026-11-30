"""新增可向量检索的成果切片。"""
from alembic import op
import sqlalchemy as sa

revision = "9f6a3b28d4e1"
down_revision = "c4e8a17d6b92"
branch_labels = None
depends_on = None

TABLE_NAME = "plan_artifact_chunks"
OWNER_INDEX = "idx_plan_artifact_chunks_owner"
CHUNK_UNIQUE = "uk_plan_artifact_chunks"
HEADING_LENGTH = 255
IS_NOT_DELETED = "0"
IDENTIFIER_TYPE = sa.BigInteger().with_variant(sa.Integer(), "sqlite")
FLAG_TYPE = sa.SmallInteger().with_variant(sa.Integer(), "sqlite")


# 做什么：创建成果切片表和归属查询索引
# 入参：无，使用当前迁移连接
# 返回：无；DDL 失败时由 Alembic 报错
def upgrade() -> None:
    op.create_table(
        TABLE_NAME,
        sa.Column("id", IDENTIFIER_TYPE, primary_key=True, autoincrement=True, comment="切片编号，自增"),
        sa.Column("artifact_id", sa.BigInteger(), nullable=False, comment="所属成果编号"),
        sa.Column("owner_id", sa.BigInteger(), nullable=False, comment="归属用户编号，由服务校验，不建物理外键"),
        sa.Column("chunk_index", sa.Integer(), nullable=False, comment="成果内切片序号，从零开始"),
        sa.Column("heading_path", sa.String(HEADING_LENGTH), nullable=False, comment="成果标题与段落路径"),
        sa.Column("content", sa.Text(), nullable=False, comment="切片正文"),
        sa.Column("char_start", sa.Integer(), nullable=False, comment="原文起始字符偏移，包含该位置"),
        sa.Column("char_end", sa.Integer(), nullable=False, comment="原文结束字符偏移，不包含该位置"),
        sa.Column("is_deleted", FLAG_TYPE, nullable=False, server_default=IS_NOT_DELETED,
                  comment="软删除标记，零表示正常，一表示删除"),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now(), comment="创建时间，东八区"),
        sa.UniqueConstraint("artifact_id", "chunk_index", name=CHUNK_UNIQUE),
        comment="成果切片：保存检索片段与原文字符位置",
        sqlite_autoincrement=True,
    )
    op.create_index(OWNER_INDEX, TABLE_NAME, ["owner_id", "artifact_id", "chunk_index"])


# 做什么：撤回成果切片索引与表
# 入参：无，使用当前迁移连接
# 返回：无；DDL 失败时由 Alembic 报错
def downgrade() -> None:
    op.drop_index(OWNER_INDEX, table_name=TABLE_NAME)
    op.drop_table(TABLE_NAME)
