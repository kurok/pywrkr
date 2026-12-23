# Multi-region pywrkr load tests

This stack runs pywrkr load tests from several AWS regions at the same time on ECS Fargate. Each
region has its own master and workers, with optional fixed source IPs. Deploy it for a test and
destroy it afterwards. For one region, see [../README.md](../README.md).

> **The test repeats until you destroy the stack.** The master and workers are ECS services. ECS
> restarts them when a run ends, which sends the load again. Do not leave the stack running.

Load-test only systems that you own or have permission to test.

## Architecture

```
ECR repository (home region, us-east-1), replicated to the other enabled regions

Per region (one Terraform module per region):
  VPC (/16)
    master (Fargate)          <- TCP 9220 -   pywrkr-master.pywrkr.local
    worker-0   worker-1   worker-2            one ECS service and subnet each
       |          |          |
    NAT + EIP  NAT + EIP  NAT + EIP           (egress_mode = "nat_eip")
       \----------+----------/
              target URL
```

Regions do not talk to each other. They run in parallel.

Each region is `us-east-1`, `eu-west-1` or `ap-southeast-1`. Resource names start with
`<project>-<environment>-<code>`, where the code is `use1`, `euw1` or `apse1`.

The master and workers get `PYWRKR_WORKER_SECRET`, `PYWRKR_SECRET_VERSION`,
`PYWRKR_DENY_PRIVATE_TARGETS` and `PYWRKR_ROLE=master|worker`. pywrkr does not read
`PYWRKR_ROLE`. The role comes from the container command (`--master` / `--worker`). The variable
only labels the task for whoever inspects it.

## Prerequisites

| Requirement | Notes |
|---|---|
| AWS CLI v2 | Credentials for all target regions |
| Terraform 1.9 or later | The stack uses `removed` blocks and cross-variable validation |
| Docker with BuildKit (buildx) | To build the image |
| Jenkins with Pipeline, Timestamper and Workspace Cleanup plugins | Optional. The agent also needs Python 3 |
| S3 bucket and DynamoDB lock table | For the state |

### IAM permissions

- **ECR:** `CreateRepository`, `PutImage`, `PutReplicationConfiguration`, `DescribeImages`, plus
  image upload and pull, and the delete actions for destroy.
- **ECS:** `CreateCluster`, `CreateService`, `RegisterTaskDefinition`, `DescribeServices`,
  `UpdateService`, `DeleteService`, `DeleteCluster`, `ListTasks`, `DescribeTasks`.
- **EC2/VPC:** `CreateVpc`, `CreateSubnet`, `CreateNatGateway`, `AllocateAddress`,
  `ReleaseAddress`, `CreateSecurityGroup`, and the route table and internet gateway actions.
- **Cloud Map:** `CreatePrivateDnsNamespace`, `CreateService`, `DeleteNamespace`.
- **CloudWatch Logs:** `CreateLogGroup`, `PutRetentionPolicy`, `FilterLogEvents`, `GetLogEvents`,
  `DeleteLogGroup`.
- **IAM:** `CreateRole`, `AttachRolePolicy`, `PassRole`, `DeleteRole`, `PutRolePolicy`,
  `GetRolePolicy`, `DeleteRolePolicy`.
- **SSM** (`parameter/pywrkr-*`): `GetParameter` (Terraform reads the ARN and version and does not
  decrypt), and `DescribeParameters` on `*` for the pipeline's preflight check. Whoever creates the
  secret needs `PutParameter`. Before an [upgrade](#upgrading-from-local-state), keep the earlier
  SSM permissions until that apply is done.
- **State:** `s3:GetObject`, `s3:PutObject`, `s3:ListBucket` on the bucket, and
  `dynamodb:GetItem`, `dynamodb:PutItem`, `dynamodb:DeleteItem` on the lock table.

### Service quotas

Check these in each region before a large run (3 workers per region):

| Resource | Default quota | Needed |
|---|---|---|
| Elastic IPs per region | 5 | 3 (`nat_eip` mode) |
| NAT gateways per AZ | 5 | up to 2 |
| Fargate tasks | account dependent | 4 (1 master, 3 workers) |
| VPCs per region | 5 | 1 |

## State and worker secret

### Remote state

`terraform/backend.tf` declares an empty `backend "s3" {}`, so `terraform init` fails without a
backend configuration. Put it in a `backend.hcl` that you do not commit:

```hcl
bucket         = "pywrkr-terraform-state"
key            = "pywrkr/multi-region/manual-yourname/terraform.tfstate"
region         = "us-east-1"
dynamodb_table = "pywrkr-terraform-locks"
encrypt        = true
```

The Jenkins pipeline uses the bucket `pywrkr-terraform-state`, the table `pywrkr-terraform-locks`
and the key `pywrkr/multi-region/<ENVIRONMENT>/terraform.tfstate`. Keep manual deployments under a
different key. A build refuses to apply over state that already holds regional resources (the ECR
repository does not count) unless you set `ADOPT_EXISTING_STATE`. With `CLEANUP_AFTER_RUN` it then
destroys them.

### Worker secret

The master and workers in a region authenticate with a shared HMAC secret. You create it, once per
enabled region, as an SSM SecureString under the AWS-managed `aws/ssm` key. Do not pass `--key-id`:
the execution role can decrypt only that key, and the pipeline checks for it. Use at least 32
random characters. Nothing can check the length without decrypting it.

```bash
# Name: /<project>-<environment>-<region code>/pywrkr/worker-secret
aws ssm put-parameter --region us-east-1 --type SecureString \
  --name /pywrkr-loadtest-use1/pywrkr/worker-secret --value "$(openssl rand -hex 32)"
```

- Terraform reads only the ARN and version (`with_decryption = false`). The plaintext is never in
  state or in the task definition.
- `terraform plan` fails if the parameter is missing or is not a SecureString.
- `terraform destroy` reads it too. Delete the parameters only after the last destroy.
- To rotate, run `put-parameter --overwrite` and apply again. The new version rolls the tasks.
- The variable `worker_secret` is not read. Terraform refuses any value for it.

### Upgrading from local state

This applies if your state is a local `terraform/terraform.tfstate` that holds a secret generated
by Terraform.

1. Move the state: `terraform init -migrate-state -backend-config=backend.hcl`.
2. Apply. The `removed` blocks make Terraform forget the parameter without deleting it, so the
   existing parameter becomes the one you manage. **Do not run `terraform destroy` before this
   apply.** A destroy ignores `removed` blocks and deletes the parameter. If the stack is already
   destroyed, the parameter is gone: create it as above.
3. Overwrite the value in **every** region (`put-parameter --overwrite`) and apply again, because
   the migrated state still holds the old values. Then delete the noncurrent versions of the state
   object in the bucket.
4. Delete the local `terraform.tfstate` and `terraform.tfstate.backup`. Both hold the old secret in
   plain text.

The Jenkins pipeline performs steps 1 and 2 for a local state left in its workspace, and warns you
to do step 3. It stops if S3 already has state for that environment, or if the local state belongs
to another environment.

## Container image

The Terraform stack creates the ECR repository `<project>-<environment>-pywrkr` (by default
`pywrkr-loadtest-pywrkr`), keeps 20 images and replicates to the other enabled regions. The
repository is deleted, with its images, on `terraform destroy`.

The repository must exist before you push, so create it first:

```bash
cd infra/multi-region/terraform
terraform init -backend-config=backend.hcl
terraform apply -target=module.shared
```

Enable the same regions in this step as in the test, so that replication covers them. Replication
copies only images pushed after it is configured.

Then build from the repository root and push to the home region:

```bash
cd ../../..   # repository root
ECR=<ACCOUNT_ID>.dkr.ecr.us-east-1.amazonaws.com
aws ecr get-login-password --region us-east-1 | docker login --username AWS --password-stdin "$ECR"
DOCKER_BUILDKIT=1 docker build -t "$ECR/pywrkr-loadtest-pywrkr:v1" -f infra/multi-region/Dockerfile .
docker push "$ECR/pywrkr-loadtest-pywrkr:v1"

aws ecr describe-images --repository-name pywrkr-loadtest-pywrkr \
  --region eu-west-1 --image-ids imageTag=v1     # replica
```

The task definitions use the home region's repository URL in every region.

About the image:

- The base is `python:3.13-alpine` pinned by digest. Every package comes from
  `requirements-build.txt` or `requirements-image.txt` with a version and hash, including the
  `http2`, `otel`, `tui` and `yaml` extras.
- The build needs BuildKit (`RUN --network=none`) and the repository root as context.
- It runs as user `pywrkr` (uid 10001). `/tmp` and `/home/pywrkr` are writable.
- Scenario files from `infra/multi-region/scenarios/` are in `/scenarios/`.
- ECS tracks the essential master container. The coordination port closes after registration,
  so it cannot serve as a liveness check while the master collects results.
- The `multi-region-image` workflow builds the image on pull requests that change its inputs.

## Deploy with the Terraform CLI

```bash
cd infra/multi-region/terraform
cp terraform.tfvars.example terraform.tfvars   # do not commit this file
```

Edit `terraform.tfvars`. For a first test, enable one region:

```hcl
regions = {
  "us-east-1" = {
    enabled      = true
    vpc_cidr     = "10.1.0.0/16"
    az_count     = 2
    worker_count = 1
  }
  "eu-west-1"      = { enabled = false, vpc_cidr = "10.2.0.0/16" }
  "ap-southeast-1" = { enabled = false, vpc_cidr = "10.3.0.0/16" }
}

target_url    = "https://example.com"
test_duration = 30
image_tag     = "v1"
```

Create the [worker secret](#worker-secret) in each enabled region, push the
[image](#container-image), then:

```bash
terraform plan -out=tfplan
terraform apply tfplan                 # the test starts when the tasks run
terraform output nat_eips              # source IPs to allowlist
terraform output master_log_group_names
# read the results from the master logs
terraform destroy
```

The master prints its JSON results between `---PYWRKR_JSON_START---` and
`---PYWRKR_JSON_END---` in its log, then `---PYWRKR_RUN_ID=<run_id>---`. Each Jenkins build sets
its own `run_id` and takes the results only from a master that printed it.

## Jenkins pipeline

Create a Pipeline job with the script path `infra/multi-region/jenkins/Jenkinsfile`. The pipeline
uses the AWS credentials of the agent (instance role or environment). It does not read the Jenkins
credential store.

The pipeline creates the ECR repository and its replication rule first, then pushes the image, then
applies the rest of the stack. With `CLEANUP_AFTER_RUN=true` the repository is destroyed after the
run, and the next build creates it again.

### Parameters

| Parameter | Default | Description and accepted values |
|---|---|---|
| `AWS_REGIONS` | `us-east-1` | Comma-separated list of `us-east-1`, `eu-west-1`, `ap-southeast-1` |
| `ENVIRONMENT` | `loadtest` | Lower-case letters, digits and `-`, at most 31 characters |
| `IMAGE_TAG` | `latest` | Image tag to build and deploy |
| `TARGET_URL` | `https://example.com` | `http(s)` URL without user info or spaces |
| `TEST_DURATION` | `60` | Seconds, digits only, 1 to 300 |
| `USERS` | `10` | Virtual users per worker. 0 selects connection mode |
| `CONNECTIONS` | `10` | Connections per worker, at least 1. Raised to `USERS` when that is larger |
| `RATE` | `0` | Total requests per second per region. 0 is unlimited |
| `WORKER_COUNT_PER_REGION` | `3` | 1 to 4: 2 per availability zone, and the pipeline deploys 2 zones |
| `THRESHOLDS` | `p95 < 500ms,error_rate < 5%` | Comma-separated. One line, no item starting with `-` |
| `SCENARIO_FILE` | empty | Empty, or a path under `/scenarios/` without `..` |
| `EGRESS_MODE` | `nat_eip` | `nat_eip` or `public_ip` |
| `CLEANUP_AFTER_RUN` | `true` | Destroy the infrastructure after the run |
| `ADOPT_EXISTING_STATE` | `false` | Apply over (and, with cleanup, destroy) resources already in this environment's state |
| `CONFIRM_PRODUCTION_TARGET` | `no` | `yes` or `no`. Must be `yes` for any host other than `example.com` or one in `INTERNAL_TARGET_HOSTS` |
| `OTEL_ENDPOINT` | empty | Empty, or an `http(s)` URL |
| `PROM_REMOTE_WRITE` | empty | Empty, or an `http(s)` URL |
| `MASTER_CPU`, `WORKER_CPU` | `1024` | 256, 512, 1024, 2048, 4096, 8192 or 16384 |
| `MASTER_MEMORY`, `WORKER_MEMORY` | `2048` | MiB, 512 to 122880. Must be a [size that Fargate has](https://docs.aws.amazon.com/AmazonECS/latest/developerguide/fargate-tasks-services.html#fargate-tasks-size) for the CPU |

`jenkins/validate_parameters.py` checks the parameters before any AWS call and prints one
`<NAME>: <reason>` line for each problem, without the value. The master receives the values as
separate arguments, never through a shell, so `<` and `;` in them are safe.

### Stages

1. `Checkout`
2. `Validate Parameters`: the script above, the region list, and the worker secret in each region
3. `Terraform Init & ECR Repository`: state migration and guard, then the repository
4. `Build Docker Image`
5. `Push to ECR`
6. `Wait for ECR Replication`: up to 60 seconds per region
7. `Terraform Apply`: plan and apply of the whole stack
8. `Run Load Tests`: per region in parallel, redeploys, waits, reads the results from CloudWatch
9. `Aggregate Results`
10. `Archive Artifacts`

After the stages, `terraform destroy` runs if `CLEANUP_AFTER_RUN` is true and the build reached
`apply`. A build that fails before `apply` destroys nothing. A failed destroy fails the build. The
build then cleans its workspace, unless an unmigrated local state file is there. The build limit is
120 minutes.

Results are in `results/<region>/results.json` (plus `raw_logs.json` and `exit_code`) and
`results/summary.json`. The exit code comes from the log of the same master task as the results; an
unknown code is written as `1`. A threshold breach, a pywrkr error or a missing result marks the build **UNSTABLE**, not failed. Check the region's `exit_code` when you gate on it.

### Example

```bash
jenkins-cli build pywrkr-multiregion \
  -p AWS_REGIONS=us-east-1,eu-west-1,ap-southeast-1 \
  -p TARGET_URL=https://staging.example.com \
  -p TEST_DURATION=120 \
  -p CONFIRM_PRODUCTION_TARGET=yes
```

## Egress and source IPs

| Mode | How workers reach the internet | Source IPs |
|---|---|---|
| `nat_eip` (default) | Each worker service has its own private subnet, route table, NAT gateway and Elastic IP. The master uses the first NAT gateway | Fixed, so you can allowlist them |
| `public_ip` | Tasks run in public subnets with a public IP | Change with every task |

```bash
terraform output nat_eips     # map of region to list of addresses

aws ec2 describe-addresses --filters Name=tag:Project,Values=pywrkr \
  --query 'Addresses[].PublicIp' --region us-east-1
```

Give the list to the owner of the target before you test a firewalled endpoint.

## Load settings

- `users` and `connections` are per worker. With 3 workers and `users = 10`, a region has 30 users.
- With `users` above 0, each worker opens at most `connections` connections, or `users` when that is
  larger, so users do not wait for a free connection. See
  [client-side queueing](../../docs/load-modes.md#connections-and-client-side-queueing).
- `rate` is per region. With `rate = 90`, one worker targets 90 requests per second.
  With three workers, each targets 30 and the regional total stays at 90.
- Thresholds apply to each region's merged results.

See [load modes](../../docs/load-modes.md).

### Scenarios

Put the scenario file in `infra/multi-region/scenarios/`, rebuild the image and set
`scenario_file = "/scenarios/<file>"`. The scenario runs against `target_url`. A `base_url` in the
file is not used.

To make a scenario from a browser recording, use
`pywrkr har-import recording.har -o scenario.json`. See [importing](../../docs/importing.md) and
[scenarios](../../docs/scenarios.md).

## Terraform reference

### Variables

| Variable | Default | Description |
|---|---|---|
| `project_name` | `pywrkr` | Name prefix |
| `environment` | `loadtest` | Lower-case letters, digits and `-`, at most 31 characters |
| `home_region` | `us-east-1` | Region of the ECR repository |
| `regions` | required | Map of region settings, below |
| `egress_mode` | `nat_eip` | `nat_eip` or `public_ip` |
| `target_url` | required | `http(s)` URL without spaces |
| `test_duration` | `60` | Seconds, more than 0, at most `max_duration_seconds` |
| `users` | `0` | Virtual users per worker (the pipeline uses 10) |
| `connections` | `10` | Connections per worker |
| `rate` | `0` | Requests per second per region |
| `thresholds` | `[]` | One line each, not starting with `-` |
| `scenario_file` | `""` | Absolute path in the container |
| `tags` | `{}` | pywrkr `--tag` values. `region` and `environment` are added |
| `image_tag` | `latest` | Image tag |
| `otel_endpoint` | `""` | OTLP/HTTP collector URL |
| `prom_remote_write` | `""` | Pushgateway URL |
| `log_retention_days` | `7` | Log retention |
| `enable_flow_logs` | `false` | VPC flow logs to CloudWatch (`/vpc/<prefix>/flow-logs`) |
| `flow_log_retention_days` | `7` | Flow log retention |
| `run_id` | `""` | Printed in the master log after the results. The pipeline sets one per build |
| `deny_private_targets` | `true` | Refuse non-public target addresses |
| `max_duration_seconds` | `300` | Cap for `test_duration` |
| `max_workers_per_region` | `10` | Cap for `worker_count` |
| `cloudmap_namespace` | `pywrkr.local` | Private DNS namespace |

Each entry in `regions`:

| Field | Default | Description |
|---|---|---|
| `enabled` | required | Deploy this region |
| `vpc_cidr` | required | Unique among enabled regions. The pipeline uses `10.1.0.0/16`, `10.2.0.0/16`, `10.3.0.0/16` |
| `az_count` | `2` | Availability zones |
| `worker_count` | `3` | 1 to `max_workers_per_region`, and at most `2 * az_count` |
| `master_cpu`, `master_memory` | `1024`, `2048` | Master size |
| `worker_cpu`, `worker_memory` | `1024`, `2048` | Worker size |

### Outputs

All outputs except the first are maps from region to value.

| Output | Value |
|---|---|
| `ecr_repository_url` | Repository URL in the home region |
| `cluster_names` | ECS cluster name |
| `master_service_names` | Master service name |
| `master_dns_names` | `pywrkr-master.<namespace>` |
| `worker_service_names` | List of worker service names (`<prefix>-worker-0`, ...) |
| `master_log_group_names` | `/ecs/<prefix>/master` |
| `worker_log_group_names` | `/ecs/<prefix>/worker` (shared by all workers) |
| `nat_eips` | List of Elastic IPs (empty in `public_ip` mode) |
| `cloudmap_namespaces` | Namespace name |
| `worker_secret_parameter_names` | SSM parameter name |

## Safety

- **Parameter validation** runs first (see [Parameters](#parameters)).
- **No HCL injection.** The pipeline writes `jenkins.auto.tfvars.json` as JSON.
- **Public targets only.** `TARGET_URL`, `OTEL_ENDPOINT` and `PROM_REMOTE_WRITE` must resolve to
  public addresses (`infra/jenkins/validate_target_url.py`).
- **`INTERNAL_TARGET_HOSTS`** is the only way to allow an internal host in the pipeline. It is a
  comma-separated list of exact host names in the `environment` block of the Jenkinsfile, not a
  build parameter, so a build user cannot change it. A listed host skips the address check and the
  production confirmation. It must still be an `http(s)` URL without user info.
- **Runtime guard.** The tasks set `PYWRKR_DENY_PRIVATE_TARGETS`, so pywrkr refuses to connect to
  a non-public address, whatever DNS answers at run time. The pipeline turns it off only when the
  `TARGET_URL` host is in `INTERNAL_TARGET_HOSTS`. An image older than the release that added the
  variable ignores it. The guard does not support `--http2`.
- **Production confirmation** (`CONFIRM_PRODUCTION_TARGET`) is a check of the pipeline. A
  `terraform apply` by hand does not ask for it: the load goes to whatever `target_url` names.
- **Caps** on duration and workers (see [Variables](#variables)).
- **Cleanup by default** in Jenkins.
- **Tags.** AWS resources carry `Project`, `Environment` and `ManagedBy=terraform`. Tag filters are
  case-sensitive.

### Network rules

The master accepts TCP 9220 from the worker group only. Both groups allow outbound TCP 443 and 80,
and DNS inside the VPC. Workers also allow TCP 9220 to the master. Other ports are closed, so a
target, OTel collector or Pushgateway on another port (for example 4318 or 9091) needs an extra
rule in `modules/network/main.tf`.

## Observability

`otel_endpoint` and `prom_remote_write` become `--otel-endpoint` and `--prom-remote-write` on the
master. See [observability](../../docs/observability.md) and the port note above. All containers
log to CloudWatch. Set `enable_flow_logs = true` to see network traffic.

## Cost

Approximate us-east-1 prices for 3 regions with 3 workers each. Check current AWS pricing.

| Item | `nat_eip` | `public_ip` |
|---|---|---|
| 9 NAT gateways | about $0.41 per hour, plus $0.045 per GB | none |
| 9 Elastic IPs | about $0.045 per hour | none (AWS bills public IPv4 addresses) |
| 12 Fargate tasks (1 vCPU, 2 GB) | about $0.59 per hour | about $0.59 per hour |
| CloudWatch Logs | about $0.50 per GB | about $0.50 per GB |
| ECR storage | about $0.10 per GB per month | about $0.10 per GB per month |

Compute and network together come to about $1.05 per hour in `nat_eip` mode. Destroy the stack
after each test.

## Cleanup

```bash
cd infra/multi-region/terraform
terraform destroy
```

This removes the Elastic IPs, NAT gateways, VPCs, clusters, namespaces, roles, log groups and the
ECR repository. It does not remove the SSM secrets. Delete them with `aws ssm delete-parameter`
after the environment's last destroy.

A Jenkins run with `CLEANUP_AFTER_RUN=false` leaves the stack running and repeating the test. To
remove it, run a build with `ADOPT_EXISTING_STATE=true` and `CLEANUP_AFTER_RUN=true`, or destroy it
by hand with the same backend configuration.

If a destroy fails partway, look for leftovers in each region:

```bash
aws ec2 describe-addresses --region us-east-1 \
  --filters Name=tag:Project,Values=pywrkr Name=tag:Environment,Values=loadtest
aws ec2 describe-nat-gateways --region us-east-1 --filter Name=tag:Project,Values=pywrkr
aws ec2 describe-vpcs --region us-east-1 --filters Name=tag:Project,Values=pywrkr
```

Delete in this order: ECS services, NAT gateways, Elastic IPs, subnets, VPC.

## Adding a region

Terraform needs a static provider and module for each region, so change these places:

1. `terraform/providers.tf`: add a provider alias.
2. `terraform/main.tf`: add a `module "region_..."` block, copied from an existing one.
3. `terraform/outputs.tf`: add the region to each per-region output.
4. `jenkins/Jenkinsfile`: add it to `regionCodes` and `cidrIndex`.
5. `jenkins/count_state_resources.py`: add the region code to `NAME_SUFFIXES`.
6. `terraform.tfvars`: add the `regions` entry with a unique CIDR.

## Troubleshooting

| Symptom | What to check |
|---|---|
| Push to ECR fails: repository does not exist | Create it first (see [Container image](#container-image)) |
| `RepositoryAlreadyExistsException` on apply | The repository was created outside this state. Import it or delete it |
| Replication times out | `aws ecr describe-registry` shows the replication rule. The image must be pushed after the rule exists |
| Preflight: no worker secret | Create the SecureString under `aws/ssm` in the named region |
| Services never stabilize | Master task logs, the image tag in ECR, TCP 9220 between the security groups |
| Workers cannot reach the master | A worker exits and ECS restarts it. Check `aws servicediscovery list-instances` and that the master is running |
| No results in the logs | `terraform output master_log_group_names`, then look for the JSON markers |
| `AddressLimitExceeded` or similar | Request a quota increase in that region |
