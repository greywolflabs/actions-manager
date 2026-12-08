"""PR campaign tasks live in the database (#2494).

Two engines on one SQLite file stand in for two workers, or a worker before
and after a restart: neither holds anything the other cannot see.
"""
import json
import time
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError, InterfaceError, OperationalError, SQLAlchemyError
from sqlalchemy.orm import sessionmaker

import workflows
from models import Account, Base, PrCampaignTask, PrCampaignTaskRequest, Project

OWNER = "tasks-owner"
OTHER = "tasks-other"


@pytest.fixture
def workers(tmp_path):
    """Two independent session factories on one database file, and a project."""
    url = f"sqlite:///{tmp_path / 'tasks.db'}"
    engines = [create_engine(url, connect_args={"check_same_thread": False}) for _ in range(2)]
    Base.metadata.create_all(bind=engines[0])
    stores = [sessionmaker(bind=engine, autoflush=False) for engine in engines]
    with stores[0]() as db:
        account = Account(github_user=OWNER, github_email=f"{OWNER}@example.com", account_type="free")
        db.add(account)
        db.flush()
        project = Project(project_name="tasks", user_id=account.user_id, project_type="standard")
        db.add(project)
        db.commit()
        project_id = project.project_id
    yield stores, project_id
    for engine in engines:
        engine.dispose()


def _payload(request_id="r-1", workflows_selected=("ci",), async_mode=True):
    return workflows.CreatePullRequestsRequest(
        project_name="tasks", selected_workflows=list(workflows_selected),
        request_id=request_id, async_mode=async_mode,
    )


def _claim(store, project_id, user=OWNER, mode="async", **payload):
    return workflows._start_or_join_campaign_task(store, project_id, user, _payload(**payload), mode)


def _row(store, task_id) -> PrCampaignTask:
    with store() as db:
        task = db.get(PrCampaignTask, task_id)
        db.expunge(task)
        return task


def _age(store, task_id, **fields):
    with store() as db:
        db.query(PrCampaignTask).filter(PrCampaignTask.task_id == task_id).update(fields)
        db.commit()


def test_another_worker_sees_the_task_and_joins_its_retry(workers):
    (first, second), project_id = workers
    task_id, _status, joined = _claim(first, project_id)

    retried = _claim(second, project_id)

    assert joined is False
    assert retried == (task_id, "queued", True)


def test_another_worker_refuses_a_second_campaign_while_one_runs(workers):
    (first, second), project_id = workers
    _claim(first, project_id)

    with pytest.raises(HTTPException) as refused:
        _claim(second, project_id, request_id="r-2", workflows_selected=("release",))

    assert refused.value.status_code == 409


def test_a_finished_task_is_still_joined_by_its_request_id_after_a_restart(workers):
    (first, second), project_id = workers
    task_id, _status, _joined = _claim(first, project_id)
    workflows._update_campaign_task(first, task_id, status="completed", prs_created=2)

    again = _claim(second, project_id)

    assert again == (task_id, "completed", True)


def test_the_database_allows_one_running_campaign_per_project(workers):
    (first, _second), project_id = workers
    now = workflows._utcnow()

    def running(task_id):
        return PrCampaignTask(task_id=task_id, project_id=project_id, started_by=OWNER, mode="async",
                              status="running", selection="[]", active_project_id=project_id,
                              heartbeat_at=now, created_at=now)

    with first() as db:
        db.add(running("a"))
        db.commit()
        db.add(running("b"))
        with pytest.raises(IntegrityError):
            db.commit()


def test_a_stalled_campaign_is_released_and_its_worker_stops(workers):
    (first, second), project_id = workers
    task_id, _status, _joined = _claim(first, project_id)
    _age(first, task_id, heartbeat_at=workflows._utcnow() - timedelta(minutes=11))

    fresh_id, _status, joined = _claim(second, project_id, user=OTHER, request_id="r-9")
    stalled = _row(first, task_id)

    assert joined is False
    assert fresh_id != task_id
    assert stalled.status == "error"
    assert stalled.error == workflows.CAMPAIGN_INTERRUPTED
    assert stalled.active_project_id is None
    progress = workflows._CampaignProgress(first, task_id)
    with pytest.raises(workflows.CampaignTaskReleased):
        progress("org/app on main", "Creating branch", "running")


def test_a_campaign_with_a_recent_heartbeat_is_not_released(workers):
    (first, second), project_id = workers
    task_id, _status, _joined = _claim(first, project_id)
    _age(first, task_id, heartbeat_at=workflows._utcnow() - timedelta(minutes=9))

    with pytest.raises(HTTPException):
        _claim(second, project_id, user=OTHER, request_id="r-9")

    assert _row(first, task_id).status == "queued"


def test_finished_tasks_and_their_request_ids_go_after_30_days(workers):
    (first, second), project_id = workers
    task_id, _status, _joined = _claim(first, project_id)
    workflows._update_campaign_task(first, task_id, status="completed")
    _age(first, task_id, finished_at=workflows._utcnow() - timedelta(days=31))

    again, _status, joined = _claim(second, project_id)

    assert joined is False
    assert again != task_id
    with first() as db:
        assert db.get(PrCampaignTask, task_id) is None
        assert db.query(PrCampaignTaskRequest).filter(PrCampaignTaskRequest.task_id == task_id).count() == 0


@pytest.mark.parametrize("running_mode, new_mode", [("sync", "async"), ("async", "sync"), ("sync", "sync")])
def test_a_synchronous_campaign_and_any_other_exclude_each_other(workers, running_mode, new_mode):
    (first, second), project_id = workers
    _claim(first, project_id, mode=running_mode)

    with pytest.raises(HTTPException) as refused:
        _claim(second, project_id, mode=new_mode)

    assert refused.value.status_code == 409


def test_a_synchronous_campaign_frees_its_project_when_it_finishes(workers):
    (first, _second), project_id = workers
    outcome = {"results": {"org/app on main": {"status": "pr_created"}}, "prs_created": 1, "campaign_id": None}
    with first() as db:
        project = db.get(Project, project_id)
        with patch.object(workflows, "_deliver_campaign", return_value=outcome):
            answer = workflows._run_create_pull_requests_sync(project, "token", _payload(async_mode=False), db, OWNER)
        task = db.query(PrCampaignTask).one()

    assert answer["prs_created"] == 1
    assert task.mode == "sync"
    assert task.status == "completed"
    assert json.loads(task.results) == outcome["results"]
    assert task.active_project_id is None


def test_a_failed_synchronous_campaign_frees_its_project_and_says_why(workers):
    (first, _second), project_id = workers
    refusal = HTTPException(status_code=400, detail="Preflight validation must pass")
    payload = _payload(async_mode=False)
    with first() as db:
        project = db.get(Project, project_id)
        with patch.object(workflows, "_deliver_campaign", side_effect=refusal):
            with pytest.raises(HTTPException):
                workflows._run_create_pull_requests_sync(project, "token", payload, db, OWNER)
        task = db.query(PrCampaignTask).one()

    assert task.status == "error"
    assert task.error == "Preflight validation must pass"
    assert task.active_project_id is None


def test_a_claim_that_loses_the_race_to_the_index_joins_or_is_refused(workers):
    # The other worker's row appears between this worker's look and its insert.
    (first, second), project_id = workers
    _claim(first, project_id)
    real_join = workflows._campaign_task_to_join
    looks = []

    def blind_first_look(*args):
        looks.append(args)
        return None if len(looks) == 1 else real_join(*args)

    with patch.object(workflows, "_campaign_task_to_join", side_effect=blind_first_look), \
            pytest.raises(HTTPException) as refused:
        _claim(second, project_id, user=OTHER, request_id="r-9")

    assert refused.value.status_code == 409
    assert len(looks) == 2


def test_a_compatible_claim_that_loses_the_race_joins_the_winner(workers):
    (first, second), project_id = workers
    winner, _status, _joined = _claim(first, project_id)
    real_join = workflows._campaign_task_to_join
    looks = []

    def blind_first_look(*args):
        looks.append(args)
        return None if len(looks) == 1 else real_join(*args)

    with patch.object(workflows, "_campaign_task_to_join", side_effect=blind_first_look):
        joined = _claim(second, project_id, request_id="r-2")

    assert joined == (winner, "queued", True)


def test_an_integrity_error_that_is_not_a_race_is_raised(workers):
    (first, _second), _project_id = workers

    with pytest.raises(IntegrityError):
        _claim(first, 999999)


def test_a_heartbeat_just_in_time_keeps_the_task(workers):
    (first, second), project_id = workers
    task_id, _status, _joined = _claim(first, project_id)
    _age(first, task_id, heartbeat_at=workflows._utcnow() - timedelta(minutes=11))
    assert workflows._update_campaign_task(first, task_id, status="running")

    with pytest.raises(HTTPException):
        _claim(second, project_id, user=OTHER, request_id="r-9")

    assert _row(first, task_id).status == "running"


def test_a_heartbeat_between_the_look_and_the_release_keeps_the_task(workers):
    (first, second), project_id = workers
    task_id, _status, _joined = _claim(first, project_id)
    _age(first, task_id, heartbeat_at=workflows._utcnow() - timedelta(minutes=11))
    real_query = workflows._stalled_campaign_tasks
    calls = []

    def beat_before_the_update(db, now):
        calls.append(now)
        if len(calls) == 2:
            workflows._update_campaign_task(first, task_id)
        return real_query(db, now)

    with patch.object(workflows, "_stalled_campaign_tasks", side_effect=beat_before_the_update):
        workflows._expire_campaign_tasks(second)

    assert len(calls) == 2
    assert _row(first, task_id).active_project_id == project_id


def test_a_submission_during_a_synchronous_campaign_is_refused_without_waiting_for_its_lock(tmp_path, workers):
    # The synchronous campaign's request holds SQLite's one write lock while it delivers.
    (first, _second), project_id = workers
    _claim(first, project_id, mode="sync")
    impatient = sessionmaker(bind=create_engine(f"sqlite:///{tmp_path / 'tasks.db'}",
                                                connect_args={"check_same_thread": False, "timeout": 0.2}))
    with first() as delivering:
        delivering.query(Project).filter(Project.project_id == project_id).update({"project_name": "busy"})
        delivering.flush()
        with pytest.raises(HTTPException) as refused:
            _claim(impatient, project_id, user=OTHER, request_id="r-9")
        delivering.rollback()

    assert refused.value.status_code == 409


def test_a_submission_is_refused_behind_the_lock_even_with_cleanup_due_elsewhere(tmp_path, workers):
    (first, _second), project_id = workers
    with first() as db:
        owner = db.query(Account).filter(Account.github_user == OWNER).one()
        elsewhere = Project(project_name="elsewhere", user_id=owner.user_id, project_type="standard")
        db.add(elsewhere)
        db.commit()
        elsewhere_id = elsewhere.project_id
    stale_id, _status, _joined = _claim(first, elsewhere_id)
    _age(first, stale_id, heartbeat_at=workflows._utcnow() - timedelta(minutes=11))
    _claim(first, project_id, mode="sync")
    impatient = sessionmaker(bind=create_engine(f"sqlite:///{tmp_path / 'tasks.db'}",
                                                connect_args={"check_same_thread": False, "timeout": 0.2}))
    with first() as delivering:
        delivering.query(Project).filter(Project.project_id == project_id).update({"project_name": "busy"})
        delivering.flush()
        with pytest.raises(HTTPException) as refused:
            _claim(impatient, project_id, user=OTHER, request_id="r-9")
        delivering.rollback()

    assert refused.value.status_code == 409


@pytest.mark.parametrize("still_held, read_fails, stops", [
    (False, False, True),
    (True, False, False),
    (True, True, True),
])
def test_a_failed_progress_write_stops_unless_the_task_is_confirmed_held(workers, still_held, read_fails, stops):
    (first, second), project_id = workers
    task_id, _status, _joined = _claim(first, project_id)
    if not still_held:
        _age(first, task_id, heartbeat_at=workflows._utcnow() - timedelta(minutes=11))
        workflows._expire_campaign_tasks(second)
    locked = OperationalError("UPDATE", {}, Exception("database is locked"))
    read = patch.object(workflows, "_campaign_task_held", side_effect=locked) if read_fails else patch.object(
        workflows, "_campaign_task_held", wraps=workflows._campaign_task_held)
    progress = workflows._CampaignProgress(first, task_id)

    with patch.object(workflows, "_update_campaign_task", side_effect=locked), read:
        if stops:
            with pytest.raises(workflows.CampaignTaskReleased):
                progress("org/app on main", "Creating branch", "running")
        else:
            progress("org/app on main", "Creating branch", "running")


def test_a_released_campaign_keeps_the_pull_requests_it_opened(workers):
    (first, second), project_id = workers
    task_id, _status, _joined = _claim(first, project_id)
    progress = workflows._CampaignProgress(first, task_id)
    opened = {"status": "pr_created", "pr_url": "https://github.com/org/app/pull/3"}
    progress("org/app on main", "Opening pull request", "running")
    progress.record_result("org/app on main", opened)
    _age(first, task_id, heartbeat_at=workflows._utcnow() - timedelta(minutes=11))
    workflows._expire_campaign_tasks(second)

    with pytest.raises(workflows.CampaignTaskReleased):
        progress("org/web on main", "Creating branch", "running")
    late = {"status": "pr_created", "pr_url": "https://github.com/org/api/pull/4"}
    progress("org/api on main", "Opening pull request", "completed")
    progress.record_result("org/api on main", late)

    task = _row(first, task_id)
    assert task.status == "error"
    assert json.loads(task.results) == {"org/app on main": opened, "org/api on main": late}


def test_a_result_whose_write_failed_is_kept_when_the_campaign_stops(workers):
    (first, _second), project_id = workers
    task_id, _status, _joined = _claim(first, project_id)
    opened = {"status": "pr_created", "pr_url": "https://github.com/org/app/pull/3"}
    real_write = workflows._write_campaign_task
    failed = []

    def fail_first_result_write(store, task, values, held_only):
        if "results" in values and not failed:
            failed.append(values)
            raise SQLAlchemyError("database is locked")
        return real_write(store, task, values, held_only)

    def deliver_then_stop(_project, _token, _payload, _db, _user, progress):
        progress.record_result("org/app on main", opened)
        raise workflows.CampaignTaskReleased(progress.task_id)

    with patch.object(workflows, "_write_campaign_task", side_effect=fail_first_result_write), \
            patch.object(workflows, "_get_project_and_token", return_value=("token", object())), \
            patch.object(workflows, "_deliver_campaign", side_effect=deliver_then_stop):
        workflows._run_create_pull_requests_async(task_id, _payload(), OWNER, first)

    assert failed
    assert json.loads(_row(first, task_id).results) == {"org/app on main": opened}


def test_a_synchronous_campaign_released_before_it_finished_does_not_report_success(workers):
    (first, second), project_id = workers
    outcome = {"results": {"org/app on main": {"status": "pr_created"}}, "prs_created": 1, "campaign_id": None}

    def released_while_delivering(_project, _token, _payload, _db, _user, progress):
        _age(first, progress.task_id, heartbeat_at=workflows._utcnow() - timedelta(minutes=11))
        workflows._expire_campaign_tasks(second)
        return outcome

    payload = _payload(async_mode=False)
    with first() as db, patch.object(workflows, "CAMPAIGN_HEARTBEAT_SECONDS", 60), \
            patch.object(workflows, "_deliver_campaign", side_effect=released_while_delivering):
        project = db.get(Project, project_id)
        with pytest.raises(HTTPException) as refused:
            workflows._run_create_pull_requests_sync(project, "token", payload, db, OWNER)
    with first() as db:
        task = db.query(PrCampaignTask).one()

    assert refused.value.status_code == 409
    assert refused.value.detail == workflows.CAMPAIGN_FINISHED_AFTER_RELEASE
    assert task.status == "error"
    assert json.loads(task.results) == outcome["results"]


def test_a_long_synchronous_step_keeps_its_heartbeat(workers):
    (first, _second), project_id = workers
    beats = []

    def slow_delivery(_project, _token, _payload, _db, _user, progress):
        before = _row(first, progress.task_id).heartbeat_at
        time.sleep(0.5)
        beats.append((before, _row(first, progress.task_id).heartbeat_at))
        return {"results": {}, "prs_created": 0, "campaign_id": None}

    with first() as db, patch.object(workflows, "CAMPAIGN_HEARTBEAT_SECONDS", 0.05), \
            patch.object(workflows, "_deliver_campaign", side_effect=slow_delivery):
        workflows._run_create_pull_requests_sync(db.get(Project, project_id), "token",
                                                 _payload(async_mode=False), db, OWNER)

    before, after = beats[0]
    assert after > before


def test_a_lock_when_the_worker_starts_does_not_strand_the_task(workers):
    (first, _second), project_id = workers
    task_id, _status, _joined = _claim(first, project_id)
    real_update = workflows._update_campaign_task
    locked = []

    def locked_at_start(store, task, **fields):
        if fields == {"status": "running"} and not locked:
            locked.append(fields)
            raise OperationalError("UPDATE", {}, Exception("database is locked"))
        return real_update(store, task, **fields)

    outcome = {"results": {"org/app on main": {"status": "pr_created"}}, "prs_created": 1, "campaign_id": None}
    with patch.object(workflows, "_update_campaign_task", side_effect=locked_at_start), \
            patch.object(workflows, "_get_project_and_token", return_value=("token", object())), \
            patch.object(workflows, "_deliver_campaign", return_value=outcome):
        workflows._run_create_pull_requests_async(task_id, _payload(), OWNER, first)

    task = _row(first, task_id)
    assert locked
    assert task.status == "completed"
    assert task.prs_created == 1
    assert task.active_project_id is None


def test_a_lock_when_recording_success_is_retried_with_the_outcome(workers):
    (first, _second), project_id = workers
    task_id, _status, _joined = _claim(first, project_id)
    real_write = workflows._write_campaign_outcome
    locked = []

    def locked_once(store, task, status, **fields):
        if status == "completed" and not locked:
            locked.append(status)
            raise OperationalError("UPDATE", {}, Exception("database is locked"))
        return real_write(store, task, status, **fields)

    outcome = {"results": {"org/app on main": {"status": "pr_created"}}, "prs_created": 1, "campaign_id": 7}
    with patch.object(workflows, "_write_campaign_outcome", side_effect=locked_once), \
            patch.object(workflows, "CAMPAIGN_FINISH_RETRY_SECONDS", (0,)), \
            patch.object(workflows, "_get_project_and_token", return_value=("token", object())), \
            patch.object(workflows, "_deliver_campaign", return_value=outcome):
        workflows._run_create_pull_requests_async(task_id, _payload(), OWNER, first)

    task = _row(first, task_id)
    assert locked
    assert task.status == "completed"
    assert task.campaign_id == 7
    assert task.prs_created == 1
    assert task.active_project_id is None


def _always_locked(*_args, **_kwargs):
    raise OperationalError("UPDATE", {}, Exception("database is locked"))


def _disconnected(*_args, **_kwargs):
    raise InterfaceError("UPDATE", {}, Exception("connection closed"))


def test_a_background_campaign_that_cannot_record_its_outcome_leaves_it_to_the_stale_release(workers):
    (first, _second), project_id = workers
    task_id, _status, _joined = _claim(first, project_id)
    outcome = {"results": {}, "prs_created": 1, "campaign_id": None}
    with patch.object(workflows, "_write_campaign_outcome", side_effect=_always_locked), \
            patch.object(workflows, "CAMPAIGN_FINISH_RETRY_SECONDS", (0, 0)), \
            patch.object(workflows, "_get_project_and_token", return_value=("token", object())), \
            patch.object(workflows, "_deliver_campaign", return_value=outcome):
        workflows._run_create_pull_requests_async(task_id, _payload(), OWNER, first)

    assert _row(first, task_id).active_project_id == project_id


@pytest.mark.parametrize("failure", [_always_locked, _disconnected])
def test_a_synchronous_campaign_answers_success_even_if_its_task_cannot_be_written(workers, failure):
    (first, _second), project_id = workers
    outcome = {"results": {}, "prs_created": 1, "campaign_id": None}
    with first() as db, patch.object(workflows, "_write_campaign_outcome", side_effect=failure), \
            patch.object(workflows, "CAMPAIGN_SYNC_FINISH_RETRY_SECONDS", (0,)), \
            patch.object(workflows, "_deliver_campaign", return_value=outcome):
        answer = workflows._run_create_pull_requests_sync(db.get(Project, project_id), "token",
                                                          _payload(async_mode=False), db, OWNER)

    assert answer["prs_created"] == 1


@pytest.mark.parametrize("failure", [_always_locked, _disconnected])
def test_a_synchronous_failure_keeps_its_own_error_when_the_task_cannot_be_written(workers, failure):
    (first, _second), project_id = workers
    refusal = HTTPException(status_code=400, detail="Preflight validation must pass")
    payload = _payload(async_mode=False)
    with first() as db, patch.object(workflows, "_write_campaign_outcome", side_effect=failure), \
            patch.object(workflows, "CAMPAIGN_SYNC_FINISH_RETRY_SECONDS", (0,)), \
            patch.object(workflows, "_deliver_campaign", side_effect=refusal):
        project = db.get(Project, project_id)
        with pytest.raises(HTTPException) as raised:
            workflows._run_create_pull_requests_sync(project, "token", payload, db, OWNER)

    assert raised.value.detail == "Preflight validation must pass"


def _released(workers):
    (first, second), project_id = workers
    task_id, _status, _joined = _claim(first, project_id)
    _age(first, task_id, heartbeat_at=workflows._utcnow() - timedelta(minutes=11))
    workflows._expire_campaign_tasks(second)
    return first, task_id


def test_a_released_run_does_not_delete_the_branch_it_cut(workers):
    store, task_id = _released(workers)
    run = workflows._DeliveryRun("CODE", {}, OWNER, None, workflows._CampaignProgress(store, task_id))
    target = SimpleNamespace(owner="org", repo="app", branch="main", repo_name="org/app")
    delivery = {"workflow_errors": [], "custom_files_result": None, "workflows_committed": []}

    with patch.object(workflows, "_delete_actions_manager_branch") as delete:
        workflows._nothing_delivered(target, "actions-manager/CODE-main", True, delivery, run, "org/app on main")

    delete.assert_not_called()


def test_a_held_run_still_deletes_the_empty_branch_it_cut(workers):
    (first, _second), project_id = workers
    task_id, _status, _joined = _claim(first, project_id)
    run = workflows._DeliveryRun("CODE", {}, OWNER, None, workflows._CampaignProgress(first, task_id))
    target = SimpleNamespace(owner="org", repo="app", branch="main", repo_name="org/app")
    delivery = {"workflow_errors": [], "custom_files_result": None, "workflows_committed": []}

    with patch.object(workflows, "_delete_actions_manager_branch") as delete:
        workflows._nothing_delivered(target, "actions-manager/CODE-main", True, delivery, run, "org/app on main")

    delete.assert_called_once()


def test_a_known_release_is_reported_even_if_its_results_cannot_be_added(workers):
    store, task_id = _released(workers)
    real_write = workflows._write_campaign_task

    def late_write_fails(store_, task, values, held_only):
        if not held_only:
            raise OperationalError("UPDATE", {}, Exception("database is locked"))
        return real_write(store_, task, values, held_only)

    with patch.object(workflows, "_write_campaign_task", side_effect=late_write_fails):
        finished = workflows._finish_campaign_task(store, task_id, "completed", (), results={"x": {}})

    assert finished is False
