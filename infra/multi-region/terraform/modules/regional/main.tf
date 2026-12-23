# A master bound to 0.0.0.0 refuses to start without a secret (#303), so every
# node gets one. The operator creates it out of band, one SecureString per
# region, at this name (#315):
#
#   aws ssm put-parameter --region <region> --type SecureString \
#     --name /<name_prefix>/pywrkr/worker-secret --value "$(openssl rand -hex 32)"
#
# Terraform never holds the plaintext. It reads only the parameter's ARN and
# version, with_decryption = false, so its state records the KMS ciphertext at
# most, and a plan fails here when the parameter has not been created. A
# terraform-managed value would be a resource attribute, written to state in
# the clear.
locals {
  worker_secret_parameter_name = "/${var.name_prefix}/pywrkr/worker-secret"

  # The master listens on it, the workers connect to it, the security groups open it.
  coordination_port = 9220
}

data "aws_ssm_parameter" "worker_secret" {
  name            = local.worker_secret_parameter_name
  with_decryption = false

  lifecycle {
    # A plain String would be returned, and stored in state, in clear text.
    postcondition {
      condition     = self.type == "SecureString"
      error_message = "${local.worker_secret_parameter_name} must be a SecureString."
    }
  }
}

# Earlier versions generated the secret and created this parameter here.
# Forget both without deleting them: the existing parameter, at the same name,
# becomes the out-of-band one the data source reads.
removed {
  from = aws_ssm_parameter.worker_secret
  lifecycle {
    destroy = false
  }
}

removed {
  from = random_password.worker_secret
  lifecycle {
    destroy = false
  }
}

# Delivered through the containers' `secrets`, not `environment`: an
# environment entry would put the plaintext secret in DescribeTaskDefinition
# output.

# The execution role fetches `secrets` at task start. The parameter uses the
# AWS-managed aws/ssm key, which needs no separate kms:Decrypt grant.
resource "aws_iam_role_policy" "read_worker_secret" {
  name = "${var.name_prefix}-read-worker-secret"
  role = element(split("/", module.iam.execution_role_arn), length(split("/", module.iam.execution_role_arn)) - 1)
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = ["ssm:GetParameters"]
      Resource = data.aws_ssm_parameter.worker_secret.arn
    }]
  })
}

# IAM is eventually consistent: a task started right after the policy is
# written can still be denied ssm:GetParameters and stop before it runs.
resource "time_sleep" "worker_secret_policy_propagation" {
  create_duration = "15s"
  triggers = {
    policy = aws_iam_role_policy.read_worker_secret.policy
    # A replaced execution role gets the same policy JSON; wait again for it.
    role = aws_iam_role_policy.read_worker_secret.role
  }
}

# -----------------------------------------------------------------------------
# Regional Test Cell — composes all per-region modules
# This module is called once per enabled region from the root main.tf.
# -----------------------------------------------------------------------------

module "network" {
  source = "../network"

  name_prefix         = var.name_prefix
  vpc_cidr            = var.vpc_cidr
  az_count            = var.az_count
  worker_subnet_count = var.worker_count
  egress_mode         = var.egress_mode
  coordination_port   = local.coordination_port
  tags                = var.tags
}

module "iam" {
  source = "../iam"

  name_prefix = var.name_prefix
  tags        = var.tags
}

module "ecs_cluster" {
  source = "../ecs-cluster"

  name_prefix        = var.name_prefix
  cloudmap_namespace = var.cloudmap_namespace
  vpc_id             = module.network.vpc_id
  tags               = var.tags
}

module "logging" {
  source = "../logging"

  name_prefix    = var.name_prefix
  retention_days = var.log_retention_days
  tags           = var.tags
}

module "observability" {
  source = "../observability"

  name_prefix             = var.name_prefix
  vpc_id                  = module.network.vpc_id
  enable_flow_logs        = var.enable_flow_logs
  flow_log_retention_days = var.flow_log_retention_days
  tags                    = var.tags
}

module "master" {
  # The execution role must be able to read the secret before a task starts.
  depends_on = [time_sleep.worker_secret_policy_propagation]

  source = "../pywrkr-master"

  name_prefix           = var.name_prefix
  cluster_id            = module.ecs_cluster.cluster_id
  namespace_id          = module.ecs_cluster.namespace_id
  image                 = var.image
  cpu                   = var.master_cpu
  memory                = var.master_memory
  execution_role_arn    = module.iam.execution_role_arn
  task_role_arn         = module.iam.task_role_arn
  subnet_id             = var.egress_mode == "nat_eip" ? module.network.master_subnet_id : module.network.public_subnet_ids[0]
  security_group_id     = module.network.master_sg_id
  assign_public_ip      = var.egress_mode == "public_ip"
  log_group_name        = module.logging.master_log_group_name
  aws_region            = var.region_name
  coordination_port     = local.coordination_port
  cloudmap_namespace    = var.cloudmap_namespace
  worker_count          = var.worker_count
  target_url            = var.target_url
  test_duration         = var.test_duration
  users                 = var.users
  connections           = var.connections
  rate                  = var.rate
  thresholds            = var.thresholds
  scenario_file         = var.scenario_file
  pywrkr_tags           = var.pywrkr_tags
  otel_endpoint         = var.otel_endpoint
  prom_remote_write     = var.prom_remote_write
  run_id                = var.run_id
  deny_private_targets  = var.deny_private_targets
  worker_secret_arn     = data.aws_ssm_parameter.worker_secret.arn
  worker_secret_version = data.aws_ssm_parameter.worker_secret.version
  tags                  = var.tags
}

module "workers" {
  source = "../pywrkr-worker"

  name_prefix          = var.name_prefix
  cluster_id           = module.ecs_cluster.cluster_id
  image                = var.image
  cpu                  = var.worker_cpu
  memory               = var.worker_memory
  execution_role_arn   = module.iam.execution_role_arn
  task_role_arn        = module.iam.task_role_arn
  worker_count         = var.worker_count
  deny_private_targets = var.deny_private_targets
  worker_subnet_ids = (
    var.egress_mode == "nat_eip"
    ? module.network.worker_subnet_ids
    : [for i in range(var.worker_count) : module.network.public_subnet_ids[i % length(module.network.public_subnet_ids)]]
  )
  security_group_id = module.network.worker_sg_id
  assign_public_ip  = var.egress_mode == "public_ip"
  log_group_name    = module.logging.worker_log_group_name
  aws_region        = var.region_name
  master_dns        = module.master.dns_name
  coordination_port = local.coordination_port
  tags              = var.tags

  depends_on            = [module.master]
  worker_secret_arn     = data.aws_ssm_parameter.worker_secret.arn
  worker_secret_version = data.aws_ssm_parameter.worker_secret.version
}
