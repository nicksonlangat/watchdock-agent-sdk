#!/usr/bin/env python3
"""
Nginx log collector.
Tails nginx access and error log files, parses lines using the watchdock log format,
and sends raw per-request access events and error events to WatchDock.
"""

import json
import logging
import os
import re
import time
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlparse

import requests


# Watchdock access log format:
# $remote_addr [$time_local] "$request" $status $body_bytes_sent $request_time $upstream_response_time $request_id
# Example: 203.0.113.1 [26/Feb/2026:10:23:01 +0000] "GET /api/ HTTP/1.1" 200 1234 0.043 0.041 5f8a9c3e1b2d4f6a8c9e0d1f2a3b4c5d
#
# $request_id is trailing and optional for backward compatibility: sources still using the
# older format (without it) keep working, they just won't get error/request correlation.
ACCESS_LOG_RE = re.compile(
    r'^(\S+) \[([^\]]+)\] "(\S+) (\S+)[^"]*" (\d+) (\d+) ([\d.]+|-) ([\d.]+|-)(?:\s+(\S+))?'
)

# Real HTTP methods only -- anything else in this capture group means nginx
# logged raw, unparseable bytes as $request. The most common cause is a TLS
# ClientHello sent to a plain-HTTP port (routine internet-wide scanning):
# nginx can't parse a request line out of it, so it logs the handshake bytes
# verbatim, and this regex's \S+ happily captures a chunk of those bytes as
# "method". The backend's method field is max 10 chars and rejects the whole
# batch on one bad event, so filtering here -- same place a line with an
# unparseable timestamp already gets dropped -- keeps that noise off the wire
# entirely instead of relying on the backend's 400 and the bisection-retry
# fallback in _handle_validation_failure to clean it up after the fact.
VALID_HTTP_METHODS = frozenset(
    {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS", "TRACE", "CONNECT"}
)

# Nginx error log format:
# 2026/02/26 10:23:01 [error] 12345#0: *1 message
# 2026/02/26 10:23:01 [warn]  12345#0: message (no asterisk prefix)
ERROR_LOG_RE = re.compile(
    r'^(\d{4}/\d{2}/\d{2} \d{2}:\d{2}:\d{2}) \[(\w+)\] \d+#\d+: (?:\*\d+ )?(.+)$'
)

# Cap on events per POST so a large backlog (e.g. after a restart with no persisted
# state, or recovering from an extended backend outage) can't produce a payload big
# enough to get rejected with 413, which would otherwise drop the whole batch.
MAX_EVENTS_PER_BATCH = 200

# A source that's over its plan's monthly log limit gets HTTP 429 on every
# send no matter how often we retry. Without backing off, a stalled source
# still gets its (ever-growing) unsent backlog re-read and re-parsed every
# single cycle for nothing — the actual cost that motivated this backoff.
# Starts short so a transient/borderline limit recovers quickly, doubles on
# each further 429 to a 1-hour ceiling either because the calendar month
# rolled over or because the plan limit was raised.
QUOTA_BACKOFF_INITIAL_SECONDS = 300
QUOTA_BACKOFF_MAX_SECONDS = 3600

# Caps how many lines a single read-parse-send-commit round processes per
# path. Before this, one collect_and_send() cycle read and sent the ENTIRE
# unread backlog for a path in one all-or-nothing pass -- fine for a normal
# small hourly delta, but on a source whose offset had fallen far behind
# (found one 34MB / ~230k-line backlog a month stale), that meant thousands
# of sequential POSTs in one pass, and a single transient failure anywhere
# in that pass (one 502 among a thousand requests is close to inevitable)
# discarded the entire pass's progress -- the whole backlog got re-read and
# re-sent from scratch next cycle, forever, never catching up. Bounding each
# round means a transient failure only costs this round's lines; everything
# already committed in earlier rounds this cycle stays committed.
MAX_LINES_PER_ROUND = 5000

# Caps how many rounds a single collect_and_send() call will run, so a very
# large backlog still yields back to the outer collection loop (and its
# running/shutdown check) periodically instead of blocking it indefinitely.
# Any backlog beyond this many rounds is simply picked up next cycle.
MAX_ROUNDS_PER_CYCLE = 20


class NginxLogCollector:
    """
    Reads nginx access and error log files for each configured NginxLogSource,
    parses new lines since the last collection, and sends raw per-request events
    and error events to the WatchDock backend.

    File read offsets are persisted to disk and only advanced, one bounded
    round at a time (see MAX_LINES_PER_ROUND), once every event in that
    round has either sent successfully or been dropped as permanently
    unparseable (see _handle_validation_failure) -- so a process restart or
    a transient/oversized-send failure never silently drops log lines, and
    a single malformed line can't block the offset forever either. Rounds
    are bounded specifically so a large backlog (a source whose offset has
    fallen far behind) commits progress incrementally instead of needing
    its entire unread backlog to send successfully in one all-or-nothing
    pass -- otherwise a single transient failure anywhere in that pass
    (increasingly likely the more requests a pass needs) would discard the
    whole thing and restart the backlog from scratch next cycle, forever.
    When a path is shared by multiple sources
    (e.g. filtered by different path prefixes), the offset for that path only
    advances once every source that reads it has sent successfully within
    that round — a partial failure just means some events get retried next
    round or next cycle rather than lost.

    A source whose organization is over its plan's monthly nginx-log limit
    gets backed off (see QUOTA_BACKOFF_*) instead of being retried every
    cycle: its send will fail regardless, so retrying immediately only buys
    another full read-and-parse of its unsent backlog for nothing. Backoff
    state is in-memory only (reset on restart) and keyed by source id, not
    path — see collect_and_send for how that interacts with path sharing.
    """

    def __init__(self, config):
        self.config = config
        self.logger = logging.getLogger(__name__)
        self._state_path = self._resolve_state_path()
        # Byte offsets keyed by file path, persisted across restarts.
        self._file_positions: Dict[str, int] = self._load_positions()
        # source_id -> (monotonic time backoff ends, current backoff duration).
        # The duration is kept alongside the deadline so a repeat 429 after
        # this backoff expires can double it rather than restarting at the
        # initial value.
        self._quota_backoff: Dict[str, Tuple[float, float]] = {}

    def _resolve_state_path(self) -> str:
        config_file = getattr(self.config, "config_file", "agent_config.json")
        directory = os.path.dirname(os.path.abspath(config_file))
        return os.path.join(directory, ".nginx_positions.json")

    def _load_positions(self) -> Dict[str, int]:
        try:
            with open(self._state_path, "r") as f:
                return json.load(f)
        except FileNotFoundError:
            return {}
        except Exception as e:
            self.logger.warning(f"Could not load persisted nginx file positions, starting fresh: {e}")
            return {}

    def _save_positions(self) -> None:
        try:
            with open(self._state_path, "w") as f:
                json.dump(self._file_positions, f)
        except Exception as e:
            self.logger.warning(f"Could not persist nginx file positions: {e}")

    # ------------------------------------------------------------------
    # Quota backoff
    # ------------------------------------------------------------------

    def _is_backed_off(self, source_id: str) -> bool:
        entry = self._quota_backoff.get(source_id)
        return entry is not None and time.monotonic() < entry[0]

    def _register_quota_exceeded(self, source_id: str) -> None:
        """Start or extend backoff for a source that just got HTTP 429.

        A no-op if it's already backing off: a large unsent backlog can
        span many chunks, and every chunk in the same cycle will also come
        back 429 — without this guard each of those would double the
        duration in turn, so one over-limit cycle could jump straight to
        the 1-hour ceiling instead of the intended gradual ramp.
        """
        if self._is_backed_off(source_id):
            return
        _, prev_duration = self._quota_backoff.get(source_id, (0.0, 0.0))
        duration = (
            min(prev_duration * 2, QUOTA_BACKOFF_MAX_SECONDS)
            if prev_duration
            else QUOTA_BACKOFF_INITIAL_SECONDS
        )
        self._quota_backoff[source_id] = (time.monotonic() + duration, duration)
        self.logger.info(
            f"Nginx source {source_id} is over its plan's monthly log limit; "
            f"backing off for {int(duration)}s instead of retrying every cycle"
        )

    def _clear_backoff(self, source_id: str) -> None:
        self._quota_backoff.pop(source_id, None)

    # ------------------------------------------------------------------
    # Public entry point
    # ------------------------------------------------------------------

    def collect_and_send(self) -> None:
        """
        Called once per nginx_interval. Runs bounded rounds of read-parse-
        send-commit (see MAX_LINES_PER_ROUND) for every configured
        NginxLogSource, back to back, until every active path has caught up
        to the current end of file or MAX_ROUNDS_PER_CYCLE is hit, whichever
        comes first. A source whose offset is only a normal cycle's delta
        behind finishes in a single round, same as before; a source with a
        large backlog drains it in bounded, incrementally-committed slices
        instead of one all-or-nothing pass over the whole thing.
        """
        nginx_sources = self.config.get("nginx_sources", [])
        if not nginx_sources:
            return

        for _ in range(MAX_ROUNDS_PER_CYCLE):
            if not self._run_round(nginx_sources):
                break

    def _run_round(self, nginx_sources: List[dict]) -> bool:
        """
        Runs one bounded read-parse-send-commit round across every
        configured source. Returns True if any path that succeeded this
        round still has more content beyond MAX_LINES_PER_ROUND waiting
        (i.e. collect_and_send should run another round), False otherwise.

        A path whose round failed is deliberately excluded from that check:
        it's left to retry on the normal next-cycle cadence (the collection
        loop's sleep(nginx_interval)) rather than being retried immediately
        in a tight loop, which would just hammer the same transient failure
        again with no backoff.
        """
        # A path is "active" this round only if every source referencing it
        # is within its plan's limit. If even one is backed off, the whole
        # path is skipped rather than reading it for its healthy sibling:
        # the offset is committed per-path (see below), so advancing it on
        # the sibling's success alone would silently skip past the backed-
        # off source's unprocessed share once its backoff clears. Skipping
        # the read entirely is also the actual point of backing off — a
        # source with no active path never gets its backlog re-parsed.
        path_sources: Dict[str, List[dict]] = {}
        for source in nginx_sources:
            for path in (source["access_log_path"], source["error_log_path"]):
                path_sources.setdefault(path, []).append(source)
        active_paths = {
            path
            for path, sources in path_sources.items()
            if not any(self._is_backed_off(s["id"]) for s in sources)
        }

        # Read each unique active file path exactly once per round, capped
        # at MAX_LINES_PER_ROUND. Reading does not mutate self._file_positions
        # yet — that only happens once we know every consumer of a path
        # succeeded.
        access_lines_by_path: Dict[str, Tuple[List[str], int, bool]] = {}
        error_lines_by_path: Dict[str, Tuple[List[str], int, bool]] = {}
        path_succeeded: Dict[str, bool] = {}

        for source in nginx_sources:
            for store, path in [
                (access_lines_by_path, source["access_log_path"]),
                (error_lines_by_path, source["error_log_path"]),
            ]:
                if path not in store and path in active_paths:
                    store[path] = self._read_new_lines(path, max_lines=MAX_LINES_PER_ROUND)
                    path_succeeded[path] = True

        # Process each source with its collected lines.
        for source in nginx_sources:
            source_id = source["id"]
            prefix = source.get("filter_path_prefix", "")

            access_path = source["access_log_path"]
            access_lines, _, _ = access_lines_by_path.get(access_path, ([], 0, False))
            events = self._parse_access_lines(access_lines, prefix)
            if events and not self._send_access_events(source_id, events):
                path_succeeded[access_path] = False

            error_path = source["error_log_path"]
            error_lines, _, _ = error_lines_by_path.get(error_path, ([], 0, False))
            error_events = self._parse_error_lines(error_lines)
            if error_events and not self._send_error_events(source_id, error_events):
                path_succeeded[error_path] = False

        # Commit offsets only for paths where every source that reads them
        # sent successfully this round. Anything else is retried next cycle,
        # which may re-send already-delivered events for other sources of a
        # shared path — duplicates are an acceptable tradeoff for never
        # silently losing data.
        changed = False
        more_available = False
        for path, (_, new_position, path_more) in {**access_lines_by_path, **error_lines_by_path}.items():
            if not path_succeeded.get(path, True):
                continue
            if self._file_positions.get(path) != new_position:
                self._file_positions[path] = new_position
                changed = True
            if path_more:
                more_available = True

        if changed:
            self._save_positions()

        return more_available

    # ------------------------------------------------------------------
    # File reading
    # ------------------------------------------------------------------

    def _read_new_lines(self, path: str, max_lines: Optional[int] = None) -> Tuple[List[str], int, bool]:
        """
        Read new lines from a log file since the last recorded offset,
        capped at max_lines if given. Handles log rotation by resetting to
        offset 0 when the file shrinks. Returns (lines, candidate_new_offset,
        more_available) without committing the offset — callers commit it
        only after a successful send. more_available is True when the cap
        was hit before reaching the file's current end, so the caller knows
        there's another round's worth of backlog still to read. Returns
        ([], last known offset, False) if the file does not exist or cannot
        be read, so a transient read error never advances the persisted
        position.
        """
        last_position = self._file_positions.get(path, 0)

        if not os.path.exists(path):
            return [], last_position, False

        try:
            current_size = os.path.getsize(path)

            # Log rotation: file is smaller than our last position.
            if current_size < last_position:
                self.logger.info(f"Nginx log rotation detected: {path}")
                last_position = 0

            # No new content.
            if current_size <= last_position:
                return [], last_position, False

            lines: List[str] = []
            with open(path, "r", errors="replace") as f:
                f.seek(last_position)
                # readline(), not `for line in f`: iterating a file object
                # read-ahead-buffers internally, which makes f.tell() raise
                # ("telling position disabled by next() call") the moment we
                # break out early instead of exhausting the iterator to EOF.
                # readline() has no such buffering, so tell() stays accurate
                # after a capped partial read too.
                while True:
                    raw_line = f.readline()
                    if not raw_line:
                        break
                    stripped = raw_line.strip()
                    if stripped:
                        lines.append(stripped)
                    if max_lines is not None and len(lines) >= max_lines:
                        break
                new_position = f.tell()

            more_available = new_position < current_size
            return lines, new_position, more_available

        except Exception as e:
            self.logger.error(f"Error reading nginx log file {path}: {e}")
            return [], last_position, False

    # ------------------------------------------------------------------
    # Access log parsing
    # ------------------------------------------------------------------

    def _parse_access_line(self, line: str) -> Optional[dict]:
        """
        Parse a single watchdock-format access log line into a raw event dict.
        Returns None if the line doesn't match.
        """
        match = ACCESS_LOG_RE.match(line)
        if not match:
            return None

        ip_address, time_local, method, raw_path, status_str, bytes_str, rt_str, _, request_id = (
            match.group(1),
            match.group(2),
            match.group(3),
            match.group(4),
            match.group(5),
            match.group(6),
            match.group(7),
            match.group(8),
            match.group(9),
        )

        # Not a real request line -- see VALID_HTTP_METHODS for why this happens.
        if method.upper() not in VALID_HTTP_METHODS:
            return None

        # Parse timestamp. Format: 26/Feb/2026:10:23:01 +0000
        try:
            ts = datetime.strptime(time_local, "%d/%b/%Y:%H:%M:%S %z")
        except ValueError:
            return None

        # Strip query string from path.
        endpoint = urlparse(raw_path).path

        # Parse numeric fields.
        status_code = int(status_str)
        bytes_sent = int(bytes_str)
        response_ms = round(float(rt_str) * 1000, 2) if rt_str != "-" else None

        event = {
            "timestamp": ts.isoformat(),
            "ip_address": ip_address,
            "method": method.upper(),
            "endpoint": endpoint,
            "status_code": status_code,
            "response_ms": response_ms,
            "bytes_sent": bytes_sent,
        }
        if request_id:
            event["trace_id"] = request_id
        return event

    def _parse_access_lines(self, lines: List[str], prefix: str) -> List[dict]:
        """
        Parse access log lines into raw per-request event dicts.
        Applies prefix filter (agent side) if configured.
        """
        events: List[dict] = []
        for line in lines:
            parsed = self._parse_access_line(line)
            if parsed is None:
                continue
            if prefix and not parsed["endpoint"].startswith(prefix):
                continue
            events.append(parsed)
        return events

    # ------------------------------------------------------------------
    # Error log parsing
    # ------------------------------------------------------------------

    def _parse_error_lines(self, lines: List[str]) -> List[dict]:
        """
        Parse nginx error log lines into discrete event dicts.
        Skips lines that do not match the expected format.
        """
        events: List[dict] = []
        for line in lines:
            match = ERROR_LOG_RE.match(line)
            if not match:
                continue
            ts_str, level, message = match.group(1), match.group(2), match.group(3)
            try:
                # No offset in nginx error logs: read as host-local (a UTC nginx container on a non-UTC host is off).
                ts = datetime.strptime(ts_str, "%Y/%m/%d %H:%M:%S").astimezone(timezone.utc)  # noqa: UP017 -- agent supports Python 3.8+, datetime.UTC is 3.11+
            except ValueError:
                continue
            events.append({
                "timestamp": ts.isoformat(),
                "level": level.lower(),
                "message": message.strip(),
            })
        return events

    # ------------------------------------------------------------------
    # API calls
    # ------------------------------------------------------------------

    def _send_access_events(self, source_id: str, events: List[dict]) -> bool:
        """POST raw per-request access events to the backend, chunked to stay
        under any reasonable payload size limit. Returns True only if every
        chunk was accepted."""
        all_ok = True
        for chunk in self._chunk(events):
            if not self._post_events("nginx-access-events", source_id, chunk):
                all_ok = False
        return all_ok

    def _send_error_events(self, source_id: str, events: List[dict]) -> bool:
        """POST parsed error events to the backend, chunked the same way as
        access events. Returns True only if every chunk was accepted."""
        all_ok = True
        for chunk in self._chunk(events):
            if not self._post_events("nginx-error-events", source_id, chunk):
                all_ok = False
        return all_ok

    @staticmethod
    def _chunk(events: List[dict]) -> List[List[dict]]:
        return [
            events[i : i + MAX_EVENTS_PER_BATCH]
            for i in range(0, len(events), MAX_EVENTS_PER_BATCH)
        ] or [[]]

    def _post_events(self, endpoint: str, source_id: str, events: List[dict]) -> bool:
        if not events:
            return True

        try:
            response = requests.post(
                f"{self.config.get('api_endpoint')}/core/agent/{endpoint}/",
                json={"nginx_log_source_id": source_id, "events": events},
                headers={
                    "Authorization": f"Bearer {self.config.get('api_token')}",
                    "Content-Type": "application/json",
                },
                timeout=30,
            )
            if response.status_code in (200, 201):
                self._clear_backoff(source_id)
                self.logger.debug(
                    f"Sent {len(events)} events to {endpoint} for source {source_id}"
                )
                return True

            if response.status_code == 429:
                self._register_quota_exceeded(source_id)
                return False

            if response.status_code == 400:
                return self._handle_validation_failure(endpoint, source_id, events, response)

            self.logger.warning(
                f"Failed to send {endpoint}: {response.status_code} - {response.text[:500]}"
            )
            return False
        except Exception as e:
            self.logger.error(f"Error sending {endpoint}: {e}")
            return False

    def _handle_validation_failure(
        self, endpoint: str, source_id: str, events: List[dict], response: "requests.Response"
    ) -> bool:
        """A 400 means the backend rejected this exact payload and will keep
        rejecting it on every retry -- one malformed line (e.g. a bad
        $remote_addr from a misconfigured log_format) used to poison-pill the
        whole source forever, since the read offset only advances on success
        and the same unsendable chunk got re-read and re-sent every cycle
        indefinitely.

        A single event can't be sent piecemeal, so if the chunk is down to
        one it's unrecoverable: log it and treat it as handled so the offset
        can advance past it. Otherwise bisect and retry each half -- this
        isolates whichever event(s) are actually malformed and still
        delivers everything else in the chunk instead of dropping it wholesale.
        """
        if len(events) == 1:
            self.logger.error(
                f"Dropping unparseable {endpoint} event for source {source_id} "
                f"(backend rejected it: {response.text[:300]}): {events[0]}"
            )
            return True

        mid = len(events) // 2
        left_ok = self._post_events(endpoint, source_id, events[:mid])
        right_ok = self._post_events(endpoint, source_id, events[mid:])
        return left_ok and right_ok
