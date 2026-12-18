# AWS test deployment (ap-southeast-2, Environment=testing, planned for about 2 weeks)

Stack: 1 Fargate task (0.25 vCPU, 1 GB) running the combined app (REST, /mcp, /agent, UI) on port 8080; RDS PostgreSQL 16
(db.t4g.micro, single-AZ, 20 GB gp3, private subnets, not public); one Secrets Manager secret `meetops/app`
(NVIDIA key, DB and role passwords; encrypted at rest by AWS KMS); CloudWatch log group `/ecs/meetops` (14 days).
Tags: Project=meetops, Environment=testing, ManagedBy=AWS-MCP.

Access: the app security group only allows port 8080 from the owner's IP addresses. No load balancer and no NAT Gateway, to keep cost low.
CodeBuild had a 0 concurrent-build quota on this new account, so no custom image was built: the task runs the public
`python:3.12-slim` image and installs the app from a private S3 zip at start (`deploy/aws-start.sh`). ECR repo `meetops` is empty.
Demo users are seeded (SEED_DEMO=true); the IP allow-list is what protects them.

Stop (keeps data): `aws ecs update-service --cluster meetops --service meetops --desired-count 0` and `aws rds stop-db-instance --db-instance-identifier meetops-db` (RDS restarts itself after 7 days).
Delete everything: see the list in the final report of this deployment (service, cluster, RDS without final snapshot, subnet group, secret, log group, ECR repo, S3 bucket, IAM roles, VPC resources).
