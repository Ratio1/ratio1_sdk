"""Verify that dauth_autocomplete never logs the env secrets it receives."""
import os
import unittest
from unittest import mock

import requests

from ratio1.bc.base import BaseBlockEngine
from test_dauth_job_secret_client import _DauthClientHarness


SECRET_KEY = "EE_TEST_DAUTH_SECRET"
SECRET_VALUE = "dauth-secret-value"
DAUTH_URL = "https://dauth.example/get_auth_data"


class _AutocompleteHarness(_DauthClientHarness):
  """
  Bind dauth_autocomplete to the isolated dAuth engine fixture.

  Notes
  -----
  Signature checks use fixture results; HTTP is always mocked.
  """
  dauth_autocomplete = BaseBlockEngine.dauth_autocomplete
  _request_mqtt_login = BaseBlockEngine._request_mqtt_login

  def __init__(self):
    super().__init__()
    self.eth_address = "0x" + "a" * 40
    self.allowed = []

  def add_address_to_allowed(self, addresses):
    self.allowed.extend(addresses)


class TestDauthAutocompleteLogging(unittest.TestCase):
  """Cover the debug, normal and failure log paths of dauth_autocomplete."""

  def setUp(self):
    """Mock the HTTP boundary and isolate the process environment."""
    self.engine = _AutocompleteHarness()
    self.response = mock.Mock(status_code=200)
    self.response.json.return_value = {
      "result": {
        "auth": {SECRET_KEY: SECRET_VALUE, "whitelist": ["0xai_peer"]},
        "server_alias": "oracle",
        "EE_SENDER": "0xai_oracle",
      },
    }
    for target, kwargs in [
      ("ratio1.bc.base.requests.post", {"return_value": self.response}),
      ("ratio1.bc.base.EE_VPN_IMPL", {"new": False}),
    ]:
      patcher = mock.patch(target, **kwargs)
      patcher.start()
      self.addCleanup(patcher.stop)
    env = mock.patch.dict(os.environ)
    env.start()
    self.addCleanup(env.stop)
    os.environ.pop(SECRET_KEY, None)

  def _logs(self):
    return "\n".join(self.engine.log_messages)

  def test_debug_network_logs_key_names_but_not_values(self):
    """Devnet forces debug mode; the secret still reaches only the env."""
    result = self.engine.dauth_autocomplete(dauth_endp=DAUTH_URL, network="devnet")

    self.assertEqual(result, {SECRET_KEY: SECRET_VALUE})
    self.assertEqual(os.environ[SECRET_KEY], SECRET_VALUE)
    self.assertEqual(self.engine.allowed, ["0xai_peer"])
    self.assertIn(f"Adding key `{SECRET_KEY}` to env.", self._logs())
    self.assertNotIn(SECRET_VALUE, self._logs())

  def test_overwrite_logs_key_name_only(self):
    """An existing env key is reported as overwritten without its new value."""
    os.environ[SECRET_KEY] = "old-value"

    self.engine.dauth_autocomplete(dauth_endp=DAUTH_URL, network="mainnet", debug=True)

    self.assertEqual(os.environ[SECRET_KEY], SECRET_VALUE)
    self.assertIn(f"Overwrite  `{SECRET_KEY}` in env.", self._logs())
    self.assertNotIn(SECRET_VALUE, self._logs())

  def test_private_grants_keep_legacy_return_and_platform_settings(self):
    """Opt-in keeps stock grants private without changing direct SDK behavior."""
    for add_env, private_credentials in [(True, True), (False, False), (True, False)]:
      with self.subTest(add_env=add_env, private_credentials=private_credentials), mock.patch.dict(os.environ, clear=True):
        # Return a fresh reply because autocomplete consumes the applied whitelist.
        self.response.json.side_effect = lambda: {"result": {"auth": {"EE_MQTT": SECRET_VALUE, "EE_MQTT_PORT": 443}}}
        result = self.engine.dauth_autocomplete(
          dauth_endp=DAUTH_URL, network="mainnet", add_env=add_env,
          private_credentials=private_credentials, return_full_data=True,
        )
        self.assertEqual(result["result"]["auth"]["EE_MQTT"], SECRET_VALUE)
        self.assertEqual(os.environ.get("EE_MQTT_PORT"), "443" if add_env else None)
        self.assertEqual(os.environ.get("EE_MQTT"), SECRET_VALUE if add_env and not private_credentials else None)
        self.assertNotIn(SECRET_VALUE, self._logs())

  def test_failure_after_response_does_not_log_the_response(self):
    """An exception after the response was parsed must not dump it."""
    self.engine.add_address_to_allowed = mock.Mock(side_effect=RuntimeError("whitelist failed"))

    result = self.engine.dauth_autocomplete(dauth_endp=DAUTH_URL, network="mainnet", max_tries=1)

    self.assertIsNone(result)
    self.assertIn("Error in dAuth URL request: whitelist failed", self._logs())
    self.assertNotIn(SECRET_VALUE, self._logs())

  def test_mqtt_renewal_takes_only_the_verified_pair(self):
    """Keep HTTP renewal isolated from normal dAuth startup.

    Parameters
    ----------
    None

    Returns
    -------
    None

    Examples
    --------
    >>> # An MQTT renewal does not apply the returned whitelist or environment.
    """
    self.engine.dauth_revoked_by = "unchanged"  # Login renewal does not own the key-rotation state.
    pair = {"EE_MQTT": SECRET_VALUE, "EE_MQTT_USER": "0xai_node"}
    reply = {**pair, "EE_MQTT_JWT_KEY": "synthetic-key", "EE_SUPERVISOR": False, "error": "accepted with version note",
             "whitelist": ["0xai_peer"]}  # Extra grants can arrive from mixed-version servers.
    self.response.json.return_value = {"result": {"auth": reply}}
    with mock.patch.dict(os.environ, {}, clear=True):
      result = self.engine.dauth_autocomplete(
        dauth_endp=DAUTH_URL, network="devnet", mqtt_renewal=True, sender_mqtt_jwt_key=True,
      )
      self.assertEqual(result, pair)
      self.assertFalse(os.environ)
    self.assertFalse(self.engine.allowed)
    self.assertFalse(self.engine.log_messages)
    self.assertIs(self.engine.signed_payloads[-1]["mqtt_renewal"], True)
    self.assertFalse(self.engine.signed_payloads[-1]["sender_memory_secrets"])
    self.assertNotIn("sender_mqtt_jwt_key", self.engine.signed_payloads[-1])
    self.assertFalse(self.engine.verification_calls[-1][1]["persist_canon_stats"])
    self.assertEqual(self.engine.dauth_revoked_by, "unchanged")
    self.engine.verification_valid = False  # An unsigned or forged grant never becomes a login.
    self.assertEqual(self.engine.dauth_autocomplete(dauth_endp=DAUTH_URL, mqtt_renewal=True), {})

  def test_normal_bootstrap_omits_the_renewal_flag(self):
    """Keep the normal signed request compatible with old issuers.

    Parameters
    ----------
    None

    Returns
    -------
    None

    Examples
    --------
    >>> # First login sends the ordinary signed startup request.
    """
    self.engine.dauth_autocomplete(dauth_endp=DAUTH_URL, network="mainnet")
    self.assertNotIn("mqtt_renewal", self.engine.signed_payloads[-1])
    self.assertIs(self.engine.signed_payloads[-1]["sender_memory_secrets"], True)

  def test_mqtt_login_reports_only_safe_failure_codes(self):
    """Classify signed reply and transport outcomes without logging or changing startup state.

    Parameters
    ----------
    None

    Returns
    -------
    None

    Examples
    --------
    >>> # A slow issuer produces only the fixed timeout code for MQTT.
    """
    self.engine.dauth_revoked_by = "unchanged"
    post = "ratio1.bc.base.requests.post"
    with mock.patch(post, side_effect=requests.exceptions.ReadTimeout(SECRET_VALUE)):
      self.assertEqual(self.engine._request_mqtt_login(dauth_endp=DAUTH_URL), (None, "timeout"))
    with mock.patch(post, side_effect=requests.exceptions.ConnectionError(SECRET_VALUE)):
      self.assertEqual(self.engine._request_mqtt_login(dauth_endp=DAUTH_URL), (None, "unreachable"))
    self.response.json.return_value = {"result": {"auth": {"error": SECRET_VALUE}}}
    self.assertEqual(self.engine._request_mqtt_login(dauth_endp=DAUTH_URL), (None, "refused"))
    self.engine.verification_valid = False
    self.assertEqual(self.engine._request_mqtt_login(dauth_endp=DAUTH_URL), (None, "invalid_reply"))
    self.engine.verification_valid = True
    self.response.json.return_value = {"result": {"auth": []}}
    self.assertEqual(self.engine._request_mqtt_login(dauth_endp=DAUTH_URL), (None, "invalid_reply"))
    pair = {"EE_MQTT_USER": "0xai_node", "EE_MQTT": SECRET_VALUE}
    self.response.json.return_value = {"result": {"auth": {**pair, "whitelist": ["0xai_peer"]}}}
    self.assertEqual(self.engine._request_mqtt_login(dauth_endp=DAUTH_URL), (pair, None))
    self.assertEqual(self.engine.dauth_revoked_by, "unchanged")
    self.assertFalse(self.engine.log_messages)
    self.assertFalse(self.engine.allowed)

  def test_signing_key_requires_opt_in_and_stays_out_of_environment(self):
    """Keep issuer keys available only to callers which opt in to private provisioning.

    Parameters
    ----------
    None

    Returns
    -------
    None

    Examples
    --------
    >>> # A standalone SDK session never requests or installs a signing key.
    """
    key = "EE_MQTT_JWT_KEY"
    self.response.json.side_effect = lambda: {"result": {"auth": {key: "synthetic-envelope"}}}
    plaintext = "aB" * 32  # Valid wire shape without loading any actual private key.
    self.engine.decrypt = mock.Mock(return_value=plaintext)
    with mock.patch.dict(os.environ, {}, clear=True):
      result = self.engine.dauth_autocomplete(dauth_endp=DAUTH_URL, private_credentials=True)
      self.assertNotIn(key, result)  # Absent opt-in covers standalone SDK sessions.
      self.engine.decrypt.assert_not_called()
      result = self.engine.dauth_autocomplete(
        dauth_endp=DAUTH_URL, private_credentials=True, sender_mqtt_jwt_key=True,
      )
      self.assertEqual(result[key], plaintext)
      self.engine.decrypt.assert_called_once_with(encrypted_data_b64="synthetic-envelope", sender_address="server")
      self.assertNotIn(key, os.environ)
      full_response = self.engine.dauth_autocomplete(
        dauth_endp=DAUTH_URL, private_credentials=True, sender_mqtt_jwt_key=True, return_full_data=True,
      )
      self.assertEqual(full_response["result"]["auth"][key], "synthetic-envelope")  # Full replies keep wire ciphertext.
      self.engine.decrypt.return_value = None  # An envelope encrypted for another node must fail closed.
      self.assertEqual(self.engine.dauth_autocomplete(
        dauth_endp=DAUTH_URL, private_credentials=True, sender_mqtt_jwt_key=True,
      ), {})
      self.response.json.side_effect = lambda: {"result": {"auth": {key: "null"}}}
      self.assertNotIn(key, self.engine.dauth_autocomplete(
        dauth_endp=DAUTH_URL, private_credentials=True, sender_mqtt_jwt_key=True,
      ))
      self.assertNotIn(plaintext, self._logs())

  def test_busy_oracle_is_retryable_and_paced(self):
    """A 503 is not a bad URL: return {} so the node retries, pausing between tries."""
    self.response.status_code = 503
    self.response.text = "busy"
    with mock.patch("ratio1.bc.base.sleep") as pause:
      result = self.engine.dauth_autocomplete(dauth_endp=DAUTH_URL, network="mainnet", max_tries=3)
    self.assertEqual(result, {})
    self.assertEqual(pause.call_count, 2)

  def test_private_signing_key_diagnostics_distinguish_rejection_reasons(self):
    """Report a different safe reason for each failed trust or key check.

    Parameters
    ----------
    None

    Returns
    -------
    None

    Examples
    --------
    >>> # A zero scalar is rejected even when it has 64 hexadecimal digits.
    """
    key = "EE_MQTT_JWT_KEY"
    self.response.json.side_effect = lambda: {"result": {"auth": {key: SECRET_VALUE, "EE_MQTT": SECRET_VALUE}}}
    self.engine.web3_is_dauth_oracle = mock.Mock()
    self.engine.decrypt = mock.Mock()
    scenarios = [
      (RuntimeError(SECRET_VALUE), None, "issuer_registry_unavailable"),
      (False, None, "unauthorized_issuer"),
      (True, RuntimeError(SECRET_VALUE), "decryption_failed"),
      (True, "1" * 63, "invalid_key"),
      (True, "0" * 64, "invalid_key"),
      (True, "f" * 64, "invalid_key"),
    ]
    for membership, plaintext, reason in scenarios:
      with self.subTest(reason=reason):
        self.engine.log_messages.clear()
        self.engine.web3_is_dauth_oracle.side_effect = membership if isinstance(membership, Exception) else None
        self.engine.web3_is_dauth_oracle.return_value = membership
        self.engine.decrypt.reset_mock()
        self.engine.decrypt.side_effect = plaintext if isinstance(plaintext, Exception) else None
        self.engine.decrypt.return_value = plaintext
        self.assertEqual(self.engine.dauth_autocomplete(
          dauth_endp=DAUTH_URL, private_credentials=True, sender_mqtt_jwt_key=True,
        ), {})
        self.assertIn(f"MQTT signing key grant refused (reason={reason})", self._logs())
        self.assertNotIn(SECRET_VALUE, self._logs())
        if membership is not True:
          self.engine.decrypt.assert_not_called()
        self.assertNotIn("EE_MQTT", os.environ)
    self.engine.decrypt.return_value = "a0" * 32
    grant = self.engine.dauth_autocomplete(
      dauth_endp=DAUTH_URL, private_credentials=True, sender_mqtt_jwt_key=True, add_env=False,
    )
    self.assertEqual(grant[key], "a0" * 32)

  def test_timeout_is_retryable_but_an_outage_is_not(self):
    """A timeout is a busy oracle ({}); a 530 (no tunnel) still means stop (None)."""
    timeout = requests.exceptions.ReadTimeout("slow")
    with mock.patch("ratio1.bc.base.requests.post", side_effect=timeout):
      result = self.engine.dauth_autocomplete(dauth_endp=DAUTH_URL, network="mainnet", max_tries=1)
    self.assertEqual(result, {})
    self.response.status_code = 530
    result = self.engine.dauth_autocomplete(dauth_endp=DAUTH_URL, network="mainnet", max_tries=1)
    self.assertIsNone(result)

  def test_only_a_busy_answer_is_paced_and_the_last_answer_decides(self):
    """Outages and unreachable hosts return None without pauses, also after an earlier busy answer."""
    answers = [mock.Mock(status_code=503, text="busy")] + [mock.Mock(status_code=530, text="no tunnel")] * 4
    with mock.patch("ratio1.bc.base.requests.post", side_effect=answers), mock.patch("ratio1.bc.base.sleep") as pause:
      result = self.engine.dauth_autocomplete(dauth_endp=DAUTH_URL, network="mainnet", max_tries=5)
    self.assertIsNone(result)
    self.assertEqual(pause.call_count, 1)  # after the 503 only
    for error in (requests.exceptions.ConnectTimeout("no route"), requests.exceptions.ConnectionError("refused")):
      with mock.patch("ratio1.bc.base.requests.post", side_effect=error), mock.patch("ratio1.bc.base.sleep") as pause:
        result = self.engine.dauth_autocomplete(dauth_endp=DAUTH_URL, network="mainnet", max_tries=3)
      self.assertIsNone(result)
      pause.assert_not_called()

  def test_an_sdk_first_process_reports_no_core_version(self):
    """The core version is read only when the node loaded naeural_core before the SDK."""
    import subprocess, sys
    code = ("import sys, types; core = types.ModuleType('naeural_core'); core.__path__ = []; "
            "main = types.ModuleType('naeural_core.main'); main.__path__ = []; "
            "ver = types.ModuleType('naeural_core.main.ver'); ver.__VER__ = '9.9.9'; "
            "sys.modules.update({'naeural_core.main': main, 'naeural_core.main.ver': ver}); "
            "@FIRST@"
            "import ratio1.bc.base as base; print(base.core_version)")
    run = lambda first: subprocess.run([sys.executable, "-c", code.replace("@FIRST@", first)], capture_output=True, text=True,
                                       env=dict(os.environ, PYTHONPATH=os.pathsep.join(sys.path))).stdout.strip().splitlines()[-1]
    self.assertEqual(run(""), "None")  # the SDK came first: the core is importable but was not loaded
    self.assertEqual(run("sys.modules['naeural_core'] = core; "), "9.9.9")  # a node: the core is already loaded

  def test_a_node_whose_core_version_cannot_be_imported_fails_at_import(self):
    """No fallback: a loaded core without main.ver stops the SDK import instead of sending no core version."""
    import subprocess, sys
    code = ("import sys, types; core = types.ModuleType('naeural_core'); core.__path__ = []; "
            "sys.modules['naeural_core'] = core; import ratio1.bc.base")
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                            env=dict(os.environ, PYTHONPATH=os.pathsep.join(sys.path)))
    self.assertNotEqual(result.returncode, 0)
    self.assertIn("No module named 'naeural_core.main'", result.stderr)


if __name__ == "__main__":
  unittest.main()
