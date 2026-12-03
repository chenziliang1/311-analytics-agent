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
    notice_language,
    parse_policy,
    result_parameters,
    result_totals,
    turn_stated,
    unverified_numbers,
    withheld_answer,
)


def query(
    rows, sql="SELECT plant, COUNT(*) FROM widget GROUP BY plant", warning=None, sources=None, result_id=None,
    columns=None,
):
    return ("warehouse_query", {
        "status": "ok", "rows": rows, "row_count": len(rows), "sql": sql, "warning": warning,
        "sources": sources or [], "result_id": result_id, "columns": columns or [],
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
    # Nothing is put to the user by a question.
    assert unverified_numbers("Do you mean plants with more than 2,843?", results) == []


def test_a_second_figure_in_the_sentence_has_to_bear_the_comparison_out():
    both = [query([["north", 3100], ["south", 2843], ["late", 150]])]
    assert unverified_numbers("North made 3,100, more than 2,843 in the south.", both) == []
    assert unverified_numbers("South made 2,843, nearly 3,100.", both) == []
    # A second figure that is not on the side the words say is no comparison.
    assert unverified_numbers("South made more than 2,843 widgets, 150 of them late.", both) == ["more than 2,843"]
    assert unverified_numbers("North made fewer than 3,100 widgets against 2,843 in the south.", both) == []
    assert unverified_numbers("North made fewer than 2,843 widgets against 3,100.", both) == ["fewer than 2,843"]


def test_over_and_under_count_after_a_word_that_has_the_value():
    results = [query([["north", 2843], ["days", 12.5]])]
    assert unverified_numbers("North has over 2,843 widgets.", results) == ["over 2,843"]
    assert unverified_numbers("A total of under 2,843.", results) == ["under 2,843"]
    assert unverified_numbers("North stands at just under 2,843.", results) == ["just under 2,843"]
    assert unverified_numbers("The count exceeds 2,843.", results) == ["exceeds 2,843"]
    # Elsewhere "over" is "across".
    assert unverified_numbers("A mean of 12.5 days, over 2,843 widgets.", results) == []
    assert unverified_numbers("The mean was computed over 2,843 widgets.", results) == []
    # A length of time is a value like any other.
    assert unverified_numbers("An order took over 12.5 days on average.", results) == ["over 12.5"]
    assert unverified_numbers("The mean wait is more than 12.5 days.", results) == ["more than 12.5"]


def test_higher_and_lower_than_are_comparisons_unless_nothing_is_on_that_side():
    results = [query([["north", 987, 12.5], ["south", 400, 3.25]])]
    assert unverified_numbers("North's 987 is higher than 400 in the south.", results) == []
    assert unverified_numbers("North made 987. That is higher than 400.", results) == []
    # Said of a plant whose own figure is in the table and not in the sentence.
    assert unverified_numbers("North is higher than 400.", results) == []
    # Nothing returned is higher than the highest.
    assert unverified_numbers("The north's count is higher than 987.", results) == ["higher than 987"]
    assert unverified_numbers("South's wait is lower than 3.25 days.", results) == ["lower than 3.25"]


def test_a_setting_a_query_returned_is_restated_not_misstated():
    """A target comes back in a row like a count does; "open more than 45 days" restates it."""
    columns = ["plant", "target_days", "late_orders", "pct_within_target"]
    targets = [query([["north", 45, 987, 0.455]], sql="SELECT * FROM plant_targets", columns=columns)]
    assert result_parameters(targets[0][1]) == [45.0]
    assert unverified_numbers("Orders open more than 45 days count as late.", targets) == []
    # What was measured against the target is a measurement, whatever its column is called.
    assert unverified_numbers("North has more than 987 late orders.", targets) == ["more than 987"]
    assert unverified_numbers("More than 45.5% were within target.", targets) == ["More than 45.5%"]
    # The same value under a name that says nothing is a value.
    unnamed = [query([["north", 45, 987]], sql="SELECT * FROM plant_targets", columns=["plant", "d", "n"])]
    assert unverified_numbers("Orders open more than 45 days count as late.", unnamed) == ["more than 45"]
    # A follow-up may restate the target the first query returned.
    assert turn_stated(targets) == [45.0]
    follow_up = "As before, orders open more than 45 days count as late."
    assert unverified_numbers(follow_up, [], ["And now?"], earlier_values=[45, 987, 0.455]) == ["more than 45"]
    earlier = dict(earlier_values=[45, 987, 0.455], earlier_stated=turn_stated(targets))
    assert unverified_numbers(follow_up, [], ["And now?"], **earlier) == []


def test_a_number_grouped_the_german_or_french_way_is_read_that_way():
    """Seen live: asked for German number formatting, the agent wrote the returned 2,843 as "2.843"."""
    results = [query([["all", 2843, 150, 0.2412, 1234567.5]])]
    assert unverified_numbers("Es wurden 2.843 Anfragen eröffnet, 150 sind noch offen.", results) == []
    assert unverified_numbers("Il y a 2 843 demandes.", results) == []
    assert unverified_numbers("Il y a 2\u00a0843 demandes, soit 24,1 % en retard.", results) == []
    assert unverified_numbers("Es sind 2'843 Anfragen, davon 24,12 Prozent verspätet.", results) == []
    assert unverified_numbers("Insgesamt 1.234.567,5 Euro.", results) == []
    # Only where that reading is what a query returned: an invented one is still reported, as written.
    assert unverified_numbers("Es wurden 2.900 Anfragen eröffnet.", results) == ["2.900"]
    assert unverified_numbers("Il y a 2 900 demandes.", results) == ["2 900"]
    assert unverified_numbers("Das sind 31,7 % der Anfragen.", results) == ["31,7"]
    # English grouping is read as before.
    assert unverified_numbers("North made 1,204 widgets.", results) == ["1,204"]
    assert unverified_numbers("South made 2,843 widgets, 150 late.", results) == []
    # The user's own number, written their way.
    assert unverified_numbers("Ja, 2.843 ist richtig.", [], ["Sind es 2.843?"]) == []
    assert unverified_numbers("Ja, 2,843 ist richtig.", [], ["Sind es 2.843?"]) == []
    # And a returned value put as more than it is, is still that.
    assert unverified_numbers("Es wurden more than 2.843 Anfragen eröffnet.", results) == ["more than 2,843"]


def test_a_date_written_with_dots_is_a_date():
    """Seen live: "vom 03.03. bis 31.05.2026" read as the numbers 03.03 and 31.05."""
    results = [query([["all", 2843]])]
    assert unverified_numbers("Vom 03.03. bis 31.05.2026 wurden 2.843 Anfragen eröffnet.", results) == []
    assert unverified_numbers("Zeitraum 03.03.–31.05.26: 2.843 Anfragen. Stand 3.5.2026.", results) == []
    assert stated_numbers("am 31.05.2026 und am 03.03. bis Mai") == []
    # A decimal that ends a sentence is still a number.
    assert unverified_numbers("The mean wait was 12.05. The rest is in the table.", results) == ["12.05"]


def test_two_numbers_under_one_size_are_both_read():
    results = [query([["north", 200], ["south", 300], ["all", 500000], ["east", 250000]])]
    assert stated_numbers("two or three hundred") == [200.0, 300.0]
    assert stated_numbers("between two and three thousand, or two and three hundred") == [2000.0, 3000.0, 2.0, 300.0]
    assert unverified_numbers("Each made two or three hundred.", results) == []
    assert unverified_numbers("Each made four to five hundred.", results) == ["four to five hundred"]
    # A part of a size is a number too.
    assert unverified_numbers("About half a million in all, a quarter of a million in the east.", results) == []
    assert unverified_numbers("About half a million in all.", [query([["all", 2843]])]) == ["half a million"]


def test_a_share_said_in_words_has_to_be_borne_out():
    """Told that "2,800" was in no result, an answer can say "nearly half" next: no digits, the same claim."""
    results = [query([[2843, 150]], sql="SELECT COUNT(*), SUM(late) FROM widget")]
    assert unverified_numbers("Nearly half are late.", results) == ["Nearly half"]
    assert unverified_numbers("About a third of them are late, and two thirds are not.", results) == ["About a third", "two thirds"]
    assert unverified_numbers("The split is fifty-fifty.", results) == ["fifty-fifty"]
    # Two returned values that stand in it, or a returned share that is it.
    assert unverified_numbers("About half are late.", [query([[2843, 1400]])]) == []
    assert unverified_numbers("Roughly half are late.", [query([[2843, 0.48]])]) == []
    assert unverified_numbers("More than a third of them are late.", [query([[2843, 1400]])]) == []
    assert unverified_numbers("Less than a third of them are late.", [query([[2843, 1400]])]) == ["Less than a third"]
    assert unverified_numbers("Three quarters of them shipped on time.", [query([[2843, 2130]])]) == []
    # A share of a column's total, and a share of the rows.
    plants = [query([["north", 987], ["south", 800]])]
    assert unverified_numbers("North made about half of all widgets.", plants) == []
    assert unverified_numbers("Half of the plants beat the target.", [query([["a", 5], ["b", 9], ["c", 7], ["d", 11]])]) == []
    # The user's own word is theirs.
    assert unverified_numbers("No: far less than half.", results, ["Is more than half late?"]) == []


def test_a_multiple_said_in_words_has_to_be_borne_out():
    close = [query([["north", 987], ["south", 800]])]
    assert unverified_numbers("North made twice as many as south.", close) == ["twice"]
    assert unverified_numbers("North made three times as many.", close) == ["three times"]
    assert unverified_numbers("Output doubled, a tenfold rise on last year.", close) == ["doubled", "tenfold"]
    assert unverified_numbers("Output halved.", close) == ["halved"]
    assert unverified_numbers("North made more than 3x the volume.", close) == ["more than 3x"]
    apart = [query([["north", 987], ["south", 480]])]
    assert unverified_numbers("North made twice as many as south; south's output is half of north's.", apart) == []
    assert unverified_numbers("Output more than doubled.", [query([["mar", 400], ["apr", 1000]])]) == []
    assert unverified_numbers("Output nearly tripled.", [query([["mar", 400], ["apr", 1150]])]) == []
    assert unverified_numbers("Output halved.", [query([["mar", 987], ["apr", 500]])]) == []
    # A ratio the query returned: 2.1 is "about double", a count of 2 is not.
    assert unverified_numbers("About double.", [query([["ratio", 2.1]])]) == []
    assert unverified_numbers("About double.", [query([["plants", 2]])]) == ["About double"]


def test_words_that_only_look_like_a_share_or_a_multiple_are_not_one():
    results = [query([[2843, 150]], sql="SELECT COUNT(*), SUM(late) FROM widget")]
    for text in (
        "In the first half of 2026 there were 2,843.",
        "It takes half an hour, or two and a half days at the south plant.",
        "In the third quarter there were 2,843; a quarter of the year was left.",
        "The order was reopened twice, and three times last year.",
        "Please double-check the filter: double counting is possible.",
        "Output did not double, and it is no more than half of the plan.",
        "North is the third plant on the list.",
    ):
        assert unverified_numbers(text, results) == [], text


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
    # So is a share or a multiple said in words, also one with a digit in it.
    worded = correction(["987", "Nearly half", "more than 3x", "over 2,843", "half a million"])
    assert "two returned values: 987, half a million." in worded
    assert "no two returned values bear out: Nearly half, more than 3x." in worded
    assert "more or less than it is: over 2,843." in worded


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


def test_the_notice_is_in_the_language_the_user_asked_in():
    """Seen live: a question in German, and an English sentence where the answer should have been."""
    asked = {
        "de": "Wie viele Widgets wurden in den letzten 90 Tagen gebaut?",
        "fr": "Combien de widgets ont été fabriqués dans les 90 derniers jours ?",
        "es": "¿Cuántos widgets hay en los últimos 90 días?",
        "zh": "过去90天生产了多少个零件？",
        "en": "How many widgets were made in the last 90 days?",
    }
    assert {language: notice_language([question]) for language, question in asked.items()} == {l: l for l in asked}
    results = [query([["north", 41.5]], sources=[DEFECT_SCORE], result_id="r1")]
    notices = {language: withheld_answer(results, [question]) for language, question in asked.items()}
    assert len(set(notices.values())) == 5 and notices["en"] == withheld_answer(results)
    assert notices["de"].startswith("Ich konnte nicht jede Zahl") and "Berechnet aus: Defect score [KB:" in notices["de"]
    assert withheld_answer([], [asked["de"]]).startswith("Ich konnte die Zahlen in meiner Antwort nicht")
    for language, question in asked.items():
        # The tables and the definitions are the same ones, and nothing in the notice is itself flagged.
        assert notices[language].split("\n\n")[1] == "[RESULT:r1]" and "[KB:metric/defect_score]" in notices[language]
        assert unverified_numbers(notices[language], results, [question]) == []
        assert unverified_numbers(withheld_answer([], [question]), [], [question]) == []
    # A language asked for by name wins over the language of the asking.
    assert notice_language(["How many widgets? Answer in German."]) == "de"
    assert notice_language(["Wie viele Widgets? Bitte auf Englisch."]) == "en"
    # A follow-up too short to tell takes the conversation's.
    assert notice_language([asked["de"], "Mai?"]) == "de"
    assert notice_language([asked["de"], "And in May, what was the total?"]) == "en"
    # Nothing to go by, or a language without a notice: English.
    assert notice_language([]) == "en" and notice_language(["Widgets?"]) == "en"
    assert notice_language(["ウィジェットはいくつ作られましたか"]) == "en"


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
