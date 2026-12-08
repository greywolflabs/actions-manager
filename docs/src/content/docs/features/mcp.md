---
title: MCP Access
description: Connect Claude Code, Claude Desktop or GitHub Copilot to ActionsManager, so an AI assistant can read your projects, save workflow drafts and open pull requests that deploy them.
---

ActionsManager runs an [MCP](https://modelcontextprotocol.io) server, so an AI assistant such as
Claude or GitHub Copilot can work with your projects: look up drift, write a workflow, and open
the pull requests that deploy it.

The assistant acts as you, and only as far as its token allows. It sees the projects you can see
and can change only what both its token and your [project role](permissions.html) allow. Nothing it
does reaches a branch until someone merges one of its pull requests.

---

## Get a token

1. Open the menu under your name, top right, and choose **MCP Access**.
2. Choose what the token may do under **Access**:
   - **Read only** (the default): look up projects, repositories, drift and deployment status.
   - **Save drafts**: also save workflow drafts in ActionsManager.
   - **Deploy**: also open pull requests that deploy workflows.
3. Optionally give it a **Name**, such as the client and computer it is for, so you can tell your
   tokens apart later.
4. Click **Generate token**, and copy the token straight away. It is shown only once.

![The MCP Access page: the Access choice with Deploy picked, the Name field, the generated token with a copy button and its expiry date, a ready-to-copy claude mcp add command, and the Your tokens list with a Revoke button on each token](../assets/screenshots/mcp/mcp-access.png)

About the token:

- **It works like a sign-in, within its access.** Anyone holding it can do what the token allows, as
  you, so keep it out of shared files and chat. Give each client the least access it needs.
- **It reaches only the MCP tools.** Sent to the rest of the ActionsManager API, it is refused.
- **It expires.** By default after 7 days (`AUTH_SESSION_TTL_SECONDS` on the server). Generate a new
  one when it does.
- **Revoke it under Your tokens** on the MCP Access page. The list shows each working token's name,
  access, and when it was created and expires; its next call is refused. Signing out of the browser
  does not revoke it: it is a separate session.
- **An MCP client can't make, list or revoke tokens.** That happens only in the web app.

The server's address is your ActionsManager URL followed by `/mcp`, for example
`https://actions.example.com/mcp`. The examples below use that address; replace it with yours.

---

## Connect a client

### Claude Code

The MCP Access page shows this command with your address and token filled in:

```bash
claude mcp add --transport http actionsmanager https://actions.example.com/mcp \
  --header "Authorization: Bearer <token>"
```

Add `--scope user` to use it in every project. Check the connection with `claude mcp list`.

### Claude Desktop

**As a custom connector** (on Team and Enterprise an Owner adds it under **Organization settings ›
Connectors**; which plans allow custom connectors, and how many, is listed in
[Anthropic's guide](https://support.claude.com/en/articles/11175166-get-started-with-custom-connectors-using-remote-mcp)):

1. Go to **Customize › Connectors**, click **+ Add**, then **Add custom connector**.
2. Enter your `/mcp` address.
3. Under authentication choose **No sign in**, and under **Request headers** add
   `Authorization` with the value `Bearer <token>`.

The connection comes from Anthropic's cloud, not your computer, so this only works when your
ActionsManager is reachable from the internet over HTTPS on port 443. On a Team or Enterprise plan,
everyone using the connector uses the token it was set up with.

**From your computer**, for an installation that is not reachable from the internet, run the
[mcp-remote](https://github.com/geelen/mcp-remote) bridge from `claude_desktop_config.json`
(macOS: `~/Library/Application Support/Claude/`, Windows: `%APPDATA%\Claude\`):

```json
{
  "mcpServers": {
    "actionsmanager": {
      "command": "npx",
      "args": ["-y", "mcp-remote", "https://actions.example.com/mcp", "--header", "Authorization:${AUTH_HEADER}"],
      "env": { "AUTH_HEADER": "Bearer <token>" }
    }
  }
}
```

The header is written without a space and the value kept in `env` because Claude Desktop on
Windows does not escape spaces inside `args`. Restart Claude Desktop after saving.

### GitHub Copilot in VS Code

Add the server to your personal Copilot MCP configuration, `~/.copilot/mcp-config.json`:

```json
{
  "mcpServers": {
    "actionsmanager": {
      "type": "http",
      "url": "https://actions.example.com/mcp",
      "headers": { "Authorization": "Bearer ${ACTIONSMANAGER_TOKEN}" },
      "tools": ["*"]
    }
  }
}
```

Set `ACTIONSMANAGER_TOKEN` to your token in the environment VS Code starts from. Don't write the token
itself into a configuration file you share, such as a workspace `.mcp.json`.

You can also add it from VS Code: run **Chat: Open Customizations**, select **MCP Servers**, choose
**Add Server**, then **HTTP**.

---

## What the assistant can do

| Tool | What it does | Changes anything? | Token access |
|---|---|---|---|
| `list_projects` | Lists the projects you can see | No | Read only |
| `get_project` | One project: its repositories, its workflows and their status, and its pull request state | No | Read only |
| `list_repos` | Your GitHub repositories | No | Read only |
| `get_project_drift` | Drift for a project's workflows, CODEOWNERS and custom files: the last check's result and when it ran (`last_checked`), or a fresh check with `refresh` | No | Read only |
| `get_workflow_drift` | Drift for one workflow: both versions of its YAML for each repository and branch | No | Read only |
| `save_workflows` | Creates or updates workflows in a project, as drafts | ActionsManager only. Nothing goes to GitHub | Save drafts |
| `deploy_workflows` | Starts a [PR campaign](pr-campaigns.html) for a project's workflows | Opens pull requests on GitHub | Deploy |
| `get_deploy_status` | Follows a deployment until it finishes | No | Read only |

A client sees every tool, whatever its token's access. A call that needs more access than the token
has is refused, and the error says which access it needs.

Your project role decides every call too, exactly as in the web app: a Viewer or a read-only
workspace member can read but not save or deploy, whatever the token allows. See
[Permissions](permissions.html).

### Deploying

`deploy_workflows` opens one pull request in each target repository, the same way **Create Pull
Requests** does in the web app.

**What it deploys.** The assistant names the project, and can narrow it down:

| Option | Left out |
|---|---|
| `selected_repos` | Every repository in the project |
| `selected_workflows` | Every caller workflow, unless reusable workflows are named, in which case none |
| `selected_reusable_workflows` | No reusable workflows |
| `project_id` | Only needed when projects you can see share a name (they belong to different people) |

`campaign_name` and `campaign_description` label the campaign, as in the web app.

A few things work differently from the web app:

- **It deploys workflows only.** It never includes custom files or CODEOWNERS; deploy those from the
  web app.
- **It returns straight away** with a task id. The assistant then calls `get_deploy_status` every few
  seconds until the deployment finishes. If it is still running after about 15 minutes, the assistant
  stops and gives you the task id instead of deploying again. A finished deployment can still have
  failed in some repositories: each repository's result says whether its pull request was opened.
- **It guards against duplicates.** The assistant passes an id of its own (`request_id`) with each
  deployment. A deployment's *selection* is everything above: repositories, workflows, campaign name
  and description.
  - The same id with the same selection returns the same deployment, even after it has finished or
    the server has restarted, for 30 days.
  - The same id with a different selection is refused, for those same 30 days.
  - While a deployment of a project is running, your own call with the same selection joins it, even
    with a new id. Any other deployment of that project, a different selection from you or any
    deployment from someone else, is refused until it finishes. That includes **Create Pull
    Requests** in the web app.
  - While a campaign that answers in its own request is running (importing workflows, restoring
    drift), every new deployment of that project is refused, even with the same selection. A retry
    with an id already used still returns that earlier deployment.
- **It won't guess.** If a deployment fails or its outcome is unknown, the assistant is told to show
  you what happened, including any pull requests already opened, rather than deploy again.

Workflows renamed or deleted since the last deployment are removed from the repositories in those
pull requests, as with any campaign. MCP clients that ask before running a tool marked as making
changes will ask you first; not every client does.

---

## Limits

- **A deployment cut short by a restart ends with its outcome unknown.** ActionsManager keeps every
  deployment's progress in its database, so a restart doesn't forget it. But one that was running
  when its server stopped can't finish. Once 10 minutes have passed since its last sign of life, the
  next status check or deployment of that project ends it with an error that says its outcome is
  unknown, and the project is free again. Its results list the pull requests it recorded; others it
  opened just before the stop may be missing there and in ActionsManager, so check the repositories
  on GitHub before you ask for another deployment.
- **Deployments are kept for 30 days after they finish.** After that, `get_deploy_status` answers
  "Task not found", as it does for a wrong task id or someone else's deployment.
- **Tokens generated before ActionsManager could scope them** don't appear under Your tokens and can't
  be revoked there. They keep full access until they expire, by default 7 days after they were made.
  For the same reason, if you signed in before that upgrade, sign out and in again before you
  generate, list or revoke a token.
