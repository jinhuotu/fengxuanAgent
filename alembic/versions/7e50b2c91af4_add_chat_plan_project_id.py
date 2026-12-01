"""为对话会话增加按计划检索的选择。"""
from alembic import op
import sqlalchemy as sa

revision = "7e50b2c91af4"
down_revision = "d8c1e47a6b25"
branch_labels = None
depends_on = None

TABLE_NAME = "chat_sessions"
COLUMN_NAME = "plan_project_id"


# 做什么：在会话表上增加允许为空的计划编号
# 入参：无，使用当前 Alembic 连接
# 返回：无；DDL 失败时由 Alembic 报错
def upgrade() -> None:
    op.add_column(TABLE_NAME, sa.Column(
        COLUMN_NAME, sa.BigInteger(), nullable=True, comment="按计划检索时所选计划编号，为空表示未选",
    ))


# 做什么：撤回会话所选计划字段
# 入参：无，使用当前 Alembic 连接
# 返回：无；DDL 失败时由 Alembic 报错
def downgrade() -> None:
    op.drop_column(TABLE_NAME, COLUMN_NAME)
