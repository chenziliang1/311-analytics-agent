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


def test_a_share_of_a_result_with_several_rows_is_said_of_the_row_it_is_true_of():
    """
    With four rows some share of the rows is always there (a quarter, half,
    three quarters), and that used to bear out any share at all. A sentence
    that names a row is held to that row.
    """
    columns = ["plant", "widgets"]
    plants = [query([["north", 987], ["south", 800], ["east", 1900], ["west", 50]], columns=columns)]
    assert unverified_numbers("North made about half of all widgets.", plants) == ["about half"]
    assert unverified_numbers("East made about half of all widgets.", plants) == []
    assert unverified_numbers("North made about a quarter of the widgets.", plants) == []
    assert unverified_numbers("North made a third of the widgets.", plants) == ["a third"]
    # One named row against another, and never against whichever row fits.
    assert unverified_numbers("North made twice as many as south.", plants) == ["twice"]
    assert unverified_numbers("East made nearly twice as many as north.", plants) == []
    # The named rows together.
    assert unverified_numbers("North and east together made more than three quarters of all widgets.", plants) == []
    together = "North and south together made more than three quarters of all widgets."
    assert unverified_numbers(together, plants) == ["more than three quarters"]
    # No row named: a share of the rows is what is meant, as before.
    assert unverified_numbers("Half of the plants made fewer widgets than north.", plants) == []
    # A row that is the total of the others is the whole, not one more part.
    rollup = [query([["north", 500], ["south", 300], ["east", 200], [None, 1000]], columns=columns)]
    assert unverified_numbers("North made half of all widgets.", rollup) == []
    assert unverified_numbers("South made half of all widgets.", rollup) == ["half"]
    # Without column names the rows are still rows.
    assert unverified_numbers("North made about half of all widgets.", [query([["north", 987], ["south", 800], ["east", 1900], ["west", 50]])]) == ["about half"]


def test_one_in_four_most_and_the_majority_are_shares():
    late = [query([[0.25]], sql="SELECT AVG(late) FROM widget", columns=["late_share"])]
    assert unverified_numbers("One in four widgets shipped late.", late) == []
    assert unverified_numbers("One in three widgets shipped late.", late) == ["One in three"]
    assert unverified_numbers("Roughly two out of five shipped late.", late) == ["Roughly two out of five"]
    assert unverified_numbers("About 3 of every 10 shipped late.", late) == []
    # What is left of a returned rate is one step of arithmetic on it, as "75%" is.
    assert unverified_numbers("About 3 of every 4 shipped on time; most were not late.", late) == []
    # "Most" is said of the largest group; "the majority" is more than half.
    columns = ["age", "returns"]
    ages = [query([["0 to 1 day", 120], ["2 to 7 days", 250], ["8 to 30 days", 471], ["over 30 days", 159]], columns=columns)]
    assert unverified_numbers("Most returns came 8 to 30 days after the sale.", ages) == []
    assert unverified_numbers("Most returns came 2 to 7 days after the sale.", ages) == ["Most"]
    assert unverified_numbers("The majority of returns came 8 to 30 days after the sale.", ages) == ["majority"]
    assert unverified_numbers("Only a minority of returns came 8 to 30 days after the sale.", ages) == []
    # The user's own word is theirs, and with no data it is a way of talking.
    assert unverified_numbers("No: most are on time.", late, ["Are most widgets late?"]) == []
    assert unverified_numbers("Most questions about widgets I can answer.", []) == []


def test_what_is_left_of_a_share_is_its_other_side():
    """
    A late share of 0.25 bears out "three quarters were on time" and never
    "most were late": a sentence that says the side a column is named for is
    held to that column, and to the share itself or to what is left of it.
    """
    late = [query([[0.25]], sql="SELECT AVG(late) FROM widget", columns=["late_share"])]
    assert unverified_numbers("Most widgets shipped late.", late) == ["Most"]
    assert unverified_numbers("Three quarters of the widgets were late.", late) == ["Three quarters"]
    assert unverified_numbers("A quarter of the widgets were late.", late) == []
    # The other side, in its own words or by a denial.
    assert unverified_numbers("Most widgets shipped on time.", late) == []
    assert unverified_numbers("Three quarters were not late.", late) == []
    assert unverified_numbers("Three quarters shipped without being late.", late) == []
    assert unverified_numbers("Three quarters met the deadline.", late) == []
    assert unverified_numbers("The rest, three quarters, were not.", late) == []
    # The side is read where the share is said, and not from the clause beside it.
    assert unverified_numbers("A quarter were late, so three quarters shipped on time.", late) == []
    assert unverified_numbers("Three quarters shipped on time, while a quarter were late.", late) == []
    assert unverified_numbers("A quarter were late and most were on time.", late) == []
    # Both sides in one breath say nothing about which is meant.
    assert unverified_numbers("A late share of 25% means three quarters were on time.", late) == []
    # A column named for the other side.
    on_time = [query([[0.8]], sql="SELECT AVG(on_time) FROM widget", columns=["on_time_rate"])]
    assert unverified_numbers("Most widgets shipped on time.", on_time) == []
    assert unverified_numbers("About one in five shipped late.", on_time) == []
    assert unverified_numbers("About one in five shipped on time.", on_time) == ["About one in five"]
    # And the other side of a column: what is left of it, and not the share.
    mostly_late = [query([[0.75]], sql="SELECT AVG(late) FROM widget", columns=["late_share"])]
    assert unverified_numbers("Most widgets shipped on time.", mostly_late) == ["Most"]
    assert unverified_numbers("Most widgets shipped late.", mostly_late) == []
    assert unverified_numbers("Most breached the deadline.", mostly_late) == []
    assert unverified_numbers("Most breached the deadline.", late) == ["Most"]
    # A side said of the things counted is not said of the share.
    reopened = [query([[1000, 0.25]], sql="SELECT COUNT(*), AVG(reopened) FROM widget_repair WHERE closed", columns=["closed_repairs", "reopen_rate"])]
    assert unverified_numbers("Three quarters of closed tickets stayed that way.", reopened) == []
    assert unverified_numbers("Three quarters of closed tickets were reopened.", reopened) == ["Three quarters"]
    assert unverified_numbers("One in four closed tickets was reopened.", reopened) == []
    # Counts are held the same way: 250 late of 1,000.
    counts = [query([[1000, 250]], sql="SELECT COUNT(*), SUM(late) FROM widget", columns=["widgets", "late_widgets"])]
    assert unverified_numbers("A quarter of the widgets were late.", counts) == []
    assert unverified_numbers("Three quarters of the widgets were late.", counts) == ["Three quarters"]
    assert unverified_numbers("Three quarters of the widgets were on time.", counts) == []
    # No other column of the row stands in: 1,000 closed, 250 late, a rate of 0.25.
    row = [query([[1000, 250, 0.25]], sql="SELECT COUNT(*), SUM(late), AVG(late) FROM widget_repair", columns=["closed_repairs", "late_repairs", "late_rate"])]
    assert unverified_numbers("Most closed repairs were late.", row) == ["Most"]
    assert unverified_numbers("The majority of repairs were late.", row) == ["majority"]
    assert unverified_numbers("Most closed repairs were on time.", row) == []
    assert unverified_numbers("One in four closed repairs was late.", row) == []
    # A rate for each group: "most" is about the rate, of the row named.
    columns = ["plant", "closed_repairs", "late_rate"]
    plants = [query([["north", 5200, 0.31], ["south", 1900, 0.12], ["east", 3683, 0.74]], columns=columns)]
    assert unverified_numbers("Most of north's repairs were late.", plants) == ["Most"]
    assert unverified_numbers("Most of east's repairs were late.", plants) == []
    assert unverified_numbers("Most of south's repairs were on time.", plants) == []
    assert unverified_numbers("Most of east's repairs were on time.", plants) == ["Most"]
    assert unverified_numbers("Most repairs were at north.", plants) == []
    # The things a share is of are not its side: "most reopens", "most late repairs".
    ages = [query([["0 to 7 days", 370], ["8 to 30 days", 471], ["over 30 days", 159]], columns=["age", "reopens"])]
    assert unverified_numbers("Most reopens came 8 to 30 days after the repair.", ages) == []
    assert unverified_numbers("Most late repairs were at east.", plants) == []
    # Nor does another result: the sentence is about the column named for its side.
    other = query([[9000, 540]], sql="SELECT COUNT(*), SUM(returned) FROM widget", columns=["widgets", "returned_widgets"], result_id="r2")
    assert unverified_numbers("Most of them were late.", [*late, other]) == ["Most"]
    assert unverified_numbers("Most of them were on time.", [*late, other]) == []
    # A column whose name says no side leaves both, as before.
    plain = [query([[0.25]], sql="SELECT AVG(flag) FROM widget", columns=["share"])]
    assert unverified_numbers("Three quarters of the widgets were late.", plain) == []
    # What was breached or missed is the side, in the plural as well.
    assert unverified_numbers("Most widgets missed deadlines.", late) == ["Most"]
    assert unverified_numbers("Three quarters of the widgets breached SLAs.", late) == ["Three quarters"]
    assert unverified_numbers("Most widgets missed their targets.", late) == ["Most"]
    assert unverified_numbers("A quarter of the widgets missed deadlines.", late) == []
    assert unverified_numbers("Most widgets met targets.", late) == []
    # Unless they are the things counted: "most missed deadlines were at east".
    missed = [query([["north", 300], ["south", 200], ["east", 900]], columns=["plant", "late_widgets"])]
    assert unverified_numbers("Most missed deadlines were at east.", missed) == []
    assert unverified_numbers("Most missed deadlines were at south.", missed) == ["Most"]


def test_the_side_of_a_share_is_read_from_the_query_where_its_name_does_not_say():
    """
    A column called "pct" says no side; the expression the query gives that
    name to does. A sentence is held to it the same way.
    """
    said = ("Most widgets shipped late.", "A quarter of the widgets were late.", "Three quarters were on time.")
    for sql in (
        "SELECT COUNT_IF(late) / COUNT(*) AS pct FROM widget",
        "SELECT DIV0(SUM(IFF(status = 'late', 1, 0)), COUNT(*)) AS pct FROM widget",
        "SELECT AVG(CASE WHEN breach_id IS NOT NULL THEN 1 ELSE 0 END) AS pct FROM widget",
        # Through a name the query made itself: a CTE's, a subquery's.
        "WITH flagged AS (SELECT late AS flag FROM widget) SELECT AVG(flag::int) AS pct FROM flagged",
        "SELECT late_n / NULLIF(n, 0) AS pct FROM (SELECT COUNT_IF(late) AS late_n, COUNT(*) AS n FROM widget)",
    ):
        results = [query([[0.25]], sql=sql, columns=["PCT"])]
        assert [unverified_numbers(text, results) for text in said] == [["Most"], [], []], sql
    # A share out of a hundred; the 100 the query multiplies by is no share of anything.
    sql = "SELECT ROUND(100.0 * SUM(CASE WHEN status = 'late' THEN 1 ELSE 0 END) / NULLIF(COUNT(*), 0), 1) AS share FROM widget"
    percent = [query([[25.0]], sql=sql, columns=["SHARE"])]
    assert unverified_numbers("Most widgets shipped late.", percent) == ["Most"]
    assert unverified_numbers("A quarter of the widgets were late.", percent) == []
    assert unverified_numbers("Most widgets shipped on time.", percent) == []
    # Counts as well: 250 of 1,000.
    sql = "SELECT COUNT(*) AS total, COUNT_IF(status = 'late') AS n FROM widget"
    counts = [query([[1000, 250]], sql=sql, columns=["TOTAL", "N"])]
    assert unverified_numbers("Three quarters of the widgets were late.", counts) == ["Three quarters"]
    assert unverified_numbers("A quarter of the widgets were late.", counts) == []
    assert unverified_numbers("Three quarters of the widgets were on time.", counts) == []
    # An expression that turns the side round, or says none, or cannot be read,
    # leaves both sides, as a name that says none does.
    for sql in (
        "SELECT 1 - AVG(late::int) AS pct FROM widget",
        "SELECT AVG(IFF(NOT late, 1, 0)) AS pct FROM widget",
        "SELECT AVG(IFF(late, 0, 1)) AS pct FROM widget",
        "SELECT COUNT_IF(status <> 'late') / COUNT(*) AS pct FROM widget",
        "SELECT AVG(IFF(late = FALSE, 1, 0)) AS pct FROM widget",
        "SELECT AVG(IFF(breach_id IS NULL, 1, 0)) AS pct FROM widget",
        "SELECT AVG(IFF(shipped_at > due_at, 1, 0)) AS pct FROM widget",
        "SELECT AVG(flag) AS pct FROM widget",
        "SELECT AVG(late::int) AS pct FROM widget UNION ALL SELECT AVG(on_time::int) FROM widget",
        "SELEC late ((",
    ):
        results = [query([[0.75]], sql=sql, columns=["PCT"])]
        assert unverified_numbers("Most widgets shipped late.", results) == [], sql
        assert unverified_numbers("Most widgets shipped on time.", results) == [], sql


def test_the_side_of_a_share_is_read_in_the_languages_the_notice_is_written_in():
    late = [query([[1000, 0.25]], sql="SELECT COUNT(*), AVG(late) FROM ticket", columns=["tickets", "late_share"])]
    for text, flagged in (
        ("Die Mehrheit der Tickets wurde verspätet geschlossen.", ["Mehrheit"]),
        ("Drei Viertel der Tickets waren verspätet.", ["Drei Viertel"]),
        ("Die Mehrheit der Tickets hat die Frist überschritten.", ["Mehrheit"]),
        ("La majorité des tickets sont en retard.", ["majorité"]),
        ("Les trois quarts des tickets ont dépassé le délai.", ["trois quarts"]),
        ("La mayoría de los tickets llegaron tarde.", ["mayoría"]),
        ("Tres cuartas partes de los tickets se cerraron con retraso.", ["Tres cuartas partes"]),
        ("大多数工单逾期。", ["大多数"]),
        ("四分之三的工单超时关闭。", ["四分之三"]),
    ):
        assert unverified_numbers(text, late) == flagged, text
    for text in (
        # The share itself.
        "Ein Viertel der Tickets war verspätet.",
        "Un quart des tickets sont en retard.",
        "Una cuarta parte de los tickets llegaron tarde.",
        "四分之一的工单逾期。",
        # The other side, in its own words or by a denial.
        "Die Mehrheit der Tickets wurde pünktlich geschlossen.",
        "Die Mehrheit der Tickets war nicht verspätet.",
        "Die meisten Tickets kamen pünktlich, drei Viertel.",
        "La majorité des tickets sont fermés à temps.",
        "La majorité des tickets ne sont pas en retard.",
        "La mayoría de los tickets llegaron a tiempo.",
        "La mayoría de los tickets no llegaron tarde.",
        "大多数工单按时关闭。",
        "大多数工单没有逾期。",
        # A side said of the things counted is not said of the share.
        "Drei Viertel der verspäteten Tickets wurden eskaliert.",
        "四分之三的逾期工单已升级。",
    ):
        assert unverified_numbers(text, late) == [], text


def test_a_side_said_of_no_row_is_held_to_all_the_rows_together():
    """
    Of three plants with late rates of 31%, 12% and 74%, "most repairs were
    late" names no plant: it used to pass because one row bears it out. It is
    now said of the plants together, where 42% were late.
    """
    columns = ["plant", "closed_repairs", "late_rate"]
    rows = [["north", 5200, 0.31], ["south", 1900, 0.12], ["east", 3683, 0.74]]
    plants = [query(rows, columns=columns)]
    table = "| plant | late_rate |\n| --- | --- |\n| north | 0.31 |\n| south | 0.12 |\n| east | 0.74 |\n\n"
    for text, flagged in (
        ("Most repairs were late.", ["Most"]),
        ("Three quarters of the repairs were late.", ["Three quarters"]),
        ("Across plants, most repairs were late.", ["most"]),
        # The rows are plants, so a stretch of time picks none of them.
        ("Since January, most repairs were late.", ["most"]),
        # The sentence before names a row: this one is held to it.
        ("South stands out. Most repairs were late.", ["Most"]),
        # A row of a table the answer prints is not a sentence that names it.
        (table + "Most repairs were late.", ["Most"]),
    ):
        assert unverified_numbers(text, plants) == flagged, text
    for text in (
        "Most repairs were on time.",
        "Overall, about two in five repairs were late.",
        "East stands out. Most repairs were late there.",
        "East stands out. Three quarters of the repairs were late.",
        # A sentence that points at a row, or is about the rows, is read as before.
        "Most repairs at the worst plant were late.",
        "In one plant, most repairs were late.",
        "Most of east's repairs were late.",
        "Most plants kept late repairs rare.",
    ):
        assert unverified_numbers(text, plants) == [], text
    # Counts with their whole beside them: 4,565 late of 10,783.
    counted = [query([["north", 5200, 1612], ["south", 1900, 228], ["east", 3683, 2725]], columns=["plant", "closed_repairs", "late_repairs"])]
    assert unverified_numbers("Most repairs were late.", counted) == ["Most"]
    assert unverified_numbers("Most repairs were on time.", counted) == []
    assert unverified_numbers("Most late repairs were at east.", counted) == []
    # A row that is the total of the others is the answer by itself.
    rollup = [query([*rows, ["all", 10783, 0.423]], columns=columns)]
    assert unverified_numbers("Most repairs were late.", rollup) == ["Most"]
    assert unverified_numbers("About two in five repairs were late overall.", rollup) == []
    # True of every row is true of them together.
    everywhere = [query([["north", 0.61], ["south", 0.58], ["east", 0.74]], columns=["plant", "late_rate"])]
    assert unverified_numbers("Most repairs were late.", everywhere) == []
    assert unverified_numbers("Most repairs were on time.", everywhere) == ["Most"]
    # Rows that are months: a word for a stretch of time picks one of them.
    months = [query([["2026-01-01", 900, 0.2], ["2026-02-01", 950, 0.22], ["2026-03-01", 1000, 0.61]], columns=["month", "closed_repairs", "late_rate"])]
    assert unverified_numbers("Most repairs were late in March.", months) == []
    assert unverified_numbers("Most repairs were late last month.", months) == []
    assert unverified_numbers("Most repairs were late.", months) == ["Most"]
    # A result that did not come back whole says nothing of all its rows.
    name, output = plants[0]
    assert unverified_numbers("Most repairs were late.", [(name, {**output, "row_count": 40})]) == []


def test_words_that_only_look_like_one_in_four_or_most_are_not_one():
    plants = [query([["north", 987], ["south", 800], ["east", 1900], ["west", 50]], columns=["plant", "widgets"])]
    for text in (
        "East made the most widgets.",
        "The most common defect is a scratch, and the second most common a dent.",
        "At most 987 were made at north.",
        "Most recently, north made 987.",
        "Most of the time the south line is idle.",
        "Most notably, east made 1,900.",
        "Inspectors rated the line 4 out of 5.",
        "It scored four out of five stars.",
        "The top 3 in 10 days were all at east.",
        "the majority-owned plant",
    ):
        assert unverified_numbers(text, plants) == [], text


@pytest.mark.parametrize("fits, does_not, written", [
    # German
    ("Etwa ein Viertel der Widgets war verspätet.", "Etwa die Hälfte der Widgets war verspätet.", "Etwa die Hälfte"),
    ("Jedes vierte Widget war verspätet.", "Jedes dritte Widget war verspätet.", "Jedes dritte"),
    ("Weniger als ein Drittel der Widgets war verspätet.", "Fast ein Drittel der Widgets war verspätet.", "Fast ein Drittel"),
    # French
    ("Environ un quart des widgets sont en retard.", "Environ la moitié des widgets sont en retard.", "Environ la moitié"),
    ("Un widget sur quatre est en retard.", "Un widget sur trois est en retard.", "Un widget sur trois"),
    # Spanish
    ("Cerca de una cuarta parte llegó tarde.", "Cerca de la mitad llegó tarde.", "Cerca de la mitad"),
    ("Uno de cada cuatro llegó tarde.", "Uno de cada tres llegó tarde.", "Uno de cada tres"),
    # Chinese
    ("约四分之一的订单逾期。", "约占一半的订单逾期。", "约占一半"),
    ("不到三成的订单逾期。", "约四成的订单逾期。", "约四成"),
    ("每四个订单中就有一个逾期。", "将近一半的订单逾期。", "将近一半"),
])
def test_a_share_said_in_words_in_another_language(fits, does_not, written):
    """The notice of a withheld answer is written in five languages; so is what gets one withheld."""
    late = [query([[2843, 711, 0.25]], sql="SELECT COUNT(*), SUM(late), AVG(late) FROM widget", columns=["widgets", "late", "late_share"])]
    assert unverified_numbers(fits, late) == []
    assert unverified_numbers(does_not, late) == [written]


@pytest.mark.parametrize("fits, does_not, written", [
    ("Nord hat mehr als doppelt so viele wie Süd.", "Nord hat dreimal so viele wie Süd.", "dreimal so"),
    ("Die Produktion hat sich mehr als verdoppelt.", "Die Produktion hat sich verdreifacht.", "verdreifacht"),
    ("Nord a plus du double de Sud.", "Nord a le triple de Sud.", "le triple"),
    ("La producción se duplicó con creces.", "La producción se triplicó.", "triplicó"),
    ("北厂的产量是南厂的两倍多。", "北厂的产量是南厂的三倍。", "三倍"),
    ("产量翻了一番还多。", "产量是原来的四倍。", "四倍"),
])
def test_a_multiple_said_in_words_in_another_language(fits, does_not, written):
    plants = [query([["Nord", 1000], ["Sud", 480]], columns=["plant", "widgets"])]
    assert unverified_numbers(fits, plants) == []
    assert unverified_numbers(does_not, plants) == [written]


def test_the_majority_in_another_language_is_held_to_the_row_it_names():
    columns = ["defect", "widgets"]
    defects = [query([["scratch", 300], ["dent", 250], ["stain", 200], ["crack", 150], ["other", 100]], columns=columns)]
    for text, written in (
        ("Die Mehrheit der Widgets hat einen dent.", "Mehrheit"),
        ("La majorité des widgets ont un dent.", "majorité"),
        ("La gran mayoría de los widgets tiene un dent.", "gran mayoría"),
        ("一半以上的小部件有 dent。", "一半以上"),
        ("绝大多数小部件有 dent。", "绝大多数"),
    ):
        assert unverified_numbers(text, defects) == [written], text
    # The loose word for it is said of the largest group, as "most" is.
    for text in (
        "La plupart des widgets ont un scratch.",
        "La mayoría de los widgets tiene un scratch.",
        "大多数小部件有 scratch。",
    ):
        assert unverified_numbers(text, defects) == [], text
    assert unverified_numbers("La plupart des widgets ont un dent.", defects) == ["plupart"]


def test_words_in_another_language_that_only_look_like_a_share_or_a_multiple():
    late = [query([[2843, 711]], sql="SELECT COUNT(*), SUM(late) FROM widget", columns=["widgets", "late"])]
    for text in (
        "In der ersten Jahreshälfte waren es 2.843.",
        "Il y a 711 widgets en double.",
        "Hay un registro duplicado entre los 2.843.",
        "这里有很多数据，共 2,843 条。",
        "最近共有 2,843 个订单。",
        "La producción no se duplicó.",
        "Die Produktion hat sich nicht verdoppelt.",
        "产量没有翻倍。",
    ):
        assert unverified_numbers(text, late) == [], text


def test_a_ratio_a_query_returned_as_a_whole_number():
    """A count of 2 is two of something; a division that came to 2.0 is "double"."""
    divided = "SELECT this_year / last_year FROM output"
    assert unverified_numbers("About double.", [query([[2.0]], sql=divided, columns=["x"])]) == []
    # The warehouse may round it to a whole number: then its column says what it is.
    assert unverified_numbers("About double.", [query([[2]], sql=divided, columns=["ratio_to_last_year"])]) == []
    assert unverified_numbers("Output tripled.", [query([[3]], sql=divided, columns=["growth_multiple"])]) == []
    assert unverified_numbers("About double.", [query([[2]], sql=divided, columns=["plants"])]) == ["About double"]
    assert unverified_numbers("About double.", [query([["plants", 2]])]) == ["About double"]


def test_a_setting_under_a_name_that_does_not_say_so():
    """The same 45 on every row is the target each row was measured against, whatever its column is called."""
    columns = ["defect", "widgets", "business_days"]
    each = [query([["scratch", 2843, 45], ["dent", 150, 45]], sql="SELECT * FROM by_defect", columns=columns)]
    assert result_parameters(each[0][1]) == [45.0]
    assert unverified_numbers("Widgets open more than 45 days count as late.", each) == []
    # One row says nothing about what stays the same; the sentence may.
    one = [query([["scratch", 2843, 45]], sql="SELECT * FROM by_defect", columns=["defect", "widgets", "d"])]
    assert result_parameters(one[0][1]) == []
    assert unverified_numbers("Anything over the 45-day target counts as late.", one) == []
    assert unverified_numbers("More than 45 days is the threshold for late.", one) == []
    assert unverified_numbers("Scratches took more than 45 days on average.", one) == ["more than 45"]
    # A measurement that happens to repeat is still a measurement.
    same = [query([["scratch", 45], ["dent", 45]], sql="SELECT * FROM by_defect", columns=["defect", "late_orders"])]
    assert result_parameters(same[0][1]) == []
    # More names that say so.
    named = [query([["scratch", 2843, 45]], sql="SELECT * FROM by_defect", columns=["defect", "widgets", "deadline_days"])]
    assert result_parameters(named[0][1]) == [45.0]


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
