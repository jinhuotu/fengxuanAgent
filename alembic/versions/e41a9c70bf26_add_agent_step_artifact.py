"""为起草工序记录自动存档的成果编号。"""
from alembic import op
import sqlalchemy as sa

revision = "e41a9c70bf26"
down_revision = "b6e4c72a913f"
branch_labels = None
depends_on = None

TABLE_NAME = "agent_steps"
COLUMN_NAME = "artifact_id"


# 做什么：给工序增加可为空的成果编号
# 入参：无，使用当前 Alembic 连接
# 返回：无；DDL 失败由 Alembic 报错
def upgrade() -> None:
    op.add_column(TABLE_NAME, sa.Column(
        COLUMN_NAME, sa.BigInteger(), nullable=True, comment="自动存档的成果编号，无成果为空",
    ))


# 做什么：移除工序的成果编号列
# 入参：无，使用当前 Alembic 连接
# 返回：无；DDL 失败由 Alembic 报错
def downgrade() -> None:
    op.drop_column(TABLE_NAME, COLUMN_NAME)
