import copy
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from ratio1.base.generic_session import GenericSession
from ratio1.base.pipeline import Pipeline


CAR = 'CONTAINER_APP_RUNNER'
WAR = 'WORKER_APP_RUNNER'
VERSION = 'RUNNER_SECURITY_V'


def wire_rows(pipeline):
  # Inspect the complete configuration that deploy sends to the worker.
  return {row['INSTANCE_ID']: row for group in pipeline._Pipeline__get_proposed_pipeline_config()['PLUGINS']
          for row in group['INSTANCES']}


class RunnerSecurityDefaultsTests(unittest.TestCase):
  def make_pipeline(self, **kwargs):
    return Pipeline(Mock(), Mock(), name='qa', node_addr='qa-node', **kwargs)

  def test_generic_and_raw_creation_use_schema_without_choosing_networking(self):
    raw = [{'SIGNATURE': WAR.lower(), 'INSTANCES': [{'INSTANCE_ID': 'war'}]},
           {'SIGNATURE': 'ADMIN_CONTAINER_APP_RUNNER', 'INSTANCES': [{'INSTANCE_ID': 'admin'}]},
           {'SIGNATURE': 'NATIVE_PLUGIN', 'INSTANCES': [{'INSTANCE_ID': 'native'}]}]
    before = copy.deepcopy(raw)
    pipeline = self.make_pipeline(plugins=raw)
    overlay = {'byIndex': {'1': {'edge_node_networking': True}}}
    pipeline.create_plugin_instance(signature=CAR.lower(), instance_id='car', config={
      'WRITABLE_ROOT': True, 'r1fs_enabled': False, 'edge_node_networking': None, 'PER_NODE_CONFIG': overlay,
    })
    pipeline.create_or_attach_to_plugin_instance(signature=WAR, instance_id='missing')
    rows = wire_rows(pipeline)
    self.assertEqual(raw, before)
    self.assertEqual(rows['car'], {'INSTANCE_ID': 'car', VERSION: 1, 'WRITABLE_ROOT': True, 'R1FS_ENABLED': False,
                                   'EDGE_NODE_NETWORKING': None, 'PER_NODE_CONFIG': overlay})
    for key in ('war', 'missing'):
      self.assertEqual(rows[key], {'INSTANCE_ID': key, VERSION: 1})
    for key in ('admin', 'native'):
      self.assertNotIn(VERSION, rows[key])

  def test_attach_resync_and_delta_keep_old_format_off_the_new_instance_path(self):
    existing = [{'SIGNATURE': CAR, 'INSTANCES': [{'INSTANCE_ID': 'old', 'CSTORE_ENABLED': False},
                                               {'INSTANCE_ID': 'flagless'}]}]
    pipeline = self.make_pipeline(plugins=existing, is_attached=True, existing_config={})
    old = pipeline.create_or_attach_to_plugin_instance(signature=CAR, instance_id='old', config={'APP_KEY': 'new'})
    self.assertEqual(old._get_proposed_config_dictionary(), {'INSTANCE_ID': 'old', 'APP_KEY': 'new'})
    # A worker-reported instance first encountered after attach is already deployed.
    wire = copy.deepcopy(existing)
    wire[0]['INSTANCES'].append({'INSTANCE_ID': 'seen-later'})
    pipeline._sync_configuration_with_remote({'NAME': 'qa', 'PLUGINS': wire})
    pipeline.update_full_configuration({'PLUGINS': [{'SIGNATURE': CAR, 'INSTANCES': [
      {'INSTANCE_ID': 'old', 'APP_KEY': 'newer'}, {'INSTANCE_ID': 'flagless'}, {'INSTANCE_ID': 'seen-later'},
      {'INSTANCE_ID': 'actually-new'},
    ]}]})
    rows = wire_rows(pipeline)
    self.assertNotIn(VERSION, rows['old'])
    self.assertNotIn(VERSION, rows['flagless'])
    self.assertNotIn(VERSION, rows['seen-later'])
    self.assertEqual(rows['actually-new'], {'INSTANCE_ID': 'actually-new', VERSION: 1})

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
      row = wire_rows(pipeline)[instance.instance_id]
      self.assertEqual(row[VERSION], 1)
      self.assertIs(row['R1FS_ENABLED'], True)
      self.assertNotIn('CSTORE_ENABLED', row)
      self.assertNotIn('EDGE_NODE_NETWORKING', row)

  def test_caller_supplied_schema_uses_canonical_spelling_without_overwriting_value(self):
    pipeline = self.make_pipeline()
    pipeline.create_plugin_instance(signature=CAR, instance_id='explicit', runneR_security_v=2)
    self.assertEqual(wire_rows(pipeline)['explicit'][VERSION], 2)
