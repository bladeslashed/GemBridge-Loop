#!/usr/bin/env python3
"""Unit tests for loop/antigravity_setup.py (stdlib only)."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stdout, redirect_stderr

# Ensure loop/ is importable regardless of working directory
LOOP_DIR = Path(__file__).resolve().parent
if str(LOOP_DIR) not in sys.path:
    sys.path.insert(0, str(LOOP_DIR))

import antigravity_setup as ag


class _MockHealthHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        pass

    def do_GET(self) -> None:
        if self.path == "/health":
            body = json.dumps({"ok": True, "service": "gembridge-loop-bridge"}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()


class AntigravitySetupTests(unittest.TestCase):
    def test_fresh_install(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg_path = tmp_path / "antigravity" / "mcp_config.json"
            skills_dir = tmp_path / "antigravity" / "skills"
            db_path = tmp_path / "custom" / "loops.db"

            res = ag.install_antigravity(
                mcp_config_path=cfg_path,
                skills_dir=skills_dir,
                db_path=db_path,
            )

            self.assertTrue(res["ok"])
            self.assertFalse(res["dry_run"])
            self.assertTrue(res["mcp_config_changed"])
            self.assertTrue(res["skill_changed"])
            self.assertIsNone(res["backup_path"])
            self.assertTrue(cfg_path.is_file())
            self.assertFalse(cfg_path.with_name("mcp_config.json.bak").exists())

            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertIn("mcpServers", cfg)
            self.assertIn(ag.DEFAULT_SERVER_NAME, cfg["mcpServers"])
            entry = cfg["mcpServers"][ag.DEFAULT_SERVER_NAME]
            self.assertEqual(Path(entry["command"]).resolve(), Path(sys.executable).resolve())
            self.assertEqual(entry["args"], [str(ag.default_server_script_path())])
            self.assertEqual(entry["env"], {"GEMBRIDGE_LOOP_DB": str(db_path.resolve())})

            skill_dst = skills_dir / ag.DEFAULT_SKILL_DIR_NAME / ag.DEFAULT_SKILL_FILENAME
            self.assertTrue(skill_dst.is_file())
            self.assertEqual(
                skill_dst.read_text(encoding="utf-8"),
                ag.default_skill_source_path().read_text(encoding="utf-8"),
            )

    def test_idempotent_reinstall_preserves_existing_servers_and_creates_backup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg_path = tmp_path / "mcp_config.json"
            skills_dir = tmp_path / "skills"
            db_path = tmp_path / "loops.db"

            original_cfg = {
                "schemaVersion": 2,
                "mcpServers": {
                    "filesystem": {
                        "command": "npx",
                        "args": ["-y", "@modelcontextprotocol/server-filesystem", "."],
                    },
                    "github": {
                        "command": "gh-mcp",
                        "args": [],
                        "env": {"GITHUB_TOKEN": "redacted"},
                    },
                },
            }
            original_text = json.dumps(original_cfg, indent=2) + "\n"
            cfg_path.write_text(original_text, encoding="utf-8")

            first = ag.install_antigravity(
                mcp_config_path=cfg_path,
                skills_dir=skills_dir,
                db_path=db_path,
            )
            self.assertTrue(first["mcp_config_changed"])
            self.assertTrue(first["skill_changed"])
            self.assertEqual(first["preserved_servers"], ["filesystem", "github"])
            backup = Path(first["backup_path"])
            self.assertTrue(backup.is_file())
            self.assertEqual(backup.read_text(encoding="utf-8"), original_text)

            merged = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertEqual(merged["schemaVersion"], 2)
            self.assertEqual(merged["mcpServers"]["filesystem"], original_cfg["mcpServers"]["filesystem"])
            self.assertEqual(merged["mcpServers"]["github"], original_cfg["mcpServers"]["github"])
            self.assertIn(ag.DEFAULT_SERVER_NAME, merged["mcpServers"])

            # Second run with identical args must be idempotent and preserve everything
            second = ag.install_antigravity(
                mcp_config_path=cfg_path,
                skills_dir=skills_dir,
                db_path=db_path,
            )
            self.assertTrue(second["ok"])
            self.assertFalse(second["mcp_config_changed"])
            self.assertFalse(second["skill_changed"])
            self.assertIsNone(second["backup_path"])
            self.assertEqual(second["preserved_servers"], ["filesystem", "github"])

            after_second = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertEqual(after_second, merged)

    def test_dry_run_install_and_uninstall_do_not_mutate_disk(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg_path = tmp_path / "mcp_config.json"
            skills_dir = tmp_path / "skills"
            db_path = tmp_path / "loops.db"

            # Dry-run on fresh paths creates nothing
            dry = ag.install_antigravity(
                mcp_config_path=cfg_path,
                skills_dir=skills_dir,
                db_path=db_path,
                dry_run=True,
            )
            self.assertTrue(dry["ok"])
            self.assertTrue(dry["dry_run"])
            self.assertTrue(dry["mcp_config_changed"])
            self.assertTrue(dry["skill_changed"])
            self.assertFalse(cfg_path.exists())
            self.assertFalse(skills_dir.exists())

            # Real install, then dry-run uninstall must keep everything intact
            ag.install_antigravity(
                mcp_config_path=cfg_path,
                skills_dir=skills_dir,
                db_path=db_path,
            )
            skill_dst = skills_dir / ag.DEFAULT_SKILL_DIR_NAME / ag.DEFAULT_SKILL_FILENAME
            dry_un = ag.uninstall_antigravity(
                mcp_config_path=cfg_path,
                skills_dir=skills_dir,
                dry_run=True,
            )
            self.assertTrue(dry_un["ok"])
            self.assertTrue(dry_un["dry_run"])
            self.assertTrue(dry_un["mcp_removed"])
            self.assertTrue(dry_un["skill_removed"])
            self.assertTrue(dry_un["skill_dir_removed"])
            self.assertTrue(skill_dst.is_file())
            self.assertIn(ag.DEFAULT_SERVER_NAME, json.loads(cfg_path.read_text(encoding="utf-8"))["mcpServers"])

    def test_status_before_after_install_and_bridge_health(self) -> None:
        srv = HTTPServer(("127.0.0.1", 0), _MockHealthHandler)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            health_url = f"http://127.0.0.1:{port}/health"
            with tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                cfg_path = tmp_path / "mcp_config.json"
                skills_dir = tmp_path / "skills"
                db_path = tmp_path / "loops.db"

                before = ag.get_status(
                    mcp_config_path=cfg_path,
                    skills_dir=skills_dir,
                    db_path=db_path,
                    bridge_health_url=health_url,
                )
                self.assertFalse(before["ready"])
                self.assertFalse(before["mcp_config"]["registered"])
                self.assertFalse(before["skill"]["installed"])
                self.assertTrue(before["bridge"]["reachable"])
                self.assertEqual(before["bridge"]["status_code"], 200)

                ag.install_antigravity(
                    mcp_config_path=cfg_path,
                    skills_dir=skills_dir,
                    db_path=db_path,
                )

                after = ag.get_status(
                    mcp_config_path=cfg_path,
                    skills_dir=skills_dir,
                    db_path=db_path,
                    bridge_health_url=health_url,
                )
                self.assertTrue(after["ready"])
                self.assertTrue(after["mcp_config"]["registered"])
                self.assertTrue(after["mcp_config"]["matches_expected"])
                self.assertTrue(after["skill"]["installed"])
                self.assertTrue(after["skill"]["up_to_date"])
                self.assertTrue(after["bridge"]["reachable"])

                # Unreachable bridge port reports ready=False cleanly
                down = ag.get_status(
                    mcp_config_path=cfg_path,
                    skills_dir=skills_dir,
                    db_path=db_path,
                    bridge_health_url="http://127.0.0.1:1/health",
                    bridge_timeout_sec=0.3,
                )
                self.assertFalse(down["bridge"]["reachable"])
                self.assertFalse(down["ready"])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_uninstall_removes_only_gembridge_and_cleans_empty_skill_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg_path = tmp_path / "mcp_config.json"
            skills_dir = tmp_path / "skills"
            db_path = tmp_path / "loops.db"

            cfg_path.write_text(
                json.dumps({"mcpServers": {"keepme": {"command": "echo", "args": ["hi"]}}}, indent=2) + "\n",
                encoding="utf-8",
            )
            ag.install_antigravity(
                mcp_config_path=cfg_path,
                skills_dir=skills_dir,
                db_path=db_path,
            )

            un = ag.uninstall_antigravity(
                mcp_config_path=cfg_path,
                skills_dir=skills_dir,
            )
            self.assertTrue(un["ok"])
            self.assertTrue(un["mcp_removed"])
            self.assertTrue(un["skill_removed"])
            self.assertTrue(un["skill_dir_removed"])
            self.assertEqual(un["preserved_servers"], ["keepme"])
            self.assertTrue(Path(un["backup_path"]).is_file())

            remaining_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertNotIn(ag.DEFAULT_SERVER_NAME, remaining_cfg["mcpServers"])
            self.assertIn("keepme", remaining_cfg["mcpServers"])
            self.assertFalse((skills_dir / ag.DEFAULT_SKILL_DIR_NAME).exists())

            # Second uninstall is a clean no-op
            un2 = ag.uninstall_antigravity(
                mcp_config_path=cfg_path,
                skills_dir=skills_dir,
            )
            self.assertTrue(un2["ok"])
            self.assertFalse(un2["mcp_removed"])
            self.assertFalse(un2["skill_removed"])
            self.assertIsNone(un2["backup_path"])

    def test_cli_flags_and_invalid_json_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg_path = tmp_path / "mcp_config.json"
            skills_dir = tmp_path / "skills"
            db_path = tmp_path / "loops.db"

            # CLI --dry-run --json
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = ag.main([
                    "--dry-run",
                    "--json",
                    "--mcp-config", str(cfg_path),
                    "--skills-dir", str(skills_dir),
                    "--db", str(db_path),
                ])
            self.assertEqual(rc, 0)
            out = json.loads(buf.getvalue())
            self.assertTrue(out["dry_run"])
            self.assertFalse(cfg_path.exists())

            # CLI install
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = ag.main([
                    "--json",
                    "--mcp-config", str(cfg_path),
                    "--skills-dir", str(skills_dir),
                    "--db", str(db_path),
                ])
            self.assertEqual(rc, 0)
            self.assertTrue(cfg_path.is_file())

            # CLI --status --json
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = ag.main([
                    "--status",
                    "--json",
                    "--mcp-config", str(cfg_path),
                    "--skills-dir", str(skills_dir),
                    "--db", str(db_path),
                    "--bridge-url", "http://127.0.0.1:1/health",
                ])
            self.assertEqual(rc, 0)
            status_out = json.loads(buf.getvalue())
            self.assertTrue(status_out["mcp_config"]["registered"])
            self.assertTrue(status_out["skill"]["installed"])

            # CLI --uninstall --json
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = ag.main([
                    "--uninstall",
                    "--json",
                    "--mcp-config", str(cfg_path),
                    "--skills-dir", str(skills_dir),
                ])
            self.assertEqual(rc, 0)
            self.assertTrue(json.loads(buf.getvalue())["mcp_removed"])

            # Corrupted JSON must fail safely without clobbering file
            cfg_path.write_text("{not valid json", encoding="utf-8")
            err_buf = io.StringIO()
            with redirect_stderr(err_buf):
                rc = ag.main([
                    "--mcp-config", str(cfg_path),
                    "--skills-dir", str(skills_dir),
                ])
            self.assertEqual(rc, 1)
            self.assertEqual(cfg_path.read_text(encoding="utf-8"), "{not valid json")


if __name__ == "__main__":
    unittest.main(verbosity=2)
