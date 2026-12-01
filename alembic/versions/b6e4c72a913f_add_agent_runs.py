"""建立智能体编排工单、工序与工具调用三张表。"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.mysql import MEDIUMTEXT

revision = "b6e4c72a913f"
down_revision = "7e50b2c91af4"
branch_labels = None
depends_on = None

IDENTIFIER_TYPE = sa.BigInteger().with_variant(sa.Integer(), "sqlite")
STATUS_TYPE = sa.SmallInteger().with_variant(sa.Integer(), "sqlite")
DETAIL_TYPE = sa.Text().with_variant(MEDIUMTEXT, "mysql")


# 做什么：建立工单表与查询索引
# 入参：无，使用当前 Alembic 连接
# 返回：无；DDL 失败由 Alembic 报错
def create_run_table() -> None:
    op.create_table(
        "agent_runs",
        sa.Column("id", IDENTIFIER_TYPE, primary_key=True, autoincrement=True, comment="工单编号，自增"),
        sa.Column("owner_id", sa.BigInteger(), nullable=False, comment="归属用户编号"),
        sa.Column("session_id", sa.BigInteger(), nullable=False, comment="所属对话会话编号"),
        sa.Column("request_id", sa.String(36), nullable=False, comment="与对话一致的客户端请求编号"),
        sa.Column("assistant_id", sa.BigInteger(), nullable=False, comment="当轮助手消息编号"),
        sa.Column("kind", STATUS_TYPE, nullable=False, comment="工单类型，一表示按计划汇报"),
        sa.Column("project_id", sa.BigInteger(), comment="针对的计划编号"),
        sa.Column("project_title", sa.String(100), nullable=False, comment="编排开始时的计划标题快照"),
        sa.Column("scope_bases", DETAIL_TYPE, nullable=False, comment="生效知识库编号的 JSON 数组文本"),
        sa.Column("status", STATUS_TYPE, nullable=False, comment="工单状态：一运行、二成功、三降级、四失败、五中断"),
        sa.Column("degrade_reason", sa.String(64), comment="安全的降级原因标识"),
        sa.Column("step_count", sa.Integer(), server_default="0", nullable=False, comment="已经建立的工序数"),
        sa.Column("evidence_count", sa.Integer(), server_default="0", nullable=False, comment="去重和限量后的证据条数"),
        sa.Column("elapsed_ms", sa.Integer(), comment="编排总耗时，单位毫秒"),
        sa.Column("prompt_tokens", sa.Integer(), comment="取材模型输入令牌数"),
        sa.Column("completion_tokens", sa.Integer(), comment="取材模型输出令牌数"),
        sa.Column("error_code", sa.Integer(), comment="内部错误编号，不对外公开"),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False, comment="工单创建时间"),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False, comment="工单更新时间"),
        comment="智能体工单：记录单轮编排的范围、状态和用量",
    )
    op.create_index("idx_agent_runs_owner", "agent_runs", ["owner_id", "id"])
    op.create_index("idx_agent_runs_request", "agent_runs", ["session_id", "request_id"])


# 做什么：建立工序表与查询索引
# 入参：无，使用当前 Alembic 连接
# 返回：无；DDL 失败由 Alembic 报错
def create_step_table() -> None:
    op.create_table(
        "agent_steps",
        sa.Column("id", IDENTIFIER_TYPE, primary_key=True, autoincrement=True, comment="工序编号，自增"),
        sa.Column("run_id", sa.BigInteger(), nullable=False, comment="所属工单编号"),
        sa.Column("owner_id", sa.BigInteger(), nullable=False, comment="归属用户编号"),
        sa.Column("seq", STATUS_TYPE, nullable=False, comment="工序顺序，从一开始"),
        sa.Column("role", STATUS_TYPE, nullable=False, comment="工序角色：一取材、二查资料、三起草、四校对"),
        sa.Column("status", STATUS_TYPE, nullable=False, comment="工序状态：一运行、二成功、三失败、四跳过"),
        sa.Column("attempt", STATUS_TYPE, server_default="1", nullable=False, comment="尝试次数，从一开始"),
        sa.Column("summary", sa.String(500), comment="面向用户的简短摘要，无资料正文"),
        sa.Column("detail", DETAIL_TYPE, comment="结构化产物的 JSON 文本，最多八千字符"),
        sa.Column("elapsed_ms", sa.Integer(), comment="工序耗时，单位毫秒"),
        sa.Column("prompt_tokens", sa.Integer(), comment="工序模型输入令牌数"),
        sa.Column("completion_tokens", sa.Integer(), comment="工序模型输出令牌数"),
        sa.Column("error_code", sa.Integer(), comment="内部错误编号，不对外公开"),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False, comment="工序创建时间"),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False, comment="工序更新时间"),
        sa.UniqueConstraint("run_id", "seq", name="uk_agent_steps_run"),
        comment="智能体工序：记录工单中的有序步骤、摘要和结构化产物",
    )
    op.create_index("idx_agent_steps_owner", "agent_steps", ["owner_id", "run_id"])


# 做什么：建立工具调用表与查询索引
# 入参：无，使用当前 Alembic 连接
# 返回：无；DDL 失败由 Alembic 报错
def create_tool_call_table() -> None:
    op.create_table(
        "agent_tool_calls",
        sa.Column("id", IDENTIFIER_TYPE, primary_key=True, autoincrement=True, comment="工具调用编号，自增"),
        sa.Column("run_id", sa.BigInteger(), nullable=False, comment="所属工单编号"),
        sa.Column("step_id", sa.BigInteger(), nullable=False, comment="所属工序编号"),
        sa.Column("owner_id", sa.BigInteger(), nullable=False, comment="归属用户编号"),
        sa.Column("name", sa.String(32), nullable=False, comment="调用的工具名称"),
        sa.Column("params", sa.String(500), nullable=False, comment="库编号范围和截断过的检索词摘要"),
        sa.Column("result_count", sa.Integer(), nullable=False, comment="此次调用返回的结果数"),
        sa.Column("elapsed_ms", sa.Integer(), nullable=False, comment="此次调用耗时，单位毫秒"),
        sa.Column("status", STATUS_TYPE, nullable=False, comment="调用状态，沿用工序状态编号"),
        sa.Column("error_code", sa.Integer(), comment="内部错误编号，不对外公开"),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False, comment="调用记录创建时间"),
        comment="智能体工具调用：记录工序的检索范围、命中数和耗时",
    )
    op.create_index("idx_agent_tool_calls_step", "agent_tool_calls", ["step_id"])
    op.create_index("idx_agent_tool_calls_owner", "agent_tool_calls", ["owner_id", "id"])


# 做什么：按工单、工序、工具调用的顺序建表
# 入参：无，使用当前 Alembic 连接
# 返回：无；DDL 失败由 Alembic 报错
def upgrade() -> None:
    create_run_table()
    create_step_table()
    create_tool_call_table()


# 做什么：按建表的逆序移除索引和三张表
# 入参：无，使用当前 Alembic 连接
# 返回：无；DDL 失败由 Alembic 报错
def downgrade() -> None:
    op.drop_index("idx_agent_tool_calls_owner", table_name="agent_tool_calls")
    op.drop_index("idx_agent_tool_calls_step", table_name="agent_tool_calls")
    op.drop_table("agent_tool_calls")
    op.drop_index("idx_agent_steps_owner", table_name="agent_steps")
    op.drop_table("agent_steps")
    op.drop_index("idx_agent_runs_request", table_name="agent_runs")
    op.drop_index("idx_agent_runs_owner", table_name="agent_runs")
    op.drop_table("agent_runs")
