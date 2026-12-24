# Google Drive sync

This repo supports a simple push-only sync from the VPS to Google Drive.

The goal is convenience and repeatability:

- one local folder on the server
- one `rclone` remote
- one scheduled push to Google Drive through repo-managed cron tasks
- optional repo-managed scheduled tasks that copy host files into the sync root
- no live mount
- restore on a new node: `drive-sync-push --restore` (see "Moving to a new server")

## Scope

Current scope:

- local folder on the VPS is the source of truth
- files are pushed from the node to Google Drive
- restoring to a new node is a separate manual step

Out of scope for now:

- bidirectional sync
- pull sync from Google Drive
- using Google Drive as live application storage

## Recommended layout

Local layout on the VPS:

```text
/srv/drive-sync
/srv/drive-sync/infra-vps
/srv/drive-sync/infra-vps/keys
/srv/drive-sync/infra-vps/wireguard
/srv/drive-sync/infra-vps/exports
/srv/drive-sync/infra-vps/notes
/srv/drive-sync/services
```

Suggested remote layout on Google Drive:

```text
Server Files/
└── infra-vps/
    ├── infra-vps/
    └── services/
```

Example service layout:

```text
/srv/drive-sync/services/english-bot
/srv/drive-sync/services/english-bot/inbox
/srv/drive-sync/services/english-bot/exports
/srv/drive-sync/services/english-bot/backups
/srv/drive-sync/services/english-bot/files
```

## Rules

- Keep live databases on local disk only.
- Do not mount Google Drive into Docker as a production data disk.
- Let services write exports, archives, and backup files into
  `/srv/drive-sync/services/<service>/...`.
- Put infra files you want to keep in Google Drive under
  `/srv/drive-sync/infra-vps/...`.
- If a host file needs regular backup, add a small scheduled task in this repo
  that copies it into `/srv/drive-sync/...`.
- Local files are the source of truth. If a file is deleted locally, it will be
  deleted on Google Drive on the next sync.

## Bootstrap

Recommended entrypoint:

```bash
sudo bash /opt/infra-vps/scripts/setup-drive-sync-dialog.sh
```

This interactive wrapper asks a few simple questions, can open
`sudo rclone config` if needed, and then calls the bootstrap script for you.

Direct bootstrap is also available on a node where server setup, Docker, and
WireGuard are already finished:

```bash
sudo DRIVE_REMOTE=gdrive \
  DRIVE_PATH='server-files/infra-vps' \
  bash /opt/infra-vps/scripts/setup-drive-sync.sh
```

What the script does:

- installs `rclone` if needed
- creates `/srv/drive-sync`
- installs the sync helper at `/usr/local/bin/drive-sync-push`
- writes `/etc/drive-sync.env`
- writes cron metadata for the Google Drive push task
- installs repo-managed scheduled tasks when the `rclone` remote is ready

## rclone remote

The setup script expects an existing `rclone` remote name such as `gdrive`.

If the remote is not configured yet:

```bash
sudo rclone config
```

Create a Google Drive remote with the same name passed in `DRIVE_REMOTE`, then
run the setup script again.

Use `sudo` here because the sync helper runs as `root`, so it reads the root
`rclone` config.

## Operations

Run a sync immediately:

```bash
sudo /usr/local/bin/drive-sync-push
```

Check generated cron entries:

```bash
cat /etc/cron.d/infra-vps-scheduled-tasks
```

Check the latest sync logs:

```bash
tail -n 100 /var/log/infra-vps-scheduled-tasks/drive-sync-push-to-google.log
```

Edit the sync settings:

```bash
sudoedit /etc/drive-sync.env
sudo systemctl daemon-reload
```

## Moving to a new server

`rclone sync` makes Google Drive equal to the local folder, so pushing from an
empty `/srv/drive-sync` would delete every backup. Google Drive therefore holds
`.drive-sync-owner` with the id of the only server that may push. On a new server
the scheduled push fails with a message until you do this:

```bash
sudo drive-sync-push --restore   # Google Drive -> /srv/drive-sync, deletes nothing
# restore the services from /srv/drive-sync/services/...
sudo drive-sync-push --claim     # from now on this server pushes, the old one stops
```

A push that is still running makes the next one skip (`flock`).

## Repo-managed scheduled tasks

Host-level backup copy tasks can live in `scheduled-tasks/` in this repo.

Install the current scheduled tasks set:

```bash
sudo bash /opt/infra-vps/scripts/004-install-scheduled-tasks.sh
```

How it works:

- the installer adds one cron sync entry
- that sync entry runs every minute
- it scans `scheduled-tasks/` in this repo
- it generates `/etc/cron.d/infra-vps-scheduled-tasks`
- enabled tasks then run according to their own cron expressions

Task format:

- `scheduled-tasks/<task>.sh`
- `scheduled-tasks/<task>.env`

Example metadata file:

```bash
ENABLED=true
CRON_EXPR="*/15 * * * *"
```

Current example task:

- `scheduled-tasks/drive-sync-push-to-google.sh`
- `scheduled-tasks/drive-sync-push-to-google.env`
- `scheduled-tasks/backup-wireguard-to-drive-sync.sh`
- `scheduled-tasks/backup-wireguard-to-drive-sync.env`
- `scheduled-tasks/backup-master-key-to-drive-sync.sh`
- `scheduled-tasks/backup-master-key-to-drive-sync.env`

This task copies:

- `/etc/wireguard/wg0.conf`
- `/etc/wireguard/clients/*.conf`
- `/opt/infra-secrets/master.key`

into:

- `/srv/drive-sync/infra-vps/wireguard/`
- `/srv/drive-sync/infra-vps/keys/master.key`

Then the scheduled `drive-sync-push-to-google` task pushes those copied files
to Google Drive.

## Docker example

Example bind mount for a service that writes export files:

```yaml
services:
  english-bot:
    image: your-image
    volumes:
      - /srv/drive-sync/services/english-bot/files:/app/files
      - /srv/drive-sync/services/english-bot/backups:/app/backups
```

The container writes to local disk. `rclone` pushes those files to Google Drive
later.

## Infra examples

Example files you may choose to keep in Google Drive for convenience:

```bash
cp /opt/infra-secrets/master.key /srv/drive-sync/infra-vps/keys/master.key
cp /etc/wireguard/clients/alice.conf /srv/drive-sync/infra-vps/wireguard/alice.conf
```

For this repo's intended simple workflow, those files are treated as deliberate
convenience copies.
