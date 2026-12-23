output "master_log_group_name" {
  value = aws_cloudwatch_log_group.master.name
}

output "worker_log_group_name" {
  value = aws_cloudwatch_log_group.worker.name
}
