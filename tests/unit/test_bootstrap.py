"""The bootstrap stack's deploy role: trusted only from main, and unable to widen its own permissions."""

from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any

import pytest
from cfn_yaml import load_template

TEMPLATE = load_template(Path(__file__).parents[2] / "bootstrap" / "deploy-role.yaml")
RESOURCES: dict[str, Any] = TEMPLATE["Resources"]
ROLE = RESOURCES["DeployRole"]["Properties"]
STATEMENTS: list[dict[str, Any]] = [s for p in ROLE["Policies"] for s in p["PolicyDocument"]["Statement"]]
UNSCOPABLE_READS = {"cloudformation:ListStacks", "cloudformation:ValidateTemplate"}
"""Actions IAM cannot scope to a resource, so they are granted on ``*``; nothing else may be."""
ACCOUNT = "203767826763"
SUBSTITUTIONS = {
    "AWS::AccountId": ACCOUNT,
    "AWS::Region": "us-east-1",
    **{name: str(p["Default"]) for name, p in TEMPLATE["Parameters"].items()},
}


def as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else [value]


def resolve(arn: Any) -> str:
    """Render a ``!Sub`` ARN or a parameter ``!Ref`` for this account and region, so it can be matched like IAM."""
    if isinstance(arn, dict) and "!Ref" in arn:
        return SUBSTITUTIONS[arn["!Ref"]]
    text = arn["!Sub"] if isinstance(arn, dict) else arn
    for name, value in SUBSTITUTIONS.items():
        text = text.replace("${" + name + "}", value)
    return str(text)


def test_no_oidc_provider_is_declared() -> None:
    # The account's one GitHub OIDC provider lives in the wxyc-canary-deploy stack (WXYC/wxyc-canary#132).
    assert not [r for r in RESOURCES.values() if r["Type"] == "AWS::IAM::OIDCProvider"]


def test_trust_is_pinned_to_main_of_this_repo() -> None:
    (statement,) = ROLE["AssumeRolePolicyDocument"]["Statement"]
    assert statement["Action"] == "sts:AssumeRoleWithWebIdentity"
    assert set(statement["Condition"]) == {"StringEquals"}  # never StringLike
    condition = statement["Condition"]["StringEquals"]
    assert condition["token.actions.githubusercontent.com:aud"] == "sts.amazonaws.com"
    assert resolve(condition["token.actions.githubusercontent.com:sub"]) == (
        "repo:WXYC/catalog-explorer:ref:refs/heads/main"
    )


def test_the_role_is_named_outside_the_prefix_it_manages() -> None:
    assert ROLE["RoleName"] == "wxyc-catalog-explorer-deploy"


def scoped(statements: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [s for s in statements if s["Resource"] != "*"]


def test_only_unscopable_reads_are_granted_on_everything() -> None:
    wildcard = [s for s in STATEMENTS if s["Resource"] == "*"]
    assert {a for s in wildcard for a in as_list(s["Action"])} == UNSCOPABLE_READS


def test_no_grant_reaches_the_deploy_role_itself() -> None:
    own_arn = f"arn:aws:iam::{ACCOUNT}:role/{ROLE['RoleName']}"
    for statement in scoped(STATEMENTS):
        for resource in as_list(statement["Resource"]):
            assert not fnmatchcase(own_arn, resolve(resource)), statement["Sid"]


def test_iam_grants_are_an_explicit_list_without_trust_edits() -> None:
    iam = [s for s in STATEMENTS if any(str(a).startswith("iam:") for a in as_list(s["Action"]))]
    actions = {a for s in iam for a in as_list(s["Action"])}
    assert not [a for a in actions if "*" in a]
    assert "iam:UpdateAssumeRolePolicy" not in actions
    assert {resolve(r) for s in iam for r in as_list(s["Resource"])} == {
        f"arn:aws:iam::{ACCOUNT}:role/catalog-explorer-CatalogExplorerFunctionRole-*"
    }


@pytest.mark.parametrize(
    "resource",
    [
        f"arn:aws:iam::{ACCOUNT}:role/wxyc-canary-deploy",
        f"arn:aws:iam::{ACCOUNT}:role/discogs-etl-deploy",
        f"arn:aws:lambda:us-east-1:{ACCOUNT}:function:wxyc-canary",
        f"arn:aws:cloudformation:us-east-1:{ACCOUNT}:stack/catalog-explorer-deploy/1111",
        "arn:aws:apigateway:us-east-1::/domainnames/api.wxyc.org/apimappings",
    ],
    ids=["canary-role", "discogs-role", "canary-function", "bootstrap-stack", "other-domain"],
)
def test_other_stacks_resources_are_out_of_reach(resource: str) -> None:
    for statement in scoped(STATEMENTS):
        for pattern in as_list(statement["Resource"]):
            assert not fnmatchcase(resource, resolve(pattern)), statement["Sid"]


def test_certificate_and_domain_belong_to_the_bootstrap_stack() -> None:
    (cert,) = [r for r in RESOURCES.values() if r["Type"] == "AWS::CertificateManager::Certificate"]
    assert resolve(cert["Properties"]["DomainName"]) == "catalog.wxyc.org"
    assert cert["Properties"]["ValidationMethod"] == "DNS"
    (domain,) = [r for r in RESOURCES.values() if r["Type"] == "AWS::ApiGatewayV2::DomainName"]
    assert resolve(domain["Properties"]["DomainName"]) == "catalog.wxyc.org"
    (config,) = domain["Properties"]["DomainNameConfigurations"]
    assert config["EndpointType"] == "REGIONAL"
    assert config["SecurityPolicy"] == "TLS_1_2"
