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
BUCKET="arn:aws:s3:::aws-sam-cli-managed-default-samclisourcebucket-v0kc5deo10yi"
FUNCTION="arn:aws:lambda:${REGION}:${ACCOUNT}:function:catalog-explorer"
APIGW="arn:aws:apigateway:${REGION}:"
DOMAIN="${APIGW}:/domainnames/catalog.wxyc.org"
TOPIC="arn:aws:sns:${REGION}:${ACCOUNT}:catalog-explorer-alerts"
LOG_GROUP="arn:aws:logs:${REGION}:${ACCOUNT}:log-group:/aws/lambda/catalog-explorer"
EXEC_ROLE="arn:aws:iam::${ACCOUNT}:role/catalog-explorer-CatalogExplorerFunctionRole-ABC123"
BASIC_EXECUTION="arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
ADMIN="arn:aws:iam::aws:policy/AdministratorAccess"

policy_arn() { printf 'ContextKeyName=iam:PolicyARN,ContextKeyType=string,ContextKeyValues=%s' "$1"; }
passed_to() { printf 'ContextKeyName=iam:PassedToService,ContextKeyType=string,ContextKeyValues=%s' "$1"; }

failures=0

# Fail fast on credentials, so an expired SSO session is not reported as a broken role.
if ! caller="$(aws sts get-caller-identity --profile "$PROFILE" --query Arn --output text 2>&1)"; then
    echo "Cannot call AWS with profile $PROFILE: $caller" >&2
    echo "Run: aws sso login --profile $PROFILE" >&2
    exit 2
fi

decide() { # decide <action> <resource-arn> [extra simulate args...]
    aws iam simulate-principal-policy --profile "$PROFILE" \
        --policy-source-arn "$ROLE_ARN" \
        --action-names "$1" --resource-arns "$2" "${@:3}" \
        --query 'EvaluationResults[0].EvalDecision' --output text
}

check() { # check <expected> <action> <resource-arn> [extra simulate args...]
    local got
    got="$(decide "$2" "$3" "${@:4}")"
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
check allowed s3:PutObject "${BUCKET}/catalog-explorer/artifact.zip"
check allowed lambda:CreateFunction "$FUNCTION"
check allowed lambda:PutFunctionConcurrency "$FUNCTION"
check allowed lambda:AddPermission "$FUNCTION"
check allowed apigateway:POST "${APIGW}:/apis"
check allowed apigateway:PATCH "${APIGW}:/apis/abc123"
check allowed apigateway:POST "${APIGW}:/apis/abc123/routes"
check allowed apigateway:TagResource "${APIGW}:/apis/abc123/stages"
check allowed apigateway:POST "${APIGW}:/tags/arn%3Aaws%3Aapigateway%3Aus-east-1%3A%3A%2Fapis%2Fabc123"
check allowed apigateway:POST "${DOMAIN}/apimappings"
check allowed apigateway:DELETE "${DOMAIN}/apimappings/m1"
check allowed apigateway:GET "$DOMAIN"
check allowed sns:CreateTopic "$TOPIC"
check allowed sns:Subscribe "$TOPIC"
check allowed cloudwatch:PutMetricAlarm "arn:aws:cloudwatch:${REGION}:${ACCOUNT}:alarm:catalog-explorer-errors"
check allowed logs:CreateLogGroup "${LOG_GROUP}:*"
check allowed logs:ListTagsForResource "$LOG_GROUP"
check allowed logs:DescribeLogGroups "*"
check allowed ecr:GetAuthorizationToken "*"
check allowed ecr:PutImage "arn:aws:ecr:${REGION}:${ACCOUNT}:repository/catalog-explorer"
check allowed iam:CreateRole "$EXEC_ROLE"
check allowed iam:PassRole "$EXEC_ROLE" --context-entries "$(passed_to lambda.amazonaws.com)"
check allowed iam:AttachRolePolicy "$EXEC_ROLE" --context-entries "$(policy_arn "$BASIC_EXECUTION")"

echo
echo "Negative controls (expect implicitDeny; a pass here is a real finding):"
# The role must not be able to edit itself.
check implicitDeny iam:PutRolePolicy "$ROLE_ARN"
check implicitDeny iam:AttachRolePolicy "$ROLE_ARN"
check implicitDeny iam:UpdateAssumeRolePolicy "$ROLE_ARN"
check implicitDeny iam:UpdateAssumeRolePolicy "$EXEC_ROLE"
# Nor escalate through the execution role: no other managed policy, no inline policy, no other service.
check implicitDeny iam:AttachRolePolicy "$EXEC_ROLE" --context-entries "$(policy_arn "$ADMIN")"
check implicitDeny iam:PutRolePolicy "$EXEC_ROLE"
check implicitDeny iam:PassRole "$EXEC_ROLE" --context-entries "$(passed_to ec2.amazonaws.com)"
check implicitDeny s3:PutObject "${BUCKET}/wxyc-canary/0123abcd"
# Nor anyone else's stack, role, function or domain, nor this bootstrap stack.
check implicitDeny cloudformation:DeleteStack \
    "arn:aws:cloudformation:${REGION}:${ACCOUNT}:stack/catalog-explorer-deploy/1111-2222"
check implicitDeny cloudformation:DeleteStack "arn:aws:cloudformation:${REGION}:${ACCOUNT}:stack/wxyc-canary/1111-2222"
check implicitDeny iam:CreateRole "arn:aws:iam::${ACCOUNT}:role/catalog-explorer-SomethingElse"
check implicitDeny iam:PutRolePolicy "arn:aws:iam::${ACCOUNT}:role/wxyc-canary-deploy"
check implicitDeny lambda:UpdateFunctionCode "arn:aws:lambda:${REGION}:${ACCOUNT}:function:wxyc-canary"
check implicitDeny apigateway:DELETE "$DOMAIN"
check implicitDeny apigateway:POST "${APIGW}:/domainnames/api.wxyc.org/apimappings"
check implicitDeny acm:DeleteCertificate "arn:aws:acm:${REGION}:${ACCOUNT}:certificate/00000000-0000-0000-0000-000000000000"
check implicitDeny ecr:PutImage "arn:aws:ecr:${REGION}:${ACCOUNT}:repository/wxyc-canary"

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
