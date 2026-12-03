# -*- coding: utf-8 -*-

"""
The real pieces the runner is handed: the chat endpoint, the database, the judge.

Kept apart from ``runner.py`` so that everything scoring-related is testable
without a model, a database, or a web app.
"""

import json
import time

from ..results import expand_result_refs
from ..turn_observer import TurnObserver, summarize
from .runner import Turn


def _sse_text(body: str) -> str:
    """The answer text out of an AI SDK data stream."""
    parts = []
    for line in body.splitlines():
        if not line.startswith("data: "):
            continue
        try:
            event = json.loads(line[6:])
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict) and event.get("type") == "text-delta":
            parts.append(event.get("delta", ""))
    return "".join(parts)


def _sse_turn(body: str) -> dict | None:
    """The ``turn`` data part out of an AI SDK data stream: what the app says about its own answer."""
    for line in body.splitlines():
        if not line.startswith("data: "):
            continue
        try:
            event = json.loads(line[6:])
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict) and event.get("type") == "data-turn" and isinstance(event.get("data"), dict):
            return event["data"]
    return None


def _tool_payload(block: dict) -> dict | None:
    for part in block.get("content", []):
        if isinstance(part.get("json"), dict):
            return part["json"]
        if "text" in part:
            try:
                data = json.loads(part["text"])
            except (json.JSONDecodeError, TypeError):
                continue
            if isinstance(data, dict):
                return data
    return None


def tool_activity(messages: list[dict]) -> tuple[list[tuple[str, dict]], list[dict]]:
    """
    Tool calls, and the parsed output of every warehouse_query call, from the
    agent's message list. Outputs are paired to calls by tool use id.
    """
    calls, names = [], {}
    outputs = []
    for message in messages:
        for block in message.get("content", []):
            if "toolUse" in block:
                use = block["toolUse"]
                calls.append((use["name"], use.get("input", {})))
                names[use["toolUseId"]] = use["name"]
            if "toolResult" in block:
                result = block["toolResult"]
                if names.get(result.get("toolUseId")) == "warehouse_query":
                    payload = _tool_payload(result)
                    if payload is not None:
                        outputs.append(payload)
    return calls, outputs


#: The login every graded question is asked as: what tells graded queries
#: from real ones in the audit log, and what a scoped deployment has to name
#: in TENANT_INTERNAL_USERS (``tenant_check.asker_refusal``).
EVAL_USER = "golden-set-eval"


def app_chat():  # pragma: no cover - drives the real agent
    """A ``Chat`` that posts to ``/api/chat`` in process, as the browser does."""
    import sys

    from fastapi.testclient import TestClient

    from ..api import one
    from ..paths import path_enum

    # The web app lives in the repo's top-level api/, outside the package, so
    # it is only importable with the repo root on the path. A console script
    # does not put it there.
    root = str(path_enum.dir_project_root)
    if root not in sys.path:
        sys.path.insert(0, root)
    from api.index import app

    client = TestClient(app)
    # The browser keeps each answer's ``turn`` part and sends it back with
    # the history: it is how a later turn's numbers are checked against what
    # earlier queries returned. Kept here by the answer it came with.
    turn_parts: dict[str, dict] = {}

    def chat(conversation: list[tuple[str, str]]) -> Turn:
        messages = [
            {
                "id": f"m{i}",
                "role": role,
                "parts": [{"type": "text", "text": text}]
                + ([{"type": "data-turn", "data": turn_parts[text]}] if role == "assistant" and text in turn_parts else []),
            }
            for i, (role, text) in enumerate(conversation)
        ]
        started = time.monotonic()
        # Named, so the audit log tells graded queries from real ones.
        response = client.post(
            "/api/chat",
            json={"id": "eval", "messages": messages},
            headers={"x-lens-user": EVAL_USER},
        )
        seconds = time.monotonic() - started
        # The endpoint resets the agent's history to the request's, so what is
        # left in it now is exactly this turn's tool activity plus that history.
        calls, outputs = tool_activity(one.agent.messages)
        # The history holds the model's preview of each result; the observer
        # kept the whole of it, which is what the grader compares. The judge
        # reads the answer as the user sees it: with the referenced tables.
        observer = TurnObserver.of(one.agent)
        answer = _sse_text(response.text)
        if observer is not None:
            outputs = [out for name, out in observer.results if name == "warehouse_query"]
            answer = expand_result_refs(answer, summarize(observer.results)["tables"])
        part = _sse_turn(response.text)
        if part is not None:
            turn_parts[answer] = part
        return Turn(
            answer=answer,
            seconds=seconds,
            tool_calls=calls,
            query_outputs=outputs,
            unverified=[str(n) for n in part.get("unverified") or []] if part is not None else None,
            blocked=[str(n) for n in (part or {}).get("blocked") or []],
            withheld=bool((part or {}).get("withheld")),
        )

    return chat


def db_reference():  # pragma: no cover - needs the database
    from ..api import one
    from ..sql_guard import transpile_sql
    from ..sql_utils import fetch_rows

    def reference(sql: str) -> tuple[list[str], list[list]]:
        # References are PostgreSQL; on Snowflake they get the same
        # translation as the agent's queries, so a translation bug cannot
        # make the agent look right or wrong on its own.
        # As the role that sees every tenant: where the connection logs in
        # as a role that sees none, a reference read as it would be empty.
        result = fetch_rows(
            one.internal_engine,
            transpile_sql(sql, one.sql_dialect),
            max_rows=500,
            timeout_seconds=120,
            **one.config.tenant_access.internal_run_as,
        )
        if result.error:
            # Into the eval's report, an artifact anyone may download: what
            # failed, not the database's sentence.
            raise RuntimeError(f"reference query failed: {result.failure}")
        return result.columns, result.rows

    return reference


def model_judge():  # pragma: no cover - calls a model
    from strands import Agent

    from ..api import one
    from .judge import JUDGE_SYSTEM_PROMPT

    config = one.config
    same_as_writer = (config.eval_judge_provider, config.eval_judge_model_id) == (
        config.sql_writer_provider,
        config.sql_writer_model_id,
    )
    model = one.new_model(
        provider=config.eval_judge_provider,
        model_id=config.eval_judge_model_id,
        # The writer's setting already knows whether this model takes a
        # temperature; any other judge has its own, the reproducible 0
        # unless told otherwise.
        temperature=config.sql_writer_temperature if same_as_writer else config.eval_judge_temperature,
        cache_conversation=False,
    )

    def judge(request: str) -> str:
        agent = Agent(model=model, system_prompt=JUDGE_SYSTEM_PROMPT, tools=[], callback_handler=None)
        return str(agent(request))

    return judge
