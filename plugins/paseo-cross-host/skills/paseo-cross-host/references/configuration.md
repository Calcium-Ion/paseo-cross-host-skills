# Host configuration

The helper keeps configuration outside the plugin so upgrades never overwrite credentials or
machine-specific paths.

## Storage

The default registry is:

- macOS/Linux: `${XDG_CONFIG_HOME:-~/.config}/paseo-cross-host/hosts.json`
- Windows: `%APPDATA%\paseo-cross-host\hosts.json`

Set `PASEO_CROSS_HOST_HOME` to override the directory. The helper creates the directory with
user-only permissions where the platform supports POSIX modes.

Never commit this registry. An inline credential contains the complete Paseo target.

## Register a host

Prefer a file or environment reference so the pairing target is not present in the agent command:

```bash
python3 "$SKILL_DIR/scripts/paseo_cross_host.py" host add mac-mini \
  --target-file /secure/paseo/mac-mini.json \
  --description "Always-on Apple Silicon builder" \
  --tag macos --tag arm64
```

The target file may contain the raw target or JSON from `paseo daemon pair --json`. The registry
stores only its path.

An environment reference is also supported:

```bash
python3 "$SKILL_DIR/scripts/paseo_cross_host.py" host add buildbox \
  --target-env PASEO_BUILD_BOX_HOST \
  --tag linux
```

For manual setup in a trusted terminal, omit all target flags and enter the target at the hidden
prompt. This stores it inline in the private registry. `--target` exists for automation but exposes
the value in shell history and tool-call metadata; do not use it from an agent.

Use `--force` to intentionally replace an existing alias.

## Repository path mappings

Paths are host-local. Map a stable project key, preferably the Git remote URL, to the destination
checkout:

```bash
python3 "$SKILL_DIR/scripts/paseo_cross_host.py" host path-set mac-mini \
  https://github.com/example/project.git /Users/build/work/project
```

Resolve it before passing `--cwd`:

```bash
python3 "$SKILL_DIR/scripts/paseo_cross_host.py" host path-get mac-mini \
  https://github.com/example/project.git
```

Do not infer that source and destination absolute paths are identical.

## Inspect and remove

```bash
python3 "$SKILL_DIR/scripts/paseo_cross_host.py" host list --json
python3 "$SKILL_DIR/scripts/paseo_cross_host.py" host show mac-mini --json
python3 "$SKILL_DIR/scripts/paseo_cross_host.py" host remove mac-mini --yes
```

List and show output redact inline targets. Removing an alias does not change the remote daemon.
