# A master bound to 0.0.0.0 refuses to start without a secret (#303), so one is
# always set: the caller's, or a random one shared by this deployment's nodes.
resource "random_password" "worker_secret" {
  count   = var.worker_secret == null ? 1 : 0
  length  = 48
  special = false
}

locals {
  worker_secret = var.worker_secret != null ? var.worker_secret : random_password.worker_secret[0].result
}

# Delivered through the containers' `secrets`, not `environment`: a sensitive
# value inside jsonencode() would mark every container definition sensitive and
# hide image/command/target changes from `terraform plan`, and an environment
# entry would put the plaintext secret in DescribeTaskDefinition output.
resource "aws_ssm_parameter" "worker_secret" {
  name        = "/${var.name_prefix}/pywrkr/worker-secret"
  description = "pywrkr master/worker HMAC secret (PYWRKR_WORKER_SECRET)"
  type        = "SecureString"
  value       = local.worker_secret
  # No `tags = var.tags`: in this module var.tags are pywrkr benchmark tags
  # (passed as --tag k=v), not AWS tags; the provider's default_tags apply.
}

# The execution role fetches `secrets` at task start. The parameter uses the
# AWS-managed aws/ssm key, which needs no separate kms:Decrypt grant.
resource "aws_iam_role_policy" "read_worker_secret" {
  name = "${var.name_prefix}-read-worker-secret"
  role = element(split("/", var.execution_role_arn), length(split("/", var.execution_role_arn)) - 1)
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = ["ssm:GetParameters"]
      Resource = aws_ssm_parameter.worker_secret.arn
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

###############################################################################
# Cloud Map — private DNS so workers can discover master
###############################################################################

resource "aws_service_discovery_private_dns_namespace" "main" {
  name = var.cloudmap_namespace
  vpc  = var.vpc_id
}

resource "aws_service_discovery_service" "master" {
  name = "pywrkr-master"

  dns_config {
    namespace_id = aws_service_discovery_private_dns_namespace.main.id

    dns_records {
      ttl  = 10
      type = "A"
    }

    routing_policy = "MULTIVALUE"
  }

  health_check_custom_config {
    failure_threshold = 1
  }
}

###############################################################################
# Security Groups
###############################################################################

resource "aws_security_group" "master" {
  name_prefix = "${var.name_prefix}-master-"
  vpc_id      = var.vpc_id

  # Workers connect to master on TCP 9000
  ingress {
    from_port       = 9000
    to_port         = 9000
    protocol        = "tcp"
    security_groups = [aws_security_group.worker.id]
    description     = "pywrkr worker to master coordination"
  }

  # Outbound: HTTPS to target + DNS + ECR/CloudWatch
  egress {
    from_port   = 443
    to_port     = 443
    protocol    = "tcp"
    cidr_blocks = ["0.0.0.0/0"]
    description = "HTTPS outbound (target URL, ECR, CloudWatch)"
  }

  egress {
    from_port   = 80
    to_port     = 80
    protocol    = "tcp"
    cidr_blocks = ["0.0.0.0/0"]
    description = "HTTP outbound (target URL)"
  }

  egress {
    from_port   = 53
    to_port     = 53
    protocol    = "udp"
    cidr_blocks = ["0.0.0.0/0"]
    description = "DNS"
  }

  egress {
    from_port   = 53
    to_port     = 53
    protocol    = "tcp"
    cidr_blocks = ["0.0.0.0/0"]
    description = "DNS over TCP"
  }

  tags = { Name = "${var.name_prefix}-master-sg" }

  lifecycle {
    create_before_destroy = true
  }
}

resource "aws_security_group" "worker" {
  name_prefix = "${var.name_prefix}-worker-"
  vpc_id      = var.vpc_id

  # Outbound: reach master on 9000
  egress {
    from_port   = 9000
    to_port     = 9000
    protocol    = "tcp"
    cidr_blocks = ["0.0.0.0/0"]
    description = "Worker to master coordination"
  }

  # Outbound: HTTPS to target + ECR/CloudWatch
  egress {
    from_port   = 443
    to_port     = 443
    protocol    = "tcp"
    cidr_blocks = ["0.0.0.0/0"]
    description = "HTTPS outbound (target URL, ECR, CloudWatch)"
  }

  egress {
    from_port   = 80
    to_port     = 80
    protocol    = "tcp"
    cidr_blocks = ["0.0.0.0/0"]
    description = "HTTP outbound (target URL)"
  }

  egress {
    from_port   = 53
    to_port     = 53
    protocol    = "udp"
    cidr_blocks = ["0.0.0.0/0"]
    description = "DNS"
  }

  egress {
    from_port   = 53
    to_port     = 53
    protocol    = "tcp"
    cidr_blocks = ["0.0.0.0/0"]
    description = "DNS over TCP"
  }

  tags = { Name = "${var.name_prefix}-worker-sg" }

  lifecycle {
    create_before_destroy = true
  }
}

###############################################################################
# Master Task Definition
###############################################################################

locals {
  # Build the pywrkr master command dynamically
  master_base_cmd = compact([
    "--master",
    "--expect-workers", tostring(var.worker_count),
    "--bind", "0.0.0.0",
    "--port", "9000",
  ])

  # A scenario runs against target_url: a master always needs the URL argument.
  master_scenario_cmd = var.scenario_file != "" ? [
    "--scenario", var.scenario_file,
  ] : []

  master_duration_cmd = ["-d", tostring(var.test_duration)]

  # With users > 0 the pool is at least one connection per user. A smaller pool
  # makes users wait for a connection, and that wait is measured as latency.
  master_connections_cmd = ["-c", tostring(max(var.users, var.connections))]

  master_users_cmd = var.users > 0 ? [
    "-u", tostring(var.users),
  ] : []

  master_rate_cmd = var.rate > 0 ? [
    "--rate", tostring(var.rate),
  ] : []

  master_threshold_cmd = flatten([
    for th in var.thresholds : ["--threshold", th]
  ])

  master_tag_cmd = flatten([
    for k, v in var.tags : ["--tag", "${k}=${v}"]
  ])

  master_otel_cmd = var.otel_endpoint != "" ? [
    "--otel-endpoint", var.otel_endpoint,
  ] : []

  master_prom_cmd = var.prom_remote_write != "" ? [
    "--prom-remote-write", var.prom_remote_write,
  ] : []

  # Final pywrkr command args
  pywrkr_args = concat(
    local.master_base_cmd,
    local.master_duration_cmd,
    local.master_connections_cmd,
    local.master_users_cmd,
    local.master_rate_cmd,
    local.master_threshold_cmd,
    local.master_tag_cmd,
    local.master_otel_cmd,
    local.master_prom_cmd,
    local.master_scenario_cmd,
    [var.target_url],
  )

  # Wrapper script: emits CloudWatch JSON markers around pywrkr output.
  # Uses "$@" (POSIX positional parameters) so user-supplied args from the
  # `command` array are never interpreted by the shell — preventing injection
  # of shell metacharacters via target_url, thresholds, tags, etc.
  # Docker passes `command` items as $1, $2, … when entryPoint ends with "sh".
  master_shell_script = join("\n", [
    "pywrkr \"$@\" --json /tmp/results.json",
    "EXIT_CODE=$?",
    # Read by infra/jenkins/extract_results.py; keep it before the JSON markers.
    "echo \"---PYWRKR_EXIT_CODE=$EXIT_CODE---\"",
    "echo '---PYWRKR_JSON_START---'",
    "cat /tmp/results.json",
    # pywrkr writes JSON without a trailing newline.
    "echo",
    "echo '---PYWRKR_JSON_END---'",
    # Last, so that this line also says that the run is complete. Jenkins waits
    # for its own id: an earlier build's master can still finish in this log.
    "echo \"---PYWRKR_RUN_ID=$PYWRKR_RUN_ID---\"",
    "exit $EXIT_CODE",
  ])

  # Worker command: connect to master via Cloud Map DNS
  worker_command = [
    "--worker",
    "pywrkr-master.${var.cloudmap_namespace}:9000",
  ]

  image = var.container_image
}

resource "aws_ecs_task_definition" "master" {
  family                   = "${var.name_prefix}-master"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = var.master_cpu
  memory                   = var.master_memory
  execution_role_arn       = var.execution_role_arn
  task_role_arn            = var.task_role_arn

  container_definitions = jsonencode([{
    name       = "pywrkr-master"
    image      = local.image
    essential  = true
    entryPoint = ["sh", "-c", local.master_shell_script, "sh"]
    command    = local.pywrkr_args

    portMappings = [{
      containerPort = 9000
      protocol      = "tcp"
    }]

    environment = concat(
      [{ name = "PYWRKR_ROLE", value = "master" }],
      [{ name = "PYWRKR_RUN_ID", value = var.run_id }],
      # Not the secret: its SSM version, so changing the secret registers a
      # new task-definition revision and rolls running tasks onto it.
      [{ name = "PYWRKR_SECRET_VERSION", value = tostring(aws_ssm_parameter.worker_secret.version) }],
      # pywrkr refuses to connect to a non-public address, whatever DNS answers
      # at run time (#485). An IMAGE_TAG older than that fix ignores it.
      [{ name = "PYWRKR_DENY_PRIVATE_TARGETS", value = var.deny_private_targets ? "1" : "0" }],
      var.otel_endpoint != "" ? [{ name = "OTEL_EXPORTER_OTLP_ENDPOINT", value = var.otel_endpoint }] : [],
      var.prom_remote_write != "" ? [{ name = "PYWRKR_PROM_ENDPOINT", value = var.prom_remote_write }] : [],
    )

    secrets = [{ name = "PYWRKR_WORKER_SECRET", valueFrom = aws_ssm_parameter.worker_secret.arn }]

    logConfiguration = {
      logDriver = "awslogs"
      options = {
        "awslogs-group"         = var.master_log_group
        "awslogs-region"        = var.aws_region
        "awslogs-stream-prefix" = "master"
      }
    }
  }])
}

###############################################################################
# Worker Task Definition
###############################################################################

resource "aws_ecs_task_definition" "worker" {
  family                   = "${var.name_prefix}-worker"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = var.worker_cpu
  memory                   = var.worker_memory
  execution_role_arn       = var.execution_role_arn
  task_role_arn            = var.task_role_arn

  container_definitions = jsonencode([{
    name      = "pywrkr-worker"
    image     = local.image
    essential = true
    command   = local.worker_command

    environment = [
      { name = "PYWRKR_ROLE", value = "worker" },
      { name = "PYWRKR_SECRET_VERSION", value = tostring(aws_ssm_parameter.worker_secret.version) },
      { name = "PYWRKR_DENY_PRIVATE_TARGETS", value = var.deny_private_targets ? "1" : "0" },
    ]

    secrets = [{ name = "PYWRKR_WORKER_SECRET", valueFrom = aws_ssm_parameter.worker_secret.arn }]

    logConfiguration = {
      logDriver = "awslogs"
      options = {
        "awslogs-group"         = var.worker_log_group
        "awslogs-region"        = var.aws_region
        "awslogs-stream-prefix" = "worker"
      }
    }
  }])
}

###############################################################################
# ECS Services
###############################################################################

resource "aws_ecs_service" "master" {
  # The execution role must be able to read the secret before a task starts.
  depends_on = [time_sleep.worker_secret_policy_propagation]

  name            = "${var.name_prefix}-master"
  cluster         = var.cluster_id
  task_definition = aws_ecs_task_definition.master.arn
  desired_count   = 1
  launch_type     = "FARGATE"

  enable_execute_command = true

  network_configuration {
    subnets          = var.subnet_ids
    security_groups  = [aws_security_group.master.id]
    assign_public_ip = var.assign_public_ip
  }

  service_registries {
    registry_arn = aws_service_discovery_service.master.arn
  }

  # Allow re-deployment to update command/image
  force_new_deployment = true

  deployment_minimum_healthy_percent = 0
  deployment_maximum_percent         = 200
}

resource "aws_ecs_service" "worker" {
  name            = "${var.name_prefix}-worker"
  cluster         = var.cluster_id
  task_definition = aws_ecs_task_definition.worker.arn
  desired_count   = var.worker_count
  launch_type     = "FARGATE"

  enable_execute_command = true

  network_configuration {
    subnets          = var.subnet_ids
    security_groups  = [aws_security_group.worker.id]
    assign_public_ip = var.assign_public_ip
  }

  # Workers must start after master is registered in Cloud Map
  depends_on = [aws_ecs_service.master]

  deployment_minimum_healthy_percent = 0
  deployment_maximum_percent         = 200
}

###############################################################################
# Auto Scaling (optional — uncomment and add application-autoscaling
# permissions to your IAM user/role to enable)
###############################################################################

# resource "aws_appautoscaling_target" "worker" {
#   max_capacity       = var.worker_count * 3
#   min_capacity       = var.worker_count
#   resource_id        = "service/${split("/", var.cluster_id)[1]}/${aws_ecs_service.worker.name}"
#   scalable_dimension = "ecs:service:DesiredCount"
#   service_namespace  = "ecs"
# }
