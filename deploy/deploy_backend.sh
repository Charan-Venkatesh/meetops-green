#!/usr/bin/env bash
# Ship the current commit to ECS and repoint API Gateway at the new task. Used by CI; also runnable by hand.
set -euo pipefail
R="${AWS_REGION:-ap-southeast-2}"; BUCKET="${BUILD_BUCKET:-meetops-build-491521241608-apse2}"
API_ID="${API_ID:-j1dois3q5m}"; INTEGRATION_ID="${INTEGRATION_ID:-th88mgs}"
git archive -o /tmp/src.zip HEAD
aws s3 cp /tmp/src.zip "s3://$BUCKET/src.zip" --region "$R" --only-show-errors
aws ecs update-service --cluster meetops --service meetops --force-new-deployment --region "$R" >/dev/null
for _ in $(seq 1 45); do   # wait for the new task to take over
  S=$(aws ecs describe-services --cluster meetops --services meetops --region "$R" --query 'services[0].deployments[?status==`PRIMARY`].rolloutState|[0]' --output text)
  [ "$S" = COMPLETED ] && break; sleep 20
done
[ "$S" = COMPLETED ] || { echo "rollout did not complete ($S)"; exit 1; }
T=$(aws ecs list-tasks --cluster meetops --region "$R" --desired-status RUNNING --query 'taskArns[0]' --output text)
ENI=$(aws ecs describe-tasks --cluster meetops --tasks "$T" --region "$R" --query 'tasks[0].attachments[0].details[?name==`networkInterfaceId`].value|[0]' --output text)
DNS=$(aws ec2 describe-network-interfaces --network-interface-ids "$ENI" --region "$R" --query 'NetworkInterfaces[0].Association.PublicDnsName' --output text)
for _ in $(seq 1 30); do curl -s -m 5 "http://$DNS:8080/ready" | grep -q ready && break; sleep 10; done
aws apigatewayv2 update-integration --api-id "$API_ID" --integration-id "$INTEGRATION_ID" \
  --integration-uri "http://$DNS:8080/{proxy}" --region "$R" >/dev/null
for _ in $(seq 1 24); do     # the gateway takes a little while to pick up the new target
  if curl -sf -m 15 "https://$API_ID.execute-api.$R.amazonaws.com/ready" >/dev/null; then echo "backend live"; exit 0; fi
  sleep 10
done
echo "gateway did not become healthy"; exit 1
