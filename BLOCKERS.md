# Subscription models are not a completion endpoint yet

A measured `python -m ple_arena.arena run` needs one OpenAI-style chat completion, including tool calls, from a ws subscription model. This machine cannot produce that completion. Driving antigravity, the Claude runner, or `agentjob` as a programmatic completion API is a terms-of-use question. This change stops there. It does not install those tools, call a model, or add a shim.

ws is Matt's Fedora workstation. This cloud machine is not ws.

## What was run

One shell script ran at 2026-11-28T19:01:20Z. The git head before this change was `b599f867113aeee95de0467319c8af055cd0ec6d` on `cursor/arena-orchestrator-0fd9`. The script printed the block below. A second command, `ss -ltn`, printed `ss: command not found` and exited 127.

```text
=== utc ===
2026-11-28T19:01:20Z
=== git ===
cursor/arena-orchestrator-0fd9
b599f867113aeee95de0467319c8af055cd0ec6d
=== workspace ===
lrwxrwxrwx 1 root root 30 Nov 27 20:17 /workspace -> /agent/repos/ple-harness-arena
/agent/repos/ple-harness-arena
=== named docs ===
absent /workspace/engineer/sops/common.md
absent /workspace/playbooks/runner.txt
=== agentjob ===
command_v_exit:1
--: line 17: agentjob: command not found
help_exit:127
--: line 19: agentjob: command not found
model_arg_exit:127
=== runner names ===
absent antigravity
absent agy
absent gemini
absent claude
absent coderunner
absent cursor-agent
```

`command -v agentjob` exited 1. Both `agentjob --help` and `agentjob claude-opus-5-5` exited 127. Cursor's worker list for this run returned no connected self-hosted worker. This machine has no SSH config. A cloud agent cannot reach ws from here. That limit is also stated in the 21 Nov 2026 grok-burn briefs in the bot store.

A GitHub code search for `agentjob` and for `antigravity` under `user:mattpjohnston` returned no hits. The runner docs are not on the default branches this account indexes.

## What the arena already requires

`CommandTransport` in `src/ple_arena/arena/models.py` starts the configured argv, writes one JSON request to stdin, and reads stdout as one JSON object. The process must exit 0 within 120 seconds. The object must contain `choices[0].message`. Tool calls live on that message as `tool_calls`, each with an `id` and a `function` name plus arguments. The README says the ws argv is `["agentjob", "<model>"]`. On this machine that argv is not a program.

An earlier note said `agentjob <model>` prints usage and exits 2. This run did not reproduce that. The shell returned 127, command not found. The exit-2 claim stays unchecked until someone runs the binary on ws.

## The terms question

The added constraint on this job is to stop when the open question is whether using antigravity, the Claude runner, or `agentjob` as a programmatic completion API would violate the provider's terms or the tool's terms. That is the open question. This change does not answer it. It does not search those tools for a non-interactive mode.

`HttpTransport` accepts a paid HTTP endpoint. This job forbids a paid API, and the repo forbids calling one. That path stays closed here even if the terms question is later cleared for a subscription.

## What would unlock a measured run

Matt decides the terms question. If he names a command that is allowed, that command has to do five things.

1. Read one OpenAI Chat Completions request from stdin.
2. Call a subscription model, not a paid API.
3. Write one completion JSON object to stdout, with `tool_calls` when the model calls a tool.
4. Exit 0.
5. Finish within 120 seconds.

Point the arena model JSON `command` array at that program. `CommandTransport` already speaks this contract. No change to the transport is required for the wire shape.

Until that command exists and Matt has accepted its terms, `python -m ple_arena.arena run` cannot record a real model completion. The canned smoke in CI still does not call a model. No shim is added in this change, because a shim that wrapped a subscription runner would be the workaround this job forbids.
