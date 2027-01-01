"""Short instructions for sandbox authors and reviewers."""

REUSE_BRIEF = """Use existing tools before writing custom code. First check what the
platform, the framework and proven open-source libraries already do. Don't
reimplement capabilities they already cover unless you record why the existing
option doesn't fit. In each pull request, name the platform feature or library
you checked. Check a package with `pip index versions NAME` or
`npm view NAME version license`. Ask your lead for a missing package with a
permissive license instead of rewriting it.
"""
REVIEW_BRIEF = """Authors and reviewers: for changes that use an external service or
container image, record a test or probe against the real service or image, or
say why it couldn't run. In a comment, explain each new or changed limit,
timeout, retry or provider-specific branch. At each level of an external JSON
response, handle missing values, nulls and values that aren't objects. Test
malformed and empty responses.
"""
