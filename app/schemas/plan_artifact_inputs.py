"""成果创建和编辑共用的输入校验。"""
from typing import Annotated

from pydantic import BaseModel, Field, StringConstraints

from app.core.plan import ARTIFACT_CONTENT_LENGTH, ARTIFACT_TITLE_LENGTH, ArtifactFormat


ARTIFACT_TITLE = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=ARTIFACT_TITLE_LENGTH)]
ARTIFACT_CONTENT = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=ARTIFACT_CONTENT_LENGTH)
]
ARTIFACT_FORMAT = Annotated[int, Field(ge=ArtifactFormat.MARKDOWN, le=ArtifactFormat.TEXT)]


class ArtifactCreate(BaseModel):
    """手工新建成果。"""

    title: ARTIFACT_TITLE
    content: ARTIFACT_CONTENT
    project_id: int | None = None
    format: ARTIFACT_FORMAT = ArtifactFormat.MARKDOWN.value


class ArtifactFromMessage(BaseModel):
    """从已完成的助手回答创建成果。"""

    session_id: int
    message_id: int
    title: ARTIFACT_TITLE | None = None
    project_id: int | None = None


class ArtifactUpdate(BaseModel):
    """按提交字段修改成果，计划编号可清空。"""

    title: ARTIFACT_TITLE | None = None
    content: ARTIFACT_CONTENT | None = None
    project_id: int | None = None
    format: ARTIFACT_FORMAT | None = None
