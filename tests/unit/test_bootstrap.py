"""The bootstrap stack's deploy role: trusted only from main, and unable to widen its own permissions."""

import re
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any

import pytest
from cfn_yaml import load_template, of_type

TEMPLATE = load_template(Path(__file__).parents[2] / "bootstrap" / "deploy-role.yaml")
RESOURCES: dict[str, Any] = TEMPLATE["Resources"]
ROLE = RESOURCES["DeployRole"]["Properties"]
STATEMENTS: list[dict[str, Any]] = [s for p in ROLE["Policies"] for s in p["PolicyDocument"]["Statement"]]
UNSCOPABLE_READS = {
    "cloudformation:ListStacks",
    "cloudformation:ValidateTemplate",
    "logs:DescribeLogGroups",
    "ecr:GetAuthorizationToken",
}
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
    assert not of_type(TEMPLATE, "AWS::IAM::OIDCProvider")


def test_trust_is_pinned_to_main_of_this_repo() -> None:
    (statement,) = ROLE["AssumeRolePolicyDocument"]["Statement"]
    assert statement["Action"] == "sts:AssumeRoleWithWebIdentity"
    federated = statement["Principal"]["Federated"]["!If"]
    assert federated[0] == "DeriveOidcProviderArn"
    assert resolve(federated[1]) == f"arn:aws:iam::{ACCOUNT}:oidc-provider/token.actions.githubusercontent.com"
    assert set(statement["Principal"]) == {"Federated"}
    assert set(statement["Condition"]) == {"StringEquals"}  # never StringLike
    condition = statement["Condition"]["StringEquals"]
    assert condition["token.actions.githubusercontent.com:aud"] == "sts.amazonaws.com"
    assert resolve(condition["token.actions.githubusercontent.com:sub"]) == (
        "repo:WXYC@10575349/catalog-explorer@1479777023:ref:refs/heads/main"
    )


def test_the_role_is_named_outside_the_prefix_it_manages() -> None:
    assert ROLE["RoleName"] == "wxyc-catalog-explorer-deploy"


def is_wildcard(resource: Any) -> bool:
    """A resource that matches everything: ``*`` itself, or an ARN whose whole resource part is ``*``."""
    text = resolve(resource)
    return text == "*" or re.fullmatch(r"arn:aws:[^:]+:[^:]*:[^:]*:\*", text) is not None


def has_wildcard_resource(statement: dict[str, Any]) -> bool:
    return any(is_wildcard(r) for r in as_list(statement["Resource"]))


def scoped(statements: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [s for s in statements if not has_wildcard_resource(s)]


def test_only_unscopable_reads_are_granted_on_everything() -> None:
    wildcard = [s for s in STATEMENTS if has_wildcard_resource(s)]
    assert {a for s in wildcard for a in as_list(s["Action"])} == UNSCOPABLE_READS
    for statement in wildcard:
        assert as_list(statement["Resource"]) == ["*"], statement["Sid"]


def test_no_grant_reaches_the_deploy_role_itself() -> None:
    own_arn = f"arn:aws:iam::{ACCOUNT}:role/{ROLE['RoleName']}"
    for statement in scoped(STATEMENTS):
        for resource in as_list(statement["Resource"]):
            assert not fnmatchcase(own_arn, resolve(resource)), statement["Sid"]


IAM_STATEMENTS = [s for s in STATEMENTS if any(str(a).startswith("iam:") for a in as_list(s["Action"]))]
BASIC_EXECUTION = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"


def by_action(action: str) -> list[dict[str, Any]]:
    return [s for s in IAM_STATEMENTS if action in as_list(s["Action"])]


def test_iam_grants_are_an_explicit_list_without_trust_or_inline_policy_edits() -> None:
    actions = {a for s in IAM_STATEMENTS for a in as_list(s["Action"])}
    assert not [a for a in actions if "*" in a]
    assert not actions & {"iam:UpdateAssumeRolePolicy", "iam:PutRolePolicy", "iam:DeleteRolePolicy"}


@pytest.mark.parametrize("action", ["iam:AttachRolePolicy", "iam:DetachRolePolicy"])
def test_only_the_basic_execution_policy_can_be_attached(action: str) -> None:
    # Without this, the role could attach AdministratorAccess to the execution role and run its own code as it.
    (statement,) = by_action(action)
    assert statement["Condition"] == {"ArnEquals": {"iam:PolicyARN": BASIC_EXECUTION}}


def test_the_execution_role_can_be_passed_only_to_lambda() -> None:
    (statement,) = by_action("iam:PassRole")
    assert statement["Condition"] == {"StringEquals": {"iam:PassedToService": "lambda.amazonaws.com"}}


def test_sam_artifacts_are_writable_only_under_this_stacks_prefix() -> None:
    writes = [s for s in STATEMENTS if "s3:PutObject" in as_list(s["Action"])]
    assert [resolve(r) for s in writes for r in as_list(s["Resource"])] == [
        "arn:aws:s3:::aws-sam-cli-managed-default-samclisourcebucket-v0kc5deo10yi/catalog-explorer/*"
    ]


@pytest.mark.parametrize("logical_id", ["Certificate", "CustomDomain", "Repository"])
def test_certificate_and_domain_survive_a_stack_deletion(logical_id: str) -> None:
    assert RESOURCES[logical_id]["DeletionPolicy"] == "Retain"
    assert RESOURCES[logical_id]["UpdateReplacePolicy"] == "Retain"


def test_iam_grants_cover_only_the_execution_role() -> None:
    assert {resolve(r) for s in IAM_STATEMENTS for r in as_list(s["Resource"])} == {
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
        "arn:aws:s3:::aws-sam-cli-managed-default-samclisourcebucket-v0kc5deo10yi/wxyc-canary/0123abcd",
    ],
    ids=["canary-role", "discogs-role", "canary-function", "bootstrap-stack", "other-domain", "canary-artifact"],
)
def test_other_stacks_resources_are_out_of_reach(resource: str) -> None:
    for statement in scoped(STATEMENTS):
        for pattern in as_list(statement["Resource"]):
            assert not fnmatchcase(resource, resolve(pattern)), statement["Sid"]


def test_certificate_and_domain_belong_to_the_bootstrap_stack() -> None:
    (cert,) = of_type(TEMPLATE, "AWS::CertificateManager::Certificate").values()
    assert resolve(cert["Properties"]["DomainName"]) == "catalog.wxyc.org"
    assert cert["Properties"]["ValidationMethod"] == "DNS"
    (domain,) = of_type(TEMPLATE, "AWS::ApiGatewayV2::DomainName").values()
    assert resolve(domain["Properties"]["DomainName"]) == "catalog.wxyc.org"
    (config,) = domain["Properties"]["DomainNameConfigurations"]
    assert config["EndpointType"] == "REGIONAL"
    assert config["SecurityPolicy"] == "TLS_1_2"
