"""Exercise backup/restore orchestration with a fake Docker command only."""

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from unittest import TestCase, skipUnless


ROOT = Path(__file__).resolve().parents[1]
POWERSHELL = shutil.which("pwsh") or shutil.which("powershell")
FAKE_DOCKER = r"""
$ErrorActionPreference = 'Stop'
function global:docker {
    $a = @($args)
    ConvertTo-Json -Compress -InputObject $a | Add-Content -LiteralPath $env:OPS_LOG
    $global:LASTEXITCODE = 0
    if ($env:OPS_FAIL -and $a -contains $env:OPS_FAIL) {
        $global:LASTEXITCODE = 9
        return
    }
    if ($a[0] -eq 'inspect') {
        if ($a[1] -eq 'pg-id') {
            @{ Name = '/custom-postgres-1'; Config = @{
                Image = 'postgres:test'; Env = @('POSTGRES_USER=custom_user', 'POSTGRES_DB=custom_db')
            }; NetworkSettings = @{ Networks = @{} } } | ConvertTo-Json -Depth 8 -Compress
        } else {
            @{ Config = @{ Env = @('DATABASE_URL=postgresql+psycopg://custom_user:secret@postgres/custom_db',
                                   'STORAGE_ROOT=/data/storage') };
               Mounts = @(@{ Type = 'volume'; Destination = '/data/storage'; Name = 'custom_task_volume' })
            } | ConvertTo-Json -Depth 8 -Compress
        }
    } elseif ($a[0] -eq 'compose' -and $a[1] -eq 'ps') {
        if ($a -contains '--services') { 'api'; 'worker'; 'image-worker'; 'frontend' }
        elseif ($a[-1] -eq 'postgres') { 'pg-id' }
        else { 'api-id' }
    } elseif ($a[0] -eq 'compose' -and $a[1] -eq 'cp' -and $a[2].StartsWith('postgres:')) {
        [IO.File]::WriteAllText($a[3], 'mock-database')
    } elseif ($a[0] -eq 'run' -and $a -contains '-czf') {
        $mount = $a | Where-Object { $_.EndsWith(':/backup') } | Select-Object -First 1
        $folder = $mount.Substring(0, $mount.Length - ':/backup'.Length)
        [IO.File]::WriteAllText((Join-Path $folder 'task_storage.tar.gz'), 'mock-storage')
    }
}
if ($env:OPS_MODE -eq 'backup') {
    & $env:OPS_SCRIPT -OutputRoot $env:OPS_BACKUP
} else {
    & $env:OPS_SCRIPT -BackupDirectory $env:OPS_BACKUP -ConfirmRestore
}
"""


@skipUnless(POWERSHELL, "PowerShell not installed")
class OpsScriptTests(TestCase):
    def run_script(self, mode, *, corrupt=False, fail=""):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            backup = root / "backup"
            backup.mkdir()
            if mode == "restore":
                entries = []
                for name in ("crawler.dump", "task_storage.tar.gz"):
                    payload = name.encode()
                    (backup / name).write_bytes(payload)
                    entries.append({"File": name, "Hash": hashlib.sha256(payload).hexdigest()})
                (backup / "sha256.json").write_text(json.dumps(entries), encoding="utf-8")
                if corrupt:
                    (backup / "crawler.dump").write_bytes(b"corrupted")
            log = root / "commands.jsonl"
            env = {
                **os.environ, "OPS_MODE": mode, "OPS_BACKUP": str(backup),
                "OPS_SCRIPT": str(ROOT / "scripts" / f"ops_{mode}.ps1"),
                "OPS_LOG": str(log), "OPS_FAIL": fail,
            }
            result = subprocess.run(
                [POWERSHELL, "-NoLogo", "-NoProfile", "-Command", FAKE_DOCKER],
                env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=40,
            )
            commands = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
            manifests = list(backup.glob("*/sha256.json"))
            return result, commands, len(manifests)

    def test_restore_verifies_checksums_before_any_docker_operation(self):
        result, commands, _ = self.run_script("restore", corrupt=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(commands, [])

    def test_restore_stops_all_writers_and_uses_discovered_database_and_volume(self):
        result, commands, _ = self.run_script("restore")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        stop = next(i for i, cmd in enumerate(commands) if cmd[:2] == ["compose", "stop"])
        drop = next(i for i, cmd in enumerate(commands) if "dropdb" in cmd)
        self.assertLess(stop, drop)
        self.assertIn("image-worker", commands[stop])
        self.assertIn("custom_user", commands[drop])
        self.assertEqual(commands[drop][-1], "custom_db")
        archive = next(cmd for cmd in commands if "sh" in cmd)
        self.assertIn("custom_task_volume:/data", archive)
        self.assertTrue(any(cmd[:2] == ["compose", "start"] for cmd in commands))

    def test_restore_halts_on_database_failure_and_keeps_writers_stopped(self):
        result, commands, _ = self.run_script("restore", fail="dropdb")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(any("createdb" in cmd for cmd in commands))
        self.assertFalse(any(cmd[:2] == ["compose", "start"] for cmd in commands))

    def test_backup_freezes_both_snapshots_and_restores_running_services(self):
        result, commands, manifests = self.run_script("backup")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        stop = next(i for i, cmd in enumerate(commands) if cmd[:2] == ["compose", "stop"])
        dump = next(i for i, cmd in enumerate(commands) if "pg_dump" in cmd)
        archive = next(i for i, cmd in enumerate(commands) if "-czf" in cmd)
        start = next(i for i, cmd in enumerate(commands) if cmd[:2] == ["compose", "start"])
        self.assertLess(stop, dump)
        self.assertLess(dump, archive)
        self.assertLess(archive, start)
        self.assertIn("image-worker", commands[stop])
        self.assertEqual(manifests, 1)

    def test_backup_resumes_services_when_dump_fails(self):
        result, commands, manifests = self.run_script("backup", fail="pg_dump")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(manifests, 0)
        self.assertTrue(any(cmd[:2] == ["compose", "start"] for cmd in commands))
