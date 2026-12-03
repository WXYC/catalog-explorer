"""The SAM template carries the guarantees the deploy relies on, checked without deploying it."""

from pathlib import Path
from typing import Any

import pytest
from cfn_yaml import load_template, of_type

TEMPLATE = load_template(Path(__file__).parents[2] / "template.yaml")
RESOURCES: dict[str, Any] = TEMPLATE["Resources"]
FUNCTION = RESOURCES["CatalogExplorerFunction"]["Properties"]


def test_function_shape() -> None:
    assert "FunctionName" not in FUNCTION  # generated catalog-explorer-* name allows zero-downtime replacement
    assert FUNCTION["PackageType"] == "Image"
    assert FUNCTION["Architectures"] == ["x86_64"]
    assert FUNCTION["MemorySize"] == 1536
    assert FUNCTION["Timeout"] == 10
    metadata = RESOURCES["CatalogExplorerFunction"]["Metadata"]
    assert metadata == {"Dockerfile": "Dockerfile", "DockerContext": "."}


def test_reserved_concurrency_allows_one_page_of_parallel_asset_fetches() -> None:
    assert FUNCTION["ReservedConcurrentExecutions"] == 20


def test_execution_role_is_the_one_the_deploy_role_may_manage() -> None:
    # The bootstrap grants IAM on role/catalog-explorer-CatalogExplorerFunctionRole-* only: SAM's generated name for
    # this logical id in stack catalog-explorer. An explicit Role or RoleName would fall outside that grant.
    assert "Role" not in FUNCTION
    assert "RoleName" not in FUNCTION


def test_runtime_config_comes_from_parameters_and_secrets_are_noecho() -> None:
    env = FUNCTION["Environment"]["Variables"]
    assert env["CF_ACCESS_TEAM_DOMAIN"] == {"!Ref": "CfAccessTeamDomain"}
    assert env["CF_ACCESS_AUD"] == {"!Ref": "CfAccessAud"}
    assert env["QUERY_LOG_SALT"] == {"!Ref": "QueryLogSalt"}
    assert env["POSTHOG_ERRORS_API_KEY"] == {"!Ref": "PostHogErrorsApiKey"}
    assert env["WXYC_ENVIRONMENT"] == "production"
    assert env["DEPLOYED_COMMIT"] == {"!Ref": "DeployedCommit"}
    params = TEMPLATE["Parameters"]
    assert params["QueryLogSalt"]["NoEcho"] is True
    assert params["PostHogErrorsApiKey"]["NoEcho"] is True


def test_http_api_is_reachable_only_through_the_custom_domain() -> None:
    (api,) = of_type(TEMPLATE, "AWS::Serverless::HttpApi").values()
    assert api["Properties"]["DisableExecuteApiEndpoint"] is True
    assert "StageName" not in api["Properties"]  # SAM's $default stage
    (event,) = FUNCTION["Events"].values()
    assert event["Type"] == "HttpApi"
    assert "Path" not in event["Properties"]  # the catch-all $default route


def test_domain_mapping_has_an_empty_key() -> None:
    (mapping,) = of_type(TEMPLATE, "AWS::ApiGatewayV2::ApiMapping").values()
    props = mapping["Properties"]
    assert props["DomainName"] == "catalog.wxyc.org"
    assert props.get("ApiMappingKey", "") == ""  # Datasette builds absolute links from /


@pytest.mark.parametrize(
    ("logical_id", "name", "metric"),
    [
        ("ThrottlesAlarm", "catalog-explorer-throttles", "Throttles"),
        ("ErrorsAlarm", "catalog-explorer-errors", "Errors"),
    ],
)
def test_alarms_page_on_sustained_trouble_and_stay_quiet_when_idle(logical_id: str, name: str, metric: str) -> None:
    props = RESOURCES[logical_id]["Properties"]
    assert props["AlarmName"] == name
    assert (props["Namespace"], props["MetricName"], props["Statistic"]) == ("AWS/Lambda", metric, "Sum")
    assert props["Dimensions"] == [{"Name": "FunctionName", "Value": {"!Ref": "CatalogExplorerFunction"}}]
    assert (props["Period"], props["EvaluationPeriods"], props["DatapointsToAlarm"]) == (300, 3, 2)
    assert props["Threshold"] == 1
    assert props["ComparisonOperator"] == "GreaterThanOrEqualToThreshold"
    assert props["TreatMissingData"] == "notBreaching"
    assert props["AlarmActions"] == [{"!Ref": "AlertTopic"}]


def test_alerts_go_to_the_alert_email() -> None:
    (sub,) = of_type(TEMPLATE, "AWS::SNS::Subscription").values()
    assert sub["Properties"]["Protocol"] == "email"
    assert sub["Properties"]["Endpoint"] == {"!Ref": "AlertEmail"}


def test_logs_are_kept_two_weeks() -> None:
    (group,) = of_type(TEMPLATE, "AWS::Logs::LogGroup").values()
    assert group["Properties"]["LogGroupName"] == "/aws/lambda/catalog-explorer"
    assert group["Properties"]["RetentionInDays"] == 14


NAME_PROPERTIES = {
    "AWS::Serverless::Function": "FunctionName",
    "AWS::CloudWatch::Alarm": "AlarmName",
    "AWS::SNS::Topic": "TopicName",
    "AWS::Logs::LogGroup": "LogGroupName",
}


def test_every_named_resource_is_inside_the_deploy_roles_prefix() -> None:
    named = {
        logical_id: r["Properties"][NAME_PROPERTIES[r["Type"]]]
        for logical_id, r in RESOURCES.items()
        if r["Type"] in NAME_PROPERTIES and NAME_PROPERTIES[r["Type"]] in r["Properties"]
    }
    assert len(named) == 4
    for logical_id, name in named.items():
        assert name.removeprefix("/aws/lambda/").startswith("catalog-explorer"), logical_id


def test_the_deployed_commit_is_a_full_sha_or_unknown() -> None:
    param = TEMPLATE["Parameters"]["DeployedCommit"]
    assert param["Default"] == "unknown"
    assert param["AllowedPattern"] == "^([0-9a-f]{40}|unknown)$"
