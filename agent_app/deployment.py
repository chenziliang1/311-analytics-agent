# -*- coding: utf-8 -*-

"""
What ``infra/app.py`` deploys the tools runtime with, read without CDK.

The names of the warehouse users the deployed agent logs in as are written
once, in ``infra/app.py``. Their keys are pushed from a laptop
(``agent-app push-secrets``), whose own settings may name other users. This
is how the push, and the tests, read what the deployment says.
"""

import ast
from pathlib import Path

from .paths import path_enum


def deployed_scope(path: Path | None = None) -> tuple[str, dict[str, str]] | None:
    """
    ``tenant_scope`` and ``scope_settings`` as ``infra/app.py`` hands them to
    the tools runtime's stack: literals there, so they are read, not run.

    None where there is no ``infra/app.py`` to read (the package installed
    without its repository).
    """
    path = path or path_enum.dir_project_root / "infra" / "app.py"
    if not path.exists():
        return None
    [call] = [
        node for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "McpRuntimeStack"
    ]
    said = {keyword.arg: keyword.value for keyword in call.keywords}
    settings = ast.literal_eval(said["scope_settings"]) if "scope_settings" in said else {}
    return ast.literal_eval(said["tenant_scope"]), dict(settings)


#: The settings that name a warehouse user whose key the push carries.
KEYED_USERS = {
    "SNOWFLAKE_USER": "snowflake_user",
    "SNOWFLAKE_ANALYST_USER": "snowflake_analyst_user",
}


def not_the_deployments_users(config, deployed: tuple[str, dict[str, str]] | None) -> str | None:
    """
    Why this machine's keys are not the ones the deployment logs in with, or
    None. A key is pushed under a fixed name and the runtime uses it as the
    user ``infra/app.py`` names: another user's key there is a deployment
    that cannot log in.
    """
    if deployed is None:
        return None
    _, settings = deployed
    for name, attribute in KEYED_USERS.items():
        theirs, mine = settings.get(name), getattr(config, attribute, None)
        if theirs and (mine or "").upper() != theirs.upper():
            return (
                f"the deployment logs in with {name}={theirs} (infra/app.py) and this machine has "
                f"{name}={mine or 'nothing'}: the key pushed would be another user's. Run it with the "
                f"deployment's settings in front ({', '.join(f'{k}={v}' for k, v in settings.items() if k in KEYED_USERS)}, "
                "and the *_PRIVATE_KEY_PATH of each)"
            )
    return None
