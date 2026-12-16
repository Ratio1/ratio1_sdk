"""Deterministic checks for MQTT diagnostic deadlines and dispatch boundaries."""

import unittest
from collections import defaultdict
from threading import Lock
from types import SimpleNamespace
from unittest import mock

from ratio1.comm.message_buffer import ObservableMessageBuffer
from ratio1.const import DEFAULT_PIPELINES, PAYLOAD_DATA, PLUGIN_SIGNATURES
from ratio1.io_formatter import IOFormatterWrapper
from ratio1.logging.base_logger import BaseLogger
from ratio1.default.session.mqtt_session import MqttSession
from test_mqtt_delivery_lifecycle import _FakeMqttClient, _wrapper


class TestMQTTReceiveDiagnostics(unittest.TestCase):
  """Exercise the wrapper and consumer while controlling the diagnostics clock."""

  def setUp(self):
    """Configure an active fake client and capture safe diagnostic events."""
    self.now = 0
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
          logs = str(logger.P.call_args_list)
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
    logs = str(self.wrapper.log.P.call_args_list)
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
    self.assertEqual(str(self.wrapper.log.P.call_args_list).count('MQTT first delivery'), 2)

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
    logs = str(self.wrapper.log.P.call_args_list)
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
    logs = str(self.wrapper.log.P.call_args_list)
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
    logs = str(self.wrapper.log.P.call_args_list)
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
    logs = str(self.wrapper.log.P.call_args_list)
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
    logs = str(self.wrapper.log.P.call_args_list)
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
    logs = str(self.wrapper.log.P.call_args_list)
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
    logs = str(self.wrapper.log.P.call_args_list)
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
    logs = str(self.wrapper.log.P.call_args_list)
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
    self.assertNotIn('receive silence', str(self.wrapper.log.P.call_args_list))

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


if __name__ == '__main__':
  unittest.main()
