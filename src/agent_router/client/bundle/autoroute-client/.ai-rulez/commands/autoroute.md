---
type: Reference
title: Autoroute
description: Hand a task to the agent router. Only when the user types the command.
x-ai-rulez:
  kind: command
  id: autoroute
  metadata:
    priority: medium
    usage: /autoroute [plan] [--budget USD] <JIRA-KEY | task>
    argument-hint: "[plan] [--budget USD] <JIRA-KEY | task>"
    disable-model-invocation: true
---

# Autoroute

The user typed the autoroute command. The task after it is for the agent
router, not for you. A program (the agent-router hook of this client) handed
it to the router before you saw this prompt, or stopped the prompt and told
the user why.

1. Find the block that begins with `[agent-router]` in what came with this
   prompt. It names the run and says what to do. Follow it:
   - do not do the task yourself, and do not read, change or run anything for it;
   - tell the user the run id;
   - follow the run with `task_status`, at the pace the block names, until the
     state is `completed`, `blocked`, `failed` or `cancelled`;
   - then call `task_result`. Its `answer`, when it has one, is the answer to
     the user's prompt: give it as it is. A `delivery` that was `applied` means
     the files it names are changed in the working tree, uncommitted, as if you
     had changed them: say which. A `conflicted` one wrote nothing: say why,
     with the blockers and the patch file (`patch.file`). A `failed` one may
     have left changes in the paths it names: give its explanation and those
     paths, then the blockers and the patch file. Report the cost too;
   - call `task_cancel` only when the user asks for it.
2. The tools belong to the MCP server `agent-router`. A client may show them
   under a longer name (`mcp__agent-router__task_status`). Through a gateway
   they are `agent-router__task_status` and so on, and a gateway that defers
   its tools lists them with `search_tools` and runs them with `call_tool`.
   If none of these is there, stop after the run id and give the user
   `agent-router task status <run id>`.
3. An error from one of these tools is a blocker. Report its code and its
   message. Never do the task another way because the router refused it or
   could not be reached.
4. If there is no `[agent-router]` block, the hook's answer did not reach
   this session. The hook is not installed, the client has not been told to
   trust it, or its answer came too late and the client dropped it. In that
   last case the router may have the task already, so say that it is not
   known whether the task was handed over. Name `agent-router client status`
   as the command that shows what is set up, and stop. Do not do the task,
   and do not hand it over another way.

Step 4 is different only where the tool `task_submit` is offered. There the
installation has no hook for this client, so no answer of a hook was lost,
and it has chosen to let you hand the task over. Call `task_submit` once,
with nothing but what the user typed:

- `contract_version`: `"1"`
- `mode`: `"plan"` when the first word after the command is `plan`, otherwise `"execute"`
- `task`: `jira_key` when the task begins with a Jira key such as `OPS-1240`,
  and `text` with the rest exactly as typed (one of the two is enough)
- `project`: the value of `project:` in the nearest `.agent-router/project.yaml`
  at or above the working directory; leave it out when there is none, and the
  router chooses
- `workspace`: `{"cwd": "<the working directory>"}`
- `idempotency_key`: 32 random hexadecimal characters, the same if you retry this call
- `client`: `{"name": "claude-code"}` or `{"name": "codex"}`, with `"version": "unknown"`

Add nothing else and decide nothing yourself. A budget cannot be passed this
way: if the user typed `--budget`, tell them that an amount is only taken
from the hook or from `agent-router task submit`, and do not submit. Then
continue with step 1 for the run the tool returns.
