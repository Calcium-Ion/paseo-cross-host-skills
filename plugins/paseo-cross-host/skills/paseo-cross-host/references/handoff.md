# Cross-host handoff

A remote Paseo agent starts with zero conversation context and does not become a native child of the
source agent. Send a self-contained briefing and correlate the operation with labels.

## Briefing

```markdown
## Task
[Imperative description preserving investigate/fix/refactor semantics.]

## Context
[Why the task exists and the outcome required.]

## Repository state
- Remote: [URL]
- Branch: [branch]
- Commit: [SHA]
- Destination checkout: [remote path]
- Working tree: [clean, or explicitly described transfer mechanism]

## Relevant files
- `path/to/file` — [role]

## Current state
[Completed work, working behavior, and remaining work.]

## What was tried
- [Approach] — [result and why it was abandoned]

## Decisions
- [Decision] — [rationale]

## Acceptance criteria
- [ ] [Observable criterion]

## Constraints
- [Must preserve / must not do]
```

## Source checks

Inspect before launch:

```bash
git status --short
git remote get-url origin
git branch --show-current
git rev-parse HEAD
```

Do not commit or push automatically. If the tree is dirty, ask the user to choose one:

1. Handoff task context only.
2. Commit and push through a separately authorized workflow.
3. Transfer an explicit patch or artifact through a user-approved channel.

Never include `.env`, credentials, ignored files, or pairing targets.

## Launch

Use an explicit destination path and resolved provider:

```bash
python3 "$SKILL_DIR/scripts/paseo_cross_host.py" exec <alias> -- \
  run --background --json --cwd <remote-path> \
  --provider <provider> \
  --label cross_host.operation=handoff \
  --label cross_host.source=<source-alias> \
  "<briefing>"
```

Return the remote agent ID and workspace ID. State clearly that native parentage and automatic
completion callbacks do not cross daemon boundaries.
