# Track B platform, one stack (the review allows one stack calling scripts through local-exec).
# terraform_data is built in, so no provider is downloaded. The cluster is created and deleted
# by k3d; everything inside it is installed by scripts/20-platform.sh and disappears with it.

terraform {
  required_version = ">= 1.6.0"
}

variable "cluster_name" {
  type    = string
  default = "trackb"
}

locals {
  root = abspath("${path.module}/..")
  # re-create the cluster when its definition or the pinned versions change
  cluster_hash = sha256(join("", [
    file("${local.root}/k3d/cluster.yaml"),
    file("${local.root}/versions.lock"),
  ]))
  # re-run the platform install when any platform input changes
  platform_hash = sha256(join("", concat(
    [for f in sort(fileset(local.root, "helm/*")) : filesha256("${local.root}/${f}")],
    [for f in sort(fileset(local.root, "manifests/**")) : filesha256("${local.root}/${f}")],
    [for f in sort(fileset(local.root, "scripts/2*.sh")) : filesha256("${local.root}/${f}")],
    [filesha256("${local.root}/versions.lock")],
  )))
}

resource "terraform_data" "cluster" {
  input            = { name = var.cluster_name, root = local.root }
  triggers_replace = [local.cluster_hash]

  provisioner "local-exec" {
    command     = "${self.input.root}/scripts/10-cluster-up.sh"
    environment = { CLUSTER = self.input.name }
  }

  provisioner "local-exec" {
    when    = destroy
    command = "k3d cluster delete ${self.input.name}"
  }
}

resource "terraform_data" "platform" {
  input            = { name = var.cluster_name, root = local.root }
  triggers_replace = [local.platform_hash, terraform_data.cluster.id]

  provisioner "local-exec" {
    command     = "${self.input.root}/scripts/20-platform.sh"
    environment = { CLUSTER = self.input.name }
  }
}

output "kube_context" {
  value = "k3d-${var.cluster_name}"
}
