"""FastAPI integration tests (in-process via TestClient, real native library, real files on disk)."""

from __future__ import annotations

import hashlib
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from loglens import pure
from loglens.api import Settings, create_app
from loglens.errors import InternalError, LimitError, LogPermissionError, OutOfMemoryError

SAMPLE = Path(__file__).resolve().parents[1] / "fixtures" / "sample_app.log"
SAMPLE_BYTES = SAMPLE.read_bytes()
UNKNOWN_ID = "0" * 32


def make_client(tmp_path: Path, **overrides) -> TestClient:
    settings = Settings(data_dir=tmp_path / "data", **overrides)
    return TestClient(create_app(settings), raise_server_exceptions=False)


@pytest.fixture()
def client(tmp_path):
    return make_client(tmp_path)


def upload(c: TestClient, content: bytes = SAMPLE_BYTES, name: str = "sample.log"):
    return c.post("/logs", files={"file": (name, content, "text/plain")})


@pytest.fixture()
def sample_id(client) -> str:
    r = upload(client)
    assert r.status_code == 201, r.text
    return r.json()["log_id"]


def assert_error(r, status: int, code: str):
    assert r.status_code == status, r.text
    body = r.json()
    assert set(body) == {"error"}, body
    assert body["error"]["code"] == code, body
    assert isinstance(body["error"]["message"], str) and body["error"]["message"]
    return body["error"]


# ---- health ------------------------------------------------------------------------------------------------------


def test_health(client):
    r = client.get("/health")
    assert r.status_code == 200
    j = r.json()
    assert j["status"] == "ok" and j["native_library_version"] and j["api_version"]


# ---- upload and log management -----------------------------------------------------------------------------------


def test_upload_returns_id_hash_and_known_stats(client):
    r = upload(client)
    assert r.status_code == 201
    j = r.json()
    assert len(j["log_id"]) == 32
    assert j["log"]["sha256"] == hashlib.sha256(SAMPLE_BYTES).hexdigest()
    assert j["log"]["size_bytes"] == len(SAMPLE_BYTES)
    assert j["log"]["filename"] == "sample.log"
    s = j["stats"]
    # values verified independently against the pure-Python oracle and by reading fixtures/sample_app.log
    assert (s["total_lines"], s["parsed_records"], s["malformed_lines"], s["blank_lines"]) == (33, 27, 5, 1)
    assert s["level_counts"] == {"DEBUG": 4, "INFO": 13, "WARN": 5, "ERROR": 5}
    assert s["malformed_by_reason"] == {"too_long": 0, "bad_timestamp": 4, "bad_level": 1}
    assert s["first_timestamp"] == "2026-03-14T09:00:00+00:00"
    assert s["last_timestamp"] == "2026-03-14T09:00:29.500000+00:00"
    assert s["malformed_ratio"] == pytest.approx(5 / 32)
    p = j["processing"]
    assert p["bytes_scanned"] == len(SAMPLE_BYTES) and p["lines_scanned"] == 33
    assert p["native_elapsed_ms"] >= 0 and p["wall_elapsed_ms"] >= p["native_elapsed_ms"]


def test_upload_matches_pure_python_oracle(client):
    j = upload(client).json()
    ref = pure.scan_bytes(SAMPLE_BYTES).stats
    assert j["stats"]["level_counts"] == dict(ref.level_counts)
    assert j["stats"]["min_timestamp_us"] == ref.min_timestamp_us


def test_upload_list_get_delete_lifecycle(client):
    a = upload(client, name="a.log").json()["log_id"]
    b = upload(client, name="b.log").json()["log_id"]
    listing = client.get("/logs").json()
    assert {x["log_id"] for x in listing} == {a, b}
    got = client.get(f"/logs/{a}")
    assert got.status_code == 200 and got.json()["filename"] == "a.log"
    assert client.delete(f"/logs/{a}").status_code == 204
    assert_error(client.get(f"/logs/{a}"), 404, "log_not_found")
    assert_error(client.delete(f"/logs/{a}"), 404, "log_not_found")
    assert {x["log_id"] for x in client.get("/logs").json()} == {b}


def test_upload_empty_file_rejected(client):
    assert_error(upload(client, b""), 400, "empty_upload")
    assert client.get("/logs").json() == []


def test_upload_missing_file_field_is_422_envelope(client):
    err = assert_error(client.post("/logs"), 422, "validation_error")
    assert any("file" in d["loc"] for d in err["details"])


def test_upload_all_malformed_is_accepted_and_reported(client):
    r = upload(client, b"garbage\nmore garbage\n")
    assert r.status_code == 201
    s = r.json()["stats"]
    assert s["parsed_records"] == 0 and s["malformed_lines"] == 2 and s["first_timestamp"] is None
    assert s["malformed_ratio"] == 1.0


def test_upload_filename_is_sanitised_and_never_used_as_path(tmp_path):
    c = make_client(tmp_path)
    j = upload(c, name="../../etc/passwd").json()
    assert j["log"]["filename"] == "passwd"
    j2 = upload(c, name="C:\\Users\\x\\evil.log").json()
    assert j2["log"]["filename"] == "evil.log"
    data = tmp_path / "data"
    assert sorted(p.name for p in data.iterdir() if p.is_file()) == sorted(
        [f"{j['log_id']}.log", f"{j['log_id']}.json", f"{j2['log_id']}.log", f"{j2['log_id']}.json"]
    )
    assert not (tmp_path / "etc").exists()


def test_upload_over_limit_rejected_and_nothing_left_behind(tmp_path):
    c = make_client(tmp_path, max_upload_bytes=1000)
    r = upload(c, b"2026-03-14T09:00:00Z INFO x\n" * 100)  # 2800 bytes
    assert_error(r, 413, "upload_too_large")
    assert c.get("/logs").json() == []
    data = tmp_path / "data"
    assert [p for p in data.iterdir() if p.is_file()] == []
    assert list((data / ".tmp").iterdir()) == []


def test_upload_exactly_at_limit_is_accepted(tmp_path):
    line = b"2026-03-14T09:00:00Z INFO x\n"
    c = make_client(tmp_path, max_upload_bytes=len(line))
    assert upload(c, line).status_code == 201
    assert_error(upload(c, line + b"x"), 413, "upload_too_large")


def test_oversized_declared_content_length_rejected_before_body_is_read(tmp_path):
    c = make_client(tmp_path, max_upload_bytes=1000)
    # A body far bigger than limit + the 1 MiB multipart slack is refused from its Content-Length alone.
    r = c.post("/logs", content=b"x" * (3 << 20), headers={"content-type": "multipart/form-data; boundary=x"})
    assert_error(r, 413, "upload_too_large")
    assert c.get("/logs").json() == []


def test_scan_failure_after_upload_removes_the_stored_log(client, monkeypatch):
    st = client.app.state.loglens

    class Boom:
        version = "x"

        def scan_file(self, *a, **k):
            raise InternalError("boom: /secret/server/path")

    monkeypatch.setattr(st, "engine", Boom())
    err = assert_error(upload(client), 500, "internal_error")
    assert "/secret" not in err["message"]
    assert client.get("/logs").json() == []


# ---- log id validation (path traversal) ------------------------------------------------------------------------------


@pytest.mark.parametrize("bad", ["ZZZ", "A" * 32, "0" * 31, "0" * 33, "..%2f..%2fetc%2fpasswd", "0" * 31 + "g", "%00"])
def test_malformed_log_ids_rejected_without_touching_filesystem(client, bad):
    for suffix in ("", "/analysis", "/filter?level=ERROR", "/search?keyword=x", "/summary"):
        r = client.get(f"/logs/{bad}{suffix}")
        assert r.status_code in (400, 404), (bad, suffix, r.text)
        assert "error" in r.json()


def test_bad_id_gives_invalid_log_id_code(client):
    assert_error(client.get("/logs/not-an-id/analysis"), 400, "invalid_log_id")
    assert_error(client.get("/logs/" + "A" * 32 + "/analysis"), 400, "invalid_log_id")  # uppercase hex not accepted


def test_unknown_but_wellformed_id_is_404(client):
    for ep in ("", "/analysis", "/filter?level=ERROR", "/search?keyword=a", "/summary"):
        assert_error(client.get(f"/logs/{UNKNOWN_ID}{ep}"), 404, "log_not_found")


def test_unknown_route_and_method_use_the_envelope(client):
    assert_error(client.get("/nope"), 404, "http_404")
    assert_error(client.put("/logs"), 405, "http_405")


# ---- analysis ---------------------------------------------------------------------------------------------------


def test_analysis_matches_upload_stats(client, sample_id):
    r = client.get(f"/logs/{sample_id}/analysis")
    assert r.status_code == 200
    j = r.json()
    assert j["log_id"] == sample_id
    assert j["stats"]["level_counts"] == {"DEBUG": 4, "INFO": 13, "WARN": 5, "ERROR": 5}
    assert j["processing"]["lines_scanned"] == 33
    assert "records" not in j


# ---- filter --------------------------------------------------------------------------------------------------------


def test_filter_by_level(client, sample_id):
    j = client.get(f"/logs/{sample_id}/filter", params={"level": "ERROR"}).json()
    assert j["matched"] == 5 and j["returned"] == 5 and j["has_more"] is False
    assert {r["level"] for r in j["records"]} == {"ERROR"}
    first = j["records"][0]
    assert first["line_number"] == 10
    assert first["timestamp"] == "2026-03-14T09:00:08.002000+00:00"
    assert first["timestamp_us"] == 1773478808002000
    assert first["message"].startswith("[db] query failed: Connection TIMEOUT")


def test_filter_level_is_case_insensitive_and_repeatable(client, sample_id):
    a = client.get(f"/logs/{sample_id}/filter", params={"level": "error"}).json()
    assert a["matched"] == 5
    b = client.get(f"/logs/{sample_id}/filter", params=[("level", "warn"), ("level", "ERROR")]).json()
    assert b["matched"] == 10
    assert [r["line_number"] for r in b["records"]] == sorted(r["line_number"] for r in b["records"])


def test_filter_min_level(client, sample_id):
    j = client.get(f"/logs/{sample_id}/filter", params={"min_level": "WARN"}).json()
    assert j["matched"] == 10 and {r["level"] for r in j["records"]} == {"WARN", "ERROR"}
    j = client.get(f"/logs/{sample_id}/filter", params={"min_level": "DEBUG", "limit": 1000}).json()
    assert j["matched"] == 27


def test_filter_level_and_min_level_together_is_422(client, sample_id):
    assert_error(client.get(f"/logs/{sample_id}/filter", params={"level": "ERROR", "min_level": "WARN"}), 422, "conflicting_parameters")


def test_filter_requires_some_criterion(client, sample_id):
    assert_error(client.get(f"/logs/{sample_id}/filter"), 422, "missing_filter")


def test_filter_invalid_level_is_422_with_field_details(client, sample_id):
    err = assert_error(client.get(f"/logs/{sample_id}/filter", params={"level": "FATAL"}), 422, "validation_error")
    assert any("level" in d["loc"] for d in err["details"])


def test_filter_time_window(client, sample_id):
    lo, hi = 1773478810000000, 1773478812000000  # 09:00:10Z .. 09:00:12Z inclusive
    ref = pure.scan_bytes(SAMPLE_BYTES, time_from_us=lo, time_to_us=hi, limit=100)
    assert ref.stats.matched_records >= 2  # the window must actually select something for this test to mean anything
    params = {"from": "2026-03-14T09:00:10Z", "to": "2026-03-14T09:00:12Z"}
    j = client.get(f"/logs/{sample_id}/filter", params=params).json()
    assert j["matched"] == ref.stats.matched_records
    assert [r["line_number"] for r in j["records"]] == [r.line_number for r in ref.records]
    assert all(lo <= r["timestamp_us"] <= hi for r in j["records"])
    # window combined with a level restricts further; one-sided windows work too
    both = client.get(f"/logs/{sample_id}/filter", params={**params, "level": "INFO"}).json()
    assert both["matched"] == sum(1 for r in ref.records if r.level.name == "INFO")
    only_from = client.get(f"/logs/{sample_id}/filter", params={"from": "2026-03-14T09:00:28Z", "limit": 100}).json()
    assert only_from["matched"] == pure.scan_bytes(SAMPLE_BYTES, time_from_us=1773478828000000, time_to_us=(1 << 63) - 1, limit=100).stats.matched_records > 0
    assert client.get(f"/logs/{sample_id}/filter", params={"to": "2026-03-14T09:00:00Z"}).json()["matched"] == 1


def test_filter_time_window_naive_means_utc_and_inverted_is_422(client, sample_id):
    a = client.get(f"/logs/{sample_id}/filter", params={"from": "2026-03-14T09:00:10", "to": "2026-03-14T09:00:12"}).json()
    b = client.get(f"/logs/{sample_id}/filter", params={"from": "2026-03-14T09:00:10Z", "to": "2026-03-14T09:00:12Z"}).json()
    assert a["matched"] == b["matched"]
    assert_error(client.get(f"/logs/{sample_id}/filter", params={"from": "2026-03-14T09:00:12Z", "to": "2026-03-14T09:00:10Z"}), 422, "invalid_time_range")
    assert_error(client.get(f"/logs/{sample_id}/filter", params={"from": "yesterday"}), 422, "validation_error")


def test_filter_pagination(client, sample_id):
    base = {"min_level": "WARN"}
    full = client.get(f"/logs/{sample_id}/filter", params={**base, "limit": 100}).json()
    assert full["matched"] == 10
    seen = []
    offset = 0
    while True:
        page = client.get(f"/logs/{sample_id}/filter", params={**base, "limit": 4, "offset": offset}).json()
        assert page["matched"] == 10 and page["offset"] == offset and page["limit"] == 4
        seen += page["records"]
        if not page["has_more"]:
            break
        assert page["returned"] == 4
        offset += page["returned"]
    assert seen == full["records"]
    past = client.get(f"/logs/{sample_id}/filter", params={**base, "offset": 50}).json()
    assert past["returned"] == 0 and past["has_more"] is False and past["matched"] == 10


@pytest.mark.parametrize("params", [{"limit": 0}, {"limit": -1}, {"limit": "abc"}, {"offset": -1}])
def test_filter_bad_paging_is_422(client, sample_id, params):
    assert_error(client.get(f"/logs/{sample_id}/filter", params={"level": "ERROR", **params}), 422, "validation_error")


def test_page_size_cap_is_enforced(tmp_path):
    c = make_client(tmp_path, max_page_size=5)
    lid = upload(c).json()["log_id"]
    assert c.get(f"/logs/{lid}/filter", params={"min_level": "DEBUG", "limit": 5}).status_code == 200
    assert_error(c.get(f"/logs/{lid}/filter", params={"min_level": "DEBUG", "limit": 6}), 422, "limit_too_large")


# ---- search ---------------------------------------------------------------------------------------------------------


def test_search_case_sensitive_by_default(client, sample_id):
    assert client.get(f"/logs/{sample_id}/search", params={"keyword": "TIMEOUT"}).json()["matched"] == 2
    j = client.get(f"/logs/{sample_id}/search", params={"keyword": "timeout"}).json()
    assert j["matched"] == 0 and j["records"] == [] and j["has_more"] is False


def test_search_case_insensitive(client, sample_id):
    j = client.get(f"/logs/{sample_id}/search", params={"keyword": "timeout", "case_insensitive": "true"}).json()
    assert j["matched"] == 2 and all("TIMEOUT" in r["message"] for r in j["records"])


def test_search_matches_message_only_not_level_or_timestamp(client, sample_id):
    assert client.get(f"/logs/{sample_id}/search", params={"keyword": "ERROR"}).json()["matched"] == 0
    assert client.get(f"/logs/{sample_id}/search", params={"keyword": "2026-03-14"}).json()["matched"] == 0


def test_search_combined_with_level(client, sample_id):
    j = client.get(f"/logs/{sample_id}/search", params={"keyword": "redis", "level": "WARN"}).json()
    assert j["matched"] == 2
    assert client.get(f"/logs/{sample_id}/search", params={"keyword": "redis", "level": "ERROR"}).json()["matched"] == 0


def test_search_validation(client, sample_id):
    assert_error(client.get(f"/logs/{sample_id}/search"), 422, "validation_error")
    assert_error(client.get(f"/logs/{sample_id}/search", params={"keyword": ""}), 422, "validation_error")
    assert_error(client.get(f"/logs/{sample_id}/search", params={"keyword": "x" * 5000}), 422, "validation_error")
    assert_error(client.get(f"/logs/{sample_id}/search", params={"keyword": "a", "level": "ERROR", "min_level": "WARN"}), 422, "conflicting_parameters")


def test_search_unicode_roundtrip(client):
    content = "2026-01-01T00:00:00Z INFO café ☕ naïve 日本語\n2026-01-01T00:00:01Z WARN plain\n".encode()
    lid = upload(client, content).json()["log_id"]
    j = client.get(f"/logs/{lid}/search", params={"keyword": "日本語"}).json()
    assert j["matched"] == 1 and j["records"][0]["message"] == "café ☕ naïve 日本語"
    assert client.get(f"/logs/{lid}/search", params={"keyword": "CAFÉ", "case_insensitive": "true"}).json()["matched"] == 0  # ASCII-only folding


def test_search_pagination_matches_oracle(client):
    lines = "".join(f"2026-01-01T00:00:{i % 60:02d}Z INFO item {i} needle\n" for i in range(500)).encode()
    lid = upload(client, lines).json()["log_id"]
    j = client.get(f"/logs/{lid}/search", params={"keyword": "needle", "limit": 50, "offset": 100}).json()
    assert j["matched"] == 500 and j["returned"] == 50 and j["has_more"] is True
    assert [r["line_number"] for r in j["records"]] == list(range(101, 151))


# ---- summary ----------------------------------------------------------------------------------------------------------


def test_summary_defaults_to_warn_and_error(client, sample_id):
    j = client.get(f"/logs/{sample_id}/summary").json()
    assert j["levels_considered"] == ["WARN", "ERROR"]
    assert j["summary_complete"] is True and j["untracked_records"] == 0
    assert sum(p["count"] for p in j["top_patterns"]) == j["stats"]["matched_records"] == 10
    # ties on count are broken by level descending, so the ERROR pattern precedes the equally frequent WARN one
    assert j["top_patterns"][0] == {"level": "ERROR", "count": 2, "pattern": "[db] query failed: Connection TIMEOUT after #ms host=#.#.#.#"}
    assert j["top_patterns"][1] == {"level": "WARN", "count": 2, "pattern": "[cache] redis latency #ms above threshold #ms"}


def test_summary_matches_pure_python_oracle(client, sample_id):
    from loglens.models import Level

    j = client.get(f"/logs/{sample_id}/summary", params={"top": 5, "level": ["INFO", "WARN", "ERROR"]}).json()
    ref = pure.scan_bytes(SAMPLE_BYTES, levels=[Level.INFO, Level.WARN, Level.ERROR], summary_top=5)
    assert [(p["level"], p["count"], p["pattern"]) for p in j["top_patterns"]] == [(p.level.name, p.count, p.pattern) for p in ref.summary]
    assert j["distinct_patterns"] == ref.stats.summary_distinct


def test_summary_validation(client, sample_id):
    for top in (0, 101, -3, "x"):
        assert_error(client.get(f"/logs/{sample_id}/summary", params={"top": top}), 422, "validation_error")
    assert_error(client.get(f"/logs/{sample_id}/summary", params={"level": "ERROR", "min_level": "WARN"}), 422, "conflicting_parameters")


def test_summary_min_level(client, sample_id):
    j = client.get(f"/logs/{sample_id}/summary", params={"min_level": "ERROR"}).json()
    assert j["levels_considered"] == ["ERROR"] and j["stats"]["matched_records"] == 5


# ---- native errors are mapped, and never leak server paths ------------------------------------------------------------


@pytest.mark.parametrize(
    "exc, status, code",
    [
        (LogPermissionError("cannot open '/secret/path': Permission denied"), 500, "permission_denied"),
        (OutOfMemoryError("out of memory at /secret/path"), 503, "out_of_memory"),
        (InternalError("boom /secret/path"), 500, "internal_error"),
        (LimitError("too many things"), 400, "limit_exceeded"),
    ],
)
def test_native_errors_map_to_http_without_leaking_paths(client, sample_id, monkeypatch, exc, status, code):
    class Faulty:
        version = "x"

        def scan_file(self, *a, **k):
            raise exc

    monkeypatch.setattr(client.app.state.loglens, "engine", Faulty())
    err = assert_error(client.get(f"/logs/{sample_id}/analysis"), status, code)
    if status >= 500:
        assert "/secret" not in err["message"]


def test_stored_file_vanishing_is_404_not_500(tmp_path):
    c = make_client(tmp_path)
    lid = upload(c).json()["log_id"]
    (tmp_path / "data" / f"{lid}.log").unlink()
    assert_error(c.get(f"/logs/{lid}/analysis"), 404, "log_not_found")


# ---- concurrency ------------------------------------------------------------------------------------------------------


def test_concurrent_requests_return_consistent_results(tmp_path):
    c = make_client(tmp_path)
    body = "".join(f"2026-01-01T00:00:{i % 60:02d}.{i % 1000:03d}Z {('INFO','WARN','ERROR','DEBUG')[i % 4]} request {i} timeout\n" for i in range(20000)).encode()
    lid = upload(c, body).json()["log_id"]
    app = c.app
    expected = c.get(f"/logs/{lid}/analysis").json()["stats"]
    results: list = []
    errors: list = []

    def worker(kind: int) -> None:
        try:
            with TestClient(app) as tc:
                for _ in range(5):
                    if kind % 3 == 0:
                        r = tc.get(f"/logs/{lid}/analysis")
                        results.append(("a", r.status_code, r.json()["stats"]))
                    elif kind % 3 == 1:
                        r = tc.get(f"/logs/{lid}/search", params={"keyword": "timeout", "limit": 10})
                        results.append(("s", r.status_code, r.json()["matched"]))
                    else:
                        r = tc.get(f"/logs/{lid}/summary")
                        results.append(("m", r.status_code, r.json()["stats"]["matched_records"]))
        except BaseException as exc:  # noqa: BLE001 - report from thread
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(9)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=120)
    assert not errors, errors
    assert len(results) == 45
    for kind, status, val in results:
        assert status == 200
        if kind == "a":
            assert val == expected
        elif kind == "s":
            assert val == 20000
        else:
            assert val == 10000


def test_concurrent_uploads_get_distinct_ids(tmp_path):
    c = make_client(tmp_path)
    ids: list[str] = []
    lock = threading.Lock()

    def up() -> None:
        with TestClient(c.app) as tc:
            r = upload(tc)
            assert r.status_code == 201
            with lock:
                ids.append(r.json()["log_id"])

    ts = [threading.Thread(target=up) for _ in range(8)]
    [t.start() for t in ts]
    [t.join(timeout=60) for t in ts]
    assert len(set(ids)) == 8
    assert len(c.get("/logs").json()) == 8


# ---- benchmark endpoint --------------------------------------------------------------------------------------------------


def test_benchmark_synthetic_runs_all_implementations_and_checks_equivalence(tmp_path):
    c = make_client(tmp_path, benchmark_max_lines=5000, benchmark_max_repeats=2)
    r = c.post("/benchmark", json={"synthetic_lines": 2000, "repeats": 2, "operations": ["analyze", "search"]})
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["equivalence_verified"] is True
    assert j["dataset"]["lines"] == 2000 and len(j["dataset"]["sha256"]) == 64
    assert len(j["results"]) == 2 * 3
    assert {(x["operation"], x["implementation"]) for x in j["results"]} == {
        (o, i) for o in ("analyze", "search") for i in ("pure_python", "native_c", "python_ctypes")
    }
    for x in j["results"]:
        assert x["timing"]["n"] == 2 and x["timing"]["median_s"] > 0 and x["timing"]["min_s"] <= x["timing"]["median_s"]
        assert x["memory"]["peak_rss_mb"] > 0
    # identical dataset -> identical match counts across implementations
    by_op = {}
    for x in j["results"]:
        by_op.setdefault(x["operation"], set()).add(x["matched_records"])
    assert all(len(v) == 1 for v in by_op.values())
    assert j["methodology"] and j["environment"]["cpu_count"]


def test_benchmark_on_uploaded_log(client, sample_id):
    r = client.post("/benchmark", json={"log_id": sample_id, "repeats": 1, "operations": ["summary"], "implementations": ["native_c", "python_ctypes"]})
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["dataset"]["sha256"] == hashlib.sha256(SAMPLE_BYTES).hexdigest()
    assert len(j["results"]) == 2


def test_benchmark_validation(tmp_path):
    c = make_client(tmp_path, benchmark_max_lines=5000, benchmark_max_repeats=3)
    lid = upload(c).json()["log_id"]
    assert_error(c.post("/benchmark", json={}), 422, "validation_error")
    assert_error(c.post("/benchmark", json={"log_id": lid, "synthetic_lines": 2000}), 422, "validation_error")
    assert_error(c.post("/benchmark", json={"synthetic_lines": 10}), 422, "validation_error")
    assert_error(c.post("/benchmark", json={"synthetic_lines": 2000, "repeats": 0}), 422, "validation_error")
    assert_error(c.post("/benchmark", json={"synthetic_lines": 2000, "operations": ["nope"]}), 422, "validation_error")
    assert_error(c.post("/benchmark", json={"synthetic_lines": 2000, "operations": []}), 422, "validation_error")
    assert_error(c.post("/benchmark", json={"synthetic_lines": 6000}), 422, "dataset_too_large")
    assert_error(c.post("/benchmark", json={"synthetic_lines": 2000, "repeats": 4}), 422, "repeats_too_large")
    assert_error(c.post("/benchmark", json={"log_id": UNKNOWN_ID}), 404, "log_not_found")
    assert_error(c.post("/benchmark", json={"log_id": "bad"}), 400, "invalid_log_id")


def test_benchmark_rejects_concurrent_runs(tmp_path):
    c = make_client(tmp_path)
    st = c.app.state.loglens
    assert st.bench_lock.acquire(blocking=False)
    try:
        assert_error(c.post("/benchmark", json={"synthetic_lines": 2000}), 409, "benchmark_busy")
    finally:
        st.bench_lock.release()
    assert not st.bench_lock.locked()


def test_benchmark_aborts_if_implementations_disagree(tmp_path, monkeypatch):
    from loglens.bench import harness

    real = harness.run_cell

    def tampered(impl, op, path, **kw):
        cell = real(impl, op, path, **kw)
        if impl == "native_c":
            cell["stats"]["matched_records"] += 1
        return cell

    monkeypatch.setattr(harness, "run_cell", tampered)
    c = make_client(tmp_path, benchmark_max_lines=5000)
    err = assert_error(c.post("/benchmark", json={"synthetic_lines": 2000, "repeats": 1, "operations": ["analyze"]}), 500, "benchmark_equivalence_failure")
    assert "disagree" in err["message"]
    assert not c.app.state.loglens.bench_lock.locked()  # lock released even on failure
