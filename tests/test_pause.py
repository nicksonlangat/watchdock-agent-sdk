# Run from the repo root: python -m unittest discover -s tests -t .
from __future__ import annotations

import logging
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import reporting_loops
from config import Config
from reporting_loops import PAUSED_POLL_SECONDS, ReportingLoopsMixin


def build_config(stored_settings: dict[str, object]) -> Config:
    config_dir = tempfile.mkdtemp()
    config = Config(config_file=str(Path(config_dir) / "agent_config.json"))
    config.config.update({"api_endpoint": "https://api.example.test/api", "api_token": "token", **stored_settings})
    return config


def serve_config(config: Config, server_config: dict[str, object]) -> None:
    server_response = mock.Mock()
    server_response.json.return_value = server_config
    with mock.patch("config.requests.get", return_value=server_response):
        config.fetch_server_config(force=True)


class MetricsOnlyAgent(ReportingLoopsMixin):
    def __init__(self, config: Config) -> None:
        self.config = config
        self.logger = logging.getLogger("test-agent")
        self.running = True
        self.sent_report_count = 0

    def _send_server_metrics(self) -> None:
        self.sent_report_count += 1

    def _check_for_update(self) -> None:
        return None


def run_one_metrics_pass(agent: MetricsOnlyAgent) -> list[float]:
    """Runs the metrics loop until its first sleep and returns what it slept for."""
    sleeps: list[float] = []

    def stop_after_first_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        agent.running = False

    with mock.patch.object(reporting_loops.time, "sleep", side_effect=stop_after_first_sleep):
        agent._metrics_loop()
    return sleeps


class PauseConfigTest(unittest.TestCase):
    def test_server_config_pauses_and_resumes_the_agent(self) -> None:
        config = build_config({})

        with self.assertLogs("config", level="INFO") as pause_logs:
            serve_config(config, {"paused": True})
        self.assertTrue(config.is_paused())
        self.assertIn("reporting stops", " ".join(pause_logs.output))

        with self.assertLogs("config", level="INFO") as resume_logs:
            serve_config(config, {"paused": False})
        self.assertFalse(config.is_paused())
        self.assertIn("Server resumed", " ".join(resume_logs.output))

    def test_a_backend_without_the_flag_leaves_the_last_known_state(self) -> None:
        config = build_config({"paused": True})

        serve_config(config, {"metrics_interval": 60})

        self.assertTrue(config.is_paused())


class PausedLoopTest(unittest.TestCase):
    def test_paused_agent_sends_nothing_and_polls_again_soon(self) -> None:
        config = build_config({"paused": True})
        agent = MetricsOnlyAgent(config)

        with mock.patch.object(config, "fetch_server_config", return_value=True):
            sleeps = run_one_metrics_pass(agent)

        self.assertEqual(agent.sent_report_count, 0)
        self.assertEqual(sleeps, [PAUSED_POLL_SECONDS])

    def test_running_agent_sends_and_waits_its_interval(self) -> None:
        config = build_config({"paused": False, "metrics_interval": 120})
        agent = MetricsOnlyAgent(config)

        with mock.patch.object(config, "fetch_server_config", return_value=True):
            sleeps = run_one_metrics_pass(agent)

        self.assertEqual(agent.sent_report_count, 1)
        self.assertEqual(sleeps, [120])


if __name__ == "__main__":
    unittest.main()
