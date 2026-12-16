"""Deterministic checks for MQTT diagnostic deadlines and dispatch boundaries."""

import json
import multiprocessing
import socket
import ssl
import unittest
from collections import defaultdict
from threading import Event, Lock, Thread, Timer
from time import monotonic, sleep
from types import SimpleNamespace
from unittest import mock

from ratio1.comm.message_buffer import ObservableMessageBuffer
from ratio1.comm.mqtt_diagnostics import _DIAGNOSTIC_LOG_DISPATCHER, _DisconnectResolver, format_mqtt_endpoint
from ratio1.base.generic_session import GenericSession
from ratio1.base.instance import Instance
from ratio1.base.pipeline import Pipeline
from ratio1.comm.heartbeat_observation import HeartbeatObservationConfig
from ratio1.const import COMMS, DEFAULT_PIPELINES, PAYLOAD_DATA, PLUGIN_SIGNATURES
from ratio1.io_formatter import IOFormatterWrapper
from ratio1.logging.base_logger import BaseLogger
from ratio1.default.session.mqtt_session import MqttSession
from test_mqtt_delivery_lifecycle import _FakeMqttClient, _wrapper


class TestMQTTReceiveDiagnostics(unittest.TestCase):
  """Exercise the wrapper and consumer while controlling the diagnostics clock."""

  def setUp(self):
    """Configure an active fake client and capture safe diagnostic events."""
    self.now = 0
    self._log_barrier_id = 0
    for module in ('mqtt_diagnostics', 'mqtt_wrapper'):
      clock = mock.patch(f'ratio1.comm.{module}.monotonic', side_effect=lambda: self.now)
      clock.start()
      self.addCleanup(clock.stop)
    timer = mock.patch('ratio1.comm.mqtt_diagnostics.Timer')
    self.timer = timer.start()
    self.addCleanup(timer.stop)
    self.wrapper = _wrapper(receive=True)
    self.wrapper._explicit_recv_topics = ('sensitive-route/#',)
    self.wrapper.log.P = mock.Mock()
    self.client = _FakeMqttClient()
    self.wrapper._mqttc = self.client
    self.addCleanup(self.wrapper.release)

  def _captured_logs(self, logger=None):
    """Wait for preceding events without assuming that logging runs in the caller."""
    sink = (self.wrapper.log if logger is None else logger).P
    self._log_barrier_id += 1
    marker = f'test log barrier {self._log_barrier_id}'
    self.wrapper._diagnostics.log_status(marker)
    deadline = monotonic() + 1
    while monotonic() < deadline:
      calls = str(sink.call_args_list)
      if marker in calls:
        return calls
      sleep(0.005)
    self.fail('queued MQTT log records did not drain')

  def test_connect_failure_keeps_safe_reason_and_endpoint_at_legacy_scope(self):
    """Local failure reasons and valid attempted endpoints remain visible to the operator."""
    host = 'broker-test.example'
    self.wrapper._config[COMMS.HOST] = host
    self.wrapper.log.get_unique_id = lambda: 'test-id'
    client = self.client
    client.loop_start = mock.Mock()
    errors = (
      (ConnectionRefusedError('private-injected-message'), 'tcp_connection_refused'),
      (socket.gaierror('private-injected-message'), 'dns_resolution_failed'),
      (TimeoutError('private-injected-message'), 'transport_timeout'),
      (ssl.SSLCertVerificationError('private-injected-message'), 'tls_verification_failed'),
    )
    with mock.patch.object(self.wrapper, '_MQTTWrapper__create_mqttc_object', return_value=client):
      for error, reason in errors:
        with self.subTest(reason=reason):
          client.connect = mock.Mock(side_effect=error)
          result = self.wrapper.server_connect(max_retries=1)
          self.assertFalse(result['has_connection'])
          self.assertIn(reason, result['msg'])
          self.assertNotIn(host, result['msg'])  # Core may forward the existing result.
          state = self.wrapper.get_receive_diagnostics()
          self.assertEqual(state['last_failure_reason'], reason)
          self.assertNotIn(host, str(state))
          logs = self._captured_logs()
          self.assertIn(f'{host}:1883', logs)
          self.assertNotIn('private-injected-message', logs)

  def test_broker_endpoint_validation_excludes_untrusted_configuration(self):
    """Local endpoint output accepts DNS and IP forms, without reflecting other configuration."""
    for host, port, expected in (
      ('localhost', 1883, 'localhost:1883'),
      ('mqtt-A.example.', '8883', 'mqtt-A.example.:8883'),
      ('127.0.0.1', 1883, '127.0.0.1:1883'),
      ('2001:0db8::5', 1883, '[2001:db8::5]:1883'),
      ('account:private@broker.example', 1883, None),
      ('broker.example/private', 1883, None),
      ('broker.example\nprivate', 1883, None),
      ('private-login', 1883, None),
      ('private-password', 1883, None),
      ('broker.example', 'private-port', None),
      ('broker.example', True, None),
    ):
      with self.subTest(expected=expected):
        rendered = format_mqtt_endpoint(host, port, user='private-login', password='private-password')
        self.assertEqual(rendered, expected)
    self.assertIsNone(format_mqtt_endpoint('2001:0db8::1', 1883, password='2001:db8::1'))

  def test_local_tls_setup_failure_records_attempted_slot_and_no_request(self):
    """Malformed trust configuration fails before any on-wire connection request."""
    self.wrapper._config[COMMS.HOST] = '2001:db8::5'
    self.wrapper._config[COMMS.SECURED] = True
    self.wrapper.log.get_unique_id = lambda: 'test-id'
    client = self.client
    client.username_pw_set = mock.Mock()
    client.tls_set = mock.Mock(side_effect=ssl.SSLError('private-pem-text'))
    client.connect = mock.Mock()
    # No pre-existing active client is needed to report which candidate failed.
    self.wrapper._mqttc = None
    with mock.patch('ratio1.comm.mqtt_wrapper.mqtt.Client', return_value=client):
      result = self.wrapper.server_connect(max_retries=1)
    state = self.wrapper.get_receive_diagnostics()
    self.assertFalse(result['has_connection'])
    self.assertIn('tls_trust_setup_failed', result['msg'])
    self.assertEqual(state['last_failure_reason'], 'tls_trust_setup_failed')
    self.assertEqual(state['broker_slot'], 1)
    self.assertEqual(state['last_local_setup_failure'], {'broker_slot': 1, 'reason': 'tls_trust_setup_failed'})
    self.assertIsNone(state['connack_timeout_origin'])
    client.connect.assert_not_called()
    logs = self._captured_logs()
    self.assertIn('[2001:db8::5]:1883', logs)
    self.assertNotIn('2001:db8::5', result['msg'])
    self.assertNotIn('private-pem-text', logs)
    self.assertNotIn('connection request', logs)

  def test_pre_client_failure_preserves_prior_broker_refusal(self):
    """Local setup on B cannot pair its broker slot with a refusal from A."""
    diagnostics = self.wrapper._diagnostics
    diagnostics.connection_requested(0, port=1883, client_suffix='testAAA1')
    diagnostics.connection_acknowledged(5)
    diagnostics.disconnected(final=False, reason=5)
    diagnostics.local_failure('connect', broker_index=1, port=8883, reason='tls_trust_setup_failed')
    snapshot = diagnostics.snapshot()
    self.assertEqual((snapshot['broker_slot'], snapshot['broker_port'], snapshot['client_generation']), (1, 1883, 1))
    self.assertEqual(snapshot['client_id_suffix'], 'testAAA1')
    self.assertEqual(snapshot['connection_state'], 'rejected')
    self.assertEqual(snapshot['last_failure_reason'], 'connack_rejected')
    self.assertEqual(snapshot['last_local_setup_failure'], {'broker_slot': 2, 'reason': 'tls_trust_setup_failed'})
    self.assertIsNone(snapshot['connack_timeout_origin'])
    self.now = 12
    diagnostics.connection_requested(1, port=8883)
    diagnostics.connection_acknowledged(0)
    snapshot = diagnostics.snapshot()
    self.assertEqual((snapshot['broker_slot'], snapshot['client_generation'], snapshot['connection_state']), (2, 2, 'connected'))
    self.assertEqual(snapshot['reconnect_count'], 0)
    self.assertIsNone(snapshot['last_local_setup_failure'])
    self.assertIsNone(snapshot['connack_timeout_origin'])
    logs = self._captured_logs()
    self.assertEqual(logs.count('connection recovered'), 1)
    self.assertNotIn('CONNACK timeout', logs)

  def test_pre_client_failure_preserves_unanswered_request_deadline_and_origin(self):
    """An unanswered episode spans local setup failures and retries with original attribution."""
    diagnostics = self.wrapper._diagnostics
    diagnostics.connection_requested(0, port=1883, client_suffix='testAAA1')
    self.now = 2
    diagnostics.disconnected(final=False)
    diagnostics.local_failure('connect', broker_index=1, port=8883, reason='tls_trust_setup_failed')
    snapshot = diagnostics.snapshot()
    self.assertEqual((snapshot['broker_slot'], snapshot['client_generation'], snapshot['connection_state']), (1, 1, 'connecting'))
    self.assertIsNone(snapshot['last_failure_reason'])
    self.assertEqual(snapshot['last_local_setup_failure'], {'broker_slot': 2, 'reason': 'tls_trust_setup_failed'})
    self.assertIsNone(snapshot['connack_timeout_origin'])
    self.now = 4
    diagnostics.connection_requested(2, port=1883, client_suffix='testCCC2')
    self.now = 6
    diagnostics.disconnected(final=False)
    diagnostics.local_failure('connect', broker_index=1, port=8883, reason='tls_trust_setup_failed')
    self.now = 9.999
    self.assertEqual(diagnostics.snapshot()['connection_state'], 'connecting')
    self.now = 10
    snapshot = diagnostics.snapshot()
    self.assertEqual((snapshot['broker_slot'], snapshot['client_generation'], snapshot['connection_state']), (3, 2, 'timed_out'))
    self.assertEqual(snapshot['connack_timeout_origin'], {'broker_slot': 1, 'client_generation': 1})
    self.assertEqual(snapshot['last_local_setup_failure'], {'broker_slot': 2, 'reason': 'tls_trust_setup_failed'})
    snapshot['connack_timeout_origin']['broker_slot'] = 999  # Snapshot consumers cannot change the stored origin.
    snapshot['last_local_setup_failure']['reason'] = 'private-marker'
    self.assertEqual(diagnostics.snapshot()['connack_timeout_origin']['broker_slot'], 1)
    self.assertEqual(diagnostics.snapshot()['last_local_setup_failure']['reason'], 'tls_trust_setup_failed')
    self.now = 20
    diagnostics.snapshot()
    logs = self._captured_logs()
    self.assertIn('generation=2 broker_candidate=3 client_id_suffix=testCCC2 port=1883', logs)
    timeout_messages = [
      call.args[0] for call in self.wrapper.log.P.call_args_list if 'CONNACK timeout' in call.args[0]
    ]
    self.assertEqual(len(timeout_messages), 1)
    self.assertIn('generation=1 broker_candidate=1 client_id_suffix=testAAA1', timeout_messages[0])
    diagnostics.connection_requested(1, port=8883)
    diagnostics.connection_acknowledged(0)
    recovered = diagnostics.snapshot()
    self.assertIsNone(recovered['connack_timeout_origin'])
    self.assertIsNone(recovered['last_local_setup_failure'])

  def test_explicit_close_clears_remote_connection_provenance(self):
    """A closed session exports neither a previous local setup failure nor timeout origin."""
    diagnostics = self.wrapper._diagnostics
    diagnostics.connection_requested(0)
    diagnostics.local_failure('connect', broker_index=1, reason='private-setup-marker')
    self.now = 10
    before_close = diagnostics.snapshot()
    self.assertEqual(before_close['connack_timeout_origin'], {'broker_slot': 1, 'client_generation': 1})
    self.assertEqual(before_close['last_local_setup_failure'], {'broker_slot': 2, 'reason': 'connect_failed'})
    diagnostics.disconnected(final=True)
    self.now = 20
    after_close = diagnostics.snapshot()
    self.assertIsNone(after_close['connack_timeout_origin'])
    self.assertIsNone(after_close['last_local_setup_failure'])

  def test_post_client_local_failure_only_cancels_its_own_watch(self):
    """A closed socket clears its own watch but cannot clear an earlier generation's watch."""
    diagnostics = self.wrapper._diagnostics
    diagnostics.connection_requested(0, port=1883)
    diagnostics.local_failure('connect', reason='tcp_connection_refused')
    self.now = 10
    self.assertEqual(diagnostics.snapshot()['connection_state'], 'failed')
    diagnostics.connection_requested(0, port=1883)
    diagnostics.disconnected(final=False)
    diagnostics.connection_requested(1, port=1883)  # Deliberately use the same monotonic time.
    diagnostics.local_failure('connect', reason='tcp_connection_refused')
    self.now = 20
    self.assertEqual(diagnostics.snapshot()['connection_state'], 'timed_out')
    logs = self._captured_logs()
    self.assertEqual(logs.count('CONNACK timeout'), 1)
    self.assertIn('CONNACK timeout channel=', logs)
    self.assertIn('generation=2 broker_candidate=1 wait_seconds=10', logs)

  def test_missing_port_returns_failed_connection_result(self):
    """Malformed local config remains inside the normal connection retry boundary."""
    self.wrapper._mqttc = None
    self.wrapper._config.pop(COMMS.PORT)
    result = self.wrapper.server_connect(max_retries=1)
    self.assertFalse(result['has_connection'])
    self.assertIn('client_setup_failed', result['msg'])
    self.assertEqual(self.wrapper.get_receive_diagnostics()['broker_slot'], 1)

  def test_repeated_disconnect_resolves_only_for_local_log_and_keeps_mqtt_progress(self):
    """DNS sampling uses the disconnected generation and leaves callbacks and other logs live."""
    resolver_entered = Event()
    finish_resolving = Event()
    next_channel_logged = Event()
    resolved_loss_logged = Event()
    self.wrapper._active_host = 'first-broker.example'
    old_client = self.client
    current_client = _FakeMqttClient()

    def resolve(host, *args, **kwargs):
      self.assertEqual(host, 'failover-broker.example')
      resolver_entered.set()
      finish_resolving.wait(2)
      return [(socket.AF_INET6, socket.SOCK_STREAM, 0, '', ('2001:db8::10', 1883, 0, 0))]

    def sink(message, *args, **kwargs):
      if 'independent channel progress' in message:
        next_channel_logged.set()
      if 'failover-broker.example:1883' in message and '[2001:db8::10]:1883' in message:
        resolved_loss_logged.set()

    self.wrapper.log.P.side_effect = sink
    with mock.patch('socket.getaddrinfo', side_effect=resolve) as dns:
      self.wrapper._client_endpoint = 'first-broker.example:1883'
      self.wrapper._callback_on_disconnect(old_client, None, 128)
      dns.assert_not_called()
      self.wrapper._mqttc = current_client
      self.wrapper._active_host = 'failover-broker.example'
      self.wrapper._client_endpoint = 'failover-broker.example:1883'
      callback = Thread(target=self.wrapper._callback_on_disconnect, args=(current_client, None, 128), daemon=True)
      callback.start()
      try:
        callback.join(0.5)
        self.assertFalse(callback.is_alive())
        self.assertIsNone(self.wrapper.connection)
        self.assertTrue(resolver_entered.wait(0.5))
        self.wrapper._active_host = 'next-broker.example'
        other_wrapper = _wrapper()
        self.addCleanup(other_wrapper.release)
        other_wrapper.log.P = sink
        other_wrapper._diagnostics.log_status('independent channel progress')
        self.assertTrue(next_channel_logged.wait(0.5))
      finally:
        finish_resolving.set()
        callback.join(1)
      self.assertTrue(resolved_loss_logged.wait(1))
    self.assertNotIn('failover-broker.example', str(self.wrapper.get_connection_issues()))
    self.assertNotIn('next-broker.example', self._captured_logs())

  def test_slow_disconnect_dns_times_out_once_and_rejects_additional_work(self):
    """A stalled native resolver leaves one in-flight job and reports a bare endpoint by deadline."""
    resolver = _DisconnectResolver()
    entered = Event()
    finish = Event()
    reported = Event()
    reports = []

    def resolve(*args, **kwargs):
      entered.set()
      finish.wait(2)
      return [(socket.AF_INET, socket.SOCK_STREAM, 0, '', ('127.0.0.1', 0))]

    def report(endpoint):
      reports.append(endpoint)
      reported.set()

    with mock.patch('ratio1.comm.mqtt_diagnostics.Timer', Timer), \
         mock.patch('ratio1.comm.mqtt_diagnostics._DISCONNECT_DNS_SECONDS', 0.1), \
         mock.patch('socket.getaddrinfo', side_effect=resolve) as dns:
      try:
        self.assertTrue(resolver.submit('broker.example', '1883', report))
        self.assertTrue(entered.wait(0.5))
        self.assertTrue(reported.wait(0.5))
        self.assertFalse(resolver.submit('another.example', '1883', report))
      finally:
        finish.set()
      deadline = monotonic() + 1
      while resolver._slot.locked() and monotonic() < deadline:
        sleep(0.005)
      self.assertFalse(resolver._slot.locked())
      self.assertEqual(reports, [None])
      dns.assert_called_once()

  def test_dns_answer_cannot_echo_a_configured_credential(self):
    """IP-shaped credential values are excluded from optional resolved addresses."""
    loss_logged = Event()
    credential = '2001:db8::40'
    self.wrapper._config[COMMS.PASS] = credential
    self.wrapper._disconnected_counter = 1
    self.wrapper._client_endpoint = 'broker.example:1883'

    def sink(message, *args, **kwargs):
      if 'Broker broker.example:1883.' in message:
        loss_logged.set()

    self.wrapper.log.P.side_effect = sink
    answer = [(socket.AF_INET6, socket.SOCK_STREAM, 0, '', (credential, 0, 0, 0))]
    with mock.patch('socket.getaddrinfo', return_value=answer) as dns:
      self.wrapper._callback_on_disconnect(self.client, None, 128)
      self.assertTrue(loss_logged.wait(1))
      dns.assert_called_once()
    self.assertNotIn(credential, self._captured_logs())

  def test_connection_issue_details_pair_legacy_timestamps_and_hide_unknown_metadata(self):
    """Strict typed disconnect details share bounded legacy ordering and same-second updates."""
    cases = (
      ('first', 0, {'kind': 'graceful', 'code': 0}),
      ('second', 7, {'kind': 'unexpected', 'code': 7}),
      ('second', True, {'kind': 'unknown', 'code': None}),
      ('third', 256, {'kind': 'unknown', 'code': None}),
      ('fourth', 'private-reason-marker', {'kind': 'unknown', 'code': None}),
    )
    expected = {}
    self.wrapper._active_host = '127.0.0.1'  # Literal IPs need no DNS lookup.
    for timestamp, reason, typed in cases:
      client = _FakeMqttClient()
      self.wrapper._mqttc = client
      with mock.patch('ratio1.comm.mqtt_wrapper.strftime', return_value=timestamp):
        self.wrapper._callback_on_disconnect(client, None, reason)
        self.wrapper._callback_on_disconnect(client, None, 0)  # Retired generation is ignored.
      expected[timestamp] = typed
    self.assertEqual(self.wrapper.get_connection_issue_details(), expected)
    self.assertEqual(list(self.wrapper.get_connection_issues()), list(expected))
    self.assertEqual(self.wrapper.get_connection_issues()['first'], 'Graceful disconnect.')
    self.assertNotIn('private-reason-marker', self._captured_logs())

  def test_local_subscribe_failure_reason_distinguishes_invalid_input_rc_and_suback(self):
    """Pre-MID outcomes are independently observable and later grants still confirm reception."""
    self.client.subscribe = mock.Mock(side_effect=[
      ValueError('private-filter-marker'), (4, None), (0, 11), (0, 12),
    ])
    invalid = self.wrapper.subscribe(max_retries=1)
    self.assertFalse(invalid['has_connection'])
    self.assertIn('MQTT subscribe input is invalid', invalid['msg'])
    self.assertEqual(self.wrapper.get_receive_diagnostics()['last_failure_reason'], 'subscribe_invalid_input')
    local_rc = self.wrapper.subscribe(max_retries=1)
    self.assertFalse(local_rc['has_connection'])
    self.assertIn('code=4', local_rc['msg'])
    self.assertEqual(self.wrapper.get_receive_diagnostics()['last_failure_reason'], 'subscribe_paho_rejected_code_4')
    self.assertNotIn('subscription request', self._captured_logs())
    self.assertTrue(self.wrapper.subscribe(max_retries=1)['has_connection'])
    self.wrapper._callback_on_subscribe(self.client, None, 11, [128])
    self.assertEqual(self.wrapper.get_receive_diagnostics()['last_failure_reason'], 'suback_rejected')
    self.assertTrue(self.wrapper.subscribe(max_retries=1)['has_connection'])
    self.wrapper._callback_on_subscribe(self.client, None, 12, [0])
    self.assertEqual(self.wrapper.get_receive_diagnostics()['subscription_state'], 'confirmed')
    self.assertNotIn('private-filter-marker', str((invalid, local_rc)) + self._captured_logs())

  def test_lookup_failures_emit_bounded_fixed_notice_and_preserve_legacy_override(self):
    """Fresh stock misses and load errors are visible without selector text or log floods."""
    log = mock.Mock()
    log.camel_to_snake.side_effect = str.lower
    log.get_all_subfolders.return_value = []
    formatter_wrapper = IOFormatterWrapper(log=log)
    inbound = lambda marker: formatter_wrapper.get_required_formatter_from_payload({PAYLOAD_DATA.EE_FORMATTER: marker})
    missing = 'Inbound formatter is unavailable.'
    load_failed = 'Could not load the inbound formatter.'
    with mock.patch('ratio1.plugins_manager_mixin.importlib.util.find_spec', return_value=None) as find_spec:
      for _ in range(2):
        self.assertIsNone(inbound('private-missing-marker'))
      self.assertEqual(find_spec.call_count, 1)
      for index in range(12):
        self.assertIsNone(inbound(f'private-rotating-{index}'))
    with mock.patch('ratio1.plugins_manager_mixin.importlib.util.find_spec', return_value=SimpleNamespace(loader=True)), \
         mock.patch('ratio1.plugins_manager_mixin.importlib.import_module', side_effect=RuntimeError('private-import-marker')):
      self.assertIsNone(inbound('private-load-marker'))
    self.assertEqual(log.P.call_args_list, [mock.call(missing, color='r'), mock.call(load_failed, color='r')])
    self.assertNotIn('private-', str(log.D.call_args_list))

    class LegacyFormatterWrapper(IOFormatterWrapper):
      def _get_plugin_class(self, name):
        return lambda log, signature: signature

    legacy = LegacyFormatterWrapper(log=log)
    self.assertEqual(legacy.get_required_formatter_from_payload({PAYLOAD_DATA.EE_FORMATTER: 'inbound'}), 'inbound')
    self.assertEqual(legacy.get_formatter_by_name('local'), 'local')

  def test_callback_failure_distinguishes_decode_from_app_callback(self):
    """Existing debug notice and queue outcome retain a fixed, actionable failing stage."""
    session = MqttSession.__new__(MqttSession)
    session._GenericSession__running_callback_threads = False
    session._callback_outcomes_lock = Lock()
    session._callback_outcomes = {'notification': {'processed': 0, 'processing_failed': 0}}
    session.D = mock.Mock()
    session.filter_workers = None
    session.own_pipelines = []
    session._GenericSession__open_transactions_lock = Lock()
    session._GenericSession__open_transactions = []
    session.formatter_wrapper = SimpleNamespace(
      get_required_formatter_from_payload=mock.Mock(
        side_effect=[RuntimeError('private-decode-marker'), SimpleNamespace(decode_output=lambda envelope: {})],
      ),
    )
    session.custom_on_notification = mock.Mock(side_effect=RuntimeError('private-app-marker'))
    buffer = ObservableMessageBuffer(capacity=2)
    buffer.append('{}')
    buffer.append('{}')
    session._GenericSession__handle_messages(buffer, session._GenericSession__on_notification, 'notification')
    logs = str(session.D.call_args_list)
    self.assertEqual(session._callback_outcomes['notification']['processing_failed'], 2)
    self.assertIn('stage=decode', logs)
    self.assertIn('stage=application_callback', logs)
    self.assertNotIn('private-', logs)

  def test_nested_instance_callback_and_internal_dispatch_keep_distinct_stages(self):
    """A real routed instance callback and a transaction failure have different origins."""
    session = MqttSession.__new__(MqttSession)
    session._GenericSession__running_callback_threads = False
    session._callback_outcomes_lock = Lock()
    session._callback_outcomes = {'notification': {'processed': 0, 'processing_failed': 0}}
    session.D = mock.Mock()
    session.filter_workers = None
    session.custom_on_notification = None
    session._GenericSession__parse_message = lambda envelope: envelope
    session._GenericSession__open_transactions_lock = Lock()
    transaction = mock.Mock()
    transaction.handle_notification.side_effect = RuntimeError('private-transaction-marker')
    session._GenericSession__open_transactions = [transaction]
    pipeline = Pipeline.__new__(Pipeline)
    pipeline.node_addr = 'test-node'
    pipeline.name = 'test-pipeline'
    pipeline.on_notification_callbacks = []
    user_callback = mock.Mock(side_effect=RuntimeError('private-instance-marker'))
    instance = Instance(log=session.D, pipeline=pipeline, instance_id='test-instance', signature='TEST', on_notification=user_callback)
    pipeline.lst_plugin_instances = [instance]
    session.own_pipelines = [pipeline]
    buffer = ObservableMessageBuffer(capacity=2)
    buffer.append(json.dumps({
      PAYLOAD_DATA.EE_SENDER: pipeline.node_addr,
      PAYLOAD_DATA.EE_PAYLOAD_PATH: [pipeline.node_addr, pipeline.name, instance.signature, instance.instance_id],
    }))
    buffer.append('{}')
    session._GenericSession__handle_messages(buffer, session._GenericSession__on_notification, 'notification')
    errors = [call.args[0] for call in session.D.call_args_list if 'Failed to process' in call.args[0]]
    self.assertEqual(len(errors), 2)
    self.assertIn('stage=application_callback', errors[0])
    self.assertIn('stage=dispatch', errors[1])
    self.assertNotIn('private-', str(errors))
    self.assertEqual(session._callback_outcomes['notification']['processing_failed'], 2)
    user_callback.assert_called_once()
    self.assertIs(user_callback.call_args.args[0], pipeline)
    transaction.handle_notification.assert_called_once()

  def test_partial_destination_failure_reports_bounded_positions(self):
    """Partial resolution keeps valid routes and shows only a few positions of invalid inputs."""
    session = MqttSession.__new__(MqttSession)
    session.P = mock.Mock()
    session.name = 'test'
    session.bc_engine = mock.Mock(address='local-address')
    session._GenericSession__get_node_address = lambda address: 'known' if address == 'valid' else None
    markers = [f'private-position-{index}' for index in range(16)]
    markers.insert(1, 'valid')
    result = session._GenericSession__prepare_message({}, encrypt_message=False, destination=markers)
    self.assertEqual(result[PAYLOAD_DATA.EE_DESTINATION], ['known'])
    logs = str(session.P.call_args_list)
    self.assertIn('positions 1, 3, 4', logs)
    self.assertIn('more', logs)
    self.assertNotIn('private-position-', logs)

  def test_log_queue_is_bounded_and_retires_after_release(self):
    """A blocked sink cannot exhaust memory or prevent stop and subsequent cleanup."""
    other = _wrapper(receive=True)
    other._mqttc = _FakeMqttClient()
    self.addCleanup(other.release)
    self._captured_logs()
    capacity = mock.patch('ratio1.comm.mqtt_diagnostics.DIAGNOSTIC_LOG_CAPACITY', 4)
    capacity.start()
    self.addCleanup(capacity.stop)
    entered_log = Event()
    unblock_log = Event()
    teardown_completed = Event()
    drained = []

    def log_event(message, **kwargs):
      if 'blocked test status' in message:
        entered_log.set()
        unblock_log.wait(3)
      drained.append(message)

    def flood_and_release():
      for index in range(10):
        self.wrapper._diagnostics.log_status(f'queued test status {index}')
      other.subscribe(max_retries=1)
      other._callback_on_subscribe(other._mqttc, None, 2, [1])
      other._callback_on_message(other._mqttc, None, SimpleNamespace(topic='synthetic', payload=b'valid'))
      self.wrapper.release()
      teardown_completed.set()

    self.wrapper.log.P = log_event
    self.wrapper._diagnostics.log_status('blocked test status')
    producer = Thread(target=flood_and_release, daemon=True)
    try:
      self.assertTrue(entered_log.wait(1))
      worker = _DIAGNOSTIC_LOG_DISPATCHER._worker
      producer.start()
      self.assertTrue(teardown_completed.wait(0.5))
      self.assertIsNone(self.wrapper.connection)
      self.assertIs(_DIAGNOSTIC_LOG_DISPATCHER._worker, worker)
      self.assertEqual(len(_DIAGNOSTIC_LOG_DISPATCHER._events), 4)
      self.assertEqual(self.wrapper.get_receive_diagnostics()['diagnostic_logs_dropped'], 7)
      other_status = other.get_receive_diagnostics()
      self.assertEqual(other_status['subscription_state'], 'confirmed')
      self.assertEqual(other_status['received_count'], 1)
      self.assertEqual(other_status['diagnostic_logs_dropped'], 3)
    finally:
      unblock_log.set()
      if producer.ident is not None:
        producer.join(1)
    worker.join(2)
    self.assertFalse(worker.is_alive())
    self.assertIsNone(_DIAGNOSTIC_LOG_DISPATCHER._worker)
    self.assertEqual([msg.rsplit(' ', 1)[-1] for msg in drained[1:]], ['0', '1', '2', '3'])

  def test_many_wrappers_reuse_one_diagnostic_writer(self):
    """A blocked sink cannot allocate another logging worker for each wrapper."""
    self._captured_logs()
    entered_log = Event()
    unblock_log = Event()

    def log_event(message, **kwargs):
      if 'blocked test status' in message:
        entered_log.set()
        unblock_log.wait(3)

    self.wrapper.log.P = log_event
    self.wrapper._diagnostics.log_status('blocked test status')
    try:
      self.assertTrue(entered_log.wait(1))
      worker = _DIAGNOSTIC_LOG_DISPATCHER._worker
      for _ in range(220):  # More wrappers than the independent test container's PID limit.
        wrapper = _wrapper()
        self.assertEqual(wrapper.get_receive_diagnostics()['diagnostic_logs_dropped'], 0)
        self.assertIs(_DIAGNOSTIC_LOG_DISPATCHER._worker, worker)
    finally:
      unblock_log.set()
    worker.join(2)
    self.assertFalse(worker.is_alive())
    self.wrapper.log.P = mock.Mock()
    self._captured_logs()  # Enqueue after idle retirement must start a fresh writer.
    self.assertIsNot(_DIAGNOSTIC_LOG_DISPATCHER._worker, worker)

  @unittest.skipUnless('fork' in multiprocessing.get_all_start_methods(), 'requires fork')
  def test_forked_process_with_fresh_wrapper_can_log_when_parent_holds_queue_lock(self):
    """A new wrapper in the child cannot inherit the parent's held dispatcher lock."""
    context = multiprocessing.get_context('fork')
    receiver, sender = context.Pipe(duplex=False)
    self.addCleanup(receiver.close)
    self.addCleanup(sender.close)

    def child_write():
      wrapper = _wrapper()
      written = Event()

      def log_event(message, **kwargs):
        if 'fresh child diagnostic' in message:
          written.set()

      wrapper.log.P = log_event
      wrapper._diagnostics.log_status('fresh child diagnostic')
      sender.send(written.wait(1))
      sender.close()

    process = context.Process(target=child_write)
    try:
      with _DIAGNOSTIC_LOG_DISPATCHER._condition:
        process.start()
        self.assertTrue(receiver.poll(2), 'child waited for the inherited dispatcher lock')
        self.assertTrue(receiver.recv())
    finally:
      if process.is_alive():
        process.join(1)
      if process.is_alive():
        process.terminate()
        process.join(1)
    self.assertEqual(process.exitcode, 0)

  def test_blocked_suback_logger_does_not_delay_waiter_delivery_or_status(self):
    """SUBACK, buffer admission and reentrant status reads stay independent of the logger."""
    self.wrapper._require_suback = True
    entered_log = Event()
    unblock_log = Event()
    ack_completed = Event()
    subscribe_completed = Event()
    delivery_completed = Event()
    log_completed = Event()
    outcomes = []
    observed = []

    def log_event(message, **kwargs):
      if 'MQTT SUBACK accepted' not in message:
        return
      entered_log.set()
      unblock_log.wait(3)
      if ack_completed.wait(0.2):  # Avoid trapping the old implementation in a permanent deadlock.
        observed.append((self.wrapper.connection, self.wrapper.get_receive_diagnostics()['subscription_state']))
      log_completed.set()
      raise RuntimeError('synthetic sink failure')

    def subscribe():
      outcomes.append(self.wrapper.subscribe(max_retries=1, ack_timeout=2))
      subscribe_completed.set()

    def acknowledge():
      self.wrapper._callback_on_subscribe(self.client, None, 2, [1])
      ack_completed.set()

    def deliver():
      self.wrapper._callback_on_message(
        self.client, None, SimpleNamespace(topic='sensitive-route/first', payload=b'valid'),
      )
      delivery_completed.set()

    self.wrapper.log.P = log_event
    subscriber = Thread(target=subscribe, daemon=True)
    subscriber.start()
    deadline = monotonic() + 1
    while monotonic() < deadline:
      with self.wrapper._subscription_lock:
        if self.wrapper._pending_subacks:
          break
      sleep(0.005)
    else:
      self.fail('subscription waiter did not start')
    ack = Thread(target=acknowledge, daemon=True)
    delivery = Thread(target=deliver, daemon=True)
    ack.start()
    try:
      self.assertTrue(entered_log.wait(1))
      delivery.start()
      self.assertTrue(ack_completed.wait(0.5), 'broker callback waited for the diagnostic sink')
      self.assertTrue(subscribe_completed.wait(0.5), 'SUBACK waiter depended on logging')
      self.assertTrue(delivery_completed.wait(0.5), 'queue admission depended on logging')
    finally:
      unblock_log.set()
      ack.join(1)
      subscriber.join(1)
      if delivery.ident is not None:
        delivery.join(1)
    self.assertTrue(log_completed.wait(1))
    self.assertEqual(observed, [(self.client, 'confirmed')])
    self.assertTrue(outcomes[0]['has_connection'])
    self.assertEqual(list(self.wrapper._recv_buff), ['valid'])

  def test_early_suback_does_not_wait_for_its_diagnostic(self):
    """An acknowledgement during Paho's subscribe call satisfies the later waiter."""
    self.wrapper._require_suback = True
    entered_log = Event()
    unblock_log = Event()
    subscribe_completed = Event()
    outcomes = []

    def log_event(message, **kwargs):
      if 'MQTT SUBACK accepted' in message:
        entered_log.set()
        unblock_log.wait(3)

    def immediate_suback(**kwargs):
      self.wrapper._callback_on_subscribe(self.client, None, 2, [1])
      return 0, 2

    def subscribe():
      outcomes.append(self.wrapper.subscribe(max_retries=1, ack_timeout=1))
      subscribe_completed.set()

    self.wrapper.log.P = log_event
    self.client.subscribe = immediate_suback
    subscriber = Thread(target=subscribe, daemon=True)
    subscriber.start()
    try:
      self.assertTrue(entered_log.wait(1))
      self.assertTrue(subscribe_completed.wait(0.5), 'early SUBACK waiter depended on logging')
    finally:
      unblock_log.set()
      subscriber.join(1)
    self.assertTrue(outcomes[0]['has_connection'])

  def test_disconnect_completes_when_logger_timestamp_and_sink_raise(self):
    """Transport teardown cannot call overridable logging code from a callback lock."""
    self.wrapper.log.time_to_str = mock.Mock(side_effect=RuntimeError('synthetic timestamp failure'))
    self.wrapper.log.P = mock.Mock(side_effect=RuntimeError('synthetic sink failure'))
    self.wrapper._callback_on_disconnect(self.client, None, None, 128)
    self.assertIsNone(self.wrapper.connection)
    self.assertEqual(len(self.wrapper.get_connection_issues()), 1)
    self.assertEqual(self.client.disconnect_calls, 1)
    self.assertEqual(self.client.loop_stop_calls, 1)

  def test_first_success_cannot_erase_a_later_mid_on_the_same_filter(self):
    """Each request retains its deadline when an earlier initial request succeeds."""
    self.wrapper.subscribe(max_retries=1)
    self.now = 3
    self.client.subscribe_mid = 3
    self.wrapper.subscribe(max_retries=1)
    self.now = 4
    self.wrapper._callback_on_subscribe(self.client, None, 2, [1])
    state = self.wrapper.get_receive_diagnostics()
    self.assertEqual(state['subscription_state'], 'confirmed')
    self.assertEqual(state['subscription_refresh_pending'], 1)
    self.now = 12.999
    self.assertFalse(self.wrapper.get_receive_diagnostics()['subscription_refresh_timed_out'])
    self.now = 13
    state = self.wrapper.get_receive_diagnostics()
    self.assertEqual(state['subscription_state'], 'confirmed')
    self.assertTrue(state['subscription_refresh_timed_out'])
    self.now = 14
    self.wrapper._callback_on_subscribe(self.client, None, 3, [1])
    self.assertEqual(self.wrapper.get_receive_diagnostics()['subscription_refresh_pending'], 0)

  def test_standalone_periodicity_uses_effective_full_network_routes(self):
    """Full-network policy requires a fixed broadcast filter that is actually subscribed."""
    session = MqttSession.__new__(MqttSession)
    session._heartbeats_communicator = self.wrapper
    session._heartbeat_observation_config = HeartbeatObservationConfig.from_values(mode='full_network')
    self.wrapper.recv_channel_name = COMMS.COMMUNICATION_CTRL_CHANNEL
    session._config = self.wrapper._config
    session._config[COMMS.COMMUNICATION_CTRL_CHANNEL] = {
      COMMS.TOPIC: 'custom/ctrl',
      COMMS.TARGETED_TOPIC: 'custom/ctrl/{}',
    }
    for topics, expected in (
      (('custom/ctrl',), True),
      (('custom/ctrl', 'custom/ctrl/peer'), True),
      (('custom/ctrl/peer',), False),
      ((), False),
      (('custom/#',), False),
    ):
      with self.subTest(topics=topics):
        self.wrapper._explicit_recv_topics = topics
        session._refresh_heartbeat_subscription_topics()
        self.wrapper.subscribe(max_retries=1)
        self.assertEqual(self.wrapper.get_receive_diagnostics()['periodic_receive'], expected)

  def test_standalone_full_network_templated_primary_is_targeted_only(self):
    """A per-peer placeholder remaining after root resolution must not arm silence."""
    session = MqttSession.__new__(MqttSession)
    session._heartbeat_observation_config = HeartbeatObservationConfig.from_values(mode='full_network')
    session._config = {
      COMMS.EE_ADDR: 'peer',
      COMMS.QOS: 1,
      COMMS.COMMUNICATION_CTRL_CHANNEL: {COMMS.TOPIC: 'custom/ctrl/{}'},
    }
    session.log = self.wrapper.log
    session.name = 'synthetic-session'
    session._verbosity = 1
    session._payload_messages = []
    session._hb_messages = []
    session._notif_messages = []
    with mock.patch.object(GenericSession, 'startup', return_value=None):
      session.startup()
    self.addCleanup(session._communication_close)
    session._refresh_heartbeat_subscription_topics()
    heartbeat = session._heartbeats_communicator
    heartbeat._mqttc = _FakeMqttClient()
    self.assertTrue(heartbeat.subscribe(max_retries=1)['has_connection'])
    self.assertEqual(heartbeat.get_recv_channel_topics(), ['custom/ctrl/peer'])
    self.assertFalse(heartbeat.get_receive_diagnostics()['periodic_receive'])

  def test_broker_correlation_exposes_only_the_standard_generated_suffix(self):
    """The known SDK generator can be correlated with the full on-wire ID."""
    class LocalLogger(BaseLogger):
      def __init__(self):
        self.P = mock.Mock()

    for logger, expected_suffix in ((LocalLogger(), True), (mock.Mock(), False)):
      with self.subTest(expected_suffix=expected_suffix):
        if not expected_suffix:
          logger.get_unique_id.return_value = 'dontshow'  # Valid shape from an untrusted source.
        self.wrapper.log = logger
        self.wrapper._connection_name = 'private-configured-client-prefix'
        with mock.patch('ratio1.comm.mqtt_wrapper.mqtt.Client') as client_factory:
          client = client_factory.return_value
          client._thread = None
          client.loop_start.side_effect = lambda: self.wrapper._callback_on_connect(client, None, {}, 0)
          self.assertTrue(self.wrapper.server_connect(max_retries=1)['has_connection'])
          wire_id = client_factory.call_args.kwargs['client_id']
          snapshot = self.wrapper.get_receive_diagnostics()
          logs = self._captured_logs(logger)
          if expected_suffix:
            suffix = snapshot['client_id_suffix']
            self.assertTrue(wire_id.endswith(f'_{suffix}'))
            self.assertIn(f'client_id_suffix={suffix}', logs)
          else:
            self.assertIsNone(snapshot['client_id_suffix'])
            self.assertIn(f"generation={snapshot['client_generation']}", logs)
            self.assertNotIn('dontshow', logs)
          self.assertNotIn(wire_id, logs)
          self.assertNotIn('private-configured-client-prefix', logs)

  def test_missing_connack_crosses_retired_clients_and_recovers(self):
    """The deadline survives short retries, while discarded clients cannot clear it."""
    self.wrapper._diagnostics.connection_requested(0, 1883)
    old_client = self.client
    self.now = 2
    self.wrapper.release(expected_client=old_client)
    self.wrapper._mqttc = _FakeMqttClient()
    self.wrapper._diagnostics.connection_requested(1, 1883)
    self.now = 9.999
    self.assertEqual(self.wrapper.get_receive_diagnostics()['connection_state'], 'connecting')
    self.now = 10
    self.assertEqual(self.wrapper.get_receive_diagnostics()['connection_state'], 'timed_out')
    self.now = 11
    self.wrapper._callback_on_connect(old_client, None, {}, 0)
    self.wrapper.check_receive_diagnostics()
    self.wrapper._callback_on_connect(self.wrapper._mqttc, None, {}, SimpleNamespace(value=0))
    state = self.wrapper.get_receive_diagnostics()
    self.assertEqual(state['connection_state'], 'connected')
    self.assertEqual(state['broker_slot'], 2)
    self.assertEqual(state['reconnect_count'], 0)
    self.assertEqual(state['last_failure_reason'], 'connack_timeout')
    logs = self._captured_logs()
    self.assertEqual(logs.count('MQTT CONNACK timeout'), 1)
    self.assertEqual(logs.count('MQTT connection recovered'), 1)

  def test_reconnection_clears_deliveries_but_retains_totals(self):
    """Old callbacks and late processing cannot become new session delivery evidence."""
    self.wrapper._diagnostics.connection_requested(0)
    self.wrapper._callback_on_connect(self.client, None, {}, 0)
    message = SimpleNamespace(payload=b'data', topic='sensitive-route/id')
    self.wrapper._callback_on_message(self.client, None, message)
    self.wrapper.release(expected_client=self.client)
    replacement = _FakeMqttClient()
    self.wrapper._mqttc = replacement
    self.wrapper._diagnostics.connection_requested(1)
    self.wrapper._callback_on_connect(replacement, None, {}, 0)
    self.wrapper._callback_on_message(self.client, None, message)
    self.wrapper.record_receive_processed()
    current = self.wrapper.get_receive_diagnostics()
    self.assertEqual(current['received_count'], 0)
    self.assertIsNone(current['first_received_at'])
    self.assertIsNone(current['last_received_at'])
    self.assertEqual(current['received_total'], 1)
    self.assertEqual(current['processed_count'], 1)
    self.assertEqual(current['reconnect_count'], 1)
    self.wrapper._callback_on_message(replacement, None, message)
    self.assertEqual(self._captured_logs().count('MQTT first delivery'), 2)

  def test_rejected_connack_keeps_its_reason_after_disconnect(self):
    """Paho may close a connection immediately after the broker rejects it."""
    self.wrapper.log.time_to_str = lambda: 'time'
    self.wrapper._diagnostics.connection_requested(0)
    self.wrapper._callback_on_connect(self.client, None, {}, SimpleNamespace(value=135))
    self.wrapper._callback_on_disconnect(self.client, None, None, SimpleNamespace(value=128))
    state = self.wrapper.get_receive_diagnostics()
    self.assertEqual(state['connection_state'], 'rejected')
    self.assertEqual(state['last_failure_reason'], 'connack_rejected')

  def test_late_suback_rejection_leaves_newer_request_pending(self):
    """A refused old MID must not erase the deadline for a still-pending retry."""
    self.wrapper.subscribe(max_retries=1)
    self.client.subscribe_mid = 3
    self.now = 3
    self.wrapper.subscribe(max_retries=1)
    self.now = 4
    self.wrapper._callback_on_subscribe(self.client, None, 2, [128])
    self.assertEqual(self.wrapper.get_receive_diagnostics()['subscription_state'], 'pending')
    self.now = 10
    self.assertEqual(self.wrapper.get_receive_diagnostics()['subscription_state'], 'pending')
    self.now = 13
    self.assertEqual(self.wrapper.get_receive_diagnostics()['subscription_state'], 'timed_out')

  def test_suback_deadline_and_rejection_are_observed_with_legacy_readiness(self):
    """A successful local handoff neither confirms a subscription nor obscures a refusal."""
    self.assertTrue(self.wrapper.subscribe(max_retries=1)['has_connection'])
    self.now = 9.999
    self.assertEqual(self.wrapper.get_receive_diagnostics()['subscription_state'], 'pending')
    self.now = 10
    self.assertEqual(self.wrapper.get_receive_diagnostics()['subscription_state'], 'timed_out')
    self.now = 11
    self.wrapper._callback_on_subscribe(self.client, None, 2, [SimpleNamespace(value=128)])
    self.assertEqual(self.wrapper.get_receive_diagnostics()['last_failure_reason'], 'suback_rejected')
    self.client.subscribe_mid = 3
    self.wrapper.subscribe(max_retries=1)
    self.wrapper._callback_on_subscribe(self.client, None, 3, [1])
    self.assertEqual(self.wrapper.get_receive_diagnostics()['subscription_state'], 'confirmed')
    logs = self._captured_logs()
    self.assertEqual(logs.count('MQTT SUBACK timeout'), 1)
    self.assertEqual(logs.count('MQTT subscription recovered'), 1)
    self.assertIn('requested_qos=2', logs)
    self.assertIn('granted_qos=1', logs)
    self.assertNotIn('sensitive-route', logs)

  def test_early_suback_and_preconfirmation_delivery_are_counted(self):
    """A PUBLISH may precede the SUBACK, and the callback may beat handoff registration."""
    def immediate_subscribe(**kwargs):
      self.wrapper._callback_on_message(
        self.client, None, SimpleNamespace(topic='sensitive-route/id', payload=b'\xff'),
      )
      self.now = 9.9
      self.wrapper._callback_on_subscribe(self.client, None, 2, [0])
      self.now = 10.1  # The observed acknowledgement preceded the deadline.
      return 0, 2

    self.client.subscribe = immediate_subscribe
    self.wrapper.subscribe(max_retries=1)
    result = self.wrapper.get_receive_diagnostics()
    self.assertEqual(result['received_count'], 1)
    self.assertEqual(result['processed_count'], 0)
    self.assertEqual(result['subscription_state'], 'confirmed')
    logs = self._captured_logs()
    self.assertIn('topic=route-1 bytes=1 subscription=pending', logs)
    self.assertNotIn('elapsed_since_suback_seconds=', logs)
    self.assertNotIn('SUBACK timeout', logs)

  def test_first_delivery_uses_each_filters_suback(self):
    """Two filters see independent SUBACK times, including pre-confirmation delivery."""
    self.wrapper._explicit_recv_topics = ('sensitive-route/first', 'sensitive-route/second')
    mids = iter((1, 2))
    self.client.subscribe = mock.Mock(side_effect=lambda **kwargs: (0, next(mids)))
    self.wrapper.subscribe(max_retries=1)
    self.now = 1
    self.wrapper._callback_on_subscribe(self.client, None, 1, [1])
    self.now = 3
    first = SimpleNamespace(topic='sensitive-route/first', payload=b'first')
    second = SimpleNamespace(topic='sensitive-route/second', payload=b'second')
    self.wrapper._callback_on_message(self.client, None, first)
    self.now = 4
    self.wrapper._callback_on_message(self.client, None, second)
    self.assertEqual(self.wrapper.get_receive_diagnostics()['subscription_state'], 'pending')
    self.now = 5
    self.wrapper._callback_on_subscribe(self.client, None, 2, [1])
    self.wrapper._callback_on_message(self.client, None, second)
    logs = self._captured_logs()
    self.assertIn('topic=route-1 bytes=5 elapsed_since_suback_seconds=2.000', logs)
    self.assertIn('topic=route-2 bytes=6 subscription=pending', logs)
    self.assertEqual(logs.count('MQTT first delivery'), 2)
    self.assertEqual(self.wrapper.get_receive_diagnostics()['received_count'], 3)

  def test_each_outstanding_filter_has_its_own_timeout_and_recovery(self):
    """One recovering route cannot suppress a later deadline on another route."""
    self.wrapper._explicit_recv_topics = ('sensitive-route/first', 'sensitive-route/second')
    mids = iter((1, 2))

    def staggered_subscribe(**kwargs):
      mid = next(mids)
      if mid == 1:
        self.now = 4  # Start the second request later than the first.
      return 0, mid

    self.client.subscribe = staggered_subscribe
    self.wrapper.subscribe(max_retries=1)
    self.now = 10
    self.assertEqual(self.wrapper.get_receive_diagnostics()['subscription_state'], 'timed_out')
    self.now = 11
    self.wrapper._callback_on_subscribe(self.client, None, 1, [1])
    self.assertEqual(self.wrapper.get_receive_diagnostics()['subscription_state'], 'pending')
    self.now = 14
    self.assertEqual(self.wrapper.get_receive_diagnostics()['subscription_state'], 'timed_out')
    self.now = 15
    self.wrapper._callback_on_subscribe(self.client, None, 2, [1])
    self.assertEqual(self.wrapper.get_receive_diagnostics()['subscription_state'], 'confirmed')
    logs = self._captured_logs()
    self.assertEqual(logs.count('MQTT SUBACK timeout'), 2)
    self.assertEqual(logs.count('MQTT subscription recovered'), 2)
    self.assertIn('topic=route-1 wait_seconds=10', logs)
    self.assertIn('topic=route-2 wait_seconds=10', logs)

  def test_missing_refresh_ack_keeps_the_existing_grant(self):
    """A repeated subscribe has a fresh deadline without invalidating the active filter."""
    self.wrapper.subscribe(max_retries=1)
    self.wrapper._callback_on_subscribe(self.client, None, 2, [1])
    self.now = 1
    self.client.subscribe_mid = 3
    self.wrapper.subscribe(max_retries=1)
    self.now = 10.999
    pending = self.wrapper.get_receive_diagnostics()
    self.assertEqual(pending['subscription_state'], 'confirmed')
    self.assertEqual(pending['subscription_refresh_pending'], 1)
    self.assertFalse(pending['subscription_refresh_timed_out'])
    self.now = 11
    overdue = self.wrapper.get_receive_diagnostics()
    self.assertEqual(overdue['subscription_state'], 'confirmed')
    self.assertTrue(overdue['subscription_refresh_timed_out'])
    self.wrapper._callback_on_message(
      self.client, None, SimpleNamespace(topic='sensitive-route/first', payload=b'valid'),
    )
    self.assertEqual(list(self.wrapper._recv_buff), ['valid'])
    self.now = 12
    self.wrapper.check_receive_diagnostics()
    self.wrapper._callback_on_subscribe(self.client, None, 3, [1])
    recovered = self.wrapper.get_receive_diagnostics()
    self.assertEqual(recovered['subscription_state'], 'confirmed')
    self.assertEqual(recovered['subscription_refresh_pending'], 0)
    self.assertFalse(recovered['subscription_refresh_timed_out'])
    logs = self._captured_logs()
    self.assertEqual(logs.count('MQTT SUBACK timeout'), 1)
    self.assertEqual(logs.count('MQTT subscription recovered'), 1)

  def test_topic_property_failure_does_not_interrupt_payload_admission(self):
    """A topic-decoding error only changes the first-delivery route label."""
    class MalformedTopic:
      payload = b'valid data'

      @property
      def topic(self):
        raise ValueError('synthetic sensitive topic marker')

    self.wrapper._callback_on_message(self.client, None, MalformedTopic())
    self.assertEqual(list(self.wrapper._recv_buff), ['valid data'])
    self.assertEqual(self.wrapper.get_receive_diagnostics()['received_count'], 1)
    logs = self._captured_logs()
    self.assertIn('topic=unmatched bytes=10', logs)
    self.assertNotIn('synthetic sensitive topic marker', logs)

  def test_overlapping_filters_share_one_delivery_count(self):
    """A broker callback may be the first observed match for multiple filters."""
    self.wrapper._explicit_recv_topics = ('sensitive-route/#', 'sensitive-route/+', 'sensitive-route/one')
    mids = iter((1, 2, 3))
    self.client.subscribe = mock.Mock(side_effect=lambda **kwargs: (0, next(mids)))
    self.wrapper.subscribe(max_retries=1)
    for mid in (1, 2, 3):
      self.now = mid
      self.wrapper._callback_on_subscribe(self.client, None, mid, [1])
    self.now = 5
    one = SimpleNamespace(topic='sensitive-route/one', payload=b'data')
    self.wrapper._callback_on_message(self.client, None, one)
    self.assertEqual(self.wrapper.get_receive_diagnostics()['received_count'], 1)
    self.wrapper._callback_on_message(self.client, None, one)
    logs = self._captured_logs()
    self.assertIn('topic=route-1 bytes=4 elapsed_since_suback_seconds=4.000', logs)
    self.assertIn('topic=route-2 bytes=4 elapsed_since_suback_seconds=3.000', logs)
    self.assertIn('topic=route-3 bytes=4 elapsed_since_suback_seconds=2.000', logs)
    self.assertEqual(logs.count('MQTT first delivery'), 3)

  def test_periodic_silence_repeats_only_after_delivery_recovery(self):
    """A late delivery closes one outage and rearms the 60-second watch."""
    self.wrapper.set_periodic_receive(True)
    self.wrapper.subscribe(max_retries=1)
    self.wrapper._callback_on_subscribe(self.client, None, 2, [2])
    self.now = 59.999
    self.assertFalse(self.wrapper.get_receive_diagnostics()['delivery_silent'])
    self.now = 60
    self.assertTrue(self.wrapper.get_receive_diagnostics()['delivery_silent'])
    self.now = 80
    self.wrapper.check_receive_diagnostics()
    message = SimpleNamespace(topic='sensitive-route/id', payload=b'private-buffer-bytes')
    self.wrapper._callback_on_message(self.client, None, message)
    with mock.patch.object(self.wrapper._diagnostics, '_next_deadline') as evaluate:
      for _ in range(500):
        self.wrapper._callback_on_message(self.client, None, message)
      evaluate.assert_not_called()  # Steady-state receipt does not scan subscriptions or reschedule.
    self.now = 139.999
    self.assertFalse(self.wrapper.get_receive_diagnostics()['delivery_silent'])
    self.now = 140
    self.assertTrue(self.wrapper.get_receive_diagnostics()['delivery_silent'])
    logs = self._captured_logs()
    self.assertEqual(logs.count('MQTT receive silence'), 2)
    self.assertEqual(logs.count('MQTT delivery recovered'), 1)
    self.assertEqual(logs.count('MQTT first delivery'), 1)
    self.assertNotIn('sensitive-route', logs)
    self.assertNotIn('private-buffer-bytes', logs)
    self.assertEqual(self.wrapper.get_receive_diagnostics()['received_count'], 501)

  def test_event_driven_and_send_only_routes_keep_the_silence_watch_off(self):
    """Even a confirmed quiet event receiver and a disabled periodic route stay quiet."""
    self.wrapper.subscribe(max_retries=1)
    self.wrapper._callback_on_subscribe(self.client, None, 2, [2])
    send_only = _wrapper()
    self.addCleanup(send_only.release)
    send_only.set_periodic_receive(True)
    self.now = 120
    self.assertFalse(self.wrapper.get_receive_diagnostics()['delivery_silent'])
    self.assertFalse(send_only.get_receive_diagnostics()['delivery_silent'])
    self.assertEqual(send_only.get_receive_diagnostics()['subscription_state'], 'disabled')
    self.assertNotIn('receive silence', self._captured_logs())

  def test_session_processing_counts_only_completed_dispatch(self):
    """Three deliveries include invalid JSON, an accepted dispatch and an explicitly declined dispatch."""
    session = MqttSession.__new__(MqttSession)
    session._heartbeats_communicator = self.wrapper
    session._GenericSession__running_callback_threads = False
    session._callback_outcomes_lock = Lock()
    session._callback_outcomes = {'heartbeat': {'processed': 0, 'processing_failed': 0}}
    session._GenericSession__parse_message = mock.Mock(side_effect=lambda message: message)
    session.D = mock.Mock()
    buffer = ObservableMessageBuffer(capacity=3)
    self.wrapper._recv_buff = buffer
    for payload in (b'private-invalid-json', b'{"EE_SENDER":"accepted"}', b'{"EE_SENDER":"declined"}'):
      self.wrapper._callback_on_message(self.client, None, SimpleNamespace(payload=payload, topic='secret'))
    handler = mock.Mock(side_effect=[None, False])
    session._GenericSession__handle_messages(buffer, handler, 'heartbeat')
    self.assertEqual(handler.call_count, 2)
    self.assertEqual(self.wrapper.get_receive_diagnostics()['received_count'], 3)
    self.assertEqual(self.wrapper.get_receive_diagnostics()['processed_count'], 1)
    self.assertEqual(session._callback_outcomes['heartbeat']['processed'], 3)
    self.assertNotIn('private-invalid-json', str(session.D.call_args_list))


  def test_builtin_heartbeat_and_netmon_logs_hide_received_metadata(self):
    """Built-in log output excludes incoming node aliases, senders and network-map keys."""
    session = MqttSession.__new__(MqttSession)
    session.log = mock.Mock()
    session.log.second_of_minute.return_value = 0
    session.D = session.P = session.Pd = mock.Mock()
    session._eth_enabled = False
    session._netmon_second_bins = [0] * 60
    session._netmon_elapsed_by_oracle = defaultdict(list)
    session._GenericSession__current_network_statuses = {}
    session._dct_can_send_to_node = {}
    session._dct_netconfig_pipelines_requests = {'already_requested': 0}
    session._dct_online_nodes_last_heartbeat = {}
    session._GenericSession__track_online_node = mock.Mock()
    session._GenericSession__maybe_ignore_message = mock.Mock(return_value=True)
    session.bc_engine = mock.Mock()
    session.bc_engine.contains_current_address.return_value = False
    marker = 'received-private-marker'
    session._GenericSession__on_heartbeat({PAYLOAD_DATA.EE_ID: marker}, marker, None, None, None)
    committed = session._GenericSession__maybe_process_net_mon(
      {
        PAYLOAD_DATA.EE_ID: marker,
        PAYLOAD_DATA.EE_SENDER: marker,
        PAYLOAD_DATA.NETMON_CURRENT_NETWORK: {marker: {PAYLOAD_DATA.NETMON_STATUS_KEY: PAYLOAD_DATA.NETMON_STATUS_ONLINE}},
      },
      msg_pipeline=DEFAULT_PIPELINES.ADMIN_PIPELINE,
      msg_signature=PLUGIN_SIGNATURES.NET_MON_01,
      sender_addr=marker,
    )
    self.assertTrue(committed)
    self.assertIn(marker, session._dct_online_nodes_last_heartbeat)
    logs = str(session.D.call_args_list)
    self.assertNotIn(marker, logs)
    self.assertIn('1 of 1 nodes online', logs)

  def test_automatic_netconfig_refresh_hides_unresolved_peer_in_logs_and_error(self):
    """A peer learned from the network cannot be reflected through send diagnostics."""
    session = MqttSession.__new__(MqttSession)
    marker = 'private-unresolved-netconfig-peer'
    session.D = session.P = mock.Mock()
    session.bc_engine = mock.Mock(address='local-address')
    session.bc_engine.address_is_valid.return_value = False
    session._GenericSession__dct_node_address_to_alias = {}
    session._GenericSession__dct_node_eth_addr_to_node_addr = {}
    session._dct_can_send_to_node = {marker: True}
    session._dct_netconfig_pipelines_requests = {}
    session._send_payload = mock.Mock()
    with self.assertRaisesRegex(ValueError, 'No known destinations found') as error:
      session._GenericSession__request_pipelines_from_net_config_monitor()
    self.assertNotIn(marker, str(error.exception))
    self.assertNotIn(marker, str(session.P.call_args_list))
    self.assertIn('Could not resolve 1 destinations', str(session.P.call_args_list))
    session._send_payload.assert_not_called()
    self.assertFalse(session._dct_netconfig_pipelines_requests)

  def test_formatter_diagnostics_preserve_fallback_and_external_resolution(self):
    """Invalid stock input and incoming selectors never echo broker-supplied values."""
    log = mock.Mock()
    log.camel_to_snake.side_effect = lambda name: name.lower()
    log.get_all_subfolders.return_value = []
    wrapper = IOFormatterWrapper(log=log)
    encoded = {PAYLOAD_DATA.EE_FORMATTER: 'aixp1', 'EE_EVENT_TYPE': 'PAYLOAD', 'BODY': 'private-stock-body'}
    result = wrapper.get_required_formatter_from_payload(encoded).decode_output(encoded)
    self.assertEqual(result, {PAYLOAD_DATA.EE_FORMATTER: 'aixp1'})
    log.P.assert_called_once_with(
      'Could not decode the inbound formatter message because a required field is missing.',
      color='r',
    )
    log.start_timer.assert_called_once_with('decode', section='Formatter_aixp1')
    log.stop_timer.assert_called_once_with('decode', section='Formatter_aixp1')
    with mock.patch('ratio1.plugins_manager_mixin.importlib.util.find_spec', return_value=None):
      self.assertIsNone(wrapper.get_required_formatter_from_payload({PAYLOAD_DATA.EE_FORMATTER: 'private_unknown_formatter'}))

    class SyntheticMarkerFormatter:
      def __init__(self, log, signature):
        self.signature = signature

    module = SimpleNamespace(SyntheticMarkerFormatter=SyntheticMarkerFormatter)
    with mock.patch('ratio1.plugins_manager_mixin.importlib.util.find_spec', return_value=SimpleNamespace(loader=True)), \
         mock.patch('ratio1.plugins_manager_mixin.importlib.import_module', return_value=module):
      formatter = wrapper.get_required_formatter_from_payload({PAYLOAD_DATA.EE_FORMATTER: 'SyntheticMarker'})
    self.assertIsInstance(formatter, SyntheticMarkerFormatter)
    self.assertEqual(formatter.signature, 'syntheticmarker')
    logs = (str(log.P.call_args_list) + str(log.D.call_args_list)).lower()
    self.assertIn('could not decode the inbound formatter message', logs)
    self.assertNotIn('private-stock-body', logs)
    self.assertNotIn('private_unknown_formatter', logs)
    self.assertNotIn('syntheticmarker', logs)


  def test_formatter_decode_reason_preserves_fallback_and_timer_pairing(self):
    """Keep the diagnostic reason finite and preserve the decoder contract.

    Parameters
    ----------
    None

    Returns
    -------
    None

    Examples
    --------
    >>> case.test_formatter_decode_reason_preserves_fallback_and_timer_pairing()  # doctest: +SKIP
    """
    class SyntheticPrivateDecoderFailure(Exception):
      """Exercise the fallback used for errors from a custom decoder."""

    log = mock.Mock()
    formatter = IOFormatterWrapper(log=log).get_formatter_by_name('aixp1')
    selector = {PAYLOAD_DATA.EE_FORMATTER: 'aixp1'}
    missing = 'Could not decode the inbound formatter message because a required field is missing.'
    generic = 'Could not decode the inbound formatter message'
    for error, notice in (
      (KeyError('synthetic-private-lookup-key'), missing),
      (ValueError('synthetic-private-value'), generic),
      (TypeError('synthetic-private-type'), generic),
      (SyntheticPrivateDecoderFailure('synthetic-private-decoder-text'), generic),
    ):
      with self.subTest(expected_notice=notice), mock.patch.object(formatter, '_decode_output', side_effect=error):
        log.reset_mock()
        self.assertEqual(formatter.decode_output(selector.copy()), selector)  # Keep the existing fallback result.
        log.P.assert_called_once_with(notice, color='r')  # The entire line is fixed, including for a private key.
        log.start_timer.assert_called_once_with('decode', section='Formatter_aixp1')
        log.stop_timer.assert_called_once_with('decode', section='Formatter_aixp1')

    log.reset_mock()
    decoded = formatter.decode_output({**selector, 'EE_EVENT_TYPE': 'HEARTBEAT', 'DATA': {'VALUE': 42}})
    self.assertEqual(decoded['VALUE'], 42)  # The stock decoder still unpacks a valid body.
    self.assertEqual(decoded[PAYLOAD_DATA.EE_FORMATTER], 'aixp1')
    log.P.assert_not_called()
    log.start_timer.assert_called_once_with('decode', section='Formatter_aixp1')
    log.stop_timer.assert_called_once_with('decode', section='Formatter_aixp1')

    log.reset_mock()
    unmatched = {PAYLOAD_DATA.EE_FORMATTER: 'another-formatter'}
    self.assertIs(formatter.decode_output(unmatched), unmatched)  # A nonmatching selector bypasses decoding.
    log.P.assert_not_called()
    log.start_timer.assert_not_called()
    log.stop_timer.assert_not_called()


if __name__ == '__main__':
  unittest.main()
