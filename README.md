# New Relic plugin for Deluge

A core Deluge plugin that reports session metrics, torrent lifecycle events, and
optionally daemon RPC transactions to New Relic. It ships as an egg dropped into
Deluge's config volume, so it needs no fork of Deluge and no custom image.

## Why a plugin rather than just the agent

The New Relic Python agent ships **no Twisted instrumentation** (verified:
`grep twisted` finds nothing in `newrelic/config.py`, against 14 hooks for
tornado/aiohttp). Deluge is Twisted top to bottom, so simply loading the agent
into `deluged` yields an APM entity that connects and reports no transactions.
This plugin supplies the instrumentation the agent can't infer.

## What it reports

**Metrics** (`Custom/Deluge/*`, once per `update_interval`):

| Metric | Source |
|---|---|
| `Rate/Download`, `Rate/Upload` | `Core.get_session_status()` derived rates |
| `Rate/PayloadDownload`, `Rate/PayloadUpload` | payload-only rates |
| `Rate/TrackerDownload`, `Rate/TrackerUpload` | tracker traffic |
| `Peers/Connected`, `Peers/HalfOpen` | libtorrent peer counters |
| `DHT/Nodes`, `DHT/Torrents` | libtorrent DHT counters |
| `Cache/ReadHitRatio`, `Cache/WriteHitRatio` | Deluge-derived disk cache ratios |
| `Torrents/Total`, `Torrents/State/<State>` | `TorrentManager.torrents` |
| `DiskFreeBytes` | `Core.get_free_space()` |

**Events** (`DelugeTorrentEvent`): one per torrent added, finished, and removed,
with `torrentId`, `name`, `totalSize`, `progress`, `ratio`, `state`, and `label`
when the Label plugin is enabled.

**Transactions**: the harvest runs as `OtherTransaction/Deluge/harvest`, so the
APM entity has real throughput rather than sitting empty. With
`instrument_rpc` enabled, each daemon RPC call is also a background transaction
under `OtherTransaction/DelugeRPC/<method>`.

### What it does not cover

`deluge-web`'s HTTP layer. The WebUI runs in a separate process that loads
`deluge.plugin.web` plugins; this is a `deluge.plugin.core` plugin and lives in
`deluged`. `instrument_rpc` captures the RPC calls the WebUI makes into the
daemon, which is the closest available proxy for WebUI activity.

## Build

```bash
./build-egg.sh
```

Builds inside `linuxserver/deluge:latest` so the Python tag and setuptools
version match the daemon that loads the egg. Output: `dist/NewRelic-0.1-py3.12.egg`.

## Install

1. Copy the egg into the config volume's plugin directory. With the compose
   setup here, `$HOME/config/delugevpn/config` is mounted at `/config`:

   ```bash
   cp dist/*.egg "$HOME/config/delugevpn/config/plugins/"
   ```

2. Make the agent importable by the daemon, and give it a license key, by
   adding to the `deluge` service in `docker-compose.yml`:

   ```yaml
       environment:
         DOCKER_MODS: linuxserver/mods:universal-package-install
         INSTALL_PIP_PACKAGES: newrelic
         NEW_RELIC_LICENSE_KEY: <key>
         NEW_RELIC_APP_NAME: deluge
   ```

   No `PYTHONPATH` or `NEW_RELIC_PYTHON_PREFIX` is needed: the plugin calls
   `newrelic.agent.initialize()` itself, so the sitecustomize bootstrap is
   unnecessary. It is harmless if you use it anyway.

3. Recreate the container and enable **NewRelic** in the WebUI plugin list, or
   pre-enable it without the UI:

   ```bash
   docker compose exec deluge python3 -c "
   from deluge.config import Config
   c = Config('core.conf', config_dir='/config')
   c['enabled_plugins'] = sorted(set(c['enabled_plugins']) | {'NewRelic'})
   c.save()"
   docker compose restart deluge
   ```

## Configuration

Written to `/config/newrelic.conf` on first enable.

| Key | Default | Meaning |
|---|---|---|
| `update_interval` | `60` | Seconds between metric harvests |
| `app_name` | `''` | Overrides `NEW_RELIC_APP_NAME` |
| `license_key` | `''` | Overrides `NEW_RELIC_LICENSE_KEY` |
| `record_torrent_events` | `true` | Emit `DelugeTorrentEvent` |
| `instrument_rpc` | `false` | A background transaction per daemon RPC call |

Leave `instrument_rpc` off unless you want it: the WebUI polls the daemon every
couple of seconds, so it is chatty.

Re-enable the plugin to apply changes. Config values win over the environment,
so the license key can live in the Deluge volume instead of compose if you
prefer.

## Verify

```bash
# in-process assertions against the built egg, no daemon or license key needed
docker run --rm -v "$PWD:/src" -w /src --entrypoint sh linuxserver/deluge:latest -c '
  pip install -q newrelic && python3 tests/test_recording.py'
```

Against a running daemon, the plugin exposes `newrelic.get_status` over RPC
(`agent_importable`, `connected`, `harvesting`, `app_name`, `last_error`), and
logs one line at `INFO` on enable naming the app and interval.

## Querying

```sql
SELECT average(newrelic.timeslice.value) FROM Metric
WHERE appName = 'deluge'
AND metricTimesliceName = 'Custom/Deluge/Rate/Download' TIMESERIES

SELECT count(*) FROM DelugeTorrentEvent
WHERE event = 'TorrentFinishedEvent' FACET name SINCE 1 day ago
```

## Caveat: telemetry egresses through the VPN

The `deluge` service uses `network_mode: 'container:gluetun'`, so agent
traffic leaves through ProtonVPN along with everything else. Reporting stops
whenever the tunnel is down, and New Relic sees the VPN exit IP. That is
inherent to sharing gluetun's network namespace, not to this plugin.
