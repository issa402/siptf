variable "account_id" {
  type        = string
  description = "Twelve-digit Shared File Services AWS account ID."

  validation {
    condition     = can(regex("^[0-9]{12}$", var.account_id))
    error_message = "account_id must contain exactly 12 digits."
  }
}

variable "region" {
  type        = string
  description = "AWS Region containing the SFTP security groups."

  validation {
    condition = (
      can(regex("^[a-z]{2}-[a-z]+-[0-9]$", var.region)) &&
      !startswith(var.region, "cn-")
    )
    error_message = "region must be a commercial AWS Region name."
  }
}

variable "name" {
  type        = string
  description = "Name shared by the prefix list, Lambda, and monitoring resources."
  default     = "sftp-global-accelerator-ipv4"

  validation {
    condition     = can(regex("^[a-z0-9][a-z0-9-]{2,39}$", var.name))
    error_message = "name must be 3-40 lowercase letters, digits, or hyphens."
  }
}

variable "max_entries" {
  type        = number
  description = "Maximum prefix-list capacity. This full number counts against every referencing security group's rule quota."

  validation {
    condition     = var.max_entries >= 1 && var.max_entries <= 1000 && floor(var.max_entries) == var.max_entries
    error_message = "max_entries must be a whole number from 1 through 1000."
  }
}

variable "dry_run" {
  type        = bool
  description = "When true, Lambda reports drift but receives no EC2 write permission."
  default     = true
}

variable "automatic_removal_enabled" {
  type        = bool
  description = "Explicitly allow Lambda to remove Lambda-owned CIDRs that are absent from the validated current AWS publication."
  default     = false
}

variable "max_removal_percent" {
  type        = number
  description = "Maximum removals as a percentage of the desired publication size; this stable denominator prevents retry bypass."
  default     = 10

  validation {
    condition     = var.max_removal_percent >= 0 && var.max_removal_percent <= 10 && floor(var.max_removal_percent) == var.max_removal_percent
    error_message = "max_removal_percent must be a whole percentage from 0 through 10."
  }
}

variable "max_removals_per_run" {
  type        = number
  description = "Absolute maximum number of CIDRs that one invocation may remove automatically."
  default     = 10

  validation {
    condition     = var.max_removals_per_run >= 0 && var.max_removals_per_run <= 1000 && floor(var.max_removals_per_run) == var.max_removals_per_run
    error_message = "max_removals_per_run must be a whole number from 0 through 1,000."
  }
}

variable "security_group_ids" {
  type        = set(string)
  description = "Existing security groups that receive one inbound TCP/22 rule referencing the populated prefix list."
  default     = []

  validation {
    condition     = alltrue([for id in var.security_group_ids : can(regex("^sg-[0-9a-f]{8}([0-9a-f]{9})?$", id))])
    error_message = "Every security_group_ids value must be an EC2 security group ID."
  }
}

variable "security_group_attachment_approved" {
  type        = bool
  description = "Explicit gate set true only after source-IP behavior, feed coverage, quotas, and a populated prefix list are verified."
  default     = false
}

variable "alarm_topic_arn" {
  type        = string
  description = "Optional existing regional SNS topic for alarm and recovery notifications."
  default     = null
  nullable    = true

  validation {
    condition = (
      var.alarm_topic_arn == null ||
      startswith(var.alarm_topic_arn, "arn:aws:sns:${var.region}:${var.account_id}:")
    )
    error_message = "alarm_topic_arn must belong to the deployment account and Region."
  }
}

variable "capacity_alarm_percent" {
  type        = number
  description = "Alarm when the exact mirrored prefix-list population reaches this percentage."
  default     = 85

  validation {
    condition     = var.capacity_alarm_percent > 0 && var.capacity_alarm_percent <= 100
    error_message = "capacity_alarm_percent must be greater than 0 and at most 100."
  }
}

variable "enable_triggers" {
  type        = bool
  description = "Enable the AWS IP-change subscription and daily fallback check."
  default     = false
}

variable "regional_sns_principal" {
  type        = bool
  description = "Use the regional SNS service principal when Lambda is deployed in an opt-in Region."
  default     = false
}

variable "tags" {
  type        = map(string)
  description = "Additional tags for regional resources."
  default     = {}
}
