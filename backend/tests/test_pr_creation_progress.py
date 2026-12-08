"""
Tests for PR campaign async creation progress and status reporting.

Verifies:
- GET /api/create-pull-requests/{task_id} returns task state
- The progress callback records each target's step/status/error on the task
- Task not found returns 404
- Completed state includes results and prs_created
- Workflow filenames for both standard and reusable workflows are tracked
"""

import sys
import os
import json
import uuid

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest
from fastapi.testclient import TestClient

import workflows
from main import app
from models import Account, PrCampaignTask, Project
from tests.conftest import TestingSessionLocal
from workflows import PROGRESS_OPENING_PR

USER = "pr-progress-user"
REPO_A = "org/repo-a on main"
STATUS_PATH = "/api/create-pull-requests/{}"

client = TestClient(app)


@pytest.fixture(autouse=True)
def signed_in(authenticate_client):
    """The status route only shows a task to the user who started it (#1606)."""
    db = TestingSessionLocal()
    try:
        db.add(Account(github_user=USER, github_email=f"{USER}@example.com", account_type="free"))
        db.commit()
    finally:
        db.close()
    authenticate_client(client, USER, TestingSessionLocal)


def _task(started_by: str = USER, status: str = "running", repos=None, results=None, **fields) -> str:
    """A campaign task row, on a project of its own."""
    db = TestingSessionLocal()
    try:
        owner = db.query(Account).filter(Account.github_user == USER).one()
        project = Project(project_name=f"progress-{uuid.uuid4().hex[:8]}", user_id=owner.user_id, project_type="standard")
        db.add(project)
        db.flush()
        task_id = str(uuid.uuid4())
        now = workflows._utcnow()
        active = project.project_id if status in ("queued", "running") else None
        db.add(PrCampaignTask(
            task_id=task_id, project_id=project.project_id, started_by=started_by, mode="async",
            status=status, selection="[]", repos=json.dumps(repos or {}), results=json.dumps(results or {}),
            prs_created=fields.pop("prs_created", 0), active_project_id=active,
            heartbeat_at=fields.pop("heartbeat_at", now), created_at=now, **fields,
        ))
        db.commit()
        return task_id
    finally:
        db.close()


def _stored_repos(task_id: str) -> dict:
    db = TestingSessionLocal()
    try:
        return json.loads(db.get(PrCampaignTask, task_id).repos)
    finally:
        db.close()


def test_task_not_found_returns_404():
    resp = client.get(STATUS_PATH.format("nonexistent-task-id"))
    assert resp.status_code == 404
    assert "Task not found" in resp.json()["detail"]


def test_running_task_returns_repos_progress():
    task_id = _task(repos={
        REPO_A: {"step": "Creating branch", "status": "running", "error": None},
        "org/repo-b on main": {"step": "Pending", "status": "pending", "error": None},
    })

    resp = client.get(STATUS_PATH.format(task_id))
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "running"
    assert data["repos"][REPO_A]["step"] == "Creating branch"
    assert data["repos"][REPO_A]["status"] == "running"
    assert data["repos"]["org/repo-b on main"]["status"] == "pending"


def test_completed_task_includes_results_and_pr_count():
    task_id = _task(
        status="completed",
        repos={REPO_A: {"step": PROGRESS_OPENING_PR, "status": "completed", "error": None}},
        results={REPO_A: {
            "status": "pr_created",
            "pr_number": 42,
            "pr_url": "https://github.com/org/repo-a/pull/42",
            "branch_name": "actions-manager/CMP-main-42",
        }},
        prs_created=1,
    )

    data = client.get(STATUS_PATH.format(task_id)).json()
    assert data["status"] == "completed"
    assert data["prs_created"] == 1
    assert data["results"][REPO_A]["pr_number"] == 42


def test_error_task_includes_error_message():
    task_id = _task(
        status="error",
        repos={REPO_A: {"step": PROGRESS_OPENING_PR, "status": "error", "error": "GitHub returned 422"}},
        error="Failed during PR creation",
    )

    data = client.get(STATUS_PATH.format(task_id)).json()
    assert data["status"] == "error"
    assert data["error"] == "Failed during PR creation"
    assert data["repos"][REPO_A]["error"] == "GitHub returned 422"


def test_progress_callback_updates_repo_state():
    task_id = _task()
    holder = TestingSessionLocal()
    progress = workflows._CampaignProgress(workflows._task_store(holder), task_id)
    try:
        progress(REPO_A, "Creating branch", "running")
        assert _stored_repos(task_id)[REPO_A] == {"step": "Creating branch", "status": "running", "error": None}

        progress(REPO_A, "Committing files", "running")
        assert _stored_repos(task_id)[REPO_A]["step"] == "Committing files"

        progress(REPO_A, PROGRESS_OPENING_PR, "completed")
        progress("org/am-reuseable-workflow on main", "Creating branch", "running")
        progress("org/am-reuseable-workflow on main", PROGRESS_OPENING_PR, "error", "Branch already exists")
    finally:
        holder.close()

    stored = _stored_repos(task_id)
    assert stored[REPO_A]["status"] == "completed"
    assert stored["org/am-reuseable-workflow on main"]["status"] == "error"
    assert stored["org/am-reuseable-workflow on main"]["error"] == "Branch already exists"


def test_repo_key_format_includes_target_branch():
    """Repo keys use the format 'repo_name on target_branch' for standard and reusable workflows."""
    done = {"step": PROGRESS_OPENING_PR, "status": "completed", "error": None}
    task_id = _task(status="completed", prs_created=3, repos={
        "whatsupdawg/test1 on main": done,
        "whatsupdawg/test2 on develop": done,
        "whatsupdawg/am-reuseable-workflow on main": done,
    })

    data = client.get(STATUS_PATH.format(task_id)).json()
    assert "whatsupdawg/test1 on main" in data["repos"]
    assert "whatsupdawg/test2 on develop" in data["repos"]
    assert "whatsupdawg/am-reuseable-workflow on main" in data["repos"]


def test_another_users_task_is_not_found():
    task_id = _task(started_by="someone-else")

    resp = client.get(STATUS_PATH.format(task_id))

    assert resp.status_code == 404
    assert "someone-else" not in resp.text


def test_a_task_whose_worker_stopped_reports_its_outcome_unknown():
    task_id = _task(heartbeat_at=workflows._utcnow() - workflows.CAMPAIGN_STALE_AFTER * 2)

    data = client.get(STATUS_PATH.format(task_id)).json()

    assert data["status"] == "error"
    assert data["error"] == workflows.CAMPAIGN_INTERRUPTED


def test_a_task_finished_more_than_30_days_ago_is_gone():
    long_ago = workflows._utcnow() - workflows.CAMPAIGN_TASK_RETENTION - workflows.CAMPAIGN_STALE_AFTER
    task_id = _task(status="completed", finished_at=long_ago)

    assert client.get(STATUS_PATH.format(task_id)).status_code == 404
