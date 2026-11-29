#!/usr/bin/env bash
# Build the deps layer, package layers, function code (including the web app) and nested
# templates to S3, then deploy the root stack.
set -euo pipefail

ENV="${1:-dev}"
DIR="$(cd "$(dirname "$0")" && pwd)"
STACK="multilambda-${ENV}"

ACCOUNT="$(aws sts get-caller-identity --query Account --output text)"
REGION="$(aws configure get region || echo "${AWS_REGION:?set AWS_REGION}")"
BUCKET="${ARTIFACT_BUCKET:-multilambda-artifacts-${ACCOUNT}-${REGION}}"

if ! aws s3api head-bucket --bucket "${BUCKET}" 2>/dev/null; then
  echo "Creating artifact bucket ${BUCKET}"
  aws s3 mb "s3://${BUCKET}" --region "${REGION}"
fi

# Artifact bucket (holds code and templates, so harden it; idempotent on every run):
# private, encrypted at rest with KMS, reachable over TLS only
aws s3api put-public-access-block --bucket "${BUCKET}" --public-access-block-configuration \
  BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true
aws s3api put-bucket-encryption --bucket "${BUCKET}" --server-side-encryption-configuration \
  '{"Rules":[{"ApplyServerSideEncryptionByDefault":{"SSEAlgorithm":"aws:kms"},"BucketKeyEnabled":true}]}'
aws s3api put-bucket-policy --bucket "${BUCKET}" --policy "{
  \"Version\": \"2012-10-17\",
  \"Statement\": [{
    \"Sid\": \"DenyInsecureTransport\",
    \"Effect\": \"Deny\",
    \"Principal\": \"*\",
    \"Action\": \"s3:*\",
    \"Resource\": [\"arn:aws:s3:::${BUCKET}\", \"arn:aws:s3:::${BUCKET}/*\"],
    \"Condition\": {\"Bool\": {\"aws:SecureTransport\": \"false\"}}
  }]
}"

# Third-party packages, installed for the Lambda platform (Linux arm64, Python 3.13)
rm -rf "${DIR}/.build/layers/deps"
python3 -m pip install -q \
  -r "${DIR}/layers/deps/requirements.txt" \
  -t "${DIR}/.build/layers/deps/python" \
  --platform manylinux2014_aarch64 --implementation cp --python-version 3.13 --only-binary=:all:

aws cloudformation package \
  --template-file "${DIR}/root.yaml" \
  --s3-bucket "${BUCKET}" \
  --s3-prefix "${STACK}" \
  --output-template-file "${DIR}/.build/packaged.yaml"

PARAMS=(Env="${ENV}")
# ALARM_EMAIL=you@example.com ./deploy.sh dev  -> subscribes that address to alerts
if [[ -n "${ALARM_EMAIL:-}" ]]; then
  PARAMS+=(AlarmEmail="${ALARM_EMAIL}")
fi

aws cloudformation deploy \
  --stack-name "${STACK}" \
  --template-file "${DIR}/.build/packaged.yaml" \
  --parameter-overrides "${PARAMS[@]}" \
  --capabilities CAPABILITY_IAM

echo
echo "App: $(aws cloudformation describe-stacks --stack-name "${STACK}" \
  --query "Stacks[0].Outputs[?OutputKey=='AppUrl'].OutputValue" --output text)"
