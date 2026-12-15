import json
import os
import pathlib
import subprocess
import unittest
from datetime import datetime, timezone

from server import (
    FetchResponse,
    _AllowedRedirectHandler,
    SnapshotError,
    SnapshotService,
    SUPPORTED_PROTOCOL_VERSIONS,
)


ROOT = pathlib.Path(__file__).parents[1]
FIXTURES = ROOT / "tests" / "fixtures"


def fixture(name):
    return (FIXTURES / name).read_text()


class FixtureFetcher:
    def __init__(self, mapping):
        self.mapping = mapping
        self.calls = []

    def __call__(self, path):
        self.calls.append(path)
        value = self.mapping[path]
        if isinstance(value, list):
            value = value.pop(0)
        return value


def ok(name):
    return FetchResponse(200, {}, fixture(name))


class ServiceTests(unittest.TestCase):
    def test_overflowed_ids_are_parse_errors_and_stdio_survives(self):
        lines = b"\n".join([
            b'{"jsonrpc":"2.0","id":1e309,"method":"ping"}',
            b'{"jsonrpc":"2.0","id":-1e309,"method":"ping"}',
            b'{"jsonrpc":"2.0","id":[1e309],"method":"ping"}',
            b'{"jsonrpc":"2.0","id":9,"method":"ping"}',
        ]) + b"\n"
        completed = subprocess.run(["python3", str(ROOT / "server.py")], input=lines, capture_output=True, check=True)
        replies = [json.loads(line) for line in completed.stdout.splitlines()]
        self.assertEqual([-32700, -32700, -32700], [reply["error"]["code"] for reply in replies[:3]])
        self.assertEqual(9, replies[3]["id"])
        self.assertEqual(b"", completed.stderr)

    def test_redirects_require_default_snapshot_host_and_mr_path(self):
        import urllib.request
        handler = _AllowedRedirectHandler()
        request = urllib.request.Request("https://snapshot.debian.org/mr/binary/bash/")
        allowed = handler.redirect_request(request, None, 302, "Found", {}, "https://snapshot.debian.org/mr/binary/bash/")
        self.assertIsNotNone(allowed)
        for url in ("https://snapshot.debian.org/mr/timestamp/", "https://snapshot.debian.org/mr/package/bash/",
                    "https://snapshot.debian.org/mr/package/bash/5.2%2B1/binpackages",
                    "https://snapshot.debian.org/mr/package/bash/5.2%2B1/srcfiles",
                    "https://snapshot.debian.org/mr/file/" + "a" * 40 + "/info"):
            self.assertIsNotNone(handler.redirect_request(request, None, 302, "Found", {}, url))
        # review5 #1/#3: the other slash form of each endpoint, percent-encoded versions, and an uppercase hash are followed
        for url in ("https://snapshot.debian.org/mr/timestamp", "https://snapshot.debian.org/mr/binary/bash",
                    "https://snapshot.debian.org/mr/package/hello",
                    "https://snapshot.debian.org/mr/package/hello/1%3A2.3-4~bpo/binpackages/",
                    "https://snapshot.debian.org/mr/package/hello/1%3a2.3-4%7ebpo/srcfiles/",
                    "https://snapshot.debian.org/mr/file/" + "A" * 40 + "/info/"):
            self.assertIsNotNone(handler.redirect_request(request, None, 302, "Found", {}, url))
        for url in (
            "https://snapshot.debian.org/file/abcd",
            "https://snapshot.debian.org/archive/debian/20200101T000000Z/",
            "https://snapshot.debian.org:4443/mr/binary/bash/",
            "https://snapshot.debian.org/mr/../file/abcd",
            "https://snapshot.debian.org/mr/%2e%2e/file/abcd",
            "https://snapshot.debian.org/mr/./binary/bash/",
            "https://snapshot.debian.org/mr/package/bash/1.0/allfiles",
            "https://snapshot.debian.org/mr/package/bash/1.0/binfiles/bash/1.0",
            "https://snapshot.debian.org/mr/binary/bash/1.0/binfiles",
            "https://snapshot.debian.org/mr/package/",
            # review5 #2: an encoded slash must not smuggle in allfiles/binfiles
            "https://snapshot.debian.org/mr/package/bash%2F1.0%2Fallfiles/",
            "https://snapshot.debian.org/mr/package/bash%2f1.0%2fallfiles/",
            "https://snapshot.debian.org/mr/binary/bash%2F1.0%2Fbinfiles/",
            "https://snapshot.debian.org/mr/package/bash%2F1.0%2Fbinfiles%2Fbash%2F1.0/",
        ):
            with self.assertRaises(SnapshotError):
                handler.redirect_request(request, None, 302, "Found", {}, url)

    def test_nonfinite_upstream_json_is_an_uncached_tool_error(self):
        for body in ('{"result": [NaN]}', '{"result": [1e309]}'):
            fetch = FixtureFetcher({"/mr/binary/bash/": FetchResponse(200, {}, body)})
            service = SnapshotService(fetch=fetch)
            with self.assertRaisesRegex(SnapshotError, "unexpected response"):
                service.list_binary_versions("bash")
            with self.assertRaisesRegex(SnapshotError, "unexpected response"):
                service.list_binary_versions("bash")
            self.assertEqual(2, len(fetch.calls))
            self.assertEqual({}, service._cache)

    def test_invalid_archive_keys_are_rejected_before_apt_line(self):
        for bad in ("..", "debian/../../file"):
            body = json.dumps({"result": {"debian": ["20200101T000000Z"], bad: ["20200101T000000Z"]}})
            fetch = FixtureFetcher({"/mr/timestamp/": FetchResponse(200, {}, body)})
            service = SnapshotService(fetch=fetch)
            with self.assertRaisesRegex(SnapshotError, "unexpected response"):
                service.find_snapshot("debian", "2020-06-01", suite="sid")
            self.assertEqual(1, len(fetch.calls))
            self.assertEqual({}, service._cache)

    def test_bad_archive_name_is_a_local_error_without_fetch(self):
        fetch = FixtureFetcher({"/mr/timestamp/": ok("timestamp-trimmed.json")})
        service = SnapshotService(fetch=fetch)
        for archive in ("..", ".", "Debian", "a" * 65, 7):
            with self.assertRaisesRegex(SnapshotError, "^archive must match"):
                service.find_snapshot(archive, "2020-06-01", suite="sid")
        self.assertEqual(0, len(fetch.calls))

    def test_find_snapshot_schema_publishes_archive_pattern(self):
        from server import ARCHIVE_RE, MAX_TIMESTAMP_FIELD_LENGTH
        tool = next(item for item in SnapshotService(fetch=FixtureFetcher({}))._rpc_method("tools/list", {})["tools"] if item["name"] == "find_snapshot")
        archive = tool["inputSchema"]["properties"]["archive"]
        self.assertEqual(ARCHIVE_RE.pattern, archive["pattern"])
        self.assertEqual(MAX_TIMESTAMP_FIELD_LENGTH, archive["maxLength"])

    def test_find_snapshot_description_matches_the_default_choice(self):
        body = json.dumps({"result": {"debian": ["20200101T000000Z", "20200101T120000Z"]}})
        service = SnapshotService(fetch=FixtureFetcher({"/mr/timestamp/": FetchResponse(200, {}, body)}))
        # 11:00Z is closer to the 12:00Z snapshot, but the default is the last one at or before the date.
        self.assertEqual("20200101T000000Z", service.find_snapshot("debian", "2020-01-01T11:00:00Z")["timestamp"])
        self.assertEqual("20200101T120000Z", service.find_snapshot("debian", "2020-01-01T11:00:00Z", "after")["timestamp"])
        tool = next(item for item in service._rpc_method("tools/list", {})["tools"] if item["name"] == "find_snapshot")
        self.assertNotIn("nearest", tool["description"])
        self.assertIn("at or before", tool["description"])
        self.assertIn("at or after", tool["description"])

    def test_find_snapshot_schema_describes_date_or_datetime(self):
        tool = next(item for item in SnapshotService(fetch=FixtureFetcher({}))._rpc_method("tools/list", {})["tools"] if item["name"] == "find_snapshot")
        date = tool["inputSchema"]["properties"]["date"]
        self.assertNotIn("format", date)
        self.assertIn("date", date["description"])
        self.assertIn("date-time", date["description"])

    def test_dot_versions_are_rejected_before_fetch(self):
        fetch = FixtureFetcher({})
        service = SnapshotService(fetch=fetch)
        for method in (service.list_binaries_for_source, service.list_source_files):
            for version in (".", ".."):
                with self.assertRaises(SnapshotError):
                    method("hello", version)
        self.assertEqual([], fetch.calls)

    def test_limits_are_published_and_checked_before_transforms(self):
        fetch = FixtureFetcher({"/mr/timestamp/": ok("timestamp-trimmed.json")})
        service = SnapshotService(fetch=fetch)
        huge = "Z" * 65
        for args in (("debian", huge), (huge, "2026-12-14")):
            with self.assertRaises(SnapshotError):
                service.find_snapshot(*args)
        with self.assertRaises(SnapshotError):
            service.find_snapshot("debian", "2026-12-14", suite=huge)
        tools = service._rpc_method("tools/list", {})["tools"]
        find = next(tool for tool in tools if tool["name"] == "find_snapshot")
        for name in ("archive", "date", "suite"):
            self.assertEqual(64, find["inputSchema"]["properties"][name]["maxLength"])

    def test_deep_response_is_safe_tool_error_and_not_cached(self):
        nested = "{}"
        for _ in range(10000):
            nested = '{"a":' + nested + "}"
        fetch = FixtureFetcher({"/mr/binary/bash/": FetchResponse(200, {}, nested)})
        service = SnapshotService(fetch=fetch)
        reply = service.handle_line(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "list_binary_versions", "arguments": {"binary": "bash"}}}))
        self.assertEqual("snapshot.debian.org returned a response we could not read", reply["result"]["content"][0]["text"])
        self.assertEqual({}, service._cache)

    def test_noncanonical_timestamps_are_rejected_and_not_cached(self):
        bad = FetchResponse(200, {}, json.dumps({"result": {"debian": ["9990101T000000Z"]}}))
        fetch = FixtureFetcher({"/mr/timestamp/": bad})
        service = SnapshotService(fetch=fetch)
        with self.assertRaisesRegex(SnapshotError, "unexpected response"):
            service.find_snapshot("debian", "9990-06-01T00:00:00Z")
        with self.assertRaisesRegex(SnapshotError, "unexpected response"):
            service.find_snapshot("debian", "9990-06-01T00:00:00Z")
        self.assertEqual(2, len(fetch.calls))

    def test_impossible_timestamps_are_rejected_and_not_cached(self):
        bad = FetchResponse(200, {}, json.dumps({"result": {"debian": ["20209999T000000Z"]}}))
        fetch = FixtureFetcher({"/mr/timestamp/": bad})
        service = SnapshotService(fetch=fetch)
        with self.assertRaisesRegex(SnapshotError, "unexpected response"):
            service.find_snapshot("debian", "2020-01-01T00:00:00Z")

    def test_timestamp_sort_uses_parsed_time(self):
        body = {"result": {"debian": ["20200102T000000Z", "20200101T000000Z"]}}
        service = SnapshotService(fetch=FixtureFetcher({"/mr/timestamp/": FetchResponse(200, {}, json.dumps(body))}))
        result = service.find_snapshot("debian", "2020-01-01T12:00:00Z")
        self.assertEqual("20200101T000000Z", result["timestamp"])

    def test_bad_list_metadata_is_unexpected_response(self):
        fetch = FixtureFetcher({"/mr/binary/bash/": FetchResponse(200, {}, '{"result": {}}')})
        service = SnapshotService(fetch=fetch)
        with self.assertRaisesRegex(SnapshotError, "unexpected response"):
            service.list_binary_versions("bash")

    def test_uppercase_hash_is_normalized(self):
        digest = "150fa095e2efac0f70413d0e5e203e58ace5f3ec"
        fetch = FixtureFetcher({f"/mr/file/{digest}/info": ok("file-info.json")})
        service = SnapshotService(fetch=fetch)
        service.file_info(digest.upper())
        self.assertEqual(f"/mr/file/{digest}/info", fetch.calls[0])

    def test_redirects_are_limited_to_snapshot_https(self):
        handler = _AllowedRedirectHandler()
        request = __import__("urllib.request", fromlist=["Request"]).Request("https://snapshot.debian.org/mr/binary/bash/")
        with self.assertRaises(SnapshotError):
            handler.redirect_request(request, None, 302, "Found", {}, "https://example.com/elsewhere")

    def test_nan_ids_are_rejected_and_replies_are_strict_json(self):
        service = SnapshotService(fetch=FixtureFetcher({}))
        self.assertEqual(-32700, service.handle_line('{"jsonrpc":"2.0","id":NaN,"method":"ping"}')["error"]["code"])

    def test_overlong_line_is_discarded_and_server_continues(self):
        payload = b"{" + b"x" * (1024 * 1024) + b"}\n" + json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"}).encode() + b"\n"
        completed = subprocess.run(["python3", str(ROOT / "server.py")], input=payload, capture_output=True, check=True)
        replies = [json.loads(line) for line in completed.stdout.splitlines()]
        self.assertEqual(-32700, replies[0]["error"]["code"])
        self.assertEqual(2, replies[1]["id"])

    def test_fixture_tools_and_epoch_path_encoding(self):
        fetch = FixtureFetcher({
            "/mr/package/hello/1%3A2.3-4/binpackages": ok("binpackages-hello.json"),
            "/mr/package/hello/2.12.3-1/srcfiles": ok("srcfiles-hello.json"),
            "/mr/file/150fa095e2efac0f70413d0e5e203e58ace5f3ec/info": ok("file-info.json"),
        })
        service = SnapshotService(fetch=fetch, base_url="https://example.test")
        self.assertEqual(2, service.list_binaries_for_source("hello", "1:2.3-4")["count"])
        self.assertEqual(4, service.list_source_files("hello", "2.12.3-1")["count"])
        self.assertEqual(2, service.file_info("150fa095e2efac0f70413d0e5e203e58ace5f3ec")["count"])
        self.assertIn("1%3A2.3-4", fetch.calls[0])

    def test_validation_happens_before_fetch(self):
        fetch = FixtureFetcher({})
        service = SnapshotService(fetch=fetch)
        for value in ("../", "hello world", "%2e"):
            with self.assertRaises(SnapshotError):
                service.list_source_versions(value)
        self.assertEqual([], fetch.calls)

    def test_retry_once_and_failure(self):
        transient = FetchResponse(503, {}, "busy")
        fetch = FixtureFetcher({"/mr/binary/bash/": [transient, ok("binary-bash.json")]})
        service = SnapshotService(fetch=fetch, sleep=lambda _: None)
        self.assertEqual(202, service.list_binary_versions("bash")["count"])
        self.assertEqual(2, len(fetch.calls))

        fetch = FixtureFetcher({"/mr/binary/bash/": [transient, transient]})
        service = SnapshotService(fetch=fetch, sleep=lambda _: None)
        with self.assertRaises(SnapshotError):
            service.list_binary_versions("bash")

    def test_not_found_is_safe_and_unknown_method_is_rpc_error(self):
        fetch = FixtureFetcher({"/mr/package/missing/": FetchResponse(404, {}, fixture("notfound.json"))})
        service = SnapshotService(fetch=fetch)
        result = service.handle_line(json.dumps({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "list_source_versions", "arguments": {"package": "missing"}}}))
        self.assertTrue(result["result"]["isError"])
        self.assertEqual("not found on snapshot.debian.org", result["result"]["content"][0]["text"])
        unknown = service.handle_line(json.dumps({"jsonrpc": "2.0", "id": 5, "method": "what_is_this"}))
        self.assertEqual(-32601, unknown["error"]["code"])

    def test_bounds_and_snapshot_edges(self):
        fetch = FixtureFetcher({"/mr/binary/bash/": ok("binary-bash.json"), "/mr/timestamp/": ok("timestamp-trimmed.json")})
        service = SnapshotService(fetch=fetch)
        result = service.list_binary_versions("bash")
        self.assertTrue(result["truncated"])
        self.assertEqual(202, result["count"])
        before = service.find_snapshot("debian", "2000-01-01T00:00:00Z")
        after = service.find_snapshot("debian", "2030-01-01T00:00:00Z", "after")
        self.assertIsNone(before["timestamp"])
        self.assertIsNone(after["timestamp"])

    def test_rpc_protocol_and_errors(self):
        fetch = FixtureFetcher({"/mr/timestamp/": ok("timestamp-trimmed.json"), "/mr/binary/bash/": ok("binary-bash.json")})
        service = SnapshotService(fetch=fetch)
        reply = service.handle_line(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": SUPPORTED_PROTOCOL_VERSIONS[0]}}))
        self.assertEqual(SUPPORTED_PROTOCOL_VERSIONS[0], reply["result"]["protocolVersion"])
        tools = service.handle_line(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}))
        self.assertEqual(6, len(tools["result"]["tools"]))
        call = service.handle_line(json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "find_snapshot", "arguments": {"archive": "debian", "date": "2026-12-14", "suite": "bookworm"}}}))
        self.assertFalse(call["result"]["isError"])
        self.assertIn("deb [check-valid-until=no]", call["result"]["content"][0]["text"])
        self.assertIn('"timestamp": "20050314T000000Z"', call["result"]["content"][0]["text"])
        self.assertEqual(-32700, service.handle_line("not json")["error"]["code"])
        self.assertIsNone(service.handle_line(json.dumps({"jsonrpc": "2.0", "method": "ping"})))

    def test_all_notifications_are_silent(self):
        service = SnapshotService(fetch=FixtureFetcher({}))
        self.assertIsNone(service.handle_line(json.dumps({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 1}})))
        self.assertIsNone(service.handle_line(json.dumps({"jsonrpc": "2.0", "method": "unknown"})))

    def test_non_object_params_are_invalid_and_non_object_arguments_are_tool_errors(self):
        service = SnapshotService(fetch=FixtureFetcher({}))
        bad_params = service.handle_line(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": [1]}))
        self.assertEqual(-32602, bad_params["error"]["code"])
        bad_arguments = service.handle_line(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "ping", "arguments": [1]}}))
        self.assertTrue(bad_arguments["result"]["isError"])

    def test_unknown_tool_is_rpc_invalid_params_error(self):
        service = SnapshotService(fetch=FixtureFetcher({}))
        reply = service.handle_line(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "not_a_tool"}}))
        self.assertEqual(-32602, reply["error"]["code"])

    def test_stdio_loop_survives_bad_params_and_answers_ping(self):
        lines = "\n".join([
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": [1]}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"}),
        ]) + "\n"
        completed = subprocess.run(["python3", str(ROOT / "server.py")], input=lines, text=True, capture_output=True, check=True)
        replies = [json.loads(line) for line in completed.stdout.splitlines()]
        self.assertEqual(-32602, replies[0]["error"]["code"])
        self.assertEqual(2, replies[1]["id"])
        self.assertEqual({}, replies[1]["result"])

    def test_deep_json_is_parse_error_not_recursion_error(self):
        deep = "{}"
        for _ in range(10000):
            deep = '{"x":' + deep + '}'
        reply = SnapshotService(fetch=FixtureFetcher({})).handle_line(deep)
        self.assertEqual(-32700, reply["error"]["code"])

    def test_stdio_survives_deep_json_and_strict_stdin_decoding(self):
        deep = b"{}"
        for _ in range(10000):
            deep = b'{"x":' + deep + b'}'
        payload = deep + b"\n" + b'\xff\n' + json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"}).encode() + b"\n"
        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8:strict"
        completed = subprocess.run(["python3", str(ROOT / "server.py")], input=payload, capture_output=True, env=env, check=True)
        replies = [json.loads(line) for line in completed.stdout.splitlines()]
        self.assertEqual(-32700, replies[0]["error"]["code"])
        self.assertEqual(-32700, replies[1]["error"]["code"])
        self.assertEqual(2, replies[2]["id"])
        self.assertNotIn(str(ROOT), completed.stderr.decode())
        self.assertNotIn(b"Traceback", completed.stderr)

    def test_retry_after_over_twenty_seconds_is_not_retried(self):
        fetch = FixtureFetcher({"/mr/binary/bash/": FetchResponse(503, {"Retry-After": "21"}, "busy")})
        sleeps = []
        service = SnapshotService(fetch=fetch, sleep=sleeps.append)
        with self.assertRaisesRegex(SnapshotError, "asked us to wait 21 seconds"):
            service.list_binary_versions("bash")
        self.assertEqual(["/mr/binary/bash/"], fetch.calls)
        self.assertEqual([], sleeps)

    def test_name_limits_are_enforced_and_published(self):
        too_long = "a" * 101
        fetch = FixtureFetcher({})
        service = SnapshotService(fetch=fetch)
        for method in (service.list_source_versions, service.list_binary_versions):
            with self.assertRaises(SnapshotError):
                method(too_long)
        for tool in ("list_source_versions", "list_binary_versions"):
            prop = next(item for item in service._rpc_method("tools/list", {})["tools"] if item["name"] == tool)["inputSchema"]["properties"]
            name = "package" if tool == "list_source_versions" else "binary"
            self.assertEqual(100, prop[name]["maxLength"])
        self.assertEqual([], fetch.calls)

    def test_cache_is_bounded_and_evicts_oldest(self):
        fetch = FixtureFetcher({})
        service = SnapshotService(fetch=fetch)
        for index in range(513):
            path = f"/mr/package/p{index}/"
            fetch.mapping[path] = FetchResponse(200, {}, '{"result": []}')
            service._get_json(path, 3600)
        self.assertEqual(512, len(service._cache))
        self.assertNotIn("/mr/package/p0/", service._cache)

    def test_response_body_over_eight_mib_is_rejected(self):
        body = json.dumps({"result": ["x" * (8 * 1024 * 1024)]})
        service = SnapshotService(fetch=FixtureFetcher({"/mr/binary/bash/": FetchResponse(200, {}, body)}))
        with self.assertRaisesRegex(SnapshotError, "response body is too large"):
            service.list_binary_versions("bash")


if __name__ == "__main__":
    unittest.main()
