#!/usr/bin/env bash
# simulate-deploy-role.sh: verification for bootstrap/deploy-role.yaml, modeled on discogs-etl's.
#
# An IAM template has nothing a unit test can check against AWS before it is deployed, so this is its test. Run it
# after every `cloudformation deploy` of the catalog-explorer-deploy stack, after any edit to the policy, and before
# the first CI deploy. It is read-only (iam:SimulatePrincipalPolicy) and needs admin credentials.
#
#     ./bootstrap/simulate-deploy-role.sh
#     AWS_PROFILE_NAME=other ACCOUNT_ID=123456789012 ./bootstrap/simulate-deploy-role.sh
#
# Exit status is 0 only if every expectation holds.
#
# Every action is simulated against an explicit resource ARN: with none, the simulator evaluates `*`, which matches
# no resource-scoped statement and reads as a broken role. Two actions are implicitDeny even with the right
# resource, because the simulator only knows they act on `stack`; they are listed below as expected artifacts so
# nobody "fixes" the policy by widening it. Their only real proof is a successful `sam deploy`.

set -uo pipefail

PROFILE="${AWS_PROFILE_NAME:-wxyc-api}"
ACCOUNT="${ACCOUNT_ID:-203767826763}"
REGION="${AWS_REGION:-us-east-1}"
ROLE_ARN="arn:aws:iam::${ACCOUNT}:role/wxyc-catalog-explorer-deploy"
STACK="arn:aws:cloudformation:${REGION}:${ACCOUNT}:stack/catalog-explorer/1111-2222"
APIGW="arn:aws:apigateway:${REGION}:"
EXEC_ROLE="arn:aws:iam::${ACCOUNT}:role/catalog-explorer-CatalogExplorerFunctionRole-ABC123"

failures=0

decide() { # decide <action> <resource-arn>
    aws iam simulate-principal-policy --profile "$PROFILE" \
        --policy-source-arn "$ROLE_ARN" \
        --action-names "$1" --resource-arns "$2" \
        --query 'EvaluationResults[0].EvalDecision' --output text 2>/dev/null
}

check() { # check <expected> <action> <resource-arn>
    local got
    got="$(decide "$2" "$3")"
    if [ "$got" = "$1" ]; then
        printf '  ok       %-36s %s\n' "$2" "$got"
    else
        printf '  FAIL     %-36s got %s, want %s\n      %s\n' "$2" "${got:-<no answer>}" "$1" "$3" >&2
        failures=$((failures + 1))
    fi
}

echo "Simulating $ROLE_ARN"
echo
echo "Deploy actions (expect allowed):"
check allowed cloudformation:CreateChangeSet "$STACK"
check allowed cloudformation:DescribeStacks "$STACK"
check allowed cloudformation:ExecuteChangeSet "$STACK"
check allowed s3:PutObject \
    "arn:aws:s3:::aws-sam-cli-managed-default-samclisourcebucket-v0kc5deo10yi/catalog-explorer/artifact.zip"
check allowed lambda:CreateFunction "arn:aws:lambda:${REGION}:${ACCOUNT}:function:catalog-explorer"
check allowed lambda:PutFunctionConcurrency "arn:aws:lambda:${REGION}:${ACCOUNT}:function:catalog-explorer"
check allowed lambda:AddPermission "arn:aws:lambda:${REGION}:${ACCOUNT}:function:catalog-explorer"
check allowed apigateway:POST "${APIGW}:/apis"
check allowed apigateway:PATCH "${APIGW}:/apis/abc123"
check allowed apigateway:POST "${APIGW}:/apis/abc123/routes"
check allowed apigateway:POST "${APIGW}:/tags/arn%3Aaws%3Aapigateway%3Aus-east-1%3A%3A%2Fapis%2Fabc123"
check allowed apigateway:POST "${APIGW}:/domainnames/catalog.wxyc.org/apimappings"
check allowed apigateway:DELETE "${APIGW}:/domainnames/catalog.wxyc.org/apimappings/m1"
check allowed apigateway:GET "${APIGW}:/domainnames/catalog.wxyc.org"
check allowed sns:CreateTopic "arn:aws:sns:${REGION}:${ACCOUNT}:catalog-explorer-alerts"
check allowed sns:Subscribe "arn:aws:sns:${REGION}:${ACCOUNT}:catalog-explorer-alerts"
check allowed sns:GetSubscriptionAttributes \
    "arn:aws:sns:${REGION}:${ACCOUNT}:catalog-explorer-alerts:0b1c2d3e-0000-0000-0000-000000000000"
check allowed cloudwatch:PutMetricAlarm "arn:aws:cloudwatch:${REGION}:${ACCOUNT}:alarm:catalog-explorer-errors"
check allowed logs:CreateLogGroup "arn:aws:logs:${REGION}:${ACCOUNT}:log-group:/aws/lambda/catalog-explorer:*"
check allowed logs:ListTagsForResource "arn:aws:logs:${REGION}:${ACCOUNT}:log-group:/aws/lambda/catalog-explorer"
check allowed iam:CreateRole "$EXEC_ROLE"
check allowed iam:PassRole "$EXEC_ROLE"
check allowed iam:AttachRolePolicy "$EXEC_ROLE"

echo
echo "Negative controls (expect implicitDeny; a pass here is a real finding):"
# The role must not be able to edit itself.
check implicitDeny iam:PutRolePolicy "$ROLE_ARN"
check implicitDeny iam:AttachRolePolicy "$ROLE_ARN"
check implicitDeny iam:UpdateAssumeRolePolicy "$ROLE_ARN"
check implicitDeny iam:UpdateAssumeRolePolicy "$EXEC_ROLE"
# Nor anyone else's stack, role, function or domain, nor this bootstrap stack.
check implicitDeny cloudformation:DeleteStack \
    "arn:aws:cloudformation:${REGION}:${ACCOUNT}:stack/catalog-explorer-deploy/1111-2222"
check implicitDeny cloudformation:DeleteStack "arn:aws:cloudformation:${REGION}:${ACCOUNT}:stack/wxyc-canary/1111-2222"
check implicitDeny iam:CreateRole "arn:aws:iam::${ACCOUNT}:role/catalog-explorer-SomethingElse"
check implicitDeny iam:PutRolePolicy "arn:aws:iam::${ACCOUNT}:role/wxyc-canary-deploy"
check implicitDeny lambda:UpdateFunctionCode "arn:aws:lambda:${REGION}:${ACCOUNT}:function:wxyc-canary"
check implicitDeny apigateway:DELETE "${APIGW}:/domainnames/catalog.wxyc.org"
check implicitDeny apigateway:POST "${APIGW}:/domainnames/api.wxyc.org/apimappings"
check implicitDeny acm:DeleteCertificate "arn:aws:acm:${REGION}:${ACCOUNT}:certificate/00000000-0000-0000-0000-000000000000"

echo
echo "Expected simulator artifacts (NOT policy gaps; see the header):"
check implicitDeny cloudformation:ExecuteChangeSet \
    "arn:aws:cloudformation:${REGION}:${ACCOUNT}:changeSet/samcli-deploy1/1111-2222"
check implicitDeny cloudformation:CreateChangeSet \
    "arn:aws:cloudformation:${REGION}:aws:transform/Serverless-2016-10-31"

echo
if [ "$failures" -eq 0 ]; then
    echo "All expectations held."
else
    echo "${failures} expectation(s) did not hold." >&2
fi
exit "$((failures > 0))"
