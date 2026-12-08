output "prefix_list_id" {
  value       = aws_ec2_managed_prefix_list.global_accelerator.id
  description = "IPv4 customer-managed prefix list ID."
}

output "lambda_name" {
  value       = aws_lambda_function.reconciler.function_name
  description = "Lambda name for logs or a controlled manual invocation."
}

output "security_group_rule_ids" {
  value = {
    for group_id, rule in aws_vpc_security_group_ingress_rule.sftp :
    group_id => rule.security_group_rule_id
  }
  description = "Terraform-owned TCP/22 rule IDs keyed by security group ID."
}

output "dry_run" {
  value       = var.dry_run
  description = "Whether this deployment can modify prefix-list entries."
}

output "automatic_removal_enabled" {
  value       = var.automatic_removal_enabled
  description = "Whether guarded removal of withdrawn Lambda-owned CIDRs is enabled."
}
