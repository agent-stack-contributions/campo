# Qualification evidence

CycloneDX records the Python dependencies from the hash-locked requirements. The
inventory isn't a complete graph of system, Node or container dependencies. Those need
their own inventories and scans. It contains no private runtime state.

See the [installation and recovery notes](../docs/qualification.md) for scenarios that
have run and those that still need a full rehearsal. When recording a run, include its
source revision and keep failed, skipped and pending checks visible.

Use CycloneDX 7.2.1 to refresh the inventory after changing a lock file. For a Python
package, run this from the repository root:

```sh
cyclonedx-py requirements requirements.lock --pyproject pyproject.toml \
  --output-reproducible -o qualification/reports/python-dependencies.cdx.json
```

The project metadata supplies the package name and license. The reference stack has no
Python package metadata; omit `--pyproject pyproject.toml` there. Publication and
production use need the owner's approval.
