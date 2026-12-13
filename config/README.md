# Configuration catalog and schemas

Declarative stack pins, extension metadata, and validation schemas shared by sandbox and
host deployments.

- [`catalog/`](catalog/): pinned component digests (`components.yml`), check-image pin
  (`check-image.yml`), Forgejo Runner pin (`forgejo-runner.yml`), extensions, and
  publication policy.
- [`schemas/`](schemas/): JSON schemas for deployment inventories
  (`inventory.schema.json`) and the sandbox `project_tools` section
  (`project-tools.schema.json`).
