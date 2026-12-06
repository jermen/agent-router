Output of Terraform 1.9.8 (`hashicorp/terraform:1.9.8`, no network, only the
built-in `terraform_data` resource), written by `terraform show -json`:

- `state-empty.json`, `state-applied.json`: the same command without a plan file, on a state;
- `plan-create.json`, `plan-no-change.json`, `plan-replace.json`, `plan-destroy.json`: plans;
- `plan-sensitive-output.json`: a plan whose output `label` is marked `sensitive = true`; its
  value `web-tier` is in the file in clear text beside the mark.

The files are kept byte for byte as Terraform wrote them.
