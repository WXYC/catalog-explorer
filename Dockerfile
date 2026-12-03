# Container image for AWS Lambda (PackageType: Image), assembled from build/ produced by scripts/build_bundle.sh.
# Using a container image (10 GB limit vs 250 MB zip limit) lets the full ~2.6M-row flowsheet.db ship alongside
# library.db on the same serverless Lambda + API Gateway + Cloudflare Access stack.
FROM public.ecr.aws/lambda/python:3.12

COPY build/requirements.txt ${LAMBDA_TASK_ROOT}/
RUN pip install --no-cache-dir -r ${LAMBDA_TASK_ROOT}/requirements.txt --target "${LAMBDA_TASK_ROOT}" \
    && rm -f ${LAMBDA_TASK_ROOT}/requirements.txt

COPY build/catalog_explorer ${LAMBDA_TASK_ROOT}/catalog_explorer
COPY build/metadata.yaml ${LAMBDA_TASK_ROOT}/metadata.yaml
COPY build/*.db build/*.version build/inspect-data.json ${LAMBDA_TASK_ROOT}/

CMD ["catalog_explorer.lambda_handler.handler"]
