"""计划模块的常量与枚举；不写业务逻辑。"""
from enum import IntEnum

GOAL_TITLE_LENGTH = 80
GOAL_DESCRIPTION_LENGTH = 300
GOAL_PERIOD_LABEL_LENGTH = 20
KEY_RESULT_TITLE_LENGTH = 80
KEY_RESULT_UNIT_LENGTH = 20
PROJECT_TITLE_LENGTH = 80
PROJECT_DESCRIPTION_LENGTH = 300
TASK_TITLE_LENGTH = 120
TASK_NOTE_LENGTH = 300
STUDY_ITEM_TITLE_LENGTH = 120
DAILY_NOTE_LENGTH = 5000
DAILY_GAIN_LENGTH = 200
PROJECT_BASE_LIMIT = 10
RETRIEVAL_BASE_LIMIT = 10
ARTIFACT_TITLE_LENGTH = 100
ARTIFACT_CONTENT_LENGTH = 50000
ARTIFACT_SUMMARY_LENGTH = 160
ARTIFACT_CHUNK_HEADING_LENGTH = 255
ARTIFACT_REFERENCE_LIMIT = 2
ARTIFACT_COLLECTION_SUFFIX = "_artifacts"
ARTIFACT_HEADING_SEPARATOR = " · "
ARTIFACT_REFERENCE_LABEL = "（成果）"
ARTIFACT_CHAT_TITLE_LENGTH = 30
# 用用户提问生成的成果标题上限，短于正文标题上限，好在成果列表里一行读完
ARTIFACT_QUESTION_TITLE_LENGTH = 24
ARTIFACT_PAGE_SIZE = 20
ARTIFACT_MAX_PAGE_SIZE = 50
ARTIFACT_VERSION_LIMIT = 10
WORK_CONTEXT_LIMIT = 1200
WORK_CONTEXT_PREFIX = (
    "以下是用户当前的工作背景，只用来理解问题，不是资料、不需要标注引用编号，"
    "也不要据此编造未给出的细节。\n"
)
WORK_CONTEXT_SEPARATOR = "\n\n"
WORK_CONTEXT_TASK_LIMIT = 5
WORK_CONTEXT_PROJECT_LIMIT = 5
WORK_CONTEXT_ARTIFACT_LIMIT = 3
OVERVIEW_TASK_LIMIT = 5
OVERVIEW_PROJECT_LIMIT = 5
OVERVIEW_DOCUMENT_LIMIT = 5
OVERVIEW_ARTIFACT_LIMIT = 3
PROJECT_BASE_LIMIT_MESSAGE = f"一个计划最多关联 {PROJECT_BASE_LIMIT} 个知识库"
ARTIFACT_INVALID_MESSAGE = "这条回答不存在或尚未完成，不能存为成果"
ARTIFACT_TOO_LONG_MESSAGE = f"这条回答超过 {ARTIFACT_CONTENT_LENGTH} 个字符，不能存为成果"
ARTIFACT_FALLBACK_TITLE = "对话成果"
MAX_DAILY_STUDY_MINUTES = 1440
MIN_PROGRESS_PERCENT = 0
MAX_PROGRESS_PERCENT = 100
MAX_MASTERY_LEVEL = 5
# 复习档位的间隔天数：答对升一档，答错退一档
REVIEW_INTERVAL_DAYS = (1, 3, 7, 14, 30)


class GoalPeriod(IntEnum):
    """目标周期：年、季、月。"""

    YEAR = 1
    QUARTER = 2
    MONTH = 3


class GoalStatus(IntEnum):
    """目标状态：进行中、已完成、已放弃。"""

    ACTIVE = 1
    DONE = 2
    DROPPED = 3


class ProgressMode(IntEnum):
    """目标进度来源：手动填写或按关键结果自动计算。"""

    MANUAL = 1
    AUTO = 2


class PlanKind(IntEnum):
    """计划类型：工作项目或学习主题。"""

    WORK = 1
    STUDY = 2


class PlanStatus(IntEnum):
    """计划状态：未开始、进行中、已完成、已暂停、已放弃。"""

    NOT_STARTED = 1
    ACTIVE = 2
    DONE = 3
    PAUSED = 4
    DROPPED = 5


class TaskStatus(IntEnum):
    """任务状态：待办、进行中、已完成、已放弃。"""

    TODO = 1
    DOING = 2
    DONE = 3
    DROPPED = 4


class TaskPriority(IntEnum):
    """任务优先级：低、中、高。"""

    LOW = 1
    MEDIUM = 2
    HIGH = 3


OPEN_TASK_STATUSES = (TaskStatus.TODO, TaskStatus.DOING)


class ArtifactFormat(IntEnum):
    """成果格式：Markdown 或纯文本。"""

    MARKDOWN = 1
    TEXT = 2


class ArtifactSource(IntEnum):
    """成果来源：对话或手工新建。"""

    CHAT = 1
    MANUAL = 2
