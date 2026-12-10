# Configuration catalog and schemas

Declarative stack pins, extension metadata, and validation schemas shared by sandbox and
host deployments.

- [`catalog/`](catalog/): pinned component digests (`components.yml`), check-image pin
  (`check-image.yml`), Forgejo Runner pin (`forgejo-runner.yml`), extensions, and
  publication policy.
- [`schemas/`](schemas/): JSON schemas used to validate deployment inventories
  (`inventory.schema.json`).
