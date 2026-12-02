# Run from the repo root: python -m unittest discover -s tests -t .
import subprocess
import unittest
from types import SimpleNamespace
from unittest import mock

from docker_monitor import DockerMonitor


def build_monitor(*, is_docker_available: bool) -> DockerMonitor:
    monitor = DockerMonitor.__new__(DockerMonitor)
    monitor.logger = mock.Mock()
    monitor.docker_available = is_docker_available
    return monitor


def docker_ps_result(*, returncode: int) -> SimpleNamespace:
    return SimpleNamespace(returncode=returncode, stdout="", stderr="")


class CollectAllContainersTest(unittest.TestCase):
    def test_no_containers_is_an_empty_report_to_send(self) -> None:
        with mock.patch("subprocess.run", return_value=docker_ps_result(returncode=0)):
            self.assertEqual(build_monitor(is_docker_available=True).collect_all_containers(), [])

    def test_failed_docker_ps_sends_nothing(self) -> None:
        with mock.patch("subprocess.run", return_value=docker_ps_result(returncode=1)):
            self.assertIsNone(build_monitor(is_docker_available=True).collect_all_containers())

    def test_docker_ps_timeout_sends_nothing(self) -> None:
        with mock.patch("subprocess.run", side_effect=subprocess.TimeoutExpired("docker", 30)):
            self.assertIsNone(build_monitor(is_docker_available=True).collect_all_containers())

    def test_unavailable_docker_sends_nothing(self) -> None:
        self.assertIsNone(build_monitor(is_docker_available=False).collect_all_containers())


if __name__ == "__main__":
    unittest.main()
