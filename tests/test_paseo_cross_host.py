from __future__ import annotations

import json
import os
import stat
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = (
    ROOT
    / "plugins"
    / "paseo-cross-host"
    / "skills"
    / "paseo-cross-host"
    / "scripts"
    / "paseo_cross_host.py"
)
TABLE_MAGIC = bytes.fromhex("57fb808b247547db")


def encode_varint(value: int) -> bytes:
    encoded = bytearray()
    while value >= 0x80:
        encoded.append((value & 0x7F) | 0x80)
        value >>= 7
    encoded.append(value)
    return bytes(encoded)


def leveldb_block(entries: list[tuple[bytes, bytes]]) -> bytes:
    data = bytearray()
    restarts = []
    for key, value in entries:
        restarts.append(len(data))
        data.extend(encode_varint(0))
        data.extend(encode_varint(len(key)))
        data.extend(encode_varint(len(value)))
        data.extend(key)
        data.extend(value)
    for restart in restarts:
        data.extend(struct.pack("<I", restart))
    data.extend(struct.pack("<I", len(restarts)))
    return bytes(data)


def write_leveldb_table(
    directory: Path, profiles: list[dict[str, object]], sequence: int = 100
) -> None:
    directory.mkdir(parents=True)
    script_key = b"_file://\x00\x01@paseo:daemon-registry"
    internal_key = script_key + ((sequence << 8) | 1).to_bytes(8, "little")
    value = b"\x01" + json.dumps(profiles, separators=(",", ":")).encode()
    data_block = leveldb_block([(internal_key, value)])
    data_section = data_block + b"\x00\x00\x00\x00\x00"
    handle = encode_varint(0) + encode_varint(len(data_block))
    index_key = b"z" + ((sequence << 8) | 1).to_bytes(8, "little")
    index_block = leveldb_block([(index_key, handle)])
    index_offset = len(data_section)
    index_section = index_block + b"\x00\x00\x00\x00\x00"
    footer = (
        encode_varint(0)
        + encode_varint(0)
        + encode_varint(index_offset)
        + encode_varint(len(index_block))
    )
    footer = footer.ljust(40, b"\x00") + TABLE_MAGIC
    (directory / "000001.ldb").write_bytes(data_section + index_section + footer)


FAKE_PASEO = """#!/usr/bin/env python3
import json
import os
import sys

args = sys.argv[1:]
if args == ["--version"]:
    print("0.2.3")
elif len(args) == 2 and args[1] == "--help":
    if args[0] in {"workspace", "script"}:
        print("subcommands")
    else:
        print("--host --json")
elif args == ["ls", "--global", "--json"]:
    print(json.dumps({"agents": [{"id": "one"}, {"id": "two"}]}))
else:
    log_path = os.environ.get("FAKE_PASEO_LOG")
    payload = {
        "args": args,
        "target": os.environ.get("PASEO_HOST"),
        "scope": {
            name: os.environ.get(name)
            for name in (
                "PASEO_ACTIVITY_TOKEN",
                "PASEO_AGENT_ID",
                "PASEO_BRANCH_NAME",
                "PASEO_CALLER_AGENT_ID",
                "PASEO_PARENT_AGENT_ID",
                "PASEO_SCRIPTNAME",
                "PASEO_TERMINAL_ACTIVITY_URL",
                "PASEO_TERMINAL_ID",
                "PASEO_WORKSPACE_ID",
                "PASEO_WORKTREE_PATH",
                "PASEO_WORKTREE_PORT",
            )
        },
    }
    if log_path:
        with open(log_path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
    if args and args[0] == "run":
        print("Preparing remote agent")
        print("Created workspace workspace-remote - remote-project", file=sys.stderr)
        print(
            "Tip: pass --workspace <id> (or set PASEO_WORKSPACE_ID) "
            "to run in an existing workspace.",
            file=sys.stderr,
        )
        print(
            json.dumps(
                {
                    "agentId": "agent-remote",
                    "status": "running",
                    "provider": "codex",
                    "cwd": "/remote/project",
                    "title": "remote task",
                }
            )
        )
    else:
        print(json.dumps(payload))
"""


class CrossHostCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.home = self.base / "config"
        self.fake = self.base / "fake-paseo"
        self.fake.write_text(FAKE_PASEO, encoding="utf-8")
        self.fake.chmod(self.fake.stat().st_mode | stat.S_IXUSR)
        self.log = self.base / "fake-log.json"
        self.env = os.environ.copy()
        self.env.update(
            {
                "PASEO_CROSS_HOST_HOME": str(self.home),
                "PASEO_DESKTOP_REGISTRY": str(self.base / "missing-desktop-registry"),
                "PASEO_BIN": str(self.fake),
                "FAKE_PASEO_LOG": str(self.log),
            }
        )

    def run_cli(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            check=False,
            capture_output=True,
            text=True,
            env=self.env,
        )

    def add_host(
        self, alias: str = "mac-mini", target: str = "secret-target:6767"
    ) -> None:
        result = self.run_cli("host", "add", alias, "--target", target, "--json")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_host_list_and_show_never_expose_inline_target(self) -> None:
        target = "https://app.paseo.sh/#offer=super-secret"
        self.add_host(target=target)

        listed = self.run_cli("host", "list", "--json")
        shown = self.run_cli("host", "show", "mac-mini", "--json")

        self.assertEqual(listed.returncode, 0, listed.stderr)
        self.assertEqual(shown.returncode, 0, shown.stderr)
        self.assertNotIn(target, listed.stdout)
        self.assertNotIn(target, shown.stdout)
        self.assertEqual(json.loads(shown.stdout)["target_kind"], "pairing-offer")
        if os.name != "nt":
            mode = stat.S_IMODE((self.home / "hosts.json").stat().st_mode)
            self.assertEqual(mode, 0o600)

    def test_exec_uses_selected_target_and_redacts_output(self) -> None:
        target = "tcp://builder:6767?password=secret"
        self.add_host(target=target)

        result = self.run_cli("exec", "mac-mini", "--", "inspect", "agent-1", "--json")

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn(target, result.stdout)
        self.assertIn("<redacted-host-target>", result.stdout)
        logged = json.loads(self.log.read_text(encoding="utf-8"))
        self.assertEqual(logged["target"], target)
        self.assertEqual(logged["args"], ["inspect", "agent-1", "--json"])

    def test_exec_rejects_target_override_and_consequential_operation(self) -> None:
        self.add_host()

        override = self.run_cli("exec", "mac-mini", "--", "ls", "--host", "other:6767")
        stop = self.run_cli("exec", "mac-mini", "--", "stop", "agent-1")
        allowed = self.run_cli(
            "exec",
            "mac-mini",
            "--allow-destructive",
            "--",
            "stop",
            "agent-1",
        )

        self.assertEqual(override.returncode, 2)
        self.assertEqual(stop.returncode, 2)
        self.assertEqual(allowed.returncode, 0, allowed.stderr)

    def test_remote_run_clears_local_scope_and_returns_pure_json(self) -> None:
        target = "tcp://builder:6767?password=secret"
        self.add_host(alias="dev", target=target)
        self.env.update(
            {
                "PASEO_ACTIVITY_TOKEN": "local-activity",
                "PASEO_AGENT_ID": "local-agent",
                "PASEO_BRANCH_NAME": "local-branch",
                "PASEO_CALLER_AGENT_ID": "local-caller",
                "PASEO_PARENT_AGENT_ID": "local-parent",
                "PASEO_SCRIPTNAME": "local-script",
                "PASEO_TERMINAL_ACTIVITY_URL": "http://localhost/activity",
                "PASEO_TERMINAL_ID": "local-terminal",
                "PASEO_WORKSPACE_ID": "local-workspace",
                "PASEO_WORKTREE_PATH": "/local/worktree",
                "PASEO_WORKTREE_PORT": "4321",
            }
        )

        result = self.run_cli(
            "exec",
            "dev",
            "--",
            "run",
            "--background",
            "--json",
            "--cwd",
            "/remote/project",
            "Do the work",
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        payload = json.loads(result.stdout)
        self.assertEqual(payload["host"], "dev")
        self.assertEqual(payload["agentId"], "agent-remote")
        self.assertEqual(payload["workspaceId"], "workspace-remote")
        self.assertEqual(payload["status"], "running")
        self.assertNotIn("Preparing remote agent", result.stdout)
        self.assertNotIn("Tip:", result.stdout)
        logged = json.loads(self.log.read_text(encoding="utf-8"))
        self.assertEqual(logged["target"], target)
        self.assertTrue(all(value is None for value in logged["scope"].values()))

    def test_target_file_and_probe(self) -> None:
        pairing = self.base / "pairing.json"
        pairing.write_text(
            json.dumps({"url": "https://app.paseo.sh/#offer=file-secret"}),
            encoding="utf-8",
        )
        added = self.run_cli(
            "host",
            "add",
            "file-host",
            "--target-file",
            str(pairing),
            "--json",
        )
        probed = self.run_cli("probe", "file-host", "--json")

        self.assertEqual(added.returncode, 0, added.stderr)
        self.assertEqual(probed.returncode, 0, probed.stderr)
        payload = json.loads(probed.stdout)
        self.assertTrue(payload[0]["reachable"])
        self.assertEqual(payload[0]["agent_count"], 2)
        self.assertNotIn("file-secret", probed.stdout)

    def test_path_mapping_and_doctor(self) -> None:
        self.add_host()
        set_result = self.run_cli(
            "host",
            "path-set",
            "mac-mini",
            "https://github.com/example/repo.git",
            "/srv/repo",
        )
        get_result = self.run_cli(
            "host",
            "path-get",
            "mac-mini",
            "https://github.com/example/repo.git",
        )
        doctor = self.run_cli("doctor", "--json")

        self.assertEqual(set_result.returncode, 0, set_result.stderr)
        self.assertEqual(get_result.stdout.strip(), "/srv/repo")
        self.assertEqual(doctor.returncode, 0, doctor.stderr)
        self.assertTrue(json.loads(doctor.stdout)["ok"])

    def test_discovers_paseo_desktop_hosts_without_copying_credentials(self) -> None:
        desktop = self.base / "desktop-leveldb"
        profiles = [
            {
                "serverId": "srv_local",
                "label": "local-dev",
                "connections": [
                    {
                        "id": "direct:localhost:6767",
                        "type": "directTcp",
                        "endpoint": "localhost:6767",
                    }
                ],
            },
            {
                "serverId": "srv_remote",
                "label": "buildbox",
                "connections": [
                    {
                        "id": "relay:wss:relay.paseo.sh:443",
                        "type": "relay",
                        "relayEndpoint": "relay.paseo.sh:443",
                        "useTls": True,
                        "daemonPublicKeyB64": "dummy-public-key",
                    }
                ],
            },
        ]
        write_leveldb_table(desktop, profiles)
        self.env["PASEO_DESKTOP_REGISTRY"] = str(desktop)

        listed = self.run_cli("host", "list", "--json")
        executed = self.run_cli(
            "exec", "buildbox", "--", "inspect", "agent-1", "--json"
        )
        mapped = self.run_cli(
            "host", "path-set", "buildbox", "example/repo", "/srv/repo"
        )

        self.assertEqual(listed.returncode, 0, listed.stderr)
        self.assertEqual(executed.returncode, 0, executed.stderr)
        self.assertEqual(mapped.returncode, 0, mapped.stderr)
        hosts = json.loads(listed.stdout)
        self.assertEqual([host["alias"] for host in hosts], ["buildbox", "local-dev"])
        self.assertTrue(all(host["source"] == "paseo-desktop" for host in hosts))
        self.assertNotIn("dummy-public-key", listed.stdout)
        logged = json.loads(self.log.read_text(encoding="utf-8"))
        self.assertTrue(logged["target"].startswith("https://paseo.sh/#offer="))
        saved = (self.home / "hosts.json").read_text(encoding="utf-8")
        self.assertIn("srv_remote", saved)
        self.assertNotIn("dummy-public-key", saved)


if __name__ == "__main__":
    unittest.main()
