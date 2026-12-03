# -*- coding: utf-8 -*-

"""
The deployment, as four stacks, plus the role GitHub Actions deploys them with.

    Secrets -> McpRuntime -> AgentRuntime -> Observability
    GithubDeploy

Skipped on purpose: the network stack (both runtimes run in AgentCore's PUBLIC
network mode, so there is no VPC, NAT or endpoint to pay for while idle) and
the knowledge base stack (the knowledge base is deferred). The models are
reached over the Anthropic API, so no role has bedrock:InvokeModel.
"""

import re

from aws_cdk import CfnOutput, Duration, RemovalPolicy, SecretValue, Stack
from aws_cdk import aws_cloudwatch as cw
from aws_cdk import aws_cloudwatch_actions as cw_actions
from aws_cdk import aws_dynamodb as dynamodb
from aws_cdk import aws_iam as iam
from aws_cdk import aws_secretsmanager as secretsmanager
from aws_cdk import aws_sns as sns
from aws_cdk import aws_sns_subscriptions as sns_subscriptions
from constructs import Construct

from .runtime import METRICS_NAMESPACE, AgentCoreRuntime, agent_image

#: Keys each secret holds. The values are filled after deploy with
#: `agent-app push-secrets`, never written here: CDK only creates the shape.
LLM_SECRET_KEYS = ["ANTHROPIC_API_KEY"]
DB_SECRET_KEYS = ["DB_HOST", "DB_PORT", "DB_USER", "DB_PASS", "DB_NAME"]

#: What a deployment that scopes its users says about them, in the tools
#: runtime's environment: who logs in, as which role, and which role each
#: login's queries run as (.env.defaults has the meaning of each). Names
#: only. The keys of the users named here travel in the database secret.
SCOPE_SETTINGS = frozenset({
    "SNOWFLAKE_USER",
    "SNOWFLAKE_ROLE",
    "SNOWFLAKE_ANALYST_USER",
    "TENANT_INTERNAL_ROLE",
    "TENANT_INTERNAL_USERS",
    "TENANT_ROLE_MAP",
    "TENANT_DEFAULT_ROLE",
    "TENANT_ROLE_TABLE",
})

#: The spend counters' table. The same string is DYNAMODB_TABLE_NAME_QUOTA in
#: .env.defaults; a test holds the two together.
QUOTA_TABLE_NAME = "citypulse-quota"

#: Claude Sonnet list price per million tokens, for the cost estimate on
#: the dashboard. An estimate, not the bill: update it with the price.
INPUT_USD_PER_MTOK = 2.0
OUTPUT_USD_PER_MTOK = 10.0


def _placeholder_secret(scope: Construct, id: str, name: str, keys: list[str], description: str):
    return secretsmanager.Secret(
        scope,
        id,
        secret_name=name,
        description=description,
        secret_object_value={k: SecretValue.unsafe_plain_text("") for k in keys},
        removal_policy=RemovalPolicy.DESTROY,
    )


class SecretsStack(Stack):
    def __init__(self, scope: Construct, id: str, **kwargs):
        super().__init__(scope, id, **kwargs)
        self.llm = _placeholder_secret(
            self, "Llm", "citypulse/llm", LLM_SECRET_KEYS, "Model API key for the agent and SQL writer"
        )
        self.db = _placeholder_secret(
            self, "Db", "citypulse/db", DB_SECRET_KEYS, "Warehouse connection for the MCP tools"
        )


class McpRuntimeStack(Stack):
    """
    The data tools: warehouse_query and visualize, over MCP.

    ``tenant_scope`` is TENANT_SCOPE for this deployment, "off" or "on", and
    has no default: .env.defaults does not set it either, so a runtime that
    reaches the warehouse without it refuses every query instead of running
    every user as the service role. Whoever adds a deployment has to say which.

    ``scope_settings`` is what "on" goes with (SCOPE_SETTINGS): "on" with
    nothing beside it refuses every user, and "off" with a map beside it does
    not start, so both fail here, at synth, and not in a running container.
    """

    def __init__(
        self,
        scope: Construct,
        id: str,
        *,
        secrets: SecretsStack,
        tenant_scope: str,
        scope_settings: dict[str, str] | None = None,
        **kwargs,
    ):
        super().__init__(scope, id, **kwargs)
        if tenant_scope not in ("off", "on"):
            raise ValueError(f"tenant_scope {tenant_scope!r} is neither 'on' nor 'off'")
        settings = dict(scope_settings or {})
        unknown = sorted(set(settings) - SCOPE_SETTINGS)
        if unknown:
            raise ValueError(f"scope_settings has {', '.join(unknown)}: not one of {', '.join(sorted(SCOPE_SETTINGS))}")
        if tenant_scope == "off" and settings:
            raise ValueError("tenant_scope 'off' says nobody is scoped; scope_settings says who is. One of the two is wrong")
        if tenant_scope == "on" and not settings:
            raise ValueError("tenant_scope 'on' with no scope_settings refuses every user: say who runs as which role")
        self.mcp = AgentCoreRuntime(
            self,
            "Mcp",
            runtime_name="citypulse_mcp",
            protocol="MCP",
            image=agent_image(self, "Image"),
            environment={"AGENT_APP_ROLE": "mcp", "TENANT_SCOPE": tenant_scope, **settings},
            # The writer needs the model key; only this runtime sees the database.
            secrets=[secrets.db, secrets.llm],
            description="CityPulse 311 Lens data tools (warehouse_query, visualize)",
        )
        CfnOutput(self, "McpRuntimeArn", value=self.mcp.arn)


class AgentRuntimeStack(Stack):
    """The agent, plus the one identity allowed to call it from the web app."""

    def __init__(
        self, scope: Construct, id: str, *, secrets: SecretsStack, mcp: McpRuntimeStack, **kwargs
    ):
        super().__init__(scope, id, **kwargs)
        mcp_arn = mcp.mcp.arn
        self.agent = AgentCoreRuntime(
            self,
            "Agent",
            runtime_name="citypulse_agent",
            protocol="HTTP",
            image=agent_image(self, "Image"),
            environment={"AGENT_APP_ROLE": "agent", "MCP_RUNTIME_ARN": mcp_arn},
            secrets=[secrets.llm],
            description="CityPulse 311 Lens agent",
        )
        # The agent reaches its tools only through AgentCore, signed with this role.
        self.agent.role.add_to_policy(iam.PolicyStatement(
            actions=["bedrock-agentcore:InvokeAgentRuntime"],
            resources=[mcp_arn, f"{mcp_arn}/*"],
        ))

        # The spend counters (agent_app/quota.py): one row per month for the
        # whole demo, one row per network address and day because the chat
        # needs no sign-in. The daily rows carry a `ttl` and expire on their
        # own. Named, so DYNAMODB_TABLE_NAME_QUOTA in .env.defaults can be a
        # plain string rather than a stack output.
        self.quota = dynamodb.Table(
            self,
            "Quota",
            table_name=QUOTA_TABLE_NAME,
            partition_key=dynamodb.Attribute(name="app_id", type=dynamodb.AttributeType.STRING),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            time_to_live_attribute="ttl",
            removal_policy=RemovalPolicy.DESTROY,
        )

        # Vercel has no IAM role, so the web app signs with this user's keys.
        # It can do exactly two things: invoke this agent, and keep the
        # counters. Create its access key by hand; a key minted here would sit
        # in the CloudFormation template.
        self.web_invoker = iam.User(self, "WebInvoker", user_name="citypulse-web-invoker")
        self.web_invoker.add_to_policy(iam.PolicyStatement(
            actions=["bedrock-agentcore:InvokeAgentRuntime"],
            resources=[self.agent.arn, f"{self.agent.arn}/*"],
        ))
        self.web_invoker.add_to_policy(iam.PolicyStatement(
            actions=["dynamodb:GetItem", "dynamodb:UpdateItem"],
            resources=[self.quota.table_arn],
        ))

        CfnOutput(self, "AgentRuntimeArn", value=self.agent.arn)
        CfnOutput(self, "WebInvokerUser", value=self.web_invoker.user_name)
        CfnOutput(self, "QuotaTable", value=self.quota.table_name)


def _metric(name: str, component: str, stat: str = "Sum", period: Duration = Duration.minutes(5), **dims):
    return cw.Metric(
        namespace=METRICS_NAMESPACE,
        metric_name=name,
        dimensions_map={"Component": component, **dims},
        statistic=stat,
        period=period,
    )


#: Every status warehouse_query reports (agent_app/mcp_server/models.py).
QUERY_STATUSES = ["ok", "empty", "needs_clarification", "blocked", "timeout", "sql_error"]


class ObservabilityStack(Stack):
    """
    The dashboard and alarms, on the app's own metrics.

    ``alarm_email`` is where an alarm is mailed, or "off", and has no default:
    every alarm here only tells the topic, and a topic nobody is subscribed to
    tells nobody. Whoever adds a deployment has to say who reads them, or say
    that nobody does. AWS mails the address a link first and sends nothing
    until it is followed.
    """

    def __init__(self, scope: Construct, id: str, *, alarm_email: str, **kwargs):
        if alarm_email != "off" and not re.fullmatch(r"[^@\s,;]+@[^@\s,;]+\.[^@\s,;]+", alarm_email):
            # Without the value: the deploy's log is public and the address is not.
            raise ValueError("alarm_email is neither an email address nor 'off'")
        super().__init__(scope, id, **kwargs)
        self.topic = sns.Topic(self, "Alarms", topic_name="citypulse-alarms")
        if alarm_email != "off":
            self.topic.add_subscription(sns_subscriptions.EmailSubscription(alarm_email))

        by_status = {s: _metric("WarehouseQueries", "mcp", Status=s) for s in QUERY_STATUSES}
        total = cw.MathExpression(
            expression=" + ".join(f"FILL({s}, 0)" for s in QUERY_STATUSES),
            using_metrics={s: m for s, m in by_status.items()},
            label="All queries",
            period=Duration.minutes(5),
        )
        error_rate = cw.MathExpression(
            expression=(
                "100 * (FILL(sql_error, 0) + FILL(timeout, 0)) / "
                f"IF(({total.expression}) > 0, ({total.expression}), 1)"
            ),
            using_metrics=dict(by_status),
            label="Tool error rate (%)",
            period=Duration.minutes(5),
        )
        turn_p95 = _metric("TurnLatency", "agent", stat="p95")
        tokens = {
            "ai": _metric("InputTokens", "agent", period=Duration.days(1)),
            "ao": _metric("OutputTokens", "agent", period=Duration.days(1)),
            "wi": _metric("InputTokens", "mcp", period=Duration.days(1)),
            "wo": _metric("OutputTokens", "mcp", period=Duration.days(1)),
        }
        daily_cost = cw.MathExpression(
            expression=(
                f"(FILL(ai,0) + FILL(wi,0)) * {INPUT_USD_PER_MTOK} / 1000000 + "
                f"(FILL(ao,0) + FILL(wo,0)) * {OUTPUT_USD_PER_MTOK} / 1000000"
            ),
            using_metrics=tokens,
            label="Estimated model cost (USD/day)",
            period=Duration.days(1),
        )

        dashboard = cw.Dashboard(self, "Dashboard", dashboard_name="CityPulse-311-Lens")
        dashboard.add_widgets(
            cw.GraphWidget(
                title="1. Warehouse queries by status",
                left=list(by_status.values()),
                stacked=True,
                width=12,
            ),
            cw.GraphWidget(title="2. Tool error rate (%)", left=[error_rate], width=12),
        )
        dashboard.add_widgets(
            cw.GraphWidget(
                title="3. Latency p50 / p95 (s)",
                left=[
                    _metric("TurnLatency", "agent", stat="p50"),
                    turn_p95,
                    _metric("WarehouseQueryLatency", "mcp", stat="p95"),
                ],
                width=12,
            ),
            cw.GraphWidget(
                title="4. Tokens and estimated cost per day",
                left=list(tokens.values()),
                right=[daily_cost],
                width=12,
            ),
        )
        dashboard.add_widgets(
            cw.GraphWidget(
                title="5. Cold starts (first turn in a microVM)",
                left=[_metric("ColdStartTurns", "agent", period=Duration.hours(1))],
                width=12,
            ),
            cw.GraphWidget(
                title="6. Questions per day",
                left=[_metric("Turns", "agent", period=Duration.days(1))],
                width=12,
            ),
        )
        # The one widget about being right rather than up: the canary's
        # failures per day, published by the morning workflow.
        canary_failures = _metric("CanaryFailures", "canary", period=Duration.days(1))
        dashboard.add_widgets(
            cw.GraphWidget(
                title="7. Canary: wrong answers per day",
                left=[canary_failures, _metric("CanaryQuestions", "canary", period=Duration.days(1))],
                width=12,
            ),
        )

        alarms = [
            cw.Alarm(
                self, "ToolErrorRate",
                alarm_description="More than 10% of warehouse queries failed or timed out over 5 minutes",
                metric=error_rate, threshold=10, evaluation_periods=1,
                treat_missing_data=cw.TreatMissingData.NOT_BREACHING,
            ),
            cw.Alarm(
                self, "TurnLatencyP95",
                # The doc's 12s cannot hold with two model calls per question
                # (agent, then SQL writer): the golden set measures a 13.4s p95
                # warm (the eval gate is 15s), and a cold start takes 30-40s.
                # 30s for 10 minutes flags a real regression, not one cold start.
                alarm_description="p95 time to answer above 30s for 10 minutes",
                metric=turn_p95, threshold=30, evaluation_periods=2,
                treat_missing_data=cw.TreatMissingData.NOT_BREACHING,
            ),
            cw.Alarm(
                self, "BlockedQueries",
                alarm_description="More than 20 refused queries in an hour: probing for writes or personal data",
                metric=_metric("WarehouseQueries", "mcp", period=Duration.hours(1), Status="blocked"),
                threshold=20, evaluation_periods=1,
                treat_missing_data=cw.TreatMissingData.NOT_BREACHING,
            ),
            cw.Alarm(
                self, "DailyModelCost",
                # The doc's monthly cap was $600; a day at $20 is on that pace.
                alarm_description="Estimated model spend above $20 in a day",
                metric=daily_cost, threshold=20, evaluation_periods=1,
                treat_missing_data=cw.TreatMissingData.NOT_BREACHING,
            ),
            cw.Alarm(
                self, "CanaryFailed",
                alarm_description="The morning canary found an answer that does not match the semantic layer's own figure",
                metric=canary_failures, threshold=1, evaluation_periods=1,
                comparison_operator=cw.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
                treat_missing_data=cw.TreatMissingData.NOT_BREACHING,
            ),
            cw.Alarm(
                self, "CanaryMissing",
                # CanaryFailed counts wrong answers, and a canary that did not
                # run has none. The one alarm here that takes no data as the
                # bad news: the other metrics are only sent when something
                # happens, this one every day. Six 6-hour periods and not one
                # day: GitHub starts the schedule 5 to 13 hours late (November
                # 2026: 30 runs, up to 29 hours and four empty periods apart),
                # and a day's window would trip on a run that was only late.
                alarm_description="No canary question in the last 36 hours: the daily workflow did not run, or stopped before it reported",
                metric=_metric("CanaryQuestions", "canary", period=Duration.hours(6)),
                threshold=1, evaluation_periods=6, datapoints_to_alarm=6,
                comparison_operator=cw.ComparisonOperator.LESS_THAN_THRESHOLD,
                treat_missing_data=cw.TreatMissingData.BREACHING,
            ),
            cw.Alarm(
                self, "AuditWriteFailed",
                # The answer has already gone out when the insert fails, so
                # nothing else notices: a role that lost its INSERT, or a
                # writer role deployed before its grants, loses every row.
                alarm_description="A query log or feedback row could not be written to the warehouse",
                metric=_metric("AuditWriteFailures", "mcp"), threshold=1, evaluation_periods=1,
                comparison_operator=cw.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
                treat_missing_data=cw.TreatMissingData.NOT_BREACHING,
            ),
            # The number check at work (UNVERIFIED_NUMBERS=block). The golden
            # set and the canary rewrite and withhold nothing, so one of
            # either in a day is worth reading: a number no query returned,
            # or a true answer the check took for one. A day's sum: a second
            # one on the same day does not mail again.
            cw.Alarm(
                self, "NumberCheckRetries",
                alarm_description="An answer was written again today because a number in it was in no query result",
                metric=_metric("NumberCheckRetries", "agent", period=Duration.days(1)),
                threshold=1, evaluation_periods=1,
                comparison_operator=cw.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
                treat_missing_data=cw.TreatMissingData.NOT_BREACHING,
            ),
            cw.Alarm(
                self, "WithheldAnswers",
                # What the visitor got was the notice and the results alone.
                alarm_description="An answer was withheld today: its rewrite still had a number that was in no query result",
                metric=_metric("WithheldAnswers", "agent", period=Duration.days(1)),
                threshold=1, evaluation_periods=1,
                comparison_operator=cw.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
                treat_missing_data=cw.TreatMissingData.NOT_BREACHING,
            ),
        ]
        for alarm in alarms:
            alarm.add_alarm_action(cw_actions.SnsAction(self.topic))

        CfnOutput(self, "AlarmTopicArn", value=self.topic.topic_arn)


#: CDK's default bootstrap qualifier: the roles `cdk bootstrap` created.
CDK_QUALIFIER = "hnb659fds"


class GithubDeployStack(Stack):
    """
    The role GitHub Actions deploys with, through OIDC: no AWS key is stored
    in GitHub. Only workflow runs on the repository's main branch can assume
    it, and all it may do is assume CDK's own bootstrap roles, which hold the
    actual deploy permissions -- the same path a local `cdk deploy` takes.

    The account already has the GitHub OIDC provider (one per account), so it
    is referenced, not created.

    :param subject_prefix: The token's ``sub`` up to the ref, as the repository
        sends it (``gh api repos/<repo>/actions/oidc/customization/sub``). This
        repository uses GitHub's immutable form, ``repo:<owner>@<owner id>/
        <name>@<repo id>``: a deleted and re-created repository of the same name
        gets a new id, so it cannot take over the role.
    """

    def __init__(self, scope: Construct, id: str, *, subject_prefix: str, branch: str = "main", **kwargs):
        super().__init__(scope, id, **kwargs)
        provider_arn = f"arn:aws:iam::{self.account}:oidc-provider/token.actions.githubusercontent.com"
        role = iam.Role(
            self,
            "DeployRole",
            role_name="citypulse-github-deploy",
            description=f"GitHub Actions deploys from {subject_prefix}, branch {branch}",
            max_session_duration=Duration.hours(1),
            assumed_by=iam.FederatedPrincipal(
                provider_arn,
                conditions={
                    "StringEquals": {
                        "token.actions.githubusercontent.com:aud": "sts.amazonaws.com",
                        "token.actions.githubusercontent.com:sub": f"{subject_prefix}:ref:refs/heads/{branch}",
                    }
                },
                assume_role_action="sts:AssumeRoleWithWebIdentity",
            ),
        )
        role.add_to_policy(
            iam.PolicyStatement(
                actions=["sts:AssumeRole", "sts:TagSession"],
                resources=[f"arn:aws:iam::{self.account}:role/cdk-{CDK_QUALIFIER}-*-{self.account}-{self.region}"],
            )
        )
        # The morning canary (.github/workflows/canary.yml) runs as this role
        # too: it asks the deployed agent its questions, finds the agent's ARN
        # in the stack's outputs, and reports the result as a metric the
        # dashboard's alarm watches. By name pattern rather than by reference,
        # so this stack does not depend on the agent's.
        role.add_to_policy(
            iam.PolicyStatement(
                sid="CanaryAsksTheAgent",
                actions=["bedrock-agentcore:InvokeAgentRuntime"],
                resources=[
                    f"arn:aws:bedrock-agentcore:{self.region}:{self.account}:runtime/citypulse_agent*",
                ],
            )
        )
        role.add_to_policy(
            iam.PolicyStatement(
                sid="CanaryFindsTheAgent",
                actions=["cloudformation:DescribeStacks"],
                resources=[f"arn:aws:cloudformation:{self.region}:{self.account}:stack/CityPulseAgentRuntime/*"],
            )
        )
        role.add_to_policy(
            iam.PolicyStatement(
                sid="CanaryReportsToTheDashboard",
                actions=["cloudwatch:PutMetricData"],
                resources=["*"],
                conditions={"StringEquals": {"cloudwatch:namespace": METRICS_NAMESPACE}},
            )
        )
        CfnOutput(self, "DeployRoleArn", value=role.role_arn)
