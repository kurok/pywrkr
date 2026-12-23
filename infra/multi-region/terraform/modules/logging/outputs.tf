output "master_log_group_name" {
  description = "Master CloudWatch log group name"
  value       = aws_cloudwatch_log_group.master.name
}

output "worker_log_group_name" {
  description = "Worker CloudWatch log group name (shared by all worker services)"
  value       = aws_cloudwatch_log_group.worker.name
}
