# Update a sandbox from its own merged work

Use this guide when a sandbox works on Campo itself and you want to run what its team
merged. You run `campo sandbox update` on the host. Nothing inside the sandbox can start
an update. For what the command prints and when it refuses, read
[Apply merged work](sandbox.md#apply-merged-work).

Nobody has recorded a run on a real host yet. Complete the
[rehearsal](#rehearse-on-a-throwaway-sandbox) before you update a sandbox you depend on.

## Before you start

- Set aside time to finish. After you update the Campo checkout, its newer host code
  manages the older sandbox until the update ends. Update the checkout and the sandbox
  in one sitting.
- Import the repository as `campo` and keep its Runner online. The update needs a
  passing `campo/check` on the exact commit. See
  [Opt a repository in to Forgejo Actions](sandbox.md#opt-a-repository-in-to-forgejo-actions).
- Let active tasks finish.
- Back up work you can't lose somewhere other than the VM's disk. The recovery snapshot
  and Paperclip's own backups are both on that disk.

## Run the update

1. Run the command from your Campo checkout:

   ```sh
   ./campo sandbox update work "$HOME/.config/campo/sandboxes/work.yml"
   ```

2. Read the commits, files, settings and backup age. Files marked `protected` can affect
   the host. The check result comes from inside the sandbox, so it doesn't replace your
   own reading of those files.
3. If the command refuses, use the table below. Otherwise, type the full commit ID.
4. Wait for `campo-work now runs`, followed by the commit ID. If your YAML file sets
   `revision`, change it to that commit. If you don't, the next `sandbox apply` goes
   back to the old one.
5. Run `./campo sandbox doctor work`. If you use a Runner, also run
   `./campo sandbox runner status work`.

## If the command refuses

A refusal leaves the sandbox on its current version.

| Reason                                                 | What to do                                                                                                                      |
| ------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------- |
| A protected file differs from your checkout            | Read it with the `git diff` command in the output. If you accept it, move your checkout to that commit and run the update again |
| Your checkout has uncommitted or untracked files       | Commit, move or remove them                                                                                                     |
| `campo/check` is missing or didn't pass                | Check the Runner, then fix the failure or run the check again on `main`                                                         |
| `main` lacks the running version or your checkout      | Sync your checkout to the sandbox. If the history was rewritten, find out why first                                             |
| Agents still have work, or you paused a required agent | Wait for the work to finish, or resume the agent in Paperclip                                                                   |
| An earlier update didn't finish                        | Run `./campo sandbox recover work`                                                                                              |

## If the update fails

Campo saves diagnostics, restores the snapshot and prints the version the sandbox is on.
The restore discards work written after the snapshot.

- If the output says the sandbox is on the previous version, read the diagnostics folder
  it names. Fix the cause, then run the update again.
- If the output says the update is incomplete, run `./campo sandbox recover work`. Check
  with `./campo sandbox status work` that no `Unfinished apply` line remains.
- If the output says that Campo removed the Runner VM or it didn't come back, run the
  `runner create` command it prints, after any `recover`.

## Rehearse on a throwaway sandbox

The rehearsal forces one failure, checks the restore, then applies the same commit
without interference. It needs a real host with KVM, because a worker container can't
test the snapshot, restart and restore. Don't use a sandbox you want to keep.

You need the [sandbox requirements](sandbox.md), a model the sandbox can use, and the
[Runner inputs](sandbox.md#start-the-runner-virtual-machine): the sealed disk, the
`forgejo-runner` binary, the image archive and both image IDs. The first update can also
start a temporary VM to build dependencies. Allow memory and disk for that VM beside the
sandbox and Runner VMs.

### Set up two versions

1. Update your Campo checkout to `main` and check that `git status --short` prints
   nothing. This is the version you update to. Keep the checkout there until the end.
2. Record the session, so that the output can go in the task:

   ```sh
   script -a "$HOME/campo-rehearsal.log"
   git rev-parse HEAD
   ```

   Don't run `sandbox credentials` in this terminal. The log would keep the passwords.

3. Copy `examples/sandbox/campo-development.yml` to
   `$HOME/.config/campo/sandboxes/rehearsal.yml`. Set the model for your host and add
   these lines. The revision is the merge that added the update command. Any later merge
   on `main` also works if it's older than your checkout.

   ```yaml
   revision: cf2f2a0c5e23f6828e08ffb93fa923f77605b765
   actions:
     repositories: [campo]
   ```

4. Create the sandbox on the old version, then import the new one:

   ```sh
   ./campo sandbox apply rehearsal "$HOME/.config/campo/sandboxes/rehearsal.yml"
   ./campo sandbox repo add rehearsal campo "$PWD" --ref HEAD
   ```

5. Start the Runner with your own files and image IDs. Keep the three files outside the
   Campo checkout, because `sandbox update` refuses a checkout with untracked files. The
   Runner runs `campo/check` once on the imported `main`. Wait for that check to pass in
   Forgejo.

   ```sh
   ./campo sandbox runner create rehearsal campo "$HOME/campo-cache/campo-test.qcow2" \
     --runner-binary "$HOME/campo-cache/forgejo-runner-13.2.0-linux-amd64" \
     --images "$HOME/campo-cache/runner-images.tar" \
     --check-image-id sha256:<check image ID> \
     --base-image-id sha256:<runner base image ID>
   ```

6. In Paperclip, create a task named `Rehearsal marker` and leave it unassigned. After
   the restore, it shows that the data survived.

### Force a failure

Stopping the upgrade process inside the VM makes the update fail after the snapshot. The
commit itself stays good, so you can use it again for the successful run.

1. In a second terminal, start this command. It waits for the upgrade process, which
   starts after the snapshot, lets it work for a minute, then stops it. Connection
   errors are normal while the VM restarts.

   ```sh
   export LIMA_HOME="${XDG_STATE_HOME:-$HOME/.local/state}/campo/vm"
   until pid=$(limactl shell --workdir=/tmp campo-rehearsal \
     pgrep -f '[c]ontrol_plane.sandbox.guest upgrade'); do sleep 5; done
   sleep 60
   limactl shell --workdir=/tmp campo-rehearsal kill $pid
   ```

2. In the first terminal, start the update. Type a wrong commit ID and check that the
   command prints `Nothing was changed`. Run it again and type the right ID.

   ```sh
   ./campo sandbox update rehearsal "$HOME/.config/campo/sandboxes/rehearsal.yml"
   ```

3. Check that the output includes `Update failed`, a diagnostics folder and
   `Restoring the previous sandbox`. It must then say that `campo-rehearsal` is on the
   previous version. If the update succeeded instead, the process ended before the
   minute was up. Destroy the sandbox and start again with a shorter `sleep`.
4. Check the restored sandbox:

   ```sh
   ./campo sandbox status rehearsal
   ./campo sandbox doctor rehearsal
   ```

   `Last applied revision` must be the old commit, with no `Unfinished apply` line. In
   Paperclip, `Rehearsal marker` must still be there.

The failed update also removes the Runner VM, and the output gives the command to create
it again. Skip that command here. The passing check is already in Forgejo, and the next
part tests whether a successful update brings the Runner back.

### Apply the same commit

1. Run the same `sandbox update` command again, without the second terminal. Type the
   commit ID.
2. Check that the output says `campo-rehearsal now runs` with the new commit.
3. Set `revision` in `rehearsal.yml` to that commit, then collect the results:

   ```sh
   ./campo sandbox status rehearsal
   ./campo sandbox doctor rehearsal
   ./campo sandbox runner status rehearsal
   ./campo sandbox update rehearsal "$HOME/.config/campo/sandboxes/rehearsal.yml"
   ```

   Both runners must be online. The last command must say that the sandbox already runs
   the commit, and must not ask for an ID.

### Record the result and clean up

Type `exit` to end the recording. Read the log for private names and addresses, then
attach it to the task with both commit IDs and any step that didn't match this guide.
The rehearsal passes if the forced failure and the successful update both matched.

```sh
./campo sandbox runner destroy rehearsal
./campo sandbox destroy rehearsal
git update-ref -d refs/campo/update/campo-rehearsal
```

Delete `rehearsal.yml` and the rehearsal's diagnostics folder when you no longer need
them. The dependency archive in `~/.local/state/campo/bundles` can stay. Other sandboxes
reuse it.
