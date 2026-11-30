"""用隔离数据库验证文档消费者重启与健康检查。"""
from functools import partial

from anyio import Event, fail_after, run, sleep_forever
from fastapi.testclient import TestClient

from app import main
from app.core.knowledge import DocumentStatus
from app.services import document_task_runner, document_tasks
from tests.test_document_tasks import CHANGED_STATUS_TIMEOUT, document_task_sessions, read_task, seed_task
from tests.test_knowledge import knowledge_sessions


# 做什么：让唯一的普通消费者首次启动就异常，其余轮次执行真实消费
# 入参：启动计数、原消费者、会话、任务类别和执行器状态
# 返回：持续消费直到关闭；首次普通消费抛模拟异常
async def fail_first_consumer(starts, original_consumer, sessions, video_only, worker_status):
    if video_only:
        await sleep_forever()
    starts.append(video_only)
    if len(starts) == 1:
        raise RuntimeError("测试消费者首次启动异常")
    await original_consumer(sessions, video_only, worker_status)


# 做什么：等真实文档任务保存结果，再通知等待检查的一方
# 入参：完成事件、会话工厂和认领快照
# 返回：无；原任务的执行调用原样保留
async def execute_and_notify(completed, sessions, claim):
    await document_task_runner.execute_task(sessions, claim)
    completed.set()


# 做什么：启动真实监督循环，并等待它在一次异常后继续消费
# 入参：隔离队列和替换工具
# 返回：无；超过测试时限或重启次数不正确时失败
async def observe_recovered_worker(sessions, monkeypatch):
    completed = Event()
    starts = []
    original = document_tasks.consume_tasks
    monkeypatch.setattr(document_tasks, "consume_tasks", partial(fail_first_consumer, starts, original))
    monkeypatch.setattr(document_tasks, "execute_task", partial(execute_and_notify, completed))
    async with document_tasks.worker_lifespan(sessions) as worker_status:
        with fail_after(CHANGED_STATUS_TIMEOUT):
            await completed.wait()
        assert not worker_status.unavailable.is_set()
        assert worker_status.consecutive_failures == 0
    assert starts == [False, False]


# 做什么：验证一次消费者异常后同一批待处理文档仍可到达 READY
# 入参：已有待处理原件的隔离数据库
# 返回：无；任务没有被重启后的消费者执行时失败
def test_worker_restarts_after_one_consumer_exception(document_task_sessions, monkeypatch):
    original = seed_task(document_task_sessions)
    monkeypatch.setattr(document_tasks, "DOCUMENT_WORKER_RESTART_DELAY_SECONDS", 0)
    run(observe_recovered_worker, document_task_sessions, monkeypatch)
    assert read_task(document_task_sessions).status == DocumentStatus.READY
    assert not original.exists()


# 做什么：每轮都让普通消费者失败，并记下启动次数
# 入参：世代启动计数、会话、任务类别和执行器状态
# 返回：视频消费者等待取消，普通消费者必抛模拟异常
async def fail_every_generation(starts, sessions, video_only, worker_status):
    if video_only:
        await sleep_forever()
    starts.append(video_only)
    raise RuntimeError("测试消费者持续异常")


# 做什么：在应用事件循环中等待监督循环停止重启
# 入参：健康检查和监督循环共享的状态
# 返回：无；没有在测试截止前停止时失败
async def wait_for_worker_stop(worker_status):
    with fail_after(CHANGED_STATUS_TIMEOUT):
        await worker_status.unavailable.wait()


# 做什么：确认连续三次失败后健康检查通过 HTTP 报告执行器不可用
# 入参：真实应用 lifespan 的隔离会话和故障注入
# 返回：无；继续重启、误报正常或数据库无法独立报告时失败
def test_health_reports_document_worker_unavailable_after_three_failures(knowledge_sessions, monkeypatch):
    starts = []
    monkeypatch.setattr(document_tasks, "DOCUMENT_WORKER_RESTART_DELAY_SECONDS", 0)
    monkeypatch.setattr(document_tasks, "consume_tasks", partial(fail_every_generation, starts))
    with TestClient(main.app) as client:
        worker_status = main.app.state.document_worker_status
        client.portal.call(wait_for_worker_stop, worker_status)
        health = client.get("/health")
        assert health.status_code == 503
        assert health.json()["data"] == {"status": "degraded", "database": "ok", "document_worker": "unavailable"}
        assert worker_status.consecutive_failures == 3
    assert starts == [False, False, False]
