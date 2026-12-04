# Network

Each environment has one VPC, made by `terraform/modules/network`.
Production is 10.10.0.0/16 and staging is 10.20.0.0/16.

| Group | Port | From |
| --- | --- | --- |
| web | 443 | anywhere |
| db | 5432 | the web group |
