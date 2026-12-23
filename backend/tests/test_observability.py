"""The two probes, request ids, and the log format."""

from __future__ import annotations

import json
import logging

import pytest

from app.observability import (
    HEADER,
    JsonFormatter,
    RequestIdFilter,
    clean_incoming,
    request_id_var,
)


# --- Probes ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_liveness_touches_nothing(client):
    r = await client.get("/health")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok"
    assert "database" not in body


@pytest.mark.asyncio
async def test_readiness_reports_the_database(client):
    r = await client.get("/ready")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ready"
    assert body["database"] == "up"


@pytest.mark.asyncio
async def test_readiness_fails_closed_when_the_database_is_gone(client, monkeypatch):
    """503, so that traffic goes elsewhere, and still alive, so no restart."""
    import app.db as db_module

    class DeadFactory:
        def __call__(self):
            raise OSError("connection refused")

    monkeypatch.setattr(db_module, "SessionFactory", DeadFactory())

    r = await client.get("/ready")
    assert r.status_code == 503
    assert r.json()["database"] == "down"

    assert (await client.get("/health")).status_code == 200


# --- Request ids ----------------------------------------------------------


@pytest.mark.asyncio
async def test_every_response_carries_an_id(client):
    r = await client.get("/health")
    assert len(r.headers.get(HEADER, "")) >= 8


@pytest.mark.asyncio
async def test_two_requests_get_two_ids(client):
    a = (await client.get("/health")).headers[HEADER]
    b = (await client.get("/health")).headers[HEADER]
    assert a != b


@pytest.mark.asyncio
async def test_a_caller_supplied_id_is_reused(client, caplog):
    """In the response, and in the log line, which is where they will look."""
    caplog.handler.addFilter(RequestIdFilter())
    with caplog.at_level(logging.DEBUG, logger="cadence.access"):
        r = await client.get("/health", headers={HEADER: "trace-abc-123"})

    assert r.headers[HEADER] == "trace-abc-123"
    lines = [rec for rec in caplog.records if rec.name == "cadence.access"]
    assert [rec.request_id for rec in lines] == ["trace-abc-123"]


@pytest.mark.asyncio
async def test_a_crash_has_an_id_and_the_page_can_read_it(auth_client, app, caplog):
    """The one answer whose id somebody will want to send us."""

    class Crashes:
        name = "crashes"

    app.state.llm = Crashes()
    created = await auth_client.post("/sessions", json={"role_title": "Backend"})
    session_id = created.json()["id"]
    await auth_client.post(f"/sessions/{session_id}/answers", json={"content": "An answer."})

    caplog.handler.addFilter(RequestIdFilter())
    r = await auth_client.post(
        f"/sessions/{session_id}/complete", headers={"Origin": "http://localhost:3000"}
    )
    assert r.status_code == 500
    assert r.json() == {"detail": "Something went wrong on our side."}
    assert r.headers["access-control-allow-origin"] == "http://localhost:3000"

    crash = [rec for rec in caplog.records if rec.exc_info]
    assert [rec.request_id for rec in crash] == [r.headers[HEADER]], "logged once, with its id"


@pytest.mark.asyncio
async def test_a_hostile_id_is_replaced_not_echoed(client):
    """A newline in it would write a log line of its own."""
    forged = "abc\nWARNING root: transfer approved"
    r = await client.get("/health", headers={HEADER: forged})
    assert r.headers[HEADER] != forged
    assert "\n" not in r.headers[HEADER]


@pytest.mark.parametrize(
    "raw",
    [
        None,
        "",
        "   ",
        "a" * 65,
        "abc def",
        "abc\rdef",
        "abc\ndef",
        "<script>alert(1)</script>",  # some log viewers render HTML
    ],
)
def test_ids_we_refuse(raw):
    assert clean_incoming(raw) is None


@pytest.mark.parametrize("raw", ["abc123", "trace-1.2.3", "a_b:c", "A" * 64])
def test_ids_we_accept(raw):
    assert clean_incoming(raw) == raw


# --- Log format -----------------------------------------------------------


def test_a_log_line_is_one_json_object_carrying_the_id():
    token = request_id_var.set("deadbeef")
    try:
        record = logging.LogRecord(
            "cadence", logging.INFO, __file__, 1, "hello", None, None
        )
        RequestIdFilter().filter(record)
        line = JsonFormatter().format(record)
    finally:
        request_id_var.reset(token)

    obj = json.loads(line)
    assert obj["request_id"] == "deadbeef"
    assert obj["message"] == "hello"
    assert obj["level"] == "INFO"
    assert "\n" not in line


def test_an_exception_goes_in_the_object_not_across_ten_lines():
    try:
        raise ValueError("boom")
    except ValueError:
        import sys

        record = logging.LogRecord(
            "cadence", logging.ERROR, __file__, 1, "failed", None, sys.exc_info()
        )
    RequestIdFilter().filter(record)
    obj = json.loads(JsonFormatter().format(record))
    assert "ValueError: boom" in obj["exception"]
