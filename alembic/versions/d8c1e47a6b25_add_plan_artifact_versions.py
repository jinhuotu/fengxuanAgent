"""为成果保存可预览、可恢复的编辑前快照。"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.mysql import MEDIUMTEXT

revision = "d8c1e47a6b25"
down_revision = "a12c7f46d908"
branch_labels = None
depends_on = None

TABLE_NAME = "plan_artifact_versions"
OWNER_INDEX = "idx_plan_artifact_versions_owner"
VERSION_UNIQUE = "uk_plan_artifact_versions"
TITLE_LENGTH = 100
IDENTIFIER_TYPE = sa.BigInteger().with_variant(sa.Integer(), "sqlite")
FORMAT_TYPE = sa.SmallInteger().with_variant(sa.Integer(), "sqlite")


# 做什么：建立独立的成果历史表及归属索引
# 入参：无，使用当前 Alembic 连接
# 返回：无；建立表或索引失败时由 Alembic 报错
def upgrade() -> None:
    op.create_table(
        TABLE_NAME,
        sa.Column("id", IDENTIFIER_TYPE, primary_key=True, autoincrement=True, comment="版本行编号，自增"),
        sa.Column("artifact_id", sa.BigInteger(), nullable=False, comment="所属成果编号"),
        sa.Column("owner_id", sa.BigInteger(), nullable=False, comment="归属用户编号，由服务校验，不建物理外键"),
        sa.Column("version_no", sa.Integer(), nullable=False, comment="成果内递增版本号，从一开始"),
        sa.Column("title", sa.String(TITLE_LENGTH), nullable=False, comment="历史标题"),
        sa.Column("content", sa.Text().with_variant(MEDIUMTEXT, "mysql"), nullable=False, comment="历史正文"),
        sa.Column("format", FORMAT_TYPE, nullable=False, comment="历史格式：一 Markdown，二 纯文本"),
        sa.Column("created_at", sa.DateTime(), nullable=False,
                  server_default=sa.func.now(), comment="快照创建时间，东八区"),
        sa.UniqueConstraint("artifact_id", "version_no", name=VERSION_UNIQUE),
        comment="成果历史版本：保存成果变更前的标题、正文和格式",
    )
    op.create_index(OWNER_INDEX, TABLE_NAME, ["owner_id", "artifact_id", "version_no"])


# 做什么：撤回成果历史表及归属索引
# 入参：无，使用当前 Alembic 连接
# 返回：无；撤回失败时由 Alembic 报错
def downgrade() -> None:
    op.drop_index(OWNER_INDEX, table_name=TABLE_NAME)
    op.drop_table(TABLE_NAME)
