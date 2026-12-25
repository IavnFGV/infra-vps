# cloud-init hotplug and Docker's veth interfaces

`scripts/011-setup-cloud-init-hotplug.sh` keeps cloud-init's network hotplug
away from Docker's `veth*` interfaces. It is part of the bootstrap sequence and
every infra deploy runs it.

## Why

On Hetzner cloud-init writes `/etc/udev/rules.d/90-cloud-init-hook-hotplug.rules`:
every new interface with a MAC starting with `86` (the provider's private
networks) goes to `cloud-init-hotplugd.service`. Docker gives its veth
interfaces random MACs, some start with `86` too. They are not in the provider's
metadata, so the service retries for a while and fails (2026-12-18, twice during
one deploy):

```text
RuntimeError: Failed to detect 86:cb:1f:1e:55:6e in updated metadata
```

The containers are not affected; the failed unit is noise that hides real ones.
Upstream still uses the wide filter: the fix
[canonical/cloud-init#6935](https://github.com/canonical/cloud-init/pull/6935)
was closed without a merge (checked 2026-12-25).

## What the script does

On 2026-12-18 `KERNEL!="veth*"` was added to cloud-init's file by hand. The file
belongs to cloud-init: its module `install_hotplug` writes it again for a new
instance id (server restored from a snapshot, `cloud-init clean`), and the edit
is gone. So the script never edits it and adds a file of its own, read after it:
`/etc/udev/rules.d/91-infra-vps-cloud-init-veth.rules`. For a new `veth*` with a
MAC `86:*` it replaces the commands queued so far (the hook) with `true`. Works
the same with the original and the hand-edited file.

- Real network cards never match `veth*`: their hotplug works as before.
- `RUN=` drops everything queued by files before `91-` for these interfaces. In
  stock Ubuntu 26.04 that is only the hook; systemd's sysctl for a new
  interface is in `99-systemd.rules` and stays.
- Other virtual interfaces with a random `86:*` MAC (e.g. a new Docker bridge
  `br-*`) are not covered.
- cloud-init's file absent or its rule changed: nothing is done, a line in the
  deploy log says so. Look at the new rule: if it no longer catches veth, remove
  the script, its deploy step and the `91-` file.
- udev rejects the rule or cannot reload: the previous state is kept and the
  deploy fails.

## Commands

```bash
cat /etc/udev/rules.d/9[01]-*.rules
systemctl is-failed cloud-init-hotplugd.service   # "inactive" is normal: it runs on demand
journalctl -u cloud-init-hotplugd.service --since "-1h"
sudo systemctl reset-failed cloud-init-hotplugd.service   # clear an old failure

# Undo (the next deploy installs it again unless the step is removed):
sudo rm /etc/udev/rules.d/91-infra-vps-cloud-init-veth.rules
sudo udevadm control --reload
```
