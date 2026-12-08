locals {
  ip_topic_arn = "arn:aws:sns:us-east-1:806199016981:AmazonIpSpaceChanged"
  namespace    = "SFTP/GAAllowlist"
  common_tags = merge(var.tags, {
    ManagedBy = "Terraform"
    Purpose   = "SFTP Global Accelerator IPv4 allowlist"
  })
  alarm_actions = var.alarm_topic_arn == null ? [] : [var.alarm_topic_arn]
}

# Lambda owns the entries. Terraform owns the list identity and capacity.
resource "aws_ec2_managed_prefix_list" "global_accelerator" {
  name           = var.name
  address_family = "IPv4"
  max_entries    = var.max_entries
  tags           = local.common_tags

  lifecycle {
    ignore_changes = [entry]
  }
}

# Prevent a valid but older feed from driving destructive reconciliation.
resource "aws_dynamodb_table" "publication_state" {
  name         = "${var.name}-publication-state"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "prefix_list_id"
  tags         = local.common_tags

  attribute {
    name = "prefix_list_id"
    type = "S"
  }

  point_in_time_recovery {
    enabled = true
  }
}

resource "aws_cloudwatch_log_group" "reconciler" {
  name              = "/aws/lambda/${var.name}"
  retention_in_days = 90
  tags              = local.common_tags
}

data "archive_file" "reconciler" {
  type        = "zip"
  output_path = "${path.module}/.terraform/${var.name}.zip"

  source {
    content  = file("${path.module}/../lambda/reconciler.py")
    filename = "reconciler.py"
  }
}

resource "aws_iam_role" "reconciler" {
  name = "${var.name}-lambda"
  tags = local.common_tags

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Action    = "sts:AssumeRole"
      Principal = { Service = "lambda.amazonaws.com" }
    }]
  })
}

resource "aws_iam_role_policy" "reconciler" {
  name = "reconcile-one-prefix-list"
  role = aws_iam_role.reconciler.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat([
      {
        Sid      = "DescribePrefixListsInDeploymentRegion"
        Effect   = "Allow"
        Action   = ["ec2:DescribeManagedPrefixLists"]
        Resource = "*"
        Condition = {
          StringEquals = { "ec2:Region" = var.region }
        }
      },
      {
        Sid      = "ReadOnePrefixList"
        Effect   = "Allow"
        Action   = ["ec2:GetManagedPrefixListEntries"]
        Resource = aws_ec2_managed_prefix_list.global_accelerator.arn
      },
      {
        Sid      = "ReadPublicationWatermark"
        Effect   = "Allow"
        Action   = ["dynamodb:GetItem"]
        Resource = aws_dynamodb_table.publication_state.arn
        Condition = {
          "ForAllValues:StringEquals" = {
            "dynamodb:LeadingKeys" = [aws_ec2_managed_prefix_list.global_accelerator.id]
          }
        }
      },
      {
        Sid      = "WriteFunctionLogs"
        Effect   = "Allow"
        Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
        Resource = "${aws_cloudwatch_log_group.reconciler.arn}:*"
      },
      {
        Sid      = "PublishAllowlistMetrics"
        Effect   = "Allow"
        Action   = ["cloudwatch:PutMetricData"]
        Resource = "*"
        Condition = {
          StringEquals = { "cloudwatch:namespace" = local.namespace }
        }
      }
      ], var.dry_run ? [] : [
      {
        Sid      = "UpdateOnePrefixList"
        Effect   = "Allow"
        Action   = ["ec2:ModifyManagedPrefixList"]
        Resource = aws_ec2_managed_prefix_list.global_accelerator.arn
      },
      {
        Sid      = "WritePublicationWatermark"
        Effect   = "Allow"
        Action   = ["dynamodb:PutItem"]
        Resource = aws_dynamodb_table.publication_state.arn
        Condition = {
          "ForAllValues:StringEquals" = {
            "dynamodb:LeadingKeys" = [aws_ec2_managed_prefix_list.global_accelerator.id]
          }
        }
      }
    ])
  })
}

resource "aws_lambda_function" "reconciler" {
  function_name = var.name
  description   = "Maintains the SFTP Global Accelerator IPv4 prefix list."
  role          = aws_iam_role.reconciler.arn
  runtime       = "python3.12"
  handler       = "reconciler.handler"

  filename         = data.archive_file.reconciler.output_path
  source_code_hash = data.archive_file.reconciler.output_base64sha256

  timeout                        = 180
  memory_size                    = 256
  reserved_concurrent_executions = 1
  tags                           = local.common_tags

  environment {
    variables = {
      PREFIX_LIST_ID            = aws_ec2_managed_prefix_list.global_accelerator.id
      IP_TOPIC_ARN              = local.ip_topic_arn
      DRY_RUN                   = tostring(var.dry_run)
      AUTOMATIC_REMOVAL_ENABLED = tostring(var.automatic_removal_enabled)
      MAX_REMOVAL_PERCENT       = tostring(var.max_removal_percent)
      MAX_REMOVALS_PER_RUN      = tostring(var.max_removals_per_run)
      STATE_TABLE               = aws_dynamodb_table.publication_state.name
    }
  }

  lifecycle {
    precondition {
      condition     = var.dry_run || var.alarm_topic_arn != null
      error_message = "Write mode requires a configured alarm_topic_arn; subscription delivery must be tested operationally."
    }
    precondition {
      condition     = !var.automatic_removal_enabled || (!var.dry_run && var.alarm_topic_arn != null)
      error_message = "Automatic removal requires write mode and a configured responder alarm topic."
    }
  }

  depends_on = [
    aws_cloudwatch_log_group.reconciler,
    aws_iam_role_policy.reconciler,
  ]
}

# The AWS-owned notification topic is in us-east-1. It wakes Lambda promptly;
# Lambda ignores notification payload data and downloads the current HTTPS feed.
resource "aws_lambda_permission" "ip_notifications" {
  count = var.enable_triggers ? 1 : 0

  statement_id  = "AllowAmazonIpSpaceChanged"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.reconciler.function_name
  principal     = var.regional_sns_principal ? "sns.${var.region}.amazonaws.com" : "sns.amazonaws.com"
  source_arn    = local.ip_topic_arn
}

resource "aws_sns_topic_subscription" "ip_notifications" {
  provider = aws.ip_notifications
  count    = var.enable_triggers ? 1 : 0

  topic_arn = local.ip_topic_arn
  protocol  = "lambda"
  endpoint  = aws_lambda_function.reconciler.arn

  depends_on = [aws_lambda_permission.ip_notifications]
}

# A daily check covers missed or delayed SNS delivery without another IAM role.
resource "aws_cloudwatch_event_rule" "daily" {
  name                = "${var.name}-daily"
  description         = "Daily fallback reconciliation for the SFTP IPv4 allowlist."
  schedule_expression = "cron(15 5 * * ? *)"
  state               = var.enable_triggers ? "ENABLED" : "DISABLED"
  tags                = local.common_tags
}

resource "aws_cloudwatch_event_target" "daily" {
  rule  = aws_cloudwatch_event_rule.daily.name
  arn   = aws_lambda_function.reconciler.arn
  input = jsonencode({ trigger = "daily-compliance" })
}

resource "aws_lambda_permission" "daily" {
  statement_id   = "AllowDailyComplianceRule"
  action         = "lambda:InvokeFunction"
  function_name  = aws_lambda_function.reconciler.function_name
  principal      = "events.amazonaws.com"
  source_arn     = aws_cloudwatch_event_rule.daily.arn
  source_account = var.account_id
}

# Add security groups only after the prefix list has been seeded and verified.
# Read the list only when an attachment is requested. The explicit approval flag
# remains the human gate; this data check prevents attaching an empty list.
data "aws_ec2_managed_prefix_list" "populated" {
  count = length(var.security_group_ids) > 0 ? 1 : 0
  id    = aws_ec2_managed_prefix_list.global_accelerator.id
}

resource "aws_vpc_security_group_ingress_rule" "sftp" {
  for_each = var.security_group_ids

  security_group_id = each.value
  prefix_list_id    = aws_ec2_managed_prefix_list.global_accelerator.id
  ip_protocol       = "tcp"
  from_port         = 22
  to_port           = 22
  description       = "SFTP from AWS Global Accelerator IPv4 ranges"

  tags = local.common_tags

  lifecycle {
    precondition {
      condition = (
        var.security_group_attachment_approved &&
        !var.dry_run &&
        length(data.aws_ec2_managed_prefix_list.populated[0].entries) > 0
      )
      error_message = "Security-group attachment requires write mode, a populated prefix list, and explicit approval after source-IP behavior is verified."
    }
  }
}

locals {
  custom_alarms = {
    drift = {
      metric     = "DriftCount"
      operator   = "GreaterThanThreshold"
      threshold  = 0
      period     = 300
      evaluation = 1
      missing    = "ignore"
    }
    capacity = {
      metric     = "CapacityUtilization"
      operator   = "GreaterThanOrEqualToThreshold"
      threshold  = var.capacity_alarm_percent
      period     = 300
      evaluation = 1
      missing    = "ignore"
    }
    heartbeat = {
      metric     = "DailyCheckCompleted"
      operator   = "LessThanThreshold"
      threshold  = 1
      period     = 3600
      evaluation = 26
      missing    = "breaching"
    }
    removal_blocked = {
      metric     = "RemovalBlocked"
      operator   = "GreaterThanThreshold"
      threshold  = 0
      period     = 300
      evaluation = 1
      missing    = "ignore"
    }
    removal_proposed = {
      metric     = "RemovalProposed"
      operator   = "GreaterThanThreshold"
      threshold  = 0
      period     = 300
      evaluation = 1
      missing    = "notBreaching"
    }
  }
}

resource "aws_cloudwatch_metric_alarm" "custom" {
  for_each = local.custom_alarms

  alarm_name          = "${var.name}-${each.key}"
  alarm_description   = "Monitors ${each.value.metric} for the SFTP IPv4 allowlist."
  namespace           = local.namespace
  metric_name         = each.value.metric
  dimensions          = { PrefixListId = aws_ec2_managed_prefix_list.global_accelerator.id }
  statistic           = "Maximum"
  period              = each.value.period
  evaluation_periods  = each.value.evaluation
  comparison_operator = each.value.operator
  threshold           = each.value.threshold
  treat_missing_data  = each.value.missing
  alarm_actions       = local.alarm_actions
  ok_actions          = local.alarm_actions
  actions_enabled     = each.key != "heartbeat" || var.enable_triggers
  tags                = local.common_tags
}

resource "aws_cloudwatch_metric_alarm" "lambda_errors" {
  alarm_name          = "${var.name}-lambda-errors"
  alarm_description   = "The IPv4 allowlist reconciler returned an error."
  namespace           = "AWS/Lambda"
  metric_name         = "Errors"
  dimensions          = { FunctionName = aws_lambda_function.reconciler.function_name }
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  comparison_operator = "GreaterThanThreshold"
  threshold           = 0
  treat_missing_data  = "notBreaching"
  alarm_actions       = local.alarm_actions
  ok_actions          = local.alarm_actions
  tags                = local.common_tags
}
