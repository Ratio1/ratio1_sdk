from copy import deepcopy

from ..const.apps import RUNNER_SECURITY as POLICY


_PERMISSIONS = (*POLICY.METADATA_FIELDS, *POLICY.PERMISSION_FIELDS)
_OVERLAYS = (POLICY.OVERLAY_FIELD, POLICY.OVERLAY_ALIAS)
_SECTIONS = ('default', 'DEFAULT', 'byIndex', 'BY_INDEX', 'byNode', 'BY_NODE')
_BASE_MIRRORS = {**dict.fromkeys(POLICY.PERMISSION_FIELDS, False), POLICY.NETWORK_FIELD: None}


def runner_overlay_path(key):
  """Identify a dotted Core delta path within per-node configuration.

  Parameters
  ----------
  key : str
      A configuration field or a dotted path.

  Returns
  -------
  list[str]
      Path components for an overlay edit, or an empty list.

  Examples
  --------
  >>> runner_overlay_path('PER_NODE_CONFIG.default.ENV.PROFILE')
  ['PER_NODE_CONFIG', 'default', 'ENV', 'PROFILE']
  """
  path = key.split('.')
  if len(path) > 1 and path[0].upper() in _OVERLAYS:
    return path
  return []


def apply_runner_delta(config, changes):
  """Apply runner overlay paths to a detached SDK configuration snapshot.

  Parameters
  ----------
  config : dict
      Saved runner settings.
  changes : dict
      Prepared SDK changes, including supported Core overlay paths.

  Returns
  -------
  dict
      Combined settings with dotted overlay updates materialized.

  Examples
  --------
  >>> apply_runner_delta({}, {'PER_NODE_CONFIG.default.PORT': 80})
  {'PER_NODE_CONFIG': {'default': {'PORT': 80}}}
  """
  combined = {**config, **changes}
  for key, value in changes.items():
    path = runner_overlay_path(key)
    if not path:
      continue
    combined.pop(key)
    root = path[0]
    # Copy the affected overlay so applying the delta cannot mutate a saved or proposed row.
    combined[root] = target = deepcopy(combined.get(root, {}))
    for section in path[1:-1]:
      if not isinstance(target, dict):
        raise ValueError(f'Cannot edit a non-dictionary setting through {key}.')
      target = target.setdefault(section, {})
    if not isinstance(target, dict):
      raise ValueError(f'Cannot edit a non-dictionary setting through {key}.')
    target[path[-1]] = deepcopy(value)
  return combined


def _grants(settings):
  """Read typed permissions from one settings layer.

  Parameters
  ----------
  settings : dict or object
      Flat options or a saved grant map.

  Returns
  -------
  dict
      The supported permission values.

  Examples
  --------
  >>> _grants({'WRITABLE_ROOT': True, 'R1FS_ENABLED': 1})
  {'WRITABLE_ROOT': True}
  """
  if not isinstance(settings, dict):
    return {}
  return {
    key: value for key, value in settings.items()
    if key in POLICY.PERMISSION_FIELDS and (type(value) is bool or (key == POLICY.NETWORK_FIELD and value is None))
  }


def _project_overlay(raw, project_layer):
  """Copy selector settings and project permissions within each real layer.

  Parameters
  ----------
  raw : dict or object
      Structured overlays or an unstructured node selector map.
  project_layer : callable
      Function of (section, selector, settings) that renders one layer.

  Returns
  -------
  object
      The copied overlay with its original selector layout.

  Examples
  --------
  >>> _project_overlay({'default': {}}, lambda *_: {'WRITABLE_ROOT': True})
  {'default': {'WRITABLE_ROOT': True}}
  """
  if not isinstance(raw, dict):
    return raw
  structured = any(key in raw for key in _SECTIONS)
  result = deepcopy(raw)
  for key, value in result.items():
    if not isinstance(value, dict):
      continue  # Let the worker validate malformed selector sections.
    if key in ('default', 'DEFAULT'):
      result[key] = project_layer('default', None, value)
    elif key in ('byIndex', 'BY_INDEX', 'byNode', 'BY_NODE'):
      section = 'byIndex' if key in ('byIndex', 'BY_INDEX') else 'byNode'
      result[key] = {
        selector: project_layer(section, selector, layer) if isinstance(layer, dict) else layer
        for selector, layer in value.items()
      }
    elif not structured:
      result[key] = project_layer('byNode', key, value)
  return result


def _layer_with_grants(layer, grants):
  """Replace policy metadata and flat mirrors with trusted grants.

  Parameters
  ----------
  layer : dict
      One base or overlay settings layer.
  grants : dict
      Current typed permissions.

  Returns
  -------
  dict
      Non-policy settings with optional grants and matching flat mirrors.

  Examples
  --------
  >>> _layer_with_grants({'WRITABLE_ROOT': True, 'PORT': 8080}, {})
  {'PORT': 8080}
  """
  projected = {
    key: value for key, value in layer.items()
    if not isinstance(key, str) or key.split('.', 1)[0].upper() not in _PERMISSIONS
  }
  if grants:
    projected.update({POLICY.GRANTS_FIELD: grants, **grants})
  return projected


def project_runner_config(config, *, fresh=False):
  """Prepare a complete standard runner row for the worker or a copy.

  Parameters
  ----------
  config : dict
      A complete runner row.
  fresh : bool, optional
      Permit flat choices on a new configuration without saved provenance.

  Returns
  -------
  dict
      Versioned policy, safe flat mirrors and copied non-policy fields.

  Examples
  --------
  >>> project_runner_config({'WRITABLE_ROOT': True})['WRITABLE_ROOT']
  False
  >>> project_runner_config({'WRITABLE_ROOT': True}, fresh=True)['WRITABLE_ROOT']
  True
  """
  source = {key.upper(): value for key, value in deepcopy(config).items()}
  version = source.get(POLICY.VERSION_FIELD)
  current = type(version) is int and version == POLICY.CURRENT_VERSION
  from_flat = fresh and not any(key in source for key in POLICY.METADATA_FIELDS)

  def layer_grants(layer, *, base=False):
    settings = {key.upper(): value for key, value in layer.items() if isinstance(key, str)}
    if not base and any(key in settings for key in (POLICY.VERSION_FIELD, POLICY.LEGACY_FIELD)):
      return {}  # Only the base row may authorize the epoch.
    if from_flat and POLICY.GRANTS_FIELD not in settings:
      return _grants(settings)
    return _grants(settings.get(POLICY.GRANTS_FIELD)) if current else {}

  grants = layer_grants(source, base=True)
  row = _layer_with_grants(source, grants)
  row.update(_BASE_MIRRORS)
  row.update({**grants, POLICY.VERSION_FIELD: POLICY.CURRENT_VERSION, POLICY.GRANTS_FIELD: grants})
  # Canonicalize the envelope so an alternate key cannot shadow sanitized selectors.
  for key in tuple(row):
    if key.split('.', 1)[0] in _OVERLAYS:
      row.pop(key)
  if any(key in source for key in _OVERLAYS):
    raw = source.get(POLICY.OVERLAY_FIELD, source.get(POLICY.OVERLAY_ALIAS))
    row[POLICY.OVERLAY_FIELD] = _project_overlay(
      raw, lambda _, __, layer: _layer_with_grants(layer, layer_grants(layer))
    )
  return row


def prepare_runner_update(config, changes, *, from_full=False):
  """Attach deliberate flat permissions to an instance delta.

  Parameters
  ----------
  config : dict
      Most recent saved settings plus any prior proposed changes.
  changes : dict
      The caller's latest changes.
  from_full : bool, optional
      Treat the row as an imported pipeline snapshot.

  Returns
  -------
  dict
      Instance delta with current policy only when the edit needs it.

  Examples
  --------
  >>> prepare_runner_update({'WRITABLE_ROOT': True}, {'PORT': 80})
  {'PORT': 80}
  """
  changes = {key.upper() if key.upper() in POLICY.POLICY_FIELDS else key: value for key, value in changes.items()}
  for key in changes:
    if '.' not in key:
      continue
    if key.split('.', 1)[0].upper() in _PERMISSIONS:
      raise ValueError(f'Use flat permissions and nested overlay dictionaries instead of {key}.')
    path = runner_overlay_path(key)
    if path:
      # Default and direct node overlays have one selector; indexed and named groups have two.
      setting = 3 if path[1] in ('byIndex', 'BY_INDEX', 'byNode', 'BY_NODE') else 2
      if len(path) <= setting or path[setting].upper() in POLICY.POLICY_FIELDS:
        raise ValueError(f'Use flat permissions and nested overlay dictionaries instead of {key}.')

  plain = {key: value for key, value in changes.items() if key not in POLICY.POLICY_FIELDS}
  marked = any(key in changes for key in POLICY.METADATA_FIELDS)
  carries_overlay = any(key in changes for key in _OVERLAYS)
  authored = not from_full and not marked
  version = changes.get(POLICY.VERSION_FIELD)
  current_copy = from_full and type(version) is int and version == POLICY.CURRENT_VERSION
  # Restoration may carry already proven grants. An imported flat field cannot grant access.
  choices = changes if authored else {}
  if current_copy:
    choices = changes.get(POLICY.GRANTS_FIELD)
  new_choices = _grants(choices)
  if not new_choices and not carries_overlay:
    return plain  # An ordinary batch update cannot overwrite a newer policy.

  saved = project_runner_config(config)
  overlays = saved.get(POLICY.OVERLAY_FIELD)
  prior_grants = {}
  overlay_has_choices = False

  def selector_key(section, selector):
    # Match the worker's index normalization without changing its named addresses.
    if section == 'byIndex':
      try:
        selector = int(selector)
      except (TypeError, ValueError):
        pass
    return section, str(selector)

  def remember(section, selector, layer):
    prior_grants[selector_key(section, selector)] = layer.get(POLICY.GRANTS_FIELD, {})
    return layer

  def edit(section, selector, layer):
    nonlocal overlay_has_choices
    settings = {key.upper(): value for key, value in layer.items() if isinstance(key, str)}
    key = selector_key(section, selector)
    if key not in prior_grants and section == 'byNode':
      address = key[1]
      alternate = address[5:] if address.startswith('0xai_') else f'0xai_{address}'
      key = (section, alternate)  # Match the worker's full and compact address spellings.
    selected = prior_grants.get(key, {})
    choices = {}
    if authored and not any(key in settings for key in POLICY.METADATA_FIELDS):
      choices = _grants(settings)
    if current_copy and POLICY.VERSION_FIELD not in settings and POLICY.LEGACY_FIELD not in settings:
      choices = _grants(settings.get(POLICY.GRANTS_FIELD))
    overlay_has_choices = overlay_has_choices or bool(choices)
    return _layer_with_grants(layer, {**selected, **choices})

  delta = dict(plain)
  if carries_overlay:
    raw = changes.get(POLICY.OVERLAY_FIELD, changes.get(POLICY.OVERLAY_ALIAS))
    _project_overlay(overlays, remember)
    delta[POLICY.OVERLAY_FIELD] = _project_overlay(raw, edit)

  old_version = config.get(POLICY.VERSION_FIELD)
  is_current = type(old_version) is int and old_version == POLICY.CURRENT_VERSION
  begin_epoch = not is_current and bool(new_choices or overlay_has_choices)
  if new_choices or begin_epoch:
    grants = {**saved[POLICY.GRANTS_FIELD], **new_choices}
    delta.update({**_BASE_MIRRORS, **grants, POLICY.VERSION_FIELD: POLICY.CURRENT_VERSION,
                  POLICY.GRANTS_FIELD: grants})
  overlay_needs_projection = overlays != config.get(POLICY.OVERLAY_FIELD)
  if new_choices or begin_epoch:
    # A grant delta must suppress stale selector permissions on compatible older workers.
    carry_saved_overlays = not carries_overlay and POLICY.OVERLAY_FIELD in saved
  else:
    carry_saved_overlays = False
  if carry_saved_overlays and (begin_epoch or overlay_needs_projection):
    delta[POLICY.OVERLAY_FIELD] = overlays
  if POLICY.OVERLAY_ALIAS in config and POLICY.OVERLAY_FIELD in delta:
    delta[POLICY.OVERLAY_ALIAS] = None  # Core merges deltas into the saved row.

  return delta
