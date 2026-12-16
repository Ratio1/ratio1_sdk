"""Broker selection and transport cleanup without contacting a live network."""

import copy
import json
import os
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from ratio1 import Session
from ratio1.base.generic_session import GenericSession
from ratio1.comm.mqtt_wrapper import MQTTWrapper
from ratio1.const import COMMS
from test_mqtt_delivery_lifecycle import _FakeMqttClient, _FakeLog, _config


class _BrokerClient(_FakeMqttClient):
  """Paho stand-in that supplies a host-specific connection outcome."""

  def __init__(self, outcomes, attempts, tls_hosts, wrapper):
    """Retain the shared connection script and record actual host selection."""
    super().__init__()
    self._client_id = b"test-client"
    self.outcomes = outcomes
    self.attempts = attempts
    self.tls_hosts = tls_hosts
    self.wrapper = wrapper

  def username_pw_set(self, **kwargs):
    """Accept the production client's authentication setup."""
    self.credentials = kwargs

  def tls_set(self, *args):
    """Record which candidate is active while TLS is configured."""
    self.tls_hosts.append(self.wrapper.cfg_host)

  def connect(self, host, port):
    """Record the attempt and optionally simulate a socket failure."""
    self.host = host
    self.attempts.append(host)
    if self.outcomes.get(host) == "exception":
      raise OSError("simulated connection failure")

  def loop_start(self):
    """Simulate successful, rejected, or absent CONNACK callbacks."""
    outcome = self.outcomes.get(self.host)
    if outcome != "timeout":
      self.on_connect(self, None, {}, 0 if outcome == "ok" else 5)


class TestMqttBrokerFailover(unittest.TestCase):
  """Exercise the production connect loop, Paho setup, and generation guards."""

  def setUp(self):
    """Construct an isolated communicator and deterministic Paho factory."""
    self.config = _config()
    self.config.update({COMMS.HOST: "mqtt-a", COMMS.HOSTS: ["mqtt-a", "mqtt-b", "mqtt-c", "mqtt-d"]})
    log = _FakeLog()
    log.get_unique_id = lambda: "test-id"
    log.time_to_str = lambda: "test-time"
    self.wrapper = MQTTWrapper(log=log, config=self.config, verbosity=99)
    self.addCleanup(self.wrapper.release)
    self.outcomes = {}
    self.attempts = []
    self.clients = []
    self.tls_hosts = []

    def factory(**kwargs):
      """Require cleanup before another client generation is created."""
      if self.clients:
        self.assertEqual(self.clients[-1].loop_stop_calls, 1)
      client = _BrokerClient(self.outcomes, self.attempts, self.tls_hosts, self.wrapper)
      self.clients.append(client)
      return client

    client_patch = mock.patch("ratio1.comm.mqtt_wrapper.mqtt.Client", side_effect=factory)
    self.factory = client_patch.start()
    self.addCleanup(client_patch.stop)
    sleep_patch = mock.patch("ratio1.comm.mqtt_wrapper.sleep", return_value=None)
    sleep_patch.start()
    self.addCleanup(sleep_patch.stop)

  def test_socket_failure_and_connack_failure_advance_in_order(self):
    """Every failed generation is stopped before trying the next endpoint."""
    self.outcomes.update({"mqtt-a": "exception", "mqtt-b": "rejected", "mqtt-c": "timeout", "mqtt-d": "ok"})
    self.config[COMMS.SECURED] = 1

    result = self.wrapper.server_connect(max_retries=2)

    self.assertTrue(result["has_connection"])
    self.assertIn("broker candidate 4", result["msg"])
    self.assertNotIn("mqtt-d", result["msg"])
    self.assertEqual(self.attempts, ["mqtt-a", "mqtt-b", "mqtt-c", "mqtt-d"])
    self.assertEqual(self.tls_hosts, self.attempts)
    for client in self.clients[:-1]:
      self.assertEqual(client.disconnect_calls, 1)
      self.wrapper._callback_on_connect(client, None, {}, 0)
      self.wrapper._callback_on_disconnect(client, None, 0)
    self.assertIs(self.wrapper.connection, self.clients[-1])
    self.assertTrue(self.wrapper.connected)

  def test_total_outage_visits_every_broker_before_returning(self):
    """A Core burst of two retries still exhausts all four candidates."""
    self.outcomes.update(dict.fromkeys(self.config[COMMS.HOSTS], "exception"))
    for burst in range(2):
      result = self.wrapper.server_connect(max_retries=2)
      self.assertFalse(result["has_connection"])
      self.assertIsNone(self.wrapper.connection)
      self.assertEqual(self.wrapper._nr_full_retries, burst + 1)
    self.assertEqual(self.attempts, self.config[COMMS.HOSTS] * 2)
    self.assertTrue(all(client.loop_stop_calls == 1 for client in self.clients))

  def test_success_is_sticky_and_later_failure_continues_from_that_broker(self):
    """Reconnect retries the working endpoint before advancing on failure."""
    self.outcomes.update({"mqtt-a": "exception", "mqtt-b": "exception", "mqtt-c": "ok", "mqtt-d": "ok"})
    self.assertTrue(self.wrapper.server_connect(max_retries=2)["has_connection"])
    self.wrapper.release()
    self.assertTrue(self.wrapper.server_connect(max_retries=2)["has_connection"])
    self.wrapper.release()
    self.outcomes["mqtt-c"] = "exception"
    self.assertTrue(self.wrapper.server_connect(max_retries=2)["has_connection"])
    self.assertEqual(self.attempts, ["mqtt-a", "mqtt-b", "mqtt-c", "mqtt-c", "mqtt-c", "mqtt-d"])

  def test_json_candidates_are_deduplicated_and_shared_config_is_unchanged(self):
    """dAuth JSON works without moving other communicators' primary host."""
    self.config[COMMS.HOSTS] = json.dumps(["mqtt-b", "mqtt-a", "mqtt-b", "mqtt-c"])
    before = copy.deepcopy(self.config)
    self.outcomes.update({"mqtt-a": "exception", "mqtt-b": "exception", "mqtt-c": "ok"})
    self.assertTrue(self.wrapper.server_connect(max_retries=1)["has_connection"])
    self.assertEqual(self.attempts, ["mqtt-a", "mqtt-b", "mqtt-c"])
    self.assertEqual(self.config, before)
    other = MQTTWrapper(log=self.wrapper.log, config=self.config, verbosity=99)
    self.assertEqual(other.cfg_host, "mqtt-a")

  def test_single_host_keeps_legacy_retry_budget(self):
    """Old dAuth responses need no list and retain the configured retries."""
    del self.config[COMMS.HOSTS]
    self.outcomes["mqtt-a"] = "exception"
    self.assertFalse(self.wrapper.server_connect(max_retries=3)["has_connection"])
    self.assertEqual(self.attempts, ["mqtt-a"] * 3)

  def test_configuration_is_read_after_wrapper_construction(self):
    """Session startup may add HOSTS after it has created all wrappers."""
    self.config[COMMS.HOST] = "mqtt-b"
    self.config[COMMS.HOSTS] = '["mqtt-b", "mqtt-c"]'
    self.outcomes.update({"mqtt-b": "exception", "mqtt-c": "ok"})
    self.assertTrue(self.wrapper.server_connect(max_retries=1)["has_connection"])
    self.assertEqual(self.attempts, ["mqtt-b", "mqtt-c"])

  def test_malformed_candidates_fail_before_starting_a_transport(self):
    """Reject invalid lists instead of handing them to Paho as hostnames."""
    for hosts in ('not-json', '"mqtt-b"', '{"host":"mqtt-b"}', '[null]', '[""]', [4]):
      with self.subTest(hosts=hosts):
        self.config[COMMS.HOSTS] = hosts
        with self.assertRaises(ValueError):
          self.wrapper.server_connect(max_retries=1)
    self.factory.assert_not_called()


class TestSessionBrokerConfiguration(unittest.TestCase):
  """Ensure dAuth alternatives follow the effective primary's precedence."""

  def _startup_profile(self, grants, **kwargs):
    """Capture the normal Session configuration before dialing.

    Parameters
    ----------
    grants : dict or None
      Synthetic verified assignment, or None to skip dAuth.
    **kwargs
      Explicit Session settings for the local test profile.

    Returns
    -------
    dict
      The broker configuration passed to transport startup.

    Examples
    --------
    >>> # Pass grants=None to exercise explicitly provisioned sessions.
    """
    # Stand in at the verified reply boundary with a synthetic session identity.
    engine = SimpleNamespace(address="0xai_" + "A" * 43, dauth_autocomplete=mock.Mock(return_value=grants))
    with tempfile.TemporaryDirectory() as working_dir, mock.patch.dict(os.environ, {"HOME": working_dir}, clear=True):
      dotenv = Path(working_dir) / "broker.env"  # Isolate all file and environment inputs.
      dotenv.write_text("")
      (Path(working_dir) / "session").mkdir()
      with mock.patch.object(Session, "_connect", autospec=True, side_effect=InterruptedError) as connect:
        with self.assertRaises(InterruptedError):  # Stop before TLS setup or network activity.
          Session(name="test-profile", bc_engine=engine, dotenv_path=dotenv, eth_enabled=False, silent=True,
                  use_home_folder=False, local_cache_base_folder=working_dir, local_cache_app_folder="session",
                  auto_configuration=grants is not None, run_dauth=grants is not None, **kwargs)
      connect.assert_called_once()
      return connect.call_args.args[0]._config  # Read the same resolved settings that the wrappers share.

  def test_local_transport_defaults_apply_to_the_effective_listener(self):
    """Resolve local transport using the verified primary and effective port.

    Parameters
    ----------
    None

    Returns
    -------
    None

    Examples
    --------
    >>> # A local user on the signed TLS listener keeps its own credentials.
    """
    signed = {"EE_MQTT_HOST": "  MQTT-A.invalid  ", "EE_MQTT_PORT": "08884", "EE_MQTT_USER": "issued-user",
              "EE_MQTT": "issued-pass", "EE_SECURED": "1", "EE_CERT_PATH": "issued.pem",
              "EE_MQTT_HOSTS": ["signed-fallback.invalid"]}
    plain = {**signed, "EE_MQTT_PORT": None, "EE_SECURED": "0"}  # Omitted signed port means 8883.
    cases = (
      ("signed TLS on same listener", signed, "mqtt-a.invalid", 8884, None, True),
      ("signed default TLS", {key: value for key, value in signed.items() if key != "EE_SECURED"},
       "mqtt-a.invalid", 8884, None, True),
      ("different signed host", signed, "mqtt-b.invalid", 8884, None, False),
      ("different signed port", signed, "mqtt-a.invalid", 1883, None, False),
      ("signed plaintext on same listener", plain, "mqtt-a.invalid", 8883, None, False),
      ("unrelated signed plaintext", plain, "mqtt-b.invalid", 8883, None, True),
      ("missing signed credentials", {**plain, "EE_MQTT": None}, "mqtt-a.invalid", 8883, None, True),
      ("invalid signed port", {**plain, "EE_MQTT_PORT": False}, "mqtt-a.invalid", 8883, None, True),
      ("invalid signed TLS setting", {**plain, "EE_SECURED": ""}, "mqtt-a.invalid", 8883, None, True),
      ("invalid signed pool", {**plain, "EE_MQTT_HOSTS": "malformed"}, "mqtt-a.invalid", 8883, None, True),
      ("no grant and default port", None, "mqtt-a.invalid", None, None, True),
      ("no grant and conventional plaintext", None, "mqtt-a.invalid", 1883, None, False),
      ("explicit standalone plaintext", signed, "mqtt-a.invalid", 8884, False, False),
      ("explicit TLS over signed plaintext", plain, "mqtt-a.invalid", 8883, True, True),
    )
    for label, reply, host, port, secured, expected in cases:
      with self.subTest(label=label):
        config = self._startup_profile(reply, host=host, port=port, secured=secured, user="local-user",
                                       pwd="local-pass", config={COMMS.CERT_PATH: "local.pem"})
        self.assertIs(config[COMMS.SECURED], expected)
        self.assertEqual(config[COMMS.USER], "local-user")
        self.assertEqual(config[COMMS.PASS], "local-pass")
        self.assertEqual(config[COMMS.CERT_PATH], "local.pem")
        self.assertIsNone(config[COMMS.HOSTS])  # A signed pool is only for the signed login.

  def test_local_failover_uses_one_transport_without_extending_signed_plaintext(self):
    """Keep local candidates on TLS when signed plaintext covers only the primary.

    Parameters
    ----------
    None

    Returns
    -------
    None

    Examples
    --------
    >>> # Another local host on port 8883 must also use TLS by default.
    """
    signed = {"EE_MQTT_HOST": "mqtt-a.invalid", "EE_MQTT_USER": "issued-user", "EE_MQTT": "issued-pass"}
    local_hosts = ["mqtt-b.invalid"]
    cases = (
      (8883, "0", "local-user"),
      (8883, "0", "issued-user"),  # The same username can use a separate local password and pool.
      (8884, "1", "local-user"),  # A local alternate cannot downgrade a TLS primary at a custom port.
    )
    for port, signed_tls, user in cases:
      with self.subTest(port=port, signed_tls=signed_tls, user=user):
        reply = {**signed, "EE_MQTT_PORT": port, "EE_SECURED": signed_tls}
        config = self._startup_profile(reply, host="mqtt-a.invalid", port=port, user=user, pwd="local-pass",
                                       config={COMMS.HOSTS: local_hosts})
        self.assertTrue(config[COMMS.SECURED])
        self.assertEqual(config[COMMS.PASS], "local-pass")
        self.assertEqual(config[COMMS.HOSTS], local_hosts)

  def _resolve(self, config, grants=None, env=None, file_env=None, home_env=None, **kwargs):
    """Run the same final broker resolver as ordinary session startup.

    Parameters
    ----------
    config, grants, env, file_env, home_env : dict
      Constructor, verified, ambient, dotenv and SDK home settings.
    **kwargs
      Explicit session arguments.

    Returns
    -------
    dict
      Final session configuration.

    Examples
    --------
    >>> # The test cases exercise this helper with synthetic settings.
    """
    session = GenericSession.__new__(GenericSession)
    session._config = copy.deepcopy(config)  # Keep shared configuration independent.
    session._GenericSession__config_fields = frozenset(config)
    session._GenericSession__broker_file_envs = (file_env or {}, home_env or {})
    session._GenericSession__broker_env = env or {}  # Process and file settings have distinct provenance.
    for field in ("host", "port", "user", "pwd", "secured", "subtopic"):
      setattr(session, f"_GenericSession__{field}", kwargs.get(field))
    session._GenericSession__apply_dauth_broker(grants)
    return session._config

  def test_signed_certificate_follows_its_assigned_broker(self):
    """Exercise CA selection for the assigned broker and local overrides.

    Parameters
    ----------
    None

    Returns
    -------
    None

    Examples
    --------
    >>> # Assign a different CA per broker and verify the chosen file.
    """
    stock = {"EE_MQTT_HOST": "assigned-broker", "EE_MQTT_PORT": "8883", "EE_MQTT_USER": "assigned-account",
             "EE_MQTT_CERT": "stock.pem", "EE_MQTT": "test-password"}
    ambient = {"AIXP_CERT_PATH": "local.pem"}
    alternate = {"EE_CERT_PATH": "legacy.pem"}
    file_ca = {"EE_CERT_PATH": "from-file.pem"}
    cases = (
      ({}, stock, {}, "stock.pem"),
      ({}, {**stock, **alternate}, {}, "legacy.pem"),
      ({}, {**stock, "EE_MQTT_CERT": ""}, {}, "local.pem"),
      ({}, stock, file_ca, "from-file.pem"),
      ({COMMS.CERT_PATH: "explicit.pem"}, stock, file_ca, "explicit.pem"),
      ({COMMS.HOST: "local-broker", COMMS.USER: "custom", COMMS.PASS: "custom"}, stock, {}, "local.pem"),
    )
    for config, grants, file_env, expected in cases:
      with self.subTest(expected=expected):
        result = self._resolve(config, grants, ambient, file_env)
        self.assertEqual(result.get(COMMS.CERT_PATH), expected)

  def test_legacy_and_signed_hosts_follow_the_selected_broker(self):
    """Keep local candidates scoped and reject cross-broker grant forwarding.

    Parameters
    ----------
    None

    Returns
    -------
    None

    Examples
    --------
    >>> # A private assigned account can use any broker in its signed list.
    """
    env = {"EE_MQTT_HOST": "mqtt-a", "EE_MQTT_USER": "test", "EE_MQTT_HOSTS": '["mqtt-a", "mqtt-b"]'}
    for config, host_argument, expected in (
      ({}, None, env["EE_MQTT_HOSTS"]),
      ({}, "custom-broker", None),
      ({COMMS.HOST: "custom-broker"}, None, None),
      ({COMMS.HOSTS: ["custom-fallback"]}, None, ["custom-fallback"]),
      ({COMMS.HOSTS: []}, None, []),
    ):
      with self.subTest(expected=expected):
        result = self._resolve(config, env=env, host=host_argument, port=1883, user="test", pwd="test", secured=False)
        self.assertEqual(result.get(COMMS.HOSTS), expected)
    grants = {**env, "EE_MQTT_USER": "issued", "EE_MQTT": "synthetic-pass"}
    with self.assertRaisesRegex(ValueError, "outside the assigned broker profile"):
      self._resolve({COMMS.HOSTS: ["custom-fallback"]}, grants)

  def test_dauth_leaves_local_profile_and_tls_choice_intact(self):
    """Use only the login and TLS settings selected for the local endpoint.

    Parameters
    ----------
    None

    Returns
    -------
    None

    Examples
    --------
    >>> # A local broker can use a separate listener without TLS.
    """
    grants = {"EE_MQTT_HOST": "mqtt-a", "EE_MQTT_PORT": 8883, "EE_MQTT_USER": "issued",
              "EE_MQTT": "issued-pass", "EE_SECURED": True}
    file_env = {"EE_MQTT_HOST": "mqtt-b", "EE_MQTT_PORT": "1883", "EE_MQTT_USER": "local",
                "EE_MQTT": "local-pass", "EE_SECURED": "0"}
    result = self._resolve({}, grants, file_env=file_env)
    self.assertEqual([result[k] for k in (COMMS.HOST, COMMS.PORT, COMMS.USER, COMMS.PASS, COMMS.SECURED)],
                     ["mqtt-b", 1883, "local", "local-pass", False])

    # The explicit False remains false on a matching endpoint, and the signed password requires TLS.
    result = self._resolve({COMMS.SECURED: False, COMMS.PASS: "operator-pass"}, grants)
    self.assertIs(result[COMMS.SECURED], False)
    with self.assertRaisesRegex(ValueError, "No password"):
      self._resolve({}, grants, secured=False)
    with self.assertRaisesRegex(ValueError, "No password"):
      self._resolve({}, grants, host="mqtt-b", user="local")

  def test_signed_assignment_requires_an_attributable_profile(self):
    """Reject unresolved or competing MQTT identity fields at selection.

    Parameters
    ----------
    None

    Returns
    -------
    None

    Examples
    --------
    >>> # An ambient legacy host cannot redirect a signed login.
    """
    grants = {"EE_MQTT_HOST": "assigned.invalid", "EE_MQTT_USER": "assigned", "EE_MQTT": "signer-password"}
    cases = (
      ({}, {}, {"EE_MQTT_USER": "local", "EE_MQTT": "local-pass"}, "No MQTT HOST"),
      ({}, grants, {"EE_MQTT_HOST": "stale.invalid"}, "conflicts with the signed assignment"),
      ({}, grants, {"EE_MQTT_USER": "stale"}, "conflicts with the signed assignment"),
      ({}, grants, {"EE_MQTT_PORT": "1883"}, "conflicts with the signed assignment"),
      ({COMMS.HOST: "https://bad.invalid"}, grants, {}, "Invalid MQTT HOST"),
      ({COMMS.PORT: 0}, grants, {}, "Invalid MQTT PORT"),
      ({COMMS.HOSTS: "bad JSON"}, grants, {}, "Invalid MQTT HOSTS"),
      ({}, grants, {"EE_MQTT_HOSTS": '["unsigned.invalid"]'}, "outside the assigned broker profile"),
      ({COMMS.HOST: "local.invalid", COMMS.USER: "local"}, {**grants, "EE_MQTT_HOST": None}, {}, "Invalid MQTT HOST"),
    )
    for config, reply, env, reason in cases:
      with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, reason) as error:
        self._resolve(config, reply, env)  # Resolve the profile before transport is available.
      self.assertNotIn("signer-password", str(error.exception))

  def test_signed_login_requires_a_complete_file_override(self):
    """Keep the verified password and host pool together during selection.

    Parameters
    ----------
    None

    Returns
    -------
    None

    Examples
    --------
    >>> # A legacy dotenv password with no assigned port stays unbound.
    """
    grants = {"EE_MQTT_HOST": "assigned.invalid", "EE_MQTT_USER": "assigned", "EE_MQTT": "signed-pass",
              "EE_MQTT_HOSTS": ["fallback.invalid"]}
    partial = {"EE_MQTT_HOST": "assigned.invalid", "EE_MQTT_USER": "assigned", "EE_MQTT": "old-pass"}
    for file_env in ({"EE_MQTT": "old-pass"}, partial):
      result = self._resolve({}, grants, file_env=file_env)  # A partial dotenv profile cannot replace the grant.
      self.assertEqual(result[COMMS.PASS], "signed-pass")
      self.assertEqual(result[COMMS.PORT], 8883)
      self.assertTrue(result[COMMS.SECURED])
      self.assertEqual(result[COMMS.HOSTS], ["fallback.invalid"])

    result = self._resolve({}, grants, file_env={**partial, "EE_MQTT_PORT": "8883"})
    self.assertEqual(result[COMMS.PASS], "old-pass")  # The file names the complete destination.
    self.assertIsNone(result[COMMS.HOSTS])  # Signed failover never uses a locally configured password.
    result = self._resolve({COMMS.HOSTS: []}, grants)
    self.assertEqual(result[COMMS.HOSTS], [])  # A caller can deliberately pin the signed primary.
    result = self._resolve({}, grants, file_env={"EE_MQTT_HOSTS": "[ ]"})
    self.assertEqual(result[COMMS.HOSTS], "[ ]")  # The same restriction is safe in a file without broker credentials.

  def test_local_legacy_password_and_failover_require_their_own_identity(self):
    """Keep bare stock aliases away from an independently selected endpoint.

    Parameters
    ----------
    None

    Returns
    -------
    None

    Examples
    --------
    >>> # An SDK home file with only EE_MQTT cannot authenticate another dotenv's host.
    """
    config = {COMMS.HOST: "local.invalid", COMMS.USER: "local"}
    bare_password = {"EE_MQTT": "unbound-pass"}
    bare_pool = {"EE_MQTT_HOSTS": '["other.invalid"]'}
    for location in ("file_env", "home_env", "env"):
      with self.subTest(location=location):
        with self.assertRaisesRegex(ValueError, "No password"):
          self._resolve(config, **{location: bare_password})  # A legacy password alone gives no authority for this destination.
        result = self._resolve({**config, COMMS.PASS: "explicit-pass"}, **{location: bare_pool})
        self.assertIsNone(result[COMMS.HOSTS])  # A bare pool does not inherit the direct login.

    dotenv = {"EE_MQTT_HOST": "local.invalid", "EE_MQTT_USER": "local"}
    with self.assertRaisesRegex(ValueError, "No password"):
      self._resolve({}, file_env=dotenv, home_env=bare_password)
    with self.assertRaisesRegex(ValueError, "No password"):
      self._resolve({}, file_env=bare_password, home_env=dotenv)

    result = self._resolve(config, file_env={"EE_PASS": "chosen-pass"})
    self.assertEqual(result[COMMS.PASS], "chosen-pass")  # The explicit local alias can still come from a separate input.
    result = self._resolve(config, env={"AIXP_PASS": "chosen-pass"})
    self.assertEqual(result[COMMS.PASS], "chosen-pass")
    result = self._resolve({}, env={**dotenv, **bare_password, **bare_pool})
    self.assertEqual(result[COMMS.PASS], "unbound-pass")  # The environment now supplies its own host and account.
    self.assertEqual(result[COMMS.HOSTS], bare_pool["EE_MQTT_HOSTS"])

  def test_signed_blank_ports_use_the_legacy_default(self):
    """Accept omitted or blank signed ports and reject malformed values.

    Parameters
    ----------
    None

    Returns
    -------
    None

    Examples
    --------
    >>> # An older issuer may sign an empty port setting.
    """
    grants = {"EE_MQTT_HOST": "assigned.invalid", "EE_MQTT_USER": "assigned", "EE_MQTT": "signed-pass"}
    for port in (None, "", " \t "):
      result = self._resolve({COMMS.PORT: 8883}, {**grants, "EE_MQTT_PORT": port})
      self.assertEqual(result[COMMS.PORT], 8883)
      self.assertEqual(result[COMMS.PASS], "signed-pass")
    for port in (False, True, 0, "bad", 3.5, 65536):
      with self.subTest(port=port), self.assertRaisesRegex(ValueError, "Invalid MQTT PORT"):
        self._resolve({}, {**grants, "EE_MQTT_PORT": port})


if __name__ == "__main__":
  unittest.main()
