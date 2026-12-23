output "cluster_name" {
  description = "Name for `aws eks update-kubeconfig`."
  value       = aws_eks_cluster.main.name
}

output "image_repository" {
  description = "Value for the chart's image.repository."
  value       = aws_ecr_repository.app.repository_url
}

output "image_push_role_arn" {
  description = "Role that GitHub Actions assumes to push images."
  value       = aws_iam_role.image_push.arn
}
