"""Consume registered startup credentials in the calling process."""

import ctypes
import os
import sys
from threading import Lock


# Linux bounds the exec-time argument and environment strings together below this limit.
_MAX_STARTUP_BYTES = 8 * 1024 * 1024
# A valid exec-time environment cannot have more pointers than bytes.
_MAX_LIVE_ENTRIES = _MAX_STARTUP_BYTES
_LOCK = Lock()
_LINUX_ERROR = "Could not verify removal of registered startup credentials from the Linux environment."
# A partial zero-fill can obscure a record boundary. Require a clean exec after an uncertain write.
_linux_write_unverified = False


def _linux_startup_environment():
  """Locate and read the kernel's initial environment for this process.

  Check the reported bounds and take a snapshot limited to that range.

  Parameters
  ----------
  None

  Returns
  -------
  tuple of (int, bytes)
    Start address and exact initial environment bytes.

  Examples
  --------
  >>> address, snapshot = _linux_startup_environment()  # Linux only
  """
  with open("/proc/self/stat", "rb") as stat:
    # Field 2 is parenthesized and can itself contain parentheses and spaces.
    fields = stat.read(16384).rpartition(b") ")[2].split()
  # Fields 50 and 51 in proc_pid_stat, indexed from field 3 above.
  start, end = int(fields[47]), int(fields[48])
  length = end - start
  if start <= 0 or not 0 <= length <= _MAX_STARTUP_BYTES:
    raise ValueError("Invalid startup environment bounds.")
  with open("/proc/self/environ", "rb") as environ:
    # Detect a mismatched snapshot, including an unexpected extra byte.
    initial = environ.read(length + 1)
  if len(initial) != length or (initial and not initial.endswith(b"\0")):
    raise ValueError("Invalid startup environment snapshot.")
  return start, initial


def _linux_live_credentials(registered):
  """Read registered entries from the calling process's libc environment.

  At startup libc owns the NUL-terminated vector. Its entry order identifies
  the value getenv uses when exec provided duplicate spellings.

  Parameters
  ----------
  registered : set of bytes
    Registered ASCII names normalized to uppercase.

  Returns
  -------
  dict of bytes to bytes
    First registered value for each exact live spelling.

  Examples
  --------
  >>> isinstance(_linux_live_credentials({b"SYNTHETIC_TOKEN"}), dict)  # Linux only
  True
  """
  # Use a read-only view of the C runtime vector, which can differ from Python after putenv.
  entries = ctypes.POINTER(ctypes.c_char_p).in_dll(ctypes.PyDLL(None), "environ")
  found = {}
  for index in range(_MAX_LIVE_ENTRIES):
    record = entries[index] if entries else None
    if record is None:
      return found
    name, separator, value = record.partition(b"=")
    if separator and name.upper() in registered:
      found.setdefault(name, value)  # A duplicate never overrides the live first value.
  raise ValueError("Unterminated live environment.")


def _linux_clear_initial(start, initial, registered, retired):
  """Clear matched original values and confirm the exact resulting bytes.

  Modify only complete registered records in this process's initial
  environment after comparing it with the kernel's snapshot. A later call can safely skip cleared entries.

  Parameters
  ----------
  start : int
    First byte of the current original environment.
  initial : bytes
    Initial environment snapshot from procfs.
  registered : set of bytes
    Registered ASCII names normalized to uppercase.
  retired : dict of str to list of str
    Trusted list of values to retire, updated by original spelling.

  Returns
  -------
  None

  Examples
  --------
  >>> _linux_clear_initial(0, b"", set(), {})
  """
  global _linux_write_unverified
  spans = []
  offset = 0
  for record in initial.split(b"\0"):
    name, separator, value = record.partition(b"=")
    if separator and name.upper() in registered:
      # Preserve every delimiter and unrelated record.
      spans.append((offset, len(record)))
      if value:
        retired.setdefault(os.fsdecode(name), []).append(os.fsdecode(value))
    offset += len(record) + 1  # Account for the record's terminating NUL.
  if not spans:
    return

  # Access only this process, without native pointer writes or extra capabilities.
  fd = os.open("/proc/self/mem", os.O_RDWR | os.O_CLOEXEC)
  try:
    # Refuse to write if the region differs from the kernel's original snapshot.
    if os.pread(fd, len(initial), start) != initial:
      raise ValueError("Startup environment memory did not match procfs.")
    expected = bytearray(initial)
    for offset, size in spans:
      blank = bytes(size)  # NUL each byte of the original credential record.
      _linux_write_unverified = True  # Leave a terminal failure marker until readback succeeds.
      if os.pwrite(fd, blank, start + offset) != size:
        raise OSError("Incomplete startup environment write.")
      expected[offset:offset + size] = blank
    actual_start, actual = _linux_startup_environment()
    if actual_start != start or actual != expected:
      raise ValueError("Startup environment readback mismatch.")
    _linux_write_unverified = False
  finally:
    os.close(fd)


def take_startup_credentials(names, *, on_retired=None):
  """Take named credentials before starting threads, children, or other consumers.

  Match names case-insensitively in ASCII and keep each current value under
  its original spelling. Remove registered entries from the live environment.
  On Linux also clear their exec-time records, including overwritten or unset
  originals, duplicates, and empty records. The caller must control startup so no other
  code mutates the environment concurrently.

  Parameters
  ----------
  names : iterable of str
    Exact ASCII credential names to match, independent of case.
  on_retired : callable, optional
    Trusted callback taking a mapping of original spellings to tuples of
    nonempty current and original values for diagnostic redaction.

  Returns
  -------
  dict of str to str
    Current credentials with their original spelling and present-empty
    values kept. On other platforms only the live environment is affected.

  Raises
  ------
  RuntimeError
    Linux intake cannot be verified. Abort startup before any children run.

  Examples
  --------
  >>> taken = take_startup_credentials(("EE_EXAMPLE_TOKEN",))
  """
  # Validate the registry once, before reading or changing the environment.
  if isinstance(names, str):
    raise ValueError("Expected an iterable of ASCII credential names.")
  names = tuple(names)
  if any(not isinstance(name, str) or not name or not name.isascii() or "=" in name or "\0" in name for name in names):
    raise ValueError("Invalid ASCII credential name.")
  if not names:
    return {}
  registered = {name.upper().encode("ascii") for name in names}
  retired = {}
  with _LOCK:
    live_keys = [key for key in os.environ if os.fsencode(key).upper() in registered]
    if sys.platform != "linux":
      current = {key: os.environ.pop(key) for key in live_keys}  # The host provides ordinary unset semantics.
      retired = {key: [value] for key, value in current.items() if value}
    else:
      try:
        # Capture actual live values, even if a native caller bypassed the Python mapping.
        live = _linux_live_credentials(registered)
        current = {os.fsdecode(key): os.fsdecode(value) for key, value in live.items()}
        for key in live_keys:
          value = os.environ.pop(key)  # Remove stale Python and corresponding libc entries together.
          if value:
            retired.setdefault(key, []).append(value)
        for key in current.keys() - set(live_keys):
          os.unsetenv(key)  # Remove entries created only in libc; unsetenv removes duplicates.
        if _linux_live_credentials(registered) or _linux_write_unverified:
          raise ValueError("Unverified startup environment cleanup.")
        for key, value in current.items():
          if value:
            retired.setdefault(key, []).append(value)
        start, initial = _linux_startup_environment()
        _linux_clear_initial(start, initial, registered, retired)
      except (OSError, ValueError, IndexError, OverflowError):
        # Exclude underlying exceptions, offsets, and any contents from startup diagnostics.
        raise RuntimeError(_LINUX_ERROR) from None

  if on_retired is not None and retired:
    # Only the trusted callback receives removed values. Deduplicate them without logging.
    on_retired({key: tuple(dict.fromkeys(values)) for key, values in retired.items()})
  return current
