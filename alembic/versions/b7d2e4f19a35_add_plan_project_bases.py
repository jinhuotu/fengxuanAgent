"""计划与知识库建立多对多关联。"""
from alembic import op
import sqlalchemy as sa

revision = "b7d2e4f19a35"
down_revision = "6db8c1240ae3"
branch_labels = None
depends_on = None

TABLE_NAME = "plan_project_bases"
OWNER_INDEX = "idx_plan_project_bases_owner"
IDENTIFIER_TYPE = sa.BigInteger().with_variant(sa.Integer(), "sqlite")
UNIQUE_LINK = "uk_plan_project_bases"


# 做什么：创建计划与知识库关联表与查询索引
# 入参：无，使用当前迁移连接
# 返回：无；DDL 失败由 Alembic 报错
def upgrade() -> None:
    op.create_table(
        TABLE_NAME,
        sa.Column("id", IDENTIFIER_TYPE, primary_key=True, autoincrement=True, comment="关联编号，自增"),
        sa.Column("owner_id", sa.BigInteger(), nullable=False, comment="归属用户编号，由服务校验，不建物理外键"),
        sa.Column("project_id", sa.BigInteger(), nullable=False, comment="所属计划编号"),
        sa.Column("knowledge_base_id", sa.BigInteger(), nullable=False, comment="关联的知识库编号"),
        sa.Column("sort_order", sa.Integer(), nullable=False, server_default="0", comment="同一计划内的展示顺序"),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now(), comment="创建时间，东八区"),
        sa.UniqueConstraint("project_id", "knowledge_base_id", name=UNIQUE_LINK),
        comment="计划与知识库的关联：一个计划可以挂多个库",
    )
    op.create_index(OWNER_INDEX, TABLE_NAME, ["owner_id", "project_id", "sort_order", "id"])


# 做什么：依次撤回索引和表
# 入参：无，使用当前迁移连接
# 返回：无；DDL 失败由 Alembic 报错
def downgrade() -> None:
    op.drop_index(OWNER_INDEX, table_name=TABLE_NAME)
    op.drop_table(TABLE_NAME)
