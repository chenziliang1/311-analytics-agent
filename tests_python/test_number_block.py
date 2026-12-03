# -*- coding: utf-8 -*-

"""
An answer with a number nothing accounts for, where such answers are blocked:
written again, and replaced by the results if the second one fails too.

A real strands agent with the app's hooks, a model that says what a script
tells it to, and a widget warehouse that is a dictionary: the second run, the
kept results and the conversation window are strands' own behaviour, and the
ones a hand-written fake would get wrong.
"""

import json

from fastapi.testclient import TestClient
from strands import Agent, tool
from strands.agent.conversation_manager import SlidingWindowConversationManager
from strands.models import Model

from agent_app.agentcore_app import build_app
from agent_app.ai_sdk_adapter import earlier_turn_stated, turn_data_parts
from agent_app.chat import run_agent_turn
from agent_app.number_check import BLOCK, WARN, WITHHELD, WITHHELD_NO_RESULTS
from agent_app.tool_budget import ToolCallBudget
from agent_app.turn_observer import TurnObserver
from agent_app.vendor.vercel_ai_sdk import RequestBody

ROWS = {"by plant": [["north", 1204], ["south", 987]], "total": [[2191]]}


class Scripted(Model):
    """Each model call takes the next step: a dict is a warehouse_query call, a string is text."""

    def __init__(self, *steps):
        self.steps = list(steps)
        #: The conversation each call was made with.
        self.seen = []

    def update_config(self, **kwargs):
        pass

    def get_config(self):
        return {}

    async def structured_output(self, *args, **kwargs):  # pragma: no cover - not used
        raise NotImplementedError
        yield

    async def stream(self, messages, tool_specs=None, system_prompt=None, **kwargs):
        self.seen.append(list(messages))
        step = self.steps.pop(0)
        yield {"messageStart": {"role": "assistant"}}
        if isinstance(step, dict):
            use = {"toolUseId": f"t{len(self.seen)}", "name": "warehouse_query"}
            yield {"contentBlockStart": {"start": {"toolUse": use}}}
            yield {"contentBlockDelta": {"delta": {"toolUse": {"input": json.dumps(step)}}}}
            yield {"contentBlockStop": {}}
            yield {"messageStop": {"stopReason": "tool_use"}}
        else:
            yield {"contentBlockStart": {"start": {}}}
            yield {"contentBlockDelta": {"delta": {"text": step}}}
            yield {"contentBlockStop": {}}
            yield {"messageStop": {"stopReason": "end_turn"}}
        usage = {"inputTokens": 10, "outputTokens": 5, "totalTokens": 15}
        yield {"metadata": {"usage": usage, "metrics": {"latencyMs": 1}}}


@tool
def warehouse_query(intent: str, user_id: str = "", session_id: str = "") -> dict:
    """Ask the widget warehouse."""
    rows = ROWS[intent]
    output = {
        "status": "ok",
        "sql": f"SELECT plant, n FROM widgets /* {intent} */",
        "columns": ["plant", "n"],
        "rows": rows,
        "row_count": len(rows),
    }
    return {"status": "success", "content": [{"text": json.dumps(output)}]}


def agent_saying(*steps):
    model = Scripted(*steps)
    agent = Agent(
        model=model,
        system_prompt="You answer questions about widgets.",
        tools=[warehouse_query],
        callback_handler=None,
        conversation_manager=SlidingWindowConversationManager(window_size=12),
        hooks=[ToolCallBudget(), TurnObserver()],
    )
    return agent, model


def body(earlier_pairs=0, question="Widgets by plant?"):
    messages = []
    for i in range(earlier_pairs):
        messages += [
            {"id": f"u{i}", "role": "user", "parts": [{"type": "text", "text": f"question {i}"}]},
            {"id": f"a{i}", "role": "assistant", "parts": [{"type": "text", "text": f"answer {i}"}]},
        ]
    messages.append({"id": "u", "role": "user", "parts": [{"type": "text", "text": question}]})
    return RequestBody(id="c", messages=messages)


BY_PLANT = {"intent": "by plant"}
INVENTED = "North made 1,204, south 987, and 5,555 came from elsewhere.\n\n[RESULT:r1]"
CLEAN = "North made 1,204 and south 987.\n\n[RESULT:r1]"


def test_where_numbers_are_only_flagged_the_answer_is_shown_as_written():
    agent, model = agent_saying(BY_PLANT, INVENTED)
    result = run_agent_turn(agent, body(), numbers=WARN)
    assert result.answer == INVENTED and result.unverified_numbers == ["5,555"]
    assert (result.number_retries, result.blocked_numbers, result.withheld) == (0, [], False)
    assert len(model.seen) == 2  # the query, the answer: nothing ran again


def test_an_answer_with_nothing_to_flag_is_not_written_again():
    agent, model = agent_saying(BY_PLANT, CLEAN)
    result = run_agent_turn(agent, body(), numbers=BLOCK)
    assert result.answer == CLEAN and (result.number_retries, result.withheld) == (0, False)
    assert len(model.seen) == 2


def test_a_blocked_answer_is_written_again_and_the_second_one_is_shown():
    agent, model = agent_saying(BY_PLANT, INVENTED, CLEAN)
    events = []
    result = run_agent_turn(agent, body(), events.append, "ada", BLOCK)
    assert result.answer == CLEAN
    assert (result.number_retries, result.blocked_numbers, result.withheld) == (1, ["5,555"], False)
    # Nothing is flagged in what the user sees, and nothing of the first answer is in it.
    assert result.unverified_numbers == [] and "5,555" not in json.dumps(result.to_json()["answer"])
    # The second run was told which numbers, as the next message of the same conversation.
    told = model.seen[-1][-1]["content"][0]["text"]
    assert "5,555" in told and "not shown to the user" in told
    assert model.seen[-1][-2]["content"][0]["text"] == INVENTED
    # The first run's result is still the turn's: its table goes to the browser.
    assert [t["result_id"] for t in result.tables] == ["r1"] and result.values == [1204.0, 987.0]
    # Both runs were paid for, and the user saw why the turn took longer.
    assert (result.input_tokens, result.output_tokens) == (30, 15)
    assert [e["phase"] for e in events] == ["thinking", "warehouse_query", "answering", "checking"]


def test_the_second_run_may_query_for_the_number_and_result_ids_go_on_counting():
    agent, model = agent_saying(BY_PLANT, "About 2,500 in total.", {"intent": "total"}, "2,191 in total.\n\n[RESULT:r2]")
    result = run_agent_turn(agent, body(), numbers=BLOCK)
    assert result.answer == "2,191 in total.\n\n[RESULT:r2]" and result.number_retries == 1
    assert [t["result_id"] for t in result.tables] == ["r1", "r2"]
    # The observer is back to starting each turn empty.
    assert TurnObserver.of(agent).continuing is False


def test_a_second_answer_that_fails_too_is_replaced_by_the_results():
    agent, model = agent_saying(BY_PLANT, "About 2,500 in total.", "About 2,600 in total.")
    result = run_agent_turn(agent, body(), numbers=BLOCK)
    assert result.answer == f"{WITHHELD}\n\n[RESULT:r1]"
    assert (result.withheld, result.number_retries, result.blocked_numbers) == (True, 1, ["2,500"])
    assert result.unverified_numbers == [] and [t["result_id"] for t in result.tables] == ["r1"]
    assert len(model.seen) == 3  # one more try, not a loop


def test_the_notice_is_in_the_language_of_the_question():
    """Seen live: a question in German, withheld with an English sentence."""
    question = "Wie viele Widgets wurden in den beiden Werken gebaut?"
    agent, model = agent_saying(BY_PLANT, "Etwa 2.500 insgesamt.", "Etwa 2.600 insgesamt.")
    result = run_agent_turn(agent, body(question=question), numbers=BLOCK)
    assert result.withheld and result.blocked_numbers == ["2.500"]
    assert result.answer.startswith("Ich konnte nicht jede Zahl") and result.answer.endswith("[RESULT:r1]")
    # Written the German way, what the query returned is not held back at all.
    agent, model = agent_saying(BY_PLANT, "Nord baute 1.204 und Süd 987.\n\n[RESULT:r1]")
    result = run_agent_turn(agent, body(question=question), numbers=BLOCK)
    assert (result.withheld, result.number_retries) == (False, 0) and result.answer.startswith("Nord baute 1.204")


def test_with_no_result_to_show_the_user_is_asked_to_ask_again():
    """The Nova failure, blocked: numbers with no query behind them at all."""
    agent, model = agent_saying("That rose to 1,530 last month.", "It was 1,530, as I said.")
    result = run_agent_turn(agent, body(), numbers=BLOCK)
    assert result.answer == WITHHELD_NO_RESULTS and result.withheld and result.tables == []


def test_a_second_run_that_fails_leaves_the_results():
    agent, model = agent_saying(BY_PLANT, "About 2,500 in total.")  # nothing scripted for the second run
    result = run_agent_turn(agent, body(), numbers=BLOCK)
    assert result.answer == f"{WITHHELD}\n\n[RESULT:r1]" and result.withheld


def test_the_answer_is_read_in_a_conversation_longer_than_the_agents_window():
    """
    The agent keeps 12 messages and drops the rest once a run is over. With
    six earlier exchanges the reply used to be looked for past the end of the
    list, and the user got the no-answer message.
    """
    for pairs in (2, 6, 7, 10):
        agent, model = agent_saying(BY_PLANT, CLEAN)
        result = run_agent_turn(agent, body(pairs), numbers=BLOCK)
        assert result.answer == CLEAN, pairs
        assert len(agent.messages) <= 12
    # And a second run in such a conversation is read the same way.
    agent, model = agent_saying(BY_PLANT, INVENTED, CLEAN)
    result = run_agent_turn(agent, body(7), numbers=BLOCK)
    assert (result.answer, result.number_retries) == (CLEAN, 1)


class Points:
    def __init__(self):
        self.points = []

    def put(self, name, value, unit="Count", dimensions=None):
        self.points.append((name, value))


def post(agent, numbers):
    metrics = Points()
    reply = TestClient(build_app(lambda: agent, metrics, numbers=numbers)).post("/invocations", json=body().model_dump())
    return reply.json(), dict(metrics.points)


def test_the_container_blocks_when_told_to_and_counts_what_it_did():
    reply, points = post(agent_saying(BY_PLANT, INVENTED, CLEAN)[0], BLOCK)
    assert reply["answer"] == CLEAN and reply["blocked_numbers"] == ["5,555"]
    assert (points["UnverifiedNumberTurns"], points["NumberCheckRetries"], points["WithheldAnswers"]) == (1, 1, 0)

    reply, points = post(agent_saying(BY_PLANT, "About 2,500.", "About 2,600.")[0], BLOCK)
    assert reply["withheld"] is True and reply["answer"].startswith(WITHHELD)
    assert (points["UnverifiedNumberTurns"], points["NumberCheckRetries"], points["WithheldAnswers"]) == (1, 1, 1)

    reply, points = post(agent_saying(BY_PLANT, INVENTED)[0], WARN)
    assert reply["answer"] == INVENTED and reply["unverified_numbers"] == ["5,555"]
    assert (points["UnverifiedNumberTurns"], points["NumberCheckRetries"], points["WithheldAnswers"]) == (1, 0, 0)

    reply, points = post(agent_saying(BY_PLANT, CLEAN)[0], BLOCK)
    assert (points["UnverifiedNumberTurns"], points["NumberCheckRetries"], points["WithheldAnswers"]) == (0, 0, 0)


def test_the_turn_part_carries_what_the_next_turn_checks_against():
    parts = turn_data_parts("ok", [], [], values=[1204.0], stated=[500.0])
    assert parts == [("turn", {"status": "ok", "warnings": [], "unverified": [], "values": [1204.0], "stated": [500.0]})]
    held = turn_data_parts("ok", [], [], blocked=["987"], withheld=True)[0][1]
    assert (held["blocked"], held["withheld"]) == (["987"], True)

    earlier = RequestBody(id="c", messages=[
        {"id": "u0", "role": "user", "parts": [{"type": "text", "text": "Plants over 500?"}]},
        {"id": "a0", "role": "assistant", "parts": [
            {"type": "text", "text": "North."},
            {"type": "data-turn", "data": {"status": "ok", "values": [612], "stated": [500, "x", True]}},
        ]},
        {"id": "u1", "role": "user", "parts": [{"type": "text", "text": "And now?"}]},
    ])
    assert earlier_turn_stated(earlier) == [500.0]


def test_a_follow_up_may_repeat_what_the_first_turns_query_stated():
    """Through the whole turn: the threshold comes back with the history, and the answer is not held."""
    earlier = RequestBody(id="c", messages=[
        {"id": "u0", "role": "user", "parts": [{"type": "text", "text": "Which plants are big?"}]},
        {"id": "a0", "role": "assistant", "parts": [
            {"type": "text", "text": "North."},
            {"type": "data-turn", "data": {"status": "ok", "values": [1204], "stated": [900]}},
        ]},
        {"id": "u1", "role": "user", "parts": [{"type": "text", "text": "Remind me of the cut-off?"}]},
    ])
    agent, model = agent_saying("Plants with at least 900 widgets; north has 1,204.")
    result = run_agent_turn(agent, earlier, numbers=BLOCK)
    assert result.answer == "Plants with at least 900 widgets; north has 1,204." and result.number_retries == 0
