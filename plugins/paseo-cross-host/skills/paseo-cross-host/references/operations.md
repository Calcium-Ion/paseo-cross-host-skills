# Cross-host operations

Use the helper as a target-resolving wrapper around the public Paseo CLI:

```bash
python3 "$SKILL_DIR/scripts/paseo_cross_host.py" exec <alias> -- <paseo arguments>
```

It sets `PASEO_HOST` only for the child process, never invokes a shell, rejects nested `--host`
arguments, removes ambient local caller/workspace context, and redacts the resolved target from
output.

## Fleet and provider inspection

```bash
# Reachability and agent counts
python3 "$SKILL_DIR/scripts/paseo_cross_host.py" probe --json

# Agents on one host
python3 "$SKILL_DIR/scripts/paseo_cross_host.py" exec mac-mini -- \
  ls --global --json

# Providers on one host
python3 "$SKILL_DIR/scripts/paseo_cross_host.py" exec mac-mini -- \
  provider ls --json
```

## Agents

```bash
# Start
python3 "$SKILL_DIR/scripts/paseo_cross_host.py" exec mac-mini -- \
  run --background --json --cwd /remote/project --provider <provider> "<task>"

# Inspect, logs, follow-up, and wait
python3 "$SKILL_DIR/scripts/paseo_cross_host.py" exec mac-mini -- inspect <id> --json
python3 "$SKILL_DIR/scripts/paseo_cross_host.py" exec mac-mini -- logs <id> --json
python3 "$SKILL_DIR/scripts/paseo_cross_host.py" exec mac-mini -- \
  send --no-wait --json <id> "<follow-up>"
python3 "$SKILL_DIR/scripts/paseo_cross_host.py" exec mac-mini -- wait <id> --json
```

The successful start result is a single JSON object with `host`, `agentId`, `workspaceId`, and the
available Paseo run metadata. Workspace creation hints are not mixed into JSON output.

Stopping, archiving, deleting, reloading, detaching, changing modes, and metadata updates require
`--allow-destructive` and an explicit user request.

## Workspaces and repositories

```bash
python3 "$SKILL_DIR/scripts/paseo_cross_host.py" exec mac-mini -- \
  workspace ls --json

python3 "$SKILL_DIR/scripts/paseo_cross_host.py" exec mac-mini -- \
  clone owner/repo --dir /remote/checkouts --json

python3 "$SKILL_DIR/scripts/paseo_cross_host.py" exec mac-mini -- \
  workspace create --isolation worktree --path /remote/project \
  --mode branch-off --new-branch cross-host/task --base main --json
```

Workspace archive requires `--allow-destructive`.

## Workspace scripts

```bash
python3 "$SKILL_DIR/scripts/paseo_cross_host.py" exec mac-mini -- \
  script ls --cwd /remote/project --json
```

Starting or stopping a script changes remote process state. Require an explicit request and pass
`--allow-destructive`.

## Safety classification

The helper always blocks local daemon and Hub lifecycle commands because those commands are not
cross-host orchestration.

It additionally requires `--allow-destructive` for:

- Agent stop, archive, delete, reload, detach, mode, and metadata mutation
- Workspace archive
- Terminal creation, input, and termination
- Workspace script start and stop
- Schedule and heartbeat mutation
- Permission decisions and chat mutation

Agent creation, follow-up messages, imports, cloning, and workspace creation remain available
without the flag because they are the core actions users invoke this skill to perform.
