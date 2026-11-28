# Open source workflow

Use native settings first. Reuse tools that have maintainers. Send fixes upstream. An
extension needs a documented missing boundary and tests that let maintainers remove it
when native support arrives. Don't copy whole platforms or claim their work as original.

Engineering owns reproductions, tests and maintenance. Architecture checks reuse and
interfaces. Security checks private data and access boundaries. Track work in Paperclip
and discuss decisions in Zulip. This repository creates no shadow org or scheduler.

The owner must approve a public release or an upstream patch. Keep new repositories,
packages, images and sites private until then. Public GitHub forks inherit public
visibility; stage patches in a private standalone repository. Workers have no
visibility-admin rights. A passed check doesn't grant publication.

Record each patch's base commit, payload hash, regression, review, upstream status and
removal condition. Use `git apply --check` against the exact base. Refuse fuzzy
application or unexplained rebases. Pin artifacts rather than floating branches. Use the
accepted upstream topic lock instead of keeping a second fork.

Inspect full Git history, artifacts, image layers, logs and fixtures before first
publication. Exclude real accounts, internal addresses, invoices, private source,
production receipts, transcripts, memories, keys and backups. Use example.org and RFC
5737 addresses in tests. Keep license notices and lists of dependencies. The project's
Apache-2.0 license doesn't grant rights to third-party harnesses, software or model
weights. Keep security reports private.
