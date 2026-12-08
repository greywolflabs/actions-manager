"""The MCP endpoint (#1604): its tool set, decided by the app's own auth.

Each tool call goes through the real MCP protocol on /mcp, which runs the
underlying route in-process with the client's Authorization header. The token
an MCP client uses comes from POST /auth/mcp-token (#2485). save_workflows
(#1605) writes drafts to the database; deploy_workflows and get_deploy_status
(#1606) open pull requests, with GitHub replaced by a fake campaign here.
"""
import threading
from datetime import datetime, timezone
from unittest.mock import patch

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import auth
import workflows
from auth import SESSION_COOKIE_NAME, create_auth_session
from database import get_db
from main import app
from mcp_server import DEPLOY_TOOLS, EXPOSED_OPERATIONS, OPERATION_ACCESS, mount_mcp
from models import Account, AuthSession, Base, PrCampaignTask, PrCampaignTaskRequest, Project, ProjectMembership, ProjectWorkflow, Workflow, WorkspaceMember

# A file, not one shared in-memory connection: deploys run on their own thread
# and write the campaign task through sessions of their own (#2494). On one
# shared connection a session's rollback on one thread undoes another's write.
engine = create_engine("sqlite:///./test_mcp_server.db", connect_args={"check_same_thread": False})
TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

USER = "mcp-user"
MCP_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


def override_get_db():
    db = TestingSessionLocal()
    try:
        yield db
    finally:
        db.close()


@pytest.fixture(scope="module")
def client():
    # The context manager runs the app's lifespan, which starts the MCP
    # session manager; /mcp refuses requests without it.
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    with patch.dict(app.dependency_overrides, {get_db: override_get_db}), \
            patch.object(app.state, "middleware_db_factory", TestingSessionLocal), \
            patch("mode_validation.validate_startup_configuration"), \
            TestClient(app) as test_client:
        yield test_client
    Base.metadata.drop_all(bind=engine)


def _member_session(name: str, workspace_role: str = "admin") -> str:
    """A workspace member and a session token for them."""
    db = TestingSessionLocal()
    try:
        account = Account(github_user=name, github_email=f"{name}@example.com", account_type="free")
        db.add(account)
        db.flush()
        db.add(WorkspaceMember(user_id=account.user_id, workspace_role=workspace_role))
        db.commit()
        return create_auth_session(name, db)
    finally:
        db.close()


@pytest.fixture(scope="module")
def token(client):
    return _member_session(USER)


@pytest.fixture(autouse=True)
def fresh_auth_throttle():
    auth.auth_rate_limiter._hits.clear()


def _cookie(token: str) -> dict:
    return {"Cookie": f"{SESSION_COOKIE_NAME}={token}"}


def _mint(client, cookie_token=None, headers=None):
    cookie = _cookie(cookie_token) if cookie_token else {}
    return client.post("/auth/mcp-token", headers={**cookie, **(headers or {})})


def _bearer(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _rpc(client, method, params=None, headers=None):
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
    return client.post("/mcp", json=body, headers={**MCP_HEADERS, **(headers or {})})


def _call_tool(client, name, arguments, auth=None) -> dict:
    headers = _bearer(auth) if auth else {}
    response = _rpc(client, "tools/call", {"name": name, "arguments": arguments}, headers)
    assert response.status_code == 200, response.text
    return response.json()["result"]


def test_lists_only_the_exposed_tools(client):
    tools = _rpc(client, "tools/list").json()["result"]["tools"]

    assert sorted(t["name"] for t in tools) == sorted(EXPOSED_OPERATIONS | set(DEPLOY_TOOLS))


def test_tool_call_without_a_session_is_refused(client, token):
    result = _call_tool(client, "list_projects", {})

    assert result["isError"] is True
    assert "HTTP error 401" in result["content"][0]["text"]


def test_tool_call_with_a_session_returns_what_the_route_returns(client, token):
    direct = client.get("/api/projects/", headers=_bearer(token))
    assert direct.status_code == 200

    result = _call_tool(client, "list_projects", {}, auth=token)

    assert result["isError"] is False
    # fastmcp wraps a non-object response as {"result": ...}.
    assert result["structuredContent"]["result"] == direct.json()


def test_routes_added_after_mounting_still_reach_openapi():
    # cloud.app includes its routers after main mounts /mcp.
    later_app = FastAPI()
    mount_mcp(later_app)
    later_app.add_api_route("/later", lambda: None)

    assert "/later" in later_app.openapi()["paths"]


def test_minting_without_a_session_is_refused(client):
    assert _mint(client).status_code == 401


def test_a_bearer_caller_cannot_mint_its_own_replacement(client, token):
    response = _mint(client, headers=_bearer(token))

    assert response.status_code == 403


def test_minting_is_throttled(client, token):
    with patch.object(auth.auth_rate_limiter, "check", return_value=False):
        response = _mint(client, cookie_token=token)

    assert response.status_code == 429


def test_the_browser_session_gets_a_separate_uncached_token(client, token):
    response = _mint(client, cookie_token=token)

    assert response.status_code == 200
    body = response.json()
    assert body["token"] != token
    assert datetime.fromisoformat(body["expires_at"]) > datetime.now(timezone.utc)
    assert response.headers["Cache-Control"] == "no-store"


def test_the_token_works_on_mcp_after_the_browser_signs_out(client):
    browser = _member_session("mcp-browser")
    mcp_token = _mint(client, cookie_token=browser).json()["token"]

    client.post("/auth/logout", headers=_cookie(browser))
    client.cookies.clear()
    assert client.get("/api/projects/", headers=_bearer(browser)).status_code == 401

    result = _call_tool(client, "list_projects", {}, auth=mcp_token)
    assert result["isError"] is False


def test_a_read_only_member_gets_a_token(client):
    read_only = _member_session("mcp-read-only", workspace_role="read_only")

    response = _mint(client, cookie_token=read_only)

    assert response.status_code == 200


WORKFLOW_YAML = "name: ci\non: push\njobs:\n  build:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo hi\n"


def _project(owner: str, name: str, grants: dict | None = None) -> int:
    """A Caller Workflow Project owned by *owner*, with *grants* of {user: project_role}."""
    db = TestingSessionLocal()
    try:
        ids = {a.github_user: a.user_id for a in db.query(Account)}
        project = Project(project_name=name, user_id=ids[owner], project_type="standard")
        db.add(project)
        db.flush()
        for user, role in (grants or {}).items():
            db.add(ProjectMembership(user_id=ids[user], project_id=project.project_id, project_role=role))
        db.commit()
        return project.project_id
    finally:
        db.close()


def _workflow_names(project_id: int) -> list:
    db = TestingSessionLocal()
    try:
        rows = (
            db.query(Workflow.workflow_name)
            .join(ProjectWorkflow, ProjectWorkflow.workflow_id == Workflow.workflow_id)
            .filter(ProjectWorkflow.project_id == project_id)
        )
        return [name for (name,) in rows]
    finally:
        db.close()


def _save(client, token: str, project_name: str) -> dict:
    arguments = {"project_name": project_name, "workflows": [{"name": "ci", "content": WORKFLOW_YAML}]}
    return _call_tool(client, "save_workflows", arguments, auth=token)


def test_an_editor_saves_a_draft_through_mcp(client):
    owner = _member_session("save-owner")
    project_id = _project("save-owner", "save-ok")

    result = _save(client, owner, "save-ok")

    assert result["isError"] is False
    assert result["structuredContent"]["pr_state"] == "draft"
    assert _workflow_names(project_id) == ["ci"]


def test_a_read_only_member_cannot_save_through_mcp(client):
    # Granted editor on the project, so only the workspace role can refuse it:
    # WriteProtectionMiddleware has to fire on the in-process call too.
    _member_session("save-owner-ro")
    read_only = _member_session("save-read-only", workspace_role="read_only")
    project_id = _project("save-owner-ro", "save-ro", {"save-read-only": "project_editor"})

    result = _save(client, read_only, "save-ro")

    assert result["isError"] is True
    assert "HTTP error 403" in result["content"][0]["text"]
    assert "Read-only users cannot perform write operations" in result["content"][0]["text"]
    assert _workflow_names(project_id) == []


def test_a_project_viewer_cannot_save_through_mcp(client):
    _member_session("save-owner-viewer")
    viewer = _member_session("save-viewer", workspace_role="member")
    project_id = _project("save-owner-viewer", "save-viewed", {"save-viewer": "project_viewer"})

    result = _save(client, viewer, "save-viewed")

    assert result["isError"] is True
    assert "HTTP error 403" in result["content"][0]["text"]
    assert _workflow_names(project_id) == []


class _FakeCampaign:
    """Stands in for the background campaign, so no test reaches GitHub.

    It runs on the campaign's own thread and stays "running" until released.
    """

    def __init__(self, finish: bool):
        self.release = threading.Event()
        self.started = threading.Event()
        self.done = threading.Event()
        if finish:
            self.release.set()
        self.payloads = []

    def __call__(self, task_id, payload, _github_user, store):
        self.payloads.append(payload)
        workflows._update_campaign_task(store, task_id, status="running")
        self.started.set()
        self.release.wait(timeout=10)
        workflows._finish_campaign_task(store, task_id, "completed", prs_created=2)
        self.done.set()


def _clear_campaign_tasks() -> None:
    db = TestingSessionLocal()
    try:
        db.query(PrCampaignTaskRequest).delete()
        db.query(PrCampaignTask).delete()
        db.commit()
    finally:
        db.close()


_DEPLOYERS = []


def _deployer(name: str, workspace_role: str = "admin") -> str:
    """A session for *name*, with the GitHub token a campaign needs."""
    workflows.user_tokens[name] = "gho_fake"
    _DEPLOYERS.append(name)
    return _member_session(name, workspace_role=workspace_role)


@pytest.fixture
def campaign(request):
    fake = _FakeCampaign(finish=getattr(request, "param", True))
    with patch.object(workflows, "_run_create_pull_requests_async", fake):
        yield fake
    fake.release.set()
    fake.done.wait(timeout=5)
    _clear_campaign_tasks()
    while _DEPLOYERS:
        workflows.user_tokens.pop(_DEPLOYERS.pop(), None)


def _deploy(client, token: str, project: str, **arguments) -> dict:
    arguments.setdefault("request_id", "r-1")
    return _call_tool(client, "deploy_workflows", {"project_name": project, **arguments}, auth=token)


def _status(client, token: str, task_id: str) -> dict:
    return _call_tool(client, "get_deploy_status", {"task_id": task_id}, auth=token)


def _finished(campaign) -> None:
    assert campaign.done.wait(timeout=5)


def test_deploy_returns_a_task_that_the_status_tool_follows(client, campaign):
    token = _deployer("deploy-owner")
    _project("deploy-owner", "deploy-ok")

    started = _deploy(client, token, "deploy-ok", selected_workflows=["ci"])
    _finished(campaign)
    status = _status(client, token, started["structuredContent"]["task_id"])

    assert started["isError"] is False
    assert status["structuredContent"]["status"] == "completed"
    assert status["structuredContent"]["prs_created"] == 2
    sent = campaign.payloads[0]
    assert sent.async_mode is True
    assert sent.selected_custom_file_ids == []
    assert sent.selected_workflows == ["ci"]


@pytest.mark.parametrize("campaign", [False], indirect=True)
def test_deploy_returns_while_the_campaign_is_still_running(client, campaign):
    # An in-process call waits for FastAPI BackgroundTasks, so a campaign
    # scheduled as one held deploy_workflows open until it finished.
    token = _deployer("deploy-slow")
    _project("deploy-slow", "deploy-slow")

    started = _deploy(client, token, "deploy-slow")
    assert campaign.started.wait(timeout=5)
    status = _status(client, token, started["structuredContent"]["task_id"])

    assert status["structuredContent"]["status"] == "running"
    assert not campaign.done.is_set()


def test_the_status_hides_how_retries_are_matched(client, campaign):
    token = _deployer("deploy-private-keys")
    _project("deploy-private-keys", "deploy-keys")

    task_id = _deploy(client, token, "deploy-keys")["structuredContent"]["task_id"]
    _finished(campaign)
    status = _status(client, token, task_id)["structuredContent"]

    assert "request_ids" not in status
    assert "selection" not in status


def test_deploy_requires_a_request_id(client, campaign):
    token = _deployer("deploy-no-id")
    _project("deploy-no-id", "deploy-no-id")

    result = _call_tool(client, "deploy_workflows", {"project_name": "deploy-no-id"}, auth=token)

    assert result["isError"] is True
    assert "request_id" in result["content"][0]["text"]
    assert campaign.payloads == []


def test_a_retry_with_the_same_request_id_joins_the_finished_task(client, campaign):
    token = _deployer("deploy-retry")
    _project("deploy-retry", "deploy-retried")

    first = _deploy(client, token, "deploy-retried")["structuredContent"]
    _finished(campaign)
    again = _deploy(client, token, "deploy-retried")["structuredContent"]

    assert again["task_id"] == first["task_id"]
    assert again["joined_existing"] is True
    assert len(campaign.payloads) == 1


def test_a_request_id_reused_for_a_different_selection_is_refused(client, campaign):
    token = _deployer("deploy-reused")
    _project("deploy-reused", "deploy-reused")
    _deploy(client, token, "deploy-reused", selected_workflows=["ci"])
    _finished(campaign)

    result = _deploy(client, token, "deploy-reused", selected_workflows=["release"])

    assert result["isError"] is True
    assert "HTTP 409" in result["content"][0]["text"]
    assert len(campaign.payloads) == 1


@pytest.mark.parametrize("campaign", [False], indirect=True)
def test_the_same_selection_resubmitted_while_it_runs_joins_it(client, campaign):
    token = _deployer("deploy-twice")
    _project("deploy-twice", "deploy-running")
    first = _deploy(client, token, "deploy-running", request_id="first")["structuredContent"]

    again = _deploy(client, token, "deploy-running", request_id="second")["structuredContent"]
    campaign.release.set()
    _finished(campaign)
    retried = _deploy(client, token, "deploy-running", request_id="second")["structuredContent"]

    assert again["task_id"] == first["task_id"]
    assert retried["task_id"] == first["task_id"]
    assert len(campaign.payloads) == 1


@pytest.mark.parametrize("campaign", [False], indirect=True)
def test_a_different_selection_while_one_runs_is_refused(client, campaign):
    # Joining would report the second selection as deployed when it never was.
    token = _deployer("deploy-other-selection")
    _project("deploy-other-selection", "deploy-busy")
    _deploy(client, token, "deploy-busy", request_id="a", selected_workflows=["ci"])

    result = _deploy(client, token, "deploy-busy", request_id="b", selected_workflows=["release"])

    assert result["isError"] is True
    assert "HTTP 409: A deployment of this project is already running." in result["content"][0]["text"]
    assert len(campaign.payloads) == 1


def test_a_retry_after_an_error_joins_the_errored_task_and_a_new_id_starts_another(client, campaign):
    token = _deployer("deploy-errored")
    _project("deploy-errored", "deploy-errored")
    first = _deploy(client, token, "deploy-errored")["structuredContent"]
    _finished(campaign)
    db = TestingSessionLocal()
    try:
        db.query(PrCampaignTask).filter(PrCampaignTask.task_id == first["task_id"]).update({"status": "error"})
        db.commit()
    finally:
        db.close()

    again = _deploy(client, token, "deploy-errored")["structuredContent"]
    fresh = _deploy(client, token, "deploy-errored", request_id="r-2")["structuredContent"]

    assert again["task_id"] == first["task_id"]
    assert again["status"] == "error"
    assert fresh["task_id"] != first["task_id"]


def test_simultaneous_submissions_start_one_campaign(client):
    # The lock is what stops two threadpool requests both finding no task.
    _member_session("racer")
    project_id = _project("racer", "race")
    payload = workflows.CreatePullRequestsRequest(project_name="race", async_mode=True, request_id="same")
    holder = TestingSessionLocal()
    store = workflows._task_store(holder)
    barrier = threading.Barrier(8)
    task_ids = []

    def submit():
        barrier.wait()
        task_ids.append(workflows._start_or_join_campaign_task(store, project_id, "racer", payload, "async"))

    threads = [threading.Thread(target=submit) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)
    try:
        assert len({task_id for task_id, _status, _joined in task_ids}) == 1
        assert sum(1 for _task_id, _status, joined in task_ids if not joined) == 1
    finally:
        holder.close()
        _clear_campaign_tasks()


@pytest.mark.parametrize("campaign", [False], indirect=True)
def test_the_ui_cannot_deploy_another_selection_while_an_mcp_deploy_runs(client, campaign):
    # The UI posts async_mode with its own selection; joining would mark that
    # selection under review although only the MCP one was deployed.
    token = _deployer("deploy-ui-overlap")
    _project("deploy-ui-overlap", "deploy-overlap")
    _deploy(client, token, "deploy-overlap", selected_workflows=["ci"])

    ui = client.post("/api/create-pull-requests", headers=_bearer(token), json={
        "project_name": "deploy-overlap", "selected_workflows": ["release"], "async_mode": True})

    assert ui.status_code == 409, ui.text
    assert len(campaign.payloads) == 1


@pytest.mark.parametrize("campaign", [False], indirect=True)
def test_a_synchronous_campaign_is_refused_while_an_mcp_deploy_runs(client, campaign):
    # Workflow import, drift restore and direct API calls run synchronously.
    token = _deployer("deploy-sync-overlap")
    _project("deploy-sync-overlap", "deploy-sync")
    _deploy(client, token, "deploy-sync", selected_workflows=["ci"])

    with patch.object(workflows, "_ensure_preflight_allows_campaign") as preflight:
        sync = client.post("/api/create-pull-requests", headers=_bearer(token), json={
            "project_name": "deploy-sync", "selected_workflows": ["ci"]})

    assert sync.status_code == 409, sync.text
    preflight.assert_not_called()


@pytest.mark.parametrize("campaign", [False], indirect=True)
def test_another_editor_cannot_start_a_second_running_deploy(client, campaign):
    owner = _deployer("deploy-first")
    other = _deployer("deploy-second", workspace_role="member")
    _project("deploy-first", "deploy-shared", {"deploy-second": "project_editor"})
    _deploy(client, owner, "deploy-shared")

    result = _deploy(client, other, "deploy-shared")

    assert result["isError"] is True
    assert "HTTP 409" in result["content"][0]["text"]
    assert len(campaign.payloads) == 1


def test_another_user_cannot_follow_someone_elses_deploy(client, campaign):
    owner = _deployer("deploy-mine")
    _project("deploy-mine", "deploy-private")
    task_id = _deploy(client, owner, "deploy-private")["structuredContent"]["task_id"]
    stranger = _member_session("deploy-stranger")

    result = _status(client, stranger, task_id)

    assert result["isError"] is True
    assert "Task not found" in result["content"][0]["text"]


def test_an_unknown_task_is_not_found(client, campaign):
    token = _member_session("deploy-unknown")

    result = _status(client, token, "no-such-task")

    assert result["isError"] is True
    assert "HTTP 404: Task not found" in result["content"][0]["text"]


def test_a_read_only_member_cannot_deploy(client, campaign):
    _member_session("deploy-ro-owner")
    read_only = _member_session("deploy-read-only", workspace_role="read_only")
    _project("deploy-ro-owner", "deploy-ro", {"deploy-read-only": "project_editor"})

    result = _deploy(client, read_only, "deploy-ro")

    assert result["isError"] is True
    assert "HTTP 403" in result["content"][0]["text"]
    assert campaign.payloads == []


# Scoped, listable, revocable MCP tokens (#2495).

TOKENS_PATH = "/auth/mcp-tokens"


def _issue(client, browser: str, access=None, label=None) -> dict:
    """An MCP token minted from *browser*'s web session."""
    body = {key: value for key, value in {"access": access, "label": label}.items() if value is not None}
    response = client.post("/auth/mcp-token", json=body, headers=_cookie(browser))
    assert response.status_code == 200, response.text
    return response.json()


def _revoke(client, browser: str, token_id: int):
    return client.delete(f"{TOKENS_PATH}/{token_id}", headers=_cookie(browser))


def _listed(client, browser: str) -> list:
    response = client.get(TOKENS_PATH, headers=_cookie(browser))
    assert response.status_code == 200, response.text
    return response.json()


def _error_text(result: dict) -> str:
    assert result["isError"] is True
    return result["content"][0]["text"]


def _api_routes(routes):
    """Every APIRoute, including those inside included routers."""
    for route in routes:
        if isinstance(route, APIRoute):
            yield route
        elif hasattr(route, "original_router"):
            yield from _api_routes(route.original_router.routes)


def test_every_operation_an_mcp_token_may_call_is_one_endpoint():
    endpoints = {}
    for route in _api_routes(app.router.routes):
        endpoints.setdefault(route.operation_id or route.name, set()).add(route.endpoint)

    assert EXPOSED_OPERATIONS <= set(OPERATION_ACCESS)
    # A second endpoint sharing an allowed name would be reachable by MCP tokens too.
    assert {key: len(endpoints.get(key, ())) for key in OPERATION_ACCESS} == dict.fromkeys(OPERATION_ACCESS, 1)


def test_a_token_is_read_only_unless_asked_otherwise(client):
    issued = _issue(client, _member_session("scope-default"))

    assert issued["access"] == "read"
    assert issued["label"] is None


def test_a_read_token_reads_but_cannot_save_or_deploy(client, campaign):
    browser = _deployer("scope-read")
    project_id = _project("scope-read", "scope-read-p")
    token = _issue(client, browser)["token"]

    listed = _call_tool(client, "list_projects", {}, auth=token)
    saved = _save(client, token, "scope-read-p")
    deployed = _deploy(client, token, "scope-read-p")

    assert listed["isError"] is False
    assert "this needs drafts" in _error_text(saved)
    assert "this needs deploy" in _error_text(deployed)
    assert _workflow_names(project_id) == []
    assert campaign.payloads == []


def test_a_drafts_token_saves_but_cannot_deploy(client, campaign):
    browser = _deployer("scope-drafts")
    project_id = _project("scope-drafts", "scope-drafts-p")
    token = _issue(client, browser, access="drafts")["token"]

    saved = _save(client, token, "scope-drafts-p")
    deployed = _deploy(client, token, "scope-drafts-p")

    assert saved["isError"] is False
    assert _workflow_names(project_id) == ["ci"]
    assert "this needs deploy" in _error_text(deployed)
    assert campaign.payloads == []


def test_a_deploy_token_deploys_and_follows_the_deployment(client, campaign):
    browser = _deployer("scope-deploy")
    _project("scope-deploy", "scope-deploy-p")
    token = _issue(client, browser, access="deploy")["token"]

    started = _deploy(client, token, "scope-deploy-p")
    _finished(campaign)
    status = _status(client, token, started["structuredContent"]["task_id"])

    assert started["isError"] is False
    assert status["structuredContent"]["status"] == "completed"


@pytest.mark.parametrize("user, method, path", [
    ("scope-beyond", "GET", "/api/user/scope-beyond"),
    ("scope-beyond-del", "DELETE", "/api/projects/scope-beyond-p"),
])
def test_an_mcp_token_is_refused_beyond_the_tools_routes(client, user, method, path):
    token = _issue(client, _member_session(user), access="deploy")["token"]

    response = client.request(method, path, headers=_bearer(token))

    assert response.status_code == 403
    assert response.json()["detail"] == auth.MCP_TOKEN_ACCESS_DENIED


def test_an_mcp_token_sent_as_the_cookie_is_held_to_the_same_routes(client):
    token = _issue(client, _member_session("scope-cookie"), access="deploy")["token"]
    client.cookies.clear()

    allowed = client.get("/api/projects/", headers=_cookie(token))
    refused = client.get("/api/user/scope-cookie", headers=_cookie(token))

    assert allowed.status_code == 200
    assert refused.status_code == 403


def test_an_mcp_token_cannot_sign_out(client):
    token = _issue(client, _member_session("scope-logout"))["token"]

    response = client.post("/auth/logout", headers=_bearer(token))

    assert response.status_code == 403
    assert _call_tool(client, "list_projects", {}, auth=token)["isError"] is False


@pytest.mark.parametrize("how", ["add_api_route", "include_router"])
def test_a_route_added_after_mounting_refuses_an_mcp_token(client, how, monkeypatch):
    # cloud.app includes its routers after main mounts /mcp. The handler has no
    # auth of its own, so only the middleware and the app-wide dependency stand
    # between it and the token.
    path = f"/api/zz-added-later-{how}"
    # A copy to add to, put back afterwards, so the route leaves the shared app.
    monkeypatch.setattr(app.router, "routes", list(app.router.routes))
    monkeypatch.setattr(app, "openapi_schema", app.openapi_schema)

    def added_later():
        return {"ok": True}

    if how == "add_api_route":
        app.add_api_route(path, added_later)
    else:
        later = APIRouter()
        later.add_api_route(path, added_later)
        app.include_router(later)
    token = _issue(client, _member_session(f"scope-later-{how}"), access="deploy")["token"]
    refused = client.get(path, headers=_bearer(token))
    browser_allowed = client.get(path, headers=_bearer(_member_session(f"scope-later-browser-{how}")))

    assert browser_allowed.status_code == 200
    assert refused.status_code == 403
    assert refused.json()["detail"] == auth.MCP_TOKEN_ACCESS_DENIED


def test_an_mcp_token_reads_the_rest_api_behind_its_tools(client):
    token = _issue(client, _member_session("scope-rest"))["token"]

    assert client.get("/api/projects/", headers=_bearer(token)).status_code == 200


@pytest.mark.parametrize("user, extra", [
    ("direct-sync", {"async_mode": False, "selected_custom_file_ids": []}),
    ("direct-custom-files", {"async_mode": True}),
    ("direct-codeowners", {"async_mode": True, "selected_custom_file_ids": [], "include_codeowners": True}),
    ("direct-no-request-id", {"async_mode": True, "selected_custom_file_ids": [], "request_id": None}),
])
def test_an_mcp_token_deploys_no_more_than_the_tool_sends(client, campaign, user, extra):
    token = _issue(client, _deployer(user), access="deploy")["token"]
    _project(user, f"{user}-p")

    response = client.post(
        "/api/create-pull-requests",
        json={"project_name": f"{user}-p", "request_id": "r-direct", **extra},
        headers=_bearer(token),
    )

    assert response.status_code == 403
    assert "workflows only" in response.json()["detail"]
    assert campaign.payloads == []


@pytest.mark.parametrize("method, path", [
    ("POST", "/auth/mcp-token"),
    ("GET", TOKENS_PATH),
    ("DELETE", f"{TOKENS_PATH}/1"),
])
def test_an_mcp_token_cannot_manage_tokens(client, method, path):
    token = _issue(client, _member_session(f"manage-{method.lower()}"), access="deploy")["token"]

    response = client.request(method, path, headers=_bearer(token))

    assert response.status_code == 403


def _legacy_session(name: str) -> str:
    """A session from before kinds existed: a sign-in or an old MCP token."""
    _member_session(name)
    db = TestingSessionLocal()
    try:
        return create_auth_session(name, db, kind=auth.SESSION_KIND_LEGACY)
    finally:
        db.close()


def test_a_legacy_session_keeps_working_but_cannot_manage_tokens(client):
    legacy = _legacy_session("legacy-user")
    client.cookies.clear()

    reads = client.get("/api/projects/", headers=_cookie(legacy))
    minted = client.post("/auth/mcp-token", json={}, headers=_cookie(legacy))
    listed = client.get(TOKENS_PATH, headers=_cookie(legacy))

    assert reads.status_code == 200
    assert minted.status_code == 403
    assert "sign in again" in minted.json()["detail"]
    assert listed.status_code == 403


def test_the_list_shows_only_the_callers_working_mcp_tokens(client):
    browser = _member_session("list-owner")
    kept = _issue(client, browser, access="drafts", label="  laptop  ")
    revoked = _issue(client, browser)
    expired = _issue(client, browser)
    _issue(client, _member_session("list-other"))
    _revoke(client, browser, revoked["id"])
    db = TestingSessionLocal()
    try:
        db.query(AuthSession).filter(AuthSession.id == expired["id"]).update(
            {"expires_at": datetime(2000, 1, 1)})
        db.commit()
    finally:
        db.close()

    listed = _listed(client, browser)

    assert [entry["id"] for entry in listed] == [kept["id"]]
    assert listed[0]["label"] == "laptop"
    assert listed[0]["access"] == "drafts"
    assert "token" not in listed[0]


def test_a_revoked_token_is_refused_on_its_next_call(client):
    browser = _member_session("revoke-owner")
    issued = _issue(client, browser)
    assert _call_tool(client, "list_projects", {}, auth=issued["token"])["isError"] is False

    first = _revoke(client, browser, issued["id"])
    again = _revoke(client, browser, issued["id"])
    result = _call_tool(client, "list_projects", {}, auth=issued["token"])

    assert first.status_code == 200
    assert again.status_code == 200
    assert "HTTP error 401" in _error_text(result)


def test_someone_elses_token_or_a_browser_session_cannot_be_revoked(client):
    owner = _member_session("revoke-mine")
    issued = _issue(client, owner)
    stranger = _member_session("revoke-stranger")
    db = TestingSessionLocal()
    try:
        browser_id = db.query(AuthSession.id).filter(AuthSession.github_user == "revoke-mine").order_by(
            AuthSession.id).first()[0]
    finally:
        db.close()

    assert _revoke(client, stranger, issued["id"]).status_code == 404
    assert _revoke(client, owner, browser_id).status_code == 404
    assert _call_tool(client, "list_projects", {}, auth=issued["token"])["isError"] is False


def test_only_a_browser_session_opens_the_websocket(client):
    import main as main_module

    browser = _member_session("ws-user")
    token = _issue(client, browser)["token"]
    client.cookies.clear()
    with patch.object(main_module, "SessionLocal", TestingSessionLocal):
        with client.websocket_connect("/ws", headers=_cookie(browser)) as socket:
            socket.send_text("hi")
            assert socket.receive_text() == "Message received: hi"
        with pytest.raises(WebSocketDisconnect), client.websocket_connect("/ws", headers=_cookie(token)) as socket:
            socket.receive_text()
