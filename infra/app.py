# -*- coding: utf-8 -*-

"""
CDK entry point: `npx aws-cdk@2 deploy --all` from infra/ (see the infra-*
tasks in mise.toml). Deploys to the account and region of the current AWS
credentials; us-east-1 unless CDK_DEFAULT_REGION says otherwise.
"""

import os

import aws_cdk as cdk

from citypulse_infra.stacks import (
    AgentRuntimeStack,
    GithubDeployStack,
    McpRuntimeStack,
    ObservabilityStack,
    SecretsStack,
)

app = cdk.App()
env = cdk.Environment(
    account=os.environ.get("CDK_DEFAULT_ACCOUNT"),
    region=os.environ.get("CDK_DEFAULT_REGION", "us-east-1"),
)

secrets = SecretsStack(app, "CityPulseSecrets", env=env)
# "on": every user is scoped, and the warehouse is what holds it. The tools
# log in as a role the row access policy shows no tenant to; a visitor, signed
# in or not, is answered as the demo tenant's role and sees that one city; the
# logins named as internal see every tenant, on a connection of their own as a
# user of their own (.env.defaults has each setting's meaning). "canary" is
# the morning canary's login, whose figures count every tenant. Both users'
# keys are in the database secret: `agent-app push-secrets`, run with these
# same settings, before this deploys.
mcp = McpRuntimeStack(
    app,
    "CityPulseMcpRuntime",
    secrets=secrets,
    tenant_scope="on",
    scope_settings={
        "SNOWFLAKE_USER": "CITYPULSE_SCOPED_SVC",
        "SNOWFLAKE_ROLE": "CITYPULSE_LOGIN",
        "TENANT_INTERNAL_ROLE": "CITYPULSE_ANALYST",
        "SNOWFLAKE_ANALYST_USER": "CITYPULSE_ANALYST_SVC",
        "TENANT_DEFAULT_ROLE": "CITYPULSE_TENANT_DEMO",
        "TENANT_INTERNAL_USERS": "canary,chenziliang1",
    },
    env=env,
)
AgentRuntimeStack(app, "CityPulseAgentRuntime", secrets=secrets, mcp=mcp, env=env)
# Who is mailed when an alarm trips, or "off". From the environment and not
# written here: the repository is public. Unset fails the synth.
ObservabilityStack(
    app,
    "CityPulseObservability",
    alarm_email=os.environ.get("ALARM_EMAIL", "").strip(),
    env=env,
)
GithubDeployStack(
    app,
    "CityPulseGithubDeploy",
    subject_prefix="repo:chenziliang1@229510087/311-analytics-agent@1412563101",
    env=env,
)

cdk.Tags.of(app).add("project", "citypulse-311-lens")
app.synth()
