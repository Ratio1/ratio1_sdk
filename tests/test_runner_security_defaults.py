import copy
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from ratio1.base.generic_session import GenericSession
from ratio1.base.pipeline import Pipeline


CAR = 'CONTAINER_APP_RUNNER'
WAR = 'WORKER_APP_RUNNER'
VERSION = 'RUNNER_SECURITY_V'
GRANTS = 'RUNNER_SECURITY_GRANTS'
OVERLAY = 'PER_NODE_CONFIG'
NETWORK = 'EDGE_NODE_NETWORKING'
DENIED = ('WRITABLE_ROOT', 'FULL_CONTAINER_CAPABILITIES', 'ALLOW_NEW_PRIVILEGES', 'R1FS_ENABLED', 'CSTORE_ENABLED')


def wire_rows(pipeline):
  # Inspect the complete configuration that deploy sends to the worker.
  return {row['INSTANCE_ID']: row for group in pipeline._Pipeline__get_proposed_pipeline_config()['PLUGINS']
          for row in group['INSTANCES']}


def groups(row, signature=WAR):
  return [{'SIGNATURE': signature, 'INSTANCES': [row]}]


class RunnerSecurityDefaultsTests(unittest.TestCase):
  def make_pipeline(self, **kwargs):
    return Pipeline(Mock(), Mock(), name='qa', node_addr='qa-node', **kwargs)

  def attach(self, row, signature=WAR):
    pipeline = self.make_pipeline(plugins=groups(row, signature), is_attached=True, existing_config={})
    return pipeline, pipeline.attach_to_plugin_instance(signature, row['INSTANCE_ID'])

  def assert_policy(self, row, choices):
    self.assertEqual(row[VERSION], 2)
    self.assertEqual(row[GRANTS], choices)
    # The previous worker uses these flat mirrors in place of grants.
    for key in DENIED:
      self.assertIs(row[key], choices.get(key, False))
    self.assertIs(row[NETWORK], choices.get(NETWORK))

  def batch_delta(self, pipeline):
    pipeline.deploy(with_confirmation=False)
    return pipeline.session._send_command_batch_update_instance_config.call_args.kwargs['lst_updates'][0]['INSTANCE_CONFIG']

  def make_session(self):
    session = SimpleNamespace(
      log=Mock(), wait_for_node=Mock(return_value=True), own_pipelines=[], D=Mock(),
      _GenericSession__get_node_address=lambda node: node, _dct_online_nodes_pipelines={'fresh-worker': {}},
      _send_command_update_pipeline_config=Mock(), _send_command_batch_update_instance_config=Mock(),
    )
    for method in ('create_pipeline', 'attach_to_pipeline', 'create_or_attach_to_pipeline'):
      setattr(session, method, getattr(GenericSession, method).__get__(session))
    return session

  def test_app_controls_authored_creates_and_historical_raw_defaults(self):
    pipeline = self.make_pipeline()
    # An explicit boolean applies to just that operation, independently of v2 runner security.
    pipeline.create_plugin_instance(signature=CAR, instance_id='env', allow_app_env_overrides=True,
                                    reset={'ENABLED': True}, writable_root=True)
    pipeline.create_plugin_instance(signature=WAR, instance_id='reset', allow_app_volume_reset=True,
                                    env_overrides={'ENABLED': True, 'CONTROL_VERSION': True})
    rows = wire_rows(pipeline)
    self.assertEqual(rows['env']['ENV_OVERRIDES'], {'ENABLED': True, 'CONTROL_VERSION': 1})
    self.assertEqual(rows['env']['RESET'], {'ENABLED': False})
    self.assertEqual(rows['reset']['RESET'], {'ENABLED': True, 'CONTROL_VERSION': 1})
    self.assertEqual(rows['reset']['ENV_OVERRIDES'], {'ENABLED': False})
    self.assertNotIn('ALLOW_APP_ENV_OVERRIDES', rows['env'])
    self.assertNotIn('ALLOW_APP_VOLUME_RESET', rows['reset'])
    self.assert_policy(rows['env'], {'WRITABLE_ROOT': True})

  def test_direct_web_app_helpers_apply_boolean_options_on_the_instance(self):
    session = self.make_session()
    session.log.get_unique_id.return_value = 'fixture'
    for method in ('maybe_clean_kwargs', 'create_web_app', 'create_container_web_app', 'create_worker_web_app'):
      setattr(session, method, getattr(GenericSession, method).__get__(session))
    for create, options, enabled_key in (
      (session.create_container_web_app, {'allow_app_env_overrides': True}, 'ENV_OVERRIDES'),
      (session.create_worker_web_app, {'allow_app_volume_reset': True, 'vcs_data': {}}, 'RESET'),
    ):
      with self.subTest(create=create.__name__):
        pipeline, instance = create(node='fresh-worker', tunnel_engine_enabled=False, **options)
        pipeline.deploy(with_confirmation=False)
        payload = session._send_command_update_pipeline_config.call_args.kwargs['pipeline_config']
        row = payload['PLUGINS'][0]['INSTANCES'][0]
        self.assertEqual(row['INSTANCE_ID'], instance.instance_id)
        self.assertEqual(row[enabled_key], {'ENABLED': True, 'CONTROL_VERSION': 1})

  def test_app_controls_partial_edit_revokes_only_the_typed_choice(self):
    sync = {'MODE': 'provider', 'KEY': 'offline-fixture', 'CAPTURE': {'PAUSE': True}}
    enabled = {'ENABLED': True, 'CONTROL_VERSION': 1}
    pipeline, instance = self.attach({
      'INSTANCE_ID': 'app', 'ENV_OVERRIDES': enabled, 'RESET': enabled, 'SYNC': sync,
      VERSION: 2, GRANTS: {'R1FS_ENABLED': True},
    })
    # A raw echo in a separate ordinary delta cannot replace or regenerate admitted controls.
    instance.update_instance_config({'RESET': {'ENABLED': True}, 'ENV_OVERRIDES': None}, port=9000)
    self.assertEqual(self.batch_delta(pipeline), {'INSTANCE_ID': 'app', 'PORT': 9000})
    instance.update_instance_config(allow_app_volume_reset=False)
    self.assertEqual(self.batch_delta(pipeline), {'INSTANCE_ID': 'app', 'RESET': {'ENABLED': False}})
    saved = pipeline.get_full_config()['PLUGINS'][0]['INSTANCES'][0]
    self.assertEqual(saved['ENV_OVERRIDES'], enabled)
    self.assertEqual(saved['RESET'], {'ENABLED': False})
    self.assertEqual(saved['SYNC'], sync)
    self.assert_policy(saved, {'R1FS_ENABLED': True})

  def test_app_controls_versioned_export_historical_import_and_attach_hit(self):
    current = {'ENABLED': True, 'CONTROL_VERSION': 1}
    disabled = {'ENABLED': False}
    sync = {'MODE': 'consumer', 'KEY': 'offline-fixture', 'CAPTURE': {'PAUSE': True}}
    historical = {
      'INSTANCE_ID': 'legacy', 'RESET': {'ENABLED': True, 'CONTROL_VERSION': 1.0},
      'ENV_OVERRIDES': {'ENABLED': True}, 'ALLOW_APP_VOLUME_RESET': True, 'SYNC': sync,
      OVERLAY: {'default': {'RESET': current, 'ENV': {'FixtureKey': 'value'}}},
    }
    recent = {'INSTANCE_ID': 'current', 'ENV_OVERRIDES': current, 'RESET': disabled, 'SYNC': sync}
    snapshot = {'NAME': 'existing', 'TYPE': 'Void', 'PLUGINS': groups(historical, CAR) + groups(recent)}
    original = copy.deepcopy(snapshot)
    for entry_point in ('create_pipeline', 'create_or_attach_to_pipeline'):
      with self.subTest(entry_point=entry_point):
        session = self.make_session()
        pipeline = getattr(session, entry_point)(node='fresh-worker', name='existing', config=snapshot)
        pipeline.deploy(with_confirmation=False)
        rows = wire_rows(pipeline)
        self.assertEqual(rows['legacy']['ENV_OVERRIDES'], {'ENABLED': False})
        self.assertEqual(rows['legacy']['RESET'], {'ENABLED': False})
        self.assertEqual(rows['legacy'][OVERLAY], {'default': {'ENV': {'FixtureKey': 'value'}}})
        self.assertEqual(rows['current']['ENV_OVERRIDES'], current)
        self.assertEqual(rows['current']['RESET'], disabled)
        self.assertEqual(rows['current']['SYNC'], sync)
    self.assertEqual(snapshot, original)

    session = self.make_session()
    pipeline = Pipeline(session, session.log, name='existing', node_addr='fresh-worker', is_attached=True,
                        existing_config={}, plugins=groups(dict(historical, RESET=current), CAR) + groups(
                          dict(recent, RESET=current)))
    session._dct_online_nodes_pipelines['fresh-worker']['existing'] = pipeline
    self.assertIs(session.create_or_attach_to_pipeline(node='fresh-worker', name='existing', config=snapshot), pipeline)
    rows = wire_rows(pipeline)
    # Imports can carry a saved explicit revocation. Malformed historical values cannot erase a live grant.
    self.assertEqual(rows['current']['RESET'], disabled)
    self.assertEqual(rows['legacy']['RESET'], current)

  def test_app_control_export_keeps_historical_omissions(self):
    pipeline, _ = self.attach({'INSTANCE_ID': 'app', 'ENV_OVERRIDES': {'ENABLED': True}})
    row = pipeline.get_full_config()['PLUGINS'][0]['INSTANCES'][0]
    self.assertNotIn('ENV_OVERRIDES', row)
    self.assertNotIn('RESET', row)
    self.assertEqual(wire_rows(pipeline)['app']['RESET'], {'ENABLED': False})

  def test_app_controls_reject_authored_per_node_values_and_non_boolean_switches(self):
    for invalid in (1, 'true', None, {}):
      with self.subTest(value=invalid), self.assertRaisesRegex(ValueError, 'must be a boolean'):
        self.make_pipeline().create_plugin_instance(signature=CAR, instance_id='app', allow_app_env_overrides=invalid)
    _, instance = self.attach({'INSTANCE_ID': 'app'})
    for changes in (
      {OVERLAY: {'default': {'RESET': {'ENABLED': True}}}},
      {'PER_NODE_CONFIG.byNode.synthetic.ENV_OVERRIDES.ENABLED': True},
      {'ENV_OVERRIDES.ENABLED': True},
      {'allow_app_volume_reset': 'false'},
    ):
      with self.subTest(changes=changes), self.assertRaises(ValueError):
        instance.update_instance_config(changes)
    self.assertIsNone(instance.proposed_config)
    with self.assertRaisesRegex(ValueError, 'base runner setting'):
      self.make_pipeline().create_plugin_instance(signature=WAR, instance_id='app', perNodeConfig={
        'byIndex': {'0': {'allow_app_volume_reset': True}},
      })

  def test_app_controls_leave_admin_and_native_fields_alone(self):
    for signature in ('ADMIN_CONTAINER_APP_RUNNER', 'NATIVE'):
      with self.subTest(signature=signature):
        pipeline = self.make_pipeline()
        pipeline.create_plugin_instance(signature=signature, instance_id='app',
                                        config={'ENV_OVERRIDES': {'ENABLED': True}, 'RESET': 'custom'})
        row = wire_rows(pipeline)['app']
        self.assertEqual(row, {'INSTANCE_ID': 'app', 'ENV_OVERRIDES': {'ENABLED': True}, 'RESET': 'custom'})

  def test_restore_full_exports_on_fresh_worker_through_both_session_entry_points(self):
    # Older get_full_config() exports included NAME, PLUGINS and the raw instance rows.
    legacy = {'INSTANCE_ID': 'legacy', **dict.fromkeys(DENIED, True), NETWORK: True, OVERLAY: {
      'default': {'R1FS_ENABLED': True, 'ENV': {'FixtureKey': 'value'}},
      'byIndex': {'0': {NETWORK: False}},
      'byNode': {'fresh-worker': {'CSTORE_ENABLED': True}},
    }}
    current = {'INSTANCE_ID': 'current', VERSION: 2, GRANTS: {'WRITABLE_ROOT': True},
               'CSTORE_ENABLED': True, OVERLAY: {'default': {GRANTS: {NETWORK: None}, NETWORK: True}}}
    exported = {'NAME': 'backup', 'PLUGINS': groups(legacy, CAR) + groups(current), 'TYPE': 'Void'}
    original = copy.deepcopy(exported)

    for entry_point in ('create_pipeline', 'create_or_attach_to_pipeline'):
      with self.subTest(entry_point=entry_point):
        session = self.make_session()
        pipeline = getattr(session, entry_point)(node='fresh-worker', name='backup', config=exported)
        pipeline.deploy(with_confirmation=False)
        payload = session._send_command_update_pipeline_config.call_args.kwargs
        self.assertEqual(payload['worker'], 'fresh-worker')
        rows = {row['INSTANCE_ID']: row for group in payload['pipeline_config']['PLUGINS']
                for row in group['INSTANCES']}
        self.assert_policy(rows['legacy'], {})
        self.assertEqual(rows['legacy'][OVERLAY], {
          'default': {'ENV': {'FixtureKey': 'value'}}, 'byIndex': {'0': {}}, 'byNode': {'fresh-worker': {}},
        })
        self.assert_policy(rows['current'], {'WRITABLE_ROOT': True})
        self.assertEqual(rows['current'][OVERLAY], {'default': {GRANTS: {NETWORK: None}, NETWORK: None}})
        self.assertEqual(exported, original)

  def test_session_creation_and_attach_miss_keep_explicit_new_choices(self):
    for entry_point in ('create_pipeline', 'create_or_attach_to_pipeline'):
      with self.subTest(entry_point=entry_point):
        session = self.make_session()
        pipeline = getattr(session, entry_point)(
          node='fresh-worker', name='new', config={'NAME': 'new'},
          plugins=groups({'INSTANCE_ID': 'authored', 'R1FS_ENABLED': True}),
        )
        instance = pipeline.create_plugin_instance(signature=CAR, instance_id='direct')
        instance.update_instance_config(writable_root=True)
        rows = wire_rows(pipeline)
        self.assert_policy(rows['authored'], {'R1FS_ENABLED': True})
        self.assert_policy(rows['direct'], {'WRITABLE_ROOT': True})

  def test_session_attach_hit_applies_explicit_runner_grant_and_revoke(self):
    session = self.make_session()
    legacy = {'INSTANCE_ID': 'legacy', 'APP_KEY': 'old', **dict.fromkeys(DENIED, True), NETWORK: True}
    current = {'INSTANCE_ID': 'current', VERSION: 2, GRANTS: {'WRITABLE_ROOT': True, 'R1FS_ENABLED': True}}
    pipeline = Pipeline(session, session.log, name='existing', node_addr='fresh-worker', is_attached=True,
                        existing_config={}, plugins=groups(legacy) + groups(current, CAR))
    session._dct_online_nodes_pipelines['fresh-worker']['existing'] = pipeline
    requested = groups({'INSTANCE_ID': 'legacy', 'WRITABLE_ROOT': True, 'APP_KEY': 'new'}) + groups(
      {'INSTANCE_ID': 'current', 'WRITABLE_ROOT': False}, CAR,
    ) + groups({'INSTANCE_ID': 'added', 'CSTORE_ENABLED': True})
    before = copy.deepcopy(requested)

    attached = session.create_or_attach_to_pipeline(node='fresh-worker', name='existing', plugins=requested)
    self.assertIs(attached, pipeline)
    self.assertEqual(requested, before)
    pipeline.deploy(with_confirmation=False)
    wire = session._send_command_update_pipeline_config.call_args.kwargs['pipeline_config']
    rows = {row['INSTANCE_ID']: row for group in wire['PLUGINS'] for row in group['INSTANCES']}
    self.assert_policy(rows['legacy'], {'WRITABLE_ROOT': True})
    self.assertEqual(rows['legacy']['APP_KEY'], 'new')
    self.assert_policy(rows['current'], {'WRITABLE_ROOT': False, 'R1FS_ENABLED': True})
    self.assert_policy(rows['added'], {'CSTORE_ENABLED': True})

    # Omitted settings on a later attached edit must keep the actual stored choices.
    omitted = groups({'INSTANCE_ID': 'legacy', 'APP_KEY': 'edited'}) + groups({'INSTANCE_ID': 'current'}, CAR)
    omitted += groups({'INSTANCE_ID': 'added'})
    self.assertIs(session.create_or_attach_to_pipeline(node='fresh-worker', name='existing', plugins=omitted), pipeline)
    self.assertEqual(self.batch_delta(pipeline), {'INSTANCE_ID': 'legacy', 'APP_KEY': 'edited'})
    rows = wire_rows(pipeline)
    self.assert_policy(rows['legacy'], {'WRITABLE_ROOT': True})
    self.assert_policy(rows['current'], {'WRITABLE_ROOT': False, 'R1FS_ENABLED': True})
    self.assert_policy(rows['added'], {'CSTORE_ENABLED': True})

  def test_session_attach_hit_keeps_legacy_exports_as_saved_rows(self):
    session = self.make_session()
    legacy = {'INSTANCE_ID': 'legacy', 'APP_KEY': 'saved', **dict.fromkeys(DENIED, True), NETWORK: True}
    current = {'INSTANCE_ID': 'current', VERSION: 2, GRANTS: {'R1FS_ENABLED': True}}
    pipeline = Pipeline(session, session.log, name='existing', node_addr='fresh-worker', is_attached=True,
                        existing_config={}, plugins=groups(legacy) + groups(current, CAR))
    session._dct_online_nodes_pipelines['fresh-worker']['existing'] = pipeline
    copied = dict(legacy, APP_KEY='from-export')
    exported = {'NAME': 'existing', 'PLUGINS': groups(copied) + groups({'INSTANCE_ID': 'current'}, CAR), 'TYPE': 'Void'}

    self.assertIs(session.create_or_attach_to_pipeline(node='fresh-worker', name='existing', config=exported), pipeline)
    self.assertEqual(self.batch_delta(pipeline), {'INSTANCE_ID': 'legacy', 'APP_KEY': 'from-export'})
    rows = wire_rows(pipeline)
    self.assert_policy(rows['legacy'], {})
    self.assert_policy(rows['current'], {'R1FS_ENABLED': True})

  def test_generic_and_raw_creation_use_schema_without_choosing_networking(self):
    raw = [{'SIGNATURE': WAR.lower(), 'INSTANCES': [{'INSTANCE_ID': 'war'}]},
           {'SIGNATURE': 'ADMIN_CONTAINER_APP_RUNNER', 'INSTANCES': [{'INSTANCE_ID': 'admin'}]},
           {'SIGNATURE': 'NATIVE_PLUGIN', 'INSTANCES': [{'INSTANCE_ID': 'native'}]}]
    before = copy.deepcopy(raw)
    pipeline = self.make_pipeline(plugins=raw)
    overlay = {'byIndex': {'1': {'edge_node_networking': True}}}
    pipeline.create_plugin_instance(signature=CAR.lower(), instance_id='car', config={
      'WRITABLE_ROOT': True, 'r1fs_enabled': False, 'edge_node_networking': None, OVERLAY: overlay,
    })
    pipeline.create_or_attach_to_plugin_instance(signature=WAR, instance_id='missing')
    pipeline.deploy(with_confirmation=False)
    wire = pipeline.session._send_command_update_pipeline_config.call_args.kwargs['pipeline_config']
    rows = {row['INSTANCE_ID']: row for group in wire['PLUGINS'] for row in group['INSTANCES']}
    self.assertEqual(raw, before)
    self.assertEqual(overlay, {'byIndex': {'1': {'edge_node_networking': True}}})
    self.assert_policy(rows['car'], {'WRITABLE_ROOT': True, 'R1FS_ENABLED': False, NETWORK: None})
    self.assertEqual(rows['car'][OVERLAY]['byIndex']['1'], {GRANTS: {NETWORK: True}, NETWORK: True})
    for key in ('war', 'missing'):
      self.assert_policy(rows[key], {})
    for key in ('admin', 'native'):
      self.assertEqual(rows[key], {'INSTANCE_ID': key})

  def test_attach_resync_and_snapshot_copy_reset_old_values(self):
    old = {'INSTANCE_ID': 'old', VERSION: 1, 'APP_KEY': 'old', **dict.fromkeys(DENIED, True),
           NETWORK: True, GRANTS: {'R1FS_ENABLED': True}}
    pipeline, instance = self.attach(old, CAR)
    snapshot = {'NAME': 'qa', 'PLUGINS': groups(old, CAR)}
    before = copy.deepcopy(snapshot)
    pipeline._sync_configuration_with_remote(snapshot)
    self.assertEqual(snapshot, before)

    instance.update_instance_config(APP_KEY='edited')
    self.assertEqual(self.batch_delta(pipeline), {'INSTANCE_ID': 'old', 'APP_KEY': 'edited'})
    self.assert_policy(wire_rows(pipeline)['old'], {})
    self.assert_policy(wire_rows(self.make_pipeline(config=pipeline.get_full_config()))['old'], {})

    pipeline.update_full_configuration(snapshot)
    self.assertEqual(snapshot, before)
    self.assert_policy(wire_rows(pipeline)['old'], {})
    self.assertEqual(wire_rows(pipeline)['old']['APP_KEY'], 'old')

    snapshot['PLUGINS'][0]['INSTANCES'].append({'INSTANCE_ID': 'copied-to-new-node', 'R1FS_ENABLED': True})
    pipeline.update_full_configuration(snapshot)
    self.assert_policy(wire_rows(pipeline)['copied-to-new-node'], {})

  def test_attached_grant_cleans_all_legacy_layers_and_survives_reload(self):
    old = {'INSTANCE_ID': 'app', VERSION: 1, **dict.fromkeys(DENIED, True), NETWORK: True,
           'RUNNER_SECURITY_LEGACY': True, 'APP_KEY': 'old', 'PERNODECONFIG': {
             'DEFAULT': {'WRITABLE_ROOT': True, 'ENV': {'TOKEN_NAME': 'placeholder'}},
             'byIndex': {'01': {NETWORK: False, GRANTS: {'R1FS_ENABLED': True}}},
             'byNode': {'0xai_node.with.dots': {'CSTORE_ENABLED': True, VERSION: 2, GRANTS: {'WRITABLE_ROOT': True}}},
           }}
    pipeline, _ = self.attach(old)
    # Setting an already-present flat true is still a new choice after the reset.
    pipeline.create_or_attach_to_plugin_instance(signature=WAR, instance_id='app', writable_root=True)
    delta = self.batch_delta(pipeline)
    self.assert_policy(delta, {'WRITABLE_ROOT': True})
    self.assertIsNone(delta['PERNODECONFIG'])
    self.assertEqual(delta[OVERLAY], {
      'DEFAULT': {'ENV': {'TOKEN_NAME': 'placeholder'}}, 'byIndex': {'01': {}},
      'byNode': {'0xai_node.with.dots': {}},
    })
    # Core replaces dictionary-valued delta fields and retains omitted fields.
    saved = {**old, **delta}
    for _ in range(2):
      pipeline._sync_configuration_with_remote({'NAME': 'qa', 'PLUGINS': groups(saved)})
      instance = pipeline.attach_to_plugin_instance(WAR, 'app')
      instance.update_instance_config(APP_KEY='retained')
      self.assertEqual(self.batch_delta(pipeline), {'INSTANCE_ID': 'app', 'APP_KEY': 'retained'})
      self.assert_policy(wire_rows(pipeline)['app'], {'WRITABLE_ROOT': True})

  def test_current_overlay_choices_survive_unrelated_edits_and_copy(self):
    config = {'INSTANCE_ID': 'app', VERSION: 2, GRANTS: {'WRITABLE_ROOT': True, NETWORK: True},
              'CSTORE_ENABLED': True, OVERLAY: {
                'default': {'R1FS_ENABLED': True, GRANTS: {NETWORK: None}},
                'BY_INDEX': {'01': {GRANTS: {'WRITABLE_ROOT': False}, 'ENV': {'ROLE': 'old'}}},
                'byNode': {'0xai_peer': {GRANTS: {'R1FS_ENABLED': True}}},
              }}
    pipeline, instance = self.attach(config)
    edited = {'default': {'PORT': 7000}, 'byIndex': {1: {'ENV': {'ROLE': 'edited'}}},
              'byNode': {'peer': {'ENV': {'ROLE': 'peer'}}}}
    instance.update_instance_config(per_node_config=edited)
    instance.update_instance_config(full_container_capabilities=True)
    delta = self.batch_delta(pipeline)
    self.assert_policy(delta, {'WRITABLE_ROOT': True, NETWORK: True, 'FULL_CONTAINER_CAPABILITIES': True})
    self.assertEqual(delta[OVERLAY]['default'], {'PORT': 7000, GRANTS: {NETWORK: None}, NETWORK: None})
    self.assertEqual(delta[OVERLAY]['byIndex'][1][GRANTS], {'WRITABLE_ROOT': False})
    self.assertEqual(delta[OVERLAY]['byNode']['peer'][GRANTS], {'R1FS_ENABLED': True})
    self.assertNotIn(GRANTS, edited['byIndex'][1])

    copied = self.make_pipeline(config=pipeline.get_full_config())
    self.assertEqual(wire_rows(copied)['app'], wire_rows(pipeline)['app'])
    # An upgraded worker snapshot replaces stale local policy fields, including omitted maps.
    pipeline._sync_configuration_with_remote({'PLUGINS': groups({'INSTANCE_ID': 'app', VERSION: 2})})
    self.assert_policy(wire_rows(pipeline)['app'], {})
    self.assertNotIn(OVERLAY, wire_rows(pipeline)['app'])

  def test_overlay_only_delta_does_not_replace_base_permissions(self):
    pipeline, instance = self.attach({'INSTANCE_ID': 'app', VERSION: 1, 'R1FS_ENABLED': True})
    instance.update_instance_config(per_node_config={'default': {'PORT': 7000}})
    self.assertEqual(self.batch_delta(pipeline), {'INSTANCE_ID': 'app', OVERLAY: {'default': {'PORT': 7000}}})

    # An explicit selector choice is enough to open the policy epoch safely.
    instance.update_instance_config(per_node_config={'default': {'WRITABLE_ROOT': True}})
    delta = self.batch_delta(pipeline)
    self.assert_policy(delta, {})
    self.assertEqual(delta[OVERLAY], {'default': {GRANTS: {'WRITABLE_ROOT': True}, 'WRITABLE_ROOT': True}})

  def test_web_app_helpers_use_the_same_schema_and_preserve_explicit_settings(self):
    session = SimpleNamespace(log=Mock(), create_pipeline=lambda **kw: self.make_pipeline())
    session.log.get_unique_id.return_value = 'web'
    session.maybe_clean_kwargs = GenericSession.maybe_clean_kwargs.__get__(session)
    session.create_web_app = GenericSession.create_web_app.__get__(session)
    for helper, extra in (
      (GenericSession.create_container_web_app, {}),
      (GenericSession.create_worker_web_app, {'vcs_data': {'REPO_URL': 'https://example.test/fixture'}}),
    ):
      pipeline, instance = helper(session, node='qa-node', tunnel_engine_enabled=False, r1fs_enabled=True, **extra)
      self.assert_policy(wire_rows(pipeline)[instance.instance_id], {'R1FS_ENABLED': True})

  def test_malformed_and_future_markers_never_authorize_copied_fields(self):
    for marker in (True, '2', 2.0, 3, 1, None):
      with self.subTest(marker=marker):
        row = {'INSTANCE_ID': 'app', VERSION: marker, 'R1FS_ENABLED': True, GRANTS: {'R1FS_ENABLED': True},
               OVERLAY: {'default': {VERSION: 2, GRANTS: {'CSTORE_ENABLED': True}}}}
        pipeline = self.make_pipeline(plugins=groups(row))
        self.assert_policy(wire_rows(pipeline)['app'], {})
        self.assertEqual(wire_rows(pipeline)['app'][OVERLAY]['default'], {})

    pipeline, instance = self.attach({'INSTANCE_ID': 'app', VERSION: 2.0, 'APP_KEY': 'initial',
                                      GRANTS: {'WRITABLE_ROOT': 1}})
    instance.update_instance_config(writable_root=True)
    instance.update_instance_config(APP_KEY='updated')
    self.assert_policy(self.batch_delta(pipeline), {'WRITABLE_ROOT': True})

  def test_snapshot_grant_map_is_authoritative_over_flat_mirrors(self):
    runner = {'INSTANCE_ID': 'app', VERSION: 2, GRANTS: {'WRITABLE_ROOT': True, 'R1FS_ENABLED': 1,
                                                       'CSTORE_ENABLED': None, 'UNKNOWN': True},
              'WRITABLE_ROOT': False, 'R1FS_ENABLED': True,
              OVERLAY: {'default': {GRANTS: {NETWORK: None}, NETWORK: True},
                        'byNode': {'peer': {VERSION: 3, GRANTS: {'CSTORE_ENABLED': True}}}}}
    pipeline, _ = self.attach({'INSTANCE_ID': 'app', 'APP_KEY': 'old'})
    pipeline.update_full_configuration({'PLUGINS': groups(runner)})
    delta = self.batch_delta(pipeline)
    self.assert_policy(delta, {'WRITABLE_ROOT': True})
    self.assertEqual(delta[OVERLAY], {'default': {GRANTS: {NETWORK: None}, NETWORK: None}, 'byNode': {'peer': {}}})

  def test_staged_failure_and_retry_do_not_repurpose_old_permissions(self):
    row = {'INSTANCE_ID': 'app', 'APP_KEY': 'old', 'R1FS_ENABLED': True, NETWORK: True}
    pipeline, instance = self.attach(row)
    instance.update_instance_config(writable_root=True)
    instance._stage_proposed_config()
    with self.assertRaises(ValueError):
      pipeline.create_or_attach_to_plugin_instance(signature=WAR, instance_id='app', cstore_enabled=True)
    self.assertEqual(len(pipeline.lst_plugin_instances), 1)
    instance._discard_staged_config('synthetic timeout')
    instance.update_instance_config(APP_KEY='changed')
    self.assertEqual(self.batch_delta(pipeline), {'INSTANCE_ID': 'app', 'APP_KEY': 'changed'})
    instance.update_instance_config(cstore_enabled=True, edge_node_networking=None)
    self.assert_policy(self.batch_delta(pipeline), {'CSTORE_ENABLED': True, NETWORK: None})

  def test_nested_policy_paths_cannot_bypass_grant_projection(self):
    pipeline, instance = self.attach({'INSTANCE_ID': 'app', 'APP_KEY': 'old'})
    for field in ('runner_security_grants.CSTORE_ENABLED', 'PER_NODE_CONFIG.default.CSTORE_ENABLED',
                  'PERNODECONFIG.default.CSTORE_ENABLED', 'PER_NODE_CONFIG.byNode.peer',
                  'PER_NODE_CONFIG.default', 'PER_NODE_CONFIG.BY_INDEX.0.RUNNER_SECURITY_GRANTS'):
      with self.subTest(field=field), self.assertRaises(ValueError):
        instance.update_instance_config({field: True})
    instance.update_instance_config({'ENV.MixedCase': 'allowed'})
    self.assertEqual(self.batch_delta(pipeline), {'INSTANCE_ID': 'app', 'ENV.MixedCase': 'allowed'})

  def test_dotted_overlay_settings_edit_preserves_policy_and_full_replay(self):
    row = {'INSTANCE_ID': 'app', 'APP_KEY': 'current', VERSION: 2, GRANTS: {'WRITABLE_ROOT': True},
           OVERLAY: {'byNode': {'peer': {GRANTS: {NETWORK: None}, 'ENV': {'Existing': 'kept'}}}}}
    pipeline, instance = self.attach(row)
    field = 'PER_NODE_CONFIG.byNode.peer.ENV.MixedCase'
    instance.update_instance_config({field: 'updated'})
    self.assertEqual(self.batch_delta(pipeline), {'INSTANCE_ID': 'app', field: 'updated'})
    current = wire_rows(pipeline)['app']
    self.assert_policy(current, {'WRITABLE_ROOT': True})
    self.assertEqual(current[OVERLAY]['byNode']['peer'], {
      GRANTS: {NETWORK: None}, NETWORK: None, 'ENV': {'Existing': 'kept', 'MixedCase': 'updated'},
    })
    self.assertEqual(row[OVERLAY]['byNode']['peer']['ENV'], {'Existing': 'kept'})

    legacy = {**row, VERSION: 1}
    pipeline, instance = self.attach(legacy)
    instance.update_instance_config({field: 'new-env'})
    instance.update_instance_config(r1fs_enabled=True)
    delta = self.batch_delta(pipeline)
    self.assert_policy(delta, {'R1FS_ENABLED': True})
    self.assertLess(list(delta).index(OVERLAY), list(delta).index(field))
    self.assertEqual(wire_rows(pipeline)['app'][OVERLAY]['byNode']['peer'],
                     {'ENV': {'Existing': 'kept', 'MixedCase': 'new-env'}})


if __name__ == '__main__':
  unittest.main()
