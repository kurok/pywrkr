output "service_name" {
  description = "Master ECS service name"
  value       = aws_ecs_service.master.name
}

output "dns_name" {
  description = "Master Cloud Map DNS name"
  value       = "pywrkr-master.${var.cloudmap_namespace}"
}
