# AWS EC2 deployment (`main-aws`)

Run one Python bot container and one private Telegram Bot API container on Ubuntu.
The EC2 overlay uses SQLite on EBS, even if an old `DATABASE_URL` is present in
`.env`. A fixed Compose project name keeps the same Bot API volume across updates.
The application remains a single transfer worker; a larger instance does not add
parallel transfers.

## 1. EC2 settings and SSH

Use Ubuntu Server **24.04 LTS, 64-bit x86**, a `t3.small` or `t3.medium`, and an
encrypted **30 GiB gp3** root volume. The setup script also supports Ubuntu 26.04
LTS if that is what you launched. Use On-Demand initially.

Enable a public IPv4 address in a subnet with an internet gateway route. Allow
inbound TCP **22 from your own IP only** and leave outbound traffic allowed so the
bot can reach Telegram, DNS, and package registries. No inbound 80, 443, or 8081
is required. Keep the File systems selection at None. No AWS access keys or
instance role are needed by this application.

On your Mac, replace the key path and `PUBLIC_IP`:

```sh
chmod 600 ~/Downloads/telegram-bot.pem
ssh -i ~/Downloads/telegram-bot.pem ubuntu@PUBLIC_IP
mkdir -p ~/telegram-bot
exit
```

The public IP can change after an EC2 stop/start. Check the EC2 console before
connecting again; a changing address does not affect Telegram polling.

## 2. Upload this branch and install Docker

From the project directory on your Mac, copy the deployment source, including
uncommitted changes. This selection excludes your local credentials and sessions:

```sh
scp -i ~/Downloads/telegram-bot.pem -r \
  Dockerfile compose.yaml pyproject.toml requirements.lock .dockerignore .env.example \
  telegram_downloader scripts deploy docs README.md \
  ubuntu@PUBLIC_IP:~/telegram-bot/
ssh -i ~/Downloads/telegram-bot.pem ubuntu@PUBLIC_IP
cd ~/telegram-bot
sudo bash scripts/ec2-setup.sh
```

Alternatively, after committing and pushing this branch, clone it into
`~/telegram-bot` on EC2 with `git clone --branch main-aws YOUR_REPOSITORY_URL
~/telegram-bot`, then run the setup script there. Install Git first if necessary.
Use one source-update method consistently.

The setup script installs Docker Engine, Buildx, and Compose from
[Docker's official Ubuntu apt repository](https://docs.docker.com/engine/install/ubuntu/)
and enables Docker at boot. It can be run again. It refuses conflicting distro
packages instead of removing an existing Docker installation. Run Compose through
the scripts with `sudo`; joining the Docker group is unnecessary.

## 3. Configure credentials and prepare the image

On EC2, from `~/telegram-bot`:

```sh
cp -n .env.example .env
chmod 600 .env
nano .env
```

Fill in `TELEGRAM_API_ID`, `TELEGRAM_API_HASH`, `BOT_TOKEN`, and
`ALLOWED_USER_IDS`. Use the same values as the old deployment. Leave `DATABASE_URL`
unset; EC2 stores the queue in `./data/jobs.sqlite3`. Leave `DATA_DIR` and
`BOT_API_BASE_URL` at the example defaults: Compose sets their container values.
Keep the 1 GiB disk reserve (`MIN_FREE_DISK_BYTES=1073741824`).

Build without starting a second bot:

```sh
sudo bash scripts/ec2.sh build bot
sudo bash scripts/ec2.sh run --rm --no-deps bot python -m telegram_downloader check
```

The check validates configuration without contacting Telegram. Do not use
`docker compose config` without `--quiet` when sharing output: it expands secrets.
Keep `.env`, `.pem` keys, and session/database files out of Git and images.

## 4. Move from Heroku (if it is currently running)

Finish or cancel all transfers, clones, and approval waiters on Heroku first.
**PostgreSQL jobs/history are not copied into SQLite.** Existing Telegram channels
and account memberships remain; pending work will not resume on EC2. Keep a backup
of the old database if you need its records.

Only one deployment may use the bot/account at a time. Heroku bundles its Bot API
inside the worker dyno, so a `heroku run` one-off dyno cannot log out that running
API server. This branch includes an opt-in shutdown hook for the actual worker:

1. Deploy the updated code to the existing Heroku app using its existing deployment
   method (the legacy `Dockerfile.heroku` and manifests are retained for this step).
2. On the machine with the Heroku CLI, enable the hook:

   ```sh
   heroku config:set HEROKU_LOGOUT_ON_STOP=1 --app YOUR_APP_NAME
   ```

   This restarts the worker. Wait for `Bot ready` in its logs.
3. Stop the old deployment:

   ```sh
   heroku ps:scale worker=0 --app YOUR_APP_NAME
   heroku logs --tail --app YOUR_APP_NAME
   ```

   Check for `Logged out of the old local Bot API`. The hook first stops the
   transfer worker, logs the bot out, then stops the bundled API. If logout fails
   or the dyno is forcibly killed, resolve the cutover before starting EC2.
4. Remove `HEROKU_LOGOUT_ON_STOP` while the worker remains scaled to zero. It is a
   one-time migration setting, not a routine restart setting:

   ```sh
   heroku config:unset HEROKU_LOGOUT_ON_STOP --app YOUR_APP_NAME
   ```

This follows [Telegram's local-server migration procedure](https://github.com/tdlib/telegram-bot-api#moving-a-bot-from-one-local-server-to-another).
Logging out the bot does not log out the shared user account. The logout route can
lose updates arriving during cutover; avoid submitting requests until EC2 is ready.
If the old deployment has never been started, skip this section.

For a bot previously using the hosted `api.telegram.org` endpoint instead, stop
that deployment and run this **once on EC2**, before starting the local API:

```sh
sudo bash scripts/ec2.sh run --rm --no-deps bot python -m telegram_downloader logout-cloud
```

Skip `logout-cloud` for a brand-new bot or one already using a local Bot API.

## 5. Log in and start on EC2

After the old deployment is stopped, choose one account-session method:

- Recommended: leave `TELEGRAM_SESSION` unset and log in interactively below.
  The session is saved to `./data/account.session` on EBS.
- Alternatively, privately put the existing Heroku `TELEGRAM_SESSION` value into
  EC2's `.env`. Skip interactive login; this retains the existing account session.

```sh
sudo bash scripts/ec2.sh run --rm --no-deps bot python -m telegram_downloader login
sudo bash scripts/ec2-deploy.sh
sudo bash scripts/ec2.sh logs -f --tail 100 bot
```

The login asks for the account phone number, verification code, and two-step
password in your SSH terminal. If using the exported session option, run only the
last two commands. The deploy script builds and validates configuration/session
presence before starting the containers. It does not prove that a saved session is
still authorized; confirm `Bot ready` in the logs.

Test `/start`, one text post, and one small file before trying a large file or clone.
`Ctrl-C` exits the log viewer; it does not stop the containers. Docker's
`unless-stopped` restart policy brings running containers back after a host reboot.
No separate systemd application unit or public website is needed.

## Updates, monitoring, and stopping

Upload the same source selection again, or use `git pull --ff-only` in your EC2
checkout after pushing changes to `main-aws`. Then, on EC2:

```sh
cd ~/telegram-bot
sudo bash scripts/ec2-deploy.sh
sudo bash scripts/ec2.sh logs --tail 100 bot
```

An update restarts the bot. Finish ordinary transfers first; interrupted ordinary
jobs need resubmission, while clone checkpoints and approval waiters survive on
SQLite. The deploy script does not pull a new Bot API image on every app update.
For a deliberate API upgrade, pin `BOT_API_IMAGE` to the tested image digest in
`.env`, pull it with `sudo bash scripts/ec2.sh pull bot-api`, then deploy.

```sh
sudo bash scripts/ec2.sh ps
sudo bash scripts/ec2.sh stats --no-stream
df -h /
sudo docker system df
```

The app removes temporary downloads, but the Bot API volume can retain cached
media. Monitor disk usage and enlarge EBS before it fills. The app's disk reserve
does not bound the Bot API cache. Docker logs rotate at 10 MB, three files per
container. Monitor AWS outbound transfer charges separately from instance costs.

Stop and resume without removing data:

```sh
sudo bash scripts/ec2.sh stop
sudo bash scripts/ec2-deploy.sh
```

Always use `scripts/ec2.sh` for this deployment; plain `docker compose` uses a
different project name and could start a competing bot or create another cache.
Do not run `down --volumes` or prune volumes containing your bot's state.

## Persistence, backup, and recovery

Both `./data` and Docker's named `telegram-downloader-ec2_bot-api-data` volume live
on the root EBS disk. They survive container replacement and EC2 stop/start.
Instance termination can delete the root EBS volume depending on its
Delete-on-termination setting; persistence is not a backup.

For a consistent backup, stop both services with `sudo bash scripts/ec2.sh stop`,
create an encrypted EBS snapshot of the root volume in the AWS console, and wait
for the snapshot to complete before resuming with `sudo bash scripts/ec2-deploy.sh`.
The snapshot includes source, `.env`, SQLite, the account session, and the Bot API
cache. Restrict snapshot access because it contains account credentials.

Restore the snapshot to a compatible Ubuntu x86 EC2 host, retain the project path
and Docker volume data, then use the same deployment script. Ensure the original
host is stopped before starting the restored bot. If Docker starts automatically
on the restored host, its restart policies may start the bot immediately.

For rollback to Heroku, stop the EC2 bot, log it out of the still-running EC2 API
with `sudo bash scripts/ec2.sh run --rm --no-deps bot python -m telegram_downloader logout-local`,
then stop `bot-api` before enabling the old worker. EC2 SQLite jobs are not copied
back into Heroku PostgreSQL.

## Investigating slow transfers

Send **`/speedtest`** (or `/speed`) to the bot while it is idle. It reports the
EC2 server's download speed, upload speed (Mbps and MB/s), and HTTP latency to
Cloudflare. The fixed HTTPS test uses a 10 MB download and 4 MB synthetic upload,
takes at most 45 seconds, and has a five-minute cooldown. New file transfers wait
until the test completes; tests are refused if a transfer is already running.
Existing allowlist/private-chat restrictions apply.

This tests EC2's HTTP connection to a public measurement server, not your phone's
connection or Telegram's throughput. A fast result alongside slow Telegram
transfers helps separate general connectivity from Telegram-specific behavior.
Latency uses three warm-connection HTTP samples rather than ICMP. Request overhead
and the small sample can understate a high-capacity link. The endpoints are the
ones used by [Cloudflare's speed-test client](https://github.com/cloudflare/speedtest).
Requests contain synthetic data only; no Telegram media, sessions, or credentials
are included. About 4 MB per test counts as outbound traffic.

The bot includes `cryptg`, the native accelerator
[recommended by Telethon](https://docs.telethon.dev/en/stable/basic/installation.html).
Startup logs report `Telegram encryption backend: cryptg`. It accelerates the
account's downloads and clone uploads; ordinary bot uploads use the separate Bot
API container. Progress-card network requests run in the background with at most
one pending edit, so they do not block each media chunk.

After a transfer completes, the bot logs separate `download completed` and
`upload completed` entries with bytes, elapsed seconds, and effective MiB/s. Clone
uploads use `clone-upload completed`. These timings include retry/rate-limit waits
and server processing; they are not raw network benchmarks. Source URLs, tokens,
and filenames are excluded from these timing logs.

While reproducing the slow transfer, collect:

```sh
sudo bash scripts/ec2.sh stats --no-stream
sudo bash scripts/ec2.sh logs --since 10m --tail 100 bot
```

High CPU usage can indicate encryption/processing limits; also check EC2 CPU credit
balance for a T3 instance. Low CPU with low throughput can reflect Telegram
limits, network latency, or sequential file requests. Instance burst bandwidth
does not guarantee Telegram transfer speed. Measure before changing instance size
or region. Two bot deployments using the same user account still share that
account's Telegram limits.

To apply a performance update, finish/cancel the current transfer, then run
`git pull --ff-only` and `sudo bash scripts/ec2-deploy.sh` in `~/telegram-bot`.
Rebuilding is required to install updated Python dependencies inside the image.

## Verification boundary

Verified locally on December 5, 2026:

- Application suite: 229 passed; 20 PostgreSQL cases skipped because no disposable
  PostgreSQL test database was configured.
- Ruff, shell syntax, and Git whitespace checks passed.
- Rendered EC2 Compose configuration verified private networking, persistent paths,
  the SQLite override, log rotation, restart policies, and a stable volume name.
- Simulated deployment verified that failed validation does not replace running
  containers, and that preflight validation avoids the running worker's file lock.
- The Ubuntu setup script rejected execution on macOS before making changes.
- Native `cryptg` encryption/decryption passed a local round-trip check. Tests
  cover slow progress edits, bounded background work, cancellation, rate limits,
  and transfer timing logs. Live EC2 throughput has not been benchmarked.
- `/speedtest` tests cover access restrictions, sample sizes, invalid responses,
  cooldown, concurrent transfers, and shutdown cleanup. A full 10 MB download /
  4 MB upload check succeeded against Cloudflare from the development machine;
  those measurements are not EC2 results.

Docker was not running locally, so image builds and container startup were not
tested. Real EC2 boot, Telegram login, large-file throughput, and the Heroku
cutover must be confirmed on the deployed hosts. These scripts do not provision
AWS resources, change your AWS account, or deploy anything until you run them there.
