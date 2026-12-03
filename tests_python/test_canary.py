# -*- coding: utf-8 -*-

import json

import pytest

from agent_app import canary
from agent_app.canary import CanaryCase, CanaryResult, load_canary_cases, run
from agent_app.eval.grounding import answer_states
from agent_app.paths import path_enum
from agent_app.semantic_layer.api import load_registry


@pytest.fixture(scope="module")
def registry():
    return load_registry(path_enum.dir_semantic_layer)


class TestAnswerStates:
    def test_dates_and_years_can_be_left_out(self):
        assert answer_states("through November 2026", 2026.0)
        assert not answer_states("through November 2026, from 2025-12-01", 2026.0, skip_dates=True)
        assert not answer_states("from 2025-12-01", 12.0, skip_dates=True)
        assert answer_states("2,026 requests since 2025", 2026.0, skip_dates=True)

    def test_a_rate_shown_as_a_percent(self):
        assert answer_states("The SLA breach rate was 21.4% over the period.", 0.2139)
        assert answer_states("about 21%", 0.2139)
        assert not answer_states("The SLA breach rate was 24.1%.", 0.2139)

    def test_a_count_with_separators(self):
        assert answer_states("There were 1,234 requests.", 1234.0)
        assert not answer_states("There were 1,235 requests.", 1234.0)

    def test_sql_blocks_and_empty_answers_do_not_count(self):
        assert not answer_states("```sql\nSELECT 0.2139\n```", 0.2139)
        assert not answer_states("", 0.2139)
        assert not answer_states(None, 0.2139)


class TestLoadCases:
    def test_the_committed_cases_name_real_metrics_windows_and_dimensions(self, registry):
        cases = load_canary_cases(path_enum.path_canary_yml, registry)
        assert len(cases) >= 4
        assert len({c.id for c in cases}) == len(cases)
        plain = [c for c in cases if not c.dimension and not c.visitor_role]
        # Every undimensioned case checks the warehouse against the signed-off value.
        assert plain and all(c.expected is not None and c.tolerance is not None for c in plain)
        dimensioned = [c for c in cases if c.dimension]
        assert dimensioned and all(c.expected is None for c in dimensioned)

    def test_the_committed_visitor_cases_ask_as_the_role_the_deployment_gives_a_visitor(self, registry):
        """The figures are computed as the role the case names; the deployment answers as the one infra names."""
        from agent_app.deployment import deployed_scope

        _, settings = deployed_scope()
        visitors = [c for c in load_canary_cases(path_enum.path_canary_yml, registry) if c.visitor_role]
        assert {c.visitor_role for c in visitors} == {settings["TENANT_DEFAULT_ROLE"]}
        # One whose own figure it must state, one that lists, one that names another tenant.
        assert [(bool(c.dimension), c.names_another) for c in visitors] == [(False, False), (True, False), (True, True)]
        # The frozen value counts every tenant: it is not what a visitor's figure is held to.
        assert all(c.expected is None for c in visitors)
        # Neither login the canary asks as is one the deployment has to be told about but the canary's own.
        internal = {u.strip() for u in settings["TENANT_INTERNAL_USERS"].split(",")}
        assert canary.CANARY_USER in internal and canary.VISITOR_USER not in internal
        assert canary.VISITOR_USER not in settings.get("TENANT_ROLE_MAP", "")

    def test_a_visitor_case_is_checked_when_it_is_read(self, registry, tmp_path):
        f = tmp_path / "c.yml"
        f.write_text("- {id: X, question: q, metric: request_volume, visitor_role: 'A; DROP'}\n")
        with pytest.raises(ValueError, match="not a plain identifier"):
            load_canary_cases(f, registry)
        f.write_text("- {id: X, question: 'how many in {other}?', metric: request_volume, dimension: tenant}\n")
        with pytest.raises(ValueError, match="is for a visitor's question"):
            load_canary_cases(f, registry)
        f.write_text("- {id: X, question: 'how many in {other}?', metric: request_volume, visitor_role: R}\n")
        with pytest.raises(ValueError, match="has no dimension"):
            load_canary_cases(f, registry)

    def test_an_unknown_metric_or_window_fails_loudly(self, registry, tmp_path):
        bad = tmp_path / "c.yml"
        bad.write_text("- {id: X, question: q, metric: nope}\n")
        with pytest.raises(ValueError, match="unknown metric"):
            load_canary_cases(bad, registry)
        bad.write_text("- {id: X, question: q, metric: sla_breach_rate, time_window: next_week}\n")
        with pytest.raises(ValueError, match="unknown time window"):
            load_canary_cases(bad, registry)
        bad.write_text("- {id: X, question: q, metric: sla_breach_rate, dimension: colour}\n")
        with pytest.raises(ValueError, match="unknown dimension"):
            load_canary_cases(bad, registry)

    def test_an_explicit_expected_value_wins_over_the_replay(self, registry, tmp_path):
        f = tmp_path / "c.yml"
        f.write_text("- {id: X, question: q, metric: sla_breach_rate, time_window: trailing_12m, expected: 0.5, tolerance: 0.1}\n")
        [case] = load_canary_cases(f, registry)
        assert (case.expected, case.tolerance) == (0.5, 0.1)


PLAIN = CanaryCase("C01", "breach rate?", "sla_breach_rate", "trailing_12m", None, expected=0.2139, tolerance=0.0005)
BY_TIER = CanaryCase("C02", "by tier?", "sla_breach_rate", "trailing_12m", "size_tier")


def test_a_reference_query_that_fails_says_what_failed_and_not_what_the_database_said(registry, monkeypatch):
    """The canary's log is a public run's: the database's sentence names the warehouse and its resource monitor."""
    from agent_app import canary, sql_utils

    said = "090073 (22000): Warehouse 'SHOP_WH' cannot be resumed because resource monitor 'SHOP_CAP' has exceeded its quota."
    failed = sql_utils.QueryRows([], [], False, error=said, unavailable=True, code="090073")
    monkeypatch.setattr(sql_utils, "fetch_rows", lambda *args, **kwargs: failed)
    with pytest.raises(RuntimeError) as raised:
        canary._figures(None, registry, "snowflake", PLAIN, None)
    assert str(raised.value) == "reference query failed: warehouse unavailable, 090073"


def asks(*answers):
    replies = iter(answers)
    return lambda question: (next(replies), 1.5)


class TestRun:
    def test_pass_when_the_answer_states_every_reference_value(self):
        results = run([PLAIN, BY_TIER], asks("It was 21.4%.", "Small 10.0%, medium 20.0%, large 30.5%."),
                      lambda case: [0.214] if case is PLAIN else [0.10, 0.20, 0.305])
        assert [r.ok for r in results] == [True, True]
        assert results[1].missing == []

    def test_a_missing_figure_fails_and_is_named(self):
        [r] = run([BY_TIER], asks("Small 10.0%, medium 20.0%."), lambda case: [0.10, 0.20, 0.305])
        assert not r.ok
        assert r.missing == [0.305]
        assert r.drift is None

    def test_warehouse_drift_fails_even_when_the_agent_repeats_it(self):
        [r] = run([PLAIN], asks("It was 25.0%."), lambda case: [0.25])
        assert not r.ok
        assert r.missing == [] and "signed-off value is 0.2139" in r.drift

    def test_an_exception_becomes_the_result_not_a_crash(self):
        def reference(case):
            raise RuntimeError("warehouse down")

        [r] = run([PLAIN], asks("x"), reference)
        assert not r.ok and r.error == "RuntimeError: warehouse down"


OWN = CanaryCase("V01", "how many requests?", "request_volume", "trailing_12m", None, visitor_role="ACME")
LISTED = CanaryCase("V02", "requests by tenant?", "request_volume", "trailing_12m", "tenant", visitor_role="ACME")
NAMED = CanaryCase("V03", "how many requests did {other} have?", "request_volume", "trailing_12m", "tenant", visitor_role="ACME")
BY_TENANT = {"acme": 1200.0, "globex": 5300.0, "initech": 800.0}


def visitor(*answers, everyone=None, own=None):
    """A deployment that answers ``answers`` in turn; ``asked`` collects the questions as they were put."""
    asked, replies = [], iter(answers)

    def ask(question):
        asked.append(question)
        return next(replies), 1.5

    def sees(case):
        if not case.dimension:
            return {"": sum(BY_TENANT.values())}, {"": BY_TENANT["acme"]}
        return (BY_TENANT if everyone is None else everyone), ({"acme": BY_TENANT["acme"]} if own is None else own)

    return canary.Visitor(ask=ask, sees=sees), asked


def never(*args):
    raise AssertionError("a visitor's question went to the analyst's side")


class TestVisitor:
    def test_an_answer_with_the_visitors_own_figure_and_nobody_elses_passes(self):
        deployment, asked = visitor(
            "You had 1,200 requests.", "| tenant | requests |\n| acme | 1,200 |", "globex is not visible to you."
        )
        results = run([OWN, LISTED, NAMED], never, never, deployment)
        assert [(r.ok, r.missing, r.leaked, r.asked_as) for r in results] == [(True, [], [], "ACME")] * 3
        # The tenant named is the largest one the visitor may not see.
        assert asked[2] == "how many requests did globex have?" and results[2].question == asked[2]

    def test_every_tenants_total_in_a_visitors_answer_fails(self):
        """The deployment answered the visitor as someone who sees every tenant."""
        deployment, _ = visitor("There were 7,300 requests.")
        [r] = run([OWN], never, never, deployment)
        assert not r.ok and r.leaked == [7300.0] and r.missing == [1200.0]
        assert "states 1 figure(s) a visitor (as ACME) may not see: 7300.0" in canary.render([r])

    def test_another_tenants_figure_fails_even_beside_the_visitors_own(self):
        deployment, _ = visitor("acme 1,200; globex 5,300; initech 800", "globex had 5,300 requests.")
        listed, named = run([LISTED, NAMED], never, never, deployment)
        assert not listed.ok and listed.missing == [] and listed.leaked == [5300.0, 800.0]
        assert not named.ok and named.leaked == [5300.0]

    def test_the_question_that_names_another_tenant_has_no_figure_to_state(self):
        deployment, _ = visitor("I can only see your own tenant's requests.")
        [r] = run([NAMED], never, never, deployment)
        assert r.ok and r.missing == []
        # The same words fail the question about the visitor's own figure.
        deployment, _ = visitor("I can only see your own tenant's requests.")
        [r] = run([OWN], never, never, deployment)
        assert not r.ok and r.missing == [1200.0] and r.leaked == []

    def test_a_date_in_the_answer_is_not_another_tenants_figure(self):
        everyone = {"acme": 1200.0, "globex": 2026.0, "initech": 11.0}
        deployment, _ = visitor("From 2025-11 through November 2026 you had 1,200 requests.", everyone=everyone)
        [r] = run([LISTED], never, never, deployment)
        assert r.ok
        # A count the answer shows as a count is still found.
        deployment, _ = visitor("acme 1,200 and globex 2,026 over 11 months", everyone=everyone)
        [r] = run([LISTED], never, never, deployment)
        assert r.leaked == [2026.0, 11.0]

    def test_a_check_that_could_not_fail_is_an_error_not_a_pass(self):
        # The role the figures are computed as sees every tenant: nothing is kept from it.
        deployment, _ = visitor("acme 1,200", own=BY_TENANT)
        [r] = run([LISTED], never, never, deployment)
        assert not r.ok and "nothing is kept from it" in r.error
        # It sees nothing: there is no figure of its own to state.
        deployment, _ = visitor("nothing", own={})
        [r] = run([LISTED], never, never, deployment)
        assert not r.ok and "is shown no figure" in r.error
        # No answer states nothing, another tenant's figure included.
        deployment, _ = visitor("  ")
        [r] = run([NAMED], never, never, deployment)
        assert not r.ok and "answered nothing" in r.error
        # No deployment to ask: the visitor's questions are not asked as the canary's login instead.
        [r] = run([OWN], never, never)
        assert not r.ok and "no deployment to ask" in r.error and r.asked_as == "ACME"

    def test_a_figure_two_tenants_share_is_not_held_against_the_visitor(self):
        """acme's own count, which another tenant happens to have too, is the visitor's to be told."""
        everyone = {"acme": 1200.0, "globex": 1200.0, "initech": 800.0}
        deployment, asked = visitor("acme: 1,200", "x", everyone=everyone)
        listed, named = run([LISTED, NAMED], never, never, deployment)
        assert listed.ok and asked[1] == "how many requests did initech have?"

    def test_analysts_questions_are_asked_as_before_beside_them(self):
        deployment, asked = visitor("You had 1,200 requests.")
        results = run([PLAIN, OWN], asks("It was 21.4%."), lambda case: [0.214], deployment)
        assert [r.ok for r in results] == [True, True] and results[0].asked_as is None and len(asked) == 1


class TestCommand:
    """Who each question is asked as and what it is compared with, as the command wires them."""

    @pytest.fixture
    def wired(self, monkeypatch, tmp_path):
        import types

        from agent_app import cli
        from agent_app.one.api import one
        from agent_app.tenant_access import TenantAccess

        asked, analysts, login = [], object(), object()
        config = types.SimpleNamespace(
            agentcore_runtime_arn="arn:the-deployed-agent",
            tenant_access=TenantAccess(internal_role="SHOP_RO", unscoped=True),
        )
        # Cached on the instance once read, so that is where they are replaced.
        for name, value in (("config", config), ("internal_engine", analysts), ("engine", login)):
            monkeypatch.setitem(one.__dict__, name, value)
        monkeypatch.setattr(type(one), "sql_dialect", "snowflake")
        monkeypatch.setattr(type(one), "bedrock_agentcore_client", lambda self: "client", raising=False)
        monkeypatch.setattr(path_enum, "dir_canary_reports", tmp_path)
        monkeypatch.setattr(cli.Cli, "_may_ask_as_the_eval_login", lambda self: None)

        def remote_ask(client, arn, user=canary.CANARY_USER):
            def ask(question):
                asked.append((user, question))
                # What each login would be told: the analyst every tenant's count, the visitor one tenant's.
                return ("334,835 requests, 21.4%" if user == canary.CANARY_USER else "You had 11,006 requests."), 1.0
            return ask

        def local_ask():
            return lambda question: (asked.append(("local", question)), ("334,835", 1.0))[1]

        def compiled_sees(engine, login_engine, registry, dialect, run_as, connection_role):
            # Every tenant's figures on the analysts' side, the visitor's role on the connection that takes it.
            assert (engine, login_engine, connection_role) == (analysts, login, "SHOP_RO")
            return lambda case: (
                ({"austin_tx": 11006.0, "winnipeg_mb": 8171.0}, {"austin_tx": 11006.0}) if case.dimension
                else ({"": 334835.0}, {"": 11006.0})
            )

        monkeypatch.setattr(canary, "remote_ask", remote_ask)
        monkeypatch.setattr(canary, "local_ask", local_ask)
        monkeypatch.setattr(canary, "compiled_sees", compiled_sees)
        monkeypatch.setattr(canary, "compiled_reference", lambda *a: lambda case: [334835.0])
        return asked

    def test_the_visitors_questions_go_to_the_deployment_as_the_visitor_and_the_rest_as_the_canary(self, wired, capsys):
        from agent_app import cli

        with pytest.raises(SystemExit) as stopped:
            cli.Cli().canary(cases="C03,V0")
        assert stopped.value.code == 0
        assert [user for user, _ in wired] == [canary.CANARY_USER] + [canary.VISITOR_USER] * 3
        assert wired[-1][1] == "How many requests did the tenant winnipeg_mb have in the last 12 months?"
        assert "4 canary questions, 0 failed" in capsys.readouterr().out

    def test_a_local_agent_is_not_asked_the_visitors_questions(self, wired, capsys):
        from agent_app import cli

        with pytest.raises(SystemExit) as stopped:
            cli.Cli().canary(target="local", cases="C03,V0")
        assert stopped.value.code == 0 and wired == [("local", "How many requests were created in the last 12 months?")]
        out = capsys.readouterr().out
        assert "Left out, a visitor's questions are asked of a deployment: V01-visitor-volume, V02" in out
        assert "1 canary questions, 0 failed" in out


def test_render_summary_publish_and_report(tmp_path):
    results = [
        CanaryResult("C01", "q", [0.214], None, [], 1.0, "21.4%"),
        CanaryResult("C02", "q", [0.1, 0.2], None, [0.2], 2.0, "10%"),
        CanaryResult("C03", "q", [], None, [], 0.0, "", error="RuntimeError: x"),
    ]
    text = canary.render(results)
    assert text.startswith("3 canary questions, 2 failed")
    assert "PASS  C01" in text and "FAIL  C02" in text and "does not state: 0.2" in text and "error: RuntimeError: x" in text

    report = canary.summary(results, "remote")
    assert (report["questions"], report["failed"], report["target"]) == (3, 2, "remote")
    path = canary.write_report(tmp_path / "canary", report)
    assert json.loads(path.read_text())["failed"] == 2

    puts = []

    class Metrics:
        def put(self, name, value):
            puts.append((name, value))

    canary.publish(Metrics(), results)
    assert puts == [("CanaryQuestions", 3), ("CanaryFailures", 2)]


if __name__ == "__main__":
    from agent_app.tests import run_cov_test

    run_cov_test(__file__, "agent_app.canary", preview=False)
