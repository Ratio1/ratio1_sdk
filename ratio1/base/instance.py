from ..const import PAYLOAD_DATA
from ..const.apps import RUNNER_APP_CONTROLS, RUNNER_SECURITY
from ._callback_dispatch import _invoke_application_callback
from ._runner_security import apply_runner_delta, prepare_runner_update, project_runner_config, runner_overlay_path
from .transaction import Transaction
from .responses import PipelineOKResponse, PluginConfigOKResponse, PluginInstanceCommandOKResponse
from time import time, sleep


class Instance():
  """
  The Instance class is a wrapper around a plugin instance. It provides a simple API for sending commands to the instance and updating its configuration.
  """

  def __init__(
    self, 
    log, 
    pipeline, 
    instance_id, 
    signature, 
    on_data=None, 
    on_notification=None, 
    config={}, 
    is_attached=False, 
    debug=False,
    **kwargs
  ):
    """
    Create a new instance of the plugin.

    Parameters
    ----------
    log : Logger
        The logger object
    pipeline : Pipeline
        The pipeline that the instance is part of
    instance_id : str
        The unique identifier of the instance
    signature : str
        The name of the plugin signature
    on_data : Callable[[Pipeline, str, str, dict], None], optional
        Callback that handles messages received from this instance. As arguments, it has a reference to this Pipeline object, along with the payload itself.
        Defaults to None.
    on_notification : Callable[[Pipeline, dict], None], optional
        Callback that handles notifications received from this instance. As arguments, it has a reference to this Pipeline object, along with the payload itself.
        Defaults to None.
    config : dict, optional
        Parameters used to customize the functionality. One can change the AI engine used for object detection,
        or finetune alerter parameters to better fit a camera located in a low light environment.
        Defaults to {}
    is_attached : bool, optional
        Whether the configuration was reported by the worker.
    debug : bool, optional
        Whether to log debugging information.
    **kwargs
        Additional options for a new instance.

    Returns
    -------
    None
        Initializes the instance and its pending configuration.

    Examples
    --------
    >>> instance = Instance(log=None, pipeline=None, instance_id='app', signature='WORKER_APP_RUNNER')
    >>> instance.signature
    'WORKER_APP_RUNNER'
    """
    self.log = log
    self.pipeline = pipeline
    self.instance_id = instance_id
    self.last_known_status = None
    self.signature = signature.upper()
    self.config = {}
    self.__debug = debug

    if is_attached:
      assert len(kwargs) == 0, "When attaching an instance, no additional parameters are allowed"
      self.config = config
      self.proposed_config = None
    else:
      self.proposed_config = {**config, **kwargs}
      self.proposed_config = {k.upper(): v for k, v in self.proposed_config.items()}
      if self.signature in RUNNER_SECURITY.SIGNATURES:
        self.proposed_config = project_runner_config(self.proposed_config, fresh=True)
    self.__staged_config = None
    self.__was_last_operation_successful = None

    self.on_data_callbacks = []
    self.temporary_on_data_callbacks = {}
    self.on_notification_callbacks = []
    self.temporary_on_notification_callbacks = {}

    if on_data:
      self.on_data_callbacks.append(on_data)
    if on_notification:
      self.on_notification_callbacks.append(on_notification)

    return
  
  def Pd(self, *args, **kwargs):
    if self.__debug:
      kwargs["color"] = 'd' if kwargs.get("color") != 'r' else 'r'
      self.log.P(*args, **kwargs)
    return

  # Message handling
  if True:
    def _on_data(self, pipeline, data):
      """
      Handle the data received from the instance.

      Parameters
      ----------
      pipeline : Pipeline
          The pipeline that the instance is part of
      data : dict | Payload
          The data received from the instance
      """
      self.Pd(f"_on_data: {pipeline.name}:{self.signature}:{self.instance_id}")
      for callback in self.on_data_callbacks:
        _invoke_application_callback(callback, pipeline, data)
      for callback in self.temporary_on_data_callbacks.values():
        _invoke_application_callback(callback, pipeline, data)
      return

    def _on_notification(self, pipeline, data):
      """
      Handle the notification received from the instance.

      Parameters
      ----------
      pipeline : Pipeline
          The pipeline that the instance is part of
      data : dict | Payload
          The notification received from the instance
      """
      for callback in self.on_notification_callbacks:
        _invoke_application_callback(callback, pipeline, data)
      for callback in self.temporary_on_notification_callbacks.values():
        _invoke_application_callback(callback, pipeline, data)
      return

    def _add_on_data_callback(self, callback):
      """
      Add a new callback to the list of callbacks that handle the data received from the instance.

      Parameters
      ----------
      callback : Callable[[Pipeline, dict], None]
          The callback to add
      """
      self.on_data_callbacks.append(callback)
      return

    def _add_temporary_on_data_callback(self, attachment, callback):
      """
      Add a new temporary callback to the list of callbacks that handle the data received from the instance.

      Parameters
      ----------
      attachment : object
          The attachment id of the callback
      callback : Callable[[Pipeline, dict], None]
          The callback to add
      """
      # TODO: this can fail (very small chance, but still)
      # FIXME: make add / delete happen after callbacks
      self.temporary_on_data_callbacks[attachment] = callback
      return

    def _remove_temporary_on_data_callback(self, attachment):
      """
      Remove a temporary callback from the list of callbacks that handle the data received from the instance.

      Parameters
      ----------
      attachment : object
          The attachment id of the callback
      """
      if attachment in self.temporary_on_data_callbacks:
        del self.temporary_on_data_callbacks[attachment]
      return

    def _reset_on_data_callback(self):
      """
      Reset the list of callbacks that handle the data received from the instance.
      """
      self.on_data_callbacks = []
      return

    def _add_on_notification_callback(self, callback):
      """
      Add a new callback to the list of callbacks that handle the notifications received from the instance.

      Parameters
      ----------
      callback : Callable[[Pipeline, dict], None]
          The callback to add
      """
      self.on_notification_callbacks.append(callback)
      return

    def _add_temporary_on_notification_callback(self, attachment, callback):
      """
      Add a new temporary callback to the list of callbacks that handle the notifications received from the instance.

      Parameters
      ----------
      attachment : object
          The attachment id of the callback
      callback : Callable[[Pipeline, dict], None]
          The callback to add
      """
      self.temporary_on_notification_callbacks[attachment] = callback
      return

    def _remove_temporary_on_notification_callback(self, attachment):
      """
      Remove a temporary callback from the list of callbacks that handle the notifications received from the instance.

      Parameters
      ----------
      attachment : object
          The attachment id of the callback
      """
      if attachment in self.temporary_on_notification_callbacks:
        del self.temporary_on_notification_callbacks[attachment]
      return

    def _reset_on_notification_callback(self):
      """
      Reset the list of callbacks that handle the notifications received from the instance.
      """
      self.on_notification_callbacks = []
      return

  # Utils
  if True:
    def __repr__(self) -> str:
      node_addr = self.pipeline.node_addr
      pipeline_name = self.pipeline.name
      signature = self.signature
      instance_id = self.instance_id

      return f"<Instance: {node_addr}/{pipeline_name}/{signature}/{instance_id}>"


    def _is_tainted(self):
      """
      Check if the instance has a proposed configuration.

      Returns
      -------
      bool
          True if the instance has a proposed configuration, False otherwise
      """
      return self.proposed_config is not None


    def _get_config_dictionary(self, *, app_control_defaults=True):
      """
      Get the configuration of the instance as a dictionary.

      Parameters
      ----------
      app_control_defaults : bool, optional
          Include explicit disabled defaults for full worker dispatch.

      Returns
      -------
      dict
          The saved configuration with wire-compatible runner settings.

      Examples
      --------
      >>> Instance(None, None, 'app', 'NATIVE', is_attached=True)._get_config_dictionary()
      {'INSTANCE_ID': 'app'}
      """
      config_dict = {
        'INSTANCE_ID': self.instance_id,
        **self.config
      }

      if self.signature in RUNNER_SECURITY.SIGNATURES:
        return project_runner_config(config_dict, app_control_defaults=app_control_defaults)
      return config_dict


    def _get_proposed_config_dictionary(self, full=False):
      """
      Get the proposed configuration of the instance as a dictionary.

      Parameters
      ----------
      full : bool, optional
          Include saved fields when sending a full pipeline.

      Returns
      -------
      dict
          The proposed configuration of the instance as a dictionary

      Examples
      --------
      >>> Instance(None, None, 'app', 'NATIVE', config={'PORT': 80})._get_proposed_config_dictionary()
      {'INSTANCE_ID': 'app', 'PORT': 80}
      """
      if self.proposed_config is None:
        return self._get_config_dictionary()

      if full and self.signature in RUNNER_SECURITY.SIGNATURES:
        # A full pipeline carries nested rows, so Core will not interpret dotted instance deltas.
        config = apply_runner_delta(self.config, self.proposed_config)
        return project_runner_config({'INSTANCE_ID': self.instance_id, **config})

      proposed_config_dict = {
        'INSTANCE_ID': self.instance_id,
        **({} if not full else self.config),
        **self.proposed_config
      }

      return proposed_config_dict


    def _apply_staged_config(self, verbose=False):
      """
      Apply the staged configuration to the instance.

      Parameters
      ----------
      verbose : bool, optional
          Whether to log the state change.

      Returns
      -------
      None
          Updates the local instance settings after deployment.

      Examples
      --------
      >>> instance = Instance(None, None, 'app', 'NATIVE')
      >>> instance._apply_staged_config()
      """
      if self.__staged_config is None:
        return

      if verbose:
        self.P(f'Applying staged configuration to instance <{self.instance_id}>', color="g")
      self.__was_last_operation_successful = True

      if self.signature in RUNNER_SECURITY.SIGNATURES:
        self.config = apply_runner_delta(self.config, self.__staged_config)
      else:
        self.config = {**self.config, **self.__staged_config}
      self.__staged_config = None
      return


    def _discard_staged_config(self, fail_reason: str):
      """
      Discard the staged configuration for the instance.
      """
      self.P(f'Discarding staged configuration for instance <{self.instance_id}>. Reason: {fail_reason}', color="r")
      self.__was_last_operation_successful = False

      self.__staged_config = None
      return


    def _stage_proposed_config(self):
      """
      Stage the proposed configuration for the instance.
      """
      if self.proposed_config is None:
        return

      if self.__staged_config is not None:
        raise ValueError("Instance configuration has already been staged, waiting for confirmation from Execution Engine")

      # self.__staged_config is None
      self.__staged_config = self.proposed_config
      self.proposed_config = None

      self.__was_last_operation_successful = None
      return


    def _handle_instance_command_success(self):
      """
      Handle the success of the instance command.
      """
      self.P(f'Instance command successful for instance <{self.instance_id}>', color="g")
      self.__was_last_operation_successful = True
      return


    def _handle_instance_command_failure(self, fail_reason: str):
      """
      Handle the failure of the instance command.
      """
      self.P(f'Instance command failed for instance <{self.instance_id}>. Reason: {fail_reason}', color="r")
      self.__was_last_operation_successful = False
      return


    def __register_transaction_for_instance_command(self, session_id: str = None, timeout: float = 0) -> list[Transaction]:
      """
      Register a new transaction for the instance command.
      This method is called before sending an instance command to the ratio1 Edge Protocol edge node.

      Parameters
      ----------
      session_id : str, optional
          The session ID of the transaction, by default None
      timeout : float, optional
          The timeout for the transaction, by default 0

      Returns
      -------
      list[Transaction]
          The list of transactions generated
      """
      required_responses = [
        PipelineOKResponse(self.pipeline.node_id, self.pipeline.name),
        PluginInstanceCommandOKResponse(self.pipeline.node_id, self.pipeline.name, self.signature, self.instance_id),
        # PluginConfigOKResponse(self.pipeline.node_id, self.pipeline.name, self.signature, self.instance_id),
      ]

      transactions = [self.pipeline.session._register_transaction(
          session_id=session_id,
          lst_required_responses=required_responses,
          timeout=timeout,
          on_success_callback=self._handle_instance_command_success,
          on_failure_callback=self._handle_instance_command_failure,
      )]

      return transactions


    def _get_instance_update_required_responses(self):
      """
      Get the responses required to update the instance.

      Returns
      -------
      list[str]
          The list of responses required to update the instance
      """
      responses = [
        PipelineOKResponse(self.pipeline.node_id, self.pipeline.name),
        PluginConfigOKResponse(self.pipeline.node_id, self.pipeline.name, self.signature, self.instance_id),
      ]

      return responses


    def _get_instance_remove_required_responses(self):
      """
      Get the responses required to delete the instance.

      Returns
      -------
      list[str]
          The list of responses required to delete the instance
      """
      responses = [
        PipelineOKResponse(self.pipeline.node_id, self.pipeline.name),
      ]

      return responses

    def _get_method_data(self, method: callable):
      """
      Get the full signature and definition of a method.
      
      Parameters
      ----------
      
      method : callable
          The method to get the signature and definition for.
          
      Returns
      -------
      tuple
          A tuple containing the name, arguments and base64 code of the method.
      """
      return self.pipeline._get_method_data(method)
    
  # API
  if True:
    @property
    def was_last_operation_successful(self) -> bool:
      """
      Get the status of the last operation.

      Example:
      --------
      ```python
      instance.send_instance_command("RESTART", wait_confirmation=False)

      if instance.was_last_operation_successful is not None:
        if instance.was_last_operation_successful:
          print("Last operation was successful")
        else:
          print("Last operation failed")
      else:
        print("No ACK received yet for this operation")
      ```

      Returns
      -------
      bool, None
          True if the last operation was successful, False if it failed, None if the ACK has not been received yet
      """
      return self.__was_last_operation_successful


    def _sync_configuration_with_remote(self, config):
      """Sync the configuration from a complete worker instance row.

      Parameters
      ----------
      config : dict
          The worker-reported configuration.

      Returns
      -------
      None
          Stores the latest reported settings.

      Examples
      --------
      >>> instance = Instance(None, None, 'app', 'WORKER_APP_RUNNER', is_attached=True)
      >>> instance._sync_configuration_with_remote({'RUNNER_SECURITY_V': 2})
      """
      if self.signature in RUNNER_SECURITY.SIGNATURES:
        # A reported row is complete. A merge could keep an omitted v2 map or selector.
        self.config = {key.upper(): value for key, value in config.items()}
      else:
        self.config = {**self.config, **config}
      return


    def update_instance_config(self, config={}, **kwargs):
      """
      Update the configuration of the instance.
      The new configuration is merged with the existing one.
      Parameters can be passed as a dictionary in `config` or as `kwargs`.

      Parameters
      ----------
      config : dict, optional
          The new configuration of the instance, by default {}
      **kwargs
          Additional settings. For standard container and worker app runners,
          ``allow_app_env_overrides`` lets the app change its startup environment
          and ``allow_app_volume_reset`` lets it erase data in its fixed-size
          volumes. Pass a boolean for each choice. Omitted choices are retained.

      Returns
      -------
      None
          Queues changes for the next pipeline deploy.

      Examples
      --------
      >>> instance = Instance(None, None, 'app', 'WORKER_APP_RUNNER', is_attached=True)
      >>> instance.update_instance_config(writable_root=True, allow_app_volume_reset=False)
      """
      self._propose_instance_update(config, kwargs)

    def _propose_instance_update(self, config, kwargs, *, from_full=False):
      """Queue a delta from explicit options or an imported pipeline row.

      Parameters
      ----------
      config : dict
          Proposed settings.
      kwargs : dict
          Additional caller options.
      from_full : bool, optional
          Identify a copied row whose flat permissions are only mirrors.

      Returns
      -------
      None
          Stores the proposed configuration.

      Examples
      --------
      >>> instance = Instance(None, None, 'app', 'NATIVE')
      >>> instance._propose_instance_update({'PORT': 80}, {})
      """

      if self.__staged_config is not None:
        raise ValueError("Instance configuration has already been staged, waiting for confirmation from Execution Engine")

      pending = self.proposed_config or {}
      changes = {**config, **{k.upper(): v for k, v in kwargs.items()}}
      is_runner = self.signature in RUNNER_SECURITY.SIGNATURES
      if is_runner:
        changes = prepare_runner_update(apply_runner_delta(self.config, pending), changes, from_full=from_full)
      proposed = {**pending, **changes}
      # Send policy fields together so a Python equality check cannot drop a typed grant.
      security_keys = (*RUNNER_SECURITY.POLICY_FIELDS, *RUNNER_APP_CONTROLS.SETTINGS) if is_runner else ()

      for k, v in self.config.items():
        if k not in security_keys and k in proposed and proposed[k] == v:
          del proposed[k]
      if is_runner:
        for key in tuple(proposed):
          if runner_overlay_path(key):
            proposed[key] = proposed.pop(key)  # Core applies these after any whole overlay replacement.
        apply_runner_delta(self.config, proposed)  # Detect incompatible paths before sending a command.
      self.proposed_config = proposed or None
      return


    def send_instance_command(self, command, payload=None, command_params=None, wait_confirmation=True, session_id=None, timeout=10):
      """
      Send a command to the instance.
      This command can block until the command is confirmed by the ratio1 Edge Protocol edge node.

      Example:
      --------
      ```python
      instance.send_instance_command('START', wait_confirmation=True)

      transactions_p1 = instance1.send_instance_command('START', wait_confirmation=False)
      transactions_p2 = instance2.send_instance_command('START', wait_confirmation=False)
      # wait for both commands to be confirmed, but after both commands are sent
      session.wait_for_transactions(transactions_p1 + transactions_p2)
      ```
      Parameters
      ----------
      command : str
          The command to send
      payload : dict, optional
          The payload of the command, by default {}
      command_params : dict, optional
          The parameters of the command, by default {}
      wait_confirmation : bool, optional
          Whether to wait for the confirmation of the command, by default False
      timeout : int, optional
          The timeout for the transaction, by default 10    

      Returns
      -------
      list[Transaction] | None
          The list of transactions generated, or None if `wait_confirmation` is False.

      """
      self.Pd(f'Sending command <{command}> to instance <{self.__repr__()}>', color="b")

      self.__was_last_operation_successful = None

      transactions = self.__register_transaction_for_instance_command(timeout=timeout)

      self.pipeline.session._send_command_instance_command(
        worker=self.pipeline.node_addr,
        pipeline_name=self.pipeline.name,
        signature=self.signature,
        instance_id=self.instance_id,
        command=command,
        payload=payload,
        command_params=command_params,
        session_id=session_id,
      )

      if wait_confirmation:
        self.pipeline.session.wait_for_transactions(transactions)
      else:
        return transactions
      return


    def close(self):
      """
      Close the instance.
      """
      self.pipeline.remove_plugin_instance(self)
      return


    def stop(self):
      """
      Close the instance. Alias for `close`.
      """
      self.close()


    def P(self, *args, **kwargs):
      self.log.P(*args, **kwargs)
      return


    def D(self, *args, **kwargs):
      self.log.D(*args, **kwargs)
      return


    def temporary_attach(self, on_data=None, on_notification=None):
      """
      Attach a temporary callback to the instance.

      Parameters
      ----------
      on_data : Callable[[Pipeline, str, str, dict], None], optional
          Callback that handles messages received from this instance. As arguments, it has a reference to this Pipeline object, along with the payload itself.
          Defaults to None.
      on_notification : Callable[[Pipeline, dict], None], optional
          Callback that handles notifications received from this instance. As arguments, it has a reference to this Pipeline object, along with the payload itself.
          Defaults to None.

      Returns
      -------
      object
          The attachment id of the callback
      """
      attachment = object()
      if on_data:
        self._add_temporary_on_data_callback(attachment, on_data)
      if on_notification:
        self._add_temporary_on_notification_callback(attachment, on_notification)

      return attachment


    def temporary_detach(self, attachment):
      """
      Detach a temporary callback from the instance.

      Parameters
      ----------
      attachment : object
          The attachment id of the callback
      """
      self._remove_temporary_on_data_callback(attachment)
      self._remove_temporary_on_notification_callback(attachment)
      return

   
    def convert_to_specialized_class(self, specialized_class):
      """
      Convert the object to a specialized class.
      A specialized class is a class that inherits from the Instance class and 
      provides additional methods for ease of use.
      """
      self.__class__ = specialized_class
      return self


    def send_instance_command_and_wait_for_response_payload(self, command, payload=None, command_params=None, timeout_command=10, timeout_response_payload=3, response_params_key="COMMAND_PARAMS"):
      """
      Send a command to the instance and wait for the response payload.

      Parameters
      ----------
      command : str | dict
          The command to send
      payload : dict, optional
          The payload of the command, by default {}
      command_params : dict, optional
          The parameters of the command, by default {}
      timeout : int, optional
          The timeout for the transaction, by default 10

      Returns
      -------
      dict: dict | None
          The payload received from the instance, or None if the command failed or if the payload was not received
      """
      result_payload = None
      uid = self.log.get_uid()

      def wait_payload_on_data(pipeline, data):
        nonlocal result_payload
        if response_params_key in data and data[response_params_key].get("SDK_REQUEST") == uid:
          result_payload = data
        return

      attachment = self.temporary_attach(on_data=wait_payload_on_data)

      if payload is None:
        payload = {}
      payload["SDK_REQUEST"] = uid

      self.send_instance_command(
        command=command,
        payload=payload,
        command_params=command_params,
        wait_confirmation=True,
        timeout=timeout_command,
      )

      start_time = time()
      while time() - start_time < timeout_response_payload and result_payload is None:
        sleep(0.1)

      self.temporary_detach(attachment)

      return result_payload

  def get_status(self):
    """
    Get the status of the instance.
    
    Returns
    -------
    dict
        The status of the instance with keys from `PLUGIN_INFO` class constants
                
    Example:
    --------
    ```json
    {
      "CURRENT_EXEC_ITERATION": 2147088,
      "CURRENT_PROCESS_ITERATION": 0,
      "EXEC_TIMESTAMP": "2025-02-28 07:06:40.612999",
      "FIRST_ERROR_TIME": null,
      "FREQUENCY": null,
      "INFO": null,
      "INIT_TIMESTAMP": "2025-02-27 10:24:56.622480",
      "INSTANCE_ID": "RECE01_default",
      "LAST_CONFIG_TIMESTAMP": "2025-02-27 10:24:56.622340",
      "LAST_ERROR_TIME": null,
      "LAST_PAYLOAD_TIME": "2025-02-27 10:24:56",
      "OUTSIDE_WORKING_HOURS": false,
      "PROCESS_DELAY": 1,
      "SIGNATURE": "REST_CUSTOM_EXEC_01",
      "STREAM_ID": "admin_pipeline",
      "TOTAL_PAYLOAD_COUNT": 1
    }
    ```    
    """
    result = {} if self.last_known_status is None else self.last_known_status
    if self.last_known_status is None:
      self.Pd(f'Instance <{self.instance_id}> has no status yet')
    return result
