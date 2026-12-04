# Shop infrastructure

Everything the web shop runs on. The shop has two environments, `staging` and
`production`. Staging holds no customer data.

| Directory | What it is |
| --- | --- |
| `terraform/modules` | Modules that both environments use |
| `terraform/envs` | One directory per environment |
| `puppet` | Base configuration of every node: time, SSH |
| `ansible` | The web tier: nginx in front of the shop |
| `scripts` | Jobs that run from cron on the nodes |
| `monitoring/alerts` | Prometheus alert rules. `severity: page` wakes somebody up |
| `docs` | Runbooks and notes |

A change is merged when the pipeline is green and a second person has read it.
Changes to `terraform/modules`, `puppet` and `ansible/roles` reach production.
