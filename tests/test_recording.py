#!/usr/bin/env python3
"""Assert the plugin actually records metrics, events and a transaction.

Runs against the built egg with stubbed Deluge components, so it needs no
daemon. Requires NEW_RELIC_DEVELOPER_MODE=true, which registers against an
in-process dummy collector and so needs no license key.

Plain asserts and no test framework, so it runs in the Deluge image as-is:
    python3 tests/test_recording.py
"""

import gc
import glob
import os
import sys
import tempfile
import time

APP_NAME = 'deluge-plugin-test'

# newrelic.core.config snapshots the environment at import time, so these have
# to be set before newrelic is imported anywhere, directly or transitively.
os.environ['NEW_RELIC_DEVELOPER_MODE'] = 'true'
os.environ['NEW_RELIC_APP_NAME'] = APP_NAME

EGG = sorted(glob.glob(os.path.join(os.path.dirname(__file__), '..', 'dist', '*.egg')))
if not EGG:
    sys.exit('no egg in dist/; run build-egg.sh first')
sys.path.insert(0, EGG[-1])

from newrelic.core.agent import agent_instance  # noqa: E402

import deluge.component  # noqa: E402
import deluge.configmanager  # noqa: E402


class FakeCore:
    def get_session_status(self, keys):
        return {key: 1.5 for key in keys}

    def get_free_space(self, path=None):
        return 123456789


class FakeTorrent:
    def __init__(self, state, name):
        self.state = state
        self._status = {
            'name': name,
            'total_size': 100,
            'progress': 50.0,
            'ratio': 1.2,
            'state': state,
        }
        # No 'label' key: the Label plugin is not enabled, which is the case
        # that made an unfiltered get_status() raise KeyError.
        self.status_funcs = dict.fromkeys(self._status)

    def get_status(self, keys):
        return {key: self._status[key] for key in keys}


class FakeTorrentManager:
    def __init__(self):
        self.torrents = {
            'aaa': FakeTorrent('Downloading', 'torrent-a'),
            'bbb': FakeTorrent('Seeding', 'torrent-b'),
            'ccc': FakeTorrent('Seeding', 'torrent-c'),
        }


class FakeEventManager:
    def __init__(self):
        self.handlers = {}

    def register_event_handler(self, event, handler):
        self.handlers.setdefault(event, []).append(handler)

    def deregister_event_handler(self, event, handler):
        self.handlers[event].remove(handler)


class FakeRPCServer:
    def register_object(self, obj, name=None):
        pass

    def deregister_object(self, obj):
        pass


def main():
    fakes = {
        'Core': FakeCore(),
        'TorrentManager': FakeTorrentManager(),
        'EventManager': FakeEventManager(),
        'RPCServer': FakeRPCServer(),
    }
    deluge.component.get = fakes.__getitem__

    config_dir = tempfile.mkdtemp()
    deluge.configmanager.set_config_dir(config_dir)

    from deluge_newrelic.core import Core

    plugin = Core('NewRelic')
    plugin.enable()
    assert plugin.application is not None, f'agent not set up: {plugin.last_error}'

    # enable() registers with timeout=0 so it never blocks the reactor, so the
    # test has to wait for the background registration to land. Metrics
    # recorded before the app is active are discarded by the agent.
    deadline = time.time() + 30
    while not plugin.application.active and time.time() < deadline:
        time.sleep(0.5)
    assert plugin.application.active, 'agent did not become active'

    plugin.harvest()

    handlers = fakes['EventManager'].handlers
    assert 'TorrentFinishedEvent' in handlers, 'torrent events not registered'
    handlers['TorrentFinishedEvent'][0]('aaa')
    # Removal fires after the torrent is gone, so this exercises the
    # missing-torrent path.
    handlers['TorrentRemovedEvent'][0]('gone')

    core_app = agent_instance().application(APP_NAME)
    custom = {str(k[0]) for k in core_app._stats_custom_engine.stats_table}
    txns = {str(k[0]) for k in core_app._stats_engine.stats_table}
    events = list(core_app._stats_engine.custom_events)

    expected_metrics = {
        'Custom/Deluge/Rate/Download',
        'Custom/Deluge/Rate/Upload',
        'Custom/Deluge/Peers/Connected',
        'Custom/Deluge/DHT/Nodes',
        'Custom/Deluge/Torrents/Total',
        'Custom/Deluge/Torrents/State/Downloading',
        'Custom/Deluge/Torrents/State/Seeding',
        'Custom/Deluge/DiskFreeBytes',
    }
    missing = expected_metrics - custom
    assert not missing, f'metrics not recorded: {sorted(missing)}'

    assert 'OtherTransaction/Deluge/harvest' in txns, (
        f'harvest background transaction not recorded; got '
        f'{sorted(t for t in txns if "OtherTransaction" in t)}'
    )

    assert len(events) == 2, f'expected 2 custom events, got {len(events)}'
    by_event = {intrinsics['type']: (intrinsics, attrs) for intrinsics, attrs in events}
    assert set(by_event) == {'DelugeTorrentEvent'}, sorted(by_event)

    finished = next(
        attrs for _, attrs in events if attrs.get('event') == 'TorrentFinishedEvent'
    )
    assert finished['torrentId'] == 'aaa', finished
    assert finished['name'] == 'torrent-a', finished
    assert finished['state'] == 'Downloading', finished
    assert 'label' not in finished, 'label recorded despite Label plugin absent'

    removed = next(
        attrs for _, attrs in events if attrs.get('event') == 'TorrentRemovedEvent'
    )
    assert removed['torrentId'] == 'gone', removed
    assert 'name' not in removed, 'detail recorded for an already-removed torrent'

    status = plugin.get_status()
    assert status['agent_importable'], status
    assert status['connected'], status
    assert status['harvesting'], status
    assert status['torrent_events'], status
    assert status['app_name'] == APP_NAME, status
    assert status['last_error'] is None, status
    assert 'license_key' not in plugin.get_config(), 'license key exposed over RPC'

    # Verify teardown unwinds cleanly, including the RPC monkeypatch.
    plugin.config['instrument_rpc'] = True
    plugin.instrument_rpc()
    from deluge.core import rpcserver

    assert getattr(rpcserver.DelugeRPCProtocol.dispatch, '_nr_wrapped', False)
    plugin.disable()
    assert not getattr(rpcserver.DelugeRPCProtocol.dispatch, '_nr_wrapped', False), (
        'RPC dispatch still wrapped after disable'
    )
    assert not handlers['TorrentFinishedEvent'], 'event handler not deregistered'

    print(f'PASS: {len(expected_metrics)} metrics, 1 transaction, 2 events')
    print(
        '      metrics:', *sorted(m for m in custom if 'Deluge' in m), sep='\n        '
    )

    # Collect the plugin while the deluge modules are still alive. Its
    # inherited __del__ calls component.get(), which raises noisily if it runs
    # during interpreter shutdown instead. The registry holds the last
    # reference; drop it directly rather than via component.deregister(), which
    # would return a Deferred and want a reactor.
    deluge.component._ComponentRegistry.components.pop(plugin._component_name, None)
    del plugin
    gc.collect()


if __name__ == '__main__':
    main()
