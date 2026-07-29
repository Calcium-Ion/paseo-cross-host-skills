---
name: paseo-cross-host
description: Operate multiple Paseo daemons by discovering hosts paired in Paseo Desktop and using private aliases for additional hosts. Use when Codex needs to register, list, probe, or select Paseo hosts; inspect or manage remote agents; launch work on another host; send follow-ups; wait for or stop remote agents; manage remote workspaces, repositories, terminals, schedules, or workspace scripts; aggregate fleet state; or hand off a task with self-contained context across hosts. Do not use for ordinary same-host Paseo operations.
---

# Paseo Cross-Host

Use the bundled helper to discover Paseo Desktop hosts and resolve additional local aliases without
exposing pairing offers in prompts or command arguments. Treat handoff as one cross-host workflow,
not as the scope of this skill.

Resolve `SKILL_DIR` to the absolute directory containing this file before invoking the helper; do
not assume that a shell variable is already defined:

```bash
python3 "$SKILL_DIR/scripts/paseo_cross_host.py" <command>
```

Never edit Paseo's bundled skills, its Desktop host registry, or files under an
application/plugin cache.

## Route the request

1. Use the ordinary Paseo skill for same-host work.
2. Use `host list` to read Paseo Desktop hosts plus local aliases. Use other `host` commands for
   private aliases, metadata overrides, and remote path mappings.
3. Use `probe` for reachability across one or more configured hosts.
4. Use `exec` for a Paseo command on one resolved host.
5. Use the handoff workflow only when transferring an existing task and its decisions.

Read [configuration.md](references/configuration.md) when registering hosts or mapping repositories.
Read [operations.md](references/operations.md) before constructing cross-host commands. Read
[handoff.md](references/handoff.md) only for a task handoff.

## Resolve the host

List current hosts before choosing:

```bash
python3 "$SKILL_DIR/scripts/paseo_cross_host.py" host list --json
```

Hosts paired in Paseo Desktop require no duplicate registration. Prefer an explicitly named alias.
If the user did not name one:

- Use the sole configured host when exactly one exists.
- Probe candidates when tags or task constraints identify a subset.
- Ask the user when multiple materially different hosts remain.

Do not silently reuse a local absolute path on another host. Resolve the remote path from an explicit
user value or a configured repository mapping.

## Inspect before acting

Run `doctor` once when compatibility is uncertain:

```bash
python3 "$SKILL_DIR/scripts/paseo_cross_host.py" doctor --json
```

Probe selected hosts without printing their connection targets:

```bash
python3 "$SKILL_DIR/scripts/paseo_cross_host.py" probe mac-mini buildbox --json
```

Before creating an agent, read `~/.paseo/orchestration-preferences.json`. Apply an explicit provider
request first; otherwise select the provider category matching the task. Verify the provider exists
on the destination:

```bash
python3 "$SKILL_DIR/scripts/paseo_cross_host.py" exec mac-mini -- provider ls --json
```

If the preferences file is missing, use sensible defaults and tell the user once.

## Execute remotely

Pass Paseo arguments after `--`. The helper injects `PASEO_HOST`, removes local
caller/parent/workspace/terminal scope variables, rejects a caller-supplied `--host`, and redacts the
stored target from output:

```bash
python3 "$SKILL_DIR/scripts/paseo_cross_host.py" exec mac-mini -- \
  ls --global --json
```

For a new agent, preserve the user's task semantics and return the destination alias, agent ID, and
workspace ID. A successful `run --json` emits only one normalized JSON object; Paseo's workspace
progress and hint text are consumed internally:

```bash
python3 "$SKILL_DIR/scripts/paseo_cross_host.py" exec mac-mini -- \
  run --background --json --cwd /remote/project \
  --provider <resolved-provider> \
  --label cross_host.operation=run \
  "<task>"
```

```json
{
  "host": "mac-mini",
  "agentId": "<agent-id>",
  "workspaceId": "<workspace-id>",
  "status": "running"
}
```

Use `inspect`, `logs`, `send`, or `wait` through the same wrapper for subsequent work. Do not poll a
running agent repeatedly. Wait only when the user requests synchronous completion.

## Guard mutations

Read-only commands need no confirmation. Agent creation, follow-up messages, cloning, and explicitly
requested workspace creation are normal operations within this skill.

For interruption, deletion, archiving, terminal input, workspace script lifecycle, schedule
mutation, or similar consequential operations:

1. Resolve the exact host and object first.
2. Ensure the user requested the mutation; ask when the target or effect is ambiguous.
3. Add `--allow-destructive` before the separator:

```bash
python3 "$SKILL_DIR/scripts/paseo_cross_host.py" exec mac-mini \
  --allow-destructive -- stop <agent-id> --json
```

The helper intentionally blocks daemon and Hub lifecycle commands. Never restart any Paseo daemon
without explicit user approval outside this skill.

## Handle handoffs

For handoff, prepare the self-contained briefing defined in [handoff.md](references/handoff.md).
Inspect Git state without changing it. Do not push, commit, upload ignored files, or transfer secrets
unless the user explicitly requests that separate action.

Launch the destination agent with `cross_host.operation=handoff`. Explain that it is an independent
agent on another daemon: external labels preserve correlation, but native Paseo parentage does not
cross hosts.

## Report results

Always report:

- Destination host alias
- Operation performed
- Returned agent/workspace/script identifiers
- Whether the operation is still running
- Any manual Git or path synchronization still required

Never print, summarize, or persist a pairing target outside the helper's private registry.
