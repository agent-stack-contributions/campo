# Preview one sandbox pull request on the host

Use this Python module to see what one Forgejo pull request (PR) would change on GitHub.
It needs no credentials. It runs no project code and makes no network calls. It doesn't
publish anything or verify reviews.

## Prepare the inputs

Use the [sandbox guide](sandbox.md) to export `main` and collect it on the host. Use the
bare repository from that collection. Its `main` points to the import and `candidate`
points to the sandbox tip. You don't need the old topic branch.

Work from a trusted Campo checkout. Choose a complete local copy of upstream and pin its
current commit. Git reads that commit, not files you edit or stage. Choose a new
destination in a private directory outside both inputs.

## Run the preview

Pass the full commit IDs as strings. Supply the Forgejo PR number, merge commit, head at
review, plain English title, GitHub issue number and source PR description. These values
come from you. The preview can't prove who reviewed a commit.

```python
from pathlib import Path

from control_plane.sandbox.publish_plan import Source, Target, preview

source = Source(42, merge_id, reviewed_head_id, "Show the backup size", 19, description)
target = Target(Path("upstream"), base_id, max_bytes=85_000)
result = preview(
    Path("review/project.git"), source, target, Path("private/preview.git")
)
print(result.hold or result.commit, result.paths, result.patch_bytes)
```

Keep the report private. It includes the source description and commit IDs. If `hold`
has a reason, stop. Check the inputs and resolve any conflict at the source. The preview
needs the standard Forgejo merge title with the PR number, source branch and
`into main`. It follows the first parent back to the import. It rejects sync proposals,
squash and fast-forward merges.

Git compares the merge with its first parent. The default limit of 85,000 bytes keeps
the patch small for review. It counts the whole `git diff --binary` patch, including
headers. A rename counts as a deletion and an addition. The preview rejects links and
submodules. A clean patch can still depend on changes from an earlier PR.

## Inspect the result

On success, inspect `result.title` and `result.body`. The preview removes a leading
internal ticket number and stops on release train labels. It uses the template from the
upstream commit. To avoid closing work by mistake, the whole source description must say
`Closes #19`, `Fixes #19` or `Resolves #19` for issue 19. Other text yields
`Part of #19`. Check the draft and fill in missing details.

Run `git -C private/preview.git show HEAD` to inspect the new commit. It has one parent:
the upstream base. Git uses a placeholder author. Check the content for private data.
The preview grants no permission to share it. Remove the scratch repository when you
finish.

## When a later edit conflicts with the merge

Git can hide a partial revert when it keeps a whole block from `main`. The host compares
line numbers at the merge. A later edit can replace one line with a new value. If it
deletes a line the PR added or restores text the PR removed, the host holds the change
for review. Review larger edits and binary changes by hand.
