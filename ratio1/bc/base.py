import os
# sys.modules tells whether naeural_core is already loaded (only on a node): see core_version below.
import sys
import base64
# Overwrites the oracle-only secret's bytes in the C environment of a seed (see BaseBlockEngine._build).
import ctypes
import json
import binascii
import re
import numpy as np
import datetime
import shutil
import uuid
import requests

from collections import defaultdict
from hashlib import sha256, md5
from threading import Event, Lock, Thread
from copy import deepcopy
# sleep: dauth_autocomplete pauses before asking a busy dAuth oracle again.
from time import monotonic, sleep, time

try:
  from ver import __VER__ as app_version
except:
  app_version = None
# Only a node, which loads naeural_core before the SDK, reports a core version. An SDK-first process
# (a client on a machine that also has the core installed) must not: oracles refuse a dAuth request that
# carries core and SDK versions but no app version.
core_version = None
if 'naeural_core' in sys.modules:
  # The core is already loaded, so this process is a node: it reports its core version in dAuth requests.
  # No fallback: a core whose version cannot be imported fails here, at import, instead of sending dAuth
  # requests without a core version that oracles refuse.
  from naeural_core.main.ver import __VER__ as core_version



from cryptography.hazmat.primitives import serialization

from ..utils.config import get_user_folder


from ..const.base import (
  BCctbase, BCct, 
  DAUTH_SUBKEY, DAUTH_ENV_KEY,
  DAUTH_NONCE, dAuth,
)

from .evm import _EVMMixin, Web3, EE_VPN_IMPL, _PRIVATE_ORACLE_LOOKUP
from .chain import _ChainMixin

EVM_COMMENT = " # "
INVALID_COMMENT = " # INVALID: "
_P256_ORDER = int("ffffffff00000000ffffffffffffffffbce6faada7179e84f3b9cac2fc632551", 16)


def _mqtt_issuer_key(engine, encrypted_key, sender, network):
  """Verify the issuer and decrypt a private MQTT signing grant.

  Parameters
  ----------
  engine : BaseBlockEngine
    Receiving engine with access to the dAuth registry and its own key.
  encrypted_key, sender, network : str
    Ciphertext, authenticated issuer address, and selected EVM network.

  Returns
  -------
  tuple of (str or None, str or None)
    Private P-256 scalar on success or a fixed failure reason.

  Examples
  --------
  >>> # Only authenticated dAuth oracles can provision an MQTT signing key.
  """
  try:
    signer_eth = engine.node_address_to_eth_address(sender)  # Bind registry lookup to the verified signer.
  except Exception:
    return None, "unauthorized_issuer"
  private_lookup = _PRIVATE_ORACLE_LOOKUP.set(True)  # Omit the RPC endpoint and raw failure details in this call only.
  try:
    authorized = engine.web3_is_dauth_oracle(signer_eth, network=network)
  except Exception:
    return None, "issuer_registry_unavailable"  # An RPC outage cannot authorize the issuer.
  finally:
    _PRIVATE_ORACLE_LOOKUP.reset(private_lookup)
  if not authorized:
    return None, "unauthorized_issuer"
  if not isinstance(encrypted_key, str) or not encrypted_key:
    return None, "decryption_failed"
  try:
    key = engine.decrypt(encrypted_data_b64=encrypted_key, sender_address=sender)
  except Exception:
    return None, "decryption_failed"  # The exception can contain secret-bearing inputs.
  if key is None:
    return None, "decryption_failed"
  if not isinstance(key, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", key) or not 0 < int(key, 16) < _P256_ORDER:
    return None, "invalid_key"  # A hex string must also encode a valid P-256 private scalar.
  return key, None


def _oracle_startup_fingerprint(secret):
  """Derive the check value operators compare before enabling protected writes.

  Hash the UTF-8 passphrase with a fixed startup-specific domain prefix so
  seed and receiving oracles can compare provisioning across processes.

  Parameters
  ----------
  secret : str
    Shared oracle secret held in process memory.

  Returns
  -------
  str
    The first 16 hexadecimal digits of a domain-separated SHA-256 digest.

  Notes
  -----
  The 16 digits represent 64 bits. Matching values are an operational check
  and grant no identity, membership or decryption authority.

  Examples
  --------
  >>> len(_oracle_startup_fingerprint("synthetic-example"))
  16
  """
  # A dedicated domain keeps this public check distinct from other hashes of the value.
  return sha256(b"ratio1/oracle-r1fs/startup-fingerprint/v1\0" + secret.encode("utf-8")).hexdigest()[:16]
  
  
class _DotDict(dict):
  __getattr__ = dict.__getitem__
  __setattr__ = dict.__setitem__
  __delattr__ = dict.__delitem__
  
  
class VerifyMessage(_DotDict):
  def __init__(self):
    self.valid = False
    self.message = None
    self.sender = None
    
    
ALL_NON_DATA_FIELDS = [val for key, val in BCctbase.__dict__.items() if key[0] != '_']

NO_ETH_NON_DATA_FIELDS = [
  val for key, val in BCctbase.__dict__.items() 
  if key[0] != '_' and not key.startswith('ETH_')
]

def replace_nan_inf(data, inplace=False):
  assert isinstance(data, (dict, list)), "Only dictionaries and lists are supported"
  if inplace:
    d = data
  else:
    d = deepcopy(data)    
  stack = [d]
  while stack:
    current = stack.pop()
    for key, value in current.items():
      if isinstance(value, dict):
        stack.append(value)
      elif isinstance(value, list):
        for item in value:
          if isinstance(item, dict):
            stack.append(item)
      elif isinstance(value, float) and (np.isnan(value) or np.isinf(value)):
        current[key] = None
  return d 


def compact_canonical_json(value):
  """
  Serialize a value as compact canonical JSON for wallet-safe request hashes.

  Parameters
  ----------
  value : Any
      JSON-compatible value to serialize.

  Returns
  -------
  str or None
      Compact canonical JSON string, or None when the value cannot be
      represented in the JavaScript Deeploy canonicalization contract.
  """
  if value is None:
    return "null"

  if isinstance(value, list):
    items = []
    for item in value:
      serialized_item = compact_canonical_json(item)
      items.append(serialized_item if serialized_item is not None else "null")
    return "[{}]".format(",".join(items))

  if isinstance(value, dict):
    entries = []
    for key in sorted(value.keys(), key=lambda item: str(item)):
      serialized_value = compact_canonical_json(value[key])
      if serialized_value is None:
        continue
      # JS object keys are strings; json.dumps then quotes and escapes the key.
      serialized_key = json.dumps(str(key), ensure_ascii=False, separators=(",", ":"))
      entries.append("{}:{}".format(serialized_key, serialized_value))
    return "{{{}}}".format(",".join(entries))

  if isinstance(value, float) and (np.isnan(value) or np.isinf(value)):
    return "null"

  try:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
  except (TypeError, ValueError):
    return None


def compact_canonical_sha256(value, excluded_keys=None):
  """
  Hash a compact-canonical JSON value with SHA-256.

  Parameters
  ----------
  value : Any
      JSON-compatible value to serialize and hash.
  excluded_keys : set[str], optional
      Top-level keys to omit before serializing a dictionary payload.

  Returns
  -------
  str
      Lowercase hexadecimal SHA-256 digest.
  """
  if excluded_keys is not None and isinstance(value, dict):
    value = {
      key: item
      for key, item in value.items()
      if key not in excluded_keys
    }
  serialized = compact_canonical_json(value)
  if serialized is None:
    serialized = "null"
  return sha256(serialized.encode("utf-8")).hexdigest()

class _SimpleJsonEncoder(json.JSONEncoder):
  """
  Used to help jsonify numpy arrays or lists that contain numpy data types.
  """
  def default(self, obj):
    if isinstance(obj, np.integer):
      return int(obj)
    elif isinstance(obj, np.floating):
      return float(obj)
    elif isinstance(obj, np.ndarray):
      return obj.tolist()
    # Datetime
    elif isinstance(obj, datetime.datetime):
      return obj.strftime("%Y-%m-%d %H:%M:%S")
    # torch
    elif "torch" in str(type(obj)):
      return str(obj)
    # default
    return super(_SimpleJsonEncoder, self).default(obj)

class _ComplexJsonEncoder(_SimpleJsonEncoder):
  def iterencode(self, o, _one_shot=False):
    """Encode the given object and yield each string representation as available."""
    markers = {} if self.check_circular else None
    _encoder = json.encoder.encode_basestring_ascii if self.ensure_ascii else json.encoder.encode_basestring

    def floatstr(
        x, allow_nan=self.allow_nan, _repr=float.__repr__,
        _inf=json.encoder.INFINITY, _neginf=-json.encoder.INFINITY
    ):
      # CRITICAL: normalize float subclasses (np.float64, etc.) to builtin float
      # so we never emit "np.float64(9.99)" into JSON.
      if type(x) is not float:
        x = float(x)
      # endif type check

      # Check for NaN, Inf, -Inf
      if x != x or x == _inf or x == _neginf:
        if not allow_nan:
          raise ValueError("Out of range float values are not JSON compliant: " + _repr(x))
        return "null"

      # Use builtin float repr (stable, JSON numeric literal)
      return _repr(x)
    # enddef floatstr

    # Convert indent to string if it's an integer (required for Python 3.13+)
    indent = self.indent
    if indent is not None and not isinstance(indent, str):
      indent = ' ' * indent
    # endif indent not string

    _iterencode = json.encoder._make_iterencode(
      markers, self.default, _encoder, indent, floatstr,
      self.key_separator, self.item_separator, self.sort_keys,
      self.skipkeys, _one_shot
    )
    return _iterencode(o, 0)


class _LegacyComplexJsonEncoder(json.JSONEncoder):
  def default(self, obj):
    if isinstance(obj, np.integer):
      return int(obj)
    elif isinstance(obj, np.floating):
      return float(obj)
    elif isinstance(obj, np.ndarray):
      return obj.tolist()
    elif isinstance(obj, datetime.datetime):
      return obj.strftime("%Y-%m-%d %H:%M:%S")
    # NOTE: Legacy encoder intentionally omits torch handling to match
    # historical behavior. If torch objects appear, their serialization
    # may be version-dependent or fail, impacting signature verification.
    # NOTE: Legacy float handling uses repr(o); numpy scalars (e.g., np.float64)
    # can render as "np.float64(9.99)", which is not valid JSON.
    # Callers that need legacy signing should normalize numpy scalars first.
    else:
      return super(_LegacyComplexJsonEncoder, self).default(obj)

  def iterencode(self, o, _one_shot=False):
    """Encode the given object and yield each string representation as available."""
    markers = {} if self.check_circular else None
    _encoder = json.encoder.encode_basestring_ascii if self.ensure_ascii else json.encoder.encode_basestring

    def floatstr(o, allow_nan=self.allow_nan, _repr=float.__repr__, _inf=json.encoder.INFINITY, _neginf=-json.encoder.INFINITY):
      if o != o:  # Check for NaN
        text = 'null'
      elif o == _inf:
        text = 'null'
      elif o == _neginf:
        text = 'null'
      else:
        return repr(o).rstrip('0').rstrip('.') if '.' in repr(o) else repr(o)

      if not allow_nan:
        raise ValueError("Out of range float values are not JSON compliant: " + repr(o))

      return text

    # Convert indent to string if it's an integer (required for Python 3.13+)
    indent = self.indent
    if indent is not None and not isinstance(indent, str):
      indent = ' ' * indent
    # endif indent not string

    _iterencode = json.encoder._make_iterencode(
      markers, self.default, _encoder, indent, floatstr,
      self.key_separator, self.item_separator, self.sort_keys,
      self.skipkeys, _one_shot
    )
    return _iterencode(o, 0)

## RIPEMD160

# Message schedule indexes for the left path.
ML = [
    0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15,
    7, 4, 13, 1, 10, 6, 15, 3, 12, 0, 9, 5, 2, 14, 11, 8,
    3, 10, 14, 4, 9, 15, 8, 1, 2, 7, 0, 6, 13, 11, 5, 12,
    1, 9, 11, 10, 0, 8, 12, 4, 13, 3, 7, 15, 14, 5, 6, 2,
    4, 0, 5, 9, 7, 12, 2, 10, 14, 1, 3, 8, 11, 6, 15, 13
]

# Message schedule indexes for the right path.
MR = [
    5, 14, 7, 0, 9, 2, 11, 4, 13, 6, 15, 8, 1, 10, 3, 12,
    6, 11, 3, 7, 0, 13, 5, 10, 14, 15, 8, 12, 4, 9, 1, 2,
    15, 5, 1, 3, 7, 14, 6, 9, 11, 8, 12, 2, 10, 0, 4, 13,
    8, 6, 4, 1, 3, 11, 15, 0, 5, 12, 2, 13, 9, 7, 10, 14,
    12, 15, 10, 4, 1, 5, 8, 7, 6, 2, 13, 14, 0, 3, 9, 11
]

# Rotation counts for the left path.
RL = [
    11, 14, 15, 12, 5, 8, 7, 9, 11, 13, 14, 15, 6, 7, 9, 8,
    7, 6, 8, 13, 11, 9, 7, 15, 7, 12, 15, 9, 11, 7, 13, 12,
    11, 13, 6, 7, 14, 9, 13, 15, 14, 8, 13, 6, 5, 12, 7, 5,
    11, 12, 14, 15, 14, 15, 9, 8, 9, 14, 5, 6, 8, 6, 5, 12,
    9, 15, 5, 11, 6, 8, 13, 12, 5, 12, 13, 14, 11, 8, 5, 6
]

# Rotation counts for the right path.
RR = [
    8, 9, 9, 11, 13, 15, 15, 5, 7, 7, 8, 11, 14, 14, 12, 6,
    9, 13, 15, 7, 12, 8, 9, 11, 7, 7, 12, 7, 6, 15, 13, 11,
    9, 7, 15, 11, 8, 6, 6, 14, 12, 13, 5, 14, 13, 13, 7, 5,
    15, 5, 8, 11, 14, 14, 6, 14, 6, 9, 12, 9, 12, 5, 15, 8,
    8, 5, 12, 9, 12, 5, 14, 6, 8, 13, 6, 5, 15, 13, 11, 11
]

# K constants for the left path.
KL = [0, 0x5a827999, 0x6ed9eba1, 0x8f1bbcdc, 0xa953fd4e]

# K constants for the right path.
KR = [0x50a28be6, 0x5c4dd124, 0x6d703ef3, 0x7a6d76e9, 0]


def fi(x, y, z, i):
    """The f1, f2, f3, f4, and f5 functions from the specification."""
    if i == 0:
        return x ^ y ^ z
    elif i == 1:
        return (x & y) | (~x & z)
    elif i == 2:
        return (x | ~y) ^ z
    elif i == 3:
        return (x & z) | (y & ~z)
    elif i == 4:
        return x ^ (y | ~z)
    else:
        assert False


def rol(x, i):
    """Rotate the bottom 32 bits of x left by i bits."""
    return ((x << i) | ((x & 0xffffffff) >> (32 - i))) & 0xffffffff


def compress(h0, h1, h2, h3, h4, block):
    """Compress state (h0, h1, h2, h3, h4) with block."""
    # Left path variables.
    al, bl, cl, dl, el = h0, h1, h2, h3, h4
    # Right path variables.
    ar, br, cr, dr, er = h0, h1, h2, h3, h4
    # Message variables.
    x = [int.from_bytes(block[4*i:4*(i+1)], 'little') for i in range(16)]

    # Iterate over the 80 rounds of the compression.
    for j in range(80):
        rnd = j >> 4
        # Perform left side of the transformation.
        al = rol(al + fi(bl, cl, dl, rnd) + x[ML[j]] + KL[rnd], RL[j]) + el
        al, bl, cl, dl, el = el, al, bl, rol(cl, 10), dl
        # Perform right side of the transformation.
        ar = rol(ar + fi(br, cr, dr, 4 - rnd) + x[MR[j]] + KR[rnd], RR[j]) + er
        ar, br, cr, dr, er = er, ar, br, rol(cr, 10), dr

    # Compose old state, left transform, and right transform into new state.
    return h1 + cl + dr, h2 + dl + er, h3 + el + ar, h4 + al + br, h0 + bl + cr


def ripemd160(data):
    """Compute the RIPEMD-160 hash of data."""
    # Initialize state.
    state = (0x67452301, 0xefcdab89, 0x98badcfe, 0x10325476, 0xc3d2e1f0)
    # Process full 64-byte blocks in the input.
    for b in range(len(data) >> 6):
        state = compress(*state, data[64*b:64*(b+1)])
    # Construct final blocks (with padding and size).
    pad = b"\x80" + b"\x00" * ((119 - len(data)) & 63)
    fin = data[len(data) & ~63:] + pad + (8 * len(data)).to_bytes(8, 'little')
    # Process final blocks.
    for b in range(len(fin) >> 6):
        state = compress(*state, fin[64*b:64*(b+1)])
    # Produce output.
    return b"".join((h & 0xffffffff).to_bytes(4, 'little') for h in state)
  
# END ## RIPEMD160  


class DauthSecretRecordTooLarge(ValueError):
  """
  A dAuth server refused a deployment's secret record because the chain store does not accept its size.

  Raised by ``BaseBlockEngine.reconcile_dauth_job_secrets`` for an authenticated refusal whose reason code is
  ``record_too_large`` (``dAuth.DAUTH_REASON_RECORD_TOO_LARGE``), with the client's own fixed text. The record is
  either the requested revision's copy or the copy of the job's current revision that a failed update restores.

  Notes
  -----
  A type of its own so that a caller can end the request's work at once: the same request fails again. It is a
  ``ValueError``, so every caller that handles the client's ``ValueError`` (a final error of the request) handles
  it as before.

  Examples
  --------
  >>> issubclass(DauthSecretRecordTooLarge, ValueError)
  True
  """


class BaseBlockEngine(
  _EVMMixin,
  _ChainMixin,
):
  """
  This multiton (multi-singleton via key) is the base workhorse of the private blockchain. 
  
  Parameters
  ----------
  
  name: str
    the name of the engine. Used to create the private key file name.
    
  config: dict
    the configuration dict that contains the PEM_FILE, PASSWORD, PEM_LOCATION keys
    for configuring the private key file access
    
  log: Logger object
    the Logger object
    
  ensure_ascii_payloads: bool
    flag that controls if the payloads are encoded as ascii or not. Default `False` for JS compatibility.

  user_config: bool
    flag that controls if the keys are stored in the user private folder or in the data folder of the _local_cache
  
  """
  SIGN_CANON_V_LEGACY = "v1"
  SIGN_CANON_V_CURRENT = "v2"
  SIGN_CANON_V_UNVERSIONED = "unversioned"

  _lock: Lock = Lock()
  _whitelist_lock : Lock = Lock()
  __instances = {}
  # The oracle-only secret of this process, held in memory only and never in os.environ: one per process,
  # shared by every engine. Read through oracle_secret(); written by _build and dauth_autocomplete only.
  __oracle_secret = None

  @staticmethod
  def oracle_secret():
    """
    Oracle secret: the oracle-only secret this process holds in memory.

    The value is set in one of two ways. On a seed oracle it is set in the node's environment, and the
    engine build moves it into process memory. Any other oracle receives it in its start-up dAuth
    answer. It is never kept in ``os.environ``, written to a file or logged. It is meant as the key of
    oracle-only R1FS files. So far its only reader is the dAuth server, which hands it to the oracles
    that ask for it.

    Returns
    -------
    str or None
      The secret, or None when this process holds none: a worker, or an oracle whose start-up dAuth
      answer did not carry it.

    Notes
    -----
    Any code in the process can call this method, just as it could read the environment. The gain is
    that environment copies, child processes, heartbeats and the process's environment block
    (``/proc/<pid>/environ``, overwritten on a seed) do not show the value. A process started with
    a copy of the environment before the engine build keeps that copy.

    Examples
    --------
    >>> BaseBlockEngine.oracle_secret() is None   # a worker
    True
    """
    # The class-wide value: the same for every engine of this process.
    return BaseBlockEngine.__oracle_secret
  
  def __new__(
    cls, 
    name, 
    log, 
    config={}, 
    ensure_ascii_payloads=False, 
    verbosity=1, 
    user_config=False,   
    eth_enabled=True, 
  ):
    with cls._lock:
      if name not in cls.__instances:
        instance = super(BaseBlockEngine, cls).__new__(cls)
        instance._build(
          name=name, log=log, config=config, 
          ensure_ascii_payloads=ensure_ascii_payloads,
          verbosity=verbosity,
          user_config=user_config,
          eth_enabled=eth_enabled,
        )
        cls.__instances[name] = instance
      else:
        instance = cls.__instances[name]
    return instance
  
  def _build(
      self, 
      name, 
      config:dict, 
      log=None, 
      ensure_ascii_payloads=False,
      verbosity=1,
      user_config=False,
      eth_enabled=True,
    ):
    """
    Build: set up a new engine once, when the multiton creates it for a new name.

    Stores the name, the logger and the key-file settings, moves the oracle-only secret from the
    environment into process memory (see ``oracle_secret``), and prepares the counters of signature
    versions. Then it loads or creates the private key (``_init``).

    Parameters
    ----------
    name : str
      The engine name; it also names the key file.
    config : dict
      The key-file settings: ``PEM_FILE``, ``PASSWORD`` and ``PEM_LOCATION``.
    log : Logger
      The logger. It is required.
    ensure_ascii_payloads : bool, optional
      Whether payloads are encoded as ASCII. Default False, for JS compatibility.
    verbosity : int, optional
      The highest verbosity of the lines the engine logs. Default 1.
    user_config : bool, optional
      True keeps the key in the user's private folder, False in the data folder of the local cache.
    eth_enabled : bool, optional
      Whether the Ethereum features are on. Default True.

    Returns
    -------
    None
      The engine is set up in place.

    Raises
    ------
    AssertionError
      When no logger is given.

    Notes
    -----
    A seed oracle gets the oracle-only secret in ``EE_ORACLE_R1FS_SECRET``. A node builds its
    first engine before its start-up dAuth, before its managers and plugins, and before any child
    process except the start-up package install. Deleting the variable here therefore keeps it out of
    every later environment copy and child process. A seed's container hands the variable to the node
    in the process's original environment block, which ``/proc/<pid>/environ`` shows to every process
    of the container and which ``unsetenv`` does not change. So the bytes of the value that the C
    library's ``getenv`` finds are first overwritten with zeros in place; only the variable's name
    stays in that block. Then ``os.environ.pop`` deletes the variable from ``os.environ`` and, through
    ``unsetenv``, from the C environment. The overwrite calls the C library through ``ctypes``, so it
    needs a POSIX system: the variable is meant for Linux seed nodes only. An empty value is deleted
    and not held. A nonempty value produces a 16-digit domain-separated
    startup fingerprint so operators can compare it with the value reported
    after a verified dAuth receipt. The log omits the passphrase.

    Examples
    --------
    >>> engine = DefaultBlockEngine(name="node", log=log)   # the multiton calls _build once per name
    >>> "EE_ORACLE_R1FS_SECRET" in os.environ
    False
    """

    self.__name = name
    assert log is not None, "Logger object was not provided!"      
      
    self.log = log
    
    self._first_checks_done = defaultdict(lambda: False) # used to store the first check results
    
    self.__private_key = None
    # dAuth oracle address that reported this key as revoked in the last dAuth call
    self.dauth_revoked_by = None
    self.__verbosity = verbosity
    self.__public_key = None    
    self.__password = config.get(BCct.K_PASSWORD)    
    self.__config = config
    self.__ensure_ascii_payloads = ensure_ascii_payloads
    # Move the oracle-only secret, set only on seed oracles, out of the environment and into
    # process memory: later environment copies and child processes no longer see it.
    env_oracle_secret = os.environ.get(dAuth.DAUTH_ORACLE_SECRET_ENV_KEY)
    if env_oracle_secret:
      # The C library's getenv, which gives the address of the value's bytes in the C environment.
      libc_getenv = ctypes.CDLL(None).getenv
      # An address result: the default int result would cut a 64-bit address.
      libc_getenv.restype = ctypes.c_void_p
      # Taken before the pop below, after which getenv no longer finds it. On a seed these bytes lie in the
      # original environment block, which unsetenv leaves as it is and /proc/<pid>/environ shows.
      value_address = libc_getenv(dAuth.DAUTH_ORACLE_SECRET_ENV_KEY.encode())
      # Overwrite them with zeros in place, so that block no longer holds the value (probe: 1 match before, 0 after).
      ctypes.memset(value_address, 0, len(ctypes.string_at(value_address)))
      # Held by the class, so every engine of this process and the dAuth server read the same value.
      BaseBlockEngine.__oracle_secret = env_oracle_secret
      self.P("Oracle secret moved from the environment into process memory.", color='g')
      # Emit the 16-digit check that receiving oracles also log after verified custody.
      self.P(f"Oracle R1FS startup fingerprint: {_oracle_startup_fingerprint(env_oracle_secret)}", color='g')
    # Delete it from os.environ and, through unsetenv, from the C environment; an empty value too.
    os.environ.pop(dAuth.DAUTH_ORACLE_SECRET_ENV_KEY, None)

    self._verify_canon_stats_lock = Lock()
    self._verify_canon_stats = {
      "total": {
        self.SIGN_CANON_V_CURRENT: 0,
        self.SIGN_CANON_V_LEGACY: 0,
        self.SIGN_CANON_V_UNVERSIONED: 0,
      },
      "by_sender": {},
    }
    self._verify_canon_stats_flush_every = 1000
    self._verify_canon_stats_counter = 0
    self._verify_canon_stats_flush_event = Event()
    self._verify_canon_stats_worker_lock = Lock()
    self._verify_canon_stats_worker = None
    data_folder = self.log.get_data_folder()
    self._verify_canon_stats_path = (
      os.path.join(data_folder, "verify_canon_stats.json")
      if data_folder
      else None
    )
    
    self._eth_enabled = eth_enabled
    
    if user_config:
      user_folder = get_user_folder()
      pem_fn = str(user_folder / BCct.USER_PEM_FILE)
      self.P(f"Home config selected. Setting pem_fn to {pem_fn}")
    else:
      pem_name = config.get(BCct.K_PEM_FILE, BCct.DEFAULT_PEM_FILE)
      pem_folder = config.get(BCct.K_PEM_LOCATION, BCct.DEFAULT_PEM_LOCATION)
      pem_fn = os.path.join(log.get_target_folder(pem_folder), pem_name)
      self.P(f"Arbitrary config selected. Setting pem_fn to {pem_fn}")
    #endif pem is defined in ~/.ratio1/ or in the data folder of the _local_cache
    self.__pem_file = pem_fn
    self._init()
    return


  def P(self, s, color=None, boxed=False, verbosity=1, **kwargs):
    if verbosity > self.__verbosity:
      return
    if not boxed:
      s = "<BC:{}> ".format(self.__name) + s
    return self.log.P(
      s, 
      color=color or 'd', 
      boxed=boxed, 
      **kwargs
    )
    return
  
  
  @property
  def eth_enabled(self):
    return self._eth_enabled


  def set_eth_flag(self, value):    
    if value != self._eth_enabled:
      self._eth_enabled = value
      self.log.P("Changed eth_enabled to {}".format(value), color='d')
    return


  @property
  def name(self):
    return self.__name

  
  @property
  def eth_address(self):
    return self.__eth_address


  @property
  def eth_account(self):
    return self.__eth_account


  def _init(self):
    self.P(
      f"Initializing BC-engine (ETH_ENABLED={self._eth_enabled})...", verbosity=1
    )

    if True:
      self.P("Initializing private blockchain:\n{}".format(
        json.dumps(self.__config, indent=4)), verbosity=1
      )
    if self.__pem_file is not None:
      try:
        full_path = os.path.abspath(self.__pem_file)
        self.P("Trying to load sk from {}".format(full_path), verbosity=1)
        self.__private_key = self._text_to_sk(
          source=self.__pem_file,
          from_file=True,
          password=self.__password,
        )
        self.P("  Loaded sk from {}".format(full_path), verbosity=1)        
      except:
        self.P("  Failed to load sk from {}".format(full_path), color='r', verbosity=1)

    if self.__private_key is None:
      self.P("Creating new private key", verbosity=1)
      self.__private_key = self._create_new_sk()
      self._sk_to_text(
        private_key=self.__private_key,
        password=self.__password,
        fn=self.__pem_file,
      )
    
    os.environ[BCct.K_USER_CONFIG_PEM_FILE] = os.path.abspath(self.__pem_file)
    
    self.__public_key = self._get_pk(private_key=self.__private_key)    
    self.__address = self._pk_to_address(self.__public_key)
    ### Ethereum
    self.__eth_address = self._get_eth_address()
    self.__eth_account = self._get_eth_account()
    ### end Ethereum
    if self._eth_enabled:
      self.P(
        "{} / ETH: {} ({})".format(self.address, self.eth_address, self.evm_network), boxed=True, verbosity=1,
        color='g'
      )
    else:
      self.P("Address: {}".format(self.address), boxed=True, color='g', verbosity=1)
    self.P("Allowed list of senders: {}".format(self.allowed_list), verbosity=1)
    return


  def rotate_private_key(self):
    """
    Replace a revoked node key with a new one.

    The new key is created first so the current (revoked) key can sign the
    announcement that names its successor. The new key and the announcement are
    written and flushed before the key file is touched; the old key is copied to
    `<key file>.revoked-<UTC time>` (kept, never deleted) and the new key file then
    replaces the old one atomically, so a key file exists at every moment. A run
    interrupted before that replacement leaves the old key active and the rotation
    simply runs again.

    Returns
    -------
    dict
      The announcement `{purpose, network, new_node}`, signed by the old key.
    """
    new_private_key = self._create_new_sk()
    new_address = self._pk_to_address(self._get_pk(private_key=new_private_key))
    announcement = {
      'purpose': dAuth.DAUTH_KEY_ROTATION_PURPOSE,
      'network': self.evm_network,
      'new_node': new_address,
    }
    self.sign(announcement)
    new_fn = self.__pem_file + '.new'
    self._sk_to_text(private_key=new_private_key, password=self.__password, fn=new_fn)
    with open(self.__node_key_announcement_file + '.tmp', 'w') as fh:
      json.dump(announcement, fh)
    for fn in (new_fn, self.__node_key_announcement_file + '.tmp'):
      with open(fn, 'rb') as fh:
        os.fsync(fh.fileno())
    os.replace(self.__node_key_announcement_file + '.tmp', self.__node_key_announcement_file)
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    archive_fn = "{}.revoked-{}".format(self.__pem_file, stamp)
    shutil.copy2(self.__pem_file, archive_fn)
    os.replace(new_fn, self.__pem_file)
    self.P("Revoked key kept in {}".format(archive_fn), color='y')
    self.__private_key = None
    self._init()
    if self.address != new_address:
      raise RuntimeError("The new key file could not be loaded.")
    return announcement


  @property
  def __node_key_announcement_file(self):
    return self.__pem_file + '.rotation.json'


  def pending_node_key_announcement(self):
    """
    The announcement saved by `rotate_private_key` that dAuth has not answered yet, or
    None. An announcement that names another key than the current one is ignored.
    """
    try:
      with open(self.__node_key_announcement_file) as fh:
        announcement = json.load(fh)
    except FileNotFoundError:
      return None
    return announcement if announcement.get('new_node') == self.address else None


  def node_key_announcement_done(self):
    """Stop announcing: the saved announcement is kept as `<file>.done`."""
    os.replace(self.__node_key_announcement_file, self.__node_key_announcement_file + '.done')
    return


  @property
  def private_key(self):
    return self.__private_key
  
  
  @property
  def public_key(self):
    return self.private_key.public_key()
  
 
  @staticmethod
  def _compute_hash(data : bytes, method='SHA256'):
    """
    Computes the hash of a `bytes` data message

    Parameters
    ----------
    data : bytes
      the input message usually obtained from a bynary jsoned dict.
      
    method : str, optional
      the hash algo. The default is 'HASH160'.


    Returns
    -------
    result : bytes, str
      hash both in bin and text format.

    """
    result = None, None
    method = method.upper()
    assert method in ['HASH160', 'SHA256', 'MD5']
        
    if method == 'MD5':
      hash_obj = md5(data)
      result = hash_obj.digest(), hash_obj.hexdigest()
    elif method == 'SHA256':
      hash_obj = sha256(data)
      result = hash_obj.digest(), hash_obj.hexdigest()
    elif method == 'HASH160':
      hb_sha256 = sha256(data).digest()
      hb_h160 = ripemd160(hb_sha256)
      result = hb_h160, binascii.hexlify(hb_h160).decode()
    return result  
  
  
  @staticmethod
  def _binary_to_text(data : bytes, method='base64'):
    """
    Encodes a bytes message as text

    Parameters
    ----------
    data : bytes
      the binary data, usually a signature, hash, etc.
      
    method : str, optional
      the method - 'base64' or other. The default is 'base64'.


    Returns
    -------
    txt : str
      the base64 or hexlified text.

    """
    assert isinstance(data, bytes)
    if method == 'base64':
      txt = base64.urlsafe_b64encode(data).decode()
    else:
      txt = binascii.hexlify(data).decode()
    return txt
  
  
  @staticmethod
  def _text_to_binary(text : str, method='base64'):
    """
    Convert from str/text to binary

    Parameters
    ----------
    text : str
      the message.
      
    method : str, optional
      the conversion method. The default is 'base64'.


    Returns
    -------
    data : bytes
      the decoded binary message.

    """
    assert isinstance(text, str), "Cannot convert non text to binary"
    if method == 'base64':
      data = base64.urlsafe_b64decode(text)
    else:
      data = binascii.unhexlify(text)
    return data  

  
  @staticmethod
  def _get_pk(private_key):
    """
    Simple wrapper to generate pk from sk


    Returns
    -------
    public_key : pk
    
    """
    return private_key.public_key()
  
  
  def _get_allowed_file(self):
    """
    Return the file path for the autorized addresses
    """
    folder = self.log.base_folder
    path = os.path.join(folder, BCct.AUTHORISED_ADDRS)
    return path  
  
  
  def address_is_valid(self, address, return_error=False):
    """
    Checks if an address is valid

    Parameters
    ----------
    address : str
      the text address.

    Returns
    -------
    bool
      True if the address is valid.

    """
    result = False
    msg = ""
    try:
      pk = self._address_to_pk(address)
      result = False if pk is None else True
    except Exception as exc:
      result = False
      msg = str(exc)
    if return_error:
      return result, msg
    return result
  
  
  def add_address_to_allowed(self, address : any):
    """
    Adds a new address or a list of addresses to the allowed list
    """
    changed = False
    if isinstance(address, str):
      address = [address]
    #endif
    if isinstance(address, list) and len(address) > 0:
      # self.P(f"Adding addresses to the allowed list:\n{address}", verbosity=1)
      # now check addresses
      lst_lines = []
      lst_addrs = []
      lst_names = []
      whitelist = self.whitelist_with_prefixes
      for addr in address:
        addr = addr.strip()
        parts = addr.split()
        if len(parts) == 0:
          continue
        addr = parts[0]
        name = parts[1] if len(parts) > 1 else ""
        is_valid, valid_msg = self.address_is_valid(addr, return_error=True)
        if not is_valid:
          self.P("WARNING: address <{}> is not valid. Ignoring.".format(addr), color='r')
          addr = "# " + addr
          name = name + INVALID_COMMENT + valid_msg
          continue # skip invalid address or go forward and add it ...
        else:
          addr = self.maybe_add_prefix(addr)
          if addr in whitelist:
            self.P("WARNING: address <{}> already in the allowed list. Ignoring.".format(addr), color='r')
            continue
          eth = self.node_address_to_eth_address(addr)
          name = name + EVM_COMMENT + eth          
        str_line = "{}{}".format(addr, ("  " + name) if len(name)>0 else "")
        lst_lines.append(str_line)
        lst_addrs.append(addr)
        lst_names.append(name)
        #endif
      #endfor
      if len(lst_lines) > 0:
        with self._whitelist_lock:
          fn = self._get_allowed_file()
          with open(fn, 'rt') as fh:
            lst_existing = fh.readlines()
          #endwith
        for line, addr, name in zip(lst_lines, lst_addrs, lst_names):
          if line not in lst_existing:
            changed = True
            lst_existing.append(line)
            self.P("Address <{}> added to the allowed list.".format(addr), color='g')
        #endfor
        if changed:
          with self._whitelist_lock:
            fn = self._get_allowed_file()
            with open(fn, 'wt') as fh:
              for line in lst_existing:
                line = line.strip()
                if line != "":
                  fh.write(f"{line}\n")
              #endfor each address in modified whitelist
            #endwith open file
          #endwith lock
        #endif changed
      #endif addresses received ok
    return changed


  def _load_and_maybe_create_allowed(self, return_names=False, return_prefix=False):
    lst_final = []
    lst_names = []
    with self._whitelist_lock:
      try:
        fn = self._get_allowed_file()
        lst_allowed = []
        if os.path.isfile(fn):
          with open(fn, 'rt') as fh:
            lst_allowed = fh.readlines()
        else:
          full_path = os.path.abspath(fn)
          self.P("WARNING: no `{}` file found. Creating empty one.".format(full_path), verbosity=1)
          with open(fn, 'wt') as fh:
            fh.write('\n')
        lst_allowed = [x.strip() for x in lst_allowed]
        lst_allowed = [x for x in lst_allowed if x != '']
        lst_lines_to_write = []
        needs_rewrite = False
        for allowed_tuple in lst_allowed:
          parts = allowed_tuple.split()
          if len(parts) == 0:
            continue
          allowed = parts[0]
          if allowed.startswith("#"):
            # skip comments but keep them if we re-write the file
            lst_lines_to_write.append(allowed_tuple)
            continue
          allowed = self._remove_prefix(allowed)
          name = parts[1] if len(parts) > 1 else ""
          is_valid, valid_msg = self.address_is_valid(allowed, return_error=True)
          if not is_valid:
            self.P("WARNING: address <{}> is not valid. Commenting {} from allowed list.".format(
              allowed, allowed_tuple), color='r'
            )
            needs_rewrite = True
            error_line = "# " + allowed_tuple + INVALID_COMMENT + valid_msg
            lst_lines_to_write.append(error_line)
          else:
            if return_prefix:
              allowed = self.maybe_add_prefix(allowed)
            lst_final.append(allowed)
            lst_names.append(name)
            if len(parts) < 3:
              eth = self.node_address_to_eth_address(allowed)
              allowed_tuple = allowed_tuple + EVM_COMMENT + eth
              needs_rewrite = True 
            lst_lines_to_write.append(allowed_tuple)
              
        if needs_rewrite:
          with open(fn, 'wt') as fh:
            for line in lst_lines_to_write:
              fh.write(f"{line}\n")
      except Exception as exc:
        self.P(f"ERROR: failed to load the allowed list of addresses: {exc}", color='r')
      #endtry
    #endwith
    if return_names:
      return lst_final, lst_names
    return lst_final
  
        
  def _remove_prefix(self, address):
    """
    Removes the prefix from the address

    Parameters
    ----------
    address : str
      the text address.

    Returns
    -------
    address : str
      the address without the prefix.
    """
    if address.startswith(BCct.ADDR_PREFIX):
      address = address[len(BCct.ADDR_PREFIX):]
    elif address.startswith(BCct.ADDR_PREFIX_OLD):
      address = address[len(BCct.ADDR_PREFIX_OLD):]
    return address
  
  def _add_prefix(self, address):
    """
    Adds the prefix to the address

    Parameters
    ----------
    address : str
      the text address.

    Returns
    -------
    address : str
      the address with the prefix.
    """
    address = self._remove_prefix(address)
    address = BCct.ADDR_PREFIX + address  
    return address
  
  
  
  def _get_binary_pk(self, pubic_key=None):
    """
    Returns the public key object

    Returns
    -------
    pk : pk
      the public key object.

    """
    if pubic_key is None:
      public_key = self.__public_key
    data = public_key.public_bytes(
      encoding=serialization.Encoding.DER, # will encode the full pk information 
      format=serialization.PublicFormat.SubjectPublicKeyInfo, # used with DER
    )    
    return data
  
  
  def _pkdata_to_addr(self, pkdata):
    txt = BCct.ADDR_PREFIX + self._binary_to_text(pkdata)
    return txt
  

  
  def _pk_to_address(self, public_key):
    """
    Given a pk object will return the simple text address.
    
    OBS: Should be overwritten in particular implementations using X962


    Parameters
    ----------
    public_key : pk
      the pk object.
      
    Returns
    -------
      text address      
    
    """
    data = self._get_binary_pk(public_key)
    txt = self._pkdata_to_addr(data)
    return txt


  def _address_to_pk(self, address):
    """
    Given a address will return the pk object
    
    OBS: Should be overwritten in particular implementations using X962


    Parameters
    ----------
    address : str
      the text address (pk).


    Returns
    -------
    pk : pk
      the pk object.

    """
    simple_address = self._remove_prefix(address)
    bpublic_key = self._text_to_binary(simple_address)
    # below works for DER / SubjectPublicKeyInfo
    public_key = serialization.load_der_public_key(bpublic_key)
    return public_key
  
  
  def _text_to_sk(self, source, from_file=False, password=None):
    """
    Construct a EllipticCurvePrivateKey from a text sk

    Parameters
    ----------
    source : str
      the text secret key or the file name if `from_file == True`.
      
    from_file: bool
      flag that allows source to be a file
      

    Returns
    -------
      sk

    """
    if from_file and os.path.isfile(source):
      self.P("Reading SK from '{}'".format(source), verbosity=2)
      with open(source, 'rt') as fh:
        data = fh.read()
    else:
      data = source
    
    bdata = data.encode()
    if password:
      pass_data = password.encode()
    else:
      pass_data = None
    private_key = serialization.load_pem_private_key(bdata, pass_data)
    return private_key
  
  def _sk_to_text(self, private_key, password=None, fn=None):
    """
    Serialize a sk as text

    Parameters
    ----------
    private_key : sk
      the secret key object.
      
    password: str
      password to be used for sk serialization
      
    fn: str:
      text file where to save the pk

    Returns
    -------
      the sk as text string

    """
    if password:
      encryption_algorithm = serialization.BestAvailableEncryption(password.encode())
    else:
      encryption_algorithm = serialization.NoEncryption()
      
    pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=encryption_algorithm        
    )     
    str_pem = pem.decode()
    if fn is not None:
      full_path = os.path.abspath(fn)
      self.P("Writing PEM-encoded key to {}".format(full_path), color='g', verbosity=2)
      with open(fn, 'wt') as fh:
        fh.write(str_pem)
    return str_pem  
  
  
  def _dict_to_json(self, dct_data, replace_nan=True, inplace=True, indent=0, encoder_cls=None):
    """
    Serialize a dict to a stable JSON string for hashing/signing.

    Parameters
    ----------
    dct_data : dict
        Input data to serialize.
    replace_nan : bool, optional
        If True, replace NaN/Inf with None before serialization.
    inplace : bool, optional
        If True, perform NaN/Inf replacement in-place on `dct_data`.
    indent : int or str, optional
        JSON indentation. If int, will be converted to spaces where needed.
    encoder_cls : type, optional
        JSONEncoder class to use. Defaults to `_ComplexJsonEncoder`.

    Returns
    -------
    str
        JSON string with sorted keys. Deterministic for a given encoder and
        Python version.
    """
    if replace_nan:
      dct_safe_data = replace_nan_inf(dct_data, inplace=inplace)
    else:
      dct_safe_data = dct_data
      
    if encoder_cls is None:
      encoder_cls = _ComplexJsonEncoder

    dumps_config = dict(
      cls=encoder_cls, 
      separators=(',',':'),
      ensure_ascii=self.__ensure_ascii_payloads,
    )
    if indent > 0:
      dumps_config['indent'] = indent    
    # we dump the data to a string then we reload and sort as there might
    # be some issues with the sorting if we have int keys that will be sorted
    # then recovered as string keys
    str_data = json.dumps(dct_safe_data, **dumps_config)
    # we reload the data to ensure 
    dct_reload = json.loads(str_data)
    # in order to ensure the data is sorted we dump it again to a string
    # IMPORTANT: we need to use the same dumps_config as before !
    str_data = json.dumps(dct_reload, sort_keys=True, **dumps_config) 
    return str_data
  
  def _create_new_sk(self):
    """
    Simple wrapper to generated pk


    Returns
    -------
    private_key : sk
    
    """
    raise NotImplementedError()
    

  
  def _verify(self, public_key, signature : bytes, data : bytes):
    """
    Verifies a `pk` signature on a binary `data` package
    

    Parameters
    ----------
    public_key : pk type
      the pk object.
      
    signature : bytes
      the binary signature.
      
    data : bytes
      the binary message.


    Returns
    -------
    result: _DotDict 
      contains `result.ok` and `result.message`

    """
    raise NotImplementedError()

  
  
  def _sign(self, data : bytes, private_key, text=False):
    """
    Sign a binary message with Elliptic Curve
    

    Parameters
    ----------
    data : bytes
      the binary message.
      
    private_key : pk
      the private key object.
      
    text : bool, optional
      return the signature as text. The default is False.

    Returns
    -------
    signature as text or binary

    """
    raise NotImplementedError()  
  
      
  
  #############################################################################
  ####                                                                     ####
  ####                          Public functions                           ####
  ####                                                                     ####
  #############################################################################
  
  
  def contains_current_address(self, lst_addresses):
    """
    Checks if the current address is in the list of addresses

    Parameters
    ----------
    lst_addresses : list
      the list of addresses.

    Returns
    -------
    bool
      True if the current address is in the list.

    """
    return self.address_in_list(self.address, lst_addresses)
  
  def address_in_list(self, node_address, lst_addresses):
    """
    Checks if the address is in the list of addresses

    Parameters
    ----------
    node_address : str
      the address.
      
    lst_addresses : list
      the list of addresses.

    Returns
    -------
    bool
      True if the address is in the list.

    """
    node_address = self._remove_prefix(node_address)
    lst = [self._remove_prefix(x) for x in lst_addresses if x is not None]
    return node_address in lst
  
  @property
  def address(self):
    """Returns the public address"""
    return self.__address
    
  
  @property
  def address_no_prefix(self):
    """Returns the public address without the prefix"""
    return self._remove_prefix(self.address)
  
  @property
  def allowed_list(self):
    """Returns the allowed command senders (non-prefixed) for the current node"""
    return self._load_and_maybe_create_allowed(return_names=False, return_prefix=False)
  
  @property
  def whitelist(self):
    """Returns the allowed command senders for the current node"""
    return self.allowed_list
  
  @property
  def whitelist_with_names(self):
    """
    Returns a tuple with the allowed list (prefixed) and a list with names
    """
    return self._load_and_maybe_create_allowed(return_names=True, return_prefix=True)
  
  
  @property
  def whitelist_with_prefixes(self):
    """
    Returns the allowed command senders (prefixed) for the current node
    """
    return self._load_and_maybe_create_allowed(return_names=False, return_prefix=True)

  
  def maybe_remove_prefix(self, address):
    """
    Removes the prefix from the address

    Parameters
    ----------
    address : str
      the text address.

    Returns
    -------
    address : str
      the address without the prefix.
    """
    return self._remove_prefix(address)  
  

  def maybe_add_prefix(self, address):
    """
    Adds the prefix to the address

    Parameters
    ----------
    address : str
      the text address.

    Returns
    -------
    address : str
      the address with the prefix.
    """
    return self._add_prefix(address)
    
  
  def dict_digest(self, dct_data, return_str=True):
    """Generates the hash of a dict object given as parameter"""
    str_data = self._dict_to_json(dct_data, replace_nan=True)
    bin_hex_hash, hex_hash = self._compute_hash(str_data.encode())
    if return_str:
      return hex_hash
    else:
      return bin_hex_hash
  
  
  def save_sk(self, fn, password=None):
    """
    Saves the SK with or without password

    Parameters
    ----------
    fn : str
      SK file name.
    password : str, optional
      optional password. The default is None.

    Returns
    -------
    fn : str
      saved file name.

    """
    self.P("Serializing the private key...", verbosity=2)
    _ = self._sk_to_text(
      private_key=self.__private_key,
      password=password,
      fn=fn
    )
    return fn
  
  
  def _generate_data_for_hash(
      self,
      dct_data,
      replace_nan=True,
      encoder_cls=None,
      include_sign_canon=False,
    ):
    """
    Build the canonical JSON string used for hashing/signing.

    Parameters
    ----------
    dct_data : dict
        Full payload dict that may include non-data fields.
    replace_nan : bool, optional
        If True, replace NaN/Inf with None before serialization.
    encoder_cls : type, optional
        JSONEncoder class to use for serialization.
    include_sign_canon : bool, optional
        If True, keep `SIGN_CANON_V` in the hashed payload.

    Returns
    -------
    str
        Canonical JSON string containing only data fields.

    Notes
    -----
    May mutate `dct_data` if `replace_nan=True` via in-place NaN/Inf replacement.
    """
    assert isinstance(dct_data, dict), "Cannot compute hash on non-dict data"
    if self.eth_enabled:
      dct_only_data = {k:dct_data[k] for k in dct_data if k not in ALL_NON_DATA_FIELDS}
    else:
      dct_only_data = {k:dct_data[k] for k in dct_data if k not in NO_ETH_NON_DATA_FIELDS}
    if include_sign_canon and BCct.SIGN_CANON_V in dct_data:
      dct_only_data[BCct.SIGN_CANON_V] = dct_data[BCct.SIGN_CANON_V]
    #endif
    str_data = self._dict_to_json(
      dct_only_data, 
      replace_nan=replace_nan, 
      inplace=True, # will replace inplace the np.nan and np.inf with None
      encoder_cls=encoder_cls
    )
    return str_data
  
  def safe_dict_to_json(self, dct_data, replace_nan=True, indent=0):
    """
    Serialize a dict to JSON without filtering non-data fields.

    Parameters
    ----------
    dct_data : dict
        Input dict to serialize.
    replace_nan : bool, optional
        If True, replace NaN/Inf with None before serialization.
    indent : int or str, optional
        JSON indentation. If int, will be converted to spaces where needed.

    Returns
    -------
    str
        JSON string representation of the input dict.

    Notes
    -----
    May mutate `dct_data` if `replace_nan=True` via in-place NaN/Inf replacement.
    """
    assert isinstance(dct_data, dict), "Cannot compute hash on non-dict data"
    str_data = self._dict_to_json(
      dct_data, 
      replace_nan=replace_nan, 
      inplace=True, # will replace inplace the np.nan and np.inf with None
      indent=indent
    )
    return str_data
    
  
  def compute_hash(
      self,
      dct_data,
      return_all=False,
      replace_nan=True,
      encoder_cls=None,
      include_sign_canon=False,
    ):
    """
    Computes the hash of a dict object

    Parameters
    ----------
    dct_data : dict
      the input message as a dict.
      
    return_all: bool, optional
      if `True` will return the binary hash as well. Default `False`
      
    replace_nan: bool, optional
      will replace inplace `np.nan` and `np.inf` with `None` before hashing. Default `True`
    
    encoder_cls : type, optional
      JSONEncoder class to use for serialization.
    include_sign_canon : bool, optional
      If True, keep `SIGN_CANON_V` in the hashed payload. This only affects
      hash/signature reconstruction; it does not add the field to `dct_data`.

    Returns
    -------
    result : str or tuple(bytes, bytes, str) if `return_all` is `True`
      
    Notes
    -----
    May mutate `dct_data` if `replace_nan=True` via in-place NaN/Inf replacement.
    """
    str_data = self._generate_data_for_hash(
      dct_data,
      replace_nan=replace_nan,
      encoder_cls=encoder_cls,
      include_sign_canon=include_sign_canon,
    )
    bdata = bytes(str_data, 'utf-8')
    bin_hexdigest, hexdigest = self._compute_hash(bdata)
    if return_all:
      result = bdata, bin_hexdigest, hexdigest
    else:
      result = hexdigest
    return result

  def _bump_verify_canon_stats(
      self,
      sender_address,
      canon_version,
      persist=True,
    ):
    """
    Update in-memory verification stats and periodically persist to disk.

    Parameters
    ----------
    sender_address : str or None
        Address used for per-sender accounting. If None, uses "UNKNOWN".
    canon_version : str or None
        Canonicalization bucket used (for example "v1", "v2", or
        "unversioned").
    persist : bool, optional
        If True, schedule periodic best-effort persistence. Latency-sensitive
        callers may keep the in-memory accounting while flushing explicitly
        outside their hot path.

    Notes
    -----
    Stats buckets are verification outcomes, not always wire versions.
    In particular, ``unversioned`` means the payload did not
    include `SIGN_CANON_V` and verified on the first pass using the current
    encoder without hashing `SIGN_CANON_V`. It must not be interpreted as an
    explicit `v2` message.
    """
    if canon_version is None:
      return
    sender_key = sender_address or "UNKNOWN"
    should_flush = False
    with self._verify_canon_stats_lock:
      total = self._verify_canon_stats.setdefault("total", {})
      total[canon_version] = total.get(canon_version, 0) + 1

      by_sender = self._verify_canon_stats.setdefault("by_sender", {})
      sender_stats = by_sender.setdefault(
        sender_key,
        {
          self.SIGN_CANON_V_CURRENT: 0,
          self.SIGN_CANON_V_LEGACY: 0,
          self.SIGN_CANON_V_UNVERSIONED: 0,
        }
      )
      sender_stats[canon_version] = sender_stats.get(canon_version, 0) + 1
      self._verify_canon_stats_counter += 1
      if (
        self._verify_canon_stats_flush_every
        and self._verify_canon_stats_counter % self._verify_canon_stats_flush_every == 0
      ):
        should_flush = True
    if should_flush and persist:
      self._schedule_verify_canon_stats_flush()

  def _schedule_verify_canon_stats_flush(self):
    """Signal one coalescing persistence worker without blocking verify()."""
    if not self._verify_canon_stats_path:
      return False
    with self._verify_canon_stats_worker_lock:
      self._verify_canon_stats_flush_event.set()
      worker = self._verify_canon_stats_worker
      if worker is None or not worker.is_alive():
        worker = Thread(
          target=self._run_verify_canon_stats_flush,
          name="verify-canon-stats-writer",
          daemon=True,
        )
        self._verify_canon_stats_worker = worker
        worker.start()
    return True

  def _run_verify_canon_stats_flush(self):
    """Persist the newest requested snapshot and coalesce overlapping work."""
    while True:
      self._verify_canon_stats_flush_event.clear()
      with self._verify_canon_stats_lock:
        snapshot = deepcopy(self._verify_canon_stats)
      self._flush_verify_canon_stats(snapshot)

      with self._verify_canon_stats_worker_lock:
        if self._verify_canon_stats_flush_event.is_set():
          continue
        self._verify_canon_stats_worker = None
        return

  def wait_for_verify_canon_stats_flush(self, timeout=None):
    """Wait for an already requested best-effort stats write to finish."""
    deadline = None if timeout is None else monotonic() + max(timeout, 0)
    while True:
      with self._verify_canon_stats_worker_lock:
        worker = self._verify_canon_stats_worker
      if worker is None:
        return True

      remaining = None
      if deadline is not None:
        remaining = max(deadline - monotonic(), 0)
      worker.join(timeout=remaining)
      if worker.is_alive():
        return False

  def flush_verify_canon_stats(self, wait=False, timeout=None):
    """Request a latest stats snapshot, optionally waiting for persistence."""
    scheduled = self._schedule_verify_canon_stats_flush()
    if not scheduled or not wait:
      return scheduled
    return self.wait_for_verify_canon_stats_flush(timeout=timeout)

  def _flush_verify_canon_stats(self, snapshot):
    """
    Persist verification stats snapshot to disk as JSON.

    Parameters
    ----------
    snapshot : dict
        Stats data to write.
    """
    stats_path = self._verify_canon_stats_path
    if not stats_path:
      return
    try:
      os.makedirs(os.path.dirname(stats_path), exist_ok=True)
      tmp_path = stats_path + ".tmp"
      with open(tmp_path, "wt") as fh:
        json.dump(snapshot, fh, sort_keys=True)
      os.replace(tmp_path, stats_path)
    except Exception as exc:
      self.P(
        "Failed to persist verify canon stats: {}".format(exc),
        color='r',
        verbosity=2,
      )
    return
  
  
  def sign(self, dct_data: dict, add_data=True, use_digest=True, replace_nan=True, eth_sign=False) -> str:
    """
    Generates the signature for a dict object.
    Does not add the signature to the dict object


    Parameters
    ----------
    dct_data : dict
      the input message as a dict.
      
    add_data: bool, optional
      will add signature and address to the data dict (also digest if required). Default `True`
      
    use_digest: bool, optional  
      will compute data hash and sign only on hash
      
    replace_nan: bool, optional
      will replace `np.nan` and `np.inf` with `None` before signing. 
      
    eth_sign: bool, optional
      will also sign the data with the Ethereum account. Default `False`

    Notes
    -----
    Adds `SIGN_CANON_V` to the dict before hashing when `add_data=True`.
    `v2` signs the field as part of the payload so older SDKs, which hash
    unknown fields, can still verify the message.
    Only `v1` and `v2` are accepted as explicit canon versions. Any other
    value raises `ValueError` to avoid producing signatures that `verify()`
    would later reject as unknown.
    `add_data` controls whether signature metadata is written back to
    `dct_data`; it does not by itself decide whether `SIGN_CANON_V` is part
    of the hashed payload. That is controlled by the canon version contract.
    When `add_data=False` and `v2` signing is requested, a working copy is
    created only if needed so `SIGN_CANON_V` can still be part of the hash
    without mutating the caller's payload.

    Returns
    -------
      text signature

        
      IMPORTANT: 
        It is quite probable that the same sign(sk, hash) will generate different signatures

    """
    result = None
    assert isinstance(dct_data, dict), "Cannot sign on non-dict data"
    
    sign_canon_v = dct_data.get(BCct.SIGN_CANON_V, self.SIGN_CANON_V_CURRENT)
    if sign_canon_v not in (self.SIGN_CANON_V_CURRENT, self.SIGN_CANON_V_LEGACY):
      raise ValueError("Unknown signing canon version: {}".format(sign_canon_v))
    include_sign_canon = sign_canon_v == self.SIGN_CANON_V_CURRENT
    dct_to_sign = dct_data
    if include_sign_canon and BCct.SIGN_CANON_V not in dct_data:
      if add_data:
        dct_data[BCct.SIGN_CANON_V] = sign_canon_v
      else:
        # Stage SIGN_CANON_V for hashing without mutating the caller payload.
        dct_to_sign = deepcopy(dct_data)
        dct_to_sign[BCct.SIGN_CANON_V] = sign_canon_v
    elif add_data and BCct.SIGN_CANON_V not in dct_data:
      dct_data[BCct.SIGN_CANON_V] = sign_canon_v

    bdata, bin_hexdigest, hexdigest = self.compute_hash(
      dct_to_sign,
      return_all=True,
      replace_nan=replace_nan,
      include_sign_canon=include_sign_canon,
    )
    text_data = bdata.decode()
    if use_digest:
      bdata = bin_hexdigest # to-sign data is the hash
    # finally sign either full or just hash
    result = self._sign(data=bdata, private_key=self.__private_key, text=True)
    if add_data:
      # now populate dict
      dct_data[BCct.SIGN] = result
      dct_data[BCct.SENDER] = self.address
      
      if self._eth_enabled:
        dct_data[BCct.ETH_SENDER] = self.eth_address
        ### add eth signature
        dct_data[BCct.ETH_SIGN] = "0xBEEF"
        if eth_sign:
          eth_sign_info = self.eth_sign_text(text_data, signature_only=False)
          # can be replaced with dct_data[BCct.ETH_SIGN] = self.eth_sign_text(bdata.decode(), signature_only=True)
          eth_sign = eth_sign_info.get('signature')
          dct_data[BCct.ETH_SIGN] = eth_sign
        ### end eth signature
      if use_digest:
        dct_data[BCct.HASH] = hexdigest
    return result
    
  
  
  def verify(
      self, 
      dct_data: dict, 
      signature: str=None, 
      sender_address: str=None, 
      return_full_info=True,
      verify_allowed=False,
      replace_nan=True,
      log_hash_sign_fails=True,
      persist_canon_stats=True,
    ):
    """
    Verifies the signature validity of a given text message

    Parameters
    ----------
    dct_data : dict
      dict object that needs to be verified against the signature.
        
    signature : str, optional
      the text encoded signature. Extracted from dict if missing
      
    sender_address : str, optional
      the text encoded public key. Extracted from dict if missing
      
    return_full_info: bool, optional
      if `True` will return more than `True/False` for signature verification
      
    verify_allowed: bool, optional
      if true will also check if the address is allowed by calling `check_allowed`
      
    replace_nan: bool, optional
      will replace `np.nan` and `np.inf` with `None` before verifying. Default `True`
    
    log_hash_sign_fails: bool, optional
      if `True` will log the verification failures for hash and signature issues. Default `True`

    persist_canon_stats: bool, optional
      if `True`, successful verification may schedule asynchronous canonical
      statistics persistence. Set to `False` on latency-sensitive paths that
      explicitly flush the in-memory counters later. Default `True`.
    
    Notes
    -----
    If `SIGN_CANON_V` is missing, verification attempts the current encoder
    without hashing `SIGN_CANON_V` first, then falls back to the legacy
    variant.
    If `SIGN_CANON_V` is present, only the specified version is used.
    For unversioned payloads, a deepcopy is used for hashing to avoid
    mutating the input dict during the dual attempt.
    Verification stats for unversioned payloads use the ``unversioned``
    bucket when the first attempt succeeds.
    That bucket identifies a successful reconstruction path, not an explicit
    signed wire version.

    Returns
    -------
    bool / VerifyMessage
      returns `True` if signature verifies else `False`. 
      returns `VerifyMessage` structure if return_full_info (default `True`)

    """
    result = False

    if signature is None:
      signature = dct_data.get(BCct.SIGN)
    
    if sender_address is None:
      sender_address = dct_data.get(BCct.SENDER)          
    
    verify_msg = VerifyMessage()
    verify_msg.sender = sender_address

    if sender_address is None:
      verify_msg.message = 'Sender address is NULL'
      verify_msg.valid = False
      if log_hash_sign_fails:
        self.P("Signature failed on msg from {}: {}".format(
          sender_address, verify_msg.message
          ), color='r', verbosity=1,
        )
      if return_full_info:
        return verify_msg
      return verify_msg.ok

    if signature is None:
      verify_msg.message = 'Signature is NULL'
      verify_msg.valid = False
      if log_hash_sign_fails:
        self.P("Signature failed on msg from {}: {}".format(
          sender_address, verify_msg.message
          ), color='r', verbosity=1,
        )
      if return_full_info:
        return verify_msg
      return verify_msg.ok

    try:
      bsignature = self._text_to_binary(signature)
      pk = self._address_to_pk(sender_address)
    except Exception as exc:
      verify_msg.message = str(exc)
      verify_msg.valid = False
      if log_hash_sign_fails:
        self.P("Signature failed on msg from {}: {}".format(
          sender_address, verify_msg.message
          ), color='r', verbosity=1,
        )
      if return_full_info:
        return verify_msg
      return verify_msg.ok

    def _verify_with_encoder(
        dct_for_hash,
        encoder_cls,
        pk,
        bsignature,
        include_sign_canon=False,
      ):
      try:
        bdata_json, bin_hexdigest, hexdigest = self.compute_hash(
          dct_for_hash,
          return_all=True,
          replace_nan=replace_nan,
          encoder_cls=encoder_cls,
          include_sign_canon=include_sign_canon,
        )
      except Exception as exc:
        _verify_msg = VerifyMessage()
        _verify_msg.message = str(exc)
        _verify_msg.valid = False
        _verify_msg.sender = sender_address
        return _verify_msg

      _verify_msg = VerifyMessage()
      received_digest = dct_for_hash.get(BCct.HASH)
      if received_digest:
        # we need to verify hash and then verify signature on hash
        if hexdigest != received_digest:
          _verify_msg.message = "Corrupted digest!"
          _verify_msg.valid = False
          _verify_msg.sender = sender_address
          return _verify_msg
        #endif hash failed
        bdata = bin_hexdigest
      else:
        # normal signature on data
        bdata = bdata_json
      #endif has hash or not

      try:
        _verify_msg = self._verify(public_key=pk, signature=bsignature, data=bdata)
      except Exception as exc:
        _verify_msg.message = str(exc)
        _verify_msg.valid = False
      _verify_msg.sender = sender_address
      return _verify_msg

    sign_canon_v = dct_data.get(BCct.SIGN_CANON_V)
    used_canon_v = None
    dct_for_hash = dct_data

    if sign_canon_v is None:
      # deepcopy in case second verify it s needed in case
      # dct_data would have been mutated by the first verify
      dct_for_hash = deepcopy(dct_data)
      verify_msg = _verify_with_encoder(dct_for_hash, _ComplexJsonEncoder, pk, bsignature)
      if verify_msg.valid:
        used_canon_v = self.SIGN_CANON_V_UNVERSIONED
      else:
        verify_msg_legacy = _verify_with_encoder(dct_for_hash, _LegacyComplexJsonEncoder, pk, bsignature)
        verify_msg = verify_msg_legacy
        if verify_msg.valid:
          used_canon_v = self.SIGN_CANON_V_LEGACY
    elif sign_canon_v == self.SIGN_CANON_V_CURRENT:
      verify_msg = _verify_with_encoder(
        dct_for_hash,
        _ComplexJsonEncoder,
        pk,
        bsignature,
        include_sign_canon=True,
      )
      if verify_msg.valid:
        used_canon_v = self.SIGN_CANON_V_CURRENT
    elif sign_canon_v == self.SIGN_CANON_V_LEGACY:
      verify_msg = _verify_with_encoder(dct_for_hash, _LegacyComplexJsonEncoder, pk, bsignature)
      if verify_msg.valid:
        used_canon_v = self.SIGN_CANON_V_LEGACY
    else:
      verify_msg.message = "Unknown signing canon version: {}".format(sign_canon_v)
      verify_msg.valid = False
      verify_msg.sender = sender_address

    if verify_msg.valid:
      self._bump_verify_canon_stats(
        sender_address,
        used_canon_v,
        persist=persist_canon_stats,
      )
    
    if not verify_msg.valid:
      if log_hash_sign_fails and signature is not None and sender_address is not None:
        self.P("Signature failed on msg from {}: {}".format(
          sender_address, verify_msg.message
          ), color='r', verbosity=1,
        )
    elif verify_allowed and verify_msg.valid:
      if not self.is_allowed(sender_address):
        verify_msg.message = "Signature ok but address {} not in {}.".format(sender_address, BCct.AUTHORISED_ADDRS)
        verify_msg.valid = False
      #endif not allowed
    #endif ok but authorization required
    
    if return_full_info:
      result = verify_msg
    else:
      result = verify_msg.ok
    return result
  
  
  def is_allowed(self, sender_address: str):
    to_search_address = self._remove_prefix(sender_address)
    is_allowed = to_search_address in self.allowed_list or to_search_address == self._remove_prefix(self.address)
    return is_allowed
  
  
  def encrypt(self, data, destination):
    """
    Encrypts the data for a given destination

    Parameters
    ----------
    data : dict
      the data to be encrypted.
      
    destination : str
      the destination address.

    Returns
    -------
    None.

    """
    raise NotImplementedError()
      
  def decrypt(self, data):
    """
    Decrypts the data

    Parameters
    ----------
    data : dict
      the data to be decrypted.

    Returns
    -------
    None.

    """
    raise NotImplementedError()


  def reconcile_dauth_job_secrets(self, payload, network=None, request_timeout=(10, 60)):
    """
    Reconcile and persist a job's secrets on dAuth without fetching its secrets.

    Parameters
    ----------
    payload : dict
      Job ID, expected_pipeline_cid and prepared pipeline_configs keyed by node.
      Optional identity_aliases contains pairs of current and source plugin
      identities for generated scale-up instances. The protocol oracle signs
      this body; dAuth reuses hidden values from the current bound bundle.
      Lifecycle requests instead include a signed ``operation`` and an ``action``
      (prepare, status, commit, revoke or delete). Preparation supplies fresh
      secret fragments for the operation's immutable redacted R1FS plan;
      publication supplies a coordinator-signed pointer. No bundle is fetched.
    network : str, optional
      Network whose configured dAuth endpoint and oracle registry are used.
      Defaults to the engine network.
    request_timeout : tuple or float, optional
      Explicit HTTP timeout, defaulting to ``(10, 60)`` seconds.

    Returns
    -------
    dict
      Authenticated result containing job_id, redacted pipeline_configs and
      pipeline_cid. Lifecycle results bind operation_id, plan_cid and action;
      prepare/status return a boolean prepared flag. Neither form returns a
      secret bundle. The lifecycle caller owns retries of its stable operation.

    Raises
    ------
    ValueError
      If the payload, response or response authentication is invalid.
    DauthSecretRecordTooLarge
      If an authenticated dAuth server refused because the chain store does not
      accept a secret record of the job for its size (final: the same request fails
      again). It is a ValueError too.
    RuntimeError
      If signing, transport or the reconciliation operation fails.

    Notes
    -----
    The caller must be a protocol oracle. This mutating request is never retried:
    a timeout does not establish whether dAuth persisted the result. Deployment
    failure does not restore metadata in the unversioned path. Lifecycle
    preparation leaves the active pointer unchanged; commit/delete publish only
    at the coordinator's finalization step. Request and response bodies are
    never logged by this method. A signed refusal is logged in red with only the
    refusing server's ``server_alias`` and the action ("job update" for a request
    without an operation) before the RuntimeError is raised.

    One refusal is named. When the answer's ``reason`` field (``DAUTH_REASON``) is
    ``record_too_large`` (``DAUTH_REASON_RECORD_TOO_LARGE``), ``DauthSecretRecordTooLarge``
    is raised with this client's own fixed text, which a caller can pass on to the
    job's owner. The refused record is the copy of the requested revision or the copy
    of the job's current revision kept for a rollback, so the text names both. The
    field is read only in a refusal, and only after the answer's
    signature, signer and nonce were checked. Any other value of it, or none, is
    the same RuntimeError as before, and the ``error`` text of an answer is never
    used. A dAuth server of an earlier release sends no ``reason``.

    Examples
    --------
    >>> # a coordinator revoking the secrets of a deployment operation
    >>> result = engine.reconcile_dauth_job_secrets({
    ...   "job_id": "7", "action": "revoke",
    ...   "operation": {"operation_id": "op", "plan_cid": "plan"},
    ... })
    >>> result["action"]
    'revoke'
    """
    if not isinstance(payload, dict):
      raise ValueError("Invalid dAuth reconciliation payload.")
    operation = payload.get("operation")
    if "operation" in payload:
      if not isinstance(operation, dict) or payload.get("action") not in ("prepare", "status", "commit", "revoke", "delete"):
        raise ValueError("Invalid dAuth deployment-secret payload.")
      if payload["action"] in ("commit", "delete") and not isinstance(payload.get("pointer"), dict):
        raise ValueError("Invalid dAuth deployment publication pointer.")
    elif not isinstance(payload.get("pipeline_configs"), dict):
      raise ValueError("Invalid dAuth reconciliation payload.")
    signed_body = deepcopy(payload)
    selected_network = network if network is not None else self.evm_network
    url = self.get_network_data(selected_network)[dAuth.EvmNetData.DAUTH_URL_KEY]
    reconcile_url = url.replace("/get_auth_data", "/reconcile_job_secrets")
    signed_body[DAUTH_NONCE] = hex(int(time() * 1000))
    try:
      self.sign(signed_body)
    except Exception:
      raise RuntimeError("dAuth reconciliation request could not be signed.") from None
    try:
      response = requests.post(reconcile_url, json={"body": signed_body}, timeout=request_timeout)
    except requests.RequestException:
      raise RuntimeError("dAuth reconciliation transport could not be confirmed.") from None
    if response.status_code != 200:
      raise RuntimeError("dAuth reconciliation service is unavailable.")
    try:
      response_data = response.json()
    except (TypeError, ValueError):
      raise ValueError("Invalid dAuth reconciliation response.") from None
    result = response_data.get("result") if isinstance(response_data, dict) else None
    if not isinstance(result, dict):
      raise ValueError("Invalid dAuth reconciliation response.")
    try:
      verification = self.verify(result, log_hash_sign_fails=False)
    except Exception:
      raise ValueError("Invalid dAuth reconciliation response signature.") from None
    if not getattr(verification, "valid", False):
      raise ValueError("Invalid dAuth reconciliation response signature.")
    try:
      signer_eth = self.node_address_to_eth_address(verification.sender)
      authorized = self.web3_is_dauth_oracle(signer_eth, network=selected_network)
    except Exception:
      raise ValueError("Unauthorized dAuth reconciliation response signer.") from None
    if not authorized:
      raise ValueError("Unauthorized dAuth reconciliation response signer.")
    if result.get(DAUTH_NONCE) != signed_body[DAUTH_NONCE]:
      raise ValueError("dAuth reconciliation response nonce mismatch.")
    if result.get("status") != "success" or result.get("error") not in (None, ""):
      # Name the server that refused: the signed answer always carries its alias, and the caller's retry log
      # does not say which dAuth server answered. Only lifecycle requests have an action.
      self.P("dAuth server {} refused secret reconciliation ({}).".format(
        result["server_alias"], payload["action"] if operation is not None else "job update"), color='r')
      if result.get(dAuth.DAUTH_REASON) == dAuth.DAUTH_REASON_RECORD_TOO_LARGE:
        # The one refusal a dAuth server names, by a reason code from a closed set of one: the chain store
        # refused the job's secret record for its size, so the same request can never succeed. Read only
        # here, after the signature, signer and nonce checks above. The text is this client's own: of the
        # answer nothing but the code is used. Before, this refusal raised the RuntimeError below, which
        # callers answer as "try again". A ValueError of its own type, so that a caller can end the request's
        # work at once. The text names both copies the server refuses for size: the requested revision's and
        # the current revision's kept for a rollback (before, it told the owner of either to target fewer nodes).
        raise DauthSecretRecordTooLarge("The deployment's secret record is larger than the store accepts: "
                                        "the new revision, or the current one kept for a rollback, has too many "
                                        "nodes or too large configurations.")
      raise RuntimeError("dAuth rejected secret reconciliation.")
    if operation is not None:
      if (
        result.get("job_id") != str(payload.get("job_id"))
        or result.get("operation_id") != operation.get("operation_id")
        or result.get("plan_cid") != operation.get("plan_cid")
        or result.get("action") != payload["action"]
      ):
        raise ValueError("Invalid dAuth deployment-secret result.")
      if payload["action"] in ("prepare", "status") and type(result.get("prepared")) is not bool:
        raise ValueError("Invalid dAuth preparation status.")
      if payload["action"] == "prepare" and not result["prepared"]:
        raise RuntimeError("dAuth deployment-secret preparation is incomplete.")
      if payload["action"] in ("commit", "delete") and (
        "pipeline_cid" not in result or result["pipeline_cid"] != payload["pointer"].get("pipeline_cid")
      ):
        raise ValueError("Invalid dAuth publication result.")
      return result
    configs = result.get("pipeline_configs")
    if (
      result.get("job_id") != str(payload.get("job_id"))
      or not isinstance(result.get("pipeline_cid"), str)
      or not result["pipeline_cid"]
      or not isinstance(configs, dict)
      or not configs
      or configs.keys() != payload["pipeline_configs"].keys()
      or any(not isinstance(config, dict) for config in configs.values())
    ):
      raise ValueError("Invalid dAuth reconciliation result.")
    return result


  def get_dauth_job_secret_bundle(
    self,
    job_id,
    revision=None,
    network=None,
    request_timeout=(60, 120),
  ):
    """
    Fetch signed dAuth secrets for a revision or an existing unversioned job.

    Parameters
    ----------
    job_id : Any
      Identifier of the job whose secrets are requested. It is normalized to
      a stripped string before signing and comparison.

    revision : str or None, optional
      Immutable secret revision from DEEPLOY_SPECS.secret_revision. Omit only
      for an existing unversioned pipeline; dAuth validates that it has not
      transitioned to the revision-based lifecycle. Explicit revisions never
      fall back to the unversioned lookup.

    network : str, optional
      EVM network whose dAuth URL should be used. The engine network is used
      when omitted.

    request_timeout : tuple or float, optional
      Timeout forwarded to ``requests.post``. The default is ``(60, 120)``.

    Returns
    -------
    dict
      Full secret bundle returned by the dAuth server.

    Raises
    ------
    ValueError
      If the job ID, signature, or response payload is invalid.

    RuntimeError
      If the HTTP request fails or dAuth rejects the request.
    """
    if job_id is None:
      raise ValueError("Job ID is required for dAuth secret resolution.")
    normalized_job_id = str(job_id).strip()
    if not normalized_job_id:
      raise ValueError("Job ID is required for dAuth secret resolution.")

    if revision is not None:
      if not isinstance(revision, str) or not revision.strip():
        raise ValueError("Secret revision must be a non-empty string.")
      revision = revision.strip()

    selected_network = network if network is not None else self.evm_network
    network_data = self.get_network_data(selected_network)
    url = network_data[dAuth.EvmNetData.DAUTH_URL_KEY]
    secrets_url = url.replace(
      "/get_auth_data",
      "/get_secrets"
    )

    request_nonce = hex(int(time() * 1000))
    signed_body = {
      "job_id": normalized_job_id,
      DAUTH_NONCE: request_nonce,
    }
    if revision is not None:
      signed_body["revision"] = revision
    self.sign(signed_body)
    try:
      response = requests.post(
        secrets_url,
        json={"body": signed_body},
        timeout=request_timeout,
      )
    except requests.RequestException as exc:
      raise RuntimeError("dAuth secret request failed.") from exc

    if response.status_code in (401, 403):
      raise ValueError("dAuth secret request is not authorized.")
    if response.status_code != 200:
      raise RuntimeError(
        "dAuth secret request failed with HTTP status {}.".format(response.status_code)
      )

    try:
      response_data = response.json()
    except (TypeError, ValueError) as exc:
      raise ValueError("dAuth secret response is not valid JSON.") from exc
    if not isinstance(response_data, dict):
      raise ValueError("dAuth secret response must be a dictionary.")

    result = response_data.get("result")
    if not isinstance(result, dict):
      raise ValueError("dAuth secret response result must be a dictionary.")

    try:
      verification = self.verify(result, log_hash_sign_fails=False)
    except Exception as exc:
      raise ValueError("dAuth secret response signature is invalid.") from exc
    if not getattr(verification, "valid", False):
      raise ValueError("dAuth secret response signature is invalid.")
    try:
      signer_eth_address = self.node_address_to_eth_address(verification.sender)
    except Exception as exc:
      raise ValueError("dAuth secret response signer is invalid.") from exc
    try:
      is_dauth_oracle = self.web3_is_dauth_oracle(
        signer_eth_address,
        network=selected_network,
      )
    except Exception as exc:
      raise RuntimeError("dAuth oracle registry lookup is unavailable.") from exc
    if not is_dauth_oracle:
      raise ValueError("dAuth secret response signer is not authorized.")

    if result.get(DAUTH_NONCE) != request_nonce:
      raise ValueError("dAuth secret response nonce does not match the request.")
    if result.get("error") not in [None, ""]:
      if type(result.get("retryable")) is not bool:
        raise ValueError("dAuth secret rejection is missing retryability information.")
      if not result["retryable"]:
        raise ValueError("dAuth secret request was rejected.")
      raise RuntimeError("dAuth secret request is temporarily unavailable.")
    if result.get("status") != "success":
      raise ValueError("dAuth secret response status is invalid.")
    if result.get("job_id") != normalized_job_id:
      raise ValueError("dAuth secret response job ID does not match the request.")

    if result.get("revision") != revision:
      raise ValueError("dAuth secret response revision does not match the request.")

    encrypted_secret_bundle = result.get("encrypted_secret_bundle")
    if not isinstance(encrypted_secret_bundle, str) or not encrypted_secret_bundle:
      raise ValueError("dAuth encrypted secret bundle is invalid.")
    try:
      decrypted_secret_bundle = self.decrypt(
        encrypted_data_b64=encrypted_secret_bundle,
        sender_address=verification.sender,
      )
      secret_bundle = json.loads(decrypted_secret_bundle)
    except Exception as exc:
      raise ValueError("dAuth secret bundle decryption failed.") from exc
    if not isinstance(secret_bundle, dict):
      raise ValueError("dAuth secret bundle must be a dictionary.")
    if secret_bundle.get("job_id") != normalized_job_id:
      raise ValueError("dAuth secret bundle job ID does not match the request.")
    if secret_bundle.get("revision") != revision:
      raise ValueError("dAuth secret bundle revision does not match the request.")
    return secret_bundle
  
  

  def _request_mqtt_login(self, sender_alias=dAuth.DAUTH_SENDER_ALIAS_DEFAULT, *, dauth_endp=None):
    """Request a verified MQTT login and a fixed diagnostic code for failures.

    Parameters
    ----------
    sender_alias : str, optional
      Alias associated with this requesting identity.
    dauth_endp : str or None, optional
      Explicit issuer URL, or None to use normal dAuth URL selection.

    Returns
    -------
    tuple of (dict or None, str or None)
      Verified broker pair or a safe failure code. The MQTT slot checks that
      the password is a usable token for its original account.

    Examples
    --------
    >>> # Core and standalone sessions use this same request during MQTT login.
    """
    return self.dauth_autocomplete(
      dauth_endp=dauth_endp, add_env=False, max_tries=1, request_timeout=(10, 60),
      mqtt_renewal=True, _mqtt_failure_code=True, sender_alias=sender_alias,
    )

  def dauth_autocomplete(
    self, 
    dauth_endp=None, 
    add_env=True, 
    debug=False, 
    max_tries=5,
    network=None,
    return_full_data=False,
    debug_data=False,
    request_timeout=(60, 120),
    private_credentials=False,
    deferred_env_keys=(),
    mqtt_renewal=False,
    _mqtt_failure_code=False,
    **kwargs
  ):
    """
    Autocompletes the environment with the dAuth information.

    Sends a signed dAuth request (nonce, app/SDK/core versions and any extra fields) to a dAuth oracle,
    verifies the signature of the answer, adds the whitelisted addresses it carries to the allowed list
    and, when `add_env` is set, writes the env keys it returns into `os.environ`. A request is sent up to
    `max_tries` times until an oracle answers with status 200.

    A busy oracle (status 429/503/504/524, or no answer within the read timeout) is not a bad URL: the
    method pauses before asking it again (a base of 2 s doubled per try, so 2, 4, 8, 16 s, capped at 30 s,
    then times a random 0.5-1.5 jitter, so one pause lasts at most 45 s) and, if the last try met a busy
    oracle, returns {} so the caller can try again later instead of giving up. Any other status (such as
    an outage's 530), refused connections, connect timeouts and other errors are retried at once without
    a pause and, on the last try, return None, so a node start-up does not keep waiting for a dAuth that
    nobody serves. The result follows the last answer only.

    Every request declares support for memory-only secrets (``sender_memory_secrets``).
    A response can include the oracle-only secret encrypted to the requesting node. This
    method verifies the signature, then independently checks the verified signer's dAuth
    registry membership on the selected EVM network before attempting decryption.

    Parameters
    ----------
    dauth_endp : str, optional
      dAuth URL. When missing or too short, the URL comes from the dAuth environment variable or,
      without it, from the data of `network`.
    add_env : bool, optional
      When True (the default), the env keys received from dAuth are written into `os.environ`.
    debug : bool, optional
      When True, log the names of the request's fields and the answer status. Forced on for test/dev
      networks.
    max_tries : int, optional
      Maximum number of requests to send (default 5); at least one is always sent.
    network : str, optional
      EVM network name; None means the network of this engine.
    return_full_data : bool, optional
      When True, return the JSON answer of the status-200 response, which ends the tries (or {} when no
      try got one), instead of the env keys. Its whitelist entry is removed once applied.
    debug_data : bool, optional
      When True, fields given in `kwargs` may override the nonce and version fields of the request;
      when False (the default), the SDK's own nonce and version fields win.
    request_timeout : tuple of (float, float), optional
      (connect, read) timeouts in seconds for each request; default (60, 120).
    private_credentials : bool, optional
      With ``add_env=True``, omit the ten stock credentials from environment
      installation. The verified return value keeps the existing grant fields.
      The default preserves the legacy environment installation for direct calls.
    deferred_env_keys : collection of str, optional
      Additional grants that the caller handles privately. They remain in the
      verified return value without being installed in the process environment.
    mqtt_renewal : bool, optional
      Make a single request and return only the verified MQTT login. Suppress
      logging and skip all setup changes, including environment, whitelist,
      oracle secret and revocation state updates.
    _mqtt_failure_code : bool, optional
      Internal MQTT login source option returning the grant and a fixed failure
      code instead of the legacy return value for a renewal request.
    **kwargs
      Extra fields added to the signed request body. Without any, the default sender alias is sent.

    Returns
    -------
    dict or None
      By default, returns the granted environment keys. An empty dictionary
      indicates no keys were granted, the last request met a busy oracle, or
      a response signature was invalid. An invalid URL or other exhausted
      request failure returns None. With ``return_full_data=True``, returns the
      parsed HTTP 200 response, or an empty dictionary if no such response
      was parsed or the signature was invalid. When EE_VPN_IMPL is set,
      returns None in either mode.

    Notes
    -----
    An answer with an invalid signature returns {} at once, without further tries.
    An absent registry membership or a registry error leaves the existing
    memory holder unchanged while ordinary dAuth fields can still be applied.
    An eligible signer's field replaces the holder only if it decrypts to a
    nonempty string. The field is removed from any returned full answer and
    stays out of environment variables regardless of ``add_env``. Receipt logs
    the same 16-digit startup fingerprint as a seed's environment provisioning.
    Debug logs list request field names because a full signed request can be replayed.

    Examples
    --------
    >>> dct_env = engine.dauth_autocomplete(max_tries=3)
    >>> if dct_env is None:
    ...   pass  # invalid URL, no oracle reachable or an error status: a hard failure
    ... elif len(dct_env) == 0:
    ...   pass  # busy oracle, no keys granted or an invalid signature: the caller may try again later
    """
    mqtt_renewal = mqtt_renewal is True  # Only an explicit renewal call sets the signed protocol flag.
    include_failure_code = mqtt_renewal and _mqtt_failure_code
    if EE_VPN_IMPL:
      return (None, "no_grant") if include_failure_code else None
    #endif EE_VPN_IMPL
    
    from ratio1._ver import __VER__ as sdk_version
      
    MIN_LEN = 10
    # Default result in case of invalid URL should be None
    # An empty dict will mean that the URL is valid, but the node
    # does not have a license associated with it.
    dct_env = None
    done = False
    tries = 0
    in_env = False
    url = dauth_endp
    dct_response = {}
    renewal_failure = "invalid_endpoint"  # Overridden once a request is attempted.
    log_request = (lambda *_args, **_kwargs: None) if mqtt_renewal else self.P  # Renewal leaves diagnostics to MQTT.
    if mqtt_renewal:
      max_tries = 1  # The wrapper owns renewal pacing across all login threads.
    else:
      self.dauth_revoked_by = None  # Only full startup dAuth updates the rotation state.

    # Network handling
    if network is None:
      network = self.evm_network
      
    if not debug:
      if 'test' in network.lower() or 'dev' in network.lower():
        debug = True
        log_request("Enabling dAuth debug mode for test/dev network '{}'".format(network))

    # URL handling
    if not isinstance(url, str) or len(url) < MIN_LEN:
      if DAUTH_ENV_KEY in os.environ:
        in_env = True
        url = os.environ[DAUTH_ENV_KEY]
      else:
        network_data = self.get_network_data(network)
        url = network_data[dAuth.EvmNetData.DAUTH_URL_KEY]
      #endif not in env
      
    if isinstance(url, str) and len(url) > MIN_LEN:
      # Valid URL
      if dauth_endp is None:
        if in_env:
          log_request("Found dAuth URL in environment: '{}'".format(url))
        else:
          log_request("Using default dAuth URL: '{}'".format(url))
      eth_short = self.eth_address[:6] + '...' + self.eth_address[-4:]
      while not done:
        log_request(f"<{eth_short}> ({network}) dAuth with `{url}`... (try {tries + 1} / {max_tries})")
        # Set only when this try meets a busy oracle; reset on every try so that a pause follows only a busy
        # answer to this try, never an earlier one.
        busy = False
        renewal_failure = "request_error"
        try:
          if debug_data:
            to_send = {
              DAUTH_NONCE : str(uuid.uuid4())[:8],
              dAuth.DAUTH_SENDER_APP_VER  : app_version,
              dAuth.DAUTH_SENDER_SDK_VER  : sdk_version,
              dAuth.DAUTH_SENDER_CORE_VER : core_version,
              **kwargs,
            }
          else:
            to_send = {
              **kwargs,
              DAUTH_NONCE : str(uuid.uuid4())[:8],
              dAuth.DAUTH_SENDER_APP_VER  : app_version,
              dAuth.DAUTH_SENDER_SDK_VER  : sdk_version,
              dAuth.DAUTH_SENDER_CORE_VER : core_version,
            }
          ######
          if len(kwargs) == 0:
            to_send[dAuth.DAUTH_SENDER_ALIAS] = dAuth.DAUTH_SENDER_ALIAS_DEFAULT
          ######
          # Declare that this client keeps memory-only secrets out of its environment and logs, so dAuth may
          # send it the oracle-only secret. Set after the caller's fields, so `kwargs` cannot drop it.
          to_send[dAuth.DAUTH_SENDER_MEMORY_SECRETS] = not mqtt_renewal  # Login does not need the oracle secret.
          if mqtt_renewal:
            to_send.pop(dAuth.DAUTH_SENDER_MQTT_JWT_KEY, None)  # Only private startup can request signing material.
            to_send[dAuth.DAUTH_MQTT_RENEWAL] = True  # This must be present before the request is signed.
          self.sign(to_send)    
          json_to_send = {'body' : to_send}
          if debug:
            # The field names only: the signed body is a request anyone who reads this log could send again.
            log_request(f"Requesting dAuth (timeout={request_timeout}): {url} with fields {sorted(to_send)}")
          response = requests.post(url, json=json_to_send, timeout=request_timeout)
          if debug:
            log_request(f"Received response (status {response.status_code}).")
          if response.status_code == 200:
            renewal_failure = "invalid_reply"  # A transport success may still be malformed or unsigned.
            dct_response = response.json()
            dct_result = dct_response.get('result', {}) or {}
            dct_dauth = dct_result.get(DAUTH_SUBKEY, {})
            if mqtt_renewal and not isinstance(dct_dauth, dict):
              dct_env = {}
              break  # The signed auth object must be a mapping, even if it is empty.
            dct_dauth = dct_dauth or {}  # Preserve legacy startup handling of absent grants.
            server_alias = dct_result.get(
              dAuth.DAUTH_SERVER_ALIAS, dAuth.DAUTH_ALIAS_UNK
            )
            server_addr = dct_result.get(
              BCctbase.SENDER, dAuth.DAUTH_ADDR_UNK
            )
            # never log the response body: it carries the node's env secrets
            log_request(f"Response received from {server_alias} <{server_addr}>.")
            # Verification diagnostics must not print any part of a secret-bearing response.
            verification_options = {"persist_canon_stats": False} if mqtt_renewal else {}  # Login does not write stats to disk.
            ver_result = self.verify(dct_result, log_hash_sign_fails=False, **verification_options)
            if ver_result.valid:
              log_request(f"Signature from {server_alias} <{server_addr}> is valid.", color='g')
            else:
              log_request(f"Signature from {server_alias} <{server_addr}> is INVALID.", color='r')
              if include_failure_code:
                return None, renewal_failure
              return {}

            if mqtt_renewal:
              from ..const.environment import ENVIRONMENT  # Avoid the blockchain engine's comms import cycle.

              mqtt_fields = (ENVIRONMENT.EE_MQTT_USER, ENVIRONMENT.EE_MQTT)
              if not dct_dauth.get(dAuth.DAUTH_REVOKED) and all(dct_dauth.get(key) for key in mqtt_fields):
                pair = {key: dct_dauth[key] for key in mqtt_fields}  # Even older issuers cannot apply other grants here.
                return (pair, None) if include_failure_code else pair
              # An accepted legacy response may carry a version note. Only missing grants or revocation reject it.
              renewal_failure = "refused" if dct_dauth.get("error") or dct_dauth.get(dAuth.DAUTH_REVOKED) else "no_grant"
              dct_env = {}
              break

            issuer_key = None
            if not private_credentials or kwargs.get(dAuth.DAUTH_SENDER_MQTT_JWT_KEY) is not True:
              dct_dauth.pop(dAuth.DAUTH_MQTT_JWT_KEY, None)  # Only the node's private startup path requests this key.
            elif dAuth.DAUTH_MQTT_JWT_KEY in dct_dauth and dct_dauth[dAuth.DAUTH_MQTT_JWT_KEY] != "null":
              issuer_key, failure = _mqtt_issuer_key(self, dct_dauth[dAuth.DAUTH_MQTT_JWT_KEY], ver_result.sender, network)
              if failure:
                self.P(f"MQTT signing key grant refused (reason={failure})", color='r')
                return {}  # Bad provisioning must never silently become a legacy grant.

            # The oracle-only secret, sent only to an oracle that set the flag above. It is popped out of the
            # answer before anything else reads it, so it reaches neither os.environ, the returned answer nor a log.
            oracle_secret = dct_dauth.pop(dAuth.DAUTH_ORACLE_SECRET, None)
            if oracle_secret is not None:
              # Fail closed until the supplied network's registry confirms the verified signer.
              authorized = False
              try:
                # Registry failure or an invalid identity leaves authorization false.
                authorized = self.web3_is_dauth_oracle(
                  self.node_address_to_eth_address(ver_result.sender), network=network,
                )
              except Exception:
                self.P("Could not verify the oracle secret response signer against the dAuth registry.", color='r')
              if authorized:
                # Decrypt with the same identity whose signature and eligibility were checked.
                oracle_secret = self.decrypt(encrypted_data_b64=oracle_secret, sender_address=ver_result.sender)
                if not isinstance(oracle_secret, str) or not oracle_secret:
                  # Preserve the holder if decryption returns no usable passphrase.
                  self.P(f"Oracle secret from {server_alias} <{server_addr}> does not decrypt: not kept.", color='r')
                else:
                  # Keep the shared value in memory, where this node's dAuth server reads it.
                  BaseBlockEngine.__oracle_secret = oracle_secret
                  self.P(f"Oracle secret from {server_alias} <{server_addr}> kept in process memory.", color='g')
                  # Record the same startup check value as the seeds without exposing the secret.
                  self.P(f"Oracle R1FS startup fingerprint: {_oracle_startup_fingerprint(oracle_secret)}", color='g')
              else:
                self.P("Oracle secret was ignored because the response signer is not a verified dAuth oracle.", color='r')

            # Revoked-key verdict: trusted only from a registered dAuth oracle, since
            # the node replaces its key on it. One registry read, only in this case.
            revoked_address = dct_dauth.get(dAuth.DAUTH_REVOKED)
            if revoked_address is not None and revoked_address == self.address:
              try:
                if self.web3_is_dauth_oracle(self.node_address_to_eth_address(server_addr), network=network):
                  self.dauth_revoked_by = server_addr
                  self.P(f"dAuth oracle {server_alias} <{server_addr}> reports this node key as revoked.", color='r')
              except Exception as exc:
                self.P(f"Could not check dAuth oracle <{server_addr}>: {exc}", color='r')

            # whitelist
            whitelist = dct_dauth.pop(dAuth.DAUTH_WHITELIST, [])
            if isinstance(whitelist, (str, list)) and len(whitelist) > 0:
              if isinstance(whitelist, str):
                whitelist = [whitelist]
              self.P(f"Found {len(whitelist)} whitelist addresses in dAuth response.", color='y')
              self.add_address_to_allowed(whitelist)
            else:
              self.P(f"No whitelist addresses found in dAuth response.", color='d')
            # end whitelist

            error = dct_dauth.get('error', None)

            dct_env = {
              key: value for key, value in dct_dauth.items()
              if key.startswith(dAuth.DAUTH_ENV_KEYS_PREFIX) and key != dAuth.DAUTH_MQTT_JWT_KEY
            }
            if issuer_key is not None and not return_full_data:
              dct_env[dAuth.DAUTH_MQTT_JWT_KEY] = issuer_key  # Only the private grant return receives cleartext.
            if len(dct_env) > 0:
              self.P("Found {} keys in dAuth response.".format(len(dct_env)), color='g')
              for k, v in dct_env.items():
                # Private consumers take these fields directly from this verified reply.
                if (not add_env or k in deferred_env_keys or k == dAuth.DAUTH_MQTT_JWT_KEY
                    or (private_credentials and k in dAuth.DAUTH_CREDENTIAL_ENV_KEYS)):
                  continue
                try:
                  if not isinstance(v, str):
                    v = json.dumps(v)
                except:
                  v = str(v)
                # key names only, never the values
                if k not in os.environ:
                  self.P(f"  Adding key `{k}` to env.", color='y')
                else:
                  self.P(f"  Overwrite  `{k}` in env.", color='y')
                os.environ[k] = v  # Keep the legacy environment encoding for operating settings.
              #endfor each key in dAuth response
              if error is not None:
                self.P(f"Server message: {error}", color='y')
            else:
              self.P(f"dAuth rejected node: {error}", color='r')
            done = True
          else:
            log_request(f"Error in dAuth response: {response.status_code}", color='r')  # The body can carry credentials.
            renewal_failure = "refused" if response.status_code in (400, 401, 403) else "http_failure"
            # 429 (too many requests), 503 (service unavailable), 504 and Cloudflare's 524 (the proxy in front
            # of the oracle timed out waiting for it) mean an overloaded oracle, not a bad URL: worth a pause.
            busy = response.status_code in (429, 503, 504, 524)
            # {}: a busy oracle, worth asking again later. Any other status is a failure (None), also when an
            # earlier try was busy, so the result follows the last answer.
            dct_env = {} if busy else None
        # ConnectTimeout is a subclass of Timeout, so it is caught first: it must not count as busy.
        except requests.exceptions.ConnectTimeout as exc:
          log_request(f"Error in dAuth URL request: {exc}", color='r')
          renewal_failure = "timeout"
          # Nothing answered at that address (outage or wrong URL): a failure, retried at once without a pause.
          dct_env = None
        except requests.exceptions.Timeout as exc:
          log_request(f"dAuth request timed out: {exc}", color='r')
          renewal_failure = "timeout"
          # Only ReadTimeout gets here (ConnectTimeout was caught above): the connection was accepted but no
          # answer came within the read timeout, so the oracle counts as busy.
          busy = True
          # {}: a busy oracle, not a bad URL: worth asking again later.
          dct_env = {}
        except Exception as exc:
          log_request(f"Error in dAuth URL request: {exc}", color='r')
          if isinstance(exc, requests.exceptions.ConnectionError):
            renewal_failure = "unreachable"
          # Request failed somewhere so dct_env will be set again to None.
          dct_env = None
        #end try
        tries += 1
        if tries >= max_tries:
          done = True    
        elif busy:
          # Pause (about 2, 4, 8, 16 s, jittered) before asking a busy oracle again. Other failures
          # are retried at once, as before.
          pause_s = min(30, 2 ** tries) * np.random.uniform(0.5, 1.5)
          log_request(f"Retrying dAuth in {pause_s:.0f}s...")
          # Wait before the next try instead of asking again at once: spreads the load on the busy oracle.
          sleep(pause_s)
      #end while
    else:
      # Invalid URL, thus dct_env will remain None
      log_request(f"dAuth URL is not valid: {url}", color='r')
    #end if url is valid
    if include_failure_code:
      return None, renewal_failure
    if return_full_data and not mqtt_renewal:
      return dct_response
    return dct_env


  def dauth_announce_node_key(self, announcement, network=None, request_timeout=(30, 60)):
    """
    Send dAuth the announcement that maps a revoked node key to this engine's key.

    dAuth keeps only the first new key announced for each revoked key. The request is
    signed by this engine (the new key); `announcement` is the one returned by
    `rotate_private_key`, signed by the revoked key.

    Parameters
    ----------
    announcement : dict
      Announcement signed by the revoked key.
    network : str, optional
      EVM network; defaults to the engine's network.
    request_timeout : tuple, optional
      Connect and read timeouts for the HTTP request.

    Returns
    -------
    dict
      dAuth's signed answer: `new_node` (the address stored for the revoked key, None
      if none) and `confirmed` (True once dAuth's peers confirmed that address).
    """
    selected_network = network if network is not None else self.evm_network
    # same endpoint choice as `dauth_autocomplete`: the configured one, else the network's
    url = os.environ.get(DAUTH_ENV_KEY) or self.get_network_data(selected_network)[dAuth.EvmNetData.DAUTH_URL_KEY]
    announce_url = url.replace("/get_auth_data", "/announce_node_key")
    body = {
      dAuth.DAUTH_KEY_ROTATION: announcement,
      DAUTH_NONCE: hex(int(time() * 1000)),
    }
    self.sign(body)
    response = requests.post(announce_url, json={"body": body}, timeout=request_timeout)
    if response.status_code != 200:
      raise RuntimeError("dAuth node key announcement failed with HTTP status {}.".format(response.status_code))
    result = response.json().get("result")
    verification = self.verify(result, log_hash_sign_fails=False) if isinstance(result, dict) else None
    if verification is None or not verification.valid:
      raise ValueError("Invalid dAuth node key announcement response.")
    # The answer ends the retries, so it must come from a dAuth oracle and be about this request.
    if not self.web3_is_dauth_oracle(self.node_address_to_eth_address(verification.sender), network=selected_network):
      raise ValueError("Unauthorized dAuth node key announcement response signer.")
    if result.get(DAUTH_NONCE) != body[DAUTH_NONCE]:
      raise ValueError("dAuth node key announcement response nonce mismatch.")
    if result.get("error"):
      raise RuntimeError("dAuth refused the node key announcement: {}".format(result["error"]))
    if result.get("old_node") != announcement.get(BCct.SENDER):
      raise ValueError("dAuth node key announcement response is for another node.")
    return result


  def verify_node_key_rotation(self, proof):
    """
    Check a node key rotation proof: the request built by `dauth_announce_node_key`,
    signed by the new key, carrying the announcement signed by the replaced key.

    Parameters
    ----------
    proof : dict
      The signed request.

    Returns
    -------
    tuple
      `(old_node, new_node)` internal addresses.

    Raises
    ------
    ValueError
      If the proof is malformed, for another network, or a signature is invalid.
    """
    announcement = proof.get(dAuth.DAUTH_KEY_ROTATION) if isinstance(proof, dict) else None
    if not isinstance(announcement, dict):
      raise ValueError("Missing node key announcement.")
    old_node = announcement.get(BCct.SENDER)
    new_node = announcement.get('new_node')
    if (
      announcement.get('purpose') != dAuth.DAUTH_KEY_ROTATION_PURPOSE
      or announcement.get('network') != self.evm_network
      or not isinstance(old_node, str) or not isinstance(new_node, str)
      or not isinstance(proof.get(BCct.SENDER), str)
    ):
      raise ValueError("Invalid node key announcement.")
    new_eth = self.node_address_to_eth_address(new_node).lower()
    if (
      self.node_address_to_eth_address(proof[BCct.SENDER]).lower() != new_eth
      or self.node_address_to_eth_address(old_node).lower() == new_eth
    ):
      raise ValueError("Invalid node key announcement.")
    if (
      not self.verify(announcement, log_hash_sign_fails=False).valid
      or not self.verify(proof, log_hash_sign_fails=False).valid
    ):
      raise ValueError("Invalid node key announcement signature.")
    return old_node, new_node
