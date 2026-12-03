# -*- coding: utf-8 -*-

"""
The CDK templates, synthesized in memory. No AWS call and no Docker build:
synth only stages the image's build context.

What these pin down is what a careless edit would quietly break: the runtime
contracts, credentials arriving by secret name only, and every IAM grant being
scoped to one resource.
"""

import json
import re
import sys
from pathlib import Path

import pytest

pytest.importorskip("aws_cdk")

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "infra"))

import aws_cdk as cdk  # noqa: E402
from aws_cdk.assertions import Match, Template  # noqa: E402

from citypulse_infra.stacks import (  # noqa: E402
    AgentRuntimeStack,
    GithubDeployStack,
    McpRuntimeStack,
    ObservabilityStack,
    SCOPE_SETTINGS,
    SecretsStack,
)


@pytest.fixture(scope="module")
def templates():
    app = cdk.App()
    env = cdk.Environment(account="111122223333", region="us-east-1")
    secrets = SecretsStack(app, "S", env=env)
    mcp = McpRuntimeStack(app, "M", secrets=secrets, tenant_scope="off", env=env)
    agent = AgentRuntimeStack(app, "A", secrets=secrets, mcp=mcp, env=env)
    obs = ObservabilityStack(app, "O", alarm_email="oncall@example.com", env=env)
    return {k: Template.from_stack(s) for k, s in dict(S=secrets, M=mcp, A=agent, O=obs).items()}


def runtime(template):
    [props] = [r["Properties"] for r in template.find_resources("AWS::BedrockAgentCore::Runtime").values()]
    return props


def test_runtimes_use_the_documented_protocols_and_public_network(templates):
    mcp, agent = runtime(templates["M"]), runtime(templates["A"])
    assert (mcp["ProtocolConfiguration"], agent["ProtocolConfiguration"]) == ("MCP", "HTTP")
    assert mcp["NetworkConfiguration"] == {"NetworkMode": "PUBLIC"}
    assert mcp["EnvironmentVariables"]["AGENT_APP_ROLE"] == "mcp"
    assert agent["EnvironmentVariables"]["AGENT_APP_ROLE"] == "agent"
    assert "MCP_RUNTIME_ARN" in agent["EnvironmentVariables"]


def test_no_credential_value_reaches_a_runtime(templates):
    """Only secret ARNs travel; the values are read at start by the role."""
    for key in ("M", "A"):
        env = runtime(templates[key])["EnvironmentVariables"]
        assert "APP_SECRET_IDS" in env
        assert not {"ANTHROPIC_API_KEY", "DB_PASS", "DB_HOST"} & set(env)


def test_only_the_tools_runtime_can_read_the_database_secret(templates):
    def secret_reads(template):
        policies = template.find_resources("AWS::IAM::Policy")
        return json.dumps(policies)

    assert "Db" in secret_reads(templates["M"])
    assert "Db" not in secret_reads(templates["A"])


def test_execution_role_trusts_only_agentcore_in_this_account(templates):
    templates["M"].has_resource_properties("AWS::IAM::Role", {
        "AssumeRolePolicyDocument": {"Statement": [Match.object_like({
            "Principal": {"Service": "bedrock-agentcore.amazonaws.com"},
            "Condition": Match.object_like({"StringEquals": {"aws:SourceAccount": "111122223333"}}),
        })]},
    })


def test_no_role_can_invoke_bedrock_models(templates):
    for key in ("M", "A"):
        assert "bedrock:InvokeModel" not in json.dumps(templates[key].to_json())


def test_web_invoker_can_only_invoke_the_agent(templates):
    [user_policy] = [
        p["Properties"]["PolicyDocument"]["Statement"]
        for p in templates["A"].find_resources("AWS::IAM::Policy").values()
        if "WebInvoker" in json.dumps(p["Properties"].get("Users", []))
    ]
    # Exactly two statements: invoke the one agent, and keep the counters in
    # the one table. The second is scoped to the table's own ARN.
    assert [s["Action"] for s in user_policy] == [
        "bedrock-agentcore:InvokeAgentRuntime",
        ["dynamodb:GetItem", "dynamodb:UpdateItem"],
    ]
    assert "Quota" in json.dumps(user_policy[1]["Resource"])
    templates["A"].resource_count_is("AWS::IAM::AccessKey", 0)


def test_tenant_scope_is_stated_per_deployment_and_only_where_the_warehouse_is(templates):
    """
    .env.defaults does not set TENANT_SCOPE, so the runtime that queries the
    warehouse gets it from its stack, and the stack cannot be built without
    saying which. The agent runtime never reaches the warehouse and is not told.
    """
    assert runtime(templates["M"])["EnvironmentVariables"]["TENANT_SCOPE"] == "off"
    assert "TENANT_SCOPE" not in runtime(templates["A"])["EnvironmentVariables"]

    app = cdk.App()
    env = cdk.Environment(account="111122223333", region="us-east-1")
    secrets = SecretsStack(app, "S", env=env)
    with pytest.raises(TypeError, match="tenant_scope"):
        McpRuntimeStack(app, "M1", secrets=secrets, env=env)
    with pytest.raises(ValueError, match="neither 'on' nor 'off'"):
        McpRuntimeStack(app, "M2", secrets=secrets, tenant_scope="OFF ", env=env)
    # "on" goes with who is scoped to what, and "off" with nothing: either
    # alone is a runtime that refuses everyone or does not start.
    with pytest.raises(ValueError, match="refuses every user"):
        McpRuntimeStack(app, "M3", secrets=secrets, tenant_scope="on", env=env)
    settings = {"TENANT_DEFAULT_ROLE": "SHOP_TENANT", "TENANT_INTERNAL_USERS": "ada"}
    with pytest.raises(ValueError, match="says nobody is scoped"):
        McpRuntimeStack(app, "M4", secrets=secrets, tenant_scope="off", scope_settings=settings, env=env)
    # Names only: a key under any name is not a setting this takes.
    with pytest.raises(ValueError, match="SNOWFLAKE_PRIVATE_KEY"):
        McpRuntimeStack(
            app, "M5", secrets=secrets, tenant_scope="on", scope_settings={**settings, "SNOWFLAKE_PRIVATE_KEY": "x"}, env=env
        )
    scoped = runtime(Template.from_stack(
        McpRuntimeStack(app, "M6", secrets=secrets, tenant_scope="on", scope_settings=settings, env=env)
    ))["EnvironmentVariables"]
    assert scoped["TENANT_SCOPE"] == "on"
    assert {k: scoped[k] for k in settings} == settings
    assert not [name for name in SCOPE_SETTINGS if "KEY" in name or "PASS" in name]


def test_the_deployment_scopes_its_visitors_and_the_agent_starts_with_what_it_says(monkeypatch):
    """
    What infra/app.py deploys, read by the configuration the container reads
    it with: it has to start, answer a visitor as one tenant's role, and keep
    the role that sees every tenant on a connection the visitor's never is.
    """
    from agent_app.canary import CANARY_USER
    from agent_app.config import Config
    from agent_app.deployment import deployed_scope

    scope, settings = deployed_scope()
    assert scope == "on"
    assert set(settings) <= SCOPE_SETTINGS

    monkeypatch.setenv("WAREHOUSE", "snowflake")
    monkeypatch.setenv("TENANT_SCOPE", scope)
    for name in SCOPE_SETTINGS:
        monkeypatch.setenv(name, settings.get(name, ""))
    # The two keys come from the database secret; any text stands for them here.
    monkeypatch.setenv("SNOWFLAKE_PRIVATE_KEY", "the login user's key")
    monkeypatch.setenv("SNOWFLAKE_ANALYST_PRIVATE_KEY", "the analysts' user's key")
    config = Config.new_from_env_var()
    access = config.tenant_access

    # The connection itself sees no tenant; the analysts' role is another user's.
    assert (access.login_role, access.internal_role) == ("CITYPULSE_LOGIN", "CITYPULSE_ANALYST")
    assert access.internal_connection and config.snowflake_analyst_user != config.snowflake_user
    for visitor in ("anonymous", "someone-who-signed-in", ""):
        decision = access.role_for(visitor)
        assert (decision.role, decision.internal, decision.refused) == ("CITYPULSE_TENANT_DEMO", False, None), visitor
    # The canary's figures count every tenant, so its login is named internal.
    for analyst in (CANARY_USER, "chenziliang1"):
        decision = access.role_for(analyst)
        assert (decision.role, decision.internal, decision.refused) == ("CITYPULSE_ANALYST", True, None), analyst
    # Logins are matched as written: no near miss is an analyst.
    assert not access.role_for("Canary").internal


def test_the_deployment_and_every_workflow_that_queries_say_what_scope_is():
    """The other places the agent runs with warehouse credentials: each has to say it too."""
    from agent_app.deployment import deployed_scope

    root = Path(__file__).resolve().parents[1]
    assert deployed_scope()[0] == "on"
    for workflow in sorted((root / ".github" / "workflows").glob("*.yml")):
        text = workflow.read_text()
        if "SNOWFLAKE_PRIVATE_KEY" in text:
            # One workflow is there to take the scoped path, and says "on".
            said = 'TENANT_SCOPE: "on"' if workflow.name == "tenant-scope.yml" else 'TENANT_SCOPE: "off"'
            assert said in text, workflow.name
    assert 'TENANT_SCOPE="off"' in (root / ".env.example").read_text()


def test_quota_table_matches_env_defaults_and_expires_daily_rows():
    """
    `agent_app/quota.py` reads the table's name from .env.defaults and the
    stack creates it by name; the two strings must stay one. The daily rows
    carry a TTL so a public demo's counters do not accumulate forever.
    """
    from citypulse_infra.stacks import QUOTA_TABLE_NAME

    root = Path(__file__).resolve().parents[1]
    assert f'DYNAMODB_TABLE_NAME_QUOTA="{QUOTA_TABLE_NAME}"' in (root / ".env.defaults").read_text()
    app = cdk.App()
    env = cdk.Environment(account="111122223333", region="us-east-1")
    secrets = SecretsStack(app, "S", env=env)
    mcp = McpRuntimeStack(app, "M", secrets=secrets, tenant_scope="off", env=env)
    t = Template.from_stack(AgentRuntimeStack(app, "A", secrets=secrets, mcp=mcp, env=env))
    t.has_resource_properties("AWS::DynamoDB::Table", Match.object_like({
        "TableName": QUOTA_TABLE_NAME,
        "KeySchema": [{"AttributeName": "app_id", "KeyType": "HASH"}],
        "BillingMode": "PAY_PER_REQUEST",
        "TimeToLiveSpecification": {"AttributeName": "ttl", "Enabled": True},
    }))


def test_dockerignore_allows_what_the_build_needs_and_never_env():
    """
    CDK copies the context through .dockerignore before building, so a file
    missing from the allow-list is missing from the build -- the Dockerfile
    included, which a plain local `docker build` would never reveal.
    """
    root = Path(__file__).resolve().parents[1]
    lines = [l.strip() for l in (root / ".dockerignore").read_text().splitlines()]
    allowed = {l[1:] for l in lines if l.startswith("!")}
    assert lines[lines.index("*")] == "*"
    for needed in ("infra/docker/Dockerfile", "infra/docker/entrypoint.sh", "pyproject.toml", "uv.lock"):
        assert needed in allowed
    assert not any(".env" == a or a.startswith(".env ") for a in allowed)


def test_vercelignore_is_an_allow_list_without_secrets_or_the_seed():
    """The Vercel CLI uploads whatever this file does not skip, .env included."""
    root = Path(__file__).resolve().parents[1]
    lines = [l.strip() for l in (root / ".vercelignore").read_text().splitlines()]
    entries = [l for l in lines if l and not l.startswith("#")]
    assert entries[0] == "/*"
    allowed = {l[1:] for l in entries if l.startswith("!")}
    for needed in ("api", "app", "agent_app", "data", "package.json", "uv.lock", "vercel.json"):
        assert needed in allowed
    assert not allowed & {".env", "dataset", "infra", "tmp"}


def test_dashboard_and_nine_alarms(templates):
    templates["O"].resource_count_is("AWS::CloudWatch::Dashboard", 1)
    templates["O"].resource_count_is("AWS::CloudWatch::Alarm", 9)
    body = json.dumps(templates["O"].to_json())
    for widget in ("1. Warehouse queries", "2. Tool error rate", "3. Latency", "4. Tokens", "5. Cold starts", "6. Questions per day", "7. Canary"):
        assert widget in body
    # The one alarm about being wrong: a single canary failure in a day trips it.
    templates["O"].has_resource_properties("AWS::CloudWatch::Alarm", Match.object_like({
        "MetricName": "CanaryFailures", "Threshold": 1, "ComparisonOperator": "GreaterThanOrEqualToThreshold",
    }))
    # And the one about the canary not having asked at all: no data for 36
    # hours is the alarm, where every other alarm reads no data as quiet.
    templates["O"].has_resource_properties("AWS::CloudWatch::Alarm", Match.object_like({
        "MetricName": "CanaryQuestions", "Threshold": 1, "ComparisonOperator": "LessThanThreshold",
        "Period": 6 * 3600, "EvaluationPeriods": 6, "DatapointsToAlarm": 6, "TreatMissingData": "breaching",
        "Dimensions": [{"Name": "Component", "Value": "canary"}],
    }))
    alarms = templates["O"].find_resources("AWS::CloudWatch::Alarm").values()
    assert sorted(a["Properties"]["TreatMissingData"] for a in alarms) == ["breaching"] + ["notBreaching"] * 8
    # Each of them tells the topic.
    assert all(len(a["Properties"]["AlarmActions"]) == 1 for a in alarms)
    # One audit row that could not be written is one too many to stay quiet about.
    templates["O"].has_resource_properties("AWS::CloudWatch::Alarm", Match.object_like({
        "MetricName": "AuditWriteFailures", "Threshold": 1, "ComparisonOperator": "GreaterThanOrEqualToThreshold",
        "Dimensions": [{"Name": "Component", "Value": "mcp"}],
    }))
    # Nor is one answer written again for its numbers, or one withheld, in a
    # day: both under the names the agent counts them by.
    counted = (Path(__file__).resolve().parents[1] / "agent_app" / "agentcore_app.py").read_text(encoding="utf-8")
    for name in ("NumberCheckRetries", "WithheldAnswers"):
        assert f'm.put("{name}"' in counted
        templates["O"].has_resource_properties("AWS::CloudWatch::Alarm", Match.object_like({
            "MetricName": name, "Statistic": "Sum", "Period": 24 * 3600, "EvaluationPeriods": 1,
            "Threshold": 1, "ComparisonOperator": "GreaterThanOrEqualToThreshold",
            "TreatMissingData": "notBreaching", "Dimensions": [{"Name": "Component", "Value": "agent"}],
        }))


def test_alarms_are_mailed_to_a_stated_address_or_stated_as_off(templates):
    """
    Every alarm's only action is the topic, so with no subscription they are
    all silent. The stack cannot be built without an address or "off", and
    the address comes from the deploy's environment, not from this repository.
    """
    templates["O"].has_resource_properties("AWS::SNS::Subscription", {
        "Protocol": "email", "Endpoint": "oncall@example.com", "TopicArn": Match.any_value(),
    })
    templates["O"].resource_count_is("AWS::SNS::Subscription", 1)

    app = cdk.App()
    env = cdk.Environment(account="111122223333", region="us-east-1")
    with pytest.raises(TypeError, match="alarm_email"):
        ObservabilityStack(app, "O1", env=env)
    for n, wrong in enumerate(["", "OFF", "nobody", "a b@example.com", "two@example.com, more@example.com"]):
        with pytest.raises(ValueError, match="neither an email address nor 'off'") as e:
            ObservabilityStack(app, f"W{n}", alarm_email=wrong, env=env)
        # The message goes to a public log.
        assert not wrong or wrong not in str(e.value)
    quiet = Template.from_stack(ObservabilityStack(app, "O2", alarm_email="off", env=env))
    quiet.resource_count_is("AWS::SNS::Subscription", 0)
    quiet.resource_count_is("AWS::CloudWatch::Alarm", 9)

    root = Path(__file__).resolve().parents[1]
    entry = (root / "infra" / "app.py").read_text()
    assert 'alarm_email=os.environ.get("ALARM_EMAIL", "").strip()' in entry
    assert re.search(r"[\w.+-]+@[\w-]+\.[a-z]{2,}", entry) is None
    assert "ALARM_EMAIL: ${{ secrets.ALARM_EMAIL }}" in (root / ".github" / "workflows" / "ci.yml").read_text()


def test_github_deploy_role_is_main_branch_only_and_can_only_hop_to_cdk_roles():
    app = cdk.App()
    stack = GithubDeployStack(
        app,
        "G",
        subject_prefix="repo:acme@1/widgets@2",
        env=cdk.Environment(account="111122223333", region="us-east-1"),
    )
    t = Template.from_stack(stack)
    t.has_resource_properties(
        "AWS::IAM::Role",
        {
            "AssumeRolePolicyDocument": Match.object_like(
                {
                    "Statement": [
                        Match.object_like(
                            {
                                "Action": "sts:AssumeRoleWithWebIdentity",
                                "Condition": {
                                    "StringEquals": {
                                        "token.actions.githubusercontent.com:aud": "sts.amazonaws.com",
                                        "token.actions.githubusercontent.com:sub": "repo:acme@1/widgets@2:ref:refs/heads/main",
                                    }
                                },
                            }
                        )
                    ]
                }
            )
        },
    )
    body = json.dumps(t.to_json())
    assert "cdk-hnb659fds-*-111122223333-us-east-1" in body
    # The hop to CDK's roles, plus exactly what the canary needs: ask the one
    # agent, find it, report one metric. Nothing else.
    policies = t.find_resources("AWS::IAM::Policy")
    statements = [st for p in policies.values() for st in p["Properties"]["PolicyDocument"]["Statement"]]
    actions = {
        a for st in statements for a in (st["Action"] if isinstance(st["Action"], list) else [st["Action"]])
    }
    assert actions == {
        "sts:AssumeRole", "sts:TagSession",
        "bedrock-agentcore:InvokeAgentRuntime", "cloudformation:DescribeStacks", "cloudwatch:PutMetricData",
    }
    by_sid = {st.get("Sid"): st for st in statements}
    assert by_sid["CanaryAsksTheAgent"]["Resource"] == [
        "arn:aws:bedrock-agentcore:us-east-1:111122223333:runtime/citypulse_agent*"
    ] or by_sid["CanaryAsksTheAgent"]["Resource"] == "arn:aws:bedrock-agentcore:us-east-1:111122223333:runtime/citypulse_agent*"
    assert by_sid["CanaryReportsToTheDashboard"]["Condition"] == {"StringEquals": {"cloudwatch:namespace": "CityPulse"}}
    assert "bedrock:InvokeModel" not in body


def test_the_tenant_scope_workflow_maps_the_logins_the_check_asks_as():
    """The workflow's env and the check's defaults are two files; a rename in one refuses every run."""
    import yaml

    from agent_app import scope_check
    from agent_app.tenant_access import parse_logins, parse_role_map

    root = Path(__file__).resolve().parents[1]
    workflow = yaml.safe_load((root / ".github" / "workflows" / "tenant-scope.yml").read_text())
    env = workflow["jobs"]["check"]["env"]
    assert env["TENANT_SCOPE"] == "on"
    assert parse_role_map(env["TENANT_ROLE_MAP"]) == {scope_check.TENANT_LOGIN: "CITYPULSE_TENANT_DEMO"}
    assert parse_logins(env["TENANT_INTERNAL_USERS"]) == {scope_check.ANALYST_LOGIN}
    # No default role: the login nothing is mapped for has to be refused.
    assert "TENANT_DEFAULT_ROLE" not in env
    # No model key and no audit key: it calls no model and writes nothing.
    assert set(env) == {"SNOWFLAKE_PRIVATE_KEY", "TENANT_SCOPE", "TENANT_ROLE_MAP", "TENANT_INTERNAL_USERS"}
    # A failed check must fail the step: the pipe into tee would otherwise hide it.
    steps = {s.get("name"): s for s in workflow["jobs"]["check"]["steps"]}
    for name in ("Ask the tool as three users", "Ask again as the deployment answers a visitor", "The warehouse tests"):
        assert "set -o pipefail" in steps[name]["run"], name
    # The second pass maps its users the way the deployment does: nobody by
    # name, and the role infra/app.py gives a login it does not know.
    from agent_app.deployment import deployed_scope

    again = steps["Ask again as the deployment answers a visitor"]
    _, deployed = deployed_scope()
    assert again["env"] == {"TENANT_ROLE_MAP": "", "TENANT_DEFAULT_ROLE": deployed["TENANT_DEFAULT_ROLE"]}
    assert "TENANT_ROLE_MAP" not in deployed and "tee -a scope.log" in again["run"]
    assert "infra/app.py" in workflow[True]["pull_request"]["paths"]
    # pytest is an extra: a plain sync installs the app and not the tests' runner.
    assert "--extra test" in steps["Install"]["run"]
    assert scope_check.HOW_TO.endswith(
        f'TENANT_SCOPE=on TENANT_ROLE_MAP="{env["TENANT_ROLE_MAP"]}" TENANT_INTERNAL_USERS="{env["TENANT_INTERNAL_USERS"]}"'
    )


def test_the_canary_job_keeps_the_answers_it_was_given():
    """A PASS is a figure neither wrong nor leaked; how the agent worded it is only in the report."""
    import yaml

    from agent_app.paths import path_enum

    root = Path(__file__).resolve().parents[1]
    workflow = yaml.safe_load((root / ".github" / "workflows" / "canary.yml").read_text())
    kept = [s for s in workflow["jobs"]["canary"]["steps"] if "upload-artifact" in s.get("uses", "")]
    assert len(kept) == 1
    # Where the command writes it, and after a failed run as much as a passed one.
    assert kept[0]["with"]["path"] == f"{path_enum.dir_canary_reports.relative_to(root)}/*.json"
    assert kept[0]["if"].startswith("always()")
