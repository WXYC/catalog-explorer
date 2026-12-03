# Bootstrap stack: `catalog-explorer-deploy`

`deploy-role.yaml` holds what CI must never create or change: the ACM certificate for `catalog.wxyc.org`, the API Gateway custom domain that uses it, and `wxyc-catalog-explorer-deploy`, the least-privilege role GitHub Actions assumes over OIDC to deploy the `catalog-explorer` SAM stack. An admin deploys it once by hand, and again only when the role's permissions change.

## What the role can and cannot do

- **Trust:** only `repo:WXYC@10575349/catalog-explorer@1479777023:ref:refs/heads/main`, by exact match (`StringEquals`), matching GitHub's immutable OIDC subject claim on this repository. No other branch, tag, fork PR, or renamed repo can assume it.
- **Grants:** CloudFormation on `stack/catalog-explorer/*` plus change sets and the SAM transform; the SAM managed bucket; `lambda:*`, alarms, logs and SNS on `catalog-explorer*` names; HTTP APIs; and the API mappings of `catalog.wxyc.org`.
  - The HTTP API grant (`/apis/*`) is **account-wide over HTTP APIs**. An API's id is generated at creation, so there is no tighter ARN. Tag conditions (`aws:ResourceTag`) could narrow it, but whether every call SAM makes carries the tag is unverified, so that is left until a working deploy can prove it.
- **Certificate and domain** are retained if the stack is deleted or a change would replace them, because a new domain breaks the Cloudflare CNAME.
- **IAM:** an explicit action list, on SAM's generated execution role only (`catalog-explorer-CatalogExplorerFunctionRole-*`). The only policy it may attach there is `AWSLambdaBasicExecutionRole`, it may write no inline policy, and it may pass the role only to Lambda. Without those limits it could attach `AdministratorAccess` to the execution role and run its own code as the function.
- **SAM bucket:** objects only under `catalog-explorer/`, never other stacks' artifacts.
  - The role itself is named outside that pattern, so it **cannot edit its own policy or trust**. wxyc-canary's role can (WXYC/wxyc-canary#133).
  - `tests/unit/test_bootstrap.py` and `simulate-deploy-role.sh` both check this.
- **No OIDC provider:** the template declares none. The account's single provider belongs to the `wxyc-canary-deploy` stack, and this template references it by its derived ARN, as discogs-etl does. Extracting it into a shared stack is WXYC/wxyc-canary#132.

## Deploy (admin, once)

```sh
aws sso login --profile wxyc-api    # opens a browser

# 1. Create the stack. It waits on certificate validation, so leave it running.
aws cloudformation deploy --profile wxyc-api --region us-east-1 \
  --stack-name catalog-explorer-deploy \
  --template-file bootstrap/deploy-role.yaml \
  --capabilities CAPABILITY_NAMED_IAM

# 2. In another shell, once the stack's events show the Certificate as CREATE_IN_PROGRESS, read its validation
#    record and add it in Cloudflare as a CNAME, DNS only (grey cloud). The ARN comes from this stack, so an older
#    catalog.wxyc.org certificate in the account cannot be picked by mistake.
cert_arn=$(aws cloudformation describe-stack-resource --profile wxyc-api --region us-east-1 \
  --stack-name catalog-explorer-deploy --logical-resource-id Certificate \
  --query StackResourceDetail.PhysicalResourceId --output text)
aws acm describe-certificate --profile wxyc-api --region us-east-1 --certificate-arn "$cert_arn" \
  --query 'Certificate.DomainValidationOptions[0].ResourceRecord'

# 3. Once step 1 finishes, read the outputs.
aws cloudformation describe-stacks --profile wxyc-api --region us-east-1 \
  --stack-name catalog-explorer-deploy --query 'Stacks[0].Outputs'

# 4. Check the role's permissions, including that it cannot edit itself.
./bootstrap/simulate-deploy-role.sh
```

Then:
- Set `DeployRoleArn` as the `AWS_DEPLOY_ROLE_ARN` GitHub variable.
- Point the Cloudflare record `catalog` at `RegionalDomainName`: a **proxied** CNAME, with SSL/TLS **Full (strict)** for the host. API Gateway serves the ACM certificate.

Keep the validation CNAME in place: ACM uses it to renew the certificate.
