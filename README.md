# Paseo Cross-Host Skills

Public Codex plugin for operating multiple Paseo daemons without modifying Paseo's bundled skills.
Task handoff is included, but the plugin covers the broader cross-host lifecycle:

- Private host aliases and repository path mappings
- Automatic, read-only discovery of hosts already paired in Paseo Desktop
- Fleet reachability checks
- Remote agent listing, launch, inspection, logs, follow-ups, waiting, and interruption
- Context-isolated remote launches with stable agent/workspace JSON identifiers
- Remote workspace creation and repository cloning
- Remote workspace script and advanced Paseo CLI operations
- Self-contained task handoff between independent daemons

The plugin uses Paseo's existing `PASEO_HOST` support and encrypted pairing offers. It does not
provide another relay or require SSH.

## Install

Add this repository as a public Git marketplace:

```bash
codex plugin marketplace add Calcium-Ion/paseo-cross-host-skills --ref main
codex plugin add paseo-cross-host@paseo-cross-host
```

Start a new Codex task after installation, then invoke `$paseo-cross-host`.

## Configure

Hosts already shown in Paseo Desktop are discovered automatically. The helper reads Paseo's
Chromium local-storage registry without modifying it and never copies relay public keys or
passwords into its own registry.

For CLI-only machines, pair the destination daemon with `paseo daemon pair --json`. Keep the
resulting target private. The skill supports credentials stored in a protected file, an environment
variable, or its local user-only registry. Host-specific configuration is never part of this
repository.

Example requests:

```text
Use $paseo-cross-host to register my mac-mini from a local pairing JSON file.
Use $paseo-cross-host to show which configured hosts are reachable.
Use $paseo-cross-host to run this task on mac-mini.
Use $paseo-cross-host to inspect agent abc123 on buildbox.
Use $paseo-cross-host to hand off the current task to mac-mini.
```

## Development

The runtime helper uses only the Python standard library.

```bash
python3 -m unittest discover -s tests -v
python3 ~/.codex/skills/.system/skill-creator/scripts/quick_validate.py \
  plugins/paseo-cross-host/skills/paseo-cross-host
python3 ~/.codex/skills/.system/plugin-creator/scripts/validate_plugin.py \
  plugins/paseo-cross-host
```

The implementation is tested against Paseo `0.2.3`. Runtime capability checks are preferred over a
hard-coded minimum version.
