"""通过真实 multipart 路由验证文件解析和入库的事务边界。"""
from datetime import datetime
from functools import partial
from io import BytesIO
from threading import Event

from anyio import run
import pytest
from docx import Document
from fastapi.testclient import TestClient
from pypdf import PdfWriter
from sqlalchemy import func, select

from app.core.errors import KnowledgeUploadParseError
from app.core.knowledge import DOCUMENT_CONTENT_LENGTH, DOCUMENT_FILE_MAX_BYTES, DocumentStatus
from app.core.security import create_access_token
from app.main import app
from app.models.knowledge import KnowledgeChunk, KnowledgeDocument
from app.rag import retrieval
from app.services import document_task_runner, document_tasks
from app.services.document_upload_files import document_source_path
from tests.test_knowledge import (
    DOCUMENT_URL, OTHER_BASE_ID, OTHER_OWNER_ID, OWNER_BASE_ID, OWNER_ID,
    document_bases, knowledge_client, knowledge_sessions, owner_headers,
)

FILE_URL = f"{DOCUMENT_URL}/file"
DOCX_TEXT = "段落正文\n\n表格左栏 | 表格右栏\n\n结束段落"
PDF_TEXT = "Text layer from a PDF"
SUPPORTED_SUFFIXES = ".docx / .jpeg / .jpg / .md / .mp4 / .pdf / .png / .pptx / .txt / .webm / .xlsx"
WORKER_TEST_WAIT_SECONDS = 10


# 做什么：现场创建有正文、表格、页眉页脚和批注的 Word 夹具
# 入参：无，使用固定的短句
# 返回：可直接做 multipart 上传体的 DOCX 字节
def word_file() -> bytes:
    document = Document()
    paragraph = document.add_paragraph("段落正文")
    document.add_comment(paragraph.runs, text="不应见到的批注", author="测试")
    table = document.add_table(rows=1, cols=2)
    table.cell(0, 0).text = "表格左栏"
    table.cell(0, 1).text = "表格右栏"
    document.add_paragraph("结束段落")
    document.sections[0].header.paragraphs[0].text = "不应见到的页眉"
    document.sections[0].footer.paragraphs[0].text = "不应见到的页脚"
    output = BytesIO()
    document.save(output)
    return output.getvalue()


# 做什么：手写一页 PDF，通过交叉引用表生成可读的最小文件
# 入参：页内绘制指令，可为文字或只有图片
# 返回：完整 PDF 字节
def minimal_pdf(page_commands: bytes) -> bytes:
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length %d >>\nstream\n" % len(page_commands) + page_commands + b"\nendstream",
    ]
    output = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, contents in enumerate(objects, start=1):
        offsets.append(len(output))
        output.extend(b"%d 0 obj\n" % number + contents + b"\nendobj\n")
    xref_start = len(output)
    output.extend(b"xref\n0 6\n0000000000 65535 f \n")
    for offset in offsets:
        output.extend(b"%010d 00000 n \n" % offset)
    output.extend(b"trailer\n<< /Root 1 0 R /Size 6 >>\nstartxref\n%d\n%%%%EOF\n" % xref_start)
    return bytes(output)


# 做什么：生成含固定 ASCII 文字层的 PDF 夹具
# 入参：无
# 返回：可检索正文与 PDF_TEXT 一致的 PDF
def text_pdf() -> bytes:
    commands = f"BT /F1 12 Tf 10 100 Td ({PDF_TEXT}) Tj ET"
    return minimal_pdf(commands.encode("ascii"))


# 做什么：确认拒绝的请求不会留下文档或切片
# 入参：测试数据库会话工厂
# 返回：无，任何残留都会断言失败
def assert_no_documents(knowledge_sessions) -> None:
    with knowledge_sessions() as session:
        assert session.scalar(select(func.count()).select_from(KnowledgeDocument)) == 0
        assert session.scalar(select(func.count()).select_from(KnowledgeChunk)) == 0


# 做什么：核对真实上传响应只承诺接收成功
# 入参：multipart 上传响应
# 返回：待处理文档的公开字段；状态或编号不合约时失败
def assert_upload_accepted(response):
    assert response.status_code == 202, response.json()
    envelope = response.json()
    assert envelope["code"] == 0
    document = envelope["data"]
    assert document["document_id"] == document["id"]
    assert (document["status"], document["char_count"]) == (DocumentStatus.PENDING, 0)
    return document


# 做什么：用生产执行器推进本次上传，并从现有列表读取最终文档
# 入参：客户端、鉴权及上传响应
# 返回：处理后的文档列表项；执行器未认领时失败
def drain_uploaded_document(client, headers, response):
    accepted = assert_upload_accepted(response)
    assert run(document_tasks.drain) == 1
    listed = client.get(DOCUMENT_URL, headers=headers)
    assert listed.status_code == 200
    item = next(document for document in listed.json()["data"]["items"] if document["id"] == accepted["id"])
    original = document_source_path(accepted["id"], OWNER_ID, OWNER_BASE_ID, accepted["file_name"])
    assert not original.exists()
    return item


# 做什么：确认解析失败可轮询、有持久记录和原件、未留下切片
# 入参：客户端、鉴权、会话工厂、上传响应和预期文案
# 返回：持有原始上传文件的路径；任一契约不符时失败
def assert_failed_upload(client, headers, sessions, uploaded, reason):
    accepted = assert_upload_accepted(uploaded)
    assert run(document_tasks.drain) == 1
    document_id = accepted["id"]
    polled = client.get(f"{DOCUMENT_URL}/{document_id}/status", headers=headers)
    assert polled.status_code == 200
    status = polled.json()["data"]
    assert (status["status"], status["failure_reason"]) == (DocumentStatus.FAILED, reason)
    original = document_source_path(document_id, OWNER_ID, OWNER_BASE_ID, accepted["file_name"])
    assert original.is_file()
    with sessions() as session:
        assert session.get(KnowledgeDocument, document_id).status == DocumentStatus.FAILED
        assert session.scalar(select(func.count()).select_from(KnowledgeChunk)) == 0
    return original


# 做什么：确认每种格式抽取出的原文都入库，切片偏移与原文一致
# 入参：隔离客户端、文件字节构造函数、文件名、预期原文与块数
# 返回：无；标题、就绪状态、块数或切片文字偏离预期时断言失败
@pytest.mark.parametrize(("filename", "content_factory", "expected", "expected_chunks"), [
    ("中文.txt", lambda: "中文纯文本\r\n保留换行".encode("gb18030"), "中文纯文本\r\n保留换行", 1),
    ("知识笔记.MD", lambda: "# UTF-8 笔记\n段落内容".encode("utf-8"), "# UTF-8 笔记\n段落内容", 1),
    ("报告.docx", word_file, DOCX_TEXT, 3),
    ("文字层.pdf", text_pdf, PDF_TEXT, 1),
])
def test_upload_file_indexes_extracted_text(
    knowledge_client, knowledge_sessions, owner_headers, document_bases,
    filename, content_factory, expected, expected_chunks,
) -> None:
    uploaded = knowledge_client.post(FILE_URL, files={"file": (filename, content_factory())}, headers=owner_headers)
    document = drain_uploaded_document(knowledge_client, owner_headers, uploaded)
    assert document["title"] == filename.rsplit(".", 1)[0]
    assert document["char_count"] == len(expected)
    assert document["status"] == DocumentStatus.READY
    with knowledge_sessions() as session:
        assert session.get(KnowledgeDocument, document["id"]).raw_content == expected
    response = knowledge_client.get(f"{DOCUMENT_URL}/{document['id']}/chunks", headers=owner_headers)
    assert response.status_code == 200 and response.json()["data"]["total"] == expected_chunks
    items = response.json()["data"]["items"]
    for chunk in items:
        assert chunk["content"] == expected[chunk["char_start"]:chunk["char_end"]]
    assert "\n\n".join(chunk["content"] for chunk in items) == expected


# 做什么：确认接收错误拒绝入库，解析失败保存为可重试任务
# 入参：隔离夹具及不同的失败样例
# 返回：无；接收状态码、业务码、文案或失败持久化不符合预期时断言失败
@pytest.mark.parametrize(("filename", "payload", "status", "code", "message"), [
    ("资料.csv", b"table", 415, 4005,
     f"暂不支持 .csv，当前支持 {SUPPORTED_SUFFIXES}"),
    ("超大.txt", b"a" * (DOCUMENT_FILE_MAX_BYTES + 1), 413, 4006, "文件不能超过 10 MB，请拆分后上传"),
    ("正文超长.md", b"a" * (DOCUMENT_CONTENT_LENGTH + 1), 422, 4008, "文件正文不能超过 50000 字，请拆分后上传"),
    ("空白.txt", b" \n\t", 422, 4008, "文件没有可用正文，请检查内容后上传"),
    ("未知编码.txt", b"\xff", 415, 4005,
     f"无法识别文件内容，可能已损坏；当前支持 {SUPPORTED_SUFFIXES}"),
    ("改名.png", b"this is plain text", 415, 4005,
     "扩展名 .png 与文件实际类型（文本）不符，请确认文件是否被改名"),
    ("损坏.docx", b"not a zip file", 415, 4005,
     "扩展名 .docx 与文件实际类型（文本）不符，请确认文件是否被改名"),
    ("扫描.pdf", minimal_pdf(b"q 20 0 0 20 0 0 cm BI /W 1 /H 1 /BPC 8 /CS /G ID \x00 EI Q"),
     422, 4007, "这份 PDF 没有文字层（多半是扫描件），需要 OCR 能力后才能处理"),
    ("长" * 101 + ".txt", b"valid text", 400, 4004, "文件名去掉扩展名后须为 1–100 字，请重命名后上传"),
])
def test_file_errors_use_the_correct_receive_or_parse_boundary(
    knowledge_client, knowledge_sessions, owner_headers, document_bases, filename, payload, status, code, message,
) -> None:
    response = knowledge_client.post(FILE_URL, files={"file": (filename, payload)}, headers=owner_headers)
    if status == 422:
        assert_failed_upload(knowledge_client, owner_headers, knowledge_sessions, response, message)
        return
    assert response.status_code == status
    assert response.json()["code"] == code and response.json()["message"] == message
    assert_no_documents(knowledge_sessions)


# 做什么：验证 200 页上限在尝试抽取空白 PDF 内容前生效
# 入参：隔离客户端、会话工厂和本人库
# 返回：无；超页数没有报告可轮询的失败时断言失败
def test_reject_pdf_over_page_limit(knowledge_client, knowledge_sessions, owner_headers, document_bases) -> None:
    writer = PdfWriter()
    for _page in range(201):
        writer.add_blank_page(width=200, height=200)
    output = BytesIO()
    writer.write(output)
    response = knowledge_client.post(FILE_URL, files={"file": ("过长.pdf", output.getvalue())}, headers=owner_headers)
    assert_failed_upload(
        knowledge_client, owner_headers, knowledge_sessions, response, "PDF 最多支持 200 页，请拆分后上传",
    )


# 做什么：确认缺少指定的 file 字段时整单拒绝
# 入参：隔离客户端和本人库
# 返回：无；接受错误字段时断言失败
def test_reject_multipart_without_file(knowledge_client, knowledge_sessions, owner_headers, document_bases) -> None:
    response = knowledge_client.post(FILE_URL, files={"other": ("资料.txt", b"body")}, headers=owner_headers)
    assert response.status_code == 400 and response.json()["code"] == 4004
    assert_no_documents(knowledge_sessions)


# 做什么：用非法扩展名验证先判归属再处理文件
# 入参：本人凭证与他人的文档地址
# 返回：无；泄漏解析结果或越权写入时断言失败
def test_file_upload_checks_ownership_first(knowledge_client, knowledge_sessions, owner_headers, document_bases) -> None:
    url = f"/knowledge-bases/{OTHER_BASE_ID}/documents/file"
    response = knowledge_client.post(url, files={"file": ("unowned.zip", b"not allowed")}, headers=owner_headers)
    assert response.status_code == 404 and response.json()["code"] == 4001
    assert_no_documents(knowledge_sessions)


# 做什么：模拟超时后的解析器仍在运行，确认任务能落下失败状态
# 入参：隔离客户端、数据库与替换解析器的 monkeypatch
# 返回：无；解析超时后仍写入切片或丢失失败记录时断言失败
def test_file_parsing_timeout_preserves_failed_task(
    knowledge_client, knowledge_sessions, owner_headers, document_bases, monkeypatch,
) -> None:
    release = Event()
    # 做什么：让解析器等待测试主动结束，保证它超出任务截止点
    # 入参：已校验的类型、原件字节和文件后缀
    # 返回：延迟给出本来可入库的正文
    def slow_parse(kind, file_bytes, suffix):
        release.wait(5)
        return real_parse(kind, file_bytes, suffix)

    real_parse = document_task_runner.channels.parse_file
    monkeypatch.setattr(document_task_runner.channels, "parse_file", slow_parse)
    monkeypatch.setattr(document_task_runner, "DOCUMENT_FILE_PARSE_TIMEOUT_SECONDS", 0.2)
    response = knowledge_client.post(FILE_URL, files={"file": ("超时.txt", b"valid text")}, headers=owner_headers)
    try:
        assert_failed_upload(knowledge_client, owner_headers, knowledge_sessions, response, "文件解析超时，请拆分后重试")
    finally:
        release.set()


# 做什么：核对 202、空原文、持久原件及轮询字段
# 入参：可通过真实文本通道解析的上传和本人鉴权
# 返回：无；解析抢跑、轮询缓存或越权读取时失败
def test_upload_202_status_contract_and_ownership(knowledge_client, knowledge_sessions, owner_headers, document_bases):
    file_bytes = "等待后台解析".encode("utf-8")
    response = knowledge_client.post(FILE_URL, files={"file": ("资料.txt", file_bytes)}, headers=owner_headers)
    item = assert_upload_accepted(response)
    document_id = item["document_id"]
    assert (item["title"], item["file_name"], item["file_size"]) == ("资料", "资料.txt", len(file_bytes))
    assert datetime.fromisoformat(item["created_at"])
    original = document_source_path(document_id, OWNER_ID, OWNER_BASE_ID, item["file_name"])
    assert original.read_bytes() == file_bytes
    with knowledge_sessions() as db_session:
        assert db_session.get(KnowledgeDocument, document_id).raw_content == ""
    status_url = f"{DOCUMENT_URL}/{document_id}/status"
    assert knowledge_client.get(status_url).status_code == 401
    other_headers = {"Authorization": f"Bearer {create_access_token(OTHER_OWNER_ID)}"}
    hidden = knowledge_client.get(status_url, headers=other_headers)
    assert (hidden.status_code, hidden.json()["code"]) == (404, 4002)
    polled = knowledge_client.get(status_url, headers=owner_headers)
    assert polled.status_code == 200 and polled.headers["Cache-Control"] == "no-store"
    state = polled.json()["data"]
    assert state == {
        "document_id": document_id, "status": 1, "failure_reason": None, "updated_at": item["created_at"],
    }
    assert drain_uploaded_document(knowledge_client, owner_headers, response)["status"] == DocumentStatus.READY
    assert knowledge_client.get(status_url, headers=owner_headers).json()["data"]["status"] == DocumentStatus.READY


# 做什么：触发可公开的暂时性解析失败
# 入参：解析通道的文件类型、字节和后缀
# 返回：始终抛出带测试文案的业务异常
def unavailable_parser(kind, file_bytes, suffix):
    raise KnowledgeUploadParseError("测试解析器暂不可用")


# 做什么：确认只有本人失败文档可重试，并以同一文档编号完成任务
# 入参：隔离客户端、会话、本人鉴权与暂时失败的通道
# 返回：无；权限、重试状态、原件或文档编号不符时失败
def test_retry_endpoint_requeues_failed_document_once(knowledge_client, knowledge_sessions, owner_headers, document_bases, monkeypatch):
    uploaded = knowledge_client.post(FILE_URL, files={"file": ("重试.txt", b"Retryable content")}, headers=owner_headers)
    item = assert_upload_accepted(uploaded)
    retry_url = f"{DOCUMENT_URL}/{item['document_id']}/retry"
    with monkeypatch.context() as patch:
        patch.setattr(document_task_runner.channels, "parse_file", unavailable_parser)
        assert_failed_upload(knowledge_client, owner_headers, knowledge_sessions, uploaded, "测试解析器暂不可用")
    original = document_source_path(item["id"], OWNER_ID, OWNER_BASE_ID, item["file_name"])
    other_headers = {"Authorization": f"Bearer {create_access_token(OTHER_OWNER_ID)}"}
    assert knowledge_client.post(retry_url).status_code == 401
    denied = knowledge_client.post(retry_url, headers=other_headers)
    assert (denied.status_code, denied.json()["code"]) == (404, 4002)
    retried = knowledge_client.post(retry_url, headers=owner_headers)
    assert retried.status_code == 202
    state = retried.json()["data"]
    assert datetime.fromisoformat(state["updated_at"])
    assert state == {
        "document_id": item["id"], "status": 1, "failure_reason": None,
        "updated_at": state["updated_at"],
    }
    assert run(document_tasks.drain) == 1
    assert not original.exists()
    with knowledge_sessions() as db_session:
        assert db_session.get(KnowledgeDocument, item["id"]).status == DocumentStatus.READY
        assert db_session.scalar(select(func.count()).select_from(KnowledgeDocument)) == 1
    conflict = knowledge_client.post(retry_url, headers=owner_headers)
    assert (conflict.status_code, conflict.json()["code"]) == (409, 4013)


# 做什么：确认应用寿命内的真实执行器自动处理新上传任务
# 入参：隔离数据库、本人库与完成事件
# 返回：无；需要手动 drain 才能就绪或未回报 READY 时失败
def test_app_lifespan_processes_new_upload_automatically(knowledge_sessions, owner_headers, document_bases, monkeypatch):
    completed = Event()
    finish = document_task_runner.finish_task
    monkeypatch.setattr(document_task_runner, "finish_task", partial(signal_completion, finish, completed))
    with TestClient(app) as client:
        uploaded = client.post(FILE_URL, files={"file": ("自动处理.txt", b"Handled by worker")}, headers=owner_headers)
        item = assert_upload_accepted(uploaded)
        assert completed.wait(WORKER_TEST_WAIT_SECONDS)
        status = client.get(f"{DOCUMENT_URL}/{item['document_id']}/status", headers=owner_headers)
        assert status.status_code == 200 and status.json()["data"]["status"] == DocumentStatus.READY


# 做什么：写完真实任务结果后发出检查信号
# 入参：真实落库函数、事件、独立会话及任务凭据和可选原因
# 返回：真实落库结果，只有成功提交 READY 时发信号
def signal_completion(finish, completed, sessions, claim, reason=None):
    saved = finish(sessions, claim, reason)
    if saved and reason is None:
        completed.set()
    return saved


# 做什么：确保索引中切片不会通过向量回表进入检索
# 入参：隔离客户端及后台检查入口的观察包装
# 返回：无；就绪前可检索或就绪后未放行时失败
def test_indexing_document_is_hidden_from_vector_retrieval(
    knowledge_client, knowledge_sessions, owner_headers, document_bases, monkeypatch,
):
    monkeypatch.setattr(document_task_runner, "run_index_checks", verify_indexing_visibility)
    uploaded = knowledge_client.post(FILE_URL, files={"file": ("未就绪.txt", b"Search only when ready")}, headers=owner_headers)
    document = drain_uploaded_document(knowledge_client, owner_headers, uploaded)
    assert document["status"] == DocumentStatus.READY
    with knowledge_sessions() as db_session:
        chunk_id = db_session.scalar(select(KnowledgeChunk.id))
        hits = retrieval._chunk_rows_by_ids(db_session, OWNER_ID, [OWNER_BASE_ID], [chunk_id])
        assert list(hits) == [chunk_id]


# 做什么：确认同一条切片已入库，但索引中状态挡住向量回表
# 入参：独立会话工厂、索引任务认领和草稿
# 返回：无；索引中切片被普通检索看见时失败
def verify_indexing_visibility(sessions, claim, drafts):
    with sessions() as db_session:
        chunk_id = db_session.scalar(select(KnowledgeChunk.id))
        assert chunk_id is not None
        assert retrieval._chunk_rows_by_ids(db_session, claim.owner_id, [claim.base_id], [chunk_id]) == {}
