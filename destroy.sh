#!/usr/bin/env bash
# Delete the root stack; CloudFormation removes the nested stacks with it.
# Expect this to take a while: Lambda releases its VPC network interfaces slowly
# (often 20+ minutes) before the subnets and security groups can be deleted.
# The artifact bucket is kept (empty and remove it manually if you want).
set -euo pipefail

ENV="${1:-dev}"

aws cloudformation delete-stack --stack-name "multilambda-${ENV}"
aws cloudformation wait stack-delete-complete --stack-name "multilambda-${ENV}"
