# Update

Status: **experimental**.

`avalon update` checks a newer release and then moves an installed Avalon to it. If the check fails, the old version stays.

```sh
avalon update --check          # show newer releases and what changed; change nothing
avalon update                  # show the changes, ask, and update to the newest release
avalon update --to v0.2.0      # update to one release
avalon update --yes            # do not ask
```

Restart the site afterwards, so that it runs the new code. `avalon update` prints the command for your system:

```sh
systemctl --user try-restart avalon-site.service                     # Linux
launchctl kickstart -k gui/$(id -u)/dev.avalon.site                  # macOS
```

The scheduler and the quota refresh start anew each time and need no restart.

## What happens

1. Avalon reads the list of releases of the public repository from `api.github.com`. This is one anonymous read. Drafts and pre-releases are left out.
2. It stops, and changes nothing, when another update is running, when the code folder has local changes or commits of its own, or when there is nothing newer.
3. It waits for the current scheduler round to end, and puts the release in a folder of its own inside `<dir>/core/.git`. No new round starts before step 5 is over. Jobs that are running go on.
4. It starts the new site from there on a free port and waits up to 30 seconds for an answer. The site you are using is not touched, and `http_proxy` is not used. If this fails, `<dir>/core` stays as it is and the exit code is 1.
5. It keeps a copy of every file that will change, and moves `<dir>/core` to the release. If you press Ctrl-C, close the terminal, or the disk is full, the copies go back. That needs almost no free space. If the disk is so full that a file cannot go back, `avalon update` says so in one line and keeps the copies: make room and run it again to finish.

If the update was killed (for example by a power cut), the next `avalon update` cleans up first. If it was killed in the middle of step 5, the copies go back: **changes you made since then in files that differ between the two versions are lost.** If the code was moved to another commit since then, for example by the install script, it stays there.

Update also says that it runs `avalon doctor`. At present that step is always skipped, with the line `doctor: not in this version, skipped`. Run `avalon doctor` yourself.

**A changed `scheduler.json` counts as a local change** and stops the update. Restore it first and put your changes back afterwards ([Scheduler](settings/scheduler.md)). Your files in `~/.config/avalon` are not touched.

## Automatic patch updates

Off by default. Nothing updates by itself.

```sh
avalon update --auto-patch on      # allow it; saved in ~/.config/avalon/update.json
avalon update --auto               # install a newer patch release, if allowed
```

`--auto` only goes from `0.1.0` to `0.1.1`, never from `0.1` to `0.2`. Avalon has no timer for it; add one yourself if you want it.

## Another repository

The repository is taken from the `origin` of `<dir>/core`, which must be on `github.com`. To use another one, set `AVALON_GITHUB_REPO=owner/name`.
