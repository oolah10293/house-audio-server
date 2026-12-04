#!/usr/bin/env python3
"""house-audio-server.

Current scope:
- read MPD health/state/queue/library
- basic MPD transport and queue control over HTTP
- live Snapserver renderer presence and leased controller/output state
- passive sessions: final-track drain, fresh-idle startup, and a new default shuffle
- persisted runtime choice of the passive default folder

The service intentionally uses only the Python standard library.
"""

from __future__ import annotations

import copy
import json
import math
import os
import random
import re
import secrets
import signal
import socket
import tempfile
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path, PurePosixPath
from typing import Callable, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlsplit

from input_sources import InputGateway, InputGatewayError
from auto_cd import AutoCdSource
from radio_history import RadioHistory
from radio_listening import RadioListening
from subwoofers import Subwoofers, SubwooferError
from radio_metadata import normalize_radio_metadata
from radio_stations import (RadioError, StationStore, probe_station,
                            validate_stream_url, validate_station_name)

SERVICE_NAME = "house-audio-server"
SERVICE_VERSION = "0.14.8"

HTTP_BIND = os.environ.get("HOUSE_AUDIO_BIND", "0.0.0.0")
HTTP_PORT = int(os.environ.get("HOUSE_AUDIO_PORT", "8787"))

MPD_HOST = os.environ.get("MPD_HOST", "127.0.0.1")
MPD_PORT = int(os.environ.get("MPD_PORT", "6600"))
MPD_TIMEOUT = float(os.environ.get("MPD_TIMEOUT", "2.0"))
PLAYLIST_DECODER_READY_SECONDS = 5.0

SNAPSERVER_HOST = os.environ.get("SNAPSERVER_HOST", "127.0.0.1")
SNAPSERVER_CONTROL_PORT = int(os.environ.get("SNAPSERVER_CONTROL_PORT", "1705"))
SNAPSERVER_CONNECT_TIMEOUT = float(
    os.environ.get("SNAPSERVER_CONNECT_TIMEOUT", "2.0")
)
SNAPSERVER_RETRY_SECONDS = float(
    os.environ.get("SNAPSERVER_RETRY_SECONDS", "2.0")
)
SNAPSERVER_POLL_SECONDS = float(
    os.environ.get("SNAPSERVER_POLL_SECONDS", "1.0")
)
SNAPSERVER_STALE_AFTER_SECONDS = float(
    os.environ.get("SNAPSERVER_STALE_AFTER_SECONDS", "5.0")
)

PASSIVE_SESSION_POLICY_ENABLED = os.environ.get(
    "PASSIVE_SESSION_POLICY_ENABLED", "true"
).strip().lower() in {"1", "true", "yes", "on"}
PASSIVE_SESSION_POLICY_POLL_SECONDS = float(
    os.environ.get("PASSIVE_SESSION_POLICY_POLL_SECONDS", "0.5")
)
PASSIVE_DEFAULT_FOLDER = os.environ.get("PASSIVE_DEFAULT_FOLDER", "MP3s")
SETTINGS_FILE = os.environ.get(
    "HOUSE_AUDIO_SETTINGS_FILE", "/var/lib/house-audio-server/settings.json"
)
PASSIVE_DEFAULT_FOLDERS = ("MP3s", "Rap")
CONTROLLER_BINDINGS_FILE = os.environ.get(
    "HOUSE_AUDIO_CONTROLLERS_FILE", "/var/lib/house-audio-server/controllers.json"
)
CONTROLLER_HEARTBEAT_SECONDS = float(os.environ.get("CONTROLLER_HEARTBEAT_SECONDS", "5"))
CONTROLLER_LEASE_SECONDS = float(os.environ.get("CONTROLLER_LEASE_SECONDS", "15"))
RADIO_STATIONS_FILE = os.environ.get(
    "HOUSE_AUDIO_RADIO_STATIONS_FILE", "/var/lib/house-audio-server/radio-stations.json"
)

RADIO_HISTORY_FILE = os.environ.get(
    "HOUSE_AUDIO_RADIO_HISTORY_FILE", "/var/lib/house-audio-server/radio-history.json"
)

RADIO_LISTENING_FILE = os.environ.get(
    "HOUSE_AUDIO_RADIO_LISTENING_FILE", "/var/lib/house-audio-server/radio-listening.json"
)
SUBWOOFERS_FILE = os.environ.get(
    "HOUSE_AUDIO_SUBWOOFERS_FILE", "/var/lib/house-audio-server/subwoofers.json"
)

MAX_JSON_BODY = 2 * 1024 * 1024
MPD_WRITE_LOCK = threading.RLock()


class MpdError(RuntimeError):
    pass


class ApiError(RuntimeError):
    def __init__(self, status: int, code: str, detail: str):
        super().__init__(detail)
        self.status = status
        self.code = code
        self.detail = detail


class PassiveDefaultSettings:
    """One server-owned setting; no queue, transport, or shuffle persistence."""

    def __init__(self, path: str, fallback: str = PASSIVE_DEFAULT_FOLDER) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        try:
            with self.path.open(encoding="utf-8") as source:
                saved = json.load(source)
            folder = saved.get("passiveDefaultFolder") if isinstance(saved, dict) else None
        except FileNotFoundError:
            folder = fallback
        # A damaged/unreadable saved setting is a startup error. Do not silently
        # revert to a different folder or overwrite the user's saved choice.
        self._validate(folder)
        self._folder = folder

    @staticmethod
    def _validate(folder: object) -> None:
        if folder not in PASSIVE_DEFAULT_FOLDERS:
            raise ApiError(
                400, "invalid_passive_default_folder",
                "passiveDefaultFolder must be exactly MP3s or Rap",
            )

    def snapshot(self) -> Dict[str, object]:
        with self._lock:
            return {
                "passiveDefaultFolder": self._folder,
                "allowedPassiveDefaultFolders": list(PASSIVE_DEFAULT_FOLDERS),
            }

    def set_default_folder(self, folder: object) -> Dict[str, object]:
        self._validate(folder)
        with self._lock:
            temporary = None
            try:
                # The systemd StateDirectory already supplies the writable
                # parent. Keep the temporary file on the same filesystem.
                with tempfile.NamedTemporaryFile(
                    mode="w", encoding="utf-8", dir=self.path.parent,
                    prefix=f".{self.path.name}.", delete=False,
                ) as target:
                    temporary = Path(target.name)
                    json.dump({"passiveDefaultFolder": folder}, target)
                    target.write("\n")
                    target.flush()
                    os.fsync(target.fileno())
                os.replace(temporary, self.path)
                self._folder = folder
                # Keep memory consistent with the replaced file even if the
                # directory durability check fails and the API returns 503.
                directory = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
            except OSError as exc:
                raise ApiError(
                    503, "settings_write_failed",
                    "Could not confirm settings persistence; read /settings "
                    "before retrying: " + str(exc),
                ) from exc
            finally:
                if temporary is not None:
                    try:
                        temporary.unlink(missing_ok=True)
                    except OSError:
                        # Preserve the original settings error if cleanup also
                        # fails; never report it as an MPD availability failure.
                        pass
            return self.snapshot()


class ControllerRegistry:
    """Leased control presence plus durable ownership of Snapcast renderer ids.

    Leases and mute reports are transient. Renderer ownership survives expiry,
    detach, and service restart so a phone cannot become a passive auto-starter.
    """

    def __init__(self, path: Optional[str] = None, clock=time.monotonic,
                 heartbeat_seconds=CONTROLLER_HEARTBEAT_SECONDS,
                 lease_seconds=CONTROLLER_LEASE_SECONDS, subwoofers=None):
        if not 0 < heartbeat_seconds < lease_seconds < float("inf"):
            raise ValueError("Require 0 < controller heartbeat < lease expiry")
        self.path = Path(path) if path is not None else None
        self.clock = clock
        self.subwoofers = subwoofers
        self.heartbeat_seconds = heartbeat_seconds
        self.lease_seconds = lease_seconds
        self._lock = threading.RLock()
        self._leases: Dict[str, dict] = {}
        self._bindings: Dict[str, str] = {}
        if self.path is not None:
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                data = {}
            if not isinstance(data, dict):
                raise ValueError("Controller bindings must be an object")
            for renderer_id, controller_id in data.items():
                self._id(renderer_id, "rendererId")
                self._id(controller_id, "controllerId")
            self._bindings = data

    @staticmethod
    def _id(value, field):
        if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", value):
            raise ApiError(400, "invalid_controller_request", f"Invalid {field}")
        return value

    def _save_binding(self, renderer_id, controller_id):
        if self._bindings.get(renderer_id) == controller_id:
            return
        updated = {**self._bindings, renderer_id: controller_id}
        temporary = None
        try:
            if self.path is not None:
                with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8",
                        dir=self.path.parent, prefix=f".{self.path.name}.", delete=False) as target:
                    temporary = Path(target.name)
                    json.dump(updated, target)
                    target.write("\n")
                    target.flush()
                    os.fsync(target.fileno())
                os.replace(temporary, self.path)
                self._bindings = updated
                directory = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
            else:
                self._bindings = updated
        except OSError as exc:
            raise ApiError(503, "controller_storage_failed", str(exc)) from exc
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass

    def _view(self, controller_id, lease, now):
        return {
            "controllerId": controller_id, "rendererId": lease["rendererId"],
            "outputMuted": lease["outputMuted"],
            "outputReady": lease["outputReady"],
            "present": not lease["detached"] and now < lease["expires"],
            "leaseRemainingSeconds": round(max(0, lease["expires"] - now), 3),
            "sequence": lease["sequence"],
        }

    def attach(self, payload):
        if not set(payload) <= {"controllerId", "rendererId", "outputMuted", "outputReady"}:
            raise ApiError(400, "invalid_controller_request", "Unknown attach field")
        controller_id = self._id(payload.get("controllerId"), "controllerId")
        renderer_id = payload.get("rendererId")
        if renderer_id is not None:
            self._id(renderer_id, "rendererId")
        output_muted = payload.get("outputMuted", True)
        output_ready = payload.get("outputReady", False)
        if not isinstance(output_muted, bool) or not isinstance(output_ready, bool):
            raise ApiError(400, "invalid_controller_request", "outputMuted and outputReady must be boolean")
        if renderer_id is None and (not output_muted or output_ready):
            raise ApiError(400, "renderer_required", "A controller without a renderer must be muted and not ready")
        with self._lock:
            if renderer_id is not None:
                owner = self._bindings.get(renderer_id)
                if owner is not None and owner != controller_id:
                    raise ApiError(409, "renderer_already_owned", "Renderer belongs to another controller")
                self._save_binding(renderer_id, controller_id)
            now = self.clock()
            lease = {"leaseId": secrets.token_urlsafe(24), "rendererId": renderer_id,
                     "outputMuted": output_muted, "expires": now + self.lease_seconds,
                     "outputReady": output_ready,
                     "sequence": 0, "detached": False}
            self._leases[controller_id] = lease
            return self._response(controller_id, lease, now)

    def _response(self, controller_id, lease, now):
        return {"controller": self._view(controller_id, lease, now),
                "leaseId": lease["leaseId"], "heartbeatSeconds": self.heartbeat_seconds,
                "leaseSeconds": self.lease_seconds}

    def _lookup(self, payload, allow_detached=False):
        controller_id = self._id(payload.get("controllerId"), "controllerId")
        lease = self._leases.get(controller_id)
        if lease is None or payload.get("leaseId") != lease["leaseId"]:
            raise ApiError(409, "stale_controller_lease", "Attach again and use the new lease")
        if not allow_detached and (lease["detached"] or self.clock() >= lease["expires"]):
            raise ApiError(409, "expired_controller_lease", "Attach again; expired leases cannot be renewed")
        return controller_id, lease

    def heartbeat(self, payload):
        if set(payload) != {"controllerId", "leaseId", "sequence", "outputMuted", "outputReady"}:
            raise ApiError(400, "invalid_controller_request", "Heartbeat needs controllerId, leaseId, sequence, outputMuted, outputReady")
        sequence = payload["sequence"]
        if (type(sequence) is not int or sequence <= 0 or not isinstance(payload["outputMuted"], bool)
                or not isinstance(payload["outputReady"], bool)):
            raise ApiError(400, "invalid_controller_request", "Positive integer sequence and boolean output fields required")
        with self._lock:
            controller_id, lease = self._lookup(payload)
            if sequence <= lease["sequence"]:
                raise ApiError(409, "stale_controller_sequence", "Use a newer sequence; do not replay old output state")
            if lease["rendererId"] is None and (not payload["outputMuted"] or payload["outputReady"]):
                raise ApiError(400, "renderer_required", "A controller without a renderer must be muted and not ready")
            now = self.clock()
            lease.update(sequence=sequence, outputMuted=payload["outputMuted"],
                         outputReady=payload["outputReady"], expires=now + self.lease_seconds)
            return self._response(controller_id, lease, now)

    def detach(self, payload):
        if set(payload) != {"controllerId", "leaseId"}:
            raise ApiError(400, "invalid_controller_request", "Detach needs controllerId and leaseId")
        with self._lock:
            controller_id, lease = self._lookup(payload, allow_detached=True)
            lease.update(detached=True, expires=0, outputMuted=True, outputReady=False)
            return {"controllerId": controller_id, "detached": True}

    def snapshot(self, snap):
        dependent = self.subwoofers.renderer_ids() if self.subwoofers is not None else set()
        with self._lock:
            now = self.clock()
            controllers = [self._view(key, lease, now) for key, lease in sorted(self._leases.items())]
            live = {item["controllerId"] for item in controllers
                    if item["present"] and item["rendererId"] not in dependent}
            # A muted controller remains authorized to control the house, but
            # only an unmuted controller holds its session. Readiness is separate:
            # an unmuted phone can retain Pause while its receiver recovers.
            unmuted = {item["controllerId"] for item in controllers
                       if item["controllerId"] in live and not item["outputMuted"]}
            passive, passive_audible, controlled_audible = set(), set(), set()
            renderers = []
            for client in snap.get("clients", []):
                renderer_id = str(client.get("id", ""))
                owner = self._bindings.get(renderer_id)
                present = bool(client.get("present", False))
                audible = present and bool(client.get("audible", False))
                if renderer_id in dependent:
                    renderers.append({"rendererId": renderer_id, "controllerId": owner,
                                      "passive": False, "present": present, "audible": False,
                                      "dependent": True, "eligibleForSubwoofer": False})
                    continue
                if owner is None:
                    if present:
                        passive.add(renderer_id)
                    if audible:
                        passive_audible.add(renderer_id)
                else:
                    lease = self._leases.get(owner)
                    # Local mute/detach overrides a temporarily stale Snapcast
                    # report. A still-audible renderer can outlive its control
                    # lease, but it never becomes a passive radio.
                    if lease is not None:
                        audible = audible and not lease["outputMuted"] and lease["outputReady"] and not lease["detached"]
                        audible = audible and lease["rendererId"] == renderer_id
                    if audible:
                        controlled_audible.add(owner)
                renderers.append({"rendererId": renderer_id, "controllerId": owner,
                                  "passive": owner is None, "present": present, "audible": audible,
                                  "dependent": False,
                                  "eligibleForSubwoofer": present if owner is None else audible})
            return {
                "heartbeatSeconds": self.heartbeat_seconds, "leaseSeconds": self.lease_seconds,
                "controllers": controllers, "renderers": renderers,
                "controllerCount": len(live), "passiveCount": len(passive),
                "unmutedControllerCount": len(unmuted),
                "presentCount": len(passive) + len(unmuted | controlled_audible),
                "audibleCount": len(passive_audible) + len(controlled_audible),
                "passiveIds": sorted(passive),
                "snapserverReachable": bool(snap.get("reachable", False)),
            }


@dataclass
class MpdResponse:
    lines: List[str]


def mpd_quote(value: str) -> str:
    """Quote one MPD protocol argument."""
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def validate_relative_path(value: str) -> str:
    if not isinstance(value, str):
        raise ApiError(400, "invalid_path", "Path must be a string")

    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ApiError(400, "invalid_path", "Control characters are not allowed in paths")
    value = value.strip()
    if value in ("", "."):
        return ""

    if "://" in value:
        raise ApiError(400, "invalid_path", "Use /radio/play for station URLs")
    if "\\" in value:
        raise ApiError(400, "invalid_path", "Use forward slashes in library paths")

    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts:
        raise ApiError(400, "invalid_path", "Path must stay inside the MPD library")

    normalized = str(path)
    return "" if normalized == "." else normalized


class StartupTimeline:
    """Monotonic timings for fresh passive playback, ending at observed Snapcast stream activity.

    Snapserver's playing status is sampled, not a timestamp of first transmitted
    packet or audible output. It may already be playing for another source.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._start = None
        self._previous = None
        self._awaiting_stream = False

    def _mark_locked(self, event, **details):
        if self._start is None:
            return
        now = time.monotonic()
        elapsed_ms = (now - self._start) * 1000
        delta_ms = (now - self._previous) * 1000
        self._previous = now
        suffix = " ".join(f"{key}={value}" for key, value in details.items())
        print(f"startup_trace event={event} elapsed_ms={elapsed_ms:.1f} "
              f"delta_ms={delta_ms:.1f} {suffix}".rstrip(), flush=True)

    def begin(self, folder):
        with self._lock:
            self._start = time.monotonic()
            self._previous = self._start
            self._awaiting_stream = False
            self._mark_locked("fresh_passive_session_detected", folder=folder)

    def mark(self, event, **details):
        with self._lock:
            self._mark_locked(event, **details)

    def await_stream(self):
        with self._lock:
            if self._start is not None:
                self._awaiting_stream = True
                self._mark_locked("waiting_for_snapserver_stream")

    def observe_streams(self, streams):
        with self._lock:
            if self._start is None or not self._awaiting_stream:
                return
            for stream in streams:
                if stream.get("id") == "default" and stream.get("status") == "playing":
                    self._mark_locked("snapserver_stream_playing_observed", stream="default")
                    self._start = None
                    self._awaiting_stream = False
                    return
            if time.monotonic() - self._start > 20:
                self._mark_locked("snapserver_stream_not_observed_within_20s")
                self._start = None
                self._awaiting_stream = False

    def failed(self, error):
        with self._lock:
            if self._start is not None:
                self._mark_locked("startup_failed", error=str(error))
                self._start = None
                self._awaiting_stream = False


STARTUP_TIMELINE = StartupTimeline()


class MpdClient:
    """Small MPD protocol client using only the Python standard library."""

    def __init__(
        self,
        host: str = MPD_HOST,
        port: int = MPD_PORT,
        timeout: float = MPD_TIMEOUT,
    ) -> None:
        self.host = host
        self.port = port
        self.timeout = timeout
        # One optional connection reused by a single caller (policy tick or HTTP
        # request). Never shared across threads; MPD_WRITE_LOCK still serializes
        # writers. Cleared on any socket error so the next command reconnects.
        self._session = None

    def _readline(self, stream) -> str:
        raw = stream.readline()
        if not raw:
            raise MpdError("MPD closed the connection")
        return raw.decode("utf-8", errors="replace").rstrip("\r\n")

    def _command_on_stream(self, stream, command: str) -> MpdResponse:
        stream.write((command + "\n").encode("utf-8"))
        stream.flush()

        lines: List[str] = []
        while True:
            line = self._readline(stream)
            if line == "OK":
                return MpdResponse(lines)
            if line.startswith("ACK "):
                raise MpdError(line)
            lines.append(line)

    def open(self) -> None:
        """Open one MPD connection for the commands that follow. close() releases it."""
        if self._session is not None:
            return
        sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        try:
            sock.settimeout(self.timeout)
            stream = sock.makefile("rwb", buffering=0)
            greeting = self._readline(stream)
            if not greeting.startswith("OK MPD "):
                raise MpdError(f"Unexpected MPD greeting: {greeting!r}")
            self._session = (sock, stream, greeting.removeprefix("OK MPD ").strip())
        except Exception:
            try:
                sock.close()
            except OSError:
                pass
            raise

    def close(self) -> None:
        session = self._session
        self._session = None
        if session is None:
            return
        sock, stream, _version = session
        try:
            stream.close()
        except OSError:
            pass
        try:
            sock.close()
        except OSError:
            pass

    def _run_connected(self, sock, stream, version: str, commands: Tuple[str, ...]):
        sock.settimeout(self.timeout)
        responses = [self._command_on_stream(stream, command) for command in commands]
        return version, responses

    def run(self, *commands: str) -> Tuple[str, List[MpdResponse]]:
        if self._session is not None:
            sock, stream, version = self._session
            try:
                return self._run_connected(sock, stream, version, commands)
            except Exception:
                # An ACK or a dropped socket must not desynchronize the next command.
                self.close()
                raise
        with socket.create_connection(
            (self.host, self.port), timeout=self.timeout
        ) as sock:
            sock.settimeout(self.timeout)
            stream = sock.makefile("rwb", buffering=0)
            greeting = self._readline(stream)
            if not greeting.startswith("OK MPD "):
                raise MpdError(f"Unexpected MPD greeting: {greeting!r}")
            return self._run_connected(
                sock, stream, greeting.removeprefix("OK MPD ").strip(), commands
            )

    def _send_batches(self, sock, stream, commands, max_batch_bytes, on_batch) -> None:
        overhead = len(b"command_list_begin\ncommand_list_end\n")
        if max_batch_bytes <= overhead:
            raise ValueError("MPD command-list byte limit is too small")
        batch = []
        size = overhead
        completed = 0

        def send_batch():
            nonlocal batch, size, completed
            if not batch:
                return
            payload = ("command_list_begin\n" + "\n".join(batch)
                       + "\ncommand_list_end\n").encode("utf-8")
            sock.sendall(payload)
            while True:
                line = self._readline(stream)
                if line == "OK":
                    break
                if line.startswith("ACK "):
                    raise MpdError(line)
                raise MpdError(f"Unexpected MPD command-list response: {line!r}")
            completed += len(batch)
            if on_batch is not None:
                on_batch(completed, len(commands))
            batch = []
            size = overhead

        for command in commands:
            if "\n" in command or "\r" in command:
                raise ValueError("MPD command contains a newline")
            length = len((command + "\n").encode("utf-8"))
            if length + overhead > max_batch_bytes:
                raise ValueError("MPD command exceeds command-list byte limit")
            if batch and size + length > max_batch_bytes:
                send_batch()
            batch.append(command)
            size += length
        send_batch()

    def run_batched(self, *commands: str, max_batch_bytes: int = 65536,
                    on_batch=None) -> None:
        """Execute ordered MPD writes with bounded command lists and one connection.

        The 64 KiB limit stays comfortably below MPD's configured command-list
        size on typical installations. The next list is not sent before the
        previous one has been acknowledged. No per-song replies are requested.
        An already-open session is reused so a queue load does not open a
        second socket beside the caller's status connection.
        """
        if not commands:
            return
        if self._session is not None:
            sock, stream, _version = self._session
            sock.settimeout(max(self.timeout, 30.0))
            try:
                self._send_batches(sock, stream, commands, max_batch_bytes, on_batch)
            except Exception:
                self.close()
                raise
            finally:
                if self._session is not None:
                    try:
                        sock.settimeout(self.timeout)
                    except OSError:
                        self.close()
            return
        with socket.create_connection((self.host, self.port), timeout=self.timeout) as sock:
            # A large queue may take longer than one ordinary MPD status request.
            sock.settimeout(max(self.timeout, 30.0))
            stream = sock.makefile("rb", buffering=0)
            greeting = self._readline(stream)
            if not greeting.startswith("OK MPD "):
                raise MpdError(f"Unexpected MPD greeting: {greeting!r}")
            self._send_batches(sock, stream, commands, max_batch_bytes, on_batch)

    def command(self, command: str) -> None:
        self.run(command)

    def ping(self) -> str:
        protocol_version, _ = self.run("ping")
        return protocol_version

    def state(self) -> Dict[str, object]:
        protocol_version, responses = self.run("status", "currentsong")
        status = parse_mpd_fields(responses[0].lines)
        song = parse_mpd_fields(responses[1].lines)

        return {
            "protocolVersion": protocol_version,
            "transport": status.get("state", "unknown"),
            "elapsedSeconds": to_float(status.get("elapsed")),
            "durationSeconds": to_float(status.get("duration")),
            "volume": to_int(status.get("volume")),
            "repeat": status.get("repeat") == "1",
            "random": status.get("random") == "1",
            "single": status.get("single") == "1",
            "singleMode": status.get("single", "0"),
            "consume": status.get("consume") == "1",
            "queueLength": to_int(status.get("playlistlength")) or 0,
            "queueVersion": to_int(status.get("playlist")),
            "songPosition": to_int(status.get("song")),
            "songId": to_int(status.get("songid")),
            "song": normalize_song(song),
            "error": status.get("error"),
            "bitrate": to_int(status.get("bitrate")),
            "audio": status.get("audio"),
        }

    def queue(self) -> List[Dict[str, object]]:
        _, responses = self.run("playlistinfo")
        records = parse_mpd_records(responses[0].lines, {"file"})
        return [normalize_song(record) for record in records if record.get("file")]

    def reorder_queue(self, song_ids, queue_version):
        """Reorder existing MPD IDs without clearing, playing, pausing, or seeking.

        The API write lock serializes normal house writers. The revision/ID
        checks reject a controller sorting a queue another controller replaced.
        Out-of-band native MPD writes are outside this API's concurrency boundary.
        """
        if (not isinstance(song_ids, list) or any(type(value) is not int or value < 0 for value in song_ids)
                or len(set(song_ids)) != len(song_ids) or type(queue_version) is not int or queue_version < 0):
            raise ApiError(400, "invalid_request", "Provide unique nonnegative songIds and queueVersion")
        with MPD_WRITE_LOCK:
            if self.state().get("queueVersion") != queue_version:
                raise ApiError(409, "stale_queue", "Queue changed; refresh before sorting")
            current = [song["id"] for song in self.queue()]
            if self.state().get("queueVersion") != queue_version:
                raise ApiError(409, "stale_queue", "Queue changed; refresh before sorting")
            if len(current) != len(song_ids) or set(current) != set(song_ids):
                raise ApiError(409, "stale_queue", "songIds must contain every current queue entry exactly once")
            commands = []
            for destination, song_id in enumerate(song_ids):
                source = current.index(song_id)
                if source != destination:
                    commands.append(f"moveid {song_id} {destination}")
                    current.insert(destination, current.pop(source))
            if commands:
                self.run(*commands)
            return self.state()

    def browse(self, path: str) -> List[Dict[str, object]]:
        command = "lsinfo" if not path else f"lsinfo {mpd_quote(path)}"
        _, responses = self.run(command)
        records = parse_mpd_records(
            responses[0].lines, {"file", "directory", "playlist"}
        )
        return [normalize_library_entry(record) for record in records]

    def browse_directory(self, path: str):
        """Status and one directory listing on a single MPD connection."""
        command = "lsinfo" if not path else f"lsinfo {mpd_quote(path)}"
        _, responses = self.run("status", command)
        job = to_int(parse_mpd_fields(responses[0].lines).get("updating_db"))
        records = parse_mpd_records(
            responses[1].lines, {"file", "directory", "playlist"}
        )
        library = {"updating": job is not None, "jobId": job}
        return library, [normalize_library_entry(record) for record in records]

    def library_status(self):
        _, responses = self.run("status")
        job = to_int(parse_mpd_fields(responses[0].lines).get("updating_db"))
        return {"updating": job is not None, "jobId": job}

    def update_library(self):
        # Incremental index update only: never touch the queue or transport.
        _, responses = self.run("update")
        job = to_int(parse_mpd_fields(responses[0].lines).get("updating_db"))
        return {"updating": job is not None, "jobId": job}

    def library_files(self, path: str) -> List[str]:
        """List indexed files recursively, matching MPD's folder-add scope."""
        path = validate_relative_path(path)
        _, responses = self.run(f"listall {mpd_quote(path)}")
        records = parse_mpd_records(responses[0].lines, {"file", "directory"})
        return [record["file"] for record in records if record.get("file")]

    def replace_queue(
        self,
        tracks: List[str],
        start_index: int = 0,
        play: bool = True,
        position_seconds: float = 0.0,
        before_write: Optional[Callable[[], None]] = None,
    ) -> Dict[str, object]:
        if not tracks:
            raise ApiError(400, "empty_queue", "tracks must contain at least one item")
        if start_index < 0 or start_index >= len(tracks):
            raise ApiError(400, "invalid_start_index", "startIndex is outside tracks")
        if not math.isfinite(position_seconds) or position_seconds < 0:
            raise ApiError(400, "invalid_position", "positionSeconds must be finite and nonnegative")

        safe_tracks = [validate_relative_path(item) for item in tracks]
        if any(not item for item in safe_tracks):
            raise ApiError(400, "invalid_track", "Track paths cannot be empty")

        with MPD_WRITE_LOCK:
            if before_write is not None:
                before_write()
            # Load the queue in bounded command lists. Start playback only after
            # those adds are acknowledged, so seek still follows play's own OK
            # rather than racing the decoder inside the add list.
            self.run_batched(
                "clear",
                *(f"add {mpd_quote(track)}" for track in safe_tracks),
            )
            if play:
                tail = [f"play {start_index}"]
                if position_seconds > 0:
                    tail.append(f"seekcur {position_seconds:.3f}")
                self.run(*tail)
            return self.state()



class SnapcastError(RuntimeError):
    pass


class SnapcastMonitor:
    """Poll Snapserver status and derive effective renderer presence.

    Snapserver can temporarily keep a hard-powered-off client marked
    connected while the underlying TCP stream socket is still ESTABLISHED.
    Snapcast clients also carry a lastSeen timestamp that is updated by their
    periodic time-sync traffic. Policy should therefore use `present`, not
    Snapserver's raw `connected` flag alone.

    A short local Server.GetStatus poll keeps lastSeen fresh for healthy
    clients and lets the service age out abruptly powered-off renderers even
    before the kernel/Snapserver finally tears down the stale TCP socket.
    """

    def __init__(
        self,
        host: str = SNAPSERVER_HOST,
        port: int = SNAPSERVER_CONTROL_PORT,
        connect_timeout: float = SNAPSERVER_CONNECT_TIMEOUT,
        retry_seconds: float = SNAPSERVER_RETRY_SECONDS,
        poll_seconds: float = SNAPSERVER_POLL_SECONDS,
        stale_after_seconds: float = SNAPSERVER_STALE_AFTER_SECONDS,
    ) -> None:
        self.host = host
        self.port = port
        self.connect_timeout = connect_timeout
        self.retry_seconds = retry_seconds
        self.poll_seconds = poll_seconds
        self.stale_after_seconds = stale_after_seconds
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._request_id = 0
        self._snapshot_received_at = None
        self.volume_fallback = None  # Registered after Subwoofers is loaded.
        self._snapshot: Dict[str, object] = {
            "reachable": False,
            "host": self.host,
            "controlPort": self.port,
            "connectedCount": 0,
            "presentCount": 0,
            "audibleCount": 0,
            "clients": [],
            "streams": [],
            "staleAfterSeconds": self.stale_after_seconds,
            "error": "not connected yet",
        }

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._thread = threading.Thread(
                target=self._run,
                name="snapcast-monitor",
                daemon=True,
            )
            self._thread.start()

    def snapshot(self) -> Dict[str, object]:
        with self._lock:
            result = copy.deepcopy(self._snapshot)
            if (result.get("reachable") and self._snapshot_received_at is not None
                    and time.monotonic() - self._snapshot_received_at > self.stale_after_seconds):
                result.update(reachable=False, error="Snapserver observation is stale")
            return result

    def _next_id(self) -> int:
        self._request_id += 1
        return self._request_id

    def _fetch_status(self) -> Dict[str, object]:
        request_id = self._next_id()
        request = {
            "id": request_id,
            "jsonrpc": "2.0",
            "method": "Server.GetStatus",
        }

        with socket.create_connection(
            (self.host, self.port), timeout=self.connect_timeout
        ) as sock:
            sock.settimeout(self.connect_timeout)
            stream = sock.makefile("rwb", buffering=0)
            stream.write(
                (json.dumps(request, separators=(",", ":")) + "\n").encode("utf-8")
            )
            stream.flush()

            while True:
                raw = stream.readline()
                if not raw:
                    raise SnapcastError("Snapserver closed the control connection")

                try:
                    message = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    continue

                if not isinstance(message, dict) or message.get("id") != request_id:
                    continue

                if "error" in message:
                    raise SnapcastError(str(message["error"]))

                result = message.get("result")
                if not isinstance(result, dict):
                    raise SnapcastError("Invalid Server.GetStatus response")

                status = result.get("server")
                if not isinstance(status, dict):
                    raise SnapcastError("Server.GetStatus omitted server data")
                return status

    def _set_client_volume(self, renderer_id: str, percent: int, muted: bool) -> None:
        """Set one Snapcast client volume while retaining its mute flag."""
        request_id = self._next_id()
        request = {
            "id": request_id, "jsonrpc": "2.0", "method": "Client.SetVolume",
            "params": {"id": renderer_id, "volume": {"percent": percent, "muted": muted}},
        }
        with socket.create_connection(
            (self.host, self.port), timeout=self.connect_timeout
        ) as sock:
            sock.settimeout(self.connect_timeout)
            stream = sock.makefile("rwb", buffering=0)
            stream.write((json.dumps(request, separators=(",", ":")) + "\n").encode("utf-8"))
            stream.flush()
            while True:
                raw = stream.readline()
                if not raw:
                    raise SnapcastError("Snapserver closed volume control connection")
                try:
                    reply = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    continue
                if not isinstance(reply, dict) or reply.get("id") != request_id:
                    continue
                if "error" in reply:
                    raise SnapcastError(str(reply["error"]))
                result = reply.get("result")
                volume = result.get("volume") if isinstance(result, dict) else None
                if not isinstance(volume, dict) or volume.get("percent") != percent:
                    raise SnapcastError("Snapserver did not confirm fallback volume")
                return

    def _set_disconnected(self, error: str) -> None:
        with self._lock:
            previous = self._snapshot
            self._snapshot = {
                "reachable": False,
                "host": self.host,
                "controlPort": self.port,
                "connectedCount": 0,
                "presentCount": 0,
                "audibleCount": 0,
                "clients": [],
                "streams": [],
                "serverVersion": previous.get("serverVersion"),
                "controlProtocolVersion": previous.get("controlProtocolVersion"),
                "staleAfterSeconds": self.stale_after_seconds,
                "error": error,
            }

    @staticmethod
    def _last_seen_epoch(client: Dict[str, object]) -> Optional[float]:
        last_seen = client.get("lastSeen")
        if not isinstance(last_seen, dict):
            return None
        sec = last_seen.get("sec")
        usec = last_seen.get("usec", 0)
        if not isinstance(sec, (int, float)) or isinstance(sec, bool):
            return None
        if not isinstance(usec, (int, float)) or isinstance(usec, bool):
            usec = 0
        return float(sec) + float(usec) / 1_000_000.0

    def _apply_status(self, status: Dict[str, object]) -> None:
        groups = status.get("groups")
        streams = status.get("streams")
        server_info = status.get("server")

        if not isinstance(groups, list):
            groups = []
        if not isinstance(streams, list):
            streams = []
        if not isinstance(server_info, dict):
            server_info = {}

        snapserver_info = server_info.get("snapserver")
        if not isinstance(snapserver_info, dict):
            snapserver_info = {}

        now = time.time()
        clients: List[Dict[str, object]] = []
        for group in groups:
            if not isinstance(group, dict):
                continue
            group_id = group.get("id")
            group_name = group.get("name")
            group_muted = bool(group.get("muted", False))
            stream_id = group.get("stream_id")

            raw_clients = group.get("clients")
            if not isinstance(raw_clients, list):
                continue

            for client in raw_clients:
                if not isinstance(client, dict):
                    continue
                config = client.get("config")
                host = client.get("host")
                snapclient = client.get("snapclient")
                if not isinstance(config, dict):
                    config = {}
                if not isinstance(host, dict):
                    host = {}
                if not isinstance(snapclient, dict):
                    snapclient = {}
                volume = config.get("volume")
                if not isinstance(volume, dict):
                    volume = {}

                connected = bool(client.get("connected", False))
                last_seen_epoch = self._last_seen_epoch(client)
                last_seen_age = (
                    max(0.0, now - last_seen_epoch)
                    if last_seen_epoch is not None
                    else None
                )
                fresh = (
                    last_seen_age is not None
                    and last_seen_age <= self.stale_after_seconds
                )
                present = connected and fresh

                client_muted = bool(volume.get("muted", False))
                audible = present and not client_muted and not group_muted

                client_id = client.get("id")
                configured_name = config.get("name")
                host_name = host.get("name")
                display_name = configured_name or host_name or client_id

                clients.append(
                    {
                        "id": client_id,
                        "name": display_name,
                        "connected": connected,
                        "present": present,
                        "audible": audible,
                        "muted": client_muted,
                        "volumePercent": volume.get("percent"),
                        "latencyMs": config.get("latency"),
                        "lastSeenEpoch": last_seen_epoch,
                        "lastSeenAgeSeconds": (
                            round(last_seen_age, 3)
                            if last_seen_age is not None
                            else None
                        ),
                        "groupId": group_id,
                        "groupName": group_name,
                        "groupMuted": group_muted,
                        "streamId": stream_id,
                        "host": {
                            "name": host_name,
                            "ip": host.get("ip"),
                            "mac": host.get("mac"),
                            "os": host.get("os"),
                            "arch": host.get("arch"),
                        },
                        "snapclient": {
                            "name": snapclient.get("name"),
                            "version": snapclient.get("version"),
                            "protocolVersion": snapclient.get("protocolVersion"),
                        },
                    }
                )

        connected_count = sum(1 for client in clients if client["connected"])
        present_count = sum(1 for client in clients if client["present"])
        audible_count = sum(1 for client in clients if client["audible"])

        normalized_streams: List[Dict[str, object]] = []
        for stream in streams:
            if not isinstance(stream, dict):
                continue
            uri = stream.get("uri")
            if not isinstance(uri, dict):
                uri = {}
            normalized_streams.append(
                {
                    "id": stream.get("id"),
                    "status": stream.get("status"),
                    "uri": uri.get("raw"),
                }
            )

        with self._lock:
            self._snapshot_received_at = time.monotonic()
            self._snapshot = {
                "reachable": True,
                "host": self.host,
                "controlPort": self.port,
                "serverVersion": snapserver_info.get("version"),
                "controlProtocolVersion": snapserver_info.get(
                    "controlProtocolVersion"
                ),
                "connectedCount": connected_count,
                "presentCount": present_count,
                "audibleCount": audible_count,
                "clients": clients,
                "streams": normalized_streams,
                "staleAfterSeconds": self.stale_after_seconds,
            }
        STARTUP_TIMELINE.observe_streams(normalized_streams)

    def _run(self) -> None:
        wait_seconds = self.poll_seconds
        while not self._stop.is_set():
            try:
                self._apply_status(self._fetch_status())
                # Only healthy Snapserver observations can trigger a one-shot
                # fallback; this never changes music, transport, or other nodes.
                if self.volume_fallback is not None:
                    for sub_id, renderer_id, percent, muted, token in self.volume_fallback.fallback_targets(self.snapshot()):
                        try:
                            self._set_client_volume(renderer_id, percent, muted)
                        except (OSError, SnapcastError) as exc:
                            # Keep the volume pending for the next healthy poll.
                            print(f"Subwoofer {sub_id} fallback pending: {exc}", flush=True)
                        else:
                            self.volume_fallback.mark_fallback_applied(sub_id, token)
                wait_seconds = self.poll_seconds
            except (OSError, SnapcastError) as exc:
                self._set_disconnected(str(exc))
                wait_seconds = self.retry_seconds
            self._stop.wait(wait_seconds)


SNAPCAST_MONITOR = SnapcastMonitor()


class MpdStartupBoundary:
    """Forget the old MPD session once per service process, before new writes.

    A delayed/partially failed reset is retried. Once ready, routine dependency
    reconnects must never reset a session created during this process.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._ready = False
        self._last_error = None

    def snapshot(self):
        with self._lock:
            return {"ready": self._ready, "lastError": self._last_error}

    def require_ready(self):
        if not self.snapshot()["ready"]:
            raise ApiError(503, "startup_pending",
                           "MPD fresh-idle startup reset is not complete; retry after startup.ready")

    def ensure_ready(self, mpd):
        with MPD_WRITE_LOCK:
            if self.snapshot()["ready"]:
                return
            try:
                # Stop first, abandon the old queue, and remove leftover drain
                # modes. Passive startup sets Shuffle/Repeat All for its new queue.
                mpd.run("stop", "clear", "single 0", "consume 0", "repeat 0", "random 0")
                state = mpd.state()
                if (state.get("transport") != "stop" or state.get("queueLength") != 0
                        or state.get("singleMode") != "0"
                        or any(state.get(mode) is not False for mode in ("consume", "repeat", "random"))):
                    raise MpdError("MPD did not reach fresh idle at service startup")
            except (OSError, MpdError) as exc:
                with self._lock:
                    self._last_error = str(exc)
                raise
            with self._lock:
                self._ready = True
                self._last_error = None


MPD_STARTUP = MpdStartupBoundary()


class PlaylistResume:
    """One in-memory library bookmark and one non-replayable restore attempt.

    Owned by the house session, never a phone. All access uses MPD_WRITE_LOCK.
    A new process intentionally starts empty under the fresh-session rule.
    """

    def __init__(self):
        self.clear()

    def clear(self):
        self.saved = None
        self.token = None
        self.status = "none"
        self.error = None

    def capture(self, mpd):
        self.clear()
        before = mpd.state()
        rows = mpd.queue()
        if not rows:
            return
        # MPD can retain a previous CD/radio URL queue across a House Music
        # service restart, when our in-memory source ownership is gone.
        # URLs are not library files and cannot be restored by Resume Playlist.
        # Treat such a queue as having no library bookmark instead of denying
        # a new CD selection with the misleading /radio/play path error.
        if any(isinstance(row.get("file"), str) and "://" in row["file"]
               for row in rows):
            return
        tracks = [validate_relative_path(row["file"]) for row in rows]
        if any(not path for path in tracks):
            raise ApiError(409, "playlist_not_resumable", "Queue contains an invalid library path")
        # Freeze before measuring position. Stop can discard the selected item
        # or elapsed time; pausing retains both. No queue has been cleared yet.
        if before.get("transport") == "play":
            mpd.command("pause 1")
        state = mpd.state()
        if (state.get("queueVersion") != before.get("queueVersion")
                or state.get("queueLength") != len(rows)):
            raise ApiError(409, "stale_queue", "Queue changed while saving; refresh before selecting radio")
        index = state.get("songPosition")
        if index is None and state.get("transport") == "stop":
            index = 0
            position = 0.0
        else:
            if (type(index) is not int or not 0 <= index < len(rows)
                    or rows[index].get("id") != state.get("songId")):
                raise ApiError(409, "stale_queue", "Cannot identify the selected library entry")
            position = state.get("elapsedSeconds") or 0.0
        if not math.isfinite(position) or position < 0:
            raise ApiError(409, "playlist_not_resumable", "Invalid library playback position")
        self.saved = {"tracks": tracks, "startIndex": index, "positionSeconds": position,
                      "modes": {"random": bool(state.get("random")),
                                "repeat": bool(state.get("repeat")),
                                "single": PassiveSessionPolicy._safe_single_mode(state),
                                "consume": bool(state.get("consume"))}}
        self.token = secrets.token_urlsafe(24)
        self.status = "ready"

    def view(self):
        return {"available": self.status == "ready" and self.saved is not None,
                "snapshotId": self.token, "status": self.status, "lastError": self.error,
                "trackCount": len(self.saved["tracks"]) if self.saved is not None else 0}


class RadioPlayback:
    """Transient live-session intent; MPD remains the only playback engine.

    All methods run under MPD_WRITE_LOCK. Bookmarks survive restarts; intent,
    retry timers and the old library options deliberately do not.
    """

    def __init__(self, stations, clock=time.monotonic, history=None, listening=None):
        self.history = history if history is not None else RadioHistory(clock=clock)
        self.listening = listening if listening is not None else RadioListening(clock=clock)
        self.stations = stations
        self.clock = clock
        self.station = None
        self.intent = "stop"
        self.auto_paused = False
        self.saved_modes = None
        self.playlist_resume = PlaylistResume()
        self.song_id = None
        self.status = "idle"
        self.error = None
        self.metadata_error = None
        self._name_attempted = None
        self.pending_station = None
        self.empty_selection = False
        self.ending = False
        # MPD playlist version last proven to contain this source's URLs.
        # An unchanged version means the queue files are unchanged, so CD
        # reconcile can skip playlistinfo on the steady-state poll.
        self.owned_queue_version = None
        self._reset_retry()

    def _reset_retry(self):
        self.listening.suspend(flush=True)
        self.retry_attempt = 0
        self.retry_at = None
        self.last_progress = self.clock()
        self.last_elapsed = None
        self.healthy_since = None

    def _matching_queue(self, mpd, state):
        if (self.station is not None and (self.empty_selection or self.ending)
                and state.get("queueLength") == 0):
            return True
        if self.station is None:
            return False
        if self.station.get("kind") == "cd":
            urls = self.station["urls"]
            if state.get("queueLength") != len(urls):
                self.owned_queue_version = None
                return False
            version = state.get("queueVersion")
            if version is not None and version == self.owned_queue_version:
                return True
            matched = [row.get("file") for row in mpd.queue()] == urls
            self.owned_queue_version = version if matched and version is not None else None
            return matched
        if state.get("queueLength") != 1:
            return False
        song = state.get("song") or {}
        if not song.get("file"):
            queue = mpd.queue()
            song = queue[0] if len(queue) == 1 else {}
        return (song.get("file") == self.station["url"]
                and (self.song_id is None or song.get("id") == self.song_id))

    def reconcile(self, mpd, state):
        if self.playlist_resume.status == "uncertain":
            # A partially acknowledged restore must not be mistaken for an
            # unrelated queue replacement, nor trigger automatic station retry.
            return False
        if self.pending_station is not None:
            # A lost ACK can leave the old station, the new station, or an empty
            # queue. Resolve that actual result before surrendering ownership.
            if not self._matching_queue(mpd, state):
                queue = mpd.queue()
                expected = self.pending_station.get("urls", [self.pending_station["url"]])
                if not queue or [row.get("file") for row in queue] == expected:
                    self.station = self.pending_station
                    self.song_id = queue[0].get("id") if queue else None
                    self.empty_selection = not queue
                else:
                    self.forget()
                    return False
            self.pending_station = None
        if self.station is not None and not self._matching_queue(mpd, state):
            # Another MPD writer or an MPD restart replaced the queue. Never
            # recreate our old station over that new authority.
            self.forget()
        return self.station is not None

    def forget(self, keep_playlist=False):
        self.history.end()
        self.station = None
        self.intent = "stop"
        self.auto_paused = False
        self.saved_modes = None
        self.song_id = None
        self.status = "idle"
        self.error = None
        self.metadata_error = None
        self._name_attempted = None
        self.pending_station = None
        self.empty_selection = False
        self.ending = False
        self.owned_queue_version = None
        self._reset_retry()
        if not keep_playlist:
            self.playlist_resume.clear()

    def _capture_history(self, mpd):
        if self.station is not None and self.station.get("kind") != "cd":
            try:
                state = mpd.state()
                if self._matching_queue(mpd, state):
                    self.history.observe(self.station, state, self.intent)
            except (OSError, MpdError):
                self.history.suspend()

    def select(self, mpd, station, *, start_paused=False):
        # Re-selecting a CD track on the same disc does not replace its queue
        # or recapture the previous library bookmark.
        if (station.get("kind") == "cd" and self.station is not None
                and self.station.get("kind") == "cd"
                and not self.empty_selection
                and self.station["sourceId"] == station["sourceId"]
                and self.station["urls"] == station["urls"]
                and self._matching_queue(mpd, mpd.state())):
            # End the active HTTP WAV stream before starting another CD track.
            # Direct play-on-play can block MPD while the old stream unwinds.
            mpd.command("stop")
            mpd.command(f'play {station["trackIndex"]}')
            self.station = dict(station)
            self.song_id = mpd.state().get("songId")
            self.intent, self.status = "play", "playing"
            self.auto_paused = False
            self.error = None
            return
        self._capture_history(mpd)
        self.history.end()
        recovering = self.playlist_resume.status == "uncertain"
        if self.station is None and not recovering and self.pending_station is None:
            self.playlist_resume.capture(mpd)
        if self.saved_modes is None:
            state = mpd.state()
            self.saved_modes = {
                "random": bool(state.get("random")), "repeat": bool(state.get("repeat")),
                "single": PassiveSessionPolicy._safe_single_mode(state),
                "consume": bool(state.get("consume")),
            }
        # Keep the old owner until the replacement queue is acknowledged. The
        # pending candidate lets reconcile settle an ambiguous failed write.
        self.pending_station = dict(station)
        self.intent = "stop"  # A partially failed write never enables retries.
        self.auto_paused = False
        self.ending = False
        self.error = None
        self.metadata_error = None
        self._name_attempted = None
        self._reset_retry()
        self.owned_queue_version = None
        try:
            urls = station.get("urls", [station["url"]])
            mpd.run("stop", "clear", "clearerror", "random 0", "repeat 0",
                    "single 0", "consume 0",
                    *(f'add {mpd_quote(url)}' for url in urls))
            queue = mpd.queue()
            if [row.get("file") for row in queue] != urls:
                raise MpdError("MPD did not retain the selected audio source")
            self.station = dict(station)
            self.song_id = queue[station.get("trackIndex", 0)].get("id")
            self.pending_station = None
            self.empty_selection = False
            if not start_paused:
                mpd.command(f'play {station.get("trackIndex", 0)}')
        except (OSError, MpdError) as exc:
            self.status, self.error = "error", str(exc)
            raise
        self.intent, self.status = (("pause", "paused") if start_paused
                                    else ("play", "connecting"))
        if recovering:
            # Explicit station selection abandons the uncertain attempt but
            # keeps the original library bookmark, never the partial queue.
            self.playlist_resume.token = secrets.token_urlsafe(24)
            self.playlist_resume.status = "ready"
            self.playlist_resume.error = None

    def _wait_for_playlist_decoder(self, mpd, selected, queue_length):
        """Read readiness while paused; never retry a playback/seek write.

        MPD 0.24 clears status.audio until the new decoder is initialized.
        A play ACK, pause state or tagged duration alone does not establish
        readiness: an immediate seek can still see radio's old seekable flag.
        """
        deadline = time.monotonic() + PLAYLIST_DECODER_READY_SECONDS
        while True:
            state = mpd.state()
            if state.get("error"):
                raise MpdError("Restored playlist decoder failed: " + str(state["error"]))
            if (state.get("transport") != "pause"
                    or state.get("songId") != selected["id"]
                    or state.get("songPosition") != selected["pos"]
                    or state.get("queueLength") != queue_length):
                raise MpdError("Restored playlist changed while waiting for its decoder")
            if state.get("audio"):
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise MpdError("Timed out waiting for the restored playlist decoder to become ready")
            time.sleep(min(0.05, remaining))

    def resume_playlist(self, mpd, snapshot_id, before_write=None, hold_paused=False,
                        on_paused=None):
        bookmark = self.playlist_resume
        if not isinstance(snapshot_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{32}", snapshot_id):
            raise ApiError(400, "invalid_request", "Provide the snapshotId from source.resumePlaylist")
        if snapshot_id != bookmark.token:
            raise ApiError(409, "stale_playlist_resume", "Saved playlist changed or expired; refresh state")
        if bookmark.status == "completed":
            return  # Lost HTTP response/double tap: never play, seek, or clear again.
        if bookmark.status == "uncertain":
            raise ApiError(409, "playlist_resume_uncertain",
                           "Restore was not fully acknowledged; inspect state or explicitly select a station/folder")
        self.reconcile(mpd, mpd.state())
        if self.station is None or bookmark.saved is None or snapshot_id != bookmark.token:
            raise ApiError(409, "no_saved_playlist", "No previous library playlist is available")
        saved = bookmark.saved
        # Check the current MPD index before stopping the station. Preserve
        # duplicates and exact occurrence/index; never silently skip lost files.
        indexed = set(mpd.library_files(""))
        missing = [path for path in dict.fromkeys(saved["tracks"]) if path not in indexed]
        if missing:
            raise ApiError(409, "playlist_tracks_missing", f"Saved library files are missing: {missing[0]}")
        if before_write is not None:
            before_write()
        self._capture_history(mpd)
        self.history.end()
        self.intent = "stop"
        self.auto_paused = False
        self._reset_retry()
        # Set before the first write: an MPD response can be lost after applying
        # it. Such an attempt is never blindly repeated, even after GET /state.
        bookmark.status = "uncertain"
        try:
            mpd.run_batched(
                "stop", "clear", "clearerror", "random 0", "repeat 0", "single 0", "consume 0",
                *(f"addid {mpd_quote(track)}" for track in saved["tracks"]),
            )
            restored = mpd.queue()
            if [row["file"] for row in restored] != saved["tracks"]:
                raise MpdError("MPD did not retain the complete saved playlist in order")
            modes = saved["modes"]
            mpd.run(f'play {saved["startIndex"]}', "pause 1")
            self._wait_for_playlist_decoder(mpd, restored[saved["startIndex"]], len(restored))
            mpd.run(f'seekcur {saved["positionSeconds"]:.3f}',
                    f'single {modes["single"]}', f'consume {int(modes["consume"])}',
                    f'random {int(modes["random"])}', f'repeat {int(modes["repeat"])}')
            if not hold_paused:
                mpd.command("pause 0")
            elif on_paused is not None:
                on_paused(mpd.state())
        except (OSError, MpdError) as exc:
            bookmark.error = str(exc)
            # Cancel radio retries and passive autoplay until a deliberate
            # station/folder selection or session end resolves the uncertainty.
            raise
        self.forget(keep_playlist=True)
        bookmark.saved = None
        bookmark.status = "completed"
        bookmark.error = None

    def resume(self, mpd, automatic=False):
        if self.station is not None and self.station.get("kind") == "cd":
            if self.empty_selection:
                raise ApiError(409, "cd_no_disc", "Insert a CD before pressing Play")
            mpd.command("play")
            self.intent, self.status, self.error = "play", "playing", None
            self.auto_paused = False
            return
        self.history.suspend()
        self.intent = "stop"
        self.auto_paused = False
        self._reset_retry()
        try:
            # Stop first discards any pre-pause buffer and reconnects live.
            mpd.run("stop", "clearerror", "play 0")
        except (OSError, MpdError) as exc:
            self.status, self.error = "error", str(exc)
            if automatic:
                # An eligible returning listener still wants this station.
                # Retain that intent and use the normal bounded retry path.
                self.intent, self.status = "play", "retrying"
                self.retry_at = self.clock() + 2
            raise
        self.intent, self.status, self.error = "play", "connecting", None

    def pause(self, mpd, automatic=False):
        if self.station is not None and self.station.get("kind") == "cd":
            self.intent, self.status = "pause", "paused"
            self.auto_paused = automatic
            mpd.command("pause 1")
            return
        self._capture_history(mpd)
        self.history.suspend()
        # Cancel retry before I/O, including when the stop acknowledgement fails.
        self.intent, self.status = "pause", "paused"
        self.auto_paused = automatic
        self._reset_retry()
        mpd.command("stop")

    def eject_cd(self, mpd):
        """Stop and empty the stale disc queue without losing its bookmark.

        A new disc can then become the only valid source, while unplugging
        still has the original pre-CD library/radio state to restore.
        """
        if self.station is None or self.station.get("kind") != "cd":
            return
        self.intent, self.status = "stop", "no_disc"
        self.auto_paused = False
        self._reset_retry()
        mpd.run("stop", "clear")
        self.empty_selection = True

    def stop(self, mpd):
        self._capture_history(mpd)
        self.history.end()
        self.intent, self.status = "stop", "stopped"
        self.auto_paused = False
        self._reset_retry()
        mpd.command("stop")

    def release(self, mpd, clear=False):
        """End radio, restoring the pre-radio library modes before replacement."""
        if self.station is None:
            self.playlist_resume.clear()
            return
        self._capture_history(mpd)
        self.history.end()
        self.intent = "stop"
        self.auto_paused = False
        self.ending = self.ending or clear
        self._reset_retry()
        modes = self.saved_modes or {"single": "0", "consume": False,
                                    "random": False, "repeat": True}
        commands = ["stop"]
        commands.extend((f'single {modes["single"]}',
                         f'consume {int(modes["consume"])}',
                         f'random {int(modes["random"])}',
                         f'repeat {int(modes["repeat"])}'))
        if clear:
            commands.append("clear")
        mpd.run(*commands)
        self.forget()

    def observe(self, mpd, state):
        """Called only with known presence and the still-owned source queue."""
        if self.station is not None and self.station.get("kind") == "cd":
            # WAV files have finite duration; a completed CD is not a broken
            # internet broadcast and must never loop from track 1 as a retry.
            self.status = state.get("transport") or "stopped"
            self.error = state.get("error")
            if self.status == "stop":
                self.intent = "stop"
            return
        now = self.clock()
        name = (state.get("song") or {}).get("stationName")
        if name and name != self._name_attempted:
            self._name_attempted = name
            try:
                self.station = self.stations.update_generated_name(self.station["id"], name)
                self.metadata_error = None
            except RadioError as exc:
                if exc.status != 404:  # Deleting a bookmark never stops playback.
                    self.metadata_error = exc.detail
        if self.intent != "play":
            # Retry a failed stop write without ever reconnecting playback.
            if state.get("transport") != "stop":
                mpd.command("stop")
            return
        if state.get("transport") == "pause":
            self.pause(mpd)  # Respect an out-of-band native pause as well.
            return
        elapsed = state.get("elapsedSeconds")
        progressing = (state.get("transport") == "play" and elapsed is not None
                       and elapsed != self.last_elapsed)
        if progressing:
            self.last_elapsed, self.last_progress = elapsed, now
            if self.healthy_since is None:
                self.healthy_since = now
            if now - self.healthy_since >= 30:
                self.retry_attempt = 0
        failed = (bool(state.get("error")) or state.get("transport") == "stop"
                  or now - self.last_progress >= 20)
        if not failed:
            self.retry_at = None
            self.error = None
            self.status = "playing" if state.get("audio") or (elapsed or 0) > 0 else "connecting"
            return
        self.healthy_since = None
        self.error = state.get("error") or "Station stopped or made no progress for 20 seconds"
        self.status = "retrying"
        if self.retry_at is None:
            delay = (2, 5, 10, 30)[min(self.retry_attempt, 3)]
            self.retry_at = now + delay
            return
        if now < self.retry_at:
            return
        self.retry_attempt += 1
        self.retry_at = None
        self.last_progress, self.last_elapsed = now, None
        self.history.suspend()
        # Never clear/add here: a retry may only reopen the queue we still own.
        try:
            mpd.run("stop", "clearerror", "play 0")
        except (OSError, MpdError) as exc:
            self.error = str(exc)
            self.retry_at = now + (2, 5, 10, 30)[min(self.retry_attempt, 3)]
            raise
        self.status = "connecting"

    def snapshot(self, state):
        resume = self.playlist_resume.view()
        if self.station is not None and self.station.get("kind") == "cd" and resume["status"] != "uncertain":
            entry = self.station
            index = state.get("songPosition")
            tracks = entry["trackNumbers"]
            track = (None if self.empty_selection else
                     tracks[index] if type(index) is int and 0 <= index < len(tracks)
                     else entry["trackNumber"])
            return {"type": "cd", "live": False, "station": None,
                    "input": {"sourceId": entry["sourceId"], "name": entry["name"],
                              "trackNumber": track, "trackNumbers": tracks,
                              "discEjected": self.empty_selection},
                    "resumePlaylist": resume,
                    "status": "no_disc" if self.empty_selection else state.get("transport"),
                    "lastError": state.get("error") or self.error,
                    "canSeek": False, "canSkip": not self.empty_selection,
                    "canShuffle": False, "canRepeat": False}
        if self.station is None or resume["status"] == "uncertain":
            source_type = ("unknown" if resume["status"] == "uncertain" else
                           "library" if state.get("queueLength", 0) else "none")
            return {"type": source_type,
                    "live": False, "station": None, "status": state.get("transport"),
                    "resumePlaylist": resume,
                    "canSeek": resume["status"] != "uncertain", "canSkip": resume["status"] != "uncertain",
                    "canShuffle": resume["status"] != "uncertain", "canRepeat": resume["status"] != "uncertain"}
        station = dict(self.station)
        saved = True
        try:
            station = self.stations.get(station["id"])
        except RadioError as exc:
            if exc.status != 404:
                raise
            saved = False
        return {"type": "radio", "live": True, "station": station, "stationSaved": saved,
                "resumePlaylist": resume,
                "status": self.status, "playIntent": self.intent, "autoPaused": self.auto_paused,
                "lastError": state.get("error") or self.error,
                "metadataError": self.metadata_error, "retryAttempt": self.retry_attempt,
                "retryInSeconds": (max(0, round(self.retry_at - self.clock(), 2))
                                   if self.retry_at is not None else None),
                "canSeek": False, "canSkip": False, "canShuffle": False, "canRepeat": False}


class PassiveSessionPolicy:
    """One house session policy for passive radios and controlling nodes.

    Current behavior:
    - fresh idle + passive renderer present/arrives -> start the default folder;
    - renderer joining active playback -> leave the existing queue untouched;
    - final passive renderer leaves during playback -> finish current track,
      then stop;
    - renderer returns before that track ends -> cancel the pending stop.
    - unmuted controllers without audible outputs hold an automatic pause;
    - muted controllers stay connected without holding or cancelling a drain;
    - losing the last participant in a controller-held pause ends it immediately.

    Each genuinely fresh session gets a new default-folder shuffle. Completed
    drains end the old session, even when MPD lands paused on its next track.
    An ordinary paused session, or a return before the drain ends, is retained.
    """

    def __init__(
        self,
        monitor: SnapcastMonitor,
        mpd_factory=MpdClient,
        enabled: bool = PASSIVE_SESSION_POLICY_ENABLED,
        poll_seconds: float = PASSIVE_SESSION_POLICY_POLL_SECONDS,
        default_folder: str = PASSIVE_DEFAULT_FOLDER,
        shuffle: Optional[Callable[[List[str]], None]] = None,
        settings: Optional[PassiveDefaultSettings] = None,
        controllers: Optional[ControllerRegistry] = None,
        startup: Optional[MpdStartupBoundary] = None,
        radio: Optional[RadioPlayback] = None,
        auto_cd: Optional[AutoCdSource] = None,
    ) -> None:
        self.monitor = monitor
        self.mpd_factory = mpd_factory
        self.enabled = enabled
        self.poll_seconds = poll_seconds
        self.settings = settings
        self.startup = startup
        self.radio = radio
        self.auto_cd = auto_cd
        self.controllers = controllers if controllers is not None else ControllerRegistry()
        self.default_folder = (
            str(settings.snapshot()["passiveDefaultFolder"])
            if settings is not None else validate_relative_path(default_folder)
        )
        # OS entropy; never reset a deterministic seed or save a cross-session
        # rotation. Injection lets tests exercise chance repeats without luck.
        self._shuffle = (
            shuffle if shuffle is not None else random.SystemRandom().shuffle
        )
        if not self.default_folder:
            raise ValueError("PASSIVE_DEFAULT_FOLDER must not be empty")
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._previous_present_count: Optional[int] = None
        self._previous_presence: Optional[dict] = None
        self._auto_paused_state: Optional[tuple] = None
        # Eject-restored sources wait for explicit Play, not passive arrival.
        # Bound to queue identity so unrelated source replacement isn't held.
        self._cd_eject_paused_state: Optional[tuple] = None
        self._pending_final_stop = False
        self._pending_song_id: Optional[int] = None
        self._saved_repeat = False
        self._saved_single_mode = "0"
        self._last_action = "waiting_for_presence_baseline"
        self._last_action_epoch = time.time()

    def start(self) -> None:
        if not self.enabled and self.startup is None:
            with self._lock:
                self._last_action = "disabled"
                self._last_action_epoch = time.time()
            return

        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._thread = threading.Thread(
                target=self._run,
                name="passive-session-policy",
                daemon=True,
            )
            self._thread.start()

    def snapshot(self) -> Dict[str, object]:
        with self._lock:
            return {
                "enabled": self.enabled,
                "mode": "controllers_and_renderers",
                "defaultFolder": self._default_folder(),
                "cdAuto": self.auto_cd.snapshot() if self.auto_cd is not None else {"enabled": False},
                "presentCount": self._previous_present_count,
                "controllerCount": (self._previous_presence or {}).get("controllerCount"),
                "unmutedControllerCount": (self._previous_presence or {}).get("unmutedControllerCount"),
                "passiveCount": (self._previous_presence or {}).get("passiveCount"),
                "audibleCount": (self._previous_presence or {}).get("audibleCount"),
                "autoPaused": self._auto_paused_state is not None,
                "pauseReason": "no_audible_output" if self._auto_paused_state is not None else None,
                "pendingFinalStop": self._pending_final_stop,
                "pendingSongId": self._pending_song_id,
                "lastAction": self._last_action,
                "lastActionEpoch": self._last_action_epoch,
                "freshIdleAutoStartImplemented": True,
                "freshSessionShuffleImplemented": True,
                "defaultShufflePolicy": "new_each_fresh_session",
                "runtimeDefaultFolderImplemented": self.settings is not None,
                "controllerPresenceImplemented": True,
                "startup": self.startup.snapshot() if self.startup is not None else None,
            }

    def _record(self, action: str) -> None:
        with self._lock:
            self._last_action = action
            self._last_action_epoch = time.time()

    @staticmethod
    def _safe_single_mode(state: Dict[str, object]) -> str:
        value = state.get("singleMode")
        if value in ("0", "1", "oneshot"):
            return str(value)
        return "1" if state.get("single") is True else "0"

    def _default_folder(self) -> str:
        if self.settings is not None:
            return str(self.settings.snapshot()["passiveDefaultFolder"])
        return self.default_folder

    def _start_default_session(self, mpd: MpdClient) -> None:
        self._cd_eject_paused_state = None
        # Take one selection at the start of this fresh session. A setting
        # change after this point belongs to the next fresh session.
        folder = self._default_folder()
        STARTUP_TIMELINE.begin(folder)
        STARTUP_TIMELINE.mark("mpd_library_query_started")
        tracks = mpd.library_files(folder)
        STARTUP_TIMELINE.mark("mpd_library_query_completed", tracks=len(tracks))
        if not tracks:
            raise MpdError(f"Default folder {folder!r} is empty")
        if self.radio is not None:
            self.radio.release(mpd)
        self._shuffle(tracks)
        STARTUP_TIMELINE.mark("python_shuffle_completed", tracks=len(tracks))
        # Explicitly randomize the actual queue as well as enabling MPD Random.
        # Starting item zero is unbiased because the entire list was shuffled.
        # A chance repeat of the first song (or order) is allowed, never rerolled.
        commands = [
            "random 0",
            "clear",
            *(f"add {mpd_quote(track)}" for track in tracks),
            "repeat 1",
            "single 0",
            "consume 0",
            "random 1",
            "play 0",
        ]
        STARTUP_TIMELINE.mark("mpd_queue_transfer_started", commands=len(commands))
        with MPD_WRITE_LOCK:
            mpd.run_batched(*commands, on_batch=lambda done, total:
                            STARTUP_TIMELINE.mark("mpd_command_batch_acknowledged",
                                                  completed=done, total=total))
        STARTUP_TIMELINE.mark("mpd_queue_transfer_completed")
        state = mpd.state()
        STARTUP_TIMELINE.mark("mpd_playback_state_observed",
                              transport=state.get("transport"),
                              queue_length=state.get("queueLength"))
        if state.get("queueLength", 0) == 0:
            raise MpdError(
                f"Default folder {folder!r} produced an empty queue"
            )
        if state.get("transport") != "play":
            raise MpdError(
                f"MPD did not start default folder {folder!r}"
            )
        self._record("started_default_session")
        STARTUP_TIMELINE.await_stream()

    def _handle_renderer_arrival(self, mpd: MpdClient, baseline: bool = False) -> None:
        state = mpd.state()
        transport = state.get("transport")

        if transport == "stop":
            self._start_default_session(mpd)
        elif transport == "play":
            self._record(
                "presence_baseline_active_session"
                if baseline
                else "renderer_joined_existing_session"
            )
        elif transport == "pause":
            if self.cd_eject_pause_active(state):
                self._record("cd_eject_restore_waiting_for_play")
                return
            # Passive-radio arrival is an explicit request for audible music.
            # Resume the existing paused house queue/position; do not replace
            # it with the default MP3s queue.
            with MPD_WRITE_LOCK:
                mpd.command("play")
            self._record(
                "presence_baseline_resumed_paused_session"
                if baseline
                else "renderer_resumed_paused_session"
            )
        else:
            self._record("renderer_arrival_unknown_mpd_state")

    def _begin_final_stop(self, mpd: MpdClient, state: Dict[str, object]) -> None:
        saved_repeat = bool(state.get("repeat", False))
        saved_single = self._safe_single_mode(state)
        commands: List[str] = []

        # Repeat + Single repeats the same song, so Repeat must be temporarily
        # disabled for "finish this song, then stop".
        if saved_repeat:
            commands.append("repeat 0")
        commands.append("single oneshot")

        with MPD_WRITE_LOCK:
            mpd.run(*commands)

        with self._lock:
            self._saved_repeat = saved_repeat
            self._saved_single_mode = saved_single
            self._pending_final_stop = True
            song_id = state.get("songId")
            self._pending_song_id = song_id if isinstance(song_id, int) else None
        self._record("armed_finish_current_track")

    def _restore_options(self, mpd: MpdClient, action: str) -> None:
        with self._lock:
            saved_repeat = self._saved_repeat
            saved_single = self._saved_single_mode

        commands = [
            f"single {saved_single}",
            f"repeat {1 if saved_repeat else 0}",
        ]
        with MPD_WRITE_LOCK:
            mpd.run(*commands)

        with self._lock:
            self._pending_final_stop = False
            self._pending_song_id = None
        self._record(action)

    def _tick(self) -> None:
        # The gateway may be slow or unplugged. Probe it outside MPD_WRITE_LOCK
        # so ordinary Play/Pause and other HOUSE controllers remain responsive.
        # Apply the observed event under the lock below, not in the fetch.
        if self.auto_cd is not None and self.enabled and self.radio is not None:
            self.auto_cd.refresh()
        # Keep the state decision and its writes together relative to API writes.
        # A failed MPD command must not kill the policy thread or lose a drain.
        # One MPD connection covers the whole tick; fakes without open() are unchanged.
        mpd = self.mpd_factory()
        opened = False
        try:
            with MPD_WRITE_LOCK:
                if type(mpd) is MpdClient:
                    mpd.open()
                    opened = True
                self._tick_locked(mpd)
        except (OSError, MpdError) as exc:
            STARTUP_TIMELINE.failed(exc)
            # Keep the previous successful sample so a failed departure/pause
            # write is retried, not lost by treating the next poll as a baseline.
            with MPD_WRITE_LOCK:
                if self.radio is not None:
                    self.radio.history.suspend()
                    self.radio.listening.suspend()
            self._record(f"policy_waiting_for_mpd: {exc}")
        finally:
            if opened:
                mpd.close()

    def _complete_final_stop(self, mpd: MpdClient) -> None:
        # Normalize MPD's pause-at-next-track artifact to stopped BEFORE restoring
        # options. A later arrival (including after a service restart) must take
        # the fresh-default path, not resume yesterday's controller-selected queue.
        mpd.command("stop")
        # Fresh idle has no playable old queue. Clear before marking the drain
        # completed so a failed write can be retried on the next policy tick.
        mpd.command("clear")
        self._restore_options(mpd, "final_track_completed_session_idle")
        if self.radio is not None:
            self.radio.playlist_resume.clear()

    @staticmethod
    def _session_identity(state):
        return state.get("songId"), state.get("queueVersion")

    def mark_cd_eject_pause(self, mpd):
        """Prevent automatic passive-node resumption of this eject-restored queue."""
        self._cd_eject_paused_state = self._session_identity(mpd.state())

    def cd_eject_pause_active(self, state):
        return (self._cd_eject_paused_state is not None
                and self._cd_eject_paused_state == self._session_identity(state))

    def explicit_transport(self, mpd):
        """Called under MPD_WRITE_LOCK before deliberate play/pause/stop/queue edits."""
        if self.radio is not None:
            self.radio.listening.suspend(flush=True)
        if self._pending_final_stop:
            self._restore_options(mpd, "pending_stop_cancelled_explicit_command")
        with self._lock:
            self._auto_paused_state = None
            self._cd_eject_paused_state = None

    def _apply_controller_pause(self, mpd, presence):
        state = mpd.state()
        transport = state.get("transport")
        with self._lock:
            auto_paused = self._auto_paused_state
        if auto_paused is not None and (
            transport != "pause" or self._session_identity(state) != auto_paused
        ):
            # A deliberate/out-of-band transport or queue edit supersedes our
            # automatic pause. Controller arrival must not override manual Pause.
            with self._lock:
                self._auto_paused_state = None
            auto_paused = None
        if auto_paused is not None:
            if presence["presentCount"] == 0:
                # MPD clear also stops transport; one acknowledged write
                # atomically ends the paused session and discards its queue.
                mpd.command("clear")
                if self.radio is not None:
                    self.radio.playlist_resume.clear()
                with self._lock:
                    self._auto_paused_state = None
                self._record("last_session_participant_left_session_idle")
            elif presence["audibleCount"] > 0:
                mpd.command("play")
                with self._lock:
                    self._auto_paused_state = None
                self._record("audible_node_resumed_retained_session")
        elif (transport == "play" and presence["unmutedControllerCount"] > 0
              and presence["audibleCount"] == 0):
            mpd.command("pause 1")
            with self._lock:
                self._auto_paused_state = self._session_identity(state)
            self._record("paused_unmuted_controller_output_unavailable")

    def _tick_locked(self, mpd) -> None:
        # A process restart ends the old session even if Snapserver is offline
        # or automatic presence policy is disabled. Never infer old pause/drain
        # ownership. New controller registrations are allowed while this retries.
        if self.startup is not None:
            self.startup.ensure_ready(mpd)
        snap = self.monitor.snapshot()
        presence = self.controllers.snapshot(snap)
        # Inspect CD input identity under the same MPD write lock as all
        # explicit user controls. No heartbeat can override a manual choice.
        if self.auto_cd is not None and self.enabled and self.radio is not None:
            self.auto_cd.tick(mpd, self.radio, self, presence)
        if self.radio is not None and self.radio.playlist_resume.status == "uncertain":
            self.radio.listening.suspend()
            if self.enabled and snap.get("reachable") and presence["presentCount"] == 0:
                self.radio.release(mpd, clear=True)
                self._auto_paused_state = None
                self._record("playlist_restore_abandoned_session_idle")
            else:
                self._record("playlist_restore_uncertain_explicit_selection_required")
            return
        # One status read and one reconcile per tick. A second status used to
        # follow immediately and could not observe a different queue while this
        # lock was held and no write had run yet.
        owned = False
        radio_state = None
        if self.radio is not None and (
                self.radio.station is not None or self.radio.pending_station is not None):
            had_station = self.radio.station is not None
            radio_state = mpd.state()
            owned = self.radio.reconcile(mpd, radio_state)
            if had_station and owned:
                if self.radio.station.get("kind") != "cd":
                    self.radio.history.observe(self.radio.station, radio_state, self.radio.intent)
                volumes = {c.get("id"): c.get("volumePercent") for c in snap.get("clients", [])}
                audible = bool(snap.get("reachable")) and any(
                    r["audible"] and not r.get("dependent") and volumes.get(r["rendererId"]) != 0
                    for r in presence["renderers"])
                saved = self.radio.stations.contains(self.radio.station["id"])
                self.radio.listening.observe(
                    self.radio.station if saved else None, radio_state,
                    audible, self.radio.intent)
            elif not had_station:
                self.radio.listening.suspend()
        elif self.radio is not None:
            self.radio.listening.suspend()
        if not self.enabled:
            self._record("disabled")
            return
        if not bool(snap.get("reachable", False)):
            # Unknown renderer state is not proof of departure or inaudibility.
            with self._lock:
                self._previous_present_count = None
                self._previous_presence = None
            self._record("waiting_for_snapserver")
            return
        present_count = presence["presentCount"]
        with self._lock:
            previous = self._previous_presence
            pending = self._pending_final_stop
        # Apply controller retention even at the first muted-only sample.
        # Preserve the existing passive-only baseline/reconnection behavior.
        controller_session = bool(presence["controllerCount"]
                                  or (previous or {}).get("controllerCount"))
        passive_arrival = bool(set(presence["passiveIds"]) - set((previous or {}).get("passiveIds", [])))

        if owned:
            self._tick_radio(mpd, presence, passive_arrival, radio_state)
            with self._lock:
                self._previous_present_count = present_count
                self._previous_presence = presence
            return

        # Resolve the known drain before interpreting any kind of arrival.
        if pending:
            state = mpd.state()
            transport = state.get("transport")
            boundary_pause = (transport == "pause" and self._pending_song_id is not None
                              and state.get("songId") != self._pending_song_id)
            if (transport == "stop" or boundary_pause
                    or (transport == "pause" and present_count == 0 and controller_session)):
                self._complete_final_stop(mpd)
                if presence["passiveCount"] > 0:
                    self._start_default_session(mpd)
                # A late controller, even with audible output, cannot restart
                # the completed old queue or auto-start the fresh default.
            elif present_count > 0 and transport in ("play", "pause"):
                self._restore_options(mpd, "pending_stop_cancelled_renderer_returned"
                                      if presence["passiveCount"] else "pending_stop_cancelled_controller_returned")
                if transport == "pause" and presence["passiveCount"] > 0:
                    mpd.command("play")
                self._apply_controller_pause(mpd, presence)
        else:
            if passive_arrival:
                self._handle_renderer_arrival(mpd, baseline=previous is None)
            elif previous is None:
                self._record("presence_baseline_established")
            self._apply_controller_pause(mpd, presence)
            if present_count == 0 and (controller_session
                                      or (previous is not None and previous["presentCount"] > 0)):
                state = mpd.state()
                if state.get("transport") == "play":
                    self._begin_final_stop(mpd, state)
                elif state.get("transport") == "pause":
                    # A departed last speaker or unmuted controller cannot
                    # leave a playable queue behind after the session ends.
                    # An initial zero-presence baseline is handled separately.
                    mpd.command("clear")
                    if self.radio is not None:
                        self.radio.playlist_resume.clear()
                    self._record("last_session_participant_left_session_idle")
                elif state.get("transport") != "stop":
                    self._record("last_renderer_left_transport_not_playing")
        with self._lock:
            self._previous_present_count = present_count
            self._previous_presence = presence

    def _tick_radio(self, mpd, presence, passive_arrival, state):
        radio = self.radio

        def observed_state(changed):
            # Reuse the pre-write snapshot unless this tick changed transport.
            return mpd.state() if changed else state

        if radio.ending:
            # Finish failed final cleanup before considering a returning node.
            radio.release(mpd, clear=True)
            self._auto_paused_state = None
            if presence["passiveCount"] > 0:
                self._start_default_session(mpd)
            return
        if radio.station is not None and radio.station.get("kind") == "cd":
            # A plugged-in CD is a physical source, not an endless radio.
            # Keep its saved playlist while no speakers are present; don't
            # stream an entire disc into an inaudible house.
            if presence["presentCount"] == 0:
                changed = False
                if radio.intent == "play":
                    radio.pause(mpd, automatic=True)
                    changed = True
                self._auto_paused_state = None
                radio.observe(mpd, observed_state(changed))
                return
            changed = False
            if radio.auto_paused and (passive_arrival or presence["audibleCount"] > 0):
                radio.resume(mpd, automatic=True)
                self._record("cd_resumed_audible")
                changed = True
            elif (radio.intent == "play" and presence["unmutedControllerCount"] > 0
                  and presence["audibleCount"] == 0):
                radio.pause(mpd, automatic=True)
                self._record("cd_paused_unmuted_controller_output_unavailable")
                changed = True
            self._auto_paused_state = None
            radio.observe(mpd, observed_state(changed))
            return
        if presence["presentCount"] == 0:
            # A live broadcast has no track boundary. Also handles a stream
            # selected before our first presence sample or during monitor loss.
            radio.release(mpd, clear=True)
            self._auto_paused_state = None
            self._cd_eject_paused_state = None
            self._record("radio_last_node_left_session_idle")
            return
        if passive_arrival and radio.intent == "stop":
            self._start_default_session(mpd)
            self._auto_paused_state = None
            return
        changed = False
        if (not self.cd_eject_pause_active(state)
                and ((passive_arrival and radio.intent == "pause")
                     or (radio.auto_paused and presence["audibleCount"] > 0))):
            radio.resume(mpd, automatic=True)
            self._record("radio_resumed_live")
            changed = True
        if (radio.intent == "play" and presence["unmutedControllerCount"] > 0
                and presence["audibleCount"] == 0):
            radio.pause(mpd, automatic=True)
            self._record("radio_paused_unmuted_controller_output_unavailable")
            changed = True
        self._auto_paused_state = ("radio", radio.station["id"]) if radio.auto_paused else None
        radio.observe(mpd, observed_state(changed))

    def _run(self) -> None:
        while not self._stop.is_set():
            self._tick()
            self._stop.wait(self.poll_seconds)


class LibraryUpdates:
    """Coalesce browser scans across phones; explicit Refresh bypasses cooldown."""

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.last_started = None

    def request(self, mpd, force=False):
        with MPD_WRITE_LOCK:
            current = mpd.library_status()
            if current["updating"]:
                return current
            now = self.clock()
            if not force and self.last_started is not None and now - self.last_started < 60:
                return current
            result = mpd.update_library()
            self.last_started = now
            return result


LIBRARY_UPDATES = LibraryUpdates()
PASSIVE_DEFAULT_SETTINGS = PassiveDefaultSettings(SETTINGS_FILE)
SUBWOOFERS = Subwoofers(SUBWOOFERS_FILE)
SNAPCAST_MONITOR.volume_fallback = SUBWOOFERS
CONTROLLERS = ControllerRegistry(CONTROLLER_BINDINGS_FILE, subwoofers=SUBWOOFERS)
INPUT_GATEWAY = InputGateway()
RADIO_STATIONS = StationStore(RADIO_STATIONS_FILE)
RADIO = RadioPlayback(RADIO_STATIONS, history=RadioHistory(RADIO_HISTORY_FILE),
                      listening=RadioListening(RADIO_LISTENING_FILE))
PASSIVE_SESSION_POLICY = PassiveSessionPolicy(
    SNAPCAST_MONITOR, settings=PASSIVE_DEFAULT_SETTINGS, controllers=CONTROLLERS,
    startup=MPD_STARTUP, radio=RADIO, auto_cd=AutoCdSource(INPUT_GATEWAY),
)


def parse_mpd_fields(lines: List[str]) -> Dict[str, str]:
    result: Dict[str, str] = {}
    for line in lines:
        key, sep, value = line.partition(": ")
        if sep:
            result[key.lower()] = value
    return result


def parse_mpd_records(
    lines: List[str], record_start_keys: set[str]
) -> List[Dict[str, str]]:
    records: List[Dict[str, str]] = []
    current: Dict[str, str] = {}

    for line in lines:
        key, sep, value = line.partition(": ")
        if not sep:
            continue
        lower_key = key.lower()

        if lower_key in record_start_keys and current:
            records.append(current)
            current = {}

        current[lower_key] = value

    if current:
        records.append(current)

    return records


def normalize_song(fields: Dict[str, str]) -> Optional[Dict[str, object]]:
    if not fields:
        return None

    song = {
        "file": fields.get("file"),
        "title": fields.get("title"),
        "stationName": fields.get("name"),
        "artist": fields.get("artist"),
        "albumArtist": fields.get("albumartist"),
        "album": fields.get("album"),
        "track": fields.get("track"),
        "date": fields.get("date"),
        "lastModified": fields.get("last-modified"),
        "durationSeconds": (
            to_float(fields.get("duration"))
            if fields.get("duration") is not None
            else to_float(fields.get("time"))
        ),
        "pos": to_int(fields.get("pos")),
        "id": to_int(fields.get("id")),
    }

    if str(song.get("file") or "").lower().startswith(("http://", "https://")):
        return normalize_radio_metadata(song)
    return song


def normalize_library_entry(fields: Dict[str, str]) -> Dict[str, object]:
    if "directory" in fields:
        kind = "directory"
        path = fields["directory"]
    elif "file" in fields:
        kind = "file"
        path = fields["file"]
    elif "playlist" in fields:
        kind = "playlist"
        path = fields["playlist"]
    else:
        kind = "unknown"
        path = ""

    entry: Dict[str, object] = {
        "type": kind,
        "path": path,
        "name": path.rsplit("/", 1)[-1] if path else "",
        "lastModified": fields.get("last-modified"),
    }

    if kind == "file":
        entry.update(
            {
                "title": fields.get("title"),
                "artist": fields.get("artist"),
                "albumArtist": fields.get("albumartist"),
                "album": fields.get("album"),
                "track": fields.get("track"),
                "disc": fields.get("disc"),
                "date": fields.get("date"),
                "durationSeconds": (
                    to_float(fields.get("duration"))
                    if fields.get("duration") is not None
                    else to_float(fields.get("time"))
                ),
            }
        )

    return entry


def to_int(value: Optional[str]) -> Optional[int]:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def to_float(value: Optional[str]) -> Optional[float]:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def bool_field(payload: Dict[str, object], key: str) -> bool:
    value = payload.get(key)
    if not isinstance(value, bool):
        raise ApiError(400, "invalid_request", f"{key} must be true or false")
    return value


_PAGE_ASSET_CACHE: Dict[str, object] = {}
_PAGE_ASSET_LOCK = threading.Lock()


class ApiHandler(BaseHTTPRequestHandler):
    server_version = f"HouseAudioServer/{SERVICE_VERSION}"
    # Drop clients that stall mid-request. Playback work itself does not touch
    # this socket, so a long queue load is not cut off by this idle limit.
    timeout = 60

    def log_message(self, fmt: str, *args) -> None:
        print(f"{self.address_string()} - {fmt % args}")

    def _json(self, status: int, payload: Dict[str, object]) -> None:
        body = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode(
            "utf-8"
        )
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> Dict[str, object]:
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            return {}

        try:
            length = int(raw_length)
        except ValueError as exc:
            raise ApiError(400, "invalid_content_length", "Invalid Content-Length") from exc

        if length < 0 or length > MAX_JSON_BODY:
            raise ApiError(413, "request_too_large", "JSON request body is too large")

        raw = self.rfile.read(length)
        if not raw:
            return {}

        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ApiError(400, "invalid_json", "Request body must be valid UTF-8 JSON") from exc

        if not isinstance(payload, dict):
            raise ApiError(400, "invalid_json", "JSON body must be an object")
        return payload

    def _subwoofer_presence(self):
        snap = SNAPCAST_MONITOR.snapshot()
        return snap, CONTROLLERS.snapshot(snap)

    def _subwoofer_response(self):
        snap, presence = self._subwoofer_presence()
        return {"service": SERVICE_NAME, "version": SERVICE_VERSION,
                **SUBWOOFERS.snapshot(snap, presence)}

    def _mpd(self):
        """One MPD connection for this HTTP request. Test doubles are not opened."""
        client = getattr(self, "_request_mpd", None)
        if client is not None:
            return client
        client = MpdClient()
        self._request_mpd = client
        if type(client) is MpdClient:
            client.open()
            self._request_mpd_open = True
        return client

    def finish(self):
        try:
            if getattr(self, "_request_mpd_open", False):
                self._request_mpd.close()
                self._request_mpd_open = False
        finally:
            super().finish()

    def _page_asset(self, filename, content_type):
        path = Path(__file__).parent / "web" / filename
        stamp = path.stat()
        key = (stamp.st_mtime_ns, stamp.st_size)
        with _PAGE_ASSET_LOCK:
            cached = _PAGE_ASSET_CACHE.get(filename)
            if cached is None or cached[0] != key:
                body = path.read_bytes()
                _PAGE_ASSET_CACHE[filename] = (key, body)
            else:
                body = cached[1]
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'; object-src 'none'")
        self.end_headers()
        self.wfile.write(body)

    def _subwoofer_write_guard(self):
        # LAN API, no credentials. Prevent another website submitting edits from
        # a browser; ordinary JSON ESP32 requests have no Origin header.
        if self.headers.get_content_type() != "application/json":
            raise ApiError(415, "json_required", "Use application/json")
        origin = self.headers.get("Origin")
        if ((origin is not None and origin != "http://" + self.headers.get("Host", ""))
                or self.headers.get("Sec-Fetch-Site") == "cross-site"):
            raise ApiError(403, "origin_not_allowed", "Open settings directly on the house server")

    def _mpd_state_response(self) -> None:
        snap = SNAPCAST_MONITOR.snapshot()
        with MPD_WRITE_LOCK:
            mpd = self._mpd()
            state = mpd.state()
            RADIO.reconcile(mpd, state)
            source = RADIO.snapshot(state)
            radio_history = RADIO.history.snapshot()
        self._json(
            200,
            {
                "service": SERVICE_NAME,
                "version": SERVICE_VERSION,
                "mpd": state,
                "source": source,
                "radioHistory": radio_history,
                "renderers": {
                    "snapserverReachable": snap.get("reachable", False),
                    "connectedCount": snap.get("connectedCount", 0),
                    "presentCount": snap.get("presentCount", 0),
                    "audibleCount": snap.get("audibleCount", 0),
                },
                "sessionPolicy": PASSIVE_SESSION_POLICY.snapshot(),
            },
        )

    def do_GET(self) -> None:
        parsed = urlsplit(self.path)
        path = parsed.path

        try:
            assets = {"/": ("house.html", "text/html; charset=utf-8"),
                      "/house": ("house.html", "text/html; charset=utf-8"),
                      "/house/": ("house.html", "text/html; charset=utf-8"),
                      "/house.js": ("house.js", "text/javascript; charset=utf-8"),
                      "/house.css": ("house.css", "text/css; charset=utf-8"),
                      "/subwoofers": ("subwoofers.html", "text/html; charset=utf-8"),
                      "/subwoofers/": ("subwoofers.html", "text/html; charset=utf-8"),
                      "/subwoofers.js": ("subwoofers.js", "text/javascript; charset=utf-8"),
                      "/subwoofers.css": ("subwoofers.css", "text/css; charset=utf-8")}
            if path in assets:
                self._page_asset(*assets[path])
                return
            if path == "/api/subwoofers":
                # Registry and Snapcast snapshots have their own locks. Do not
                # block Play/Pause on a status read.
                self._json(200, self._subwoofer_response())
                return
            demand_match = re.fullmatch(r"/api/subwoofers/([A-Za-z0-9_.:-]+)/demand", path)
            if demand_match:
                _, presence = self._subwoofer_presence()
                result = SUBWOOFERS.demand(demand_match[1], presence)
                self._json(200, {"service": SERVICE_NAME, "version": SERVICE_VERSION, **result})
                return
            if path == "/inputs":
                try:
                    sources = INPUT_GATEWAY.sources()
                except InputGatewayError as exc:
                    raise ApiError(503, "input_gateway_unavailable", str(exc)) from exc
                self._json(200, {"service": SERVICE_NAME, "version": SERVICE_VERSION,
                                 "sources": sources})
                return
            if path == "/radio/stations":
                with MPD_WRITE_LOCK:
                    stations = RADIO.listening.rank(RADIO_STATIONS.list())
                    listening = RADIO.listening.snapshot()
                self._json(200, {"service": SERVICE_NAME, "version": SERVICE_VERSION,
                                 "stations": stations, "count": len(stations),
                                 "sort": "listening_time", "listening": listening})
                return
            if path == "/controllers":
                self._json(200, {
                    "service": SERVICE_NAME, "version": SERVICE_VERSION,
                    "presence": CONTROLLERS.snapshot(SNAPCAST_MONITOR.snapshot()),
                })
                return

            if path == "/settings":
                self._json(200, {
                    "service": SERVICE_NAME,
                    "version": SERVICE_VERSION,
                    "settings": PASSIVE_DEFAULT_SETTINGS.snapshot(),
                })
                return

            if path == "/health":
                snap = SNAPCAST_MONITOR.snapshot()
                try:
                    protocol_version = self._mpd().ping()
                    mpd_status = {
                        "reachable": True,
                        "protocolVersion": protocol_version,
                    }
                except (OSError, MpdError) as exc:
                    mpd_status = {
                        "reachable": False,
                        "error": str(exc),
                    }

                startup = MPD_STARTUP.snapshot()
                healthy = startup["ready"] and bool(mpd_status["reachable"]) and bool(
                    snap.get("reachable", False)
                )
                self._json(
                    200,
                    {
                        "service": SERVICE_NAME,
                        "version": SERVICE_VERSION,
                        "status": "ok" if healthy else "degraded",
                        "mpd": mpd_status,
                        "snapserver": snap,
                        "startup": startup,
                    },
                )
                return

            if path == "/state":
                self._mpd_state_response()
                return

            if path == "/renderers":
                snap = SNAPCAST_MONITOR.snapshot()
                self._json(
                    200,
                    {
                        "service": SERVICE_NAME,
                        "version": SERVICE_VERSION,
                        "snapserver": snap,
                    },
                )
                return

            if path == "/session":
                self._json(
                    200,
                    {
                        "service": SERVICE_NAME,
                        "version": SERVICE_VERSION,
                        "sessionPolicy": PASSIVE_SESSION_POLICY.snapshot(),
                    },
                )
                return

            if path == "/queue":
                queue = self._mpd().queue()
                self._json(
                    200,
                    {
                        "service": SERVICE_NAME,
                        "version": SERVICE_VERSION,
                        "count": len(queue),
                        "queue": queue,
                    },
                )
                return

            if path == "/browse":
                query = parse_qs(parsed.query, keep_blank_values=True)
                browse_path = validate_relative_path(query.get("path", [""])[0])
                library, entries = self._mpd().browse_directory(browse_path)
                self._json(
                    200,
                    {
                        "service": SERVICE_NAME,
                        "version": SERVICE_VERSION,
                        "path": browse_path,
                        "count": len(entries),
                        "entries": entries,
                        "library": library,
                    },
                )
                return

            self._json(
                404,
                {
                    "service": SERVICE_NAME,
                    "version": SERVICE_VERSION,
                    "error": "not_found",
                },
            )
        except (ApiError, RadioError, SubwooferError) as exc:
            self._json(
                exc.status,
                {
                    "service": SERVICE_NAME,
                    "version": SERVICE_VERSION,
                    "error": exc.code,
                    "detail": exc.detail,
                },
            )
        except (OSError, MpdError) as exc:
            self._json(
                503,
                {
                    "service": SERVICE_NAME,
                    "version": SERVICE_VERSION,
                    "error": "mpd_unavailable",
                    "detail": str(exc),
                },
            )

    def do_POST(self) -> None:
        parsed = urlsplit(self.path)
        path = parsed.path

        try:
            if path.startswith("/api/subwoofers"):
                self._subwoofer_write_guard()
            payload = self._read_json()

            if path == "/api/subwoofers":
                config = SUBWOOFERS.save(payload, SNAPCAST_MONITOR.snapshot())
                self._json(200, {"service": SERVICE_NAME, "version": SERVICE_VERSION,
                                 "subwoofer": config})
                return
            status_match = re.fullmatch(r"/api/subwoofers/([A-Za-z0-9_.:-]+)/status", path)
            if status_match:
                status = SUBWOOFERS.report(status_match[1], payload)
                self._json(200, {"service": SERVICE_NAME, "version": SERVICE_VERSION,
                                 "status": status})
                return

            if path == "/radio/stations":
                if set(payload) - {"url", "name"} or "url" not in payload:
                    raise ApiError(400, "invalid_request", "Provide url and optional name")
                url = validate_stream_url(payload["url"])
                name = validate_station_name(payload["name"]) if "name" in payload else None
                # Network probes must never block transport, controller
                # heartbeats, policy ticks, or another listener's station switch.
                existing = next((s for s in RADIO_STATIONS.list() if s["url"] == url), None)
                if existing is not None:
                    station, created = existing, False
                else:
                    generated = probe_station(url)
                    station, created = RADIO_STATIONS.add(url, name, generated_name=generated)
                self._json(201 if created else 200, {
                    "service": SERVICE_NAME, "version": SERVICE_VERSION,
                    "station": station, "created": created,
                })
                return

            if path in {"/radio/stations/rename", "/radio/stations/delete"}:
                expected = {"stationId", "name"} if path.endswith("rename") else {"stationId"}
                if set(payload) != expected:
                    raise ApiError(400, "invalid_request", "Provide " + ", ".join(sorted(expected)))
                if path.endswith("rename"):
                    station = RADIO_STATIONS.rename(payload["stationId"], payload["name"])
                else:
                    station = RADIO_STATIONS.delete(payload["stationId"])
                with MPD_WRITE_LOCK:
                    if path.endswith("delete"):
                        RADIO.listening.remove(station["id"])
                    if RADIO.station is not None and RADIO.station["id"] == station["id"]:
                        RADIO.station = dict(station)
                self._json(200, {"service": SERVICE_NAME, "version": SERVICE_VERSION,
                                 "station": station})
                return

            selected_input = None
            if path == "/inputs/play":
                if set(payload) != {"sourceId", "trackNumber"}:
                    raise ApiError(400, "invalid_request", "Provide sourceId and trackNumber")
                try:
                    selected_input = INPUT_GATEWAY.cd_selection(payload["sourceId"], payload["trackNumber"])
                except ValueError as exc:
                    raise ApiError(400, "invalid_request", str(exc)) from exc
                except InputGatewayError as exc:
                    raise ApiError(409, "input_unavailable", str(exc)) from exc

            # Heartbeats must not wait behind a long MPD queue load or the
            # 15-second controller lease can expire while the phone is fine.
            controller_commands = {
                "/controllers/attach": CONTROLLERS.attach,
                "/controllers/heartbeat": CONTROLLERS.heartbeat,
                "/controllers/detach": CONTROLLERS.detach,
            }
            if path in controller_commands:
                result = controller_commands[path](payload)
                self._json(200, {"service": SERVICE_NAME, "version": SERVICE_VERSION, **result})
                return

            if path == "/settings":
                if set(payload) != {"passiveDefaultFolder"}:
                    raise ApiError(
                        400, "invalid_request",
                        "Provide only passiveDefaultFolder",
                    )
                settings = PASSIVE_DEFAULT_SETTINGS.set_default_folder(
                    payload["passiveDefaultFolder"]
                )
                self._json(200, {
                    "service": SERVICE_NAME,
                    "version": SERVICE_VERSION,
                    "settings": settings,
                })
                return

            with MPD_WRITE_LOCK:
                if path == "/library/update":
                    if set(payload) - {"force"} or type(payload.get("force", False)) is not bool:
                        raise ApiError(400, "invalid_request", "Provide only optional boolean force")
                    result = LIBRARY_UPDATES.request(self._mpd(), payload.get("force", False))
                    self._json(200, {"service": SERVICE_NAME, "version": SERVICE_VERSION,
                                     "library": result})
                    return

                if path in {"/play", "/pause", "/stop", "/next", "/previous", "/seek",
                            "/shuffle", "/repeat", "/queue/clear", "/queue/replace", "/queue/reorder",
                            "/queue/play", "/radio/play", "/radio/resume-playlist",
                            "/inputs/play", "/inputs/resume-playlist"}:
                    # Readiness is monotonic for this process. A pending reset may
                    # not acknowledge a new queue/command and later erase it.
                    MPD_STARTUP.require_ready()
                mpd = self._mpd()

                def explicit_transport():
                    PASSIVE_SESSION_POLICY.explicit_transport(mpd)

                def manual_source_choice():
                    if PASSIVE_SESSION_POLICY.auto_cd is not None:
                        PASSIVE_SESSION_POLICY.auto_cd.manual_source_choice()

                def leave_radio():
                    manual_source_choice()
                    explicit_transport()
                    if RADIO.station is not None or RADIO.pending_station is not None:
                        RADIO.reconcile(mpd, mpd.state())
                    RADIO.release(mpd)

                if path in {"/radio/resume-playlist", "/inputs/resume-playlist"}:
                    if set(payload) != {"snapshotId"}:
                        raise ApiError(400, "invalid_request", "Provide only snapshotId")
                    snap = SNAPCAST_MONITOR.snapshot()
                    presence = CONTROLLERS.snapshot(snap)
                    hold = (PASSIVE_SESSION_POLICY.enabled and bool(snap.get("reachable"))
                            and presence["controllerCount"] > 0 and presence["audibleCount"] == 0)
                    def mark_retained_pause(state):
                        if state.get("transport") != "pause":
                            raise MpdError("MPD did not retain the restored playlist paused")
                        with PASSIVE_SESSION_POLICY._lock:
                            PASSIVE_SESSION_POLICY._auto_paused_state = PASSIVE_SESSION_POLICY._session_identity(state)

                    manual_source_choice()
                    RADIO.resume_playlist(mpd, payload["snapshotId"], explicit_transport,
                                          hold, mark_retained_pause
                                          if presence["unmutedControllerCount"] > 0 else None)
                    self._mpd_state_response()
                    return

                if path == "/inputs/play":
                    manual_source_choice()
                    explicit_transport()
                    RADIO.reconcile(mpd, mpd.state())
                    RADIO.select(mpd, selected_input)
                    self._mpd_state_response()
                    return

                if path == "/radio/play":
                    if set(payload) != {"stationId"}:
                        raise ApiError(400, "invalid_request", "Provide only stationId")
                    station = RADIO_STATIONS.get(payload["stationId"])
                    manual_source_choice()
                    explicit_transport()
                    RADIO.reconcile(mpd, mpd.state())
                    RADIO.select(mpd, station)
                    self._mpd_state_response()
                    return

                if RADIO.playlist_resume.status == "uncertain" and path in {
                        "/play", "/pause", "/stop", "/next", "/previous", "/seek",
                        "/shuffle", "/repeat", "/queue/reorder"}:
                    if path not in {"/pause", "/stop"}:
                        raise ApiError(409, "playlist_resume_uncertain", "Explicitly select a station or folder first")
                    explicit_transport()
                    mpd.command("stop" if path == "/stop" else "pause 1")
                    self._mpd_state_response()
                    return

                if path in {"/play", "/pause", "/stop", "/next", "/previous", "/seek",
                            "/shuffle", "/repeat", "/queue/reorder"}:
                    if RADIO.station is not None or RADIO.pending_station is not None:
                        RADIO.reconcile(mpd, mpd.state())
                    if RADIO.station is not None:
                        if RADIO.station.get("kind") == "cd":
                            if path not in {"/play", "/pause", "/stop", "/next", "/previous"}:
                                raise ApiError(409, "cd_operation_unsupported",
                                               "CD playback supports track selection, Play, Pause, Stop and Next/Previous")
                            explicit_transport()
                            if path in {"/next", "/previous"}:
                                if RADIO.empty_selection:
                                    raise ApiError(409, "cd_no_disc", "Insert a CD before skipping tracks")
                                # A live CD WAV can make native skip commands
                                # block on stream teardown. Native Previous on
                                # track 1 also tries to seek the nonseekable WAV.
                                # Restart track 1 with stop/play 0; use the same
                                # fast stream teardown for adjacent CD tracks.
                                # Preserve native last-track Next and paused/mode
                                # behavior.
                                state = mpd.state()
                                current = state.get("songPosition")
                                step = 1 if path == "/next" else -1
                                target = (max(0, current + step) if
                                          type(current) is int and current >= 0
                                          else None)
                                ordered = (state.get("random") is False
                                           and state.get("repeat") is False
                                           and state.get("consume") is False
                                           and state.get("singleMode") == "0")
                                if (state.get("transport") == "play" and ordered
                                        and target is not None
                                        and 0 <= target < state["queueLength"]):
                                    mpd.command("stop")
                                    mpd.command(f"play {target}")
                                    RADIO.song_id = mpd.state().get("songId")
                                    RADIO.intent, RADIO.status = "play", "playing"
                                    RADIO.auto_paused = False
                                    RADIO.error = None
                                else:
                                    mpd.command(path.lstrip("/"))
                            elif path == "/play":
                                RADIO.resume(mpd)
                            elif path == "/pause":
                                RADIO.pause(mpd)
                            else:
                                RADIO.stop(mpd)
                            self._mpd_state_response()
                            return
                        if path not in {"/play", "/pause", "/stop"}:
                            raise ApiError(409, "live_stream_operation",
                                           "Live radio supports Play, Pause/Stop, and station selection")
                        explicit_transport()
                        if path == "/play":
                            RADIO.resume(mpd)
                        elif path == "/pause":
                            RADIO.pause(mpd)
                        else:
                            RADIO.stop(mpd)
                        self._mpd_state_response()
                        return

                if path == "/queue/play":
                    if set(payload) != {"songId"} or type(payload["songId"]) is not int or payload["songId"] < 0:
                        raise ApiError(400, "invalid_request", "Provide a nonnegative songId")
                    if RADIO.playlist_resume.status == "uncertain":
                        raise ApiError(409, "playlist_resume_uncertain", "Select a station or folder first")
                    RADIO.reconcile(mpd, mpd.state())
                    if RADIO.station is not None:
                        raise ApiError(409, "live_stream_operation", "Select a folder to play library queue entries")
                    if not any(song.get("id") == payload["songId"] for song in mpd.queue()):
                        raise ApiError(409, "stale_queue", "Queue entry no longer exists; refresh the queue")
                    explicit_transport()
                    mpd.command(f"playid {payload['songId']}")
                    self._mpd_state_response()
                    return

                if path == "/queue/reorder":
                    if set(payload) != {"songIds", "queueVersion"}:
                        raise ApiError(400, "invalid_request", "Provide only songIds and queueVersion")
                    state = mpd.reorder_queue(payload["songIds"], payload["queueVersion"])
                    self._json(200, {"service": SERVICE_NAME, "version": SERVICE_VERSION, "mpd": state})
                    return

                if path == "/play":
                    with MPD_WRITE_LOCK:
                        explicit_transport()
                        mpd.command("play")
                    self._mpd_state_response()
                    return

                if path == "/pause":
                    with MPD_WRITE_LOCK:
                        explicit_transport()
                        mpd.command("pause 1")
                    self._mpd_state_response()
                    return

                if path == "/stop":
                    with MPD_WRITE_LOCK:
                        explicit_transport()
                        mpd.command("stop")
                    self._mpd_state_response()
                    return

                if path == "/next":
                    with MPD_WRITE_LOCK:
                        mpd.command("next")
                    self._mpd_state_response()
                    return

                if path == "/previous":
                    with MPD_WRITE_LOCK:
                        mpd.command("previous")
                    self._mpd_state_response()
                    return

                if path == "/seek":
                    seconds = payload.get("seconds")
                    if not isinstance(seconds, (int, float)) or isinstance(seconds, bool):
                        raise ApiError(400, "invalid_request", "seconds must be a number")
                    if not math.isfinite(seconds) or seconds < 0:
                        raise ApiError(400, "invalid_request", "seconds must be finite and nonnegative")
                    with MPD_WRITE_LOCK:
                        mpd.command(f"seekcur {float(seconds):.3f}")
                    self._mpd_state_response()
                    return

                if path == "/shuffle":
                    enabled = bool_field(payload, "enabled")
                    with MPD_WRITE_LOCK:
                        mpd.command(f"random {1 if enabled else 0}")
                    self._mpd_state_response()
                    return

                if path == "/repeat":
                    enabled = bool_field(payload, "enabled")
                    with MPD_WRITE_LOCK:
                        mpd.command(f"repeat {1 if enabled else 0}")
                    self._mpd_state_response()
                    return

                if path == "/queue/clear":
                    with MPD_WRITE_LOCK:
                        leave_radio()
                        mpd.command("clear")
                    self._mpd_state_response()
                    return

                if path == "/queue/replace":
                    tracks = payload.get("tracks")
                    if not isinstance(tracks, list) or not all(
                        isinstance(item, str) for item in tracks
                    ):
                        raise ApiError(
                            400, "invalid_request", "tracks must be an array of strings"
                        )

                    start_index = payload.get("startIndex", 0)
                    if not isinstance(start_index, int) or isinstance(start_index, bool):
                        raise ApiError(400, "invalid_request", "startIndex must be an integer")

                    play = payload.get("play", True)
                    if not isinstance(play, bool):
                        raise ApiError(400, "invalid_request", "play must be true or false")

                    position_seconds = payload.get("positionSeconds", 0.0)
                    if not isinstance(position_seconds, (int, float)) or isinstance(
                        position_seconds, bool
                    ):
                        raise ApiError(
                            400, "invalid_request", "positionSeconds must be a number"
                        )

                    state = mpd.replace_queue(
                        tracks=tracks,
                        start_index=start_index,
                        play=play,
                        position_seconds=float(position_seconds),
                        before_write=leave_radio,
                    )
                    self._json(
                        200,
                        {
                            "service": SERVICE_NAME,
                            "version": SERVICE_VERSION,
                            "mpd": state,
                            "source": RADIO.snapshot(state),
                        },
                    )
                    return

                self._json(
                    404,
                    {
                        "service": SERVICE_NAME,
                        "version": SERVICE_VERSION,
                        "error": "not_found",
                    },
                )
        except (ApiError, RadioError, SubwooferError) as exc:
            self._json(
                exc.status,
                {
                    "service": SERVICE_NAME,
                    "version": SERVICE_VERSION,
                    "error": exc.code,
                    "detail": exc.detail,
                },
            )
        except (OSError, MpdError) as exc:
            self._json(
                503,
                {
                    "service": SERVICE_NAME,
                    "version": SERVICE_VERSION,
                    "error": "mpd_unavailable",
                    "detail": str(exc),
                },
            )


def main() -> None:
    def stop_service(signum, frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop_service)
    SNAPCAST_MONITOR.start()
    PASSIVE_SESSION_POLICY.start()
    server = ThreadingHTTPServer((HTTP_BIND, HTTP_PORT), ApiHandler)
    print(
        f"{SERVICE_NAME} {SERVICE_VERSION} listening on "
        f"{HTTP_BIND}:{HTTP_PORT}; MPD={MPD_HOST}:{MPD_PORT}; "
        f"Snapserver={SNAPSERVER_HOST}:{SNAPSERVER_CONTROL_PORT}"
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        PASSIVE_SESSION_POLICY._stop.set()
        SNAPCAST_MONITOR._stop.set()
        for worker in (PASSIVE_SESSION_POLICY._thread, SNAPCAST_MONITOR._thread):
            if worker is not None:
                worker.join(timeout=5)
        server.server_close()
        # Don't block process exit if a tick is stuck inside MPD. A free lock
        # (the normal case after the worker joins) flushes immediately.
        if MPD_WRITE_LOCK.acquire(timeout=2):
            try:
                RADIO.listening.suspend(flush=True)
                RADIO.history.flush()
            finally:
                MPD_WRITE_LOCK.release()


if __name__ == "__main__":
    main()
