#!/bin/sh
# One-shot AWS redeploy (backend on ECS Fargate behind API Gateway + front end on Amplify), region ap-southeast-2.
# Run from the repo root in a shell where the AWS CLI is signed in to the MeetOps account (AWS CloudShell works):
#     sh deploy/redeploy.sh
# Needs: aws cli v2, git, zip/tar. Safe to re-run. Migrations (incl. 007_gcal_events.sql) run when the new task starts.
set -eu
REGION=${AWS_REGION:-ap-southeast-2}; export AWS_DEFAULT_REGION=$REGION
CLUSTER=${CLUSTER:-meetops}; SERVICE=${SERVICE:-meetops}
API_ID=${API_ID:-j1dois3q5m}; INTEGRATION_ID=${INTEGRATION_ID:-th88mgs}
BUCKET=${BUCKET:-$(aws s3 ls | awk '{print $3}' | grep '^meetops-build' | head -1)}
[ -n "$BUCKET" ] || { echo "build bucket not found: set BUCKET=..."; exit 1; }

echo "1/5 package the current commit -> s3://$BUCKET/src.zip"
git archive -o /tmp/src.zip HEAD
aws s3 cp /tmp/src.zip "s3://$BUCKET/src.zip"

echo "2/5 roll the ECS service"
aws ecs update-service --cluster "$CLUSTER" --service "$SERVICE" --force-new-deployment >/dev/null
aws ecs wait services-stable --cluster "$CLUSTER" --services "$SERVICE"

echo "3/5 repoint API Gateway at the new task"
TASK=$(aws ecs list-tasks --cluster "$CLUSTER" --service-name "$SERVICE" --desired-status RUNNING --query 'taskArns[0]' --output text)
ENI=$(aws ecs describe-tasks --cluster "$CLUSTER" --tasks "$TASK" --query "tasks[0].attachments[0].details[?name=='networkInterfaceId'].value" --output text)
DNS=$(aws ec2 describe-network-interfaces --network-interface-ids "$ENI" --query 'NetworkInterfaces[0].Association.PublicDnsName' --output text)
echo "   task DNS: $DNS"
aws apigatewayv2 update-integration --api-id "$API_ID" --integration-id "$INTEGRATION_ID" \
  --integration-uri "http://$DNS:8080/{proxy}" >/dev/null

echo "4/5 check the API"
API="https://$API_ID.execute-api.$REGION.amazonaws.com"
for i in 1 2 3 4 5 6; do curl -fsS "$API/ready" && break || sleep 10; done; echo
curl -fsS "$API/auth/config"; echo

echo "5/5 publish the front end to Amplify"
( cd deploy/amplify-site && aws amplifygen3 deploy -e production --prebuilt public )
echo "done: https://meetops-console.amplify.app"
