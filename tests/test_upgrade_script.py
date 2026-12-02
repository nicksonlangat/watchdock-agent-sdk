# Run from the repo root as root: sudo python -m unittest tests.test_upgrade_script
"""Runs the real upgrade.sh against a fake install, with stub systemctl, curl and pip on PATH."""

from __future__ import annotations

import io
import os
import shutil
import signal
import subprocess
import tarfile
import tempfile
import time
import unittest
from pathlib import Path

UPGRADE_SCRIPT = Path(__file__).resolve().parent.parent / "upgrade.sh"
BASH = "/bin/bash"
CI_RUNNER_UID = 1001
FAKE_REPO_URL = "https://example.invalid/agent"

FAKE_SYSTEMCTL = """#!/usr/bin/env bash
echo "$*" >> "$STUB_LOG"
case "$1" in
    start) echo active > "$STUB_STATE" ;;
    stop) echo inactive > "$STUB_STATE" ;;
    is-active)
        if [ -n "${STUB_NEW_AGENT_CRASHES:-}" ] && grep -q "new agent" "$WATCHDOCK_INSTALL_DIR/agent.py"; then exit 3; fi
        [ "$(cat "$STUB_STATE")" = active ] ;;
    show) echo 0 ;;
esac
"""
FAKE_CURL = """#!/usr/bin/env bash
[ -n "${STUB_DOWNLOAD_FAILS:-}" ] && exit 22
for arg in "$@"; do
    case "$arg" in */releases/latest) echo "${arg%/latest}/tag/agent-v2.0.0"; exit 0 ;; esac
done
while [ $# -gt 0 ]; do
    if [ "$1" = "-o" ] && [ "$2" != /dev/null ]; then cp "$STUB_TARBALL" "$2"; fi
    shift
done
"""
FAKE_PIP = """#!/usr/bin/env bash
touch "$(dirname "$0")/../installed-by-new-release"
[ -n "${STUB_PIP_STARTED:-}" ] && touch "$STUB_PIP_STARTED" && sleep 30
exit "${STUB_PIP_EXIT:-0}"
"""


def write_executable(path: Path, content: str) -> None:
    path.write_text(content)
    path.chmod(0o755)


def build_release_tarball(path: Path) -> None:
    """Like an old CI-built release: every entry owned by the CI runner's uid."""
    files = {"agent.py": "new agent\n", "VERSION": "2.0.0\n", "requirements.txt": "", "new_module.py": "added\n"}
    with tarfile.open(path, "w:gz") as tarball:
        for name, content in files.items():
            file_bytes = content.encode()
            entry = tarfile.TarInfo(f"watchdock-agent-2.0.0/{name}")
            entry.size, entry.uid, entry.gid, entry.mode = len(file_bytes), CI_RUNNER_UID, CI_RUNNER_UID, 0o644
            tarball.addfile(entry, io.BytesIO(file_bytes))


@unittest.skipUnless(hasattr(os, "geteuid") and os.geteuid() == 0, "upgrade.sh refuses to run without root")
class UpgradeScriptTest(unittest.TestCase):
    def setUp(self) -> None:
        self.work_dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.work_dir, ignore_errors=True)
        self.install_dir = self.work_dir / "opt" / "watchdock-agent"
        self.backup_dir = Path(f"{self.install_dir}-backup")
        (self.install_dir / "venv" / "bin").mkdir(parents=True)
        (self.install_dir / "agent.py").write_text("old agent\n")
        (self.install_dir / "VERSION").write_text("1.0.0\n")
        (self.install_dir / "requirements.txt").write_text("")
        (self.install_dir / "agent_config.json").write_text('{"api_endpoint": "http://127.0.0.1:8200/api"}')
        (self.install_dir / ".pending-upgrade.sh").write_text("# what auto-update downloaded\n")
        write_executable(self.install_dir / "venv" / "bin" / "pip", FAKE_PIP)

        stub_bin = self.work_dir / "bin"
        stub_bin.mkdir()
        write_executable(stub_bin / "systemctl", FAKE_SYSTEMCTL)
        write_executable(stub_bin / "curl", FAKE_CURL)
        tarball = self.work_dir / "release.tar.gz"
        build_release_tarball(tarball)
        (self.work_dir / "service-state").write_text("active")
        self.systemctl_log = self.work_dir / "systemctl.log"
        self.environment = {
            "PATH": f"{stub_bin}:{os.environ['PATH']}",
            "WATCHDOCK_INSTALL_DIR": str(self.install_dir),
            "WATCHDOCK_REPO_URL": FAKE_REPO_URL,
            "WATCHDOCK_UPGRADE_LOCK": str(self.work_dir / "upgrade.lock"),
            "WATCHDOCK_START_WAIT_SECONDS": "0",
            "STUB_LOG": str(self.systemctl_log),
            "STUB_STATE": str(self.work_dir / "service-state"),
            "STUB_TARBALL": str(tarball),
        }

    def run_upgrade(self, *arguments: str, **overrides: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(  # noqa: S603 -- runs this repo's upgrade.sh with test-chosen arguments
            [BASH, str(UPGRADE_SCRIPT), *arguments],
            env={**self.environment, **overrides},
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )

    def systemctl_calls(self) -> list[str]:
        return self.systemctl_log.read_text().splitlines() if self.systemctl_log.exists() else []

    def agent_code(self) -> str:
        return (self.install_dir / "agent.py").read_text()

    def test_installs_the_release_owned_by_root_and_keeps_the_config(self) -> None:
        upgrade_run = self.run_upgrade("2.0.0")

        self.assertEqual(upgrade_run.returncode, 0, upgrade_run.stdout + upgrade_run.stderr)
        self.assertEqual(self.agent_code(), "new agent\n")
        self.assertTrue((self.install_dir / "agent_config.json").read_text().startswith('{"api_endpoint"'))
        self.assertEqual((self.install_dir / "agent.py").stat().st_uid, 0)
        self.assertEqual(self.install_dir.stat().st_uid, 0)
        self.assertFalse(self.backup_dir.exists())
        self.assertFalse((self.install_dir / ".pending-upgrade.sh").exists())

    def test_latest_resolves_to_the_newest_release(self) -> None:
        upgrade_run = self.run_upgrade()

        self.assertEqual(upgrade_run.returncode, 0, upgrade_run.stdout + upgrade_run.stderr)
        self.assertEqual(self.agent_code(), "new agent\n")

    def test_a_malformed_version_is_rejected_before_anything_changes(self) -> None:
        upgrade_run = self.run_upgrade("abc")

        self.assertNotEqual(upgrade_run.returncode, 0)
        self.assertIn("Not a release version", upgrade_run.stderr)
        self.assertFalse(any(call.startswith("stop") for call in self.systemctl_calls()))

    def test_a_failed_download_never_stops_the_agent(self) -> None:
        upgrade_run = self.run_upgrade("2.0.0", STUB_DOWNLOAD_FAILS="1")

        self.assertNotEqual(upgrade_run.returncode, 0)
        self.assertFalse(any(call.startswith("stop") for call in self.systemctl_calls()))
        self.assertEqual(self.agent_code(), "old agent\n")

    def test_a_failed_dependency_install_restores_the_old_agent_exactly(self) -> None:
        upgrade_run = self.run_upgrade("2.0.0", STUB_PIP_EXIT="1")

        self.assertNotEqual(upgrade_run.returncode, 0)
        self.assertEqual(self.agent_code(), "old agent\n")
        self.assertFalse((self.install_dir / "new_module.py").exists())
        self.assertFalse((self.install_dir / "venv" / "installed-by-new-release").exists())
        self.assertIn("start watchdock-agent", self.systemctl_calls())

    def test_a_new_agent_that_will_not_stay_up_is_rolled_back(self) -> None:
        upgrade_run = self.run_upgrade("2.0.0", STUB_NEW_AGENT_CRASHES="1")

        self.assertNotEqual(upgrade_run.returncode, 0)
        self.assertEqual(self.agent_code(), "old agent\n")
        self.assertEqual(self.systemctl_calls().count("start watchdock-agent"), 2)

    def test_being_terminated_mid_upgrade_restores_and_restarts_the_agent(self) -> None:
        pip_started = self.work_dir / "pip-started"
        upgrade_process = subprocess.Popen(  # noqa: S603 -- runs this repo's upgrade.sh with fixed arguments
            [BASH, str(UPGRADE_SCRIPT), "2.0.0"],
            env={**self.environment, "STUB_PIP_STARTED": str(pip_started)},
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        deadline = time.monotonic() + 20
        while not pip_started.exists() and time.monotonic() < deadline:
            time.sleep(0.05)

        # Like Ctrl-C or a dropped SSH session: the whole process group gets the signal.
        os.killpg(upgrade_process.pid, signal.SIGTERM)
        upgrade_process.wait(timeout=30)

        self.assertTrue(pip_started.exists())
        self.assertEqual(self.agent_code(), "old agent\n")
        self.assertEqual(self.systemctl_calls().count("start watchdock-agent"), 1)


if __name__ == "__main__":
    unittest.main()
