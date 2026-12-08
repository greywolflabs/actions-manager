"""MCP endpoint for Claude, Copilot and other MCP clients (#1604).

fastmcp runs each tool call in-process against this same app, so
WriteProtectionMiddleware and the session checks in auth.py decide every call
exactly as they do for the UI.
"""
from typing import Annotated, Optional

import httpx2
from fastapi import FastAPI
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_http_headers
from fastmcp.server.providers.openapi import MCPType
from fastmcp.utilities.lifespan import combine_lifespans
from mcp.types import ToolAnnotations
from pydantic import Field

# Generated from the routes. save_workflows writes drafts to the database only;
# deploying is the hand-written pair below.
EXPOSED_OPERATIONS = frozenset({
    "list_projects",
    "get_project",
    "list_repos",
    "get_project_drift",
    "get_workflow_drift",
    "save_workflows",
})
DEPLOY_TOOLS = ("deploy_workflows", "get_deploy_status")

# An MCP token's access levels, each including the ones before it (#2495).
TOKEN_ACCESS = ("read", "drafts", "deploy")
# The routes behind the tools, by operation id or endpoint name, and the least
# access each needs. An MCP token is refused on every other route, so sending it
# to the REST API directly reaches no more than the tools do.
OPERATION_ACCESS = {
    **dict.fromkeys(EXPOSED_OPERATIONS - {"save_workflows"}, "read"),
    "save_workflows": "drafts",
    "get_create_pull_requests_status": "read",
    "create_pull_requests_route": "deploy",
}

DEPLOY_DESCRIPTION = """Start deploying a project's workflows to GitHub. Returns at once with a task_id; it does not wait for the deployment to finish.

Then call get_deploy_status with that task_id every few seconds until its status is "completed" or "error".

This opens a pull request in each target repository. Nothing reaches a branch until someone merges it. Workflows renamed or deleted since the last deployment are removed from the repositories in those pull requests.

request_id is your own id for this deployment. Calling again with the same request_id and the same selection returns the same task instead of opening a second set of pull requests, so reuse it on any retry where you do not know whether the first call got through. Use a new request_id only when the user asks for a new deployment. After a status "error" or any outcome you cannot confirm, do not deploy again on your own: report it to the user and let them check the repositories on GitHub. While a deployment of the project is running, a call with a different selection, or from another user, fails with HTTP 409."""

STATUS_DESCRIPTION = """Report on a deployment started by deploy_workflows.

status "queued" or "running": call again in a few seconds. Most deployments finish within a few minutes; if one is still running after about 15 minutes, stop polling and give the user the task_id rather than deploying again.

status "completed": the deployment finished, but not necessarily everywhere. Each entry in results has its own status: an entry with a pr_url had its pull request opened or updated, and an entry with status "error" says why it failed. prs_created can be lower than the number of repositories, even zero. Report any failed repositories to the user.

status "error": error says why. Pull requests may already have been opened before it failed: results lists the outcomes that were recorded. Treat the outcome as unknown. A deployment whose server stopped responding ends this way once about 10 minutes have passed since its last sign of life, with an error that says so.

"Task not found" means the task_id is wrong, another user's, or the deployment finished more than 30 days ago.

Whenever the outcome is unknown, do not deploy again on your own. Give the user the task_id, the error and any pr_url from results, and let them check the repositories on GitHub. get_project can confirm pull requests were opened (a pr_state of "open" with workflows whose status is "under_review"), but it cannot rule them out: pull requests opened just before a failure may not be recorded there."""


class _ForwardCallerAuthorization(httpx2.Auth):
    """fastmcp strips Authorization from what it forwards; the routes need the
    caller's session token to decide who is asking."""

    def auth_flow(self, request: httpx2.Request):
        authorization = get_http_headers(include={"authorization"}).get("authorization")
        if authorization:
            request.headers["Authorization"] = authorization
        yield request


def _only_exposed(route, mcp_type: MCPType) -> MCPType:
    return mcp_type if route.operation_id in EXPOSED_OPERATIONS else MCPType.EXCLUDE


def _json_or_tool_error(response: httpx2.Response) -> dict:
    if response.status_code < 400:
        return response.json()
    try:
        detail = response.json().get("detail")
    except ValueError:
        detail = response.text
    raise ToolError(f"HTTP {response.status_code}: {detail}")


def _register_deploy_tools(mcp: FastMCP, client: httpx2.AsyncClient) -> None:
    async def deploy_workflows(
        project_name: str,
        request_id: Annotated[str, Field(
            min_length=1, max_length=100, description="Your id for this deployment; reuse it on any retry.")],
        project_id: Annotated[Optional[int], Field(
            description="Picks between projects of the same name owned by different people.")] = None,
        selected_repos: Annotated[Optional[list[str]], Field(
            description="owner/repo names. Omit for every repository in the project.")] = None,
        selected_workflows: Annotated[Optional[list[str]], Field(
            description="Caller workflow names. Omit for all of them.")] = None,
        selected_reusable_workflows: Annotated[Optional[list[str]], Field(
            description="Reusable workflow names. Omit for none.")] = None,
        campaign_name: Annotated[Optional[str], Field(max_length=200)] = None,
        campaign_description: Annotated[Optional[str], Field(max_length=2000)] = None,
    ) -> dict:
        body = {
            "project_name": project_name,
            "request_id": request_id,
            "project_id": project_id,
            "selected_repos": selected_repos,
            "selected_workflows": selected_workflows,
            "selected_reusable_workflows": selected_reusable_workflows,
            "campaign_name": campaign_name,
            "campaign_description": campaign_description,
            # Workflows only, and never the synchronous path: that would hold
            # this call open for the whole campaign.
            "selected_custom_file_ids": [],
            "include_codeowners": False,
            "async_mode": True,
        }
        return _json_or_tool_error(await client.post("/api/create-pull-requests", json=body))

    async def get_deploy_status(task_id: str) -> dict:
        return _json_or_tool_error(await client.get(f"/api/create-pull-requests/{task_id}"))

    # destructiveHint: the pull requests can remove files, so clients that
    # honour it ask the user first. Not every client does.
    mcp.tool(
        name="deploy_workflows",
        description=DEPLOY_DESCRIPTION,
        annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=True),
    )(deploy_workflows)
    mcp.tool(
        name="get_deploy_status",
        description=STATUS_DESCRIPTION,
        annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False),
    )(get_deploy_status)


def mount_mcp(app: FastAPI) -> None:
    mcp = FastMCP.from_fastapi(
        app,
        name="ActionsManager",
        route_map_fn=_only_exposed,
        httpx_client_kwargs={"auth": _ForwardCallerAuthorization()},
    )
    client = httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://fastapi", auth=_ForwardCallerAuthorization(),
    )
    _register_deploy_tools(mcp, client)
    # Stateless JSON: no per-client session to lose across workers or restarts.
    mcp_app = mcp.http_app(path="/mcp", stateless_http=True, json_response=True)
    app.add_route("/mcp", mcp_app)
    app.router.lifespan_context = combine_lifespans(app.router.lifespan_context, mcp_app.lifespan)
