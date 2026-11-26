#!/usr/bin/env bash
# Manual deploy from CloudShell; see DEPLOYMENT.md. Usage: ./deploy.sh <LabRoleArn> [envName] [bucketName] [alertEmail]
set -euo pipefail
LAB_ROLE_ARN="${1:?Usage: ./deploy.sh <LabRoleArn> [envName] [bucketName] [alertEmail]}"
ENV_NAME="${2:-dev}"
BUCKET_NAME="${3:-noise-exposure-data-cup2}"
ALERT_EMAIL="${4:-}"
REGION="us-east-1"
STACK_NAME="noise-exposure-backend-${ENV_NAME}"
echo "Building..."
if command -v python3.12 >/dev/null; then
  sam build
else
  sam build --use-container   # no local Python 3.12, so build in the SAM container
fi
echo "Deploying stack '${STACK_NAME}' to ${REGION}..."
sam deploy \
  --stack-name "${STACK_NAME}" \
  --region "${REGION}" \
  --resolve-s3 \
  --no-confirm-changeset \
  --no-fail-on-empty-changeset \
  --parameter-overrides "EnvName=${ENV_NAME}" "LabRoleArn=${LAB_ROLE_ARN}" \
    "DataBucketName=${BUCKET_NAME}" "AlertEmail=${ALERT_EMAIL}"
aws cloudformation describe-stacks --stack-name "${STACK_NAME}" --region "${REGION}" \
  --query "Stacks[0].Outputs[?OutputKey=='UserPoolId'||OutputKey=='UserPoolClientId'||OutputKey=='ApiBaseUrl'].[OutputKey,OutputValue]" \
  --output table
echo "Done."