"""Bounded observations for one MQTT wrapper."""

from itertools import count
from threading import Lock, Timer
from time import monotonic, time

from paho.mqtt.matcher import MQTTMatcher


ACK_TIMEOUT_SECONDS = 10
RECEIVE_TIMEOUT_SECONDS = 60
_WRAPPER_IDS = count(1)


class MQTTReceiveDiagnostics:
  """Observe broker and consumer progress for one MQTT wrapper.

  A single deadline timer covers pending acknowledgements and receive silence.
  The wrapper serializes transport updates against replacement of its client.

  Parameters
  ----------
  log : callable
    Logger accepting a message and a color.
  channel : str
    Allowlisted channel alias supplied by the wrapper.

  Returns
  -------
  MQTTReceiveDiagnostics
    Observer with empty transport and processing history.

  Examples
  --------
  >>> diag = MQTTReceiveDiagnostics(lambda *args, **kwargs: None, 'CTRL_CHANNEL')
  >>> diag.snapshot()['connection_state']
  'idle'
  """

  def __init__(self, log, channel, receive_disabled=False):
    """Initialize an observer with a process-local wrapper alias.

    Parameters
    ----------
    log : callable
      Sink for diagnostic events.
    channel : str
      Allowlisted channel alias.
    receive_disabled : bool, optional
      Whether the wrapper has no receive routes.

    Returns
    -------
    None

    Examples
    --------
    >>> MQTTReceiveDiagnostics(print, 'CTRL_CHANNEL').snapshot()['reconnect_count']
    0
    """
    self._lock = Lock()  # Synchronize callbacks, snapshots, and deadline checks.
    self._log = log
    self._channel = channel
    self._wrapper_id = next(_WRAPPER_IDS)  # Keep wrappers distinguishable without MQTT client IDs.
    self._timer = None
    self._timer_deadline = None
    self._generation = 0
    self._broker_slot = None
    self._broker_port = None
    self._client_suffix = None
    self._connection_state = 'idle'
    self._receive_disabled = receive_disabled
    self._subscription_state = 'disabled' if receive_disabled else 'idle'
    self._connack_since = None
    self._connect_requested_at = None
    self._connection_incident = False
    self._subscription_incidents = set()
    self._subscription_timeouts = set()
    self._silence_incident = False
    self._periodic = False
    self._ever_connected = False
    self._reconnect_count = 0
    self._received_total = 0
    self._processed_count = 0
    self._last_failure = None
    self._topics = {}  # One record per configured topic; incoming topics never add records.
    self._clear_observations()

  def _emit(self, event, details='', color=None):
    """Emit a diagnostic using only aliases, constants and measurements.

    Parameters
    ----------
    event : str
      Fixed diagnostic event name.
    details : str, optional
      Safe fields assembled by the observer.
    color : str or None, optional
      Logger severity color.

    Returns
    -------
    None

    Examples
    --------
    >>> MQTTReceiveDiagnostics(print, 'CTRL_CHANNEL')._emit('connected')  # doctest: +SKIP
    """
    wire_suffix = '' if self._client_suffix is None else f' client_id_suffix={self._client_suffix}'
    message = (  # Identify the wrapper and replaceable client without exposing their configured names.
      f'MQTT {event} channel={self._channel} wrapper={self._wrapper_id} '
      f'generation={self._generation} broker_candidate={self._broker_slot}{wire_suffix}{details}'
    )
    try:
      self._log(message, color=color)  # A logger failure cannot interrupt transport callbacks.
    except Exception:
      pass

  def _clear_observations(self):
    """Reset evidence scoped to the current MQTT client.

    Parameters
    ----------
    None

    Returns
    -------
    None

    Examples
    --------
    >>> MQTTReceiveDiagnostics(print, 'CTRL_CHANNEL')._clear_observations()
    """
    self._topics.clear()  # A replacement client needs fresh SUBACK evidence.
    self._unseen_topics = {}
    self._unseen_wildcards = MQTTMatcher()
    self._unseen_wildcard_count = 0
    self._confirmed_at = None
    self._confirmed_monotonic = None
    self._first_received_at = None
    self._last_received_at = None
    self._last_received_monotonic = None
    self._received_count = 0

  def _next_deadline(self, now):
    """Emit elapsed deadlines once and return the next unreported deadline.

    Parameters
    ----------
    now : float
      Current monotonic time.

    Returns
    -------
    float or None
      Monotonic time of the next deadline, if any.

    Examples
    --------
    >>> MQTTReceiveDiagnostics(print, 'CTRL_CHANNEL')._next_deadline(0) is None
    True
    """
    deadlines = []  # At most one timer serves all three stages.
    if self._connack_since is not None and self._connection_state != 'timed_out':
      deadline = self._connack_since + ACK_TIMEOUT_SECONDS
      if now >= deadline:
        self._connection_incident = True
        self._connection_state = 'timed_out'
        self._last_failure = 'connack_timeout'
        self._emit('CONNACK timeout', ' wait_seconds=10', color='r')
      else:
        deadlines.append(deadline)

    for topic, record in self._topics.items():
      if not record['pending']:
        continue
      deadline = min(record['pending'].values()) + ACK_TIMEOUT_SECONDS
      if now >= deadline:
        if record['confirmed_at'] is None:
          record['state'] = 'timed_out'
        self._subscription_incidents.add(topic)
        if topic not in self._subscription_timeouts:
          self._subscription_timeouts.add(topic)
          self._last_failure = 'suback_timeout'
          self._emit('SUBACK timeout', f" topic=route-{record['index']} wait_seconds=10", color='r')
      else:
        if record['confirmed_at'] is None:
          record['state'] = 'pending'
        deadlines.append(deadline)
    if self._topics:
      # An unconfirmed route's failure takes priority over partial confirmation.
      states = {record['state'] for record in self._topics.values()}
      if states == {'confirmed'}:
        self._subscription_state = 'confirmed'
      else:
        for state in ('timed_out', 'rejected', 'failed', 'pending', 'confirmed', 'idle'):
          if state in states:
            self._subscription_state = 'pending' if state == 'confirmed' else state
            break

    if self._periodic and self._confirmed_monotonic is not None and not self._silence_incident:
      anchor = self._confirmed_monotonic  # Pre-SUBACK deliveries cannot shorten the silence deadline.
      if self._last_received_monotonic is not None:
        anchor = max(anchor, self._last_received_monotonic)
      deadline = anchor + RECEIVE_TIMEOUT_SECONDS
      if now >= deadline:
        self._silence_incident = True
        self._last_failure = 'receive_silence'
        self._emit('receive silence', ' wait_seconds=60', color='y')
      else:
        deadlines.append(deadline)
    return min(deadlines) if deadlines else None

  def _schedule(self, now):
    """Schedule the earliest deadline or cancel an idle watchdog.

    Parameters
    ----------
    now : float
      Current monotonic time.

    Returns
    -------
    None

    Examples
    --------
    >>> MQTTReceiveDiagnostics(print, 'CTRL_CHANNEL').check()
    """
    deadline = self._next_deadline(now)
    if self._timer is not None:
      if deadline is not None and self._timer_deadline <= deadline:
        return  # Recompute at the earlier wakeup instead of churning timers on traffic.
      self._timer.cancel()
      self._timer = None
      self._timer_deadline = None
    if deadline is None:
      return
    token = object()  # An already-running cancelled timer must not take over a new schedule.
    self._timer_token = token
    self._timer_deadline = deadline
    self._timer = Timer(max(0, deadline - monotonic()), self._expire, args=(token,))
    self._timer.daemon = True
    try:
      self._timer.start()
    except RuntimeError:
      self._timer = None  # Snapshots and callbacks can still check deadlines if a thread cannot start.
      self._timer_deadline = None

  def _expire(self, token):
    """Re-evaluate deadlines when the current timer fires.

    Parameters
    ----------
    token : object
      Identity assigned to the timer at scheduling time.

    Returns
    -------
    None

    Examples
    --------
    >>> MQTTReceiveDiagnostics(print, 'CTRL_CHANNEL')._expire(object())
    """
    with self._lock:
      if self._timer is None or token is not self._timer_token:
        return
      self._timer = None
      self._timer_deadline = None
      self._schedule(monotonic())

  def check(self):
    """Synchronously check deadlines as an optional caller tick.

    Parameters
    ----------
    None

    Returns
    -------
    None

    Examples
    --------
    >>> MQTTReceiveDiagnostics(print, 'CTRL_CHANNEL').check()
    """
    with self._lock:
      self._schedule(monotonic())

  def set_periodic(self, enabled):
    """Enable the silence timer for a receiver with periodic traffic.

    Parameters
    ----------
    enabled : bool
      Whether this receiver expects regular broker deliveries.

    Returns
    -------
    None

    Examples
    --------
    >>> MQTTReceiveDiagnostics(print, 'CTRL_CHANNEL').set_periodic(True)
    """
    with self._lock:
      self._periodic = bool(enabled)
      if not enabled:
        self._silence_incident = False  # Disabling the watch clears the outstanding silence incident.
      self._schedule(monotonic())

  def connection_requested(self, broker_index, port=None, client_suffix=None):
    """Start a new client generation and retain any pending CONNACK episode.

    Parameters
    ----------
    broker_index : int
      Zero-based alias of the candidate in the wrapper's broker pool.
    port : int or None, optional
      Configured TCP port when it is a valid integer.
    client_suffix : str or None, optional
      Random wire client ID suffix from the standard SDK logger.

    Returns
    -------
    None

    Examples
    --------
    >>> MQTTReceiveDiagnostics(print, 'CTRL_CHANNEL').connection_requested(0)  # doctest: +SKIP
    """
    with self._lock:
      now = monotonic()
      self._next_deadline(now)  # Close any elapsed deadline before clearing older observations.
      self._generation += 1
      self._broker_slot = broker_index + 1
      self._broker_port = port if isinstance(port, int) and 0 < port <= 65535 else None
      self._client_suffix = client_suffix
      self._clear_observations()
      self._subscription_state = 'disabled' if self._receive_disabled else 'idle'
      self._connect_requested_at = now
      if self._connack_since is None:
        self._connack_since = now
      if self._connection_state != 'timed_out':
        self._connection_state = 'connecting'
      self._emit('connection request', f' port={self._broker_port}')
      self._schedule(now)

  def local_failure(self, stage, topic=None):
    """Record that the local transport failed before broker acknowledgement.

    Parameters
    ----------
    stage : str
      Internal connection or subscription operation name.
    topic : str or None, optional
      Configured filter for a local subscription failure.

    Returns
    -------
    None

    Examples
    --------
    >>> MQTTReceiveDiagnostics(print, 'CTRL_CHANNEL').local_failure('connect')
    """
    with self._lock:
      if stage == 'connect':
        if self._connection_state in ('idle', 'connecting', 'failed', 'disconnected'):
          self._last_failure = 'connect_failed'
          if self._connack_since == self._connect_requested_at:
            self._connack_since = None  # This attempt never completed the local handoff.
          if self._connack_since is None:
            self._connection_state = 'failed'
      else:
        record = self._topics.get(topic)
        if record is not None and record['state'] in ('idle', 'failed'):
          record['state'] = 'failed'
          self._last_failure = 'subscribe_failed'
      self._schedule(monotonic())

  def connection_acknowledged(self, reason):
    """Record the active client's actual broker CONNACK.

    Parameters
    ----------
    reason : int or None
      Sanitized broker acknowledgement code.

    Returns
    -------
    None

    Examples
    --------
    >>> MQTTReceiveDiagnostics(print, 'CTRL_CHANNEL').connection_acknowledged(0)  # doctest: +SKIP
    """
    with self._lock:
      now = monotonic()
      self._next_deadline(now)
      start = self._connect_requested_at
      elapsed = '' if start is None else f' elapsed_seconds={now - start:.3f}'
      self._connack_since = None  # A refusal is an acknowledgement, too.
      if reason == 0:
        if self._connection_state != 'connected':
          self._reconnect_count += int(self._ever_connected)
        self._ever_connected = True
        self._connection_state = 'connected'
        self._emit('CONNACK accepted', f' code=0{elapsed}')
        if self._connection_incident:
          self._emit('connection recovered')
          self._connection_incident = False
      else:
        self._connection_state = 'rejected'
        self._connection_incident = True
        self._last_failure = 'connack_rejected'
        self._emit('CONNACK rejected', f' code={reason}{elapsed}', color='r')
      self._schedule(now)

  def disconnected(self, final, reason=None):
    """Retire the current client without ending an in-progress retry episode.

    Parameters
    ----------
    final : bool
      Whether the caller explicitly closed the wrapper.
    reason : int or None, optional
      Sanitized disconnect code, when a broker callback supplied one.

    Returns
    -------
    None

    Examples
    --------
    >>> MQTTReceiveDiagnostics(print, 'CTRL_CHANNEL').disconnected(final=True)
    """
    with self._lock:
      now = monotonic()
      if not final:
        self._next_deadline(now)
      was_connected = self._connection_state == 'connected'
      self._clear_observations()
      self._subscription_state = 'disabled' if self._receive_disabled else 'idle'
      if final:
        self._connack_since = None  # No pending work survives explicit close.
        self._connection_incident = False
        self._subscription_incidents.clear()
        self._subscription_timeouts.clear()
        self._silence_incident = False
      if final or was_connected:
        self._connection_state = 'disconnected'
      if was_connected and reason not in (0, None):
        self._last_failure = 'connection_lost'
        self._emit('connection lost', f' code={reason}', color='r')
      self._schedule(now)

  def subscription_started(self, topics):
    """Track the configured receive routes for this subscription set.

    Parameters
    ----------
    topics : sequence of str
      Exact filters passed to this client's subscribe calls.

    Returns
    -------
    None

    Examples
    --------
    >>> MQTTReceiveDiagnostics(print, 'CTRL_CHANNEL').subscription_started(['heartbeat'])
    """
    with self._lock:
      self._receive_disabled = not topics
      self._subscription_incidents.intersection_update(topics)
      self._subscription_timeouts.intersection_update(topics)
      if tuple(self._topics) != tuple(topics):
        self._topics = {  # Retain no more than one observation per configured filter.
          topic: {'index': index, 'pending': {}, 'confirmed_at': None, 'state': 'idle'}
          for index, topic in enumerate(topics, 1)
        }
        matching_filters = {}
        for topic, record in self._topics.items():
          # MQTT shared subscriptions deliver the underlying topic without the share group.
          if not isinstance(topic, str):
            continue  # Let Paho reject invalid filters through the existing subscribe path.
          parts = topic.split('/', 2) if topic.startswith('$share/') else [topic]
          match_filter = parts[-1] if len(parts) == 3 else topic
          matching_filters.setdefault(match_filter, []).append(record)
        self._unseen_topics = {}
        self._unseen_wildcards = MQTTMatcher()
        self._unseen_wildcard_count = 0
        for topic_filter, records in matching_filters.items():
          if '+' in topic_filter or '#' in topic_filter:
            self._unseen_wildcards[topic_filter] = (topic_filter, records)
            self._unseen_wildcard_count += 1
          else:
            self._unseen_topics[topic_filter] = records
        self._confirmed_at = None
        self._confirmed_monotonic = None
        self._subscription_state = 'idle' if topics else 'disabled'
      elif not topics:
        self._subscription_state = 'disabled'
      self._schedule(monotonic())

  def subscription_requested(self, topic, mid, qos, requested_at, early=False):
    """Record a Paho subscribe handoff while awaiting broker confirmation.

    Parameters
    ----------
    topic : str
      Configured topic filter, used only for indexing state.
    mid : int
      Packet ID of the accepted request.
    qos : int
      Requested protocol QoS.
    requested_at : float
      Monotonic timestamp immediately before calling Paho.
    early : bool, optional
      Whether the matching acknowledgement has already arrived.

    Returns
    -------
    None

    Examples
    --------
    >>> MQTTReceiveDiagnostics(print, 'CTRL_CHANNEL').subscription_requested('heartbeat', 1, 1, 0)
    """
    with self._lock:
      record = self._topics.get(topic)
      if record is None:
        return
      record['pending'][mid] = requested_at  # Track refreshes independently of an effective grant.
      diagnostic_qos = qos if qos in (0, 1, 2) else None
      self._emit('subscription request', f" topic=route-{record['index']} requested_qos={diagnostic_qos}")
      if not early:
        self._schedule(monotonic())  # Evaluate an early acknowledgement at its callback time.

  def subscription_acknowledged(self, topic, mid, grants, requested_at, acknowledged_at):
    """Record a broker SUBACK correlated to its client and packet ID.

    Parameters
    ----------
    topic : str
      Configured filter for the matching request.
    mid : int
      Packet ID of the acknowledged request.
    grants : list of int
      Normalized broker protocol codes.
    requested_at : float
      Monotonic time immediately before handing the request to Paho.
    acknowledged_at : float
      Monotonic time of the callback, including an early SUBACK.

    Returns
    -------
    None

    Examples
    --------
    >>> MQTTReceiveDiagnostics(print, 'CTRL_CHANNEL').subscription_acknowledged('heartbeat', 1, [1], 0, 0)
    """
    with self._lock:
      record = self._topics.get(topic)
      if record is None:
        return
      self._next_deadline(acknowledged_at)
      fields = f" topic=route-{record['index']} elapsed_seconds={max(0, acknowledged_at - requested_at):.3f}"
      if grants and all(code in (0, 1, 2) for code in grants):
        if record['confirmed_at'] is None:
          record['confirmed_at'] = acknowledged_at
          record['pending'].clear()  # An initial grant resolves the overlapping initial retries.
        else:
          record['pending'].pop(mid, None)  # Match each refresh to its own acknowledgement.
        record['state'] = 'confirmed'
        self._emit('SUBACK accepted', f'{fields} granted_qos={min(grants)}')
        if all(item['confirmed_at'] is not None for item in self._topics.values()):
          if self._confirmed_monotonic is None:
            self._confirmed_monotonic = max(item['confirmed_at'] for item in self._topics.values())
            self._confirmed_at = time() - max(0, monotonic() - self._confirmed_monotonic)
        oldest_pending = min(record['pending'].values(), default=None)
        still_overdue = oldest_pending is not None and acknowledged_at >= oldest_pending + ACK_TIMEOUT_SECONDS
        if topic in self._subscription_incidents and not still_overdue:
          self._emit('subscription recovered', f" topic=route-{record['index']}")
          self._subscription_incidents.discard(topic)
          self._subscription_timeouts.discard(topic)
      else:
        record['pending'].pop(mid, None)
        if record['confirmed_at'] is None and not record['pending']:
          record['state'] = 'rejected'
        self._subscription_incidents.add(topic)
        self._last_failure = 'suback_rejected'
        refusal = next((code for code in grants if 128 <= code <= 255), None)
        self._emit('SUBACK rejected', f'{fields} code={refusal}', color='r')
      self._schedule(monotonic())

  def delivered(self, topic, byte_count):
    """Record delivery before payload decode or queue admission.

    Parameters
    ----------
    topic : str or None
      Incoming topic, used only to find a configured route alias.
    byte_count : int
      Wire payload size in bytes.

    Returns
    -------
    None

    Examples
    --------
    >>> MQTTReceiveDiagnostics(print, 'CTRL_CHANNEL').delivered('heartbeat', 4)  # doctest: +SKIP
    """
    with self._lock:
      now = monotonic()
      if self._timer_deadline is not None and now >= self._timer_deadline:
        self._next_deadline(now)  # Expose an elapsed deadline even when its timer wakes late.
      self._received_count += 1
      self._received_total += 1
      self._last_received_at = time()
      self._last_received_monotonic = now
      first_delivery = self._first_received_at is None
      if first_delivery:
        self._first_received_at = self._last_received_at
      first_matches = self._first_matching_filters(topic)
      for record in first_matches:
        confirmed_at = record['confirmed_at']  # A different filter's SUBACK is not evidence for this one.
        confirmation = ' subscription=pending'
        if confirmed_at is not None:
          confirmation = f' elapsed_since_suback_seconds={max(0, now - confirmed_at):.3f}'
        self._emit('first delivery', f" topic=route-{record['index']} bytes={byte_count}{confirmation}")
      if first_delivery and not first_matches:
        self._emit('first delivery', f' topic=unmatched bytes={byte_count} subscription=pending')
      if self._silence_incident:
        self._silence_incident = False
        self._emit('delivery recovered')
        self._schedule(now)  # Re-arm only after recovery. An existing timer follows later deliveries.

  def _first_matching_filters(self, topic):
    """Consume unseen configured filters matching a broker delivery.

    Parameters
    ----------
    topic : str or None
      Broker topic, used only for matching against configured filters.

    Returns
    -------
    list or tuple
      Unseen filter observations matching the delivery. MQTT does not identify
      which overlapping filter was responsible for a given callback.

    Examples
    --------
    >>> MQTTReceiveDiagnostics(print, 'CTRL_CHANNEL')._first_matching_filters('heartbeat')
    ()
    """
    if not isinstance(topic, str):
      return ()
    matches = self._unseen_topics.pop(topic, ())  # Constant-time lookup for selected-node subscriptions.
    if not self._unseen_wildcard_count:
      return matches
    try:
      wildcard_matches = tuple(self._unseen_wildcards.iter_match(topic))
    except RecursionError:
      return matches  # An unusually deep wildcard path cannot interrupt message admission.
    if not wildcard_matches:
      return matches
    matches = list(matches)
    for topic_filter, records in wildcard_matches:
      matches.extend(records)
      del self._unseen_wildcards[topic_filter]  # Match each wildcard filter only until its first delivery.
      self._unseen_wildcard_count -= 1
    return matches

  def processed(self):
    """Count explicitly accepted processing downstream of the MQTT callback.

    Parameters
    ----------
    None

    Returns
    -------
    None

    Examples
    --------
    >>> MQTTReceiveDiagnostics(print, 'CTRL_CHANNEL').processed()
    """
    with self._lock:
      self._processed_count += 1  # Queued work can complete across a client replacement.

  def snapshot(self):
    """Return safe channel state and generation-scoped delivery observations.

    Parameters
    ----------
    None

    Returns
    -------
    dict
      Timestamp values are UTC Unix seconds. Age uses the monotonic clock.
      Delivery, processing, and reconnect totals cover the wrapper lifetime.

    Examples
    --------
    >>> MQTTReceiveDiagnostics(print, 'CTRL_CHANNEL').snapshot()['received_total']
    0
    """
    with self._lock:
      now = monotonic()
      self._schedule(now)  # Keep readers accurate even when the timer thread wakes late.
      received_at = self._last_received_monotonic
      pending_refreshes = [
        started for record in self._topics.values() if record['confirmed_at'] is not None
        for started in record['pending'].values()
      ]
      return {
        'channel': self._channel,
        'wrapper_id': self._wrapper_id,
        'client_generation': self._generation,
        'client_id_suffix': self._client_suffix,
        'broker_slot': self._broker_slot,
        'broker_port': self._broker_port,
        'connection_state': self._connection_state,
        'subscription_state': self._subscription_state,
        'subscription_confirmed_at': self._confirmed_at,
        'subscription_refresh_pending': len(pending_refreshes),
        'subscription_refresh_timed_out': any(now >= started + ACK_TIMEOUT_SECONDS for started in pending_refreshes),
        'periodic_receive': self._periodic and not self._receive_disabled,
        'delivery_silent': self._silence_incident and self._confirmed_monotonic is not None,
        'first_received_at': self._first_received_at,
        'last_received_at': self._last_received_at,
        'received_count': self._received_count,
        'received_total': self._received_total,
        'receive_age_seconds': None if received_at is None else max(0, now - received_at),
        'reconnect_count': self._reconnect_count,
        'last_failure_reason': self._last_failure,
        'processed_count': self._processed_count,
      }
