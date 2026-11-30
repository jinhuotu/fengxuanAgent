"""知识库文档增加后台任务认领、失败原因与队列索引。"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.mysql import TINYINT

revision = "6db8c1240ae3"
down_revision = "f9c4d2b81e5a"
branch_labels = None
depends_on = None

TABLE_NAME = "knowledge_documents"
QUEUE_INDEX = "idx_knowledge_documents_status_id"
FAILURE_REASON_LENGTH = 200
TASK_KIND_TYPE = TINYINT().with_variant(sa.Integer(), "sqlite")


# 做什么：增加文档任务字段与按状态认领的索引
# 入参：无，使用当前迁移连接
# 返回：无；DDL 失败由 Alembic 报错
def upgrade() -> None:
    op.add_column(TABLE_NAME, sa.Column(
        "failure_reason", sa.String(FAILURE_REASON_LENGTH), comment="处理失败时展示给用户的原因，不含堆栈",
    ))
    op.add_column(TABLE_NAME, sa.Column("claimed_at", sa.DateTime(), comment="后台任务认领时间，东八区"))
    op.add_column(TABLE_NAME, sa.Column(
        "attempt_count", sa.Integer(), nullable=False, server_default="0", comment="本轮后台任务认领次数",
    ))
    op.add_column(TABLE_NAME, sa.Column(
        "task_kind", TASK_KIND_TYPE, nullable=False, server_default="1",
        comment="任务类型：一解析文件，二重新切分，三重建索引",
    ))
    op.create_index(QUEUE_INDEX, TABLE_NAME, ["status", "id"])


# 做什么：撤回文档任务字段和索引
# 入参：无，使用当前迁移连接
# 返回：无；DDL 失败由 Alembic 报错
def downgrade() -> None:
    op.drop_index(QUEUE_INDEX, table_name=TABLE_NAME)
    for column in ("task_kind", "attempt_count", "claimed_at", "failure_reason"):
        op.drop_column(TABLE_NAME, column)
