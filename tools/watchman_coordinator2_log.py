#!/usr/bin/env python3
"""Non-blocking, structured diagnostics for Kotletka Coordinator 2.0.

The radio bridge and HID workers must never wait for filesystem I/O.  Producers
therefore only build a small Python object and enqueue it.  One dedicated writer
thread serializes JSONL, flushes it regularly and rotates bounded session files.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
import math
import os
import queue
import sys
import threading
import time
import traceback
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator


LOG_SCHEMA_VERSION = 1
LOG_RETENTION_DAYS = 30
LOG_RETENTION_MAX_FILES = 40
LOG_RETENTION_MAX_BYTES = 128 * 1024 * 1024
LOG_ROTATE_BYTES = 25 * 1024 * 1024
LOG_FLUSH_SECONDS = 0.25
LOG_QUEUE_MAX_RECORDS = 20_000
LOG_SERIALIZE_MAX_ITEMS = 20_000
HID_SUMMARY_INTERVAL_SECONDS = 5.0
HID_SLOW_TRANSACTION_MS = 50.0
_STOP = object()


def _new_identifier() -> str:
    """Return a UUID-sized identifier without importing the network stack."""

    return os.urandom(16).hex()


def _runtime_metadata() -> dict[str, str]:
    """Describe the local runtime without the heavyweight platform module."""

    version = sys.getwindowsversion()
    service_pack = f" {version.service_pack}" if version.service_pack else ""
    return {
        "python": ".".join(str(part) for part in sys.version_info[:3]),
        "platform": (
            f"Windows-{version.major}.{version.minor}.{version.build}"
            f"{service_pack}"
        ),
        "machine": os.environ.get("PROCESSOR_ARCHITECTURE", "unknown"),
    }


def coordinator_log_directory() -> Path:
    root = Path(os.environ.get("LOCALAPPDATA", Path.home()))
    return root / "Kotletka Coordinator 2.0" / "logs"


def _safe_value(value: object, *, depth: int = 0) -> object:
    """Convert arbitrary operation results to bounded JSON-compatible data."""

    if depth > 8:
        return "<maximum-depth>"
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else repr(value)
    if isinstance(value, str):
        return value if len(value) <= 100_000 else value[:100_000] + "<truncated>"
    if isinstance(value, bytes):
        return {"length": len(value), "hex": value.hex().upper()}
    if isinstance(value, bytearray):
        raw = bytes(value)
        return {"length": len(raw), "hex": raw.hex().upper()}
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, BaseException):
        return {"type": type(value).__name__, "message": str(value)}
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {
            field.name: _safe_value(getattr(value, field.name), depth=depth + 1)
            for field in dataclasses.fields(value)
        }
    if isinstance(value, dict):
        result: dict[str, object] = {}
        total = 0
        for key, item in value.items():
            total += 1
            if total <= LOG_SERIALIZE_MAX_ITEMS:
                result[str(key)] = _safe_value(item, depth=depth + 1)
        if total > LOG_SERIALIZE_MAX_ITEMS:
            result["<truncated-items>"] = total - LOG_SERIALIZE_MAX_ITEMS
        return result
    if isinstance(value, (list, tuple)):
        converted = [
            _safe_value(item, depth=depth + 1)
            for item in value[:LOG_SERIALIZE_MAX_ITEMS]
        ]
        if len(value) > LOG_SERIALIZE_MAX_ITEMS:
            converted.append(
                {
                    "<truncated-items>": len(value) - LOG_SERIALIZE_MAX_ITEMS,
                }
            )
        return converted
    if isinstance(value, (set, frozenset)):
        return [
            _safe_value(item, depth=depth + 1)
            for item in sorted(value, key=repr)[:5000]
        ]
    try:
        rendered = repr(value)
    except Exception:
        rendered = f"<{type(value).__name__}: repr failed>"
    return rendered if len(rendered) <= 10_000 else rendered[:10_000] + "<truncated>"


class CoordinatorAuditLog:
    """Thread-safe JSONL session logger whose producers never touch the disk."""

    def __init__(
        self,
        *,
        app_version: str,
        firmware_abi: int,
        directory: Path | None = None,
        rotate_bytes: int = LOG_ROTATE_BYTES,
        flush_seconds: float = LOG_FLUSH_SECONDS,
    ) -> None:
        self.directory = directory or coordinator_log_directory()
        self.app_version = str(app_version)
        self.firmware_abi = int(firmware_abi)
        self.rotate_bytes = max(4096, int(rotate_bytes))
        self.flush_seconds = max(0.01, float(flush_seconds))
        self.session_id = _new_identifier()
        self.started_monotonic = time.monotonic()
        self.started_utc = dt.datetime.now(dt.timezone.utc)
        # A stalled or failed disk must never consume unbounded RAM or block a
        # HID/bridge producer. 20k records is far above normal aggregated
        # coordinator traffic but puts a firm, substantially smaller ceiling
        # on RAM if a disk stalls for a long time.
        self._queue: queue.Queue[object] = queue.Queue(
            maxsize=LOG_QUEUE_MAX_RECORDS,
        )
        self._enqueue_lock = threading.Lock()
        self._sequence_lock = threading.Lock()
        self._sequence = 0
        self._dropped_lock = threading.Lock()
        self._dropped_events = 0
        self._closed = False
        self._close_lock = threading.Lock()
        self._writer_error = ""
        self._writer_failed = threading.Event()
        self._stop_requested = threading.Event()
        self._part = 0
        self._paths: list[Path] = []
        self._operation_local = threading.local()
        self._context_local = threading.local()
        self._hid_summary_lock = threading.Lock()
        self._hid_summary_started = time.monotonic()
        self._hid_summaries: dict[tuple[str, str, str], dict[str, object]] = {}
        self._writer = threading.Thread(
            target=self._writer_main,
            name="coordinator2-log-writer",
            daemon=True,
        )
        self._writer.start()
        self.event(
            "session.start",
            process={
                "pid": os.getpid(),
                "executable": sys.executable,
                "argv": tuple(sys.argv),
                "frozen": bool(getattr(sys, "frozen", False)),
                **_runtime_metadata(),
            },
            app_version=self.app_version,
            firmware_abi=f"0x{self.firmware_abi:08X}",
            log_directory=str(self.directory),
        )

    @property
    def path(self) -> Path:
        if self._paths:
            return self._paths[-1]
        stamp = self.started_utc.strftime("%Y%m%d_%H%M%S_%f")
        return (
            self.directory / f"coordinator_{stamp}_{self.session_id[:8]}_part01.jsonl"
        )

    @property
    def paths(self) -> tuple[Path, ...]:
        return tuple(self._paths) if self._paths else (self.path,)

    @property
    def writer_error(self) -> str:
        return self._writer_error

    @property
    def dropped_events(self) -> int:
        with self._dropped_lock:
            return self._dropped_events

    def _record_drop(self) -> None:
        with self._dropped_lock:
            self._dropped_events += 1

    def _next_sequence(self) -> int:
        with self._sequence_lock:
            self._sequence += 1
            return self._sequence

    def event(self, event: str, *, level: str = "INFO", **details: object) -> None:
        """Enqueue one event; logging failure must never affect the caller."""

        if self._closed or self._writer_failed.is_set():
            return
        try:
            now = dt.datetime.now(dt.timezone.utc)
            operation_stack = tuple(getattr(self._operation_local, "stack", ()))
            context_stack = tuple(getattr(self._context_local, "stack", ()))
            context_values: dict[str, object] = {}
            for layer in context_stack:
                context_values.update(layer)
            record: dict[str, object] = {
                "schema": LOG_SCHEMA_VERSION,
                "timestamp_utc": now.isoformat(timespec="milliseconds").replace(
                    "+00:00", "Z"
                ),
                "elapsed_ms": round(
                    (time.monotonic() - self.started_monotonic) * 1000.0, 3
                ),
                "session_id": self.session_id,
                "level": str(level).upper(),
                "event": str(event),
                "thread": {
                    "name": threading.current_thread().name,
                    "ident": threading.get_ident(),
                },
                "current_operation_id": (
                    operation_stack[-1] if operation_stack else ""
                ),
                "context": context_values,
                # Keep producers cheap.  Recursive conversion and JSON
                # serialization happen exclusively in _writer_main().
                **{str(key): value for key, value in details.items()},
            }
            # Assign the sequence and enqueue under one very short producer
            # lock.  Without this, thread A could reserve sequence N, pause,
            # and let thread B enqueue N+1 first, making the on-disk order lie
            # about causality.
            with self._enqueue_lock:
                record["sequence"] = self._next_sequence()
                try:
                    self._queue.put_nowait(record)
                except queue.Full:
                    # Never trade radio/GUI responsiveness for diagnostics.
                    # The final logger.stats record and UI health warning
                    # expose the loss instead of hiding it.
                    self._record_drop()
        except Exception:
            # Even serialization preparation is deliberately fail-open.
            return

    def sink(self, event: str, details: dict[str, object]) -> None:
        """Adapter used by the low-level Windows HID implementation."""

        # Passive zero-payload reads are repeated by the monitor and DOG setup
        # loops. Writing a begin record plus the same 64-byte envelope for each
        # success produced hundreds of megabytes. Keep every write, error and
        # slow call verbatim; aggregate normal reads while retaining the first
        # and last raw response in each bounded five-second window.
        payload_hex = str(details.get("payload_hex", ""))
        command_name = str(details.get("command_name", "UNKNOWN"))
        passive_read = int(details.get("payload_length", 0) or 0) == 0
        rotation_probe = command_name == "ACK_CAUSALITY/DIVERSITY" and (
            payload_hex == "04"
            or (len(payload_hex) == 4 and payload_hex.startswith("03"))
        )
        if not passive_read and not rotation_probe:
            self.event(event, **details)
            return
        if event == "hid.feature.begin":
            return
        if event != "hid.feature.end":
            self.event(event, **details)
            return
        try:
            duration_ms = float(details.get("duration_ms", 0.0))
        except (TypeError, ValueError):
            duration_ms = 0.0
        if duration_ms >= HID_SLOW_TRANSACTION_MS:
            self.event(event, **details, aggregation="slow_path")
            return

        key = (
            str(details.get("serial", "")),
            str(details.get("command", "")),
            payload_hex,
        )
        now = time.monotonic()
        with self._hid_summary_lock:
            summary = self._hid_summaries.setdefault(
                key,
                {
                    "serial": key[0],
                    "command": key[1],
                    "command_name": command_name,
                    "payload_hex": key[2],
                    "count": 0,
                    "total_duration_ms": 0.0,
                    "maximum_duration_ms": 0.0,
                    "response_length": 0,
                    "first_response_hex": str(details.get("response_hex", "")),
                    "last_response_hex": "",
                },
            )
            summary["count"] = int(summary["count"]) + 1
            summary["total_duration_ms"] = (
                float(summary["total_duration_ms"]) + duration_ms
            )
            summary["maximum_duration_ms"] = max(
                float(summary["maximum_duration_ms"]),
                duration_ms,
            )
            summary["response_length"] = int(details.get("response_length", 0) or 0)
            summary["last_response_hex"] = str(details.get("response_hex", ""))
            due = now - self._hid_summary_started >= HID_SUMMARY_INTERVAL_SECONDS
        if due:
            self._flush_hid_summaries()

    def _flush_hid_summaries(self, *, force: bool = False) -> None:
        now = time.monotonic()
        with self._hid_summary_lock:
            elapsed = now - self._hid_summary_started
            if not force and elapsed < HID_SUMMARY_INTERVAL_SECONDS:
                return
            summaries = self._hid_summaries
            self._hid_summaries = {}
            self._hid_summary_started = now
        if not summaries:
            return
        groups: list[dict[str, object]] = []
        for summary in summaries.values():
            count = max(1, int(summary["count"]))
            first_response = str(summary.pop("first_response_hex", ""))
            last_response = str(summary.pop("last_response_hex", ""))
            total_duration = float(summary.pop("total_duration_ms"))
            group = {
                **summary,
                "mean_duration_ms": round(
                    total_duration / count,
                    3,
                ),
                "maximum_duration_ms": round(
                    float(summary["maximum_duration_ms"]),
                    3,
                ),
            }
            if first_response == last_response:
                group["response_hex"] = first_response
            else:
                group["first_response_hex"] = first_response
                group["last_response_hex"] = last_response
            groups.append(group)
        self.event(
            "hid.feature.summary",
            interval_ms=round(elapsed * 1000.0, 3),
            groups=groups,
        )

    def exception(
        self,
        event: str,
        error: BaseException,
        *,
        trace: str | None = None,
        **details: object,
    ) -> None:
        self.event(
            event,
            level="ERROR",
            error_type=type(error).__name__,
            error=str(error),
            traceback=trace
            or "".join(
                traceback.format_exception(type(error), error, error.__traceback__)
            ),
            **details,
        )

    @contextmanager
    def context(self, **values: object) -> Iterator[None]:
        """Attach stable correlation fields to every event on this thread."""

        stack = list(getattr(self._context_local, "stack", ()))
        stack.append({str(key): value for key, value in values.items()})
        self._context_local.stack = stack
        try:
            yield
        finally:
            current = list(getattr(self._context_local, "stack", ()))
            if current:
                current.pop()
            self._context_local.stack = current

    @contextmanager
    def operation(self, name: str, **parameters: object) -> Iterator[str]:
        """Log a correlated begin/result/error pair, including nested calls."""

        operation_id = _new_identifier()
        stack = list(getattr(self._operation_local, "stack", ()))
        parent_id = stack[-1] if stack else ""
        stack.append(operation_id)
        self._operation_local.stack = stack
        started = time.monotonic()
        self.event(
            "operation.begin",
            operation=name,
            operation_id=operation_id,
            parent_operation_id=parent_id,
            parameters=parameters,
        )
        try:
            yield operation_id
        except Exception as error:
            if bool(getattr(error, "audit_as_warning", False)):
                self.event(
                    "operation.deferred",
                    level="WARNING",
                    operation=name,
                    operation_id=operation_id,
                    parent_operation_id=parent_id,
                    duration_ms=round(
                        (time.monotonic() - started) * 1000.0,
                        3,
                    ),
                    error_type=type(error).__name__,
                    error=str(error),
                )
            else:
                self.exception(
                    "operation.error",
                    error,
                    operation=name,
                    operation_id=operation_id,
                    parent_operation_id=parent_id,
                    duration_ms=round(
                        (time.monotonic() - started) * 1000.0,
                        3,
                    ),
                )
            raise
        else:
            self.event(
                "operation.end",
                operation=name,
                operation_id=operation_id,
                parent_operation_id=parent_id,
                duration_ms=round((time.monotonic() - started) * 1000.0, 3),
            )
        finally:
            current = list(getattr(self._operation_local, "stack", ()))
            if current and current[-1] == operation_id:
                current.pop()
            else:
                current = [item for item in current if item != operation_id]
            self._operation_local.stack = current

    def close(self, *, timeout: float = 5.0) -> None:
        with self._close_lock:
            if self._closed:
                return
            self._flush_hid_summaries(force=True)
            self.event(
                "session.end",
                duration_seconds=round(time.monotonic() - self.started_monotonic, 6),
                writer_error=self._writer_error,
                dropped_events=self.dropped_events,
            )
            self._closed = True
            self._stop_requested.set()
            if not self._writer_failed.is_set():
                try:
                    self._queue.put(_STOP, timeout=min(max(timeout, 0.0), 1.0))
                except queue.Full:
                    # A healthy writer drains this queue rapidly.  If it does
                    # not, leave shutdown bounded; the daemon cannot hold the
                    # application open.
                    self._record_drop()
        if self._writer is not threading.current_thread():
            self._writer.join(timeout=max(0.0, timeout))

    def _new_path(self) -> Path:
        self._part += 1
        stamp = self.started_utc.strftime("%Y%m%d_%H%M%S_%f")
        path = self.directory / (
            f"coordinator_{stamp}_{self.session_id[:8]}_part{self._part:02d}.jsonl"
        )
        self._paths.append(path)
        return path

    def _writer_main(self) -> None:
        stream = None
        size = 0
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            self._prune_logs(self.directory)
            path = self._new_path()
            stream = path.open("a", encoding="utf-8", newline="\n")
            size = path.stat().st_size if path.exists() else 0
            stopping = False
            while not stopping:
                batch: list[dict[str, object]] = []
                try:
                    item = self._queue.get(timeout=self.flush_seconds)
                except queue.Empty:
                    item = None
                if item is _STOP:
                    stopping = True
                elif isinstance(item, dict):
                    batch.append(item)
                elif (
                    item is None
                    and self._stop_requested.is_set()
                    and self._queue.empty()
                ):
                    stopping = True
                while len(batch) < 512:
                    try:
                        item = self._queue.get_nowait()
                    except queue.Empty:
                        break
                    if item is _STOP:
                        stopping = True
                        break
                    if isinstance(item, dict):
                        batch.append(item)
                if self._stop_requested.is_set() and self._queue.empty():
                    stopping = True
                for record in batch:
                    try:
                        safe_record = _safe_value(record)
                        line = (
                            json.dumps(
                                safe_record,
                                ensure_ascii=False,
                                separators=(",", ":"),
                                allow_nan=False,
                            )
                            + "\n"
                        )
                    except Exception as error:
                        # One concurrently-mutated/custom result must not kill
                        # the complete session journal.  Preserve the original
                        # correlation fields and explicitly record the damaged
                        # entry as a serialization failure.
                        fallback = {
                            "schema": LOG_SCHEMA_VERSION,
                            "timestamp_utc": record.get("timestamp_utc", ""),
                            "elapsed_ms": record.get("elapsed_ms", 0),
                            "sequence": record.get("sequence", 0),
                            "session_id": self.session_id,
                            "level": "ERROR",
                            "event": "logger.serialization_error",
                            "thread": record.get("thread", {}),
                            "current_operation_id": record.get(
                                "current_operation_id", ""
                            ),
                            "context": record.get("context", {}),
                            "original_event": str(record.get("event", "")),
                            "error_type": type(error).__name__,
                            "error": str(error),
                        }
                        line = (
                            json.dumps(
                                fallback,
                                ensure_ascii=False,
                                separators=(",", ":"),
                                allow_nan=False,
                            )
                            + "\n"
                        )
                    encoded_size = len(line.encode("utf-8"))
                    if size and size + encoded_size > self.rotate_bytes:
                        stream.flush()
                        stream.close()
                        # Enforce the retention budget during long-running
                        # sessions as well as at process start/stop.  Without
                        # this, one verbose session can grow far beyond the
                        # advertised byte limit before it is ever closed.
                        self._prune_logs(self.directory)
                        path = self._new_path()
                        stream = path.open("a", encoding="utf-8", newline="\n")
                        size = 0
                    stream.write(line)
                    size += encoded_size
                if batch or stopping:
                    stream.flush()
            # At this point every accepted producer record is already on disk,
            # so this writer-owned terminal record cannot reorder sequences.
            dropped = self.dropped_events
            if dropped and stream is not None:
                stats = {
                    "schema": LOG_SCHEMA_VERSION,
                    "timestamp_utc": dt.datetime.now(dt.timezone.utc)
                    .isoformat(timespec="milliseconds")
                    .replace("+00:00", "Z"),
                    "elapsed_ms": round(
                        (time.monotonic() - self.started_monotonic) * 1000.0, 3
                    ),
                    "sequence": self._next_sequence(),
                    "session_id": self.session_id,
                    "level": "ERROR",
                    "event": "logger.stats",
                    "thread": {
                        "name": threading.current_thread().name,
                        "ident": threading.get_ident(),
                    },
                    "current_operation_id": "",
                    "context": {},
                    "dropped_events": dropped,
                }
                stream.write(json.dumps(stats, separators=(",", ":")) + "\n")
                stream.flush()
            self._prune_logs(self.directory)
        except Exception as error:
            self._writer_error = f"{type(error).__name__}: {error}"
            self._writer_failed.set()
            self._write_emergency(error)
            while True:
                try:
                    self._queue.get_nowait()
                except queue.Empty:
                    break
        finally:
            if stream is not None:
                try:
                    stream.flush()
                    stream.close()
                except OSError:
                    pass

    def _write_emergency(self, error: BaseException) -> None:
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            path = self.directory / (f"coordinator_emergency_{self.session_id[:8]}.log")
            path.write_text(
                "".join(
                    traceback.format_exception(type(error), error, error.__traceback__)
                ),
                encoding="utf-8",
            )
        except OSError:
            pass

    @staticmethod
    def _prune_logs(directory: Path) -> None:
        """Keep recent diagnostic sessions while also enforcing a byte cap."""

        try:
            files = sorted(
                (
                    path
                    for path in directory.iterdir()
                    if path.is_file()
                    and path.name.startswith(
                        (
                            "coordinator_",
                            "bridge_",
                            "native_ui_",
                            "ui_error_",
                        )
                    )
                ),
                key=lambda path: path.stat().st_mtime,
                reverse=True,
            )
        except OSError:
            return
        cutoff = time.time() - LOG_RETENTION_DAYS * 24 * 60 * 60
        retained_bytes = 0
        for index, path in enumerate(files):
            try:
                stat = path.stat()
                should_remove = bool(
                    index >= LOG_RETENTION_MAX_FILES
                    or stat.st_mtime < cutoff
                    or retained_bytes + stat.st_size > LOG_RETENTION_MAX_BYTES
                )
                if should_remove:
                    path.unlink()
                else:
                    retained_bytes += stat.st_size
            except OSError:
                pass
