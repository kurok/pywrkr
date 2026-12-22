# pywrkr single-region Terraform

Terraform for a distributed pywrkr load test on AWS ECS Fargate in one region. The full guide,
including IAM permissions, all variables and the Jenkins pipeline, is in
[../README.md](../README.md).

## Modules

| Module | Purpose |
|---|---|
| `network` | VPC, public and private subnets, optional NAT gateway |
| `iam` | ECS task execution and task roles |
| `ecr` | Container registry for your own images |
| `ecs-cluster` | ECS cluster |
| `ecs-service-pywrkr` | Worker secret, Cloud Map, security groups, master and worker services |
| `cloudwatch` | Master and worker log groups |

## Prerequisites

- Terraform 1.6 or later (AWS provider `~> 5.0`)
- AWS credentials
- An S3 bucket and a DynamoDB lock table for the state

## Quick start

```bash
cp terraform.tfvars.example terraform.tfvars
# Edit terraform.tfvars: set target_url.

terraform init \
  -backend-config="bucket=my-terraform-state" \
  -backend-config="key=pywrkr/manual/terraform.tfstate" \
  -backend-config="region=us-east-1" \
  -backend-config="dynamodb_table=terraform-locks" \
  -backend-config="encrypt=true"
terraform plan
terraform apply
```

The test starts as soon as the tasks run, and repeats until you scale the services to 0 or run
`terraform destroy`.

## Common variables

| Variable | Description | Default |
|---|---|---|
| `target_url` | URL to load test | `https://example.com` |
| `worker_count` | Number of worker tasks | `3` |
| `connections` | Connections per worker | `100` |
| `users` | Virtual users per worker (0 = connection mode) | `0` |
| `rate` | Total requests per second (0 = unlimited) | `0` |
| `test_duration` | Seconds | `300` |
| `deny_private_targets` | Refuse non-public target addresses | `true` |
| `enable_nat_gateway` | Use private subnets and one NAT gateway (about $32 per month) | `false` |

[terraform.tfvars.example](terraform.tfvars.example) shows the other settings. The complete list is
in [../README.md](../README.md#variables).

## State

The S3 backend in `versions.tf` is deliberately empty. Supply the settings with `-backend-config`,
as above. Use a different `key` from the one the Jenkins pipeline uses
(`pywrkr/terraform.tfstate`).
