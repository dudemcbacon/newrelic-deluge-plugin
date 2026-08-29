#
# Copyright (C) 2026 Brandon Burnett
#
# Licensed under GNU General Public License 3.0, or later, to match Deluge,
# whose internals this plugin imports.
#

import logging
import os

from twisted.internet.task import LoopingCall

import deluge.component as component
from deluge.configmanager import ConfigManager
from deluge.core.rpcserver import export
from deluge.plugins.pluginbase import CorePluginBase

log = logging.getLogger(__name__)

# The daemon must keep running if the agent isn't installed, so failure to
# import is a disabled plugin rather than a failed daemon start.
try:
    import newrelic
    import newrelic.agent as nr_agent
except ImportError:
    newrelic = None
    nr_agent = None

DEFAULT_PREFS = {
    'app_name': '',
    'license_key': '',
    'update_interval': 60,
    'record_torrent_events': True,
    'instrument_rpc': False,
}

# Gauges read from Core.get_session_status(). The dotted keys are libtorrent
# counters from session_stats_metrics(); the *_rate and *_hit_ratio keys are
# derived by Deluge itself in deluge/core/core.py.
SESSION_GAUGES = {
    'download_rate': 'Rate/Download',
    'upload_rate': 'Rate/Upload',
    'payload_download_rate': 'Rate/PayloadDownload',
    'payload_upload_rate': 'Rate/PayloadUpload',
    'tracker_download_rate': 'Rate/TrackerDownload',
    'tracker_upload_rate': 'Rate/TrackerUpload',
    'peer.num_peers_connected': 'Peers/Connected',
    'peer.num_peers_half_open': 'Peers/HalfOpen',
    'dht.dht_nodes': 'DHT/Nodes',
    'dht.dht_torrents': 'DHT/Torrents',
    'read_hit_ratio': 'Cache/ReadHitRatio',
    'write_hit_ratio': 'Cache/WriteHitRatio',
}

# Handler args differ per event, so each takes torrent_id first and the
# handlers swallow the rest.
TORRENT_EVENTS = (
    'TorrentAddedEvent',
    'TorrentFinishedEvent',
    'TorrentRemovedEvent',
)

EVENT_TYPE = 'DelugeTorrentEvent'
METRIC_PREFIX = 'Custom/Deluge/'

# Torrent.get_status() raises KeyError on an unknown key, and 'label' only
# exists while the Label plugin is enabled, so these are filtered against the
# torrent's own status_funcs before use.
TORRENT_STATUS_KEYS = ('name', 'total_size', 'progress', 'ratio', 'state', 'label')


class Core(CorePluginBase):
    def enable(self):
        self.config = ConfigManager('newrelic.conf', DEFAULT_PREFS)
        self.core = component.get('Core')
        self.torrentmanager = component.get('TorrentManager')
        self.application = None
        self.harvest_timer = None
        self.registered_events = []
        self.last_error = None

        if nr_agent is None:
            self.last_error = 'newrelic package is not importable by the daemon'
            log.error(
                'New Relic plugin inactive: %s. Install it into the daemon '
                'environment, e.g. INSTALL_PIP_PACKAGES: newrelic',
                self.last_error,
            )
            return

        self.application = self.init_agent()
        if self.application is None:
            return

        if self.config['record_torrent_events']:
            self.register_event_handlers()

        if self.config['instrument_rpc']:
            self.instrument_rpc()

        self.harvest_timer = LoopingCall(self.harvest)
        self.harvest_timer.start(self.config['update_interval'], now=False)
        log.info(
            'New Relic plugin enabled, reporting to %r every %ss',
            nr_agent.global_settings().app_name,
            self.config['update_interval'],
        )

    def disable(self):
        if self.harvest_timer and self.harvest_timer.running:
            self.harvest_timer.stop()
        self.harvest_timer = None

        event_manager = component.get('EventManager')
        for event, handler in self.registered_events:
            event_manager.deregister_event_handler(event, handler)
        self.registered_events = []

        self.deinstrument_rpc()
        # The agent itself is left running: shutting it down would flush and
        # close the harvest thread, which cannot be restarted in-process if
        # the plugin is re-enabled.
        log.info('New Relic plugin disabled')

    def init_agent(self):
        """Initialize the agent and register a non-blocking application handle.

        Returns the application, or None if the agent could not be set up.
        """
        # newrelic.conf values win over the environment so the settings can
        # live in the Deluge config volume, but the env vars are the normal
        # path and are read by initialize() on their own.
        if self.config['license_key']:
            os.environ['NEW_RELIC_LICENSE_KEY'] = self.config['license_key']
        if self.config['app_name']:
            os.environ['NEW_RELIC_APP_NAME'] = self.config['app_name']

        try:
            # Already-initialized is fine and expected when the sitecustomize
            # bootstrap is also in use; only a conflicting config raises.
            nr_agent.initialize()
        except Exception as ex:
            self.last_error = f'agent initialize failed: {ex}'
            log.error('New Relic plugin inactive: %s', self.last_error)
            return None

        settings = nr_agent.global_settings()
        # Developer mode talks to an in-process dummy collector, so it is the
        # one case that needs no key.
        if not settings.license_key and not settings.developer_mode:
            self.last_error = (
                'no license key; set NEW_RELIC_LICENSE_KEY or license_key in '
                'newrelic.conf'
            )
            log.error('New Relic plugin inactive: %s', self.last_error)
            return None

        # timeout=0 keeps registration off the reactor thread. Blocking here
        # would stall the daemon for as long as the collector took to answer.
        return nr_agent.register_application(timeout=0)

    def register_event_handlers(self):
        event_manager = component.get('EventManager')
        for event in TORRENT_EVENTS:
            handler = self.make_event_handler(event)
            event_manager.register_event_handler(event, handler)
            self.registered_events.append((event, handler))

    def make_event_handler(self, event):
        def handler(torrent_id, *args):
            try:
                self.record_torrent_event(event, torrent_id)
            except Exception:
                log.exception('New Relic failed to record %s', event)

        return handler

    def record_torrent_event(self, event, torrent_id):
        attrs = {'event': event, 'torrentId': torrent_id}

        # Removal events fire after the torrent is gone from the manager, so
        # the extra detail is best-effort.
        torrent = self.torrentmanager.torrents.get(torrent_id)
        if torrent is not None:
            keys = [k for k in TORRENT_STATUS_KEYS if k in torrent.status_funcs]
            status = torrent.get_status(keys)
            attrs.update(
                {
                    'name': status.get('name'),
                    'totalSize': status.get('total_size'),
                    'progress': status.get('progress'),
                    'ratio': status.get('ratio'),
                    'state': status.get('state'),
                    'label': status.get('label'),
                }
            )

        nr_agent.record_custom_event(
            EVENT_TYPE,
            {k: v for k, v in attrs.items() if v is not None},
            application=self.application,
        )

    def harvest(self):
        """Record gauges. Must never raise, or LoopingCall stops for good."""
        try:
            with nr_agent.BackgroundTask(
                self.application, name='harvest', group='Deluge'
            ):
                self.record_session_gauges()
                self.record_torrent_gauges()
                self.record_disk_gauges()
        except Exception:
            log.exception('New Relic harvest failed')

    def record_metric(self, name, value):
        nr_agent.record_custom_metric(
            METRIC_PREFIX + name, value, application=self.application
        )

    def record_session_gauges(self):
        status = self.core.get_session_status(list(SESSION_GAUGES))
        for key, metric in SESSION_GAUGES.items():
            if key in status:
                self.record_metric(metric, status[key])

    def record_torrent_gauges(self):
        # Torrent.state is a plain attribute, so this needs no libtorrent
        # round-trip and stays cheap with a large session.
        counts = {}
        for torrent in self.torrentmanager.torrents.values():
            state = torrent.state or 'Unknown'
            counts[state] = counts.get(state, 0) + 1

        self.record_metric('Torrents/Total', sum(counts.values()))
        for state, count in counts.items():
            self.record_metric(f'Torrents/State/{state}', count)

    def record_disk_gauges(self):
        free = self.core.get_free_space()
        # get_free_space() returns -1 rather than raising on a bad path.
        if free >= 0:
            self.record_metric('DiskFreeBytes', free)

    def instrument_rpc(self):
        """Report each daemon RPC call as a background transaction.

        This covers the daemon's RPC surface, which is what deluge-web and
        deluge-console call. It does not cover deluge-web's own HTTP layer:
        that runs in a separate process which loads deluge.plugin.web
        plugins, not this one.
        """
        from deluge.core import rpcserver

        original = rpcserver.DelugeRPCProtocol.dispatch
        if getattr(original, '_nr_wrapped', False):
            return

        application = self.application

        def dispatch(protocol, request_id, method, args, kwargs):
            # The transaction ends when dispatch returns. Methods that hand
            # back a Deferred are therefore timed to the point of return, not
            # to completion.
            with nr_agent.BackgroundTask(
                application, name=str(method), group='DelugeRPC'
            ):
                return original(protocol, request_id, method, args, kwargs)

        dispatch._nr_wrapped = True
        dispatch._nr_original = original
        rpcserver.DelugeRPCProtocol.dispatch = dispatch

    def deinstrument_rpc(self):
        from deluge.core import rpcserver

        current = rpcserver.DelugeRPCProtocol.dispatch
        if getattr(current, '_nr_wrapped', False):
            rpcserver.DelugeRPCProtocol.dispatch = current._nr_original

    @export
    def get_status(self):
        """Report plugin and agent state, for debugging over RPC."""
        from deluge.core import rpcserver

        status = {
            'agent_importable': nr_agent is not None,
            'harvesting': bool(self.harvest_timer and self.harvest_timer.running),
            'torrent_events': bool(self.registered_events),
            'rpc_instrumented': getattr(
                rpcserver.DelugeRPCProtocol.dispatch, '_nr_wrapped', False
            ),
            'last_error': self.last_error,
        }
        if nr_agent is not None:
            settings = nr_agent.global_settings()
            status['app_name'] = settings.app_name
            # The version lives on the top-level package, not newrelic.agent.
            status['agent_version'] = newrelic.version
            status['connected'] = bool(
                self.application is not None and self.application.active
            )
        return status

    @export
    def get_config(self):
        """Return the plugin config, minus the license key."""
        return {k: v for k, v in self.config.config.items() if k != 'license_key'}

    @export
    def set_config(self, config):
        """Set the plugin config. Re-enable the plugin to apply changes."""
        for key, value in config.items():
            if key in DEFAULT_PREFS:
                self.config[key] = value
        self.config.save()
