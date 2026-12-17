"""Verify node and independent SDK renewal at the MQTT login boundary."""

import base64
import json
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest import mock

from ratio1 import Session
from ratio1.comm.mqtt_wrapper import MQTTWrapper
from ratio1.const import COMMS
from test_mqtt_broker_failover import _BrokerClient
from test_mqtt_delivery_lifecycle import _FakeLog, _config


_USER = "0xai_" + "aZ-_" * 11
_NOW = 1_800_000_000
_HOSTS = ("mqtt-a", "mqtt-b")


def _token(exp, user=_USER):
  """Build a synthetic token for local scheduling tests.

  Parameters
  ----------
  exp : int
    Fixture expiry in Unix seconds.
  user : str
    Broker account in the payload.

  Returns
  -------
  str
    Synthetic ES256 token, never sent to a broker.

  Examples
  --------
  >>> _token(_NOW).count(".")
  2
  """
  claims = json.dumps({"username": user, "exp": exp}).encode()  # Match the issuer's two JWT claims.
  segments = (b'{"alg":"ES256","typ":"JWT"}', claims, bytes(64))  # MQTT fixtures never verify a signature.
  return ".".join(base64.urlsafe_b64encode(part).rstrip(b"=").decode() for part in segments)


class TestMqttNodeLogin(unittest.TestCase):
  """Exercise the real wrapper's login path with disposable broker stand-ins.

  Parameters
  ----------
  methodName : str
    Unit test method selected by unittest.

  Returns
  -------
  TestMqttNodeLogin
    A wrapper login fixture with independently controlled clocks.

  Examples
  --------
  >>> TestMqttNodeLogin("test_outage_reuses_one_replacement")
  <...>
  """

  def setUp(self):
    """Supply private fake time and remove the process slot after each test.

    Parameters
    ----------
    None

    Returns
    -------
    None

    Examples
    --------
    >>> # Each test receives an empty process credential slot.
    """
    self.slot = mock.patch.object(MQTTWrapper, "_node_login", None, create=True)  # Reset process state between tests.
    self.slot.start()
    self.addCleanup(self.slot.stop)
    self.wall = mock.patch("ratio1.comm.mqtt_wrapper.time", return_value=_NOW)  # Simulate wall-clock jumps.
    self.monotonic = mock.patch("ratio1.comm.mqtt_wrapper.monotonic", return_value=0)  # Age tokens without sleeping.
    self.wall_clock = self.wall.start()
    self.timer = self.monotonic.start()
    self.addCleanup(self.wall.stop)
    self.addCleanup(self.monotonic.stop)
    self.initial = _token(_NOW + 300)  # Start with the short test lifetime.

  def _connect(self, success=True, **overrides):
    """Perform a wrapper connection and capture the broker credentials.

    Parameters
    ----------
    success : bool
      Whether the fake brokers accept the connection.
    **overrides : object
      Overrides for the wrapper's private transport configuration.

    Returns
    -------
    list
      Passwords passed to each attempted Paho client.

    Examples
    --------
    >>> # A two-broker outage captures two login attempts.
    """
    config = {**_config(), COMMS.HOST: _HOSTS[0], COMMS.HOSTS: [_HOSTS[1]],
              COMMS.PORT: 8883, COMMS.SECURED: True, COMMS.USER: _USER, COMMS.PASS: self.initial,
              **overrides}  # Configure the signed endpoint profile by default.
    log = _FakeLog()
    log.get_unique_id = lambda: "node-login-test"  # MQTT needs a client identifier on each attempt.
    wrapper = MQTTWrapper(log=log, config=config)
    clients = []
    outcomes = dict.fromkeys((config[COMMS.HOST], *config[COMMS.HOSTS]), "ok" if success else "exception")

    def factory(**kwargs):
      """Construct one fake client per transport attempt.

      Parameters
      ----------
      **kwargs : object
        Unused Paho-independent constructor inputs.

      Returns
      -------
      _BrokerClient
        Fake transport that records the selected login.

      Examples
      --------
      >>> # The wrapper factory receives the appointed client identifier.
      """
      client = _BrokerClient(outcomes, [], [], wrapper)  # Preserve production login setup and callbacks.
      clients.append(client)
      return client

    with mock.patch("ratio1.comm.mqtt_wrapper.mqtt.Client", side_effect=factory):
      try:
        self.assertEqual(wrapper.server_connect(max_retries=1)["has_connection"], success)
        return [client.credentials["password"] for client in clients]  # Verify the actual Paho password.
      finally:
        wrapper.release()  # Release the session on assertion failure as well.

  def test_outage_reuses_one_replacement(self):
    """Cover N8 and a wall-clock jump between successful broker logins.

    Parameters
    ----------
    None

    Returns
    -------
    None

    Examples
    --------
    >>> # Broker candidates share the single current password.
    """
    replacement = _token(_NOW + 151 + 3600)  # The refreshed token has the normal one-hour lifetime.
    source = mock.Mock(return_value=replacement)
    self.assertTrue(MQTTWrapper.register_node_login(_USER, self.initial, source, _HOSTS, 8883, True))
    self.wall_clock.return_value = _NOW + 60  # A wall-clock change alone does not age the registered token.
    self.assertEqual(self._connect(), [self.initial])
    source.assert_not_called()
    self.timer.return_value = 151  # Monotonic time passes half the initial lifetime.
    self.wall_clock.return_value = _NOW + 151
    self.assertEqual(self._connect(success=False), [replacement, replacement])
    self.timer.return_value += 600  # Simulate ten minutes of unsuccessful reconnects.
    self.assertEqual(self._connect(success=False), [replacement, replacement])
    source.assert_called_once_with()

  def test_failure_is_paced_and_does_not_replace_password(self):
    """Cover N4's failure path and mismatched or expired replies.

    Parameters
    ----------
    None

    Returns
    -------
    None

    Examples
    --------
    >>> # An expired saved token remains available to the ordinary retry.
    """
    source = mock.Mock(side_effect=[RuntimeError("unavailable"), _token(_NOW + 720, "other"), _token(_NOW)])
    self.assertTrue(MQTTWrapper.register_node_login(_USER, self.initial, source, _HOSTS, 8883, True))
    for now, expected_calls in [(301, 1), (315, 1), (332, 2), (362, 3)]:
      self.timer.return_value = now  # Only elapsed monotonic time reopens the request window.
      self.wall_clock.return_value = _NOW + now
      self.assertEqual(self._connect(success=False), [self.initial, self.initial])
      self.assertEqual(source.call_count, expected_calls)

  def test_local_and_independent_profiles_skip_the_slot(self):
    """Cover N9, including the same username with a separate password or endpoint.

    Parameters
    ----------
    None

    Returns
    -------
    None

    Examples
    --------
    >>> # Separate sessions retain their own passwords during node renewal.
    """
    source = mock.Mock()
    self.assertTrue(MQTTWrapper.register_node_login(_USER, self.initial, source, _HOSTS, 8883, True))
    self.timer.return_value = 300  # Every accepted node wrapper would otherwise renew.
    for overrides in ({COMMS.HOST: "localhost", COMMS.HOSTS: []}, {COMMS.USER: "separate"},
                      {COMMS.PASS: "explicit"}, {COMMS.PORT: 1883}, {COMMS.SECURED: False}):
      with self.subTest(fields=tuple(overrides)):
        self.assertEqual(self._connect(**overrides), [overrides.get(COMMS.PASS, self.initial)])
    source.assert_not_called()

  def test_failed_attempt_warns_once_with_a_fixed_reason(self):
    """Warn once per unsuccessful renewal when wrappers contend for the same login.

    Parameters
    ----------
    None

    Returns
    -------
    None

    Examples
    --------
    >>> # A transport exception produces one fixed reason for the entire login burst.
    """
    log_source = "do-not-log-this-text-or-https://private-endpoint.example/"
    outcomes = [RuntimeError(log_source), (None, "timeout"), (None, log_source),
                ({"EE_MQTT_USER": "another-user", "EE_MQTT": log_source}, None),
                ({"EE_MQTT_USER": _USER, "EE_MQTT": log_source}, None),
                ({"EE_MQTT_USER": _USER, "EE_MQTT": _token(_NOW)}, None)]
    reasons = ["request_error", "timeout", "no_grant", "username_mismatch", "invalid_token", "expired_token"]
    source = mock.Mock(side_effect=outcomes)
    self.assertTrue(MQTTWrapper.register_node_login(_USER, self.initial, source, _HOSTS, 8883, True))
    config = {**_config(), COMMS.HOST: _HOSTS[0], COMMS.PORT: 8883, COMMS.USER: _USER,
              COMMS.PASS: self.initial, COMMS.SECURED: True}
    wrappers = [MQTTWrapper(log=_FakeLog(), config=config) for _ in range(3)]
    diagnostic = mock.Mock()
    for wrapper in wrappers:
      wrapper._diagnostics.log_status = diagnostic
    with ThreadPoolExecutor(max_workers=3) as pool:
      for count, reason in enumerate(reasons, start=1):
        self.timer.return_value = count * 30 + 300  # Each burst reaches the next allowed renewal attempt.
        results = list(pool.map(lambda wrapper: wrapper._password_for_login(), wrappers))
        self.assertEqual(results, [self.initial] * len(wrappers))
        self.assertEqual(source.call_count, count)
        self.assertEqual(diagnostic.call_count, count)
        self.assertEqual(diagnostic.call_args.args[0], f"MQTT login renewal failed (reason={reason})")

  def test_concurrent_logins_use_one_request(self):
    """Require a single dAuth request even when many wrappers log in at once.

    Parameters
    ----------
    None

    Returns
    -------
    None

    Examples
    --------
    >>> # A second node-owned wrapper waits for the current refresh.
    """
    entered, finish = Event(), Event()
    replacement = _token(_NOW + 600)

    def refresh():
      """Hold a simulated dAuth request until the concurrent callers are ready.

      Parameters
      ----------
      None

      Returns
      -------
      str
        New JWT after the fixture's release signal.

      Examples
      --------
      >>> # The source provides one value to two simultaneous login attempts.
      """
      entered.set()  # Establish that one request already owns the slot.
      if not finish.wait(3):
        raise TimeoutError("test refresh did not release")
      return replacement

    source = mock.Mock(side_effect=refresh)
    self.assertTrue(MQTTWrapper.register_node_login(_USER, self.initial, source, _HOSTS, 8883, True))
    self.timer.return_value = 151  # Eligible node logins ask immediately.
    config = {**_config(), COMMS.HOST: _HOSTS[0], COMMS.PORT: 8883, COMMS.USER: _USER,
              COMMS.PASS: self.initial, COMMS.SECURED: True}
    first = MQTTWrapper(log=_FakeLog(), config=config)
    second = MQTTWrapper(log=_FakeLog(), config=config)
    with ThreadPoolExecutor(max_workers=2) as workers:
      one = workers.submit(first._password_for_login)
      try:
        self.assertTrue(entered.wait(2))
        two = workers.submit(second._password_for_login)
      finally:
        finish.set()  # A failed assertion must not strand the first caller.
      self.assertEqual([one.result(timeout=3), two.result(timeout=3)], [replacement, replacement])
    source.assert_called_once_with()

  def test_late_sdk_session_shares_login_only_for_the_exact_node_engine(self):
    """Keep automatic dAuth scoped when a plugin reuses the node's engine.

    Parameters
    ----------
    None

    Returns
    -------
    None

    Examples
    --------
    >>> # An explicitly local login keeps its own password even in an Edge process.
    """
    owner = SimpleNamespace(address=_USER, dauth_autocomplete=mock.Mock())
    grant = {"EE_MQTT": self.initial, "EE_MQTT_USER": _USER, "EE_MQTT_HOST": _HOSTS[0],
             "EE_MQTT_PORT": 8883, "EE_MQTT_HOSTS": [_HOSTS[1]], "EE_MQTT_SECURED": True}
    independent = SimpleNamespace(address=_USER, dauth_autocomplete=mock.Mock(
      return_value={**grant, "EE_MQTT": "independent-password"},
    ))  # A separate engine cannot obtain the node's startup grant, even for the same address.
    replacement = _token(_NOW + 800)
    source = mock.Mock(return_value=replacement)
    self.assertTrue(MQTTWrapper.register_node_login(
      _USER, self.initial, source, _HOSTS, 8883, True, owner_engine=owner, broker_grant=grant,
    ))
    self.timer.return_value = 301  # The node's original password has already expired.
    self.wall_clock.return_value = _NOW + 301

    local_config = {COMMS.HOST: _HOSTS[0], COMMS.PORT: 8883, COMMS.USER: _USER, COMMS.PASS: self.initial}
    direct = {"config": local_config, "run_dauth": False, "auto_configuration": False}
    for engine, options, expected in ((owner, {}, replacement), (owner, {"pwd": "local-secret"}, "local-secret"),
                                      (owner, {"pwd": self.initial}, self.initial), (owner, direct, replacement),
                                      (independent, {}, "independent-password"), (independent, direct, self.initial)):
      with tempfile.TemporaryDirectory() as root, mock.patch.dict(os.environ, {"HOME": root}, clear=True):
        dotenv = Path(root) / "empty.env"  # Isolate all file and environment inputs.
        dotenv.touch()
        (Path(root) / "session").mkdir()
        with mock.patch.object(Session, "_connect", autospec=True, side_effect=InterruptedError) as connect:
          with self.assertRaises(InterruptedError):  # Capture the real wrapper before its first network operation.
            Session(name="late-fixture", bc_engine=engine, dotenv_path=dotenv, eth_enabled=False, silent=True,
                    use_home_folder=False, local_cache_base_folder=root, local_cache_app_folder="session",
                    **options)
        communicator = connect.call_args.args[0]._default_communicator
        self.assertEqual(communicator._password_for_login(), expected)
    owner.dauth_autocomplete.assert_not_called()  # The node's engine already completed startup dAuth.
    independent.dauth_autocomplete.assert_called_once()
    source.assert_called_once_with()  # Only the node-owned login refreshes the common slot.

  def test_independent_sdk_sessions_each_share_only_their_own_replacement(self):
    """Verify distinct Session lifecycles when both have the same address and grant.

    Parameters
    ----------
    None

    Returns
    -------
    None

    Examples
    --------
    >>> # Each of two independent sessions refreshes once across its three channels.
    """
    owner_source = mock.Mock()
    self.assertTrue(MQTTWrapper.register_node_login(_USER, self.initial, owner_source, _HOSTS, 8883, True))
    startup_grant = {"EE_MQTT": self.initial, "EE_MQTT_USER": _USER, "EE_MQTT_HOST": _HOSTS[0],
                     "EE_MQTT_PORT": 8883, "EE_MQTT_HOSTS": [_HOSTS[1]], "EE_MQTT_SECURED": True}
    sessions = []
    for index in range(2):
      successor = _token(_NOW + 800 + index)  # Distinct credentials despite identical initial grants.
      engine = SimpleNamespace(address=_USER, dauth_autocomplete=mock.Mock(return_value=startup_grant))
      engine._request_mqtt_login = mock.Mock(return_value=({"EE_MQTT_USER": _USER, "EE_MQTT": successor}, None))
      with tempfile.TemporaryDirectory() as root, mock.patch.dict(os.environ, {"HOME": root}, clear=True):
        dotenv = Path(root) / "empty.env"
        dotenv.touch()
        (Path(root) / "session").mkdir()
        with mock.patch.object(Session, "_connect", autospec=True, side_effect=InterruptedError) as connect:
          with self.assertRaises(InterruptedError):
            Session(name=f"isolated-{index}", bc_engine=engine, dotenv_path=dotenv, eth_enabled=False, silent=True,
                    use_home_folder=False, local_cache_base_folder=root, local_cache_app_folder="session")
        sess = connect.call_args.args[0]
        sessions.append(([sess._default_communicator, sess._heartbeats_communicator,
                          sess._notifications_communicator], engine, successor))
      engine.dauth_autocomplete.assert_called_once()
      engine._request_mqtt_login.assert_not_called()

    self.timer.return_value = 301
    self.wall_clock.return_value = _NOW + 301
    with ThreadPoolExecutor(max_workers=6) as pool:
      requests = [(pool.submit(wrapper._password_for_login), expected)
                  for wrappers, _, expected in sessions for wrapper in wrappers]
      for pending, expected in requests:
        self.assertEqual(pending.result(timeout=3), expected)
    for wrappers, engine, _ in sessions:
      engine._request_mqtt_login.assert_called_once()
      wrappers[0]._config[COMMS.HOST] = "unsigned.example"  # Scope remains fixed after startup.
      self.assertEqual(wrappers[0]._password_for_login(), self.initial)
    owner_source.assert_not_called()
