# -----------------------------------------------------------------------------
# Command construction — mirrors the single-region module
# A constant sh -c wrapper captures JSON results with markers for log parsing;
# the pywrkr arguments reach it as argv ("$@"), never as shell text.
# -----------------------------------------------------------------------------

locals {
  # With users > 0 the pool is at least one connection per user. A smaller pool
  # makes users wait for a connection, and that wait is measured as latency.
  connections_cmd = ["-c", tostring(max(var.users, var.connections))]
  base_cmd        = ["--master", "--expect-workers", tostring(var.worker_count), "--bind", "0.0.0.0", "--port", tostring(var.coordination_port)]
  duration_cmd    = ["-d", tostring(var.test_duration)]
  users_cmd       = var.users > 0 ? ["-u", tostring(var.users)] : []
  rate_cmd        = var.rate > 0 ? ["--rate", tostring(var.rate)] : []
  threshold_cmd   = flatten([for th in var.thresholds : ["--threshold", th]])
  tag_cmd         = flatten([for k, v in var.pywrkr_tags : ["--tag", "${k}=${v}"]])
  otel_cmd        = var.otel_endpoint != "" ? ["--otel-endpoint", var.otel_endpoint] : []
  prom_cmd        = var.prom_remote_write != "" ? ["--prom-remote-write", var.prom_remote_write] : []
  scenario_cmd    = var.scenario_file != "" ? ["--scenario", var.scenario_file] : []
  # Also with a scenario: a master always needs the URL argument.
  url_cmd = [var.target_url]

  pywrkr_args = concat(
    local.base_cmd,
    local.duration_cmd,
    local.connections_cmd,
    local.users_cmd,
    local.rate_cmd,
    local.threshold_cmd,
    local.tag_cmd,
    local.otel_cmd,
    local.prom_cmd,
    local.scenario_cmd,
    local.url_cmd,
  )

  # Wrapper script: emits CloudWatch JSON markers around pywrkr output.
  # Uses "$@" (POSIX positional parameters) so values from the `command` array
  # are never parsed by the shell, whatever they contain. The script is a
  # constant: never put a var. or local. reference in it.
  # Docker passes `command` items as $1, $2, ... when entryPoint ends with "sh".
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
}

# -----------------------------------------------------------------------------
# Task Definition
# -----------------------------------------------------------------------------

resource "aws_ecs_task_definition" "master" {
  family                   = "${var.name_prefix}-master"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = var.cpu
  memory                   = var.memory
  execution_role_arn       = var.execution_role_arn
  task_role_arn            = var.task_role_arn

  container_definitions = jsonencode([
    {
      # ECS tracks the essential container. The coordination port closes once
      # all workers join, while the master is still collecting their results.
      name       = "pywrkr-master"
      image      = var.image
      essential  = true
      entryPoint = ["sh", "-c", local.master_shell_script, "sh"]
      command    = local.pywrkr_args

      portMappings = [
        {
          containerPort = var.coordination_port
          protocol      = "tcp"
        }
      ]

      logConfiguration = {
        logDriver = "awslogs"
        options = {
          "awslogs-group"         = var.log_group_name
          "awslogs-region"        = var.aws_region
          "awslogs-stream-prefix" = "master"
        }
      }

      secrets = [{ name = "PYWRKR_WORKER_SECRET", valueFrom = var.worker_secret_arn }]

      environment = concat(
        [{ name = "PYWRKR_ROLE", value = "master" }],
        [{ name = "PYWRKR_RUN_ID", value = var.run_id }],
        # Not the secret: its SSM version, so a secret change rolls the tasks.
        [{ name = "PYWRKR_SECRET_VERSION", value = tostring(var.worker_secret_version) }],
        # Refuse non-public target addresses at connect time (#485, #484).
        [{ name = "PYWRKR_DENY_PRIVATE_TARGETS", value = var.deny_private_targets ? "1" : "0" }],
        var.otel_endpoint != "" ? [{ name = "OTEL_EXPORTER_OTLP_ENDPOINT", value = var.otel_endpoint }] : [],
        var.prom_remote_write != "" ? [{ name = "PYWRKR_PROM_ENDPOINT", value = var.prom_remote_write }] : [],
      )
    }
  ])

  tags = merge(var.tags, {
    Name = "${var.name_prefix}-master-task"
    Role = "master"
  })
}

# -----------------------------------------------------------------------------
# Cloud Map Service Registration
# -----------------------------------------------------------------------------

resource "aws_service_discovery_service" "master" {
  name = "pywrkr-master"

  dns_config {
    namespace_id = var.namespace_id

    dns_records {
      ttl  = 10
      type = "A"
    }

    routing_policy = "MULTIVALUE"
  }

  health_check_custom_config {
    failure_threshold = 1
  }

  tags = merge(var.tags, {
    Name = "${var.name_prefix}-master-discovery"
  })
}

# -----------------------------------------------------------------------------
# ECS Service
# -----------------------------------------------------------------------------

resource "aws_ecs_service" "master" {
  name            = "${var.name_prefix}-master"
  cluster         = var.cluster_id
  task_definition = aws_ecs_task_definition.master.arn
  desired_count   = 1
  launch_type     = "FARGATE"

  deployment_minimum_healthy_percent = 0
  deployment_maximum_percent         = 100
  enable_execute_command             = true

  network_configuration {
    subnets          = [var.subnet_id]
    security_groups  = [var.security_group_id]
    assign_public_ip = var.assign_public_ip
  }

  service_registries {
    registry_arn = aws_service_discovery_service.master.arn
  }

  tags = merge(var.tags, {
    Name = "${var.name_prefix}-master-service"
    Role = "master"
  })
}
