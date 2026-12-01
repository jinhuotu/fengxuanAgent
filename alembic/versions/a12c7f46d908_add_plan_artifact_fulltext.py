"""为成果切片的标题与正文建立中文全文索引。"""
from alembic import op

revision = "a12c7f46d908"
down_revision = "9f6a3b28d4e1"
branch_labels = None
depends_on = None

CHUNK_TABLE = "plan_artifact_chunks"
FULLTEXT_INDEX = "ft_plan_artifact_chunks_content"


# 做什么：在 MySQL 中为标题和正文建立 ngram 全文索引
# 入参：无，使用当前迁移连接
# 返回：无；索引创建失败由 Alembic 报错
def upgrade() -> None:
    if op.get_bind().dialect.name == "mysql":
        op.create_index(
            FULLTEXT_INDEX, CHUNK_TABLE, ["heading_path", "content"],
            mysql_prefix="FULLTEXT", mysql_with_parser="ngram",
        )


# 做什么：撤回本次新增的全文索引
# 入参：无，使用当前迁移连接
# 返回：无；索引删除失败由 Alembic 报错
def downgrade() -> None:
    if op.get_bind().dialect.name == "mysql":
        op.drop_index(FULLTEXT_INDEX, table_name=CHUNK_TABLE)
