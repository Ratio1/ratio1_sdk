"""Verify credential intake with synthetic values and Linux exec boundaries."""

import ctypes
import os
from pathlib import Path
import select
import subprocess
import sys
from types import SimpleNamespace
import unittest
from unittest import mock

from ratio1.utils import startup_credentials as startup


_NAMES = ("SDK_TEST_SECRET", "SDK_TEST_EMPTY", "SDK_TEST_UNSET", "SDK_TEST_NATIVE", "SDK_TEST_MISSING")
_REGISTERED = {name.encode() for name in _NAMES}
_RECORDS = (
  b"SDK_TEST_ORDINARY=before",
  b"SDK_TEST_SECRET=synthetic-original=one",
  b"sdk_test_secret=synthetic-alias=\xff",
  b"SDK_TEST_SECRET=synthetic-duplicate",
  b"SDK_TEST_EMPTY=",
  b"SDK_TEST_UNSET=synthetic-removed",
  b"SDK_TEST_SECRET_SUFFIX=public=\xff",
)


def _exec_with_duplicates():
  """Replace this test process with an interpreter carrying the synthetic records.

  Parameters
  ----------
  None

  Returns
  -------
  None

  Examples
  --------
  >>> # Run this only as a child of StartupCredentialTests.
  """
  exe = os.fsencode(sys.executable)
  argv = (ctypes.c_char_p * 4)(exe, os.fsencode(__file__), b"observe", None)
  # execve accepts ordered raw records, including duplicates a Python mapping cannot express.
  records = [key + b"=" + value for key, value in os.environb.items()] + list(_RECORDS)
  envp = (ctypes.c_char_p * (len(records) + 1))(*records, None)
  execve = ctypes.CDLL(None).execve
  execve.argtypes = [ctypes.c_char_p, ctypes.POINTER(ctypes.c_char_p), ctypes.POINTER(ctypes.c_char_p)]
  execve(exe, argv, envp)
  raise RuntimeError("Synthetic exec failed.")


def _observe():
  """Run the real intake while the test parent checks procfs for the same PID.

  Parameters
  ----------
  None

  Returns
  -------
  None

  Examples
  --------
  >>> # The parent starts the observer handshake over stdin.
  """
  # Change the active values without changing the original exec-time records.
  os.environ["SDK_TEST_SECRET"] = "synthetic-changed"
  os.environ.pop("SDK_TEST_UNSET")
  os.putenv("sdk_test_native", "synthetic-native-only")
  print("before", flush=True)
  assert input() == "go"

  retired = []
  taken = startup.take_startup_credentials(_NAMES, on_retired=retired.append)
  assert taken == {
    "SDK_TEST_SECRET": "synthetic-changed",
    "sdk_test_secret": os.fsdecode(b"synthetic-alias=\xff"),
    "SDK_TEST_EMPTY": "",
    "sdk_test_native": "synthetic-native-only",
  }
  assert len(retired) == 1
  assert set(retired[0]["SDK_TEST_SECRET"]) == {
    "synthetic-changed", "synthetic-original=one", "synthetic-duplicate",
  }
  assert retired[0]["SDK_TEST_UNSET"] == ("synthetic-removed",)
  assert retired[0]["sdk_test_secret"] == (os.fsdecode(b"synthetic-alias=\xff"),)
  assert retired[0]["sdk_test_native"] == ("synthetic-native-only",)
  assert "SDK_TEST_EMPTY" not in retired[0]
  assert not _REGISTERED.intersection(key.upper() for key in os.environb)
  assert os.environb[b"SDK_TEST_SECRET_SUFFIX"] == b"public=\xff"
  # Prove both the actual live libc environment and a fresh exec see the same scope.
  getenv = ctypes.CDLL(None).getenv
  getenv.argtypes = [ctypes.c_char_p]
  getenv.restype = ctypes.c_char_p
  assert all(getenv(key) is None for key in _REGISTERED | {b"sdk_test_secret", b"sdk_test_native"})
  check_child = (
    "import os, sys\n"
    "assert not set(sys.argv[1:]).intersection(key.upper() for key in os.environ)\n"
    "assert os.environb[b'SDK_TEST_SECRET_SUFFIX'] == b'public=\\xff'"
  )
  child = subprocess.run([sys.executable, "-c", check_child, *_NAMES], timeout=15, capture_output=True)
  assert child.returncode == 0
  with mock.patch.object(startup.os, "open", side_effect=AssertionError("Unexpected writable proc open.")):
    # Repeat after success with a genuinely absent name and with the previously scrubbed names.
    assert startup.take_startup_credentials(_NAMES, on_retired=retired.append) == {}
  assert len(retired) == 1
  print("after", flush=True)
  assert input() == "exit"


class StartupCredentialTests(unittest.TestCase):
  """Check live lookup, original records, failure, and present-empty semantics."""

  @unittest.skipUnless(sys.platform == "linux", "Linux procfs scope")
  def test_same_pid_after_duplicate_exec(self):
    """Observe exact bytes before and after the child takes its credentials.

    Parameters
    ----------
    None

    Returns
    -------
    None

    Examples
    --------
    >>> # Run with python -m unittest test_startup_credentials.
    """
    # Carry only runtime paths and library settings into the synthetic process.
    allowed_env = {"HOME", "PATH", "PYTHONPATH", "PYTHONDONTWRITEBYTECODE", "PYTHONPYCACHEPREFIX",
                   "LD_LIBRARY_PATH", "OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS"}
    child_env = {key: value for key, value in os.environ.items() if key in allowed_env}
    with subprocess.Popen(
      [sys.executable, __file__, "exec"], env=child_env,
      stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    ) as child:
      try:
        # The child has exec'd in place and has not performed intake yet.
        self.assertTrue(select.select([child.stdout], [], [], 30)[0])
        self.assertEqual(child.stdout.readline(), b"before\n")
        proc_environ = Path(f"/proc/{child.pid}/environ")
        before = proc_environ.read_bytes()
        self.assertTrue(all(record + b"\0" in before for record in _RECORDS))
        child.stdin.write(b"go\n")
        child.stdin.flush()
        self.assertTrue(select.select([child.stdout], [], [], 30)[0])
        self.assertEqual(child.stdout.readline(), b"after\n")
        # No targeted record remains. Compare every byte, including ordinary entries and delimiters.
        expected = b"\0".join(
          bytes(len(record)) if record.partition(b"=")[0].upper() in _REGISTERED else record
          for record in before.split(b"\0")
        )
        self.assertTrue(proc_environ.read_bytes() == expected)
        child.stdin.write(b"exit\n")
        child.stdin.flush()
        self.assertEqual(child.wait(timeout=15), 0)
      finally:
        if child.poll() is None:
          child.kill()  # A failed assertion must not leave the test process waiting for stdin.

  @unittest.skipUnless(sys.platform == "linux", "Linux procfs scope")
  def test_unavailable_or_denied_procfs_fails_after_live_unset(self):
    """Require a sanitized failure when procfs cannot verify the initial records.

    Parameters
    ----------
    None

    Returns
    -------
    None

    Examples
    --------
    >>> # Run with python -m unittest test_startup_credentials.
    """
    for fault in ("unavailable", "denied", "invalid-bounds"):
      with self.subTest(fault=fault), mock.patch.dict(os.environ, {"SDK_TEST_SECRET": "synthetic-live"}):
        # Faults carry synthetic text to prove it cannot escape into the raised message.
        if fault == "unavailable":
          patches = mock.patch("builtins.open", side_effect=FileNotFoundError("synthetic-exception-data"))
        elif fault == "denied":
          patches = mock.patch.object(startup.os, "open", side_effect=PermissionError("synthetic-exception-data"))
        else:
          patches = mock.patch("builtins.open", mock.mock_open(read_data=b"invalid stat"))
        with patches, mock.patch.object(startup, "_linux_write_unverified", False):
          if fault == "denied":
            # Use a known matched record so intake needs a writable handle.
            with mock.patch.object(startup, "_linux_startup_environment", return_value=(1, b"SDK_TEST_SECRET=demo\0")):
              with self.assertRaisesRegex(RuntimeError, "^Could not verify removal of registered startup credentials") as caught:
                startup.take_startup_credentials(_NAMES)
          else:
            with self.assertRaisesRegex(RuntimeError, "^Could not verify removal of registered startup credentials") as caught:
              startup.take_startup_credentials(_NAMES)
        self.assertTrue(caught.exception.__suppress_context__)
        self.assertNotIn("SDK_TEST_SECRET", os.environ)

  @unittest.skipUnless(sys.platform == "linux", "Linux procfs scope")
  def test_checked_memory_and_readback(self):
    """Reject short reads, interrupted writes, short writes and bad readback.

    Parameters
    ----------
    None

    Returns
    -------
    None

    Examples
    --------
    >>> # Run with python -m unittest test_startup_credentials.
    """
    valid = b"SDK_TEST_ORDINARY=keep\0SDK_TEST_SECRET=synthetic-inherited\0"
    start = 1  # Use an invented address and replace all process-memory operations.
    for fault in ("short-read", "interrupted", "partial-write", "readback-mismatch"):
      with self.subTest(fault=fault), mock.patch.object(startup, "_linux_write_unverified", False):
        with mock.patch.object(startup, "_linux_startup_environment", return_value=(start, valid)), \
             mock.patch.object(startup.os, "open", return_value=123) as opened, \
             mock.patch.object(startup.os, "close") as closed, \
             mock.patch.object(startup.os, "pread", return_value=valid[:-1] if fault == "short-read" else valid), \
             mock.patch.object(startup.os, "pwrite", side_effect=InterruptedError() if fault == "interrupted" else None) as writer:
          # Readback always returns unmodified bytes in the last case.
          writer.return_value = 1 if fault == "partial-write" else len(b"SDK_TEST_SECRET=synthetic-inherited")
          retired = mock.Mock()
          with self.assertRaisesRegex(RuntimeError, "^Could not verify removal of registered startup credentials"):
            startup.take_startup_credentials(_NAMES, on_retired=retired)
          retired.assert_not_called()
          opened.assert_called_once_with("/proc/self/mem", os.O_RDWR | os.O_CLOEXEC)
          closed.assert_called_once_with(123)
          if fault == "short-read":
            writer.assert_not_called()
          else:
            # Partial scrubbing can obscure a record. Retrying cannot claim success.
            self.assertTrue(startup._linux_write_unverified)
            with self.assertRaises(RuntimeError):
              startup.take_startup_credentials(_NAMES)

  def test_non_linux_keeps_ordinary_environment_and_empty_value(self):
    """Exercise portable Python environment removal without accessing procfs.

    Parameters
    ----------
    None

    Returns
    -------
    None

    Examples
    --------
    >>> # Run with python -m unittest test_startup_credentials.
    """
    # Windows normalizes spellings even for otherwise portable Python environment operations.
    alias = "SDK_TEST_SECRET" if os.name == "nt" else "Sdk_Test_Secret"
    with mock.patch.object(startup, "sys", SimpleNamespace(platform="other")), \
         mock.patch.object(startup, "_linux_startup_environment") as proc, \
         mock.patch.dict(os.environ, {"SDK_TEST_EMPTY": "", alias: "synthetic", "KEEP": "yes"}):
      taken = startup.take_startup_credentials(_NAMES)
      self.assertTrue(taken == {"SDK_TEST_EMPTY": "", alias: "synthetic"})
      self.assertEqual(os.environ.get("KEEP"), "yes")
      proc.assert_not_called()


if __name__ == "__main__":
  # Both handlers are entered only by the synthetic subprocess above.
  if sys.argv[1:] == ["exec"]:
    _exec_with_duplicates()
  elif sys.argv[1:] == ["observe"]:
    _observe()
  else:
    unittest.main()
