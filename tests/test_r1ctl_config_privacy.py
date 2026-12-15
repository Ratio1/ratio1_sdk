import contextlib
import io
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from ratio1.cli.cli import main
from ratio1.const.base import dAuth
from ratio1.const.environment import SESSION_FILE_PRIVATE_KEYS
from ratio1.utils import config


class TestR1ctlConfigPrivacy(unittest.TestCase):
  """Verify the stock CLI's own file loading and the explicit legacy API.

  Parameters
  ----------
  None

  Returns
  -------
  None

  Examples
  --------
  >>> # The normal alias command does not need MQTT or dAuth transport.
  """

  def test_normal_cli_keeps_broker_profile_and_protected_keys_private(self):
    """Invoke the real command against a temporary home configuration.

    Parameters
    ----------
    None

    Returns
    -------
    None

    Examples
    --------
    >>> # An already provisioned environment value retains its owner.
    """
    protected = {key: "synthetic-file-value" for key in dAuth.DAUTH_CREDENTIAL_ENV_KEYS}
    fields = {**protected, "ee_gitver": "lowercase-file-value", "EE_MQTT_HOSTS": '["loopback.invalid"]',
              "EE_MQTT_HOST": "loopback.invalid", "EE_MQTT_USER": "unused-user", "EE_SDK_ALIAS": "cli-alias"}
    capture = io.StringIO()
    with tempfile.TemporaryDirectory() as temp_dir:
      path = Path(temp_dir, "config")  # The fixture does not touch the operator's home.
      path.write_text("".join(f"{key}={value}\n" for key, value in fields.items()))
      ambient = {"EE_GITVER": "already-provisioned"}
      with patch.object(config, "get_user_config_file", return_value=path), patch.dict(os.environ, ambient, clear=True), \
          patch.object(sys, "argv", ["r1ctl", "config", "alias"]), patch("ratio1.cli.cli.signal.signal"), \
          contextlib.redirect_stdout(capture):
        main()  # Argument parsing, config bootstrap, and command dispatch are real.
        self.assertIn("alias: cli-alias", capture.getvalue())
        self.assertEqual(os.environ["EE_GITVER"], ambient["EE_GITVER"])
        self.assertTrue(set(os.environ).isdisjoint(SESSION_FILE_PRIVATE_KEYS - {"EE_GITVER"}))
        self.assertNotIn("ee_gitver", os.environ)
        self.assertNotIn("synthetic-file-value", capture.getvalue())
        self.assertTrue(config.maybe_init_config())  # Existing direct callers can still opt into legacy export.
        self.assertEqual(os.environ["EE_MQTT"], protected["EE_MQTT"])
