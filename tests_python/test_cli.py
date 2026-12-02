# -*- coding: utf-8 -*-

import json

import pytest

from agent_app import cli


class TestAsWordList:
    """
    fire hands `--retired` over in three different shapes, so normalizing it is
    the one piece of parsing this module still does by hand.
    """

    def test_empty_string_is_no_words(self):
        assert cli._as_word_list("") == []

    def test_a_single_word_arrives_as_a_string(self):
        assert cli._as_word_list("widget") == ["widget"]

    def test_a_comma_list_arrives_as_a_tuple(self):
        """`--retired "widget,part"` is split by fire before we ever see it."""
        assert cli._as_word_list(("widget", "part")) == ["widget", "part"]

    def test_a_comma_string_is_split_too(self):
        """Called directly rather than through fire, it is still one string."""
        assert cli._as_word_list("widget,part") == ["widget", "part"]

    def test_blanks_and_empties_are_dropped(self):
        assert cli._as_word_list("widget, part,, ") == ["widget", "part"]


class TestCheckContent:
    def test_passes_the_words_through(self, monkeypatch):
        seen = {}

        def fake_run(retired=None, skip_seed=False):
            seen["retired"] = retired
            return 0

        monkeypatch.setattr("agent_app.content_check.run", fake_run)
        with pytest.raises(SystemExit) as exc:
            cli.Cli().check_content()
        assert exc.value.code == 0
        assert seen["retired"] == []

    def test_splits_and_strips(self, monkeypatch):
        seen = {}

        def fake_run(retired=None, skip_seed=False):
            seen["retired"] = retired
            return 0

        monkeypatch.setattr("agent_app.content_check.run", fake_run)
        with pytest.raises(SystemExit):
            cli.Cli().check_content(retired="widget, part,, ")
        assert seen["retired"] == ["widget", "part"]

    def test_a_failed_check_exits_nonzero(self, monkeypatch):
        """
        The whole reason these commands raise instead of returning: fire prints
        a returned value and exits 0, which would make a failure look green.
        """
        monkeypatch.setattr("agent_app.content_check.run", lambda retired=None, skip_seed=False: 1)
        with pytest.raises(SystemExit) as exc:
            cli.Cli().check_content()
        assert exc.value.code == 1


class TestTestDbConn:
    """
    No network here. What is worth pinning is the exit code on each path, since
    that is what a task or a deploy gate reads.
    """

    def test_a_reachable_database_exits_zero(self, monkeypatch):
        monkeypatch.setattr(
            "agent_app.one.api.one.remote_postgres_engine",
            _FakeEngine(answer=1),
            raising=False,
        )
        with pytest.raises(SystemExit) as exc:
            cli.Cli().test_db_conn()
        assert exc.value.code == 0

    def test_an_unreachable_database_exits_one(self, monkeypatch):
        monkeypatch.setattr(
            "agent_app.one.api.one.remote_postgres_engine",
            _FakeEngine(error=OSError("no route to host")),
            raising=False,
        )
        with pytest.raises(SystemExit) as exc:
            cli.Cli().test_db_conn()
        assert exc.value.code == 1


class TestPushSecrets:
    """
    The command replaces the key the deployed runtimes answer with. What is
    pinned: a key the model API turns down replaces nothing.
    """

    @pytest.fixture
    def pushed(self, monkeypatch):
        import types

        pushed = {}

        class _Secrets:
            def put_secret_value(self, SecretId, SecretString):
                pushed[SecretId] = SecretString

        config = types.SimpleNamespace(
            db_host="db.example", db_port=5432, db_user="shop", db_pass="pw", db_name="shop",
            warehouse="postgres", anthropic_api_key="key-under-test",
        )
        monkeypatch.setattr("agent_app.config.load_env_files", lambda: None)
        monkeypatch.setattr("agent_app.one.api.one.config", config, raising=False)
        monkeypatch.setattr(
            "agent_app.one.api.one.boto_ses",
            types.SimpleNamespace(client=lambda name: _Secrets()),
            raising=False,
        )
        return pushed

    def test_a_key_the_api_takes_is_pushed_with_the_database_settings(self, pushed, monkeypatch, capsys):
        tried = []
        monkeypatch.setattr(cli, "_model_key_refusal", lambda key: tried.append(key))
        with pytest.raises(SystemExit) as exc:
            cli.Cli().push_secrets()
        assert exc.value.code == 0
        assert tried == ["key-under-test"]
        assert sorted(pushed) == ["citypulse/db", "citypulse/llm"]
        out = capsys.readouterr().out
        assert "ANTHROPIC_API_KEY" in out and "key-under-test" not in out

    def test_a_key_the_api_turns_down_pushes_nothing(self, pushed, monkeypatch, capsys):
        monkeypatch.setattr(cli, "_model_key_refusal", lambda key: "HTTP 401")
        with pytest.raises(SystemExit) as exc:
            cli.Cli().push_secrets()
        assert exc.value.code == 1
        # Neither entry: the database settings do not go without the key either.
        assert pushed == {}
        out = capsys.readouterr().out
        assert "HTTP 401" in out and "Nothing was pushed" in out and "key-under-test" not in out

    def test_nocheck_pushes_without_trying_the_key(self, pushed, monkeypatch):
        def never(key):  # pragma: no cover - the test fails if this runs
            raise AssertionError("the key was tried")

        monkeypatch.setattr(cli, "_model_key_refusal", never)
        with pytest.raises(SystemExit) as exc:
            cli.Cli().push_secrets(check=False)
        assert exc.value.code == 0 and len(pushed) == 2

    def test_a_setting_that_is_missing_is_reported_before_the_key_is_tried(self, pushed, monkeypatch):
        from agent_app.one.api import one

        one.config.db_pass = None
        monkeypatch.setattr(cli, "_model_key_refusal", lambda key: "HTTP 401")
        with pytest.raises(SystemExit) as exc:
            cli.Cli().push_secrets()
        assert exc.value.code == 1 and pushed == {}


class TestPushSecretsToAScopedDeployment:
    """
    The warehouse keys go under fixed names and the runtime uses them as the
    users infra/app.py names: a laptop's everyday user's key, pushed, is a
    deployment that cannot log in.
    """

    @pytest.fixture
    def pushed(self, monkeypatch, tmp_path):
        import types

        from agent_app.deployment import deployed_scope

        _, settings = deployed_scope()
        pushed = {}

        class _Secrets:
            def put_secret_value(self, SecretId, SecretString):
                pushed[SecretId] = json.loads(SecretString)

        (tmp_path / "login.p8").write_text("the login user's key")
        (tmp_path / "analyst.p8").write_text("the analysts' user's key")
        config = types.SimpleNamespace(
            db_host="db.example", db_port=5432, db_user="shop", db_pass="pw", db_name="shop",
            warehouse="snowflake", anthropic_api_key="key-under-test",
            snowflake_user=settings["SNOWFLAKE_USER"], snowflake_analyst_user=settings["SNOWFLAKE_ANALYST_USER"],
            snowflake_private_key=None, snowflake_private_key_path=str(tmp_path / "login.p8"),
            snowflake_audit_private_key=None, snowflake_audit_private_key_path=None,
            snowflake_analyst_private_key=None, snowflake_analyst_private_key_path=str(tmp_path / "analyst.p8"),
        )
        monkeypatch.setattr("agent_app.config.load_env_files", lambda: None)
        monkeypatch.setattr("agent_app.one.api.one.config", config, raising=False)
        monkeypatch.setattr(
            "agent_app.one.api.one.boto_ses", types.SimpleNamespace(client=lambda name: _Secrets()), raising=False
        )
        monkeypatch.setattr(cli, "_model_key_refusal", lambda key: None)
        monkeypatch.setattr(cli, "_warehouse_login_refusal", lambda: None)
        return pushed

    def test_the_deployments_users_keys_are_pushed(self, pushed, capsys):
        with pytest.raises(SystemExit) as exc:
            cli.Cli().push_secrets()
        assert exc.value.code == 0
        assert pushed["citypulse/db"]["SNOWFLAKE_PRIVATE_KEY"] == "the login user's key"
        assert pushed["citypulse/db"]["SNOWFLAKE_ANALYST_PRIVATE_KEY"] == "the analysts' user's key"
        assert "key" not in capsys.readouterr().out.replace("SNOWFLAKE_PRIVATE_KEY", "").replace(
            "SNOWFLAKE_ANALYST_PRIVATE_KEY", "").replace("ANTHROPIC_API_KEY", "")

    @pytest.mark.parametrize("setting, mine", [
        ("snowflake_user", "CITYPULSE_RO_SVC"), ("snowflake_analyst_user", None), ("snowflake_analyst_user", "SOMEONE"),
    ])
    def test_another_users_key_is_not_pushed_under_the_deployments_name(self, pushed, capsys, setting, mine):
        """The everyday push from a laptop whose .env names the demo's query user."""
        from agent_app.one.api import one

        setattr(one.config, setting, mine)
        with pytest.raises(SystemExit) as exc:
            cli.Cli().push_secrets(check=False)
        assert exc.value.code == 1 and pushed == {}
        out = capsys.readouterr().out
        assert "Nothing was pushed" in out and "the key pushed would be another user's" in out
        assert "SNOWFLAKE_USER=CITYPULSE_SCOPED_SVC" in out and "SNOWFLAKE_ANALYST_USER=CITYPULSE_ANALYST_SVC" in out

    def test_a_key_the_warehouse_turns_down_is_not_pushed(self, pushed, monkeypatch, capsys):
        """The user is the deployment's and the key path still points at another's."""
        monkeypatch.setattr(cli, "_warehouse_login_refusal", lambda: "SNOWFLAKE_USER's key did not log in: DatabaseError")
        with pytest.raises(SystemExit) as exc:
            cli.Cli().push_secrets()
        assert exc.value.code == 1 and pushed == {}
        assert "did not log in" in capsys.readouterr().out
        # --nocheck is for a machine that cannot reach the warehouse: the names are still held.
        with pytest.raises(SystemExit) as exc:
            cli.Cli().push_secrets(check=False)
        assert exc.value.code == 0 and len(pushed) == 2

    def test_user_names_are_compared_as_the_warehouse_compares_them(self, pushed):
        from agent_app.one.api import one

        one.config.snowflake_user = one.config.snowflake_user.lower()
        with pytest.raises(SystemExit) as exc:
            cli.Cli().push_secrets()
        assert exc.value.code == 0


def test_a_deployment_that_names_no_user_holds_the_push_to_none(tmp_path):
    import types

    from agent_app.deployment import deployed_scope, not_the_deployments_users

    app = tmp_path / "app.py"
    app.write_text('McpRuntimeStack(app, "M", secrets=secrets, tenant_scope="off", env=env)\n')
    assert deployed_scope(app) == ("off", {})
    assert not_the_deployments_users(types.SimpleNamespace(snowflake_user="ANYONE"), deployed_scope(app)) is None
    # No repository beside the package: nothing to hold the push to.
    assert deployed_scope(tmp_path / "missing.py") is None
    assert not_the_deployments_users(types.SimpleNamespace(), None) is None


class TestModelKeyRefusal:
    def _answer(self, monkeypatch, status=None, error=None):
        import httpx

        seen = {}

        def fake_get(url, params=None, headers=None, timeout=None):
            seen.update(url=url, headers=headers)
            if error is not None:
                raise error
            return httpx.Response(status)

        monkeypatch.setattr(httpx, "get", fake_get)
        return seen

    def test_a_200_is_a_key_the_api_takes(self, monkeypatch):
        seen = self._answer(monkeypatch, status=200)
        assert cli._model_key_refusal("k") is None
        # The models list: a request that spends nothing.
        assert seen["url"].endswith("/v1/models") and seen["headers"]["x-api-key"] == "k"

    @pytest.mark.parametrize("status", [401, 403, 500])
    def test_any_other_status_is_a_refusal_that_names_it(self, monkeypatch, status):
        self._answer(monkeypatch, status=status)
        assert cli._model_key_refusal("k") == f"HTTP {status}"

    def test_an_api_that_cannot_be_reached_is_a_refusal_too(self, monkeypatch):
        import httpx

        self._answer(monkeypatch, error=httpx.ConnectError("no route"))
        refusal = cli._model_key_refusal("k")
        assert "could not be reached" in refusal and "ConnectError" in refusal


class _FakeConnection:
    def __init__(self, answer=None, error=None):
        self._answer = answer
        self._error = error

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    def execute(self, statement):
        if self._error is not None:
            raise self._error
        return self

    def scalar_one(self):
        return self._answer


class _FakeEngine:
    def __init__(self, answer=None, error=None):
        self._answer = answer
        self._error = error

    def connect(self):
        return _FakeConnection(answer=self._answer, error=self._error)


if __name__ == "__main__":
    from agent_app.tests import run_cov_test

    run_cov_test(
        __file__,
        "agent_app.cli",
        preview=False,
    )
