output "service_names" {
  description = "List of worker ECS service names"
  value       = aws_ecs_service.worker[*].name
}
