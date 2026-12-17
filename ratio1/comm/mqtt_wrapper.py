# PAHO
# TODO: implement config validation and base config format
# TODO: add queue for to_send messages

# TODO: adding a lock for accessing self._mqttc should solve some of the bugs, but it introduces a new one
# basically, when a user thread calls send, they should acquire the lock for the self._mqttc object
# and use it to send messages. However, if the mqttc has loop started but did not connect, the lock will
# prevent the client from ever connecting.

import base64
import os
import json
import socket
import ssl
from collections import deque
from contextlib import nullcontext
from hashlib import sha256
from threading import Event, Lock
from time import monotonic, sleep, strftime, time

import paho.mqtt.client as mqtt
from paho.mqtt import __version__ as mqtt_version

from ..const import BASE_CT, COLORS, COMMS, ENVIRONMENT, PAYLOAD_CT
from ..logging.base_logger import BaseLogger

from importlib import resources as impresources
from .. import certs
from ..comm.base_comm_wrapper import BaseCommWrapper
from .mqtt_diagnostics import MQTTReceiveDiagnostics, format_mqtt_endpoint


_SDK_LOGGER_ID_GENERATOR = BaseLogger.get_unique_id
_MQTT_REQUEST_FAILURES = frozenset({  # Accept only locally defined diagnostic codes from a login source.
  "http_failure", "invalid_endpoint", "invalid_reply", "no_grant", "refused", "request_error", "timeout", "unreachable",
})


class _MQTTTrustSetupError(Exception):
  """Identify local MQTT trust configuration failures.

  Parameters
  ----------
  None

  Returns
  -------
  _MQTTTrustSetupError
    An internal marker for a failed setup before connecting.

  Examples
  --------
  >>> error = _MQTTTrustSetupError()
  """


def _connection_failure_reason(error, stage):
  """Classify a local failure without rendering the exception.

  Parameters
  ----------
  error : Exception
    Failure from constructing or starting one MQTT client.
  stage : str
    Fixed transport step.

  Returns
  -------
  str
    Safe failure category.

  Examples
  --------
  >>> _connection_failure_reason(ConnectionRefusedError(), 'connect')
  'tcp_connection_refused'
  """
  if isinstance(error, _MQTTTrustSetupError):
    return 'tls_trust_setup_failed'
  if stage == 'client_setup':
    return 'client_setup_failed'
  if isinstance(error, ssl.SSLCertVerificationError):
    return 'tls_verification_failed'
  if isinstance(error, ssl.SSLError):
    return 'tls_handshake_failed'
  if isinstance(error, socket.gaierror):
    return 'dns_resolution_failed'
  if isinstance(error, ConnectionRefusedError):
    return 'tcp_connection_refused'
  if isinstance(error, TimeoutError):
    return 'transport_timeout'
  return 'connect_failed' if stage == 'connect' else 'mqtt_loop_start_failed'


def _disconnect_message(kind, code):
  """Render the existing safe disconnect history text.

  Parameters
  ----------
  kind : str
    Graceful, unexpected or unknown disconnect.
  code : int or None
    Validated Paho code, if known.

  Returns
  -------
  str
    Historical status message without endpoint details.

  Examples
  --------
  >>> _disconnect_message('graceful', 0)
  'Graceful disconnect.'
  """
  return 'Graceful disconnect.' if kind == 'graceful' else f'Unexpected disconnect (code={code}).'


def _token_reuse_window(username, token):
  """Read the scheduling window of a dAuth-issued MQTT token.

  The broker verifies the signature. Here we only determine whether the
  password has the expected claims and how long it may be reused.

  Parameters
  ----------
  username : str
    Expected node address, including its original case.
  token : str
    Password from an authenticated dAuth response.

  Returns
  -------
  float or None
    Half of the remaining lifetime, from zero to 30 minutes, or None for a
    malformed or incompatible password.

  Examples
  --------
  >>> _token_reuse_window("seed", "static-password") is None
  True
  """
  if not isinstance(username, str) or not username.startswith("0xai_") or not isinstance(token, str):
    return None  # The refresh slot is reserved for per-node grants.
  try:
    header, payload, signature = (
      base64.b64decode(segment + "=" * (-len(segment) % 4), altchars=b"-_", validate=True)
      for segment in token.split(".")
    )  # dAuth emits exactly three unpadded base64url segments.
    header, claims = json.loads(header), json.loads(payload)
  except ValueError:
    return None  # Malformed password inputs never become renewable.
  if (not isinstance(header, dict) or header.get("alg") != "ES256" or len(signature) != 64
      or not isinstance(claims, dict) or claims.get("username") != username or type(claims.get("exp")) is not int):
    return None  # Reject passwords that do not match the issuer's token contract.
  now = time()  # Read wall time once, when the token arrives.
  remaining = min(max(claims["exp"], now), now + 3600) - now  # Bound skew before arithmetic on the claim.
  return remaining / 2


class _MqttLogin:
  """Keep the one current MQTT credential and its login scope in memory.

  Parameters
  ----------
  username, token : str
    The node address and initial broker credential.
  source : callable
    Function returning an authenticated broker pair and safe failure reason,
    or a replacement token or None from an older Core provider.
  hosts : collection of str
    Authorized broker candidates for the startup credential.
  port : int
    Authorized broker port.
  require_tls : bool
    Whether the signed broker profile requires TLS.
  reuse_window : float
    Seconds after receipt during which login reuses the initial token.
  owner_engine : object or None
    Authenticated Edge engine explicitly supplied by a node-owned SDK session.
  broker_grant : dict or None
    Startup broker assignment to share with that engine's sessions.

  Returns
  -------
  _MqttLogin
    A node-wide or session-local login with serialized refresh.

  Examples
  --------
  >>> # MQTTWrapper.register_node_login installs the current node's login.
  """

  def __init__(self, username, token, source, hosts, port, require_tls, reuse_window, owner_engine=None, broker_grant=None):
    """Bind the bootstrap password and its signed broker scope.

    Parameters
    ----------
    username, token : str
      Initial node credentials.
    source : callable
      Function for obtaining replacements.
    hosts : collection of str
      Authorized candidate brokers.
    port : int
      Authorized broker port.
    require_tls : bool
      Whether matching wrappers must use TLS.
    reuse_window : float
      Initial reuse window in seconds.
    owner_engine : object or None
      Authenticated Edge engine for embedded SDK sessions.
    broker_grant : dict or None
      Privately held startup broker assignment.

    Returns
    -------
    None

    Examples
    --------
    >>> # The wrapper registers this slot after startup dAuth succeeds.
    """
    self.username = username
    self.bootstrap_fingerprint = sha256(token.encode()).digest()  # Match scoped transports without retaining a second password.
    self.hosts = frozenset(hosts)  # Pin the endpoints even when renewal reports a different allocation.
    self.port = str(port)  # Core config may carry an environment string for the same port.
    self.require_tls = require_tls
    self.source = source
    self.owner_engine = owner_engine  # The exact engine object confers access to the private startup profile.
    self.broker_grant = broker_grant.copy() if broker_grant is not None else None
    self.token = token
    self.reuse_until = monotonic() + reuse_window
    self.next_request = float("-inf")  # The first eligible login may request immediately.
    self.lock = Lock()

  def password(self):
    """Refresh at a real login and let concurrent callers share its result.

    Parameters
    ----------
    None

    Returns
    -------
    tuple of (str, str or None)
      Current token and a safe failure code only for the caller that attempted renewal.

    Examples
    --------
    >>> # An MQTT login reuses the same password during its reuse window.
    """
    reason = None
    with self.lock:
      now = monotonic()  # Waiters reevaluate the slot after a request finishes.
      if now >= self.reuse_until and now >= self.next_request:
        try:
          token = self.source()  # Only one caller can contact dAuth for this login.
          if isinstance(token, tuple):
            token, request_failure = token
            if isinstance(request_failure, str) and request_failure in _MQTT_REQUEST_FAILURES:
              reason = request_failure
            if isinstance(token, dict):
              if token.get(ENVIRONMENT.EE_MQTT_USER) != self.username:
                reason = "username_mismatch"
              token = token.get(ENVIRONMENT.EE_MQTT)
          if reason is None:
            window = _token_reuse_window(self.username, token)
            if window:  # Keep the previous value when the issuer returns an invalid or expired password.
              self.token = token
              self.reuse_until = monotonic() + window
            elif window == 0:
              reason = "expired_token"
            else:
              reason = "no_grant" if token is None else "invalid_token"
        except Exception:
          reason = "request_error"  # Never include arbitrary exception text in MQTT logs.
        finally:
          self.next_request = monotonic() + 30  # A slow failure cannot cause a burst from waiting callers.
      return self.token, reason  # Emit diagnostics only after releasing the shared login lock.


class MQTTWrapper(BaseCommWrapper):
  _node_login = None  # Standalone sessions and static seeds do not install a process login.

  @staticmethod
  def register_node_login(username, token, source, hosts, port, require_tls=False, *, owner_engine=None, broker_grant=None):
    """Register one verified startup login for the Edge node process.

    Parameters
    ----------
    username, token : str
      Case-sensitive node address and token from the accepted dAuth grant.
    source : callable
      No-argument function returning a signed replacement token or None.
    hosts : collection of str
      Broker candidates authorized by the startup grant.
    port : int
      Port authorized by the username and password's broker assignment.
    require_tls : bool, optional
      Require TLS if the startup grant did.
    owner_engine : object, optional
      Authenticated Edge engine passed explicitly to node-owned SDK sessions.
    broker_grant : dict, optional
      Startup broker parameters for those sessions, including their private
      password, using their normal signed-grant format.

    Returns
    -------
    bool
      Whether the supplied password enabled per-node renewal.

    Examples
    --------
    >>> MQTTWrapper.register_node_login("seed", "static", lambda: None, ["broker"], 8883)
    False
    """
    window = _token_reuse_window(username, token)
    if window is None:
      return False  # Static and malformed credentials retain their existing login path.
    MQTTWrapper._node_login = _MqttLogin(
      username, token, source, hosts, port, require_tls, window, owner_engine, broker_grant,
    )
    return True

  @staticmethod
  def _node_broker_grant(engine):
    """Resolve the startup profile for an SDK session using the node's engine.

    Parameters
    ----------
    engine : object or None
      Engine explicitly supplied to the session constructor.

    Returns
    -------
    dict or None
      Verified startup broker settings for the registered engine, if any.

    Examples
    --------
    >>> MQTTWrapper._node_broker_grant(None) is None
    True
    """
    login = MQTTWrapper._node_login
    if engine is None or login is None or engine is not login.owner_engine:
      return None  # Another engine, even with the same address, has its own broker profile.
    return login.broker_grant.copy() if login.broker_grant is not None else None

  def _password_for_login(self):
    """Select the MQTT password without modifying the transport configuration.

    Parameters
    ----------
    None

    Returns
    -------
    str
      Current node token for an assigned connection, or its configured password.

    Examples
    --------
    >>> # Each Paho client creation resolves its password just before login.
    """
    password = self.cfg_pass
    login = MQTTWrapper._node_login if self._allow_node_login else self._session_login
    if login is None or self.cfg_user != login.username:
      return password  # An unrelated username never waits for renewal.
    if (self.cfg_host not in login.hosts or str(self.cfg_port) != login.port
        or (login.require_tls and not self.is_secured)
        or not isinstance(password, str) or sha256(password.encode()).digest() != login.bootstrap_fingerprint):
      return password  # Preserve explicit passwords, local endpoints, and separate transport settings.
    token, reason = login.password()
    if reason is not None:
      self._diagnostics.log_status(f"MQTT login renewal failed (reason={reason})", color='y', verbosity=0)
    return token

  def __init__(self,
               log,
               config,
               recv_buff=None,
               send_channel_name=None,
               recv_channel_name=None,
               comm_type=None,
               on_message=None,
               post_default_on_message=None,  # callback that gets called after custom or default rcv callback
               debug_errors=False,
               connection_name='MqttWrapper',
               verbosity=1,
               periodic_receive=False,
               **kwargs):
    """Build a Paho wrapper with independent transport diagnostics.

    Parameters
    ----------
    log : Logger
      Wrapper logger.
    config : dict
      MQTT settings and send and receive channel definitions.
    recv_buff : object, optional
      Buffer used by the default MQTT message callback.
    send_channel_name, recv_channel_name : str or None, optional
      Configured send and receive channel keys.
    comm_type : str or None, optional
      Communicator role.
    on_message, post_default_on_message : callable or None, optional
      Custom Paho callback and optional post-receive callback.
    debug_errors : bool, optional
      Enable local failure logging for connection attempts.
    connection_name : str, optional
      Prefix used in the wire client identifier.
    verbosity : int, optional
      Wrapper log verbosity.
    periodic_receive : bool, optional
      Enable the receive-silence watch after subscription confirmation.
    **kwargs : dict
      Options forwarded to the base communication wrapper.

    Returns
    -------
    None

    Examples
    --------
    >>> wrapper = MQTTWrapper(log=log, config=config, recv_buff=buffer)  # doctest: +SKIP
    """
    self._mqttc = None
    self._broker_hosts = None
    self._broker_index = 0
    self._active_host = None
    self._client_endpoint = None  # Local log context for the active MQTT generation only.
    self._session_login = None  # A verified independent SDK session can bind its own renewable login.
    self._allow_node_login = True  # Core wrappers already receive the scoped node transport config.
    self.debug_errors = debug_errors if verbosity <=1 else True
    self._thread_name = None
    self.connected = False
    self.disconnected = False
    self._nr_full_retries = 0
    self.__nr_dropped_messages = 0
    self.__nr_stale_messages = 0
    # Nest state locks only under _client_lock, never across Paho calls or waits.
    self._client_lock = Lock()
    self._subscription_lock = Lock()
    self._pending_subacks = {}
    self._early_subacks = {}
    self._subscription_status = {
      'ready': False,
      'acknowledged_topics': [],
      'rejected_topics': [],
      'timed_out_topics': [],
      'stale_callbacks': 0,
    }
    self.__lifecycle_lock = Lock()
    self.__pending_publishes = {}
    self.__early_publish_callbacks = set()
    self.__pending_subscriptions = {}
    self.__early_subscribe_callbacks = {}
    self.__active_subscriptions = {}
    self.__retired_client_ids = set()
    self.__lifecycle = {
      'publish_attempts': 0,
      'publish_handoff_accepted': 0,
      'publish_handoff_rejected': 0,
      'publish_completed': 0,
      'broker_acknowledged': 0,
      'publish_abandoned': 0,
      'stale_publish_callbacks': 0,
      'subscribe_attempts': 0,
      'subscribe_handoff_accepted': 0,
      'subscribe_handoff_rejected': 0,
      'subscribe_requested': 0,
      'subscribe_confirmed': 0,
      'subscribe_rejected': 0,
      'subscribe_downgraded': 0,
      'subscribe_abandoned': 0,
      'stale_subscribe_callbacks': 0,
      'stale_connect_callbacks': 0,
      'stale_disconnect_callbacks': 0,
      'intentional_disconnect_callbacks': 0,
    }
    self._disconnected_log = deque(maxlen=10)
    self._disconnected_counter = 0
    self._custom_on_message = on_message
    self._post_default_on_message = post_default_on_message
    self._connection_name = connection_name
    self.last_disconnect_log = ''

    self.DEBUG = False

    super(MQTTWrapper, self).__init__(
      log=log,
      config=config,
      recv_buff=recv_buff,
      send_channel_name=send_channel_name,
      recv_channel_name=recv_channel_name,
      comm_type=comm_type,
      verbosity=verbosity,
      **kwargs
    )

    if self.recv_channel_name is not None and on_message is None:
      assert self._recv_buff is not None

    channel = self.recv_channel_name or self.send_channel_name
    self._diagnostics = MQTTReceiveDiagnostics(
      self._log_diagnostic,
      self._safe_channel_name(channel),
      receive_disabled=self.recv_channel_name is None or self._explicit_recv_topics == (),
    )
    self._diagnostics.set_periodic(periodic_receive)
    self._diagnostics.log_status(f"Initializing MQTTWrapper using Paho MQTT v{mqtt_version}")
    return

  @staticmethod
  def _safe_channel_name(channel):
    """Return a trusted role label for a configured channel.

    Parameters
    ----------
    channel : str or None
      Receive or send channel configuration key.

    Returns
    -------
    str
      Standard channel key or a fixed label for a custom channel.

    Examples
    --------
    >>> MQTTWrapper._safe_channel_name('CTRL_CHANNEL')
    'CTRL_CHANNEL'
    """
    return channel if channel in COMMS.COMMUNICATION_VALID_CHANNELS else 'CUSTOM'

  def P(self, s, color=None, verbosity=1, **kwargs):
    """Log wrapper status with an allowlisted communicator role.

    Parameters
    ----------
    s : str
      Message compiled by the wrapper.
    color : str or None, optional
      Logger color or severity.
    verbosity : int, optional
      Minimum verbosity for the event.
    **kwargs : dict
      Additional logger options.

    Returns
    -------
    None

    Examples
    --------
    >>> wrapper.P('MQTT connection released.')  # doctest: +SKIP
    """
    if verbosity <= self.verbosity:
      if color is None or color[:1] not in ('e', 'r', 'y'):
        color = COLORS.COMM
      role = self._comm_type if self._comm_type in COMMS.COMMUNICATION_VALID_TYPES else 'CUSTOM'
      self.log.P(f'[{self.comm_log_prefix}][{role[:7]}] {s}', color=color, **kwargs)

  def _log_diagnostic(self, message, color=None, verbosity=0):
    """Write a queued transport log without holding wrapper or observer locks.

    Parameters
    ----------
    message : str
      Diagnostic formatted from trusted labels and measurements.
    color : str or None, optional
      Error or warning color.
    verbosity : int, optional
      Minimum verbosity, with zero used for lifecycle diagnostics.

    Returns
    -------
    None

    Examples
    --------
    >>> wrapper._log_diagnostic('MQTT connection recovered')  # doctest: +SKIP
    """
    self.P(message, color=color, verbosity=verbosity)

  def set_periodic_receive(self, enabled):
    """Opt this receiver into monitoring for a gap in its periodic deliveries.

    Parameters
    ----------
    enabled : bool
      Whether the effective receive role normally delivers at least every 60 s.

    Returns
    -------
    None

    Examples
    --------
    >>> wrapper.set_periodic_receive(True)  # doctest: +SKIP
    """
    diagnostics = getattr(self, '_diagnostics', None)
    if diagnostics is not None:
      diagnostics.set_periodic(enabled)

  def check_receive_diagnostics(self):
    """Evaluate due MQTT diagnostics immediately.

    The wrapper also checks the deadlines while the owning thread is blocked.

    Parameters
    ----------
    None

    Returns
    -------
    None

    Examples
    --------
    >>> wrapper.check_receive_diagnostics()  # doctest: +SKIP
    """
    diagnostics = getattr(self, '_diagnostics', None)
    if diagnostics is not None:
      diagnostics.check()

  def record_receive_processed(self):
    """Count downstream processing at the caller's acceptance boundary.

    Parameters
    ----------
    None

    Returns
    -------
    None

    Examples
    --------
    >>> wrapper.record_receive_processed()  # doctest: +SKIP
    """
    diagnostics = getattr(self, '_diagnostics', None)
    if diagnostics is not None:
      diagnostics.processed()

  def get_receive_diagnostics(self):
    """Return bounded, safe MQTT channel diagnostics.

    Parameters
    ----------
    None

    Returns
    -------
    dict
      State, UTC Unix delivery timestamps, monotonic delivery age, delivery,
      processing and reconnect counts, and the last observed failure code.
      Totals and the last failure persist across reconnects.

    Examples
    --------
    >>> wrapper.get_receive_diagnostics()['subscription_state']  # doctest: +SKIP
    'confirmed'
    """
    diagnostics = getattr(self, '_diagnostics', None)
    return diagnostics.snapshot() if diagnostics is not None else {}

  @property
  def cfg_host(self):
    """Return the endpoint currently used by this communicator.

    Returns
    -------
    str
      Last attempted broker, or the configured primary before connecting.
      The shared session configuration is never changed during failover.
    """
    return self._active_host or super().cfg_host

  @property
  def comm_log_prefix(self):
    return 'MQTWRP'

  @property
  def nr_dropped_messages(self):
    return self.__nr_dropped_messages

  @property
  def nr_stale_messages(self):
    """Return messages ignored from retired MQTT client objects.

    Returns
    -------
    int
      Lifetime count of stale message callbacks.
    """
    return self.__nr_stale_messages

  @property
  def receive_ready(self):
    """Return whether this communicator's receive path is ready.

    Returns
    -------
    bool
      ``True`` for disabled receive paths or after all configured topics have
      been accepted according to the wrapper's SUBACK policy.
    """
    if self.recv_channel_name is None or len(self.get_recv_channel_topics()) == 0:
      return True
    with self._subscription_lock:
      return self._subscription_status['ready']

  def get_delivery_lifecycle_status(self):
    """Return transport lifecycle counters without claiming edge execution.

    Returns
    -------
    dict
      Publish and subscription handoff, completion, abandonment, and
      conservation state for the current wrapper lifetime.
    """
    with self.__lifecycle_lock:
      status = dict(self.__lifecycle)
      publish_in_call = (
        self.__lifecycle['publish_attempts']
        - self.__lifecycle['publish_handoff_accepted']
        - self.__lifecycle['publish_handoff_rejected']
      )
      subscribe_in_call = (
        self.__lifecycle['subscribe_attempts']
        - self.__lifecycle['subscribe_handoff_accepted']
        - self.__lifecycle['subscribe_handoff_rejected']
      )
      status.update({
        'publish_pending': len(self.__pending_publishes),
        'publish_in_call': publish_in_call,
        'subscribe_pending': len(self.__pending_subscriptions),
        'subscribe_in_call': subscribe_in_call,
        'active_subscriptions': len(self.__active_subscriptions),
        'publish_conserved': publish_in_call == 0 and self.__lifecycle['publish_attempts'] == (
          self.__lifecycle['publish_handoff_rejected']
          + self.__lifecycle['publish_handoff_accepted']
        ) and self.__lifecycle['publish_handoff_accepted'] == (
          self.__lifecycle['publish_completed']
          + self.__lifecycle['publish_abandoned']
          + len(self.__pending_publishes)
        ),
        'subscribe_conserved': subscribe_in_call == 0 and self.__lifecycle['subscribe_attempts'] == (
          self.__lifecycle['subscribe_handoff_rejected']
          + self.__lifecycle['subscribe_handoff_accepted']
        ) and self.__lifecycle['subscribe_handoff_accepted'] == (
          self.__lifecycle['subscribe_confirmed']
          + self.__lifecycle['subscribe_rejected']
          + self.__lifecycle['subscribe_abandoned']
          + len(self.__pending_subscriptions)
        ),
        'application_execution_known': False,
      })
      return status

  @staticmethod
  def __client_mid_key(client, mid):
    return id(client), mid

  def __complete_publish_locked(self, qos):
    self.__lifecycle['publish_completed'] += 1
    if qos > 0:
      self.__lifecycle['broker_acknowledged'] += 1

  @staticmethod
  def __normalize_granted_qos(granted_qos):
    if not isinstance(granted_qos, (list, tuple)):
      granted_qos = [granted_qos]
    result = []
    for value in granted_qos:
      normalized = getattr(value, 'value', value)
      try:
        normalized = int(normalized)
      except Exception:
        normalized = 128 if getattr(value, 'is_failure', True) else 0
      result.append(normalized)
    return result

  def __complete_subscription_locked(self, request, granted_qos):
    granted_qos = self.__normalize_granted_qos(granted_qos)
    if not granted_qos or any(value >= 128 for value in granted_qos):
      self.__lifecycle['subscribe_rejected'] += 1
      return
    granted = min(granted_qos)
    self.__lifecycle['subscribe_confirmed'] += 1
    if granted < request['qos']:
      self.__lifecycle['subscribe_downgraded'] += 1
    self.__active_subscriptions[request['topic']] = granted

  def __register_publish_handoff(self, client, mid, qos):
    """Account for an accepted handoff even if its client retired in the call."""
    key = self.__client_mid_key(client, mid)
    with self._client_lock, self.__lifecycle_lock:
      self.__lifecycle['publish_handoff_accepted'] += 1
      if client is not self._mqttc:
        self.__lifecycle['publish_abandoned'] += 1
      elif key in self.__early_publish_callbacks:
        self.__early_publish_callbacks.discard(key)
        self.__complete_publish_locked(qos)
      else:
        self.__pending_publishes[key] = qos

  def __register_subscription_request(self, client, mid, topic, qos, requested_at):
    """Account for a subscription handoff without reviving retired state.

    Parameters
    ----------
    client : paho.mqtt.client.Client
      Client that accepted the request.
    mid : int
      Packet ID assigned by Paho.
    topic : str
      Configured topic filter.
    qos : int
      Requested QoS.
    requested_at : float
      Monotonic time before Paho handoff.

    Returns
    -------
    None

    Examples
    --------
    >>> wrapper._MQTTWrapper__register_subscription_request(client, 1, 'heartbeats', 1, 0)  # doctest: +SKIP
    """
    key = self.__client_mid_key(client, mid)
    request = {'topic': topic, 'qos': qos, 'requested_at': requested_at}
    with self._client_lock, self.__lifecycle_lock:
      self.__lifecycle['subscribe_handoff_accepted'] += 1
      self.__lifecycle['subscribe_requested'] += 1
      if client is not self._mqttc:
        self.__lifecycle['subscribe_abandoned'] += 1
        return
      early_ack = self.__early_subscribe_callbacks.pop(key, None)
      if early_ack is not None and early_ack[1] < requested_at:
        early_ack = None  # Discard an unmatched callback left over from earlier MID use.
      self._diagnostics.subscription_requested(topic, mid, qos, requested_at, early=early_ack is not None)
      if early_ack is None:
        self.__pending_subscriptions[key] = request
      else:
        grants, acknowledged_at = early_ack
        self.__complete_subscription_locked(request, grants)
        self._diagnostics.subscription_acknowledged(topic, mid, grants, requested_at, acknowledged_at)

  def __abandon_client_lifecycle(self, client):
    if client is None:
      return
    client_id = id(client)
    with self.__lifecycle_lock:
      publish_keys = [
        key for key in self.__pending_publishes if key[0] == client_id
      ]
      for key in publish_keys:
        self.__pending_publishes.pop(key, None)
      self.__lifecycle['publish_abandoned'] += len(publish_keys)

      subscribe_keys = [
        key for key in self.__pending_subscriptions if key[0] == client_id
      ]
      for key in subscribe_keys:
        self.__pending_subscriptions.pop(key, None)
      self.__lifecycle['subscribe_abandoned'] += len(subscribe_keys)
      self.__active_subscriptions.clear()

      self.__early_publish_callbacks = {
        key for key in self.__early_publish_callbacks if key[0] != client_id
      }
      self.__early_subscribe_callbacks = {
        key: value
        for key, value in self.__early_subscribe_callbacks.items()
        if key[0] != client_id
      }


  @property
  def cfg_qos(self):
    return self._config[COMMS.QOS]

  @property
  def cfg_cert_path(self):
    return self._config.get(COMMS.CERT_PATH)

  def get_recv_channel_def(self):
    """
    Return the MQTT receive channel definition with all subscribed topics.

    Returns
    -------
    dict or None
      Receive channel configuration containing the concrete list of MQTT topics,
      or `None` when no receive channel is configured.
    """
    if self.recv_channel_name is None:
      return

    cfg = self._config[self.recv_channel_name].copy()
    lst_topics = self.get_recv_channel_topics()

    if len(lst_topics) == 0:
      return None

    cfg[COMMS.TOPIC] = lst_topics
    return cfg

  @property
  def connection(self):
    with self._client_lock:
      return self._mqttc

  def __maybe_set_mqtt_tls(self, mqttc: mqtt.Client):
    """Configure MQTT TLS using the existing broker trust selection.

    Parameters
    ----------
    mqttc : paho.mqtt.client.Client
      Client before its first connection attempt.

    Returns
    -------
    None

    Examples
    --------
    >>> wrapper._MQTTWrapper__maybe_set_mqtt_tls(client)  # doctest: +SKIP
    """
    if self.is_secured:
      cert_path = str(self.cfg_cert_path)
      if cert_path.upper() in ["", "NONE", "NULL"]:
        cert_file_name = self.cfg_host + ".crt"
        cert_file = impresources.files(certs).joinpath(cert_file_name)
        if cert_file.exists():
          self._diagnostics.log_status("Using bundled MQTT broker certificate")
          mqttc.tls_set(cert_file)
        else:
          self._diagnostics.log_status("Using default MQTT TLS trust")
          mqttc.tls_set()
      elif os.path.exists(cert_path):
        self._diagnostics.log_status("Using configured MQTT certificate")
        mqttc.tls_set(cert_path)
      else:
        self._diagnostics.log_status("Configured MQTT certificate unavailable. Using default TLS trust", color='r')
        mqttc.tls_set()
    else:
      self._diagnostics.log_status("MQTT security mode is plaintext", color='r')

  def __create_mqttc_object(self, comtype, client_uid):
    """Construct the Paho client for the selected wrapper role.

    Parameters
    ----------
    comtype : str
      Communicator type used in the wire client identifier.
    client_uid : str
      Unique suffix used in the wire client identifier.

    Returns
    -------
    paho.mqtt.client.Client
      Configured client with wrapper callbacks.

    Examples
    --------
    >>> wrapper._MQTTWrapper__create_mqttc_object('DEFAULT', 'id')  # doctest: +SKIP
    """
    client_id = self._connection_name + '_' + comtype + '_' + client_uid
    if mqtt_version.startswith('2'):
      mqttc = mqtt.Client(
        callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
        client_id=client_id,
        clean_session=True,
      )
    else:
      mqttc = mqtt.Client(
        client_id=client_id,
        clean_session=True
      )

    try:
      self.__maybe_set_mqtt_tls(mqttc)
    except Exception as error:
      raise _MQTTTrustSetupError() from error  # Keep local trust failures separate from handshake verification.

    mqttc.username_pw_set(
      username=self.cfg_user,
      password=self._password_for_login()  # Resolve the node token only after local trust setup succeeds.
    )

    mqttc.on_connect = self._callback_on_connect
    mqttc.on_disconnect = self._callback_on_disconnect
    mqttc.on_message = self._callback_on_message
    mqttc.on_publish = self._callback_on_publish
    mqttc.on_subscribe = self._callback_on_subscribe

    return mqttc

  def __sleep_until_connected(self, max_sleep, sleep_time):
    for sleep_iter in range(1, int(max_sleep / sleep_time) + 1):
      sleep(sleep_time)
      if self.connected:
        break
    # endfor
    return sleep_iter

  @staticmethod
  def _safe_reason_code(reason):
    """Unwrap only the numeric protocol code from a Paho callback value.

    Parameters
    ----------
    reason : object
      Paho v1 integer or Paho v2 reason-code object.

    Returns
    -------
    int or None
      Protocol octet or an unknown-code marker.

    Examples
    --------
    >>> MQTTWrapper._safe_reason_code(5)
    5
    """
    try:
      code = getattr(reason, 'value', reason)
    except Exception:
      return None
    if not isinstance(code, int) or isinstance(code, bool):
      return None
    code = int.__int__(code)  # Use the integer value, without numeric coercion from arbitrary objects.
    return code if 0 <= code <= 255 else None

  def _callback_on_connect(self, client, userdata, flags, rc, *args, **kwargs):
    """Record broker CONNACK only for the current transport generation.

    Parameters
    ----------
    client : paho.mqtt.client.Client
      Client that received the CONNACK.
    userdata, flags : object
      Arguments supplied by Paho.
    rc : object
      Paho v1 integer or v2 reason code.
    *args, **kwargs : object
      Extra Paho arguments.

    Returns
    -------
    None

    Examples
    --------
    >>> wrapper._callback_on_connect(client, None, {}, 0)  # doctest: +SKIP
    """
    with self._client_lock:
      if client is not self._mqttc:
        self._record_stale_transport_callback('connect', client)
        return
      self.connected = rc == 0  # Preserve the existing connection policy.
      self._diagnostics.connection_acknowledged(self._safe_reason_code(rc))

  def _callback_on_disconnect(self, client, userdata, rc, *args, **kwargs):
    """Release the current client after a disconnect notification.

    Parameters
    ----------
    client : paho.mqtt.client.Client
      Client that received the disconnect callback.
    userdata : object
      Optional Paho user data.
    rc : object
      Paho v1 reason code or Paho v2 flags, followed by its reason code.
    *args, **kwargs : object
      Extra Paho callback arguments.

    Returns
    -------
    None

    Examples
    --------
    >>> wrapper._callback_on_disconnect(client, None, 0)  # doctest: +SKIP
    """
    if mqtt_version.startswith('2'):
      rc = args[0] if args else rc  # VERSION2 adds disconnect flags before its reason object.
    reason = self._safe_reason_code(rc)
    kind = 'unknown' if reason is None else ('graceful' if reason == 0 else 'unexpected')
    str_error = _disconnect_message(kind, reason)
    with self._client_lock:
      if client is not self._mqttc:
        self._record_stale_transport_callback('disconnect', client)
        return
      self._disconnected_log.append((strftime('%Y-%m-%d %H:%M:%S'), kind, reason))
      self._disconnected_counter += 1
      endpoint = self._client_endpoint if self._disconnected_counter > 1 else None
      credentials = tuple(
        value for value in (self._config.get(COMMS.USER), self._config.get(COMMS.PASS)) if type(value) is str
      ) if endpoint is not None else ()  # Keep credential comparison local to this loss report.
      self.last_disconnect_log = '\n'.join([
        f"* Comm error '{_disconnect_message(status, code)}' occurred at {timestamp}"
        for timestamp, status, code in self._disconnected_log
      ])
      self._diagnostics.disconnected(final=False, reason=reason)
    color = 'm' if kind == 'graceful' else 'r'
    if endpoint is None:
      self._diagnostics.log_status(str_error, color=color, verbosity=1)
    else:
      self._diagnostics.log_repeated_disconnect(str_error, endpoint, color, credentials=credentials)
    self.release(expected_client=client)  # Keep Paho disconnect and loop_stop outside state locks.

  def _callback_on_publish(self, client, userdata, mid, *args, **kwargs):
    """Complete one publish only for the active MQTT client generation."""
    with self._client_lock:
      if client is not self._mqttc:
        self._record_stale_transport_callback('publish', client)
        return

      key = self.__client_mid_key(client, mid)
      with self.__lifecycle_lock:
        qos = self.__pending_publishes.pop(key, None)
        if qos is None:
          if len(self.__early_publish_callbacks) >= 1024:
            self.__early_publish_callbacks.pop()
          self.__early_publish_callbacks.add(key)
        else:
          self.__complete_publish_locked(qos)
    return

  def _record_stale_transport_callback(self, callback_name, client=None):
    """Account for a callback from a non-current MQTT client generation."""
    with self._subscription_lock:
      self._subscription_status['stale_callbacks'] += 1
    lifecycle_key = 'stale_{}_callbacks'.format(callback_name)
    with self.__lifecycle_lock:
      if callback_name == 'disconnect' and id(client) in self.__retired_client_ids:
        self.__retired_client_ids.discard(id(client))
        self.__lifecycle['intentional_disconnect_callbacks'] += 1
      elif lifecycle_key in self.__lifecycle:
        self.__lifecycle[lifecycle_key] += 1
    return

  def _callback_on_subscribe(
      self,
      client,
      userdata,
      mid,
      granted_qos,
      *args,
      **kwargs
    ):
    """Capture one broker SUBACK for the matching active subscribe request.

    Parameters
    ----------
    client : paho.mqtt.client.Client
      Client that emitted the callback.
    userdata : object
      Paho user data, unused.
    mid : int
      MQTT message identifier returned by ``subscribe``.
    granted_qos : sequence
      Granted QoS values or reason codes.
    *args : tuple
      Paho-version-specific trailing callback values.
    **kwargs : dict
      Paho-version-specific named callback values.

    Returns
    -------
    None
    """
    acknowledged_at = monotonic()  # Capture callback time before competing for the client lock.
    grants = list(granted_qos or [])
    key = self.__client_mid_key(client, mid)
    normalized_grants = self.__normalize_granted_qos(grants)
    with self._client_lock:
      if client is not self._mqttc:
        self._record_stale_transport_callback('subscribe', client)
        return
      with self._subscription_lock:
        pending = self._pending_subacks.get(key)
        if pending is None:
          # A SUBACK may precede waiter registration; keep its client identity.
          if len(self._early_subacks) >= 1024:
            self._early_subacks.pop(next(iter(self._early_subacks)))
          self._early_subacks[key] = grants
        else:
          pending['grants'] = grants
          pending['event'].set()
      with self.__lifecycle_lock:
        request = self.__pending_subscriptions.pop(key, None)
        if request is None:
          if len(self.__early_subscribe_callbacks) >= 1024:
            self.__early_subscribe_callbacks.pop(
              next(iter(self.__early_subscribe_callbacks))
            )
          self.__early_subscribe_callbacks[key] = (normalized_grants, acknowledged_at)
        else:
          self.__complete_subscription_locked(request, normalized_grants)
          self._diagnostics.subscription_acknowledged(
            request['topic'], mid, normalized_grants, request['requested_at'], acknowledged_at,
          )
    return

  def _callback_on_message(self, client, userdata, message, *args, **kwargs):
    """Observe active-client delivery before decoding or queue admission.

    Parameters
    ----------
    client : paho.mqtt.client.Client
      Client that received the publication.
    userdata : object
      Optional data passed to custom callbacks.
    message : paho.mqtt.client.MQTTMessage
      Broker delivery.
    *args, **kwargs : object
      Extra Paho callback arguments.

    Returns
    -------
    None

    Examples
    --------
    >>> wrapper._callback_on_message(client, None, message)  # doctest: +SKIP
    """
    diagnostics = getattr(self, '_diagnostics', None)
    with self._client_lock if diagnostics is not None else nullcontext():
      if client is not self._mqttc:
        self.__nr_stale_messages += 1
        return
      if diagnostics is not None:
        try:
          payload = getattr(message, 'payload', None)
        except Exception:
          payload = None  # The application callback still owns payload access and decode errors.
        if isinstance(payload, (bytes, bytearray)):
          try:
            topic = getattr(message, 'topic', None)
          except Exception:
            topic = None  # Paho decodes topic bytes on access. Preserve delivery on malformed metadata.
          diagnostics.delivered(topic, len(payload))
    if self._custom_on_message is not None:
      self._custom_on_message(client, userdata, message)
    else:
      try:
        msg = message.payload.decode('utf-8')
        try_append = getattr(self._recv_buff, 'try_append', None)
        if callable(try_append):
          admitted = try_append(msg)
        else:
          self._recv_buff.append(msg)
          admitted = True
        if not admitted:
          self.__nr_dropped_messages += 1
      except:
        # DEBUG TODO: enable here a debug show of the message.payload if
        # the number of dropped messages rises
        # TODO: add also to ANY OTHER wrapper
        self.__nr_dropped_messages += 1
    # now call the "post-process" callback
    if self._post_default_on_message is not None:
      self._post_default_on_message()
    return

  def get_connection_issues(self):
    """Return recent disconnects keyed by logger timestamps.

    Parameters
    ----------
    None

    Returns
    -------
    dict
      Timestamp and safe status pairs.

    Examples
    --------
    >>> wrapper.get_connection_issues()  # doctest: +SKIP
    {}
    """
    with self._client_lock:
      return {
        timestamp: _disconnect_message(kind, code)
        for timestamp, kind, code in self._disconnected_log
      }

  def get_connection_issue_details(self):
    """Return bounded disconnect metadata for the exact legacy timestamps.

    Parameters
    ----------
    None

    Returns
    -------
    dict
      Each timestamp maps to a kind and a validated Paho code or None.
      The latest event in a given second wins, as in get_connection_issues.

    Examples
    --------
    >>> wrapper.get_connection_issue_details()  # doctest: +SKIP
    {}
    """
    with self._client_lock:
      return {
        timestamp: {'kind': kind, 'code': code}
        for timestamp, kind, code in self._disconnected_log
      }

  def server_connect(self, max_retries=5):
    """Connect in candidate order, retaining a successful broker on reconnect.

    Parameters
    ----------
    max_retries : int, optional
      Attempt budget, expanded to visit every candidate at least once. A
      single-host configuration retains its existing retry budget.

    Returns
    -------
    dict
      Connection status and a message identifying the broker by candidate slot.

    Notes
    -----
    HOSTS accepts a list of hostnames or its JSON encoding from dAuth. The
    configured HOST remains first. All candidates share port, TLS, and auth
    settings and must belong to the same MQTT messaging network. Failed client
    generations are released before advancing, so late callbacks cannot revive
    them. Callers retain their existing backoff after an unsuccessful burst.
    """
    # Sessions finalize their shared config after constructing the wrappers.
    if self._broker_hosts is None:
      hosts = self._config.get(COMMS.HOSTS) or []
      if isinstance(hosts, str):
        hosts = json.loads(hosts)
      if not isinstance(hosts, (list, tuple)) or any(
        not isinstance(host, str) or not host.strip() for host in hosts
      ):
        raise ValueError("MQTT HOSTS must be a list of nonempty hostnames.")
      self._broker_hosts = list(dict.fromkeys(
        [self._config[COMMS.HOST]] + [host.strip() for host in hosts]
      ))

    max_attempts = max(max_retries, len(self._broker_hosts))
    max_sleep = 2
    sleep_time = 0.01
    nr_retry = 1
    has_connection = False
    failure_reason = 'CONNACK not accepted'
    endpoint = None
    attempted_slot = self._broker_index + 1
    comtype = self._comm_type[:7] if self._comm_type is not None else 'CUSTOM'

    while nr_retry <= max_attempts:
      attempted_slot = self._broker_index + 1
      self._active_host = self._broker_hosts[self._broker_index]
      port = endpoint = None
      mqttc = None
      failure_reason = 'CONNACK not accepted'
      code_failure = None
      stage = 'client_setup'
      try:
        port = self.cfg_port
        endpoint = format_mqtt_endpoint(
          self._active_host, port, user=self._config.get(COMMS.USER), password=self._config.get(COMMS.PASS),
        )
        # 1. create a unique client id
        id_generator = self.log.get_unique_id
        client_uid = id_generator()
        client_suffix = None
        if getattr(id_generator, '__func__', None) is _SDK_LOGGER_ID_GENERATOR:
          # Only the SDK logger's own random suffix is safe to relate to the broker's client ID.
          if isinstance(client_uid, str) and len(client_uid) == 8 and client_uid.isascii() and client_uid.isalnum():
            client_suffix = client_uid

        # 2. create the mqtt client object (with callbacks set)
        mqttc = self.__create_mqttc_object(comtype, client_uid)
        with self._client_lock:
          self._mqttc = mqttc
          self._client_endpoint = endpoint
          self.connected = False
          self._reset_subscription_attempt()
          self._diagnostics.connection_requested(self._broker_index, port, client_suffix)

        # 3. connect to the server
        stage = 'connect'
        connect_code = self._safe_reason_code(mqttc.connect(host=self.cfg_host, port=port))
        if connect_code not in (0, None):
          failure_reason = f'MQTT connect handoff failed (code={connect_code})'
          code_failure = f'mqtt_connect_handoff_code_{connect_code}'

        # 4. start the loop in another thread
        if self.connection is mqttc:
          stage = 'loop_start'
          loop_code = self._safe_reason_code(mqttc.loop_start())
          if loop_code not in (0, None) and connect_code in (0, None):
            failure_reason = f'MQTT loop start failed (code={loop_code})'
            code_failure = f'mqtt_loop_start_code_{loop_code}'

        # 5. wait until connected
        self.__sleep_until_connected(max_sleep=max_sleep, sleep_time=sleep_time)

        has_connection = self.connection is mqttc and self.connected
        if not has_connection and code_failure is not None:
          with self._client_lock:
            if self._mqttc is mqttc:
              self._diagnostics.local_failure('connect', reason=code_failure)
      except Exception as error:
        failure_reason = _connection_failure_reason(error, stage)
        with self._client_lock:
          if self._mqttc is mqttc:
            self._diagnostics.local_failure(
              'connect', reason=failure_reason, broker_index=attempted_slot - 1 if mqttc is None else None, port=port,
            )
        if self.debug_errors:
          self._diagnostics.log_status(f'MQTT local connection attempt failed: {failure_reason}', color='r', verbosity=1)

      # end try-except

      if has_connection:
        break

      # Stop even a client that timed out waiting for CONNACK before replacing
      # it. Its Paho loop must not keep reconnecting to the failed broker.
      if mqttc is not None and self.connection is mqttc:
        self.release(expected_client=mqttc)
      self._broker_index = (self._broker_index + 1) % len(self._broker_hosts)
      nr_retry += 1
    # endwhile

    # set thread name ; useful for debugging
    mqttc = self._mqttc
    if mqttc is not None and hasattr(mqttc, '_thread') and mqttc._thread is not None:
      mqttc._thread.name = self._connection_name + '_' + comtype + '_' + client_uid
      self._thread_name = mqttc._thread.name

    endpoint_detail = f' ({endpoint})' if endpoint is not None else ''
    if has_connection:
      msg = f'MQTT connection established to broker candidate {attempted_slot}'
      msg_type = PAYLOAD_CT.STATUS_TYPE.STATUS_NORMAL
      self._nr_full_retries = 0
      self._diagnostics.log_status(msg + endpoint_detail)
    else:
      self._nr_full_retries += 1
      broker = f'MQTT connection to broker candidate {attempted_slot}'
      outcome = f' failed after {nr_retry - 1} retries ({self._nr_full_retries} trials). Last result: {failure_reason}'
      msg = broker + outcome  # Core can forward the existing result beyond the local log.
      msg_type = PAYLOAD_CT.STATUS_TYPE.STATUS_EXCEPTION
      self._diagnostics.log_status(broker + endpoint_detail + outcome, color='r', verbosity=1)

    # endif

    dct_ret = {
      'has_connection': has_connection,
      'msg': msg,
      'msg_type': msg_type
    }

    return dct_ret

  def get_thread_name(self):
    return self._thread_name

  def _reset_subscription_attempt(self):
    """Clear per-attempt topic outcomes while retaining stale-callback history."""
    with self._subscription_lock:
      stale_callbacks = self._subscription_status['stale_callbacks']
      for pending in self._pending_subacks.values():
        pending['grants'] = [128]
        pending['event'].set()
      self._pending_subacks.clear()
      self._early_subacks.clear()
      self._subscription_status = {
        'ready': False,
        'acknowledged_topics': [],
        'rejected_topics': [],
        'timed_out_topics': [],
        'stale_callbacks': stale_callbacks,
      }
    return

  def _record_topic_status(self, key, topic, client):
    """Append a topic outcome only while its MQTT client is still active."""
    with self._client_lock, self._subscription_lock:
      if client is not self._mqttc:
        return
      if topic not in self._subscription_status[key]:
        self._subscription_status[key].append(topic)
    return

  def _wait_for_suback(self, mid, topic, ack_timeout, client):
    """Wait, without state locks held, for this client's topic acknowledgment."""
    pending = {
      'event': Event(),
      'topic': topic,
      'grants': None,
    }
    key = self.__client_mid_key(client, mid)
    with self._client_lock, self._subscription_lock:
      if client is not self._mqttc:
        return False, 'disconnected'
      self._pending_subacks[key] = pending
      early_grants = self._early_subacks.pop(key, None)
      if early_grants is not None:
        pending['grants'] = early_grants
        pending['event'].set()
    acknowledged = pending['event'].wait(timeout=ack_timeout)
    with self._subscription_lock:
      self._pending_subacks.pop(key, None)
      grants = pending['grants']
    if not acknowledged:
      return False, 'timeout'
    if not grants or any(self._suback_is_failure(grant) for grant in grants):
      return False, 'rejected'
    return True, None

  @staticmethod
  def _suback_is_failure(grant):
    """Return whether one Paho v1/v2 SUBACK value denotes rejection."""
    if getattr(grant, 'is_failure', False):
      return True
    value = getattr(grant, 'value', grant)
    try:
      return int(value) >= 128
    except (TypeError, ValueError):
      return True

  def get_subscription_status(self):
    """Return a copy of current receive-subscription outcomes.

    Returns
    -------
    dict
      Readiness, acknowledged, rejected, timed-out, and stale-callback state.
    """
    with self._subscription_lock:
      return {
        key: list(value) if isinstance(value, list) else value
        for key, value in self._subscription_status.items()
      }

  def subscribe(self, max_retries=5, ack_timeout=2.0, should_continue=None):
    """Subscribe to each configured topic and optionally require its SUBACK.

    Parameters
    ----------
    max_retries : int, optional
      Maximum local subscribe attempts per exact topic.
    ack_timeout : float, optional
      Maximum seconds to wait for each required broker SUBACK.
    should_continue : callable, optional
      Session-liveness predicate checked before each broker handoff retry.

    Returns
    -------
    dict
      Existing communicator result shape with ``has_connection`` readiness.
    """

    with self._client_lock:
      subscribe_client = self._mqttc
      self._reset_subscription_attempt()

    channel_def = self.get_recv_channel_def()
    if channel_def is None:
      with self._client_lock:
        if subscribe_client is self._mqttc:
          self._diagnostics.subscription_started([])
      with self._subscription_lock:
        self._subscription_status['ready'] = True
      return {
        'has_connection': True,
        'msg': 'MQTT receive disabled for this communicator.',
        'msg_type': PAYLOAD_CT.STATUS_TYPE.STATUS_NORMAL,
      }

    has_connection = True
    failure_msg = None
    lst_topics = channel_def[COMMS.TOPIC]
    with self._client_lock:
      if subscribe_client is self._mqttc:
        self._diagnostics.subscription_started(lst_topics)
    qos = self.get_channel_qos(channel_def=channel_def)
    for route_index, topic in enumerate(lst_topics, 1):
      nr_retry = 1
      current_topic_connection = False
      exception = None
      while nr_retry <= max_retries:
        if self.connection is not subscribe_client:
          exception = 'MQTT client changed during subscription'
          break
        if should_continue is not None and not should_continue():
          exception = 'MQTT subscription cancelled by session shutdown'
          break
        with self.__lifecycle_lock:
          self.__lifecycle['subscribe_attempts'] += 1
        handoff_recorded = False
        invoking_subscribe = False
        local_reason = 'subscribe_failed'
        try:
          if subscribe_client is not None:
            requested_at = monotonic()
            invoking_subscribe = True
            subscribe_result = subscribe_client.subscribe(
              topic=topic,
              qos=qos
            )
            invoking_subscribe = False
            result_code = subscribe_result[0] if isinstance(subscribe_result, tuple) else None
            if result_code in (None, mqtt.MQTT_ERR_SUCCESS):
              mid = (
                subscribe_result[1]
                if isinstance(subscribe_result, tuple) and len(subscribe_result) > 1
                else None
              )
              if mid is None:
                with self.__lifecycle_lock:
                  self.__lifecycle['subscribe_handoff_rejected'] += 1
                exception = 'MQTT subscribe did not return a message id'
                local_reason = 'subscribe_no_message_id'
              else:
                self.__register_subscription_request(
                  client=subscribe_client,
                  mid=mid,
                  topic=topic,
                  qos=qos,
                  requested_at=requested_at,
                )
                handoff_recorded = True
                if self.require_suback:
                  current_topic_connection, suback_error = self._wait_for_suback(
                    mid=mid,
                    topic=topic,
                    ack_timeout=ack_timeout,
                    client=subscribe_client,
                  )
                  if suback_error == 'timeout':
                    self._record_topic_status('timed_out_topics', topic, subscribe_client)
                    exception = 'MQTT SUBACK timed out'
                  elif suback_error == 'rejected':
                    self._record_topic_status('rejected_topics', topic, subscribe_client)
                    exception = 'MQTT SUBACK rejected the topic'
                else:
                  current_topic_connection = True
            else:
              with self.__lifecycle_lock:
                self.__lifecycle['subscribe_handoff_rejected'] += 1
              code = self._safe_reason_code(result_code)
              exception = f'MQTT client declined subscribe (code={code})'
              local_reason = 'subscribe_paho_rejected' if code is None else f'subscribe_paho_rejected_code_{code}'
          else:
            with self.__lifecycle_lock:
              self.__lifecycle['subscribe_handoff_rejected'] += 1
            exception = "MQTT client is not initialized"
        except Exception as error:
          if not handoff_recorded:
            with self.__lifecycle_lock:
              self.__lifecycle['subscribe_handoff_rejected'] += 1
          if invoking_subscribe and isinstance(error, (TypeError, ValueError)):
            exception = 'MQTT subscribe input is invalid'
            local_reason = 'subscribe_invalid_input'
          else:
            exception = 'MQTT subscribe call failed'

        with self._client_lock:
          if not handoff_recorded and subscribe_client is not None and subscribe_client is self._mqttc:
            self._diagnostics.local_failure('subscribe', topic, reason=local_reason)
        if self.connection is not subscribe_client:
          current_topic_connection = False
          exception = 'MQTT client changed during subscription'
          break
        if current_topic_connection:
          break

        if nr_retry < max_retries:
          sleep(1)
        nr_retry += 1
      # endwhile

      if current_topic_connection:
        self._record_topic_status('acknowledged_topics', topic, subscribe_client)
        if self.require_suback:
          msg = f'MQTT (Paho) confirmed subscription to route-{route_index} (requested QoS={qos})'
        else:
          msg = f'MQTT (Paho) subscription request accepted for route-{route_index} (QoS={qos})'
        msg_type = PAYLOAD_CT.STATUS_TYPE.STATUS_NORMAL
      else:
        msg = f'MQTT (Paho) subscribe to route-{route_index} failed after {max_retries} retries ({exception})'
        msg_type = PAYLOAD_CT.STATUS_TYPE.STATUS_EXCEPTION
        has_connection = False
        failure_msg = msg
        break
      # endif

    if not has_connection:
      msg = failure_msg
      msg_type = PAYLOAD_CT.STATUS_TYPE.STATUS_EXCEPTION

    with self._client_lock:
      if subscribe_client is None or subscribe_client is not self._mqttc:
        has_connection = False
        msg = 'MQTT client changed during subscription'
        msg_type = PAYLOAD_CT.STATUS_TYPE.STATUS_EXCEPTION
      else:
        with self._subscription_lock:
          self._subscription_status['ready'] = has_connection

    dct_ret = {
      'has_connection': has_connection,
      'msg': msg,
      'msg_type': msg_type
    }

    return dct_ret

  def receive(self):
    return

  def send(self, message, send_to=None):
    """Hand one message to Paho or raise before claiming transport admission.

    Parameters
    ----------
    message : str or bytes
      Serialized MQTT payload.
    send_to : str, optional
      Address used to resolve an addressed channel topic.

    Returns
    -------
    dict
      Paho handoff metadata. This does not claim application execution.

    Raises
    ------
    RuntimeError
      If no client exists or Paho rejects the publish before handoff.
    """
    mqttc = self._mqttc
    if mqttc is None:
      with self.__lifecycle_lock:
        self.__lifecycle['publish_attempts'] += 1
        self.__lifecycle['publish_handoff_rejected'] += 1
      raise RuntimeError('MQTT client is not initialized')

    channel_def = self.get_send_channel_def(send_to=send_to)
    qos = self.get_channel_qos(channel_def=channel_def)
    topic = channel_def[self.channel_key]
    with self.__lifecycle_lock:
      self.__lifecycle['publish_attempts'] += 1

    try:
      result = mqttc.publish(
        topic=topic,
        payload=message,
        qos=qos
      )
    except Exception:
      with self.__lifecycle_lock:
        self.__lifecycle['publish_handoff_rejected'] += 1
      raise RuntimeError('MQTT publish raised before handoff') from None

    if result.rc != mqtt.MQTT_ERR_SUCCESS:
      with self.__lifecycle_lock:
        self.__lifecycle['publish_handoff_rejected'] += 1
      raise RuntimeError(
        f'MQTT publish was rejected before handoff (code={self._safe_reason_code(result.rc)})'
      )

    mid = getattr(result, 'mid', None)
    if mid is None:
      with self.__lifecycle_lock:
        self.__lifecycle['publish_handoff_rejected'] += 1
      raise RuntimeError('MQTT publish returned success without a message id')

    self.__register_publish_handoff(mqttc, mid, qos)
    return {
      'paho_accepted': True,
      'mid': mid,
      'qos': qos,
      'topic': topic,
    }

  def release(self, expected_client=None):
    """Release a wrapper or retire one specific retry client.

    Parameters
    ----------
    expected_client : paho.mqtt.client.Client or None, optional
      Client to retire. Omit for an explicit wrapper shutdown.

    Returns
    -------
    dict
      Safe status messages describing cleanup.

    Examples
    --------
    >>> wrapper.release()  # doctest: +SKIP
    """
    release_errors = []

    with self._client_lock:
      mqttc = self._mqttc
      if expected_client is not None and mqttc is not expected_client:
        mqttc = None
      else:
        self._mqttc = None
        self._client_endpoint = None
        self.connected = False
        self._diagnostics.disconnected(final=expected_client is None)
        if expected_client is not None:
          self.disconnected = True
        try:
          with self._subscription_lock:
            self._subscription_status['ready'] = False
            for pending in self._pending_subacks.values():
              pending['grants'] = [128]
              pending['event'].set()
            self._early_subacks.clear()
        except Exception:
          release_errors.append('subscription cleanup failed')

        if mqttc is not None:
          # Clear this generation's lifecycle before a replacement can appear.
          # Paho disconnect/loop_stop remain outside every state lock.
          try:
            with self.__lifecycle_lock:
              if len(self.__retired_client_ids) >= 1024:
                self.__retired_client_ids.pop()
              self.__retired_client_ids.add(id(mqttc))
            self.__abandon_client_lifecycle(mqttc)
          except Exception:
            release_errors.append('lifecycle cleanup failed')

    if expected_client is not None and mqttc is None:
      self._record_stale_transport_callback('disconnect', expected_client)
      return {'msgs': ['MQTT client generation was already replaced.']}

    if mqttc is not None:
      try:
        mqttc.disconnect()
      except Exception:
        release_errors.append('disconnect failed')
      try:
        mqttc.loop_stop()  # stop the loop thread
      except Exception:
        release_errors.append('loop stop failed')

    if release_errors:
      msg = 'MQTT (Paho) exception while releasing connection: ' + ', '.join(release_errors)
    else:
      msg = 'MQTT (Paho) connection released.'

    self._diagnostics.log_status(msg)

    # TODO: method should return None; update code in core to reflect this
    dct_ret = {'msgs': [msg]}

    return dct_ret
