"""The loops that collect and send reports, each on its own thread.

Every pass re-reads the server's config first. While the server is paused from the dashboard a pass
sends nothing and waits PAUSED_POLL_SECONDS, so reporting stops at once and picks up again within
about that long of a resume. The command loop is not here on purpose: update and restart commands
keep working on a paused server.
"""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING

from config import Config

if TYPE_CHECKING:
    from cert_collector import CertCollector
    from container_log_collector import ContainerLogCollector
    from docker_monitor import DockerMonitor
    from nginx_log_collector import NginxLogCollector

# Matches config.MIN_REFRESH_INTERVAL: polling faster would only re-read the cached config.
PAUSED_POLL_SECONDS = 30
PLAN_UPGRADE_REQUIRED_STATUS = 403


class ReportingLoopsMixin:
    config: Config
    logger: logging.Logger
    running: bool
    docker_monitor: DockerMonitor | None
    container_log_collector: ContainerLogCollector | None
    nginx_log_collector: NginxLogCollector | None
    cert_collector: CertCollector | None

    def _send_server_metrics(self) -> None:
        raise NotImplementedError

    def _check_for_update(self) -> None:
        raise NotImplementedError

    def _wait_while_paused(self) -> bool:
        """Refreshes config; True when paused, after waiting one poll, so the caller skips its pass."""
        self.config.fetch_server_config()
        if not self.config.is_paused():
            return False
        time.sleep(PAUSED_POLL_SECONDS)
        return True

    def _metrics_loop(self) -> None:
        self.logger.info("Starting metrics collection loop")
        while self.running:
            if self._wait_while_paused():
                continue
            try:
                self._send_server_metrics()
            except Exception as error:  # noqa: BLE001  # the loop thread must outlive any failed pass; logged
                self.logger.error(f"Error in metrics loop: {error}")
            if self.config.get("auto_update", False):
                self._check_for_update()
            time.sleep(self.config.get("metrics_interval", 300))

    def _docker_monitoring_loop(self) -> None:
        docker_monitor = self.docker_monitor
        if docker_monitor is None:
            return
        self.logger.info("Starting Docker monitoring loop")
        while self.running:
            if self._wait_while_paused():
                continue
            try:
                containers = docker_monitor.collect_all_containers()
                if containers is not None and docker_monitor.send_container_metrics(containers):
                    self.logger.debug(f"Sent metrics for {len(containers)} containers")
            except Exception as error:  # noqa: BLE001  # the loop thread must outlive any failed pass; logged
                self.logger.error(f"Error in Docker monitoring loop: {error}")
            time.sleep(self.config.get("docker_metrics_interval", 60))

    def _container_log_collection_loop(self) -> None:
        container_log_collector = self.container_log_collector
        if container_log_collector is None:
            return
        self.logger.info("Starting container log collection loop")
        while self.running:
            if self._wait_while_paused():
                continue
            if not self.config.get("collect_container_logs", True):
                time.sleep(self.config.get("container_log_interval", 30))
                continue
            try:
                logs = container_log_collector.collect_logs()
                if logs:
                    status_code = container_log_collector.send_logs(logs)
                    if status_code == PLAN_UPGRADE_REQUIRED_STATUS:
                        self.config.config["collect_container_logs"] = False
                        self.logger.info(
                            "Container log collection disabled — upgrade your plan to access Docker container logs"
                        )
                    else:
                        self.logger.debug(f"Sent {len(logs)} container log entries")
            except Exception as error:  # noqa: BLE001  # the loop thread must outlive any failed pass; logged
                self.logger.error(f"Error in container log collection loop: {error}")
            time.sleep(self.config.get("container_log_interval", 30))

    def _nginx_log_collection_loop(self) -> None:
        nginx_log_collector = self.nginx_log_collector
        if nginx_log_collector is None:
            return
        self.logger.info("Starting nginx log collection loop")
        while self.running:
            if self._wait_while_paused():
                continue
            try:
                nginx_log_collector.collect_and_send()
            except Exception as error:  # noqa: BLE001  # the loop thread must outlive any failed pass; logged
                self.logger.error(f"Error in nginx log collection loop: {error}")
            time.sleep(self.config.get("nginx_interval", 60))

    def _cert_collection_loop(self) -> None:
        cert_collector = self.cert_collector
        if cert_collector is None:
            return
        while self.running:
            if self._wait_while_paused():
                continue
            try:
                cert_collector.collect_and_send()
            except Exception as error:  # noqa: BLE001  # the loop thread must outlive any failed pass; logged
                self.logger.error(f"Error in certificate collection loop: {error}")
            time.sleep(self.config.get("cert_interval", 3600))
