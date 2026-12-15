#!/usr/bin/env python3
"""Small, dependency-free JSON-RPC MCP server for snapshot.debian.org metadata."""

from __future__ import annotations

import datetime as _dt
import email.utils
import json
import logging
import math
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from typing import Any, Callable


VERSION = "0.1.0"
REPOSITORY_URL = "https://github.com/notesfromjuniper/debian-snapshot-mcp"
BASE_URL = "https://snapshot.debian.org"
USER_AGENT = f"debian-snapshot-mcp/{VERSION} (+{REPOSITORY_URL})"
SUPPORTED_PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
MAX_ITEMS = 200
MAX_NAME_LENGTH = 100
MAX_CACHE_ENTRIES = 512
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
MAX_LINE_BYTES = 1024 * 1024
MAX_TIMESTAMP_FIELD_LENGTH = 64
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9+.-]+$")
VERSION_RE = re.compile(r"^(?!\.\.?$)[A-Za-z0-9.+~:-]+$")
HASH_RE = re.compile(r"^[0-9a-f]{40}$")
SUITE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9+.-]*$")
TIMESTAMP_RE = re.compile(r"^\d{8}T\d{6}Z$")
ARCHIVE_RE = re.compile(r"^[a-z0-9][a-z0-9.+-]*$")
# Redirects may only land on the endpoint shapes this server itself requests (README: never allfiles/binfiles).
# Either slash form is accepted; the check runs on the raw and on the percent-decoded path, so %2F cannot add a segment.
REDIRECT_PATH_RE = re.compile(r"^/mr/(?:timestamp|binary/[^/]+|package/[^/]+|package/[^/]+/[^/]+/(?:binpackages|srcfiles)|file/[0-9a-fA-F]{40}/info)/?$")

log = logging.getLogger("debian_snapshot_mcp")


class SnapshotError(Exception):
    """A user-facing, safe tool failure."""


class RPCInvalidParams(Exception):
    """A JSON-RPC request has invalid method parameters."""


@dataclass(frozen=True)
class FetchResponse:
    status: int
    headers: dict[str, str]
    body: str


class _AllowedRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parsed = urllib.parse.urlsplit(newurl)
        try:
            port = parsed.port
        except ValueError as exc:
            raise SnapshotError("snapshot.debian.org redirect was not allowed") from exc
        if (parsed.scheme != "https" or parsed.hostname != "snapshot.debian.org"
                or port not in (None, 443) or not REDIRECT_PATH_RE.fullmatch(parsed.path)
                or not REDIRECT_PATH_RE.fullmatch(urllib.parse.unquote(parsed.path))
                or any(seg in (".", "..") for seg in urllib.parse.unquote(parsed.path).split("/"))
                or parsed.query or parsed.fragment):
            raise SnapshotError("snapshot.debian.org redirect was not allowed")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _default_fetch(url: str, timeout: float = 20.0) -> FetchResponse:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    try:
        opener = urllib.request.build_opener(_AllowedRedirectHandler)
        with opener.open(request, timeout=timeout) as response:
            body = response.read(MAX_RESPONSE_BYTES + 1)
            if len(body) > MAX_RESPONSE_BYTES:
                raise SnapshotError("snapshot.debian.org response body is too large")
            return FetchResponse(response.status, dict(response.headers.items()), body.decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        body = exc.read(MAX_RESPONSE_BYTES + 1)
        if len(body) > MAX_RESPONSE_BYTES:
            raise SnapshotError("snapshot.debian.org response body is too large")
        return FetchResponse(exc.code, dict(exc.headers.items()), body.decode("utf-8", "replace"))
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise SnapshotError("snapshot.debian.org request failed") from exc


def _header(headers: dict[str, str], name: str) -> str | None:
    wanted = name.lower()
    return next((value for key, value in headers.items() if key.lower() == wanted), None)


def _segment(value: str) -> str:
    return urllib.parse.quote(value, safe="")


def _bounded(items: list[Any]) -> dict[str, Any]:
    return {"items": items[:MAX_ITEMS], "count": len(items), "truncated": len(items) > MAX_ITEMS}


def _parse_date(value: str) -> _dt.datetime:
    if not isinstance(value, str) or not value or len(value) > MAX_TIMESTAMP_FIELD_LENGTH:
        raise SnapshotError("date must be an ISO 8601 date or date-time")
    try:
        parsed = _dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise SnapshotError("date must be an ISO 8601 date or date-time") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=_dt.timezone.utc)
    return parsed.astimezone(_dt.timezone.utc)


def _snapshot_date(value: str) -> _dt.datetime:
    if not isinstance(value, str) or not TIMESTAMP_RE.fullmatch(value):
        raise SnapshotError("snapshot.debian.org returned an unexpected response")
    return _dt.datetime.strptime(value, "%Y%m%dT%H%M%SZ").replace(tzinfo=_dt.timezone.utc)


class SnapshotService:
    def __init__(self, fetch: Callable[[str], FetchResponse] | None = None, *, base_url: str = BASE_URL,
                 clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep):
        self.fetch = fetch or (lambda path: _default_fetch(base_url.rstrip("/") + path))
        self.base_url = base_url.rstrip("/")
        self.clock = clock
        self.sleep = sleep
        self._cache: dict[str, tuple[float, Any]] = {}
        self._request_lock = threading.Lock()

    def _get_json(self, path: str, ttl: float, result_kind: str = "list") -> dict[str, Any]:
        cached = self._cache.get(path)
        now = self.clock()
        if cached and now - cached[0] < ttl:
            return cached[1]
        with self._request_lock:
            cached = self._cache.get(path)
            now = self.clock()
            if cached and now - cached[0] < ttl:
                return cached[1]
            response = self.fetch(path)
            if response.status in (429, 503):
                delay = 1.0
                retry_after = _header(response.headers, "Retry-After")
                if retry_after:
                    try:
                        delay = max(0.0, float(retry_after))
                    except ValueError:
                        try:
                            retry_at = email.utils.parsedate_to_datetime(retry_after).timestamp()
                            delay = max(0.0, retry_at - time.time())
                        except (TypeError, ValueError, OverflowError):
                            pass
                if delay > 20.0:
                    shown = int(delay) if delay.is_integer() else delay
                    raise SnapshotError(f"snapshot.debian.org asked us to wait {shown} seconds; try again later")
                self.sleep(delay)
                response = self.fetch(path)
                if response.status in (429, 503):
                    raise SnapshotError("snapshot.debian.org is temporarily unavailable after one retry")
            if response.status == 404:
                raise SnapshotError("not found on snapshot.debian.org")
            if response.status < 200 or response.status >= 300:
                raise SnapshotError("snapshot.debian.org returned an error")
            if len(response.body.encode("utf-8")) > MAX_RESPONSE_BYTES:
                raise SnapshotError("snapshot.debian.org response body is too large")
            try:
                data = json.loads(response.body, parse_float=_reject_float, parse_constant=_reject_constant)
            except RecursionError as exc:
                raise SnapshotError("snapshot.debian.org returned a response we could not read") from exc
            except json.JSONDecodeError as exc:
                raise SnapshotError("snapshot.debian.org returned invalid metadata") from exc
            except (TypeError, ValueError) as exc:
                raise SnapshotError("snapshot.debian.org returned an unexpected response") from exc
            if not isinstance(data, dict):
                raise SnapshotError("snapshot.debian.org returned an unexpected response")
            result = data.get("result")
            if result_kind == "list":
                valid = isinstance(result, list)
            else:
                valid = isinstance(result, dict)
                if valid:
                    for archive, items in result.items():
                        if not isinstance(archive, str) or not ARCHIVE_RE.fullmatch(archive):
                            valid = False
                            break
                        if not isinstance(items, list):
                            valid = False
                            break
                        try:
                            for item in items:
                                _snapshot_date(item)
                        except (SnapshotError, ValueError):
                            valid = False
                            break
            if not valid:
                raise SnapshotError("snapshot.debian.org returned an unexpected response")
            if path not in self._cache and len(self._cache) >= MAX_CACHE_ENTRIES:
                oldest = next(iter(self._cache))
                del self._cache[oldest]
            self._cache[path] = (self.clock(), data)
            return data

    def list_source_versions(self, package: str) -> dict[str, Any]:
        _validate_name(package, "package")
        return _bounded(self._get_json(f"/mr/package/{_segment(package)}/", 3600)["result"])

    def list_binary_versions(self, binary: str) -> dict[str, Any]:
        _validate_name(binary, "binary")
        return _bounded(self._get_json(f"/mr/binary/{_segment(binary)}/", 3600)["result"])

    def list_binaries_for_source(self, package: str, version: str) -> dict[str, Any]:
        _validate_name(package, "package"); _validate_version(version)
        result = self._get_json(f"/mr/package/{_segment(package)}/{_segment(version)}/binpackages", 3600)["result"]
        return _bounded(result)

    def list_source_files(self, package: str, version: str) -> dict[str, Any]:
        _validate_name(package, "package"); _validate_version(version)
        result = self._get_json(f"/mr/package/{_segment(package)}/{_segment(version)}/srcfiles", 3600)["result"]
        return _bounded(result)

    def file_info(self, file_hash: str) -> dict[str, Any]:
        if not isinstance(file_hash, str):
            raise SnapshotError("hash must be 40 lowercase hexadecimal characters")
        file_hash = file_hash.lower()
        if not HASH_RE.fullmatch(file_hash):
            raise SnapshotError("hash must be 40 lowercase hexadecimal characters")
        result = self._get_json(f"/mr/file/{file_hash}/info", 3600)["result"]
        return _bounded(result)

    def find_snapshot(self, archive: str, date: str, direction: str = "before", suite: str | None = None) -> dict[str, Any]:
        if (not isinstance(archive, str) or len(archive) > MAX_TIMESTAMP_FIELD_LENGTH
                or not ARCHIVE_RE.fullmatch(archive)):
            raise SnapshotError(f"archive must match {ARCHIVE_RE.pattern} (at most {MAX_TIMESTAMP_FIELD_LENGTH} characters)")
        target = _parse_date(date)
        if direction not in ("before", "after"):
            raise SnapshotError("direction must be 'before' or 'after'")
        if suite is not None and (not isinstance(suite, str) or len(suite) > MAX_TIMESTAMP_FIELD_LENGTH or not SUITE_RE.fullmatch(suite)):
            raise SnapshotError("suite must be a safe Debian suite name")
        data = self._get_json("/mr/timestamp/", 21600, "timestamp")["result"]
        if archive not in data:
            raise SnapshotError("archive must be one of the timestamp API archive names")
        timestamps = data[archive]
        pairs = sorted((_snapshot_date(item), item) for item in timestamps)
        keys = [item[0] for item in pairs]
        index = bisect_right(keys, target) - 1 if direction == "before" else bisect_left(keys, target)
        timestamp = pairs[index][1] if 0 <= index < len(pairs) else None
        result: dict[str, Any] = {"archive": archive, "date": date, "direction": direction, "timestamp": timestamp}
        if timestamp:
            base = f"https://snapshot.debian.org/archive/{_segment(archive)}/{_segment(timestamp)}/"
            result["url"] = base
            if suite is not None:
                result["apt_line"] = f"deb [check-valid-until=no] {base} {suite} main"
        return result

    def handle_line(self, line: str) -> dict[str, Any] | None:
        try:
            request = json.loads(line, parse_float=_reject_float, parse_constant=_reject_constant)
        except (json.JSONDecodeError, RecursionError, ValueError):
            return {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
        if isinstance(request, dict) and "id" not in request:
            return None
        if not isinstance(request, dict) or request.get("jsonrpc") != "2.0" or "method" not in request:
            return {"jsonrpc": "2.0", "id": request.get("id") if isinstance(request, dict) else None,
                    "error": {"code": -32600, "message": "Invalid Request"}}
        method = request["method"]
        request_id = request.get("id")
        if request_id is None:
            return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}
        if method not in {"initialize", "ping", "tools/list", "tools/call"}:
            return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32601, "message": "Method not found"}}
        try:
            raw_params = request.get("params", {})
            if not isinstance(raw_params, dict):
                raise RPCInvalidParams("Invalid params")
            result = self._rpc_method(method, raw_params)
            return {"jsonrpc": "2.0", "id": request_id, "result": result}
        except RPCInvalidParams as exc:
            return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32602, "message": str(exc)}}
        except SnapshotError as exc:
            if method == "tools/call":
                return {"jsonrpc": "2.0", "id": request_id, "result": {"isError": True, "content": [{"type": "text", "text": str(exc)}]}}
            return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32602, "message": str(exc)}}
        except (KeyError, TypeError, ValueError) as exc:
            log.debug("invalid request: %s", exc)
            if method == "tools/call":
                return {"jsonrpc": "2.0", "id": request_id, "result": {"isError": True, "content": [{"type": "text", "text": "Invalid tool arguments"}]}}
            return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32602, "message": "Invalid params"}}

    def _rpc_method(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if method == "initialize":
            requested = params.get("protocolVersion")
            version = requested if requested in SUPPORTED_PROTOCOL_VERSIONS else SUPPORTED_PROTOCOL_VERSIONS[0]
            return {"protocolVersion": version, "serverInfo": {"name": "debian-snapshot-mcp", "version": VERSION}, "capabilities": {"tools": {}}}
        if method == "ping":
            return {}
        if method == "tools/list":
            return {"tools": TOOL_DEFINITIONS}
        if method == "tools/call":
            name = params.get("name")
            args = params.get("arguments", {})
            if not isinstance(args, dict):
                return {"isError": True, "content": [{"type": "text", "text": "Invalid tool arguments"}]}
            if name not in TOOL_HANDLERS:
                raise RPCInvalidParams("Unknown tool")
            return {"isError": False, "content": [{"type": "text", "text": json.dumps(TOOL_HANDLERS[name](self, args), sort_keys=True)}]}
        raise SnapshotError("Method not found")


def _validate_name(value: Any, label: str) -> None:
    if not isinstance(value, str) or len(value) > MAX_NAME_LENGTH or not NAME_RE.fullmatch(value):
        raise SnapshotError(f"{label} must match ^[a-z0-9][a-z0-9+.-]+$ and be at most {MAX_NAME_LENGTH} characters")


def _validate_version(value: Any) -> None:
    if not isinstance(value, str) or len(value) > 128 or not VERSION_RE.fullmatch(value):
        raise SnapshotError("version must match the allowed Debian version format and be at most 128 characters")


def _reject_constant(value: str) -> None:
    raise ValueError(f"invalid JSON constant: {value}")


def _reject_float(value: str) -> float:
    parsed = float(value)
    if not math.isfinite(parsed):
        raise ValueError(f"non-finite JSON number: {value}")
    return parsed


def _args(args: dict[str, Any], *names: str) -> list[Any]:
    return [args[name] for name in names]


def _call_list_source_versions(s: SnapshotService, a: dict[str, Any]): return s.list_source_versions(*_args(a, "package"))
def _call_list_binary_versions(s: SnapshotService, a: dict[str, Any]): return s.list_binary_versions(*_args(a, "binary"))
def _call_list_binaries(s: SnapshotService, a: dict[str, Any]): return s.list_binaries_for_source(*_args(a, "package", "version"))
def _call_list_files(s: SnapshotService, a: dict[str, Any]): return s.list_source_files(*_args(a, "package", "version"))
def _call_file_info(s: SnapshotService, a: dict[str, Any]): return s.file_info(*_args(a, "hash"))
def _call_find(s: SnapshotService, a: dict[str, Any]): return s.find_snapshot(a["archive"], a["date"], a.get("direction", "before"), a.get("suite"))


def _schema(properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {"type": "object", "properties": properties, "required": required, "additionalProperties": False}


TOOL_DEFINITIONS = [
    {"name": "list_source_versions", "description": "List versions recorded for a Debian source package.", "inputSchema": _schema({"package": {"type": "string", "pattern": NAME_RE.pattern, "maxLength": MAX_NAME_LENGTH}}, ["package"])},
    {"name": "list_binary_versions", "description": "List binary versions and their source packages.", "inputSchema": _schema({"binary": {"type": "string", "pattern": NAME_RE.pattern, "maxLength": MAX_NAME_LENGTH}}, ["binary"])},
    {"name": "list_binaries_for_source", "description": "List binaries built by one source package version.", "inputSchema": _schema({"package": {"type": "string", "pattern": NAME_RE.pattern, "maxLength": MAX_NAME_LENGTH}, "version": {"type": "string", "pattern": VERSION_RE.pattern, "maxLength": 128}}, ["package", "version"])},
    {"name": "list_source_files", "description": "List file hashes associated with a source package version.", "inputSchema": _schema({"package": {"type": "string", "pattern": NAME_RE.pattern, "maxLength": MAX_NAME_LENGTH}, "version": {"type": "string", "pattern": VERSION_RE.pattern, "maxLength": 128}}, ["package", "version"])},
    {"name": "file_info", "description": "Find metadata locations where a file hash was seen.", "inputSchema": _schema({"hash": {"type": "string", "pattern": "^[0-9A-Fa-f]{40}$"}}, ["hash"])},
    {"name": "find_snapshot", "description": "Find the last Debian archive snapshot at or before an ISO 8601 date or date-time (direction before, the default), or the first one at or after it (direction after), and optionally make an apt line.", "inputSchema": _schema({"archive": {"type": "string", "pattern": ARCHIVE_RE.pattern, "maxLength": MAX_TIMESTAMP_FIELD_LENGTH}, "date": {"type": "string", "description": "An ISO 8601 date or date-time.", "maxLength": MAX_TIMESTAMP_FIELD_LENGTH}, "direction": {"type": "string", "enum": ["before", "after"], "default": "before"}, "suite": {"type": "string", "pattern": SUITE_RE.pattern, "maxLength": MAX_TIMESTAMP_FIELD_LENGTH}}, ["archive", "date"])},
]
TOOL_HANDLERS = {"list_source_versions": _call_list_source_versions, "list_binary_versions": _call_list_binary_versions, "list_binaries_for_source": _call_list_binaries, "list_source_files": _call_list_files, "file_info": _call_file_info, "find_snapshot": _call_find}


def main() -> None:
    logging.basicConfig(stream=sys.stderr, level=logging.WARNING, format="%(levelname)s %(message)s")
    service = SnapshotService()
    while True:
        raw_line = sys.stdin.buffer.readline(MAX_LINE_BYTES + 1)
        if not raw_line:
            break
        if len(raw_line) > MAX_LINE_BYTES:
            while not raw_line.endswith(b"\n"):
                raw_line = sys.stdin.buffer.readline(MAX_LINE_BYTES + 1)
                if not raw_line:
                    break
            reply = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
            sys.stdout.write(json.dumps(reply, separators=(",", ":"), allow_nan=False) + "\n")
            sys.stdout.flush()
            continue
        line = raw_line.decode("utf-8", "replace")
        if not line.strip():
            continue
        try:
            reply = service.handle_line(line)
        except Exception as exc:
            log.exception("unhandled request exception: %s", exc)
            reply = {"jsonrpc": "2.0", "id": None, "error": {"code": -32603, "message": "Internal error"}}
        if reply is not None:
            try:
                encoded = json.dumps(reply, separators=(",", ":"), allow_nan=False)
            except ValueError:
                encoded = json.dumps({"jsonrpc": "2.0", "id": None, "error": {"code": -32603, "message": "Internal error"}}, separators=(",", ":"))
            sys.stdout.write(encoded + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
