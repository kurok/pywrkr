output "ecr_repository_url" {
  description = "ECR repository URL in the home region"
  value       = aws_ecr_repository.pywrkr.repository_url
}
