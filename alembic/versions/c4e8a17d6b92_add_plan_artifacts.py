"""新增成果表，保存对话或手工产出的交付物。"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.mysql import MEDIUMTEXT, TINYINT

revision = "c4e8a17d6b92"
down_revision = "b7d2e4f19a35"
branch_labels = None
depends_on = None

TABLE_NAME = "plan_artifacts"
OWNER_INDEX = "idx_plan_artifacts_owner"
RECENT_INDEX = "idx_plan_artifacts_recent"
IDENTIFIER_TYPE = sa.BigInteger().with_variant(sa.Integer(), "sqlite")
FLAG_TYPE = TINYINT().with_variant(sa.Integer(), "sqlite")
TITLE_LENGTH = 100


# 做什么：创建成果表与查询索引
# 入参：无，使用当前迁移连接
# 返回：无；DDL 失败由 Alembic 报错
def upgrade() -> None:
    op.create_table(
        TABLE_NAME,
        sa.Column("id", IDENTIFIER_TYPE, primary_key=True, autoincrement=True, comment="成果编号，自增"),
        sa.Column("owner_id", sa.BigInteger(), nullable=False, comment="归属用户编号，由服务校验，不建物理外键"),
        sa.Column("project_id", sa.BigInteger(), nullable=True, comment="所属计划编号，为空表示未归类"),
        sa.Column("title", sa.String(TITLE_LENGTH), nullable=False, comment="成果标题"),
        sa.Column("content", sa.Text().with_variant(MEDIUMTEXT, "mysql"), nullable=False, comment="成果正文，Markdown 或纯文本"),
        sa.Column("format", FLAG_TYPE, nullable=False, server_default="1", comment="格式：一 Markdown，二 纯文本"),
        sa.Column("source_kind", FLAG_TYPE, nullable=False, server_default="2", comment="来源：一 对话，二 手工新建"),
        sa.Column("source_session_id", sa.BigInteger(), nullable=True, comment="来源会话编号，仅作溯源"),
        sa.Column("source_message_id", sa.BigInteger(), nullable=True, comment="来源消息编号，仅作溯源"),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now(), comment="创建时间，东八区"),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now(), comment="更新时间，东八区"),
        sa.Column("is_deleted", FLAG_TYPE, nullable=False, server_default="0", comment="软删除标记，零正常"),
        comment="成果：可复用的交付物，来源可以是对话或手工",
    )
    op.create_index(OWNER_INDEX, TABLE_NAME, ["owner_id", "is_deleted", "project_id", "id"])
    op.create_index(RECENT_INDEX, TABLE_NAME, ["owner_id", "is_deleted", "created_at"])


# 做什么：依次撤回索引和表
# 入参：无，使用当前迁移连接
# 返回：无；DDL 失败由 Alembic 报错
def downgrade() -> None:
    op.drop_index(RECENT_INDEX, table_name=TABLE_NAME)
    op.drop_index(OWNER_INDEX, table_name=TABLE_NAME)
    op.drop_table(TABLE_NAME)
