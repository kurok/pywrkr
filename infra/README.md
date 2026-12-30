# pywrkr on AWS ECS Fargate (single region)

This directory runs distributed pywrkr load tests on AWS ECS Fargate, with Terraform and an
optional Jenkins pipeline. This page covers the single-region stack. For tests from several
regions, see [multi-region/README.md](multi-region/README.md).

> **The test repeats until you stop it.** The master and workers are ECS services. When a run
> ends, the containers exit and ECS starts them again, which sends the load again. After
> `terraform apply`, scale the services to 0 or destroy the stack as soon as you have the results.

Load-test only systems that you own or have permission to test.

## Architecture

```
Jenkins or terraform CLI
        |
        v
AWS VPC 10.0.0.0/16 (2 public + 2 private subnets, 2 AZs)
  master (1 Fargate task)  <--- TCP 9000 ---  workers (N Fargate tasks)
  pywrkr-master.pywrkr.local                        |
        |                                           v HTTP / HTTPS
        v                                      target site
  CloudWatch Logs (results between JSON markers)
```

| Component | Purpose |
|---|---|
| VPC, subnets, Internet Gateway, optional NAT gateway | Network |
| ECS cluster with Container Insights | Runs the tasks (launch type `FARGATE`) |
| Master service (1 task) | Coordinates the workers and merges the results |
| Worker service (N tasks) | Sends the load |
| Cloud Map private DNS namespace | Workers find the master by name |
| SSM SecureString | Shared master/worker secret |
| CloudWatch log groups | Master and worker logs |
| ECR repository | For your own images. The default image comes from GHCR |
| IAM roles | Task execution role and task role |

Files:

```
infra/
  jenkins/       Jenkinsfile, validate_target_url.py, generate_report.py
  scenarios/     sample scenario files (see Scenarios)
  terraform/     root module and modules/ (network, iam, ecr, ecs-cluster,
                 ecs-service-pywrkr, cloudwatch)
  multi-region/  the multi-region stack
```

## How a run works

1. The master listens on TCP 9000 and waits for `worker_count` workers.
2. Each worker runs `pywrkr --worker pywrkr-master.pywrkr.local:9000`.
3. The master sends the run configuration to the workers. The workers send load.
4. The master merges the results and writes them to `/tmp/results.json`.
5. A wrapper script prints that file between `---PYWRKR_JSON_START---` and
   `---PYWRKR_JSON_END---`, then `---PYWRKR_RUN_ID=<run_id>---`, and exits with pywrkr's exit
   code. See [exit codes](../docs/cli-reference.md#exit-codes).

Each Jenkins build sets its own `run_id`. The pipeline waits for that id and reads the results and
the exit code only from a log stream that has it, so a master that an earlier build left running
cannot supply them.

Update the master task definitions in both stacks before using the new extractor. It requires
each marker on its own line. Older wrappers printed the end marker on the last line of JSON,
so the extractor cannot read those logs.

The wrapper is a constant `sh -c` script. The pywrkr arguments reach it as positional parameters
(`"$@"`), so the shell never parses a URL, threshold or tag.

The master and every worker receive these environment variables:

- `PYWRKR_WORKER_SECRET`, through the container `secrets`. A master bound to `0.0.0.0` does not
  start without it.
- `PYWRKR_SECRET_VERSION`, so that a new secret rolls the tasks.
- `PYWRKR_DENY_PRIVATE_TARGETS` (see [Safety](#safety)).
- `PYWRKR_ROLE=master|worker`. pywrkr does not read it. The role comes from the container command
  (`--master` / `--worker`). The variable only labels the task for whoever inspects it.

The master also gets `OTEL_EXPORTER_OTLP_ENDPOINT` and `PYWRKR_PROM_ENDPOINT` when you set the
matching variables. pywrkr receives these endpoints as command-line flags.

See [distributed mode](../docs/distributed.md) for the protocol.

## Prerequisites

| Tool | Version | Purpose |
|---|---|---|
| Terraform | 1.6 or later | Provisioning |
| AWS CLI | v2 | Deployments and log retrieval |
| Python | 3 | URL check and HTML report |
| Docker | optional | Only to build your own image |

You also need:

- **AWS credentials** for an identity with the [IAM permissions](#iam-permissions) below.
- **A state backend.** `versions.tf` declares an empty `backend "s3" {}`. Create an S3 bucket
  (enable versioning) and a DynamoDB lock table with a string partition key named `LockID` before
  the first `terraform init`.

## IAM permissions

The identity that runs Terraform and Jenkins needs the permissions below. Terraform creates the
task roles itself.

### Least-privilege policy

Replace `STATE_BUCKET` and `LOCK_TABLE`. If you change `project_name`, change the `pywrkr-*`
patterns too.

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "VPCNetworking",
      "Effect": "Allow",
      "Action": [
        "ec2:CreateVpc", "ec2:DeleteVpc", "ec2:ModifyVpcAttribute", "ec2:DescribeVpcs",
        "ec2:DescribeVpcAttribute", "ec2:CreateSubnet", "ec2:DeleteSubnet",
        "ec2:ModifySubnetAttribute", "ec2:DescribeSubnets", "ec2:CreateInternetGateway",
        "ec2:DeleteInternetGateway", "ec2:AttachInternetGateway", "ec2:DetachInternetGateway",
        "ec2:DescribeInternetGateways", "ec2:CreateRouteTable", "ec2:DeleteRouteTable",
        "ec2:DescribeRouteTables", "ec2:CreateRoute", "ec2:DeleteRoute",
        "ec2:AssociateRouteTable", "ec2:DisassociateRouteTable", "ec2:AllocateAddress",
        "ec2:ReleaseAddress", "ec2:DescribeAddresses", "ec2:CreateNatGateway",
        "ec2:DeleteNatGateway", "ec2:DescribeNatGateways", "ec2:DescribeAvailabilityZones",
        "ec2:DescribeAccountAttributes", "ec2:DescribeNetworkInterfaces",
        "ec2:CreateSecurityGroup", "ec2:DeleteSecurityGroup", "ec2:DescribeSecurityGroups",
        "ec2:DescribeSecurityGroupRules", "ec2:AuthorizeSecurityGroupIngress",
        "ec2:AuthorizeSecurityGroupEgress", "ec2:RevokeSecurityGroupIngress",
        "ec2:RevokeSecurityGroupEgress", "ec2:CreateTags", "ec2:DeleteTags", "ec2:DescribeTags"
      ],
      "Resource": "*"
    },
    {
      "Sid": "ECS",
      "Effect": "Allow",
      "Action": [
        "ecs:CreateCluster", "ecs:DeleteCluster", "ecs:DescribeClusters",
        "ecs:PutClusterCapacityProviders", "ecs:UpdateCluster", "ecs:TagResource",
        "ecs:UntagResource", "ecs:RegisterTaskDefinition", "ecs:DeregisterTaskDefinition",
        "ecs:DescribeTaskDefinition", "ecs:ListTaskDefinitions", "ecs:CreateService",
        "ecs:DeleteService", "ecs:UpdateService", "ecs:DescribeServices", "ecs:ListServices",
        "ecs:DescribeTasks", "ecs:ListTasks", "ecs:RunTask", "ecs:StopTask", "ecs:ExecuteCommand"
      ],
      "Resource": "*"
    },
    {
      "Sid": "ECR",
      "Effect": "Allow",
      "Action": [
        "ecr:CreateRepository", "ecr:DeleteRepository", "ecr:DescribeRepositories",
        "ecr:ListTagsForResource", "ecr:TagResource", "ecr:UntagResource",
        "ecr:PutLifecyclePolicy", "ecr:GetLifecyclePolicy", "ecr:DeleteLifecyclePolicy",
        "ecr:GetAuthorizationToken", "ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer"
      ],
      "Resource": "*"
    },
    {
      "Sid": "CloudWatchLogs",
      "Effect": "Allow",
      "Action": [
        "logs:CreateLogGroup", "logs:DeleteLogGroup", "logs:DescribeLogGroups",
        "logs:PutRetentionPolicy", "logs:ListTagsForResource", "logs:TagResource",
        "logs:UntagResource", "logs:FilterLogEvents", "logs:GetLogEvents",
        "logs:DescribeLogStreams"
      ],
      "Resource": "*"
    },
    {
      "Sid": "IAMRolesForECS",
      "Effect": "Allow",
      "Action": [
        "iam:CreateRole", "iam:DeleteRole", "iam:GetRole", "iam:ListRolePolicies",
        "iam:ListAttachedRolePolicies", "iam:ListInstanceProfilesForRole", "iam:PutRolePolicy",
        "iam:GetRolePolicy", "iam:DeleteRolePolicy", "iam:AttachRolePolicy",
        "iam:DetachRolePolicy", "iam:PassRole", "iam:TagRole", "iam:UntagRole"
      ],
      "Resource": "arn:aws:iam::*:role/pywrkr-*"
    },
    {
      "Sid": "SSMWorkerSecret",
      "Effect": "Allow",
      "Action": [
        "ssm:PutParameter", "ssm:GetParameter", "ssm:GetParameters", "ssm:DeleteParameter",
        "ssm:AddTagsToResource", "ssm:RemoveTagsFromResource", "ssm:ListTagsForResource"
      ],
      "Resource": "arn:aws:ssm:*:*:parameter/pywrkr-*"
    },
    {
      "Sid": "DescribeAndIdentity",
      "Effect": "Allow",
      "Action": ["ssm:DescribeParameters", "sts:GetCallerIdentity"],
      "Resource": "*"
    },
    {
      "Sid": "CloudMapAndRoute53",
      "Effect": "Allow",
      "Action": [
        "servicediscovery:CreatePrivateDnsNamespace", "servicediscovery:DeleteNamespace",
        "servicediscovery:GetNamespace", "servicediscovery:ListNamespaces",
        "servicediscovery:GetOperation", "servicediscovery:CreateService",
        "servicediscovery:DeleteService", "servicediscovery:GetService",
        "servicediscovery:ListServices", "servicediscovery:ListTagsForResource",
        "servicediscovery:TagResource", "servicediscovery:UntagResource",
        "route53:CreateHostedZone", "route53:DeleteHostedZone", "route53:GetHostedZone",
        "route53:ListHostedZones", "route53:ChangeResourceRecordSets",
        "route53:ListResourceRecordSets", "route53:GetChange"
      ],
      "Resource": "*"
    },
    {
      "Sid": "TerraformState",
      "Effect": "Allow",
      "Action": [
        "s3:ListBucket", "s3:GetObject", "s3:PutObject",
        "dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:DeleteItem"
      ],
      "Resource": [
        "arn:aws:s3:::STATE_BUCKET",
        "arn:aws:s3:::STATE_BUCKET/*",
        "arn:aws:dynamodb:*:*:table/LOCK_TABLE"
      ]
    }
  ]
}
```

```bash
aws iam create-policy --policy-name pywrkr-infra-operator \
  --policy-document file://pywrkr-policy.json
aws iam attach-user-policy --user-name your-iam-user \
  --policy-arn arn:aws:iam::ACCOUNT_ID:policy/pywrkr-infra-operator
```

### Managed policies (broader, for development)

Attach `AmazonVPCFullAccess`, `AmazonECS_FullAccess`, `AmazonEC2ContainerRegistryFullAccess`,
`CloudWatchLogsFullAccess`, `IAMFullAccess` and `AWSCloudMapFullAccess`. None of them covers the
SSM parameter or the state backend. Add the `SSMWorkerSecret`, `DescribeAndIdentity` and
`TerraformState` statements above as an inline policy.

### Task roles (created by Terraform)

- **`pywrkr-<env>-ecs-exec`** (execution role): `AmazonECSTaskExecutionRolePolicy`, plus
  `ssm:GetParameters` on the worker-secret parameter.
- **`pywrkr-<env>-ecs-task`** (task role): `logs:CreateLogStream` and `logs:PutLogEvents` on
  `/ecs/pywrkr-<env>*`, and the four `ssmmessages:*Channel` actions for ECS Exec.

## Run with the Terraform CLI

```bash
export AWS_DEFAULT_REGION="us-east-1"   # credentials come from your usual AWS setup
aws sts get-caller-identity

cd infra/terraform
cp terraform.tfvars.example terraform.tfvars   # do not commit this file
```

Edit `terraform.tfvars`. Set at least `target_url`. Then initialize with your backend:

```bash
terraform init \
  -backend-config="bucket=my-terraform-state" \
  -backend-config="key=pywrkr/manual/terraform.tfstate" \
  -backend-config="region=us-east-1" \
  -backend-config="dynamodb_table=terraform-locks" \
  -backend-config="encrypt=true"
terraform plan
terraform apply        # the test starts as soon as the tasks run
```

If you have a local `terraform.tfstate` for this stack, add `-migrate-state` to move it to S3.

Watch the master log until you see `---PYWRKR_JSON_END---`:

```bash
MASTER_LOG=$(terraform output -raw master_log_group)
aws logs tail "$MASTER_LOG" --follow --region us-east-1
```

Then stop the services:

```bash
CLUSTER=$(terraform output -raw ecs_cluster_name)
MASTER=$(terraform output -raw master_service_name)
WORKER=$(terraform output -raw worker_service_name)

aws ecs update-service --cluster "$CLUSTER" --service "$WORKER" --desired-count 0 --no-cli-pager
aws ecs update-service --cluster "$CLUSTER" --service "$MASTER" --desired-count 0 --no-cli-pager
```

To run again, either run `terraform apply` (it restores the desired counts) or scale up by hand.
The worker count must match `worker_count`, because the master waits for exactly that many.

```bash
aws ecs update-service --cluster "$CLUSTER" --service "$MASTER" \
  --desired-count 1 --force-new-deployment --no-cli-pager
aws ecs update-service --cluster "$CLUSTER" --service "$WORKER" \
  --desired-count 3 --force-new-deployment --no-cli-pager
```

## Run with Jenkins

The pipeline is [jenkins/Jenkinsfile](jenkins/Jenkinsfile).

### Setup

1. Install Terraform 1.6 or later, AWS CLI v2 and Python 3 on the agent.
2. Install the Pipeline, Git, Timestamper, HTML Publisher and Workspace Cleanup plugins.
3. Add two **Secret text** credentials with the IDs `aws-access-key-id` and
   `aws-secret-access-key`.
4. Create a **Pipeline script from SCM** job: repository `https://github.com/kurok/pywrkr.git`,
   branch `*/main`, script path `infra/jenkins/Jenkinsfile`.
5. Set `TF_STATE_BUCKET`, `TF_STATE_KEY` and `TF_LOCK_TABLE` in the `environment` block of the
   Jenkinsfile to your backend. The defaults are `pywrkr-terraform-state`,
   `pywrkr/terraform.tfstate` and `pywrkr-terraform-locks`.

The first build registers the parameters, so the parameter form appears from the second build.

### Parameters

| Parameter | Type | Default | Description |
|---|---|---|---|
| `AWS_REGION` | choice | `us-east-1` | `us-east-1`, `us-west-2`, `eu-west-1` or `ap-southeast-1` |
| `ENVIRONMENT` | choice | `dev` | `dev`, `staging` or `prod` |
| `IMAGE_TAG` | string | `latest` | Tag of `ghcr.io/kurok/pywrkr` |
| `TARGET_URL` | string | `https://example.com` | Target URL. Must resolve to public addresses |
| `TEST_DURATION` | string | `60` | Seconds |
| `USERS` | string | `0` | Virtual users per worker. 0 selects connection mode |
| `CONNECTIONS` | string | `10` | Connections per worker. Raised to `USERS` when that is larger |
| `RATE` | string | `0` | Total requests per second. 0 is unlimited, a negative value is refused |
| `WORKER_COUNT` | string | `2` | Number of worker tasks |
| `THRESHOLDS` | string | empty | Comma-separated, for example `p95 < 500ms,error_rate < 1%` |
| `SCENARIO_FILE` | string | empty | Scenario path inside the container |
| `CLEANUP_AFTER_RUN` | boolean | `true` | Scale the services to 0 after the run |
| `DESTROY_INFRA` | boolean | `false` | Destroy the stack after the run. Asks for confirmation |

### Stages

`Checkout`, `Validate Parameters` (target URL check), `Verify AWS Access`,
`Prepare Terraform Vars`, `Terraform Init`, `Terraform Plan`, `Terraform Apply`,
`Run Load Test` (forces a new deployment), `Collect & Generate Report`, `Publish Report`,
`Check Result`, and `Destroy` when `DESTROY_INFRA` is set.

`Check Result` reads pywrkr's exit code from the master log. A threshold breach (`2`) or a failed
metrics export (`4`) marks the build **UNSTABLE**. Any other code, or none, fails it.

After the stages, also after a failed or aborted build, the services are scaled to 0 when
`CLEANUP_AFTER_RUN` or `DESTROY_INFRA` is set. If that does not work, the build fails and says that
the load may still be running.

The report appears as **pywrkr Load Test Report** in the build sidebar. The build artifacts contain
`pywrkr-report/report.html` and `pywrkr-report/results.json`.

The pipeline writes `jenkins.auto.tfvars.json` as JSON, so a build parameter is never part of HCL
text. It always sets `enable_nat_gateway = false`.

### Limitations

- The pipeline waits about 10 minutes for results. Longer tests time out. The whole build has a 60
  minute limit.
- With `DESTROY_INFRA`, a build that fails before the `Destroy` stage only stops the load. The
  infrastructure stays.
- Each region has its own state: `us-east-1` uses `TF_STATE_KEY`, another region uses
  `<region>/` followed by `TF_STATE_KEY`. The state bucket is in `TF_STATE_REGION`. The IAM roles
  are global and carry the environment name, so give each region its own `ENVIRONMENT`.
- All environments of one region share one state key. Changing `ENVIRONMENT` with the same key
  replaces the resources of the previous environment. Use one job and one `TF_STATE_KEY` per
  environment.

## Terraform reference

### Variables

| Variable | Type | Default | Description |
|---|---|---|---|
| `aws_region` | string | `us-east-1` | AWS region |
| `environment` | string | `dev` | Used in resource names |
| `project_name` | string | `pywrkr` | Resource name prefix |
| `vpc_cidr` | string | `10.0.0.0/16` | VPC CIDR |
| `enable_nat_gateway` | bool | `false` | Run tasks in private subnets behind one NAT gateway |
| `container_image` | string | `ghcr.io/kurok/pywrkr:latest` | Image for master and workers |
| `master_cpu` | number | `1024` | CPU units (1024 = 1 vCPU) |
| `master_memory` | number | `2048` | MiB |
| `worker_cpu` | number | `1024` | CPU units |
| `worker_memory` | number | `2048` | MiB |
| `worker_count` | number | `3` | Number of worker tasks |
| `target_url` | string | `https://example.com` | Target URL |
| `test_duration` | number | `300` | Seconds |
| `connections` | number | `100` | Connections per worker |
| `users` | number | `0` | Virtual users per worker (0 = connection mode) |
| `rate` | number | `0` | Total requests per second (0 = unlimited; a negative value is refused) |
| `thresholds` | list(string) | `[]` | Threshold expressions |
| `scenario_file` | string | `""` | Scenario path inside the container |
| `tags` | map(string) | `{}` | pywrkr `--tag` values (not AWS tags) |
| `otel_endpoint` | string | `""` | OTLP/HTTP collector URL |
| `prom_remote_write` | string | `""` | Prometheus Pushgateway URL |
| `run_id` | string | `""` | Printed in the master log after the results. Jenkins sets one per build |
| `deny_private_targets` | bool | `true` | Refuse non-public target addresses |
| `cloudmap_namespace` | string | `pywrkr.local` | Private DNS namespace |
| `log_retention_days` | number | `14` | CloudWatch log retention |
| `worker_secret` | string (sensitive) | `null` | At least 16 characters. `null` generates a random one |

Terraform stores `worker_secret` in its state and in the SSM parameter
`/<project>-<env>/pywrkr/worker-secret`. Restrict access to the state.

Every AWS resource gets the tags `Project=pywrkr`, `Environment=<env>` and `ManagedBy=terraform`.

### Outputs

| Output | Example |
|---|---|
| `ecs_cluster_name` | `pywrkr-dev-cluster` |
| `ecs_cluster_arn` | `arn:aws:ecs:...` |
| `master_service_name` | `pywrkr-dev-master` |
| `worker_service_name` | `pywrkr-dev-worker` |
| `cloudmap_namespace_id` | `ns-...` |
| `cloudmap_namespace_name` | `pywrkr.local` |
| `master_log_group` | `/ecs/pywrkr-dev/master` |
| `worker_log_group` | `/ecs/pywrkr-dev/worker` |
| `ecr_repository_url` | `<account>.dkr.ecr.<region>.amazonaws.com/pywrkr-dev-pywrkr` |
| `vpc_id` | `vpc-...` |

### Modules

| Module | Creates |
|---|---|
| `network` | VPC, Internet Gateway, 2 public subnets (`10.0.0.0/24`, `10.0.1.0/24`), 2 private subnets (`10.0.10.0/24`, `10.0.11.0/24`), route tables, optional Elastic IP and one NAT gateway |
| `iam` | Execution role, task role and their policies |
| `ecr` | Repository `<prefix>-pywrkr` (scan on push, keeps 10 images, deleted with its images on destroy) |
| `ecs-cluster` | Cluster with Container Insights and the `FARGATE` and `FARGATE_SPOT` capacity providers |
| `ecs-service-pywrkr` | SSM secret, Cloud Map namespace and `pywrkr-master` service, security groups, task definitions, ECS services with ECS Exec |
| `cloudwatch` | The two log groups |

Both services set `launch_type = "FARGATE"`, so the tasks run on on-demand Fargate. The cluster's
`FARGATE_SPOT` default does not apply to them.

Without a NAT gateway, tasks run in the public subnets with a public IP.

## Load settings

- **Connection mode** (`users = 0`): each worker keeps `connections` concurrent connections. Three
  workers with `connections = 100` make 300 connections.
- **Virtual user mode** (`users > 0`): each worker runs `users` virtual users. The total is
  `users` times `worker_count`. Each worker opens at
  most `connections` connections, or `users` when that is larger, so users do not wait for a free
  connection. See
  [client-side queueing](../docs/load-modes.md#connections-and-client-side-queueing).
- **Rate limit** (`rate > 0`): `rate` is the total. The master divides it between the workers.

See [load modes](../docs/load-modes.md).

### Scenarios

Set `scenario_file` to a path inside the container. The published image ships no scenarios and
Fargate cannot mount a local file, so build your own image that contains the file and set
`container_image`.

The scenario runs against `target_url`. A `base_url` in the file is not used. The two files in
`scenarios/` are examples. See [scenarios](../docs/scenarios.md) for the format.

## Safety

The tasks run inside your VPC. Anyone who can set `TARGET_URL` could aim them at an internal
address, such as the metadata service at `169.254.169.254`, and reach the task role credentials.

- **Jenkins check.** `jenkins/validate_target_url.py` accepts only `http` and `https` URLs without
  user info. It resolves the host and refuses the URL if any address is not public (private,
  loopback, link-local, multicast, IPv6 forms that wrap IPv4, and other special ranges). It
  resolves the name once, on the agent, so it cannot stop DNS rebinding alone.
- **Runtime guard.** With `deny_private_targets = true` (the default), the tasks set
  `PYWRKR_DENY_PRIVATE_TARGETS=1`. pywrkr then checks every target connection where it opens it.
  A refused connection is a connection error, so a fully blocked run exits 1. The guard does not
  support `--http2`, and this stack does not pass `--http2`. An image older than the release that
  added the variable ignores it.
- To test an internal host on purpose with the Terraform CLI, set `deny_private_targets = false`.
  The Jenkins pipeline has no parameter for this and always refuses internal targets. If you change
  its `Validate Parameters` stage to allow one, list full host names only.
- The stage passes the URL to the script in an environment variable. Keep it that way. A
  double-quoted Groovy string in an `sh` step lets a build parameter run commands on the agent.

### Network rules

| Security group | Inbound | Outbound |
|---|---|---|
| Master | TCP 9000 from the worker group | TCP 443, TCP 80, UDP/TCP 53 |
| Worker | none | TCP 9000, TCP 443, TCP 80, UDP/TCP 53 |

No other outbound port is open. A target such as `https://api.example.com:8443`, an OTel collector
on port 4318 or a Pushgateway on port 9091 is blocked until you add an egress rule in
`modules/ecs-service-pywrkr/main.tf`.

AWS credentials stay in the Jenkins credential store. `.gitignore` excludes `*.tfstate`,
`*.auto.tfvars`, `*.auto.tfvars.json` and `.terraform/`, but not `terraform.tfvars`.

## Reports and logs

### HTML report

`generate_report.py` turns a pywrkr JSON result file into one self-contained HTML file. It has no
external requests. Charts are inline SVG from `src/pywrkr/svg_charts.py`, loaded from the checkout,
so pywrkr does not need to be installed. The report shows key figures, latency percentiles, status
codes, errors and transfer totals. When every request failed, the report says so and shows `n/a`
instead of latency.

To build a report without Jenkins, run this from the repository root:

```bash
aws logs filter-log-events --log-group-name "/ecs/pywrkr-dev/master" \
  --start-time $(( $(date +%s) - 3600 ))000 --region us-east-1 \
  --output json > raw_logs.json

python3 infra/jenkins/extract_results.py raw_logs.json results.json exit_code && \
  python3 infra/jenkins/generate_report.py results.json report.html
```

### Logs and metrics

```bash
aws logs tail "/ecs/pywrkr-dev/worker" --follow --region us-east-1

aws logs filter-log-events --log-group-name "/ecs/pywrkr-dev/master" \
  --filter-pattern '"SOME FAILED"' --region us-east-1 \
  --output text --query 'events[*].message'
```

Container Insights shows CPU, memory and network per task. For metrics export, set
`otel_endpoint` or `prom_remote_write` and open the port (see [Network rules](#network-rules)). See
[observability](../docs/observability.md).

### ECS Exec

Install the
[Session Manager plugin](https://docs.aws.amazon.com/systems-manager/latest/userguide/session-manager-working-with-install-plugin.html),
then:

```bash
aws ecs list-tasks --cluster pywrkr-dev-cluster --service-name pywrkr-dev-master --region us-east-1

aws ecs execute-command --cluster pywrkr-dev-cluster --task <task-id> \
  --container pywrkr-master --interactive --command "/bin/sh" --region us-east-1
```

The worker container is `pywrkr-worker`.

## Scaling

Change the number of workers with Terraform, not with `aws ecs update-service`. The master's
`--expect-workers` value comes from `worker_count`.

```bash
terraform apply -var 'worker_count=10'
```

| Test size | Workers | CPU / memory per worker | Total connections |
|---|---|---|---|
| Smoke | 1-2 | 512 / 1024 | 10-50 |
| Staging | 3-5 | 1024 / 2048 | 100-500 |
| Heavy | 5-10 | 1024 / 2048 | 500-5,000 |
| Stress | 10-20 | 2048 / 4096 | 5,000-50,000 |

These are starting points. Watch worker CPU to see whether the load generator is the limit.

## Cleanup

Scaling to 0 (see [Run with the Terraform CLI](#run-with-the-terraform-cli)) stops the Fargate
charges. A NAT gateway keeps billing until you destroy it. To remove everything:

```bash
cd infra/terraform
terraform destroy
```

## Cost

Approximate us-east-1 on-demand prices. Check current AWS pricing.

| Item | Price |
|---|---|
| Fargate task with 1 vCPU and 2 GB | about $0.049 per hour |
| NAT gateway (only if enabled) | about $0.045 per hour (about $32 per month) plus $0.045 per GB |
| CloudWatch Logs ingestion | about $0.50 per GB |
| Cloud Map namespace | about $0.10 per month |

A 30 minute run with 1 master and 3 workers costs about $0.10 in Fargate time. A run that you do
not stop keeps costing money and keeps loading the target.

## Troubleshooting

| Symptom | What to check |
|---|---|
| Tasks restart after the test | Expected for an ECS service. Scale to 0 |
| `aws ecs wait services-stable` times out | Do not use it here. The containers exit after each run. Wait for `PYWRKR_JSON_END` in the log |
| Worker logs `cannot reach master` | The worker exits and ECS restarts it. Check that the master is running and registered (`aws servicediscovery list-instances --service-id <id>`), that the master security group allows TCP 9000 from workers, and `nslookup pywrkr-master.pywrkr.local` from a worker |
| JSON markers not found | Read the master log for errors. The test may still be running. Jenkins accepts only a run with the `run_id` of the build |
| Every request fails | Check the target port against [Network rules](#network-rules) and the [runtime guard](#safety) |
| `terraform init` fails on the backend | Pass all `-backend-config` values |
| `terraform apply` permission error | Compare with [IAM permissions](#iam-permissions). Cloud Map also needs `route53:*` actions, ECS needs `iam:PassRole`, and the secret needs `ssm:*Parameter*` |
| Jenkins: `python3` not found | Install Python 3 on the agent |
