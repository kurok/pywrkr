# -----------------------------------------------------------------------------
# Global configuration
# -----------------------------------------------------------------------------

variable "project_name" {
  description = "Project name used in resource naming"
  type        = string
  default     = "pywrkr"
}

variable "environment" {
  description = "Environment name (e.g., loadtest, staging, prod)"
  type        = string
  default     = "loadtest"

  validation {
    # Part of every resource name, the SSM parameter path and the state key.
    condition     = can(regex("^[a-z0-9][a-z0-9-]{0,30}$", var.environment))
    error_message = "environment must be lower-case letters, digits and '-' (at most 31 characters)."
  }
}

variable "home_region" {
  description = "Home AWS region for ECR repository and default provider"
  type        = string
  default     = "us-east-1"
}

# -----------------------------------------------------------------------------
# Regional configuration
# -----------------------------------------------------------------------------

variable "regions" {
  description = "Map of AWS region name to region-specific configuration"
  type = map(object({
    enabled       = bool
    vpc_cidr      = string
    az_count      = optional(number, 2)
    worker_count  = optional(number, 3)
    master_cpu    = optional(number, 1024)
    master_memory = optional(number, 2048)
    worker_cpu    = optional(number, 1024)
    worker_memory = optional(number, 2048)
  }))

  validation {
    condition = alltrue([
      for region, config in var.regions :
      config.worker_count >= 1 && config.worker_count <= var.max_workers_per_region
    ])
    error_message = "worker_count must be between 1 and max_workers_per_region for each region."
  }

  validation {
    condition = alltrue([
      for region, config in var.regions :
      config.worker_count <= config.az_count * 2 if config.enabled
    ])
    error_message = "worker_count must not exceed 2 * az_count per region (max 2 workers per AZ)."
  }

  validation {
    condition = length(distinct([
      for region, config in var.regions : config.vpc_cidr if config.enabled
      ])) == length([
      for region, config in var.regions : config.vpc_cidr if config.enabled
    ])
    error_message = "VPC CIDRs must be unique across enabled regions to avoid conflicts."
  }
}

# -----------------------------------------------------------------------------
# Networking
# -----------------------------------------------------------------------------

variable "egress_mode" {
  description = "Egress strategy: 'nat_eip' for stable source IPs via NAT/EIP, 'public_ip' for ephemeral public IPs"
  type        = string
  default     = "nat_eip"

  validation {
    condition     = contains(["nat_eip", "public_ip"], var.egress_mode)
    error_message = "egress_mode must be 'nat_eip' or 'public_ip'."
  }
}

variable "enable_flow_logs" {
  description = "Enable VPC Flow Logs to CloudWatch"
  type        = bool
  default     = false
}

variable "flow_log_retention_days" {
  description = "Retention period for VPC Flow Log group in days"
  type        = number
  default     = 7
}

# -----------------------------------------------------------------------------
# Test configuration
# -----------------------------------------------------------------------------

variable "target_url" {
  description = "URL to benchmark (e.g., https://api.example.com)"
  type        = string

  validation {
    condition     = can(regex("^https?://[^[:space:][:cntrl:]]+$", var.target_url))
    error_message = "target_url must be an http:// or https:// URL without spaces."
  }
}

variable "test_duration" {
  description = "Test duration in seconds, passed to pywrkr -d flag as a float"
  type        = number
  default     = 60

  validation {
    condition     = var.test_duration > 0 && var.test_duration <= var.max_duration_seconds
    error_message = "test_duration must be greater than 0 and at most max_duration_seconds."
  }
}

variable "users" {
  description = "Number of virtual users per worker (0 = connection-based mode)"
  type        = number
  default     = 0
}

variable "connections" {
  description = "Number of concurrent connections per worker"
  type        = number
  default     = 10
}

variable "rate" {
  description = "Total requests per second per region, shared by workers (0 = unlimited)"
  type        = number
  default     = 0

  # The master command adds --rate only for a positive value, so a negative one
  # would run without any limit.
  validation {
    condition     = var.rate >= 0
    error_message = "rate must be 0 (unlimited) or a positive number of requests per second."
  }
}

variable "thresholds" {
  description = "List of threshold expressions (e.g., ['p95 < 500ms', 'error_rate < 5%'])"
  type        = list(string)
  default     = []

  validation {
    condition     = alltrue([for t in var.thresholds : can(regex("^[^-[:cntrl:]][^[:cntrl:]]*$", t))])
    error_message = "each threshold must be one line and must not start with '-'."
  }
}

variable "scenario_file" {
  description = "Path to scenario JSON file inside the container (e.g., '/scenarios/api-flow.json')"
  type        = string
  default     = ""

  validation {
    condition     = var.scenario_file == "" || (can(regex("^/[A-Za-z0-9._/-]+$", var.scenario_file)) && !strcontains(var.scenario_file, ".."))
    error_message = "scenario_file must be an absolute path made of letters, digits, '.', '_', '/' and '-'."
  }
}

variable "tags" {
  description = "Additional tags to pass to pywrkr via --tag key=value"
  type        = map(string)
  default     = {}
}

# -----------------------------------------------------------------------------
# Container image
# -----------------------------------------------------------------------------

variable "image_tag" {
  description = "Docker image tag to deploy"
  type        = string
  default     = "latest"
}

# -----------------------------------------------------------------------------
# Observability
# -----------------------------------------------------------------------------

variable "otel_endpoint" {
  description = "OpenTelemetry collector HTTP endpoint (e.g., https://otel.example.com:4318)"
  type        = string
  default     = ""

  validation {
    condition     = var.otel_endpoint == "" || can(regex("^https?://[^[:space:][:cntrl:]]+$", var.otel_endpoint))
    error_message = "otel_endpoint must be empty or an http(s):// URL without spaces."
  }
}

variable "prom_remote_write" {
  description = "Prometheus Pushgateway URL for metrics export"
  type        = string
  default     = ""

  validation {
    condition     = var.prom_remote_write == "" || can(regex("^https?://[^[:space:][:cntrl:]]+$", var.prom_remote_write))
    error_message = "prom_remote_write must be empty or an http(s):// URL without spaces."
  }
}

variable "log_retention_days" {
  description = "CloudWatch Log group retention in days"
  type        = number
  default     = 7
}

# -----------------------------------------------------------------------------
# Safety controls
# -----------------------------------------------------------------------------

variable "confirm_production" {
  description = "Must be 'yes' to target non-internal URLs. Safety gate to prevent accidental production load."
  type        = string
  default     = "no"
}

variable "run_id" {
  description = "Identifier of this run. The master prints it in its log after the results, so a pipeline can tell its own run from an earlier one. The Jenkins pipelines set a new one for each build."
  type        = string
  default     = ""

  validation {
    condition     = can(regex("^[A-Za-z0-9_-]*$", var.run_id))
    error_message = "run_id may hold only letters, digits, '_' and '-'."
  }
}

variable "deny_private_targets" {
  description = "Make the master and worker tasks refuse to connect to non-public addresses (PYWRKR_DENY_PRIVATE_TARGETS), whatever DNS answers when the task runs. Jenkins sets false only when the TARGET_URL host is in INTERNAL_TARGET_HOSTS. An IMAGE_TAG older than the release with this setting ignores it."
  type        = bool
  default     = true
}

variable "max_duration_seconds" {
  description = "Maximum allowed test duration in seconds. Safety cap."
  type        = number
  default     = 300
}

variable "max_workers_per_region" {
  description = "Maximum allowed workers per region. Safety cap."
  type        = number
  default     = 10
}

# -----------------------------------------------------------------------------
# Cloud Map
# -----------------------------------------------------------------------------

variable "cloudmap_namespace" {
  description = "Cloud Map private DNS namespace name"
  type        = string
  default     = "pywrkr.local"
}

variable "worker_secret" {
  description = <<-EOT
    No longer used (#315). The master/worker HMAC secret is now an SSM
    SecureString the operator creates out of band, one per region, so the
    plaintext is never in terraform state. See README.md, "Worker secret".
  EOT
  type        = string
  default     = null
  sensitive   = true

  validation {
    condition     = var.worker_secret == null
    error_message = "worker_secret is no longer read: create the SSM SecureString /<project>-<environment>-<region code>/pywrkr/worker-secret in each region instead (see infra/multi-region/README.md)."
  }
}
