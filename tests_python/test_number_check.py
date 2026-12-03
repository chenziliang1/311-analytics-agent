# -*- coding: utf-8 -*-

"""
The live answer check, against a fictional widget shop.
"""

import pytest

from agent_app.chat import ChatResult
from agent_app.eval.grounding import stated_numbers
from agent_app.number_check import (
    BLOCK,
    WARN,
    WITHHELD,
    WITHHELD_NO_RESULTS,
    correction,
    instruction_parameters,
    parse_policy,
    result_totals,
    turn_stated,
    unverified_numbers,
    withheld_answer,
)


def query(rows, sql="SELECT plant, COUNT(*) FROM widget GROUP BY plant", warning=None, sources=None, result_id=None):
    return ("warehouse_query", {
        "status": "ok", "rows": rows, "row_count": len(rows), "sql": sql, "warning": warning,
        "sources": sources or [], "result_id": result_id,
    })


DEFECT_SCORE = {
    "id": "metric/defect_score",
    "title": "Defect score",
    "text": "Promoters minus detractors, -100 to 100. Plants under 150K widgets a year are left out.",
    "citation": "[KB:metric/defect_score]",
}


def test_numbers_the_query_returned_pass():
    results = [query([["north", 1204], ["south", 0.346]])]
    assert unverified_numbers("North made 1,204 widgets; south's rate is 34.6%.", results) == []


def test_a_number_no_query_returned_is_flagged():
    results = [query([["north", 1204]])]
    assert unverified_numbers("North made 1,204 widgets and south made 987.", results) == ["987"]


def test_no_query_at_all_flags_every_data_number():
    """The Nova failure: a follow-up answered from memory, with fresh numbers."""
    assert unverified_numbers("That rose to 1,530 last month.", []) == ["1,530"]


def test_numbers_the_user_asked_about_are_not_new():
    conversation = ["How many widgets?", "And as a share of 5,000?"]
    assert unverified_numbers("1,204 of 5,000.", [], conversation, earlier_values=[1204]) == []


def test_an_earlier_turns_query_values_are_evidence_but_its_answer_text_is_not():
    """A number invented in turn one must not be verified in turn two by having been said."""
    earlier_answer = "North made 1,530 widgets."  # 1,530 came from nowhere
    assert unverified_numbers("Still 1,530 in the north.", [], ["How many?", "And now?"], earlier_values=[1204]) == ["1,530"]
    # What turn one's query actually returned is.
    assert unverified_numbers("Still 1,204 in the north.", [], ["How many?", "And now?"], earlier_values=[1204]) == []
    assert earlier_answer  # the text alone never whitelists


def test_numbers_in_the_query_or_its_warning_are_evidence():
    results = [query([["north", 12]], sql="SELECT ... WHERE weight > 250", warning="Only the first 5000 rows were returned.")]
    assert unverified_numbers("Widgets over 250 g, capped at 5000 rows.", results) == []


def test_chart_spec_numbers_count_as_handed_over():
    results = [query([["north", 1204]]), ("visualize", {"status": "ok", "spec": {"height": 320}})]
    assert unverified_numbers("1,204 widgets, chart at 320 px.", results) == []


def test_one_step_arithmetic_on_two_results_is_not_flagged():
    """A ratio, a difference, a share: the agent doing its job, not inventing."""
    results = [query([["north", 1200], ["south", 300], ["rate_a", 0.784], ["rate_b", 0.58]])]
    answer = "North made 1,200, 4.0 times south's 300, so 900 more; south is 20% of north. The gap is 20.4 points."
    assert unverified_numbers(answer, results) == []


def test_two_steps_of_arithmetic_are_still_flagged():
    """Past one step the number needs a query of its own: the warehouse does that arithmetic exactly."""
    results = [query([["north", 1200], ["south", 300], ["east", 500]])]
    # (1200 - 300) / 500 needs a difference and then a ratio.
    assert unverified_numbers("The north-south gap is 1.8 times east's output.", results) == ["1.8"]


def test_a_columns_total_and_a_share_of_it_are_accounted_for():
    """Four channels and "633 in total": the sum of a column the user is looking at."""
    results = [query([["phone", 301], ["web", 187], ["app", 96], ["walk-in", 49]])]
    answer = "633 complaints in total; phone is 301, or 47.6% of them. Phone and web together are 488."
    assert unverified_numbers(answer, results) == []
    # A total that is not the column's is still a number from nowhere.
    assert unverified_numbers("640 complaints in total.", results) == ["640"]


def test_a_rows_total_is_accounted_for():
    """Three buckets side by side in one row, and the answer adds them up."""
    results = [query([["reopened", 12004, 5210, 2555]])]
    assert unverified_numbers("19,769 reopens in all.", results) == []
    assert result_totals(results[0][1]) == [19769.0]


def test_running_totals_stop_at_the_top_of_a_ranking():
    rows = [[f"plant {i}", 100 + i] for i in range(40)]
    totals = result_totals({"rows": rows})
    assert sum(100 + i for i in range(3)) in totals       # the top three
    assert sum(100 + i for i in range(40)) in totals      # the whole column
    assert sum(100 + i for i in range(25)) not in totals  # not every prefix of a long table


def test_what_a_definition_states_is_not_new():
    """The scale and the cut-off are in the definition the query was built from."""
    results = [query([["north", 41.5]], sources=[DEFECT_SCORE])]
    answer = "North scores 41.5 on a scale from -100 to 100, among plants making at least 150,000 widgets."
    assert unverified_numbers(answer, results) == []
    assert unverified_numbers("North scores 41.5 out of 250.", results) == ["250"]


def test_a_threshold_is_recognized_however_it_is_written():
    results = [query([["north", 0.31]], sql="SELECT plant, rate FROM plant_rates WHERE rate > 0.2 AND widgets >= 150000")]
    answer = "North, at 31%, is the only plant over the 20% line among those with 150K widgets or more."
    assert unverified_numbers(answer, results) == []


def test_a_range_of_percentages_reads_both_ends_as_percentages():
    results = [query([["phone", 0.674], ["web", 0.681]])]
    assert unverified_numbers("Agreement is 67–68% on both channels.", results) == []
    assert unverified_numbers("Agreement is 67 to 68 percent on both.", results) == []
    assert unverified_numbers("Agreement is 77–78% on both channels.", results) == ["77", "78%"]


def test_a_number_written_with_its_size_matches_the_value():
    results = [query([["all", 1204000], ["defects", 38500]])]
    assert unverified_numbers("About 1.2 million widgets, 38.5K of them defective.", results) == []
    assert unverified_numbers("About 2.2 million widgets.", results) == ["2.2 million"]


def test_what_an_earlier_turns_query_stated_is_evidence():
    """A follow-up repeats the threshold the first turn's query filtered on."""
    first = [query([["north", 612]], sql="SELECT plant, n FROM plants GROUP BY plant HAVING SUM(n) >= 500")]
    assert turn_stated(first) == [500.0]
    follow_up = "Of the plants with at least 500 widgets, north still leads."
    assert unverified_numbers(follow_up, [], ["And now?"]) == ["500"]
    assert unverified_numbers(follow_up, [], ["And now?"], earlier_stated=turn_stated(first)) == []


def test_a_change_measured_against_where_it_started_is_one_step():
    results = [query([["jan", 400], ["feb", 500]])]
    assert unverified_numbers("Up 25% from 400 in January to 500 in February.", results) == []
    assert unverified_numbers("Back to 400 would be a 20% drop.", results) == []
    assert unverified_numbers("Up 35% from 400 to 500.", results) == ["35%"]


def test_a_question_put_to_the_user_states_nothing():
    """The agent asking which window is meant is not the agent claiming 90 of anything."""
    asked = "Do you mean the last 30 days, the last 90 days, or the last 12 months?"
    assert unverified_numbers(asked, []) == []
    assert unverified_numbers("**Which period: the last 90 days or the last 180?** I can do either.", []) == []
    # What is stated next to the question still is.
    assert unverified_numbers("Total was 5,555. Did you want the last 90 days instead?", []) == ["5,555"]
    assert unverified_numbers("The rate is 30.5 across 900 rows. Is 120 days ok?", []) == ["30.5", "900"]
    # A statement with a question mark on it is a statement.
    assert unverified_numbers("North made 987, right?", []) == ["987"]
    assert unverified_numbers("North made 987 widgets: is that what you expected?", []) == ["987"]


def test_a_number_the_user_wrote_out_is_theirs_too():
    """Seen live: "the last ninety days" in the question, "90" in the answer, and an answer held back for it."""
    results = [query([["all", 2843]])]
    answer = "2,843 widgets were made in the last 90 days."
    assert unverified_numbers(answer, results, ["How many widgets lately?"]) == ["90"]
    assert unverified_numbers(answer, results, ["How many widgets in the last 90 days?"]) == []
    assert unverified_numbers(answer, results, ["How many widgets in the last ninety days?"]) == []
    longer = "None of the 250 plants made 1,005, and 90% made fewer than 120."
    asked = ["Of our two hundred and fifty plants, did any make one thousand and five? Do ninety percent stay under "
             "a hundred and twenty?"]
    assert unverified_numbers(longer, [], asked) == []
    # A share may be taken against it, as against one written in digits.
    assert unverified_numbers("That is 71.1 a line.", results, ["Split across our forty lines?"]) == []
    assert stated_numbers("between ninety and one hundred twenty days, in twenty twenty-six") == [90.0, 120.0, 20.0, 26.0]


def test_words_that_only_look_like_a_number_are_not_one():
    results = [query([["north", 1204], ["south", 980], ["east", 700]])]
    # "which one" is not a 1 to add to what came back.
    assert unverified_numbers("North made 1,205.", results, ["Which one made the most?"]) == ["1,205"]
    assert unverified_numbers("North made 1,205.", results, ["And with 1 more?"]) == []
    assert unverified_numbers("About 1,000 widgets.", [], ["Thousands of widgets, or a few hundred?"]) == ["1,000"]
    assert stated_numbers("someone made hundreds, nobody a hundredth") == []


def test_a_number_the_answer_writes_out_is_read_like_one_in_digits():
    results = [query([["north", 2843], ["late", 0.25]])]
    assert unverified_numbers("North made about three thousand widgets.", results) == ["three thousand"]
    assert unverified_numbers("Forty percent were late.", results) == ["Forty percent"]
    # Written out and right: the value, a share of it, a count too small to be a result.
    assert unverified_numbers("North made two thousand eight hundred and forty-three.", results) == []
    assert unverified_numbers("Twenty-five percent were late, at three plants on twenty-four lines.", results) == []
    # The user's own, and a parameter the query set, however each was written.
    assert unverified_numbers("In ninety days.", results, ["How many in the last 90 days?"]) == []
    assert unverified_numbers("Plants under a hundred and fifty thousand are left out.", [query([], sources=[DEFECT_SCORE])]) == []
    # Not numbers: see test_words_that_only_look_like_a_number_are_not_one. Nor is a place in a row.
    assert unverified_numbers("Which one? Thousands were made, a few hundred late.", results) == []
    assert unverified_numbers("North is the forty-second plant on the list.", results) == []
    # Reported as the number was written, without the article of what it counts.
    assert unverified_numbers("Over a ninety-day window, a hundred plants ran.", results) == ["ninety", "a hundred"]


def test_a_returned_value_put_as_more_or_less_than_it_is():
    """Seen live: the query returned 2,843 and the rewritten answer said "more than 2,843"."""
    results = [query([["north", 2843], ["late", 0.2412], ["scrap", 0.25]])]
    assert unverified_numbers("North made more than 2,843 widgets.", results) == ["more than 2,843"]
    assert unverified_numbers("Nearly 2,843 widgets in the last 12 months.", results) == ["Nearly 2,843"]
    assert unverified_numbers("Scrap was just over 25%.", results) == ["just over 25%"]
    # True of the value behind a rounded one, and of a value that is the ceiling.
    assert unverified_numbers("More than 24% were late.", results) == []
    assert unverified_numbers("No more than 2,843 widgets.", results) == []
    # A threshold the user or the query set is being restated.
    assert unverified_numbers("Plants with more than 2,843 widgets.", results, ["Which made more than 2,843?"]) == []
    filtered = [query([["north", 2843]], sql="SELECT plant, n FROM t WHERE n > 2843")]
    assert unverified_numbers("Plants with more than 2,843 widgets.", filtered) == []
    # A length of time is a target or a window being applied, also when a query returned it.
    targets = [query([["north", 45]], sql="SELECT plant, target_days FROM plants")]
    assert unverified_numbers("Orders open more than 45 days count as late.", targets) == []
    assert unverified_numbers("North has more than 45 late orders.", targets) == ["more than 45"]
    # Two figures in one sentence may be a comparison; "over" may be "across".
    both = [query([["north", 3100], ["south", 2843]])]
    assert unverified_numbers("North made 3,100, more than 2,843 in the south.", both) == []
    assert unverified_numbers("A gap of 3 points, over 2,843 widgets.", results) == []
    # Nothing is put to the user by a question.
    assert unverified_numbers("Do you mean plants with more than 2,843?", results) == []


def test_the_agents_own_instructions_are_not_data():
    assert unverified_numbers("I answer questions about 311 requests.", []) == ["311"]
    assert unverified_numbers("I answer questions about 311 requests.", [], instructions="You analyse 311 data.") == []


def test_a_share_in_the_instructions_is_a_figure_about_the_data():
    told = "You analyse 311 data for 120 shops. About 8% of widgets are scrap. Give at most 8 rows, within 60 days."
    assert unverified_numbers("I cover 120 shops and look back 60 days.", [], instructions=told) == []
    # Neither the share itself nor the stray 8 accounts for a share in an answer.
    assert unverified_numbers("About 8% of widgets are scrap.", [], instructions=told) == ["8%"]
    assert unverified_numbers("About eight percent are scrap.", [], instructions=told) == ["eight percent"]
    # A query that returns it does.
    assert unverified_numbers("About 8% of widgets are scrap.", [query([["scrap", 0.08]])], instructions=told) == []
    assert instruction_parameters(told) == told.replace("8%", " ")


def test_the_policy_is_warn_unless_block_and_a_misspelling_is_an_error():
    assert (parse_policy(None), parse_policy(""), parse_policy(" Block "), parse_policy("warn")) == (WARN, WARN, BLOCK, WARN)
    with pytest.raises(ValueError, match="UNVERIFIED_NUMBERS"):
        parse_policy("blok")


def test_the_correction_names_the_numbers():
    text = correction(["987", "41.2%"])
    assert "987, 41.2%" in text and "not shown to the user" in text
    # Seen live: told that 2,800 was in no result, the agent wrote "more than 2,843" for exactly 2,843.
    assert "written as it was returned" in text
    # A returned value put as more than it is, is named as that, apart from the numbers nothing returned.
    both = correction(["987", "more than 2,843", "three thousand"])
    assert "in no query result, and are not one step of arithmetic on two returned values: 987, three thousand." in both
    assert "more or less than it is: more than 2,843." in both
    only = correction(["nearly 2,843"])
    assert "in no query result" not in only.split("\n\n")[0] and "nearly 2,843." in only


def test_a_withheld_answer_is_the_results_the_charts_and_the_definitions():
    chart = "```chart\n{\"type\": \"bar\"}\n```"
    results = [
        query([["north", 41.5]], sources=[DEFECT_SCORE], result_id="r1"),
        ("warehouse_query", {"status": "sql_error", "rows": [], "result_id": None}),
        query([["south", 12.0]], sources=[DEFECT_SCORE], result_id="r2"),
        ("visualize", {"status": "ok", "block": chart}),
    ]
    assert withheld_answer(results) == "\n\n".join([
        WITHHELD, "[RESULT:r1]", "[RESULT:r2]", chart, "Computed from: Defect score [KB:metric/defect_score]",
    ])
    # The replacement is itself an answer nothing is flagged in.
    assert unverified_numbers(withheld_answer(results), results) == []
    assert withheld_answer([]) == WITHHELD_NO_RESULTS


def test_a_bare_year_is_a_date_not_a_result():
    """"May 2026" and "2025-06-01" are the data's own calendar, never a figure to verify."""
    assert unverified_numbers("Volume peaked in May 2026, up from 2025-06-01; 1,204 that month.", [query([["m", 1204]])]) == []


def test_empty_answer():
    assert unverified_numbers("", [query([["n", 1]])]) == []


def test_each_number_listed_once():
    assert unverified_numbers("987, then 987 again.", []) == ["987"]


def test_chat_result_round_trips_the_flagged_numbers():
    result = ChatResult("a", "", unverified_numbers=["987"])
    assert ChatResult.from_json(result.to_json()).unverified_numbers == ["987"]
    assert ChatResult.from_json({"answer": "a"}).unverified_numbers == []


def test_chat_result_round_trips_what_the_check_did():
    result = ChatResult("a", "", stated=[500.0], number_retries=1, blocked_numbers=["987"], withheld=True)
    assert ChatResult.from_json(result.to_json()) == result
    # A container one release behind sends none of them.
    old = ChatResult.from_json({"answer": "a"})
    assert (old.stated, old.number_retries, old.blocked_numbers, old.withheld) == ([], 0, [], False)
