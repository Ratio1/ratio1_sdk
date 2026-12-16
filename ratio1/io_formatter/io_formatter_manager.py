from threading import Lock
from time import monotonic, time

from ..plugins_manager_mixin import _INBOUND_FORMATTER_LOOKUP, _PluginsManagerMixin
from ..const import PAYLOAD_DATA
from ..io_formatter.default import Aixp1Formatter, DefaultFormatter

_INBOUND_FAILURE_LOG_INTERVAL_SECONDS = 60


class IOFormatterWrapper(_PluginsManagerMixin):
  FORMATTER_CLASSES = [DefaultFormatter, Aixp1Formatter]

  def __init__(self, log, plugin_search_locations=['plugins.io_formatters'], plugin_search_suffix='Formatter', **kwargs):
    super(IOFormatterWrapper, self).__init__()
    self._dct_formatters = {}
    self.log = log
    self.plugin_search_locations = plugin_search_locations
    self.plugin_search_suffix = plugin_search_suffix

    self._last_search_invalid_formatter = {}
    self._lookup_notice_lock = Lock()
    self._last_lookup_notice = {}  # One timestamp per fixed outcome, independent of the selector cache.

    self.__init_formatters()
    return

  def __init_formatters(self):
    formatter_names_and_classes = [(cls.__name__.lower().split('formatter')[0], cls) for cls in self.FORMATTER_CLASSES]
    for formatter_name, formatter_class in formatter_names_and_classes:
      try:
        self._dct_formatters[formatter_name] = formatter_class(log=self.log, signature=formatter_name)
        self.D("Successfully created IO formatter {}.".format(formatter_name))
      except Exception as exc:
        msg = "Exception '{}' when initializing io_formatter plugin {}".format(exc, formatter_name)
        self.P(msg, color='r')

    return

  def _get_formatter_name_from_payload(self, msg):
    return msg.get(PAYLOAD_DATA.EE_FORMATTER, msg.get(PAYLOAD_DATA.SB_IMPLEMENTATION, ''))

  def _get_plugin_class(self, name):
    """Resolve a configured formatter using the existing plugin search.

    Parameters
    ----------
    name : str
      Formatter selector.

    Returns
    -------
    type or None
      Formatter class when found.

    Examples
    --------
    >>> wrapper._get_plugin_class('custom')  # doctest: +SKIP
    """
    _module_name, _class_name, _class_def, _class_config = self._get_module_name_and_class(
        locations=self.plugin_search_locations,
        name=name,
        suffix=self.plugin_search_suffix,
        safe_locations=[],
    )

    if _class_def is None:
      lookup = _INBOUND_FORMATTER_LOOKUP.get()
      detail = f" '{name}'" if lookup is None or lookup[0] is not self else ''
      msg = f"Error loading io_formatter plugin{detail}"
      self.D(msg, color='r')
    return _class_def

  def formatter_ready(self, name):
    return name in self._dct_formatters or name is None or name == ''

  def get_formatter_by_name(self, name):
    return self._create_formatter(name)

  def _create_formatter(self, name):
    """Return a configured formatter, creating it on first use.

    Parameters
    ----------
    name : str or None
      Formatter selector, with empty values selecting the default.

    Returns
    -------
    BaseFormatter or None
      Selected formatter when available.

    Examples
    --------
    >>> formatter = wrapper._create_formatter('default')  # doctest: +SKIP
    """
    if name is None or name == '':
      # check if we want to create a default formatter
      return self._dct_formatters['default']

    if name in self._dct_formatters:
      # formatter already created
      if self._dct_formatters[name] is None:
        # formatter is not available
        if name not in self._last_search_invalid_formatter:
          self._last_search_invalid_formatter[name] = 0
        if time() - self._last_search_invalid_formatter[name] < 10 * 60:
          return self._dct_formatters[name]
      else:
        return self._dct_formatters[name]
    # end if name in self._dct_formatters

    lookup = _INBOUND_FORMATTER_LOOKUP.get()
    inbound = lookup is not None and lookup[0] is self
    detail = '' if inbound else f" '{name}'"
    self.D(f"Creating IO formatter{detail}")
    formatter = None
    try:
      _cls = self._get_plugin_class(name)
      if _cls is not None:
        formatter = _cls(log=self.log, signature=name.lower())
    except Exception:
      if inbound:
        self._log_inbound_lookup_failure(load_failed=True)
      raise  # Preserve exceptions from protected overrides and formatter initialization.
    if _cls is not None:
      self.D(f"Created IO formatter{detail}")
    else:
      self._last_search_invalid_formatter[name] = time()
    self._dct_formatters[name] = formatter
    if _cls is None and inbound:
      self._log_inbound_lookup_failure(load_failed=lookup[1])
    return formatter

  def _log_inbound_lookup_failure(self, load_failed):
    """Report one fixed notice per failure category and time window.

    Parameters
    ----------
    load_failed : bool
      Whether an existing formatter failed to load or initialize.

    Returns
    -------
    None

    Examples
    --------
    >>> wrapper._log_inbound_lookup_failure(load_failed=False)  # doctest: +SKIP
    """
    now = monotonic()
    with self._lookup_notice_lock:
      previous = self._last_lookup_notice.get(load_failed)
      if previous is not None and now - previous < _INBOUND_FAILURE_LOG_INTERVAL_SECONDS:
        return
      self._last_lookup_notice[load_failed] = now
    msg = 'Could not load the inbound formatter.' if load_failed else 'Inbound formatter is unavailable.'
    try:
      self.P(msg, color='r')
    except Exception:
      pass  # A diagnostic sink cannot change the prior lookup or constructor outcome.

  def get_required_formatter_from_payload(self, payload):
    """Resolve the inbound selector without logging broker-provided names.

    Parameters
    ----------
    payload : dict
      Inbound formatter envelope.

    Returns
    -------
    BaseFormatter or None
      Resolved formatter when available.

    Examples
    --------
    >>> formatter = wrapper.get_required_formatter_from_payload({})  # doctest: +SKIP
    """
    name = self._get_formatter_name_from_payload(payload)
    token = _INBOUND_FORMATTER_LOOKUP.set([self, False])  # Preserve protected hook signatures and thread isolation.
    try:
      return self._create_formatter(name)
    finally:
      _INBOUND_FORMATTER_LOOKUP.reset(token)

  def D(self, *args, **kwargs):
    return self.log.D(*args, **kwargs)

  def P(self, *args, **kwargs):
    return self.log.P(*args, **kwargs)
