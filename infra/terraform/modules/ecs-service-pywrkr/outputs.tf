output "master_service_name" {
  value = aws_ecs_service.master.name
}

output "worker_service_name" {
  value = aws_ecs_service.worker.name
}

output "cloudmap_namespace_id" {
  value = aws_service_discovery_private_dns_namespace.main.id
}
