"""Offline control-plane tests; no container filesystem, camera SDK or broker needed."""

import os
import sys
import unittest
from copy import deepcopy
from importlib import import_module
from types import SimpleNamespace
from unittest.mock import Mock, patch


class ControlPlaneTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {}, clear=True))
        # Isolate import-time config and optional dependencies from other test modules.
        client = SimpleNamespace(Client=object)
        publish = SimpleNamespace(single=Mock(), multiple=Mock())
        paho = SimpleNamespace(mqtt=SimpleNamespace(client=client, publish=publish))
        self.post = Mock()
        self.enterContext(patch.dict(sys.modules, {
            'dotenv': SimpleNamespace(load_dotenv=Mock()),
            'requests': SimpleNamespace(post=self.post),
            'paho': paho, 'paho.mqtt': paho.mqtt, 'paho.mqtt.client': client,
            'paho.mqtt.publish': publish, 'yaml': SimpleNamespace(),
            'wyzecam': SimpleNamespace(WyzeCamera=object),
            'wyzecam.api_models': SimpleNamespace(WyzeCamera=object),
        }))
        for name in list(sys.modules):
            if name == 'wyzebridge' or name.startswith('wyzebridge.'):
                del sys.modules[name]
        sys.modules['wyzebridge.logging'] = SimpleNamespace(logger=Mock())
        sys.modules['wyzebridge.hass'] = SimpleNamespace(setup_hass=Mock())
        self.enterContext(patch('os.makedirs'))

    def test_config_applies_bounds_and_preserves_case_sensitive_values(self):
        os.environ.update(SNAPSHOT='RTSP2', MOTION_INT='0.5', ON_DEMAND='no',
                          STREAM_AUTH='Reader:Secret', SNAPSHOT_FORMAT='/Cam-%Y/',
                          MQTT_TOPIC='/house/bridge/')
        cfg = import_module('wyzebridge.config')
        self.assertEqual((cfg.SNAPSHOT_TYPE, cfg.SNAPSHOT_INT), ('rtsp', 15))
        self.assertEqual(cfg.MOTION_INT, 1.1)
        self.assertFalse(cfg.ON_DEMAND)
        self.assertTrue(cfg.WB_AUTH)
        self.assertEqual(cfg.STREAM_AUTH, 'Reader:Secret')
        self.assertEqual(cfg.SNAPSHOT_FORMAT, 'Cam-%Y')
        self.assertEqual(cfg.MQTT_TOPIC, 'house/bridge')

    def test_camera_option_precedence(self):
        utils = import_module('wyzebridge.bridge_utils')
        for key, expected in [(None, 'default'), ('QUALITY_ALL', 'sd'),
                              ('QUALITY', 'hd'), ('QUALITY_FRONT_DOOR', '2k')]:
            with self.subTest(key=key):
                if key:
                    os.environ[key] = expected.upper()
                self.assertEqual(utils.env_cam('quality', 'front-door', 'default'), expected)

    def test_camera_filter_matches_normalized_identifiers(self):
        utils = import_module('wyzebridge.bridge_utils')
        cam = SimpleNamespace(nickname='Front Door', mac='AABBCC', product_model='TEST1',
                              model_name='Test Cam')
        for key, value in [('FILTER_NAMES', 'side, front door'), ('FILTER_MACS', 'aa:bb:cc'),
                           ('FILTER_MODELS', 'test1'), ('FILTER_MODELS', 'test cam')]:
            with self.subTest(key=key, value=value), patch.dict(os.environ, {key: value}):
                self.assertTrue(utils.env_filter(cam))
        self.assertFalse(utils.env_filter(cam))

    def mtx_server(self):
        mtx = import_module('wyzebridge.mtx_server')
        # Replace just the YAML I/O; each context gets an independent document.
        document = {'paths': {'stale': {}}, 'webrtcAdditionalHosts': ['localhost']}

        def load(interface):
            interface.data = deepcopy(document)

        def save(interface):
            document.clear()
            document.update(deepcopy(interface.data))

        self.enterContext(patch.object(mtx.MtxInterface, '_load_config', load))
        self.enterContext(patch.object(mtx.MtxInterface, '_save_config', save))
        self.enterContext(patch.object(mtx, 'RECORD_PATH', '/clips/{CAM_NAME}/%path'))
        return mtx.MtxServer(), document

    def test_mtx_paths_recording_and_webrtc_merge(self):
        server, cfg = self.mtx_server()
        server.add_path('porch')
        server.add_path('inside', on_demand=False)
        server.add_source('inside', 'rtsp://source.invalid/live')
        server.record('porch')
        server.setup_webrtc('localhost,bridge.local')
        self.assertEqual(cfg['webrtcAdditionalHosts'], ['localhost', 'bridge.local'])
        self.assertEqual(set(cfg['paths']), {'porch', 'inside'})
        self.assertEqual(cfg['paths']['inside'], {'source': 'rtsp://source.invalid/live'})
        porch = cfg['paths']['porch']
        self.assertIn('$MTX_PATH,start!', porch['runOnDemand'])
        self.assertIn('$MTX_PATH,stop!', porch['runOnUnDemand'])
        self.assertTrue(porch['record'])
        self.assertEqual(porch['recordPath'], '/clips/PORCH/porch')
        self.assertEqual(cfg['pathDefaults']['recordPath'], '/clips/%path/%path')

    def test_mtx_replaces_anonymous_access_with_scoped_readers(self):
        server, cfg = self.mtx_server()
        read = {'action': 'read'}
        server.setup_auth(None, None)
        local, anonymous = cfg['authInternalUsers']
        self.assertEqual(local, {'ips': ['127.0.0.1'], 'permissions': [read, {'action': 'publish'}]})
        self.assertEqual(anonymous, {'permissions': [read]})
        stream = 'invalid|alice:secret:192.0.2.1@porch,inside'
        scoped = {'user': 'alice', 'pass': 'secret', 'ips': ['192.0.2.1'],
                  'permissions': [dict(read, path=p) for p in ('porch', 'inside')]}
        server.setup_auth(None, stream)
        self.assertEqual(cfg['authInternalUsers'], [local, scoped])
        server.setup_auth('api-key', stream)
        self.assertEqual(cfg['authInternalUsers'], [local, {'user': 'wb', 'pass': 'api-key',
                                                           'permissions': [read]}, scoped])

    def test_webhook_routes_camera_override_and_checks_delivery(self):
        hooks = import_module('wyzebridge.webhooks')
        hooks.send_webhook('motion', 'front-door', 'movement')
        self.post.assert_not_called()
        os.environ.update(MOTION_WEBHOOKS='https://default.invalid',
                          MOTION_WEBHOOKS_FRONT_DOOR='https://hooks.invalid/Secret')
        hooks.send_webhook('motion', 'front-door', 'movement', 'image.jpg')
        args, kwargs = self.post.call_args
        self.assertEqual(args, ('https://hooks.invalid/Secret',))
        self.assertEqual(kwargs['data'], 'movement')
        self.assertEqual(kwargs['headers']['X-Attach'], 'image.jpg')
        self.assertEqual(kwargs['headers']['X-Tags'], 'front-door,motion')
        self.post.return_value.raise_for_status.assert_called_once_with()

    def test_mqtt_dispatch_only_forwards_relevant_payloads(self):
        mqtt = import_module('wyzebridge.mqtt')
        callback = Mock(return_value={'status': 'success'})
        for topic, payload, expected in [('fps/set', b'{"value": 15}', 15),
                                         ('param_info/get', b'[1,2]', [1, 2]),
                                         ('power/get', b'ignored', ''),
                                         ('state/set', b'start', 'start')]:
            with self.subTest(topic=topic):
                msg = SimpleNamespace(topic=f'house/bridge/front/{topic}', payload=payload)
                mqtt._on_message(None, callback, msg)
                callback.assert_called_once_with('front', topic.split('/')[0], expected)
                callback.reset_mock()
        mqtt._on_message(None, callback, SimpleNamespace(topic='short'))
        callback.assert_not_called()

    def test_mqtt_retries_then_disables_publishing(self):
        os.environ.update(MQTT_HOST='broker.invalid:1884', MQTT_RETRIES='2')
        mqtt = import_module('wyzebridge.mqtt')
        publish = mqtt.paho.mqtt.publish.multiple
        publish.side_effect = [TimeoutError(), None]
        self.enterContext(patch.object(mqtt, 'sleep'))
        mqtt.update_mqtt_state('front', 'online')
        self.assertEqual(publish.call_count, 2)
        publish.assert_called_with([('wyzebridge/front/state', 'online', 0, True),
                                    ('wyzebridge/front/power', 'on', 0, True)],
                                   hostname='broker.invalid', port=1884, auth=None)
        publish.reset_mock()
        publish.side_effect = ConnectionRefusedError()
        mqtt.publish_messages([])
        mqtt.publish_messages([])
        self.assertEqual(publish.call_count, 2)
        self.assertFalse(mqtt.MQTT_ENABLED)


if __name__ == '__main__':
    unittest.main()
