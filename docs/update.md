# Update

Status: **experimental**. **There is no release yet**, so `avalon update` has nothing to install. Until then, run [the install script](install.md#install-again-or-update) again.

`avalon update` moves an installed Avalon to a newer release, checks it, and goes back if the check fails.

```sh
avalon update --check          # show newer releases and what changed; change nothing
avalon update                  # show the changes, ask, and update to the newest release
avalon update --to v0.2.0      # update to one release
avalon update --yes            # do not ask
```

Restart the services afterwards, so that they run the new code:

```sh
systemctl --user restart avalon-site.service                         # Linux
launchctl kickstart -k gui/$(id -u)/dev.avalon.site                  # macOS
```

The scheduler and the quota refresh start anew each time and need no restart.

## What happens

1. Avalon reads the list of releases of the public repository from `api.github.com`. This is one anonymous read. Drafts and pre-releases are left out.
2. It stops, and changes nothing, when another update is running, when the code folder has local changes or commits of its own, or when there is nothing newer.
3. It moves `<dir>/core` to the release.
4. It starts the new site on a free port and waits up to 30 seconds for an answer. The site you are using is not touched.
5. If that fails, it moves the code back and ends with exit code 1.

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
