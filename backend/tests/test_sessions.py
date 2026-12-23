"""Interview session tests, including the streaming path and tenancy isolation."""

from __future__ import annotations

import asyncio

import pytest

pytestmark = pytest.mark.asyncio

NEW_SESSION = {
    "role_title": "Fullstack Developer (Python/React)",
    "focus_areas": ["FastAPI", "React", "PostgreSQL"],
    "seniority": "senior",
}


async def _create(client) -> str:
    resp = await client.post("/sessions", json=NEW_SESSION)
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


async def _spent(client, session_id: str) -> float:
    return (await client.get(f"/sessions/{session_id}/cost")).json()["spent_usd"]


async def _consume_stream(client, session_id: str) -> list[str]:
    """Read an SSE response and return the event names in order."""
    events: list[str] = []
    async with client.stream("POST", f"/sessions/{session_id}/stream") as resp:
        assert resp.status_code == 200, await resp.aread()
        assert resp.headers["content-type"].startswith("text/event-stream")
        async for line in resp.aiter_lines():
            if line.startswith("event:"):
                events.append(line.split(":", 1)[1].strip())
    return events


# --- CRUD -----------------------------------------------------------------


async def test_create_and_fetch_session(auth_client):
    session_id = await _create(auth_client)
    resp = await auth_client.get(f"/sessions/{session_id}")
    assert resp.status_code == 200
    body = resp.json()
    assert body["role_title"] == NEW_SESSION["role_title"]
    assert body["status"] == "active"
    assert body["turns"] == []
    assert body["scorecard"] is None


async def test_list_is_scoped_to_the_caller(auth_client, other_client):
    await _create(auth_client)
    await _create(auth_client)
    await _create(other_client)

    mine = await auth_client.get("/sessions")
    theirs = await other_client.get("/sessions")
    assert len(mine.json()) == 2
    assert len(theirs.json()) == 1


async def test_only_the_transcript_itself_reads_the_transcripts(auth_client, engine):
    """Not signing in, and not the list. With a year of interviews in the
    account, both would otherwise read every word of them."""
    from sqlalchemy import event

    session_id = await _create(auth_client)
    await _consume_stream(auth_client, session_id)
    queries: list[str] = []

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def _note(_conn, _cursor, statement, *_rest):
        queries.append(statement)

    assert (await auth_client.get("/auth/me")).status_code == 200
    assert len(queries) == 1, queries
    assert len((await auth_client.get("/sessions")).json()) == 1
    assert not any("turns" in q or "scorecards" in q for q in queries), queries

    detail = (await auth_client.get(f"/sessions/{session_id}")).json()
    assert len(detail["turns"]) == 1
    assert any("turns" in q for q in queries)


async def test_invalid_seniority_rejected(auth_client):
    resp = await auth_client.post(
        "/sessions", json={**NEW_SESSION, "seniority": "principal-emperor"}
    )
    assert resp.status_code == 422


async def test_too_many_focus_areas_rejected(auth_client):
    resp = await auth_client.post(
        "/sessions", json={**NEW_SESSION, "focus_areas": [f"area{i}" for i in range(20)]}
    )
    assert resp.status_code == 422


async def test_blank_role_title_rejected(auth_client):
    resp = await auth_client.post("/sessions", json={**NEW_SESSION, "role_title": "   "})
    assert resp.status_code == 422


async def test_negative_pagination_offset_rejected(auth_client):
    resp = await auth_client.get("/sessions?offset=-1")
    assert resp.status_code == 422


# --- Tenancy isolation ----------------------------------------------------


async def test_cannot_read_another_users_session(auth_client, other_client):
    """404, not 403: a 403 would say that the id exists."""
    session_id = await _create(auth_client)
    resp = await other_client.get(f"/sessions/{session_id}")
    assert resp.status_code == 404


async def test_cannot_delete_another_users_session(auth_client, other_client):
    session_id = await _create(auth_client)
    assert (await other_client.delete(f"/sessions/{session_id}")).status_code == 404
    # Still there for the real owner.
    assert (await auth_client.get(f"/sessions/{session_id}")).status_code == 200


async def test_cannot_answer_into_another_users_session(auth_client, other_client):
    session_id = await _create(auth_client)
    resp = await other_client.post(
        f"/sessions/{session_id}/answers", json={"content": "injected answer"}
    )
    assert resp.status_code == 404


async def test_cannot_stream_another_users_session(auth_client, other_client):
    session_id = await _create(auth_client)
    resp = await other_client.post(f"/sessions/{session_id}/stream")
    assert resp.status_code == 404


async def test_unauthenticated_requests_rejected(client):
    assert (await client.get("/sessions")).status_code == 401
    assert (await client.post("/sessions", json=NEW_SESSION)).status_code == 401


# --- Streaming ------------------------------------------------------------


async def test_stream_emits_start_tokens_and_done(auth_client):
    session_id = await _create(auth_client)
    events = await _consume_stream(auth_client, session_id)
    assert events[0] == "start"
    assert events[-1] == "done"
    assert events.count("token") > 3, "expected the question to arrive in multiple chunks"


async def test_streamed_question_is_persisted(auth_client):
    session_id = await _create(auth_client)
    await _consume_stream(auth_client, session_id)

    detail = (await auth_client.get(f"/sessions/{session_id}")).json()
    assert len(detail["turns"]) == 1
    assert detail["turns"][0]["speaker"] == "interviewer"
    assert detail["turns"][0]["index"] == 0
    assert len(detail["turns"][0]["content"]) > 20


async def test_a_stream_locks_out_overlapping_session_mutations(auth_client, app):
    """Two workers must not allocate the same turn index or bill twice."""
    from app.llm.client import Usage

    started = asyncio.Event()
    release = asyncio.Event()

    class BlockingProvider:
        name = "blocking-test"

        async def stream(self, *, system, messages, model, result):
            started.set()
            await release.wait()
            result.text = "Tell me about a production incident."
            result.usage = Usage(model=model, input_tokens=1, output_tokens=1)
            yield result.text

    app.state.llm = BlockingProvider()
    session_id = await _create(auth_client)
    first = asyncio.create_task(auth_client.post(f"/sessions/{session_id}/stream"))
    await asyncio.wait_for(started.wait(), timeout=2)

    blocked = await auth_client.post(
        f"/sessions/{session_id}/answers", json={"content": "A racing answer."}
    )
    assert blocked.status_code == 409
    assert "already running" in blocked.json()["detail"]

    release.set()
    response = await asyncio.wait_for(first, timeout=2)
    assert response.status_code == 200


async def test_an_upstream_failure_reaches_the_browser_without_its_details(auth_client, app):
    from app.llm.client import LLMError

    class FailingProvider:
        name = "failing-test"

        async def stream(self, *, system, messages, model, result):
            raise LLMError("upstream 529 from api.example.internal: overloaded_error")
            yield  # pragma: no cover -- makes this an async generator

    app.state.llm = FailingProvider()
    session_id = await _create(auth_client)

    async with auth_client.stream("POST", f"/sessions/{session_id}/stream") as resp:
        body = (await resp.aread()).decode()

    assert "event: error" in body
    assert "529" not in body and "api.example.internal" not in body


async def test_a_question_waits_for_its_answer(auth_client):
    session_id = await _create(auth_client)
    await _consume_stream(auth_client, session_id)

    again = await auth_client.post(f"/sessions/{session_id}/stream")
    assert again.status_code == 409
    assert "waiting for your answer" in again.json()["detail"]

    await auth_client.post(f"/sessions/{session_id}/answers", json={"content": "Two years."})
    assert (await _consume_stream(auth_client, session_id))[-1] == "done"


async def test_a_question_nobody_stayed_to_read_is_still_paid_for(auth_client, app):
    """Leaving just before the end of every question must not be free."""
    from app.llm.client import ScriptedProvider

    app.state.llm = ScriptedProvider(delay=0.01)
    session_id = await _create(auth_client)
    left = asyncio.Event()
    request = [{"type": "http.request", "body": b"", "more_body": False}]
    body = b""

    async def receive():
        if request:
            return request.pop()
        await left.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        nonlocal body
        body += message.get("body", b"")
        if body.count(b"event: token") == 5:
            left.set()

    await asyncio.wait_for(
        app(
            {
                "type": "http",
                "asgi": {"version": "3.0", "spec_version": "2.3"},
                "http_version": "1.1",
                "method": "POST",
                "scheme": "http",
                "path": f"/sessions/{session_id}/stream",
                "raw_path": f"/sessions/{session_id}/stream".encode(),
                "query_string": b"",
                "headers": [
                    (b"host", b"test"),
                    (b"authorization", auth_client.headers["Authorization"].encode()),
                ],
                "client": ("127.0.0.1", 1),
                "server": ("test", 80),
            },
            receive,
            send,
        ),
        timeout=5,
    )

    assert body.count(b"event: token") < 10, "it went on writing for nobody"
    assert await _spent(auth_client, session_id) > 0
    assert (await auth_client.get(f"/sessions/{session_id}")).json()["turns"] == []
    # The interview goes on where it was.
    app.state.llm = ScriptedProvider(delay=0)
    assert (await _consume_stream(auth_client, session_id))[-1] == "done"


async def test_a_question_that_failed_is_still_paid_for(auth_client, app):
    from app.llm.client import LLMError, Usage

    class BreaksHalfway:
        name = "breaks-halfway"

        async def stream(self, *, system, messages, model, result):
            result.usage = Usage(model=model, input_tokens=1000, output_tokens=10)
            yield "Tell me "
            raise LLMError("connection lost")

    app.state.llm = BreaksHalfway()
    session_id = await _create(auth_client)
    assert (await _consume_stream(auth_client, session_id))[-1] == "error"
    assert await _spent(auth_client, session_id) > 0


async def test_question_limit_blocks_the_seventh_question(auth_client):
    session_id = await _create(auth_client)
    for i in range(6):
        await _consume_stream(auth_client, session_id)
        if i < 5:
            answer = await auth_client.post(
                f"/sessions/{session_id}/answers",
                json={"content": f"Answer {i + 1} with enough detail."},
            )
            assert answer.status_code == 201

    blocked = await auth_client.post(f"/sessions/{session_id}/stream")
    assert blocked.status_code == 409


async def test_cost_accumulates_across_turns(auth_client):
    session_id = await _create(auth_client)
    before = (await auth_client.get(f"/sessions/{session_id}/cost")).json()
    assert before["spent_usd"] == 0.0

    await _consume_stream(auth_client, session_id)

    after = (await auth_client.get(f"/sessions/{session_id}/cost")).json()
    assert after["spent_usd"] > 0
    assert after["remaining_usd"] < after["ceiling_usd"]


async def test_turn_indices_alternate_and_increment(auth_client):
    session_id = await _create(auth_client)
    await _consume_stream(auth_client, session_id)
    await auth_client.post(
        f"/sessions/{session_id}/answers",
        json={"content": "I built a festival platform that served 1.9M users with no downtime."},
    )
    await _consume_stream(auth_client, session_id)

    turns = (await auth_client.get(f"/sessions/{session_id}")).json()["turns"]
    assert [t["index"] for t in turns] == [0, 1, 2]
    assert [t["speaker"] for t in turns] == ["interviewer", "candidate", "interviewer"]


async def test_answer_length_is_bounded(auth_client):
    session_id = await _create(auth_client)
    resp = await auth_client.post(
        f"/sessions/{session_id}/answers", json={"content": "x" * 9000}
    )
    assert resp.status_code == 422


@pytest.mark.parametrize("content", ["", "   "])
async def test_empty_answer_rejected(auth_client, content):
    session_id = await _create(auth_client)
    resp = await auth_client.post(
        f"/sessions/{session_id}/answers", json={"content": content}
    )
    assert resp.status_code == 422


# --- Completion and scoring ----------------------------------------------


async def test_complete_returns_validated_scorecard(auth_client):
    session_id = await _create(auth_client)
    await _consume_stream(auth_client, session_id)
    await auth_client.post(
        f"/sessions/{session_id}/answers",
        json={"content": "We kept the site up through the ticket release. Zero downtime."},
    )

    resp = await auth_client.post(f"/sessions/{session_id}/complete")
    assert resp.status_code == 200, resp.text
    card = resp.json()

    assert 0 <= card["overall"] <= 100
    assert card["summary"]
    assert len(card["dimensions"]) == 5
    for dim in card["dimensions"]:
        assert 1 <= dim["score"] <= 5, "score bounds are enforced in code, not just the prompt"
        assert dim["name"] in {
            "Technical depth",
            "Structure",
            "Specificity",
            "Trade-off reasoning",
            "Communication",
        }


async def test_cannot_complete_without_answering(auth_client):
    session_id = await _create(auth_client)
    await _consume_stream(auth_client, session_id)
    resp = await auth_client.post(f"/sessions/{session_id}/complete")
    assert resp.status_code == 400


async def test_completed_session_rejects_new_answers(auth_client):
    session_id = await _create(auth_client)
    await _consume_stream(auth_client, session_id)
    await auth_client.post(f"/sessions/{session_id}/answers", json={"content": "An answer."})
    await auth_client.post(f"/sessions/{session_id}/complete")

    resp = await auth_client.post(f"/sessions/{session_id}/answers", json={"content": "Another."})
    assert resp.status_code == 409


async def test_completing_twice_is_idempotent(auth_client):
    session_id = await _create(auth_client)
    await _consume_stream(auth_client, session_id)
    await auth_client.post(f"/sessions/{session_id}/answers", json={"content": "An answer."})

    first = await auth_client.post(f"/sessions/{session_id}/complete")
    second = await auth_client.post(f"/sessions/{session_id}/complete")
    assert first.status_code == second.status_code == 200
    assert first.json()["overall"] == second.json()["overall"]


async def test_a_scorecard_that_failed_is_still_paid_for(auth_client, app):
    from app.llm.client import ScriptedProvider, Usage

    class NeverJson(ScriptedProvider):
        async def complete(self, *, system, messages, model):
            return "Great interview!", Usage(model=model, input_tokens=1000, output_tokens=10)

    app.state.llm = NeverJson(delay=0)
    session_id = await _create(auth_client)
    await _consume_stream(auth_client, session_id)
    await auth_client.post(f"/sessions/{session_id}/answers", json={"content": "An answer."})
    before = await _spent(auth_client, session_id)

    assert (await auth_client.post(f"/sessions/{session_id}/complete")).status_code == 503
    assert await _spent(auth_client, session_id) > before


async def test_cannot_complete_another_users_session(auth_client, other_client):
    session_id = await _create(auth_client)
    await _consume_stream(auth_client, session_id)
    await auth_client.post(f"/sessions/{session_id}/answers", json={"content": "An answer."})
    assert (await other_client.post(f"/sessions/{session_id}/complete")).status_code == 404
