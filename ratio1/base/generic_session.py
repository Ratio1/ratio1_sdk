"""

TODO: 
  - config precedence when starting a session - env vs manually provided data
  - add support for remaining commands from EE


"""

import json
import os
import re
import traceback
import numpy as np
import pandas as pd

from collections import deque, OrderedDict, defaultdict
from copy import deepcopy
from datetime import datetime as dt
from ipaddress import IPv6Address
from threading import Lock, Thread
from time import sleep
from time import time as tm

from ..base_decentra_object import BaseDecentrAIObject
from ..bc import DefaultBlockEngine, _DotDict, EE_VPN_IMPL
from ..const import (
  COMMANDS, ENVIRONMENT, HB, PAYLOAD_DATA, STATUS_TYPE, 
  PLUGIN_SIGNATURES, DEFAULT_PIPELINES,
  BLOCKCHAIN_CONFIG, SESSION_CT, NET_CONFIG,
)
from ..const import comms as comm_ct
from ..const.apps import RUNNER_APP_CONTROLS
from ..const.environment import MQTT_ENV_FIELDS, MQTT_ENV_KEYS, SESSION_FILE_PRIVATE_KEYS
from ..const import DEEPLOY_CT
from ..io_formatter import IOFormatterWrapper
from ..comm.heartbeat_observation import (
  HEARTBEAT_MODE_FULL_NETWORK,
  HEARTBEAT_MODE_SELECTED_NODES,
  HEARTBEAT_MODE_SUMMARY_DISCOVERY,
  HeartbeatObservationConfig,
  HeartbeatObservationMonitor,
  HeartbeatObservationPolicy,
)
from ..comm.message_buffer import ObservableMessageBuffer
from ..comm.mqtt_diagnostics import format_mqtt_endpoint
from ..logging import Logger
from ..utils import load_dotenv
from ..utils.resources import pipeline_allocations, resource_cpu_cores, resource_size_gib
from ._callback_dispatch import _CALLBACK_FAILURE_STAGE, _invoke_application_callback, _mark_callback_failure_stage
from ._runner_security import authored_runner_app_controls
from .payload import Payload
from .pipeline import Pipeline
from .webapp_pipeline import WebappPipeline
from .transaction import Transaction
from ..utils.config import (
  load_user_defined_config, get_user_config_file, get_user_folder, 
  seconds_to_short_format, log_with_color, set_client_alias,
  EE_SDK_ALIAS_ENV_KEY, EE_SDK_ALIAS_DEFAULT
)
from ..code_cheker.base import BaseCodeChecker

import requests
import json
import time
from ..bc import DefaultBlockEngine
from ..const.base import BCct
# from ..default.instance import PLUGIN_TYPES # circular import



SDK_NETCONFIG_REQUEST_DELAY = 300
SHOW_PENDING_THRESHOLD = 3600

_MQTT_BROKER_ID = (comm_ct.HOST, comm_ct.USER, comm_ct.PORT)
_MQTT_DEFAULT_PORT = 8883



class GenericSession(BaseDecentrAIObject):
  """
  A Session is a connection to a communication server which provides the channel to interact with nodes from the ratio1 Edge Protocol network.
  A Session manages `Pipelines` and handles all messages received from the communication server.
  The Session handles all callbacks that are user-defined and passed as arguments in the API calls.
  """
  
  START_TIMEOUT = 30
  
  
  default_config = {
      "CONFIG_CHANNEL": {
          "TOPIC": "{}/{}/config"
      },
      "CTRL_CHANNEL": {
          "TOPIC": "{}/ctrl",
          "TARGETED_TOPIC": "{}/ctrl/{}",
          "SUBSCRIBE_TARGETED": False,
      },
      "NOTIF_CHANNEL": {
          "TOPIC": "{}/notif"
      },
      "PAYLOADS_CHANNEL": {
          "TOPIC": "{}/payloads",
          "TARGETED_TOPIC": "{}/{}/payloads"
      },
      "QOS": 0,
      "CERT_PATH": None,
      "DISABLE_ADDRESSED_PAYLOAD_SUBS": False,
      "SUBTOPIC": "address",  # or "alias"
  }

  @staticmethod
  def _normalize_callback_queue_size(value):
    """Normalize a positive callback queue size from config-style input.

    Parameters
    ----------
    value : int or str
      Positive integer or its decimal string representation.

    Returns
    -------
    int
      Validated positive queue capacity.

    Raises
    ------
    ValueError
      If the value is boolean, non-integral, zero, or negative.
    """
    if isinstance(value, bool):
      raise ValueError("callback_queue_size must be a positive integer")
    try:
      normalized = int(value)
    except (TypeError, ValueError, OverflowError) as exc:
      raise ValueError(
        "callback_queue_size must be a positive integer"
      ) from exc
    if normalized <= 0 or str(value).strip() != str(normalized):
      raise ValueError("callback_queue_size must be a positive integer")
    return normalized


  def __init__(
              self, *,
              host=None,
              port=None,
              user=None,
              pwd=None,
              secured=None,
              subtopic=None,
              name=None,
              encrypt_comms=True,
              config={},
              filter_workers=None,
              log: Logger = None,
              on_payload=None,
              on_notification=None,
              on_heartbeat=None,
              debug_silent=True,
              debug=1,      # TODO: debug or verbosity - fix this
              verbosity=1,
              silent=False,
              dotenv_path=None,
              show_commands=False,
              blockchain_config=BLOCKCHAIN_CONFIG,
              bc_engine=None,
              formatter_plugins_locations=['plugins.io_formatters'],
              root_topic="naeural",
              local_cache_base_folder=None,
              local_cache_app_folder='_local_cache',
              use_home_folder=True,
              eth_enabled=True,
              auto_configuration=True,
              run_dauth=True,
              debug_env=False,     
              evm_network=None,         
              heartbeat_observation_mode=None,
              heartbeat_observation_nodes=None,
              heartbeat_summary_publishers=None,
              heartbeat_observation_max_age_seconds=None,
              heartbeat_observation_future_skew_seconds=None,
              heartbeat_observation_timeout_seconds=None,
              callback_queue_size=None,
              **kwargs
            ) -> None:
    """
    A Session is a connection to a communication server which provides the channel to interact with nodes from the ratio1 Edge Protocol network.
    A Session manages `Pipelines` and handles all messages received from the communication server.
    The Session handles all callbacks that are user-defined and passed as arguments in the API calls.

    Parameters
    ----------
    host : str, optional
        The hostname of the server. If None, it will be retrieved from the environment variable AIXP_HOSTNAME
        
    port : int, optional
        The port. If None, it will be retrieved from the environment variable AIXP_PORT
        
    user : str, optional
        The user name. If None, it will be retrieved from the environment variable AIXP_USERNAME
        
    pwd : str, optional
        The password. If None, it will be retrieved from the environment variable AIXP_PASSWORD
        
    secured: bool, optional
        True if connection is secured, by default None
        
    name : str, optional
        The name of this connection, used to identify owned pipelines on a specific ratio1 Edge Protocol edge node.
        The name will be used as `INITIATOR_ID` and `SESSION_ID` when communicating with ratio1 Edge Protocol edge nodes, by default 'pySDK'
        
    config : dict, optional
        Configures the names of the channels this session will connect to.
        If using a Mqtt server, these channels are in fact topics.
        Modify this if you are absolutely certain of what you are doing.
        By default {}
        
    filter_workers: list, optional
        If set, process the messages that come only from the nodes from this list.
        Defaults to None. Filtering happens after broker delivery and therefore
        does not reduce MQTT traffic; use ``selected_nodes`` observation mode
        when broker-side heartbeat reduction is required.

    heartbeat_observation_mode : str, optional
        Heartbeat delivery mode. Supported values are ``full_network``,
        ``selected_nodes``, and ``summary_discovery``. Omission preserves the
        existing ``full_network`` behavior.

    heartbeat_observation_nodes : iterable of str, optional
        Full Ratio1 addresses to observe when ``heartbeat_observation_mode`` is
        ``selected_nodes``. The runtime must mirror its signed heartbeat to the
        exact addressed CTRL topic.

    heartbeat_summary_publishers : iterable of str, optional
        Full Ratio1 addresses trusted to publish signed ``NET_MON_01`` payloads
        when ``heartbeat_observation_mode`` is ``summary_discovery``.

    heartbeat_observation_max_age_seconds : float, optional
        Maximum accepted signed heartbeat or summary age. Defaults to 120
        seconds.

    heartbeat_observation_future_skew_seconds : float, optional
        Maximum accepted future clock skew for signed observations. Defaults to
        10 seconds.

    heartbeat_observation_timeout_seconds : float, optional
        Time without a valid reduced-mode observation before status becomes
        degraded. Defaults to 30 seconds.

    callback_queue_size : int, optional
        Capacity of each payload, notification, and heartbeat callback queue.
        Full queues reject the newest message and expose that outcome through
        ``get_callback_queue_status()``. Defaults to 10,000 entries.
        
    show_commands : bool
        If True, will print the commands that are being sent to the ratio1 Edge Protocol edge nodes.
        Defaults to False
        
    log : Logger, optional
        A logger object which implements basic logging functionality and some other utils stuff. Can be ignored for now.
        In the future, the documentation for the Logger base class will be available and developers will be able to use
        custom-made Loggers.
        
    on_payload : Callable[[Session, str, str, str, str, dict], None], optional
        Callback that handles all payloads received from this network.
        As arguments, it has a reference to this Session object, the node name, the pipeline, signature and instance, and the payload.
        This callback acts as a default payload processor and will be called even if for a given instance
        the user has defined a specific callback.
        
    on_notification : Callable[[Session, str, dict], None], optional
        Callback that handles notifications received from this network.
        As arguments, it has a reference to this Session object, the node name and the notification payload.
        This callback acts as a default payload processor and will be called even if for a given instance
        the user has defined a specific callback.
        This callback will be called when there are notifications related to the node itself, e.g. when the node runs
        low on memory.
        Defaults to None.
        
    on_heartbeat : Callable[[Session, str, dict], None], optional
        Callback that handles heartbeats received from this network.
        As arguments, it has a reference to this Session object, the node name and the heartbeat payload.
        Defaults to None.
        
    debug_silent : bool, optional 
        This flag will disable debug logs, set to 'False` for a more verbose log, by default True
        Observation: Obsolete, will be removed
        
    debug : bool or int, optional
        This flag will enable debug logs, set to 'True` or 2 for a more verbose log, by default 1
        - 0 or False will disable debug logs
        - 1 will enable level 1
        - 2 will enable full debug
        
        
        
    silent : bool, optional
        This flag will disable all logs, set to 'False` for a more verbose log, by default False
        The logs will still be recored in the log file even if this flag is set to True.
        
    dotenv_path : str, optional
        Path to the .env file, by default None. If None, the path will be searched in the current working directory and in the directories of the files from the call stack.
    root_topic : str, optional
        This is the root of the topics used by the SDK. It is used to create the topics for the communication channels.
        Defaults to "ratio1"
        
    auto_configuration : bool, optional
        If True, the SDK will attempt to complete the dauth process automatically.
        Defaults to True.

    run_dauth : bool, optional
        If True, the SDK will run the dAuth process.
        Defaults to True. Will be set to true if auto_configuration is enabled.

    use_home_folder : bool, optional
        If True, the SDK will use the home folder as the base folder for the local cache.
        NOTE: if you need to use development style ./_local_cache, set this to False.
    """
    
    # TODO: clarify verbosity vs debug
    
    debug = debug or not debug_silent
    if isinstance(debug, bool):
      debug = 2 if debug else 0
      
    if verbosity > 1 and debug <=1:
      debug = 2
    
    self.__debug = int(debug) > 0
    self._verbosity = verbosity
    
    if self.__debug:
      if not silent:
        log_with_color(f"Debug mode enabled: {debug=}, {verbosity=}", color='y')
    
    ### END verbosity fix needed
    
    self.__debug_env = debug_env
    
    self.__at_least_one_node_peered = False
    self.__at_least_a_netmon_received = False
    
    # TODO: maybe read config from file?
    self._config = {**deepcopy(self.default_config), **deepcopy(config)}
    self.__config_fields = frozenset(config)  # Distinguish an explicit subtopic from the SDK default.

    self._heartbeat_observation_config = HeartbeatObservationConfig.from_sources(
      self._config,
      mode=heartbeat_observation_mode,
      nodes=heartbeat_observation_nodes,
      summary_publishers=heartbeat_summary_publishers,
      max_age_seconds=heartbeat_observation_max_age_seconds,
      future_skew_seconds=heartbeat_observation_future_skew_seconds,
      observation_timeout_seconds=heartbeat_observation_timeout_seconds,
    )
    configured_queue_size = self._config.get("CALLBACK_QUEUE_SIZE", 10000)
    if callback_queue_size is not None:
      configured_queue_size = callback_queue_size
    self._callback_queue_size = self._normalize_callback_queue_size(
      configured_queue_size
    )
    self._callback_outcomes_lock = Lock()
    self._callback_outcomes = {
      channel: {"processed": 0, "processing_failed": 0}
      for channel in ["payload", "notification", "heartbeat"]
    }
    self._heartbeat_observation_policy = None
    self._heartbeat_observation_monitor = None
    
    
    
    self.comms_root_topic = root_topic
    
    self.__auto_configuration = auto_configuration
    self.__run_dauth = run_dauth or auto_configuration

    self.log = log
          
    
    self.name = name
    self.silent = silent

    self._eth_enabled = eth_enabled

    self.encrypt_comms = encrypt_comms
    
    self._netmon_second_bins = [0] * 60 # this is used to track the second bins of the netmon messages received
    # this is used to track the elapsed time between netmon messages received from each oracle
    self._netmon_elapsed_by_oracle = defaultdict(lambda: deque(maxlen=100)) 

    self._dct_online_nodes_pipelines: dict[str, Pipeline] = {}
    self._dct_online_nodes_last_heartbeat: dict[str, dict] = {}
    self._dct_node_whitelist: dict[str, list] = {}
    self._dct_can_send_to_node: dict[str, bool] = {}
    self._dct_node_last_seen_time = {} # key is node address
    self.__dct_node_address_to_alias = {}
    self.__dct_node_eth_addr_to_node_addr = {}
    self.__selected_evm_network = evm_network

    self._dct_netconfig_pipelines_requests = {}
    
    self.online_timeout = 60
    self.filter_workers = filter_workers
    self.__show_commands = show_commands
    
    # this is used to store data received from net-mon instances
    self.__current_network_statuses = {} 

    self.__pwd = pwd if pwd is not None else kwargs.get('password', kwargs.get('pass'))  # Preserve an explicit blank.
    self.__user = user if user is not None else kwargs.get('username')  # Validate the selected account during startup.
    self.__host = host if host is not None else kwargs.get('hostname')  # Validate the selected destination during startup.
    self.__port = port
    self.__secured = secured
    self.__subtopic = subtopic


    self.custom_on_payload = on_payload
    self.custom_on_heartbeat = on_heartbeat
    self.custom_on_notification = on_notification

    self.own_pipelines = []

    self.__running_callback_threads = False
    self.__running_main_loop_thread = False
    self.__closed_everything = False
    self.__closing = False

    self.__formatter_plugins_locations = formatter_plugins_locations

    self.__blockchain_config = blockchain_config
    
    self.__dotenv_path = dotenv_path
    
    self.__bc_engine : DefaultBlockEngine = bc_engine
    self.bc_engine : DefaultBlockEngine = None 
    
    

    self.__open_transactions: list[Transaction] = []
    self.__open_transactions_lock = Lock()

    self.__create_user_callback_threads()
    
    if local_cache_app_folder is None:
      local_cache_app_folder = '_local_cache'
    #

    if os.path.exists(os.path.join(".", local_cache_app_folder)) and local_cache_base_folder is None:
      local_cache_base_folder = '.'
    # end if
    
    if local_cache_base_folder is None or use_home_folder:
      # use_home_folder allows us to use the home folder as the base folder
      local_cache_base_folder = str(get_user_folder())
    # end if

    ## 1st config step before anything else - we prepare config via ~/.ratio1/config or .env
    self.__load_user_config(dotenv_path=self.__dotenv_path)
    
      
    super(GenericSession, self).__init__(
      log=log, 
      DEBUG=int(debug) > 1, 
      create_logger=True,
      silent=self.silent,
      local_cache_base_folder=local_cache_base_folder,
      local_cache_app_folder=local_cache_app_folder,
    )
    return
  
  def Pd(self, *args, verbosity=1, **kwargs):
    if self.__debug and verbosity <= self._verbosity:
      kwargs["color"] = 'd' if kwargs.get("color") != 'r' else 'r'
      kwargs['forced_debug'] = True
      self.D(*args, **kwargs)
    return
  

  def startup(self):        
    """
    Start the session runtime and finalize the communication configuration.

    Notes
    -----
    This method starts the blockchain engine, applies root-topic templating to
    both broadcast and targeted topic definitions, and then fills any remaining
    communication settings from arguments, environment variables, or defaults.
    The selected broker's trust is resolved before any MQTT connection starts.

    Returns
    -------
    None
    """

    # TODO: needs refactoring - suboptimal design
    # start the blockchain engine assuming config is already set
    self.P("Starting blockchain engine...")
    self.__start_blockchain(
      self.__bc_engine, self.__blockchain_config, 
      user_config=self.__user_config_loaded,
    )
    self.P("Blockchain engine started.")
    
    
    # Broker settings were captured when the session loaded its configuration.
    str_topic = os.getenv(ENVIRONMENT.EE_ROOT_TOPIC_ENV_KEY, self.comms_root_topic)
    broker_grants = None
    if self.__run_dauth:
      self.P("Requesting dAuth data...")
      # this next call will attempt to complete the dauth process
      dct_env = self.bc_engine.dauth_autocomplete(
        dauth_endp=None, # get from consts or env
        add_env=self.__auto_configuration,
        private_credentials=True,  # Stock sessions consume only their own verified broker credential.
        deferred_env_keys=MQTT_ENV_KEYS,  # A later session must not inherit this broker's profile.
        debug=False,
        sender_alias=self.name
      )
      # end bc_engine
      self.P("dAuth process ended.")
      if self.__auto_configuration and dct_env:
        # A concurrent session may have installed a different operating environment.
        if ENVIRONMENT.EE_ROOT_TOPIC_ENV_KEY in dct_env:
          topic = dct_env[ENVIRONMENT.EE_ROOT_TOPIC_ENV_KEY]
          str_topic = topic if isinstance(topic, str) else json.dumps(topic)  # Match environment encoding.
        if getattr(self.bc_engine, "dauth_revoked_by", None) is None:
          broker_grants = dct_env  # A signed revocation cannot establish a broker profile.
    else:
      self.P("Skipping dAuth process.")
    # END TODO
    
    
    if str_topic != self.comms_root_topic:
      self.P("Using a configured MQTT root topic", color='y')
      self.comms_root_topic = str_topic

    if self.comms_root_topic is not None:
      for key in self._config.keys():
        if isinstance(self._config[key], dict):
          for topic_key in ["TOPIC", "TARGETED_TOPIC"]:
            topic_value = self._config[key].get(topic_key)
            if isinstance(topic_value, str) and topic_value.startswith("{}"):
              nr_empty = topic_value.count("{}")
              self._config[key][topic_key] = topic_value.format(self.comms_root_topic, *(["{}"] * (nr_empty - 1)))
    # end if root_topic

    self.__apply_dauth_broker(broker_grants)
    self.__apply_session_comm_options()

    self.formatter_wrapper = IOFormatterWrapper(
      self.log, plugin_search_locations=self.__formatter_plugins_locations
    )
    self._heartbeat_observation_policy = HeartbeatObservationPolicy(
      config=self._heartbeat_observation_config,
      verifier=self.bc_engine,
      decompress_text=self.log.decompress_text,
    )
    self._heartbeat_observation_monitor = HeartbeatObservationMonitor(
      config=self._heartbeat_observation_config,
    )
    
    security = 'TLS' if self._config[comm_ct.SECURED] else 'plaintext'
    endpoint = format_mqtt_endpoint(
      self._config[comm_ct.HOST], self._config[comm_ct.PORT],
      user=self._config.get(comm_ct.USER), password=self._config.get(comm_ct.PASS),
    )
    endpoint_detail = f" ({endpoint})" if endpoint is not None else ""
    self.P(f"Configured MQTT transport security: {security}{endpoint_detail}", color='y')
    refresh_topics = getattr(self, "_refresh_heartbeat_subscription_topics", None)
    if callable(refresh_topics):
      refresh_topics()
    self._connect()

    msg = "Created communication session"
    msg += f"\n - SDK:     {self.log.version}"
    msg += f"\n - Address: {self.bc_engine.address}"
    msg += f"\n - ETH:     {self.bc_engine.eth_address}"
    msg += f"\n - Network: {self.bc_engine.evm_network}"
    if endpoint is not None:
      msg += f"\n - Server:  {endpoint}"  # The configured primary may differ from a channel's selected broker.
    msg += f"\n - Security: {security}"
    msg += f"\n - Encrypt: {'YES' if self.encrypt_comms else 'NO'}"
    self.P(msg, color='g')
    
    if not self.encrypt_comms:
      self.P(
        "Warning: Emitted messages will not be encrypted.\n"
        "This is not recommended for production environments.\n"
        "\n"
        "Please set `encrypt_comms` to `True` when creating the `Session` object.",
        color='r',
        verbosity=1,
        boxed=True,
        box_char='*',
      )

    self.__start_main_loop_thread()
    super(GenericSession, self).startup()


  def _shorten_addr(self, addr: str, prefix_size=11, sufix_size=4) -> str:
    if not isinstance(addr, str) or len(addr) < 15 or '...' in addr:
      return addr
    return addr[:prefix_size] + '...' + addr[-sufix_size:]

  def set_heartbeat_observation(self, **kwargs):
    """Reject attempts to mutate the observation contract of a live session.

    Parameters
    ----------
    **kwargs : dict
      Requested replacement settings, accepted only for a future API version.

    Raises
    ------
    RuntimeError
      Always. The first release requires callers to recreate the session so
      subscription and authentication generations remain deterministic.
    """
    raise RuntimeError(
      "Heartbeat observation configuration is immutable; create a new session"
    )

  def get_callback_queue_status(self):
    """Return bounded callback admission and processing outcomes.

    Returns
    -------
    dict
      Per-channel queue snapshots augmented with ``processed`` and
      ``processing_failed`` counters.
    """
    buffers = {
      "payload": self._payload_messages,
      "notification": self._notif_messages,
      "heartbeat": self._hb_messages,
    }
    with self._callback_outcomes_lock:
      outcomes = deepcopy(self._callback_outcomes)
    result = {}
    for channel, message_buffer in buffers.items():
      result[channel] = message_buffer.snapshot().to_dict()
      result[channel].update(outcomes[channel])
    return result

  def get_heartbeat_observation_status(self):
    """Return mode readiness, trust outcomes, and queue provenance.

    Returns
    -------
    dict
      Observation monitor state plus authentication, subscription, and local
      admission counters.
    """
    monitor = getattr(self, "_heartbeat_observation_monitor", None)
    if monitor is None:
      return {
        "mode": HEARTBEAT_MODE_FULL_NETWORK,
        "state": "initializing",
        "reason": None,
      }
    status = monitor.snapshot()
    policy = getattr(self, "_heartbeat_observation_policy", None)
    status["authorization"] = policy.snapshot() if policy is not None else {}
    status["callback_queues"] = self.get_callback_queue_status()
    heartbeat_communicator = getattr(self, "_heartbeats_communicator", None)
    if heartbeat_communicator is not None:
      status["subscription"] = heartbeat_communicator.get_subscription_status()
      status["transport_dropped_messages"] = (
        heartbeat_communicator.nr_dropped_messages
      )
      status["transport_stale_messages"] = (
        heartbeat_communicator.nr_stale_messages
      )
    return status


  # Message callbacks
  if True:
    def __create_user_callback_threads(self):
      """Create one bounded FIFO and consumer thread per callback channel.

      Returns
      -------
      None
      """
      capacity = getattr(self, "_callback_queue_size", 10000)
      if not hasattr(self, "_callback_outcomes_lock"):
        self._callback_outcomes_lock = Lock()
      if not hasattr(self, "_callback_outcomes"):
        self._callback_outcomes = {
          channel: {"processed": 0, "processing_failed": 0}
          for channel in ["payload", "notification", "heartbeat"]
        }

      self._payload_messages = ObservableMessageBuffer(capacity=capacity)
      self._payload_thread = Thread(
        target=self.__handle_messages,
        args=(self._payload_messages, self.__on_payload, "payload"),
        daemon=True
      )

      self._notif_messages = ObservableMessageBuffer(capacity=capacity)
      self._notif_thread = Thread(
        target=self.__handle_messages,
        args=(self._notif_messages, self.__on_notification, "notification"),
        daemon=True
      )

      self._hb_messages = ObservableMessageBuffer(capacity=capacity)
      self._hb_thread = Thread(
        target=self.__handle_messages,
        args=(self._hb_messages, self.__on_heartbeat, "heartbeat"),
        daemon=True
      )

      self.__running_callback_threads = True
      self._hb_thread.start()
      self._notif_thread.start()
      self._payload_thread.start()
      return

    def __parse_message(self, dict_msg: dict):
      """
      Decode the payload with the selected formatter after any decryption.

      Parameters
      ----------
      dict_msg : dict
        Parsed inbound envelope.

      Returns
      -------
      dict or None
        Decoded message or no message when decryption or formatting fails.

      Examples
      --------
      >>> session._GenericSession__parse_message({'EE_FORMATTER': 'raw'})  # doctest: +SKIP
      """
      # check if payload is encrypted
      if dict_msg.get(PAYLOAD_DATA.EE_IS_ENCRYPTED, False):
        destination = dict_msg.get(PAYLOAD_DATA.EE_DESTINATION, [])
        if not isinstance(destination, list):
          destination = [destination]
        if self.bc_engine.contains_current_address(destination):

          encrypted_data = dict_msg.get(PAYLOAD_DATA.EE_ENCRYPTED_DATA, None)
          sender_addr = dict_msg.get(comm_ct.COMM_SEND_MESSAGE.K_SENDER_ADDR, None)

          str_data = self.bc_engine.decrypt(encrypted_data, sender_addr)

          if str_data is None:
            self.D("Cannot decrypt message, dropping..\n{}".format(str_data), verbosity=2)
            return None

          try:
            dict_data = json.loads(str_data)
          except Exception:
            self.P("Could not decode the decrypted message", color='r', verbosity=1)
            return None

          dict_msg = {**dict_data, **dict_msg}
          dict_msg.pop(PAYLOAD_DATA.EE_ENCRYPTED_DATA, None)
        else:
          self.D("Message is encrypted for another address.", verbosity=2)
        # endif message for us
      # end if encrypted

      formatter = self.formatter_wrapper \
          .get_required_formatter_from_payload(dict_msg)
      if formatter is not None:
        return formatter.decode_output(dict_msg)
      else:
        return None

    def __on_message_default_callback(
        self,
        message,
        message_callback,
        source=None,
      ) -> bool:
      """
      Dispatch an inbound message after envelope, policy and formatter checks.

      Parameters
      ----------
      message : str
          The message received from the communication server
      message_callback : Callable[[dict, str, str, str, str], None]
          The callback that will handle the message.
      source : str, optional
          Callback channel used to select the reduced-mode trust boundary.

      Returns
      -------
      bool
          Whether dispatch invoked a channel handler that completed without
          explicitly declining the message.

      Examples
      --------
      >>> session._GenericSession__on_message_default_callback('invalid JSON', print)  # doctest: +SKIP
      False
      """
      dict_msg_parsed, dict_msg = None, None
      try: 
        dict_msg = json.loads(message)
      except json.JSONDecodeError:
        self.D("Failed to decode inbound JSON message", verbosity=2)
        return False
      except Exception:
        _mark_callback_failure_stage('decode')
        raise

      observation_config = getattr(self, "_heartbeat_observation_config", None)
      observation_policy = getattr(self, "_heartbeat_observation_policy", None)
      verified_sender = None
      trusted_summary = False
      if (
        observation_config is not None
        and observation_policy is not None
        and source == "heartbeat"
        and observation_config.mode == HEARTBEAT_MODE_SELECTED_NODES
      ):
        decision = observation_policy.authorize_heartbeat(message)
        if not decision.accepted:
          return False
        verified_sender = decision.sender
      elif (
        observation_config is not None
        and observation_policy is not None
        and source == "payload"
        and observation_config.mode == HEARTBEAT_MODE_SUMMARY_DISCOVERY
      ):
        raw_path = dict_msg.get(PAYLOAD_DATA.EE_PAYLOAD_PATH, [None] * 4)
        is_netmon = (
          isinstance(raw_path, (list, tuple))
          and len(raw_path) >= 3
          and str(raw_path[1]).lower() == DEFAULT_PIPELINES.ADMIN_PIPELINE.lower()
          and str(raw_path[2]).upper() == PLUGIN_SIGNATURES.NET_MON_01.upper()
        )
        if is_netmon:
          decision = observation_policy.authorize_summary(message)
          if not decision.accepted:
            return False
          verified_sender = decision.sender
          trusted_summary = True

      # parse the message
      try:
        dict_msg_parsed = self.__parse_message(dict_msg)
      except Exception:
        _mark_callback_failure_stage('decode')
        raise
      if dict_msg_parsed is None:
        return False

      try:
        msg_path = dict_msg.get(PAYLOAD_DATA.EE_PAYLOAD_PATH, [None] * 4)
        # TODO: in the future, the EE_PAYLOAD_PATH will have the address, not the id
        msg_node_id, msg_pipeline, msg_signature, msg_instance = msg_path
        msg_node_addr = verified_sender or dict_msg.get(PAYLOAD_DATA.EE_SENDER, None)
      except:
        self.D("Inbound message has an invalid payload path", verbosity=2)
        return False

      if trusted_summary:
        handled = message_callback(
          dict_msg_parsed,
          msg_node_addr,
          msg_pipeline,
          msg_signature,
          msg_instance,
          trusted_summary=True,
        )
      elif source == "heartbeat" and verified_sender is not None:
        handled = message_callback(
          dict_msg_parsed,
          msg_node_addr,
          msg_pipeline,
          msg_signature,
          msg_instance,
          verified_sender=verified_sender,
        )
      else:
        handled = message_callback(
          dict_msg_parsed,
          msg_node_addr,
          msg_pipeline,
          msg_signature,
          msg_instance,
        )
      return handled is not False  # Internal handlers can explicitly decline dispatch.

    def __handle_messages(self, message_queue, message_callback, source):
      """
      Handle messages from the communication server.
      This method is called in a separate thread.

      Parameters
      ----------
      message_queue : deque
          The queue of messages received from the communication server
      message_callback : Callable[[dict, str, str, str, str], None]
          The callback that will handle the message.
      source : str
          Stable callback-channel name used for policy and outcome accounting.

      Returns
      -------
      None

      Examples
      --------
      >>> session._GenericSession__handle_messages(queue, print, 'payload')  # doctest: +SKIP
      """
      while self.__running_callback_threads or len(message_queue) > 0:
        current_msg = message_queue.get(timeout=0.1)
        if current_msg is None:
          continue
        outcome = "processed"
        dispatched = False
        token = _CALLBACK_FAILURE_STAGE.set('dispatch')
        try:
          dispatched = self.__on_message_default_callback(
            current_msg,
            message_callback,
            source,
          )
        except Exception:
          outcome = "processing_failed"
          try:
            stage = _CALLBACK_FAILURE_STAGE.get()
            self.D(
              f"Failed to process {source} callback message (stage={stage})",
              verbosity=2,
            )
          except Exception:
            pass
        finally:
          _CALLBACK_FAILURE_STAGE.reset(token)  # Keep the stage local to this message and consumer.
        with self._callback_outcomes_lock:
          self._callback_outcomes[source][outcome] += 1
        if dispatched:
          self._record_transport_dispatch(source)  # Count returned handlers separately from dequeues.
      return

    def _record_transport_dispatch(self, source):
      """Expose completed channel dispatch to a transport subclass.

      Parameters
      ----------
      source : str
        Stable callback-channel name.

      Returns
      -------
      None

      Examples
      --------
      >>> session._record_transport_dispatch('heartbeat')  # doctest: +SKIP
      """
      return

    def __maybe_ignore_message(self, node_addr):
      """
      Check if the message should be ignored.
      A message should be ignored if the `filter_workers` attribute is set and the message comes from a node that is not in the list.

      Parameters
      ----------
      node_addr : str
          The address of the ratio1 Edge Protocol edge node that sent the message.

      Returns
      -------
      bool
          True if the message should be ignored, False otherwise.
      """
      return self.filter_workers is not None and node_addr not in self.filter_workers

    def __track_online_node(self, node_addr, node_id, node_eth_address=None):
      """
      Track the last time a node was seen online.

      Parameters
      ----------
      node_id : str
          The alias of the Ratio1 edge node that sent the message.
      node_addr : str
          The address of the Ratio1 edge node that sent the message.
      node_eth_address : str, optional
          The Ethereum address of the Ratio1 edge node that sent the message, by
      """
      self._dct_node_last_seen_time[node_addr] = tm()
      self.__dct_node_address_to_alias[node_addr] = node_id
      if node_eth_address is not None:
        self.__dct_node_eth_addr_to_node_addr[node_eth_address] = node_addr
      # endif node_eth address not provided - this is just for safety and it should not happen!
      return

    def __track_allowed_node_by_hb(self, node_addr, dict_msg):
      """
      Track if this session is allowed to send messages to node using hb data

      Parameters
      ----------
      node_addr : str
          The address of the ratio1 Edge Protocol edge node that sent the message.

      dict_msg : dict
          The message received from the communication server as a heartbeat of the object from netconfig
      """
      node_whitelist = dict_msg.get(HB.EE_WHITELIST, [])
      node_secured = dict_msg.get(HB.SECURED, False)
      
      client_is_allowed = self.bc_engine.contains_current_address(node_whitelist)

      self._dct_can_send_to_node[node_addr] = not node_secured or client_is_allowed or self.bc_engine.address == node_addr
      return

    def send_encrypted_payload(self, node_addr, payload, **kwargs):
      """
      TODO: move in BlockChainEngine
      Send an encrypted payload to a node.

      Parameters
      ----------
      node_addr : str or list
          The address or list of the edge node(s) that will receive the message.
          
      payload : dict
          The payload dict to be sent.
          
      **kwargs : dict
          Additional data to be sent to __prepare_message.
      """
      msg_to_send = self.__prepare_message(
        msg_data=payload,
        encrypt_message=True,
        destination=node_addr,
        **kwargs
      )
      self.bc_engine.sign(msg_to_send)
      recipient_count = 1 if isinstance(node_addr, str) else len(node_addr or [])
      self.P(f'Sending encrypted payload to {recipient_count} recipients', color='d')
      self._send_payload(msg_to_send)
      return

    def __request_pipelines_from_net_config_monitor(self, node_addr=None, force=False):
      """
      Request the pipelines for a node sending the payload to the 
      the net-config monitor plugin instance of that given node or nodes.
      
      
      Parameters
      ----------
      node_addr : str or list (optional)
          The address or list of the edge node(s) that sent the message.
          If None, the request will be sent to all nodes that are allowed to receive messages.
      force : bool, optional
          If `True`, bypass the passive refresh throttle and immediately request
          pipeline configurations from the selected nodes. Defaults to `False`.
          
      OBSERVATION: 
        This method should be called without node_addr(s) as it will get all the known peered nodes
        and request the pipelines from them. Formely, this method was called following a netmon message
        however, this was not the best approach as the netmon message might contain limited amount of
        peer information is some cases.

      """
      if node_addr is None:
        node_addr = [k for k, v in self._dct_can_send_to_node.items() if v]
      # end if
      assert node_addr is not None, "Node address cannot be None"
      payload = {
        NET_CONFIG.NET_CONFIG_DATA: {
          NET_CONFIG.OPERATION: NET_CONFIG.REQUEST_COMMAND,
          NET_CONFIG.DESTINATION: node_addr,
        }
      }
      additional_data = {
        PAYLOAD_DATA.EE_PAYLOAD_PATH: [self.bc_engine.address, DEFAULT_PIPELINES.ADMIN_PIPELINE, PLUGIN_SIGNATURES.NET_CONFIG_MONITOR, None]
      }
      if isinstance(node_addr, str):
        node_addr = [node_addr]
      
      # Explicit fetch paths such as `get apps` should bypass the background
      # throttle so they do not wait for the next passive refresh window.
      if not force:
        node_addr = [x for x in node_addr if self.__needs_netconfig_request(x)]
                  
      if len(node_addr) > 0:
        self.D(f"<NC> Sending a NetConfig request to {len(node_addr)} recipients")
        self.send_encrypted_payload(
          node_addr=node_addr, payload=payload,
          additional_data=additional_data
        )
        for node in node_addr:
          self._dct_netconfig_pipelines_requests[node] = tm()   
      # end if   
      return
    


    def __needs_netconfig_request(self, node_addr : str) -> bool:
      """
      Check if a net-config request is needed for a node.

      Parameters
      ----------
      node_addr : str
          The address of the edge node.

      Returns
      -------
      bool
          True if a net-config request is needed, False otherwise
      """
      last_requested_by_netmon = self._dct_netconfig_pipelines_requests.get(node_addr, 0)
      elapsed = tm() - last_requested_by_netmon
      needs_netconfig_request = elapsed > SDK_NETCONFIG_REQUEST_DELAY
      if needs_netconfig_request:
        self.D("<NC> A peer is due for a NetConfig refresh")
      else:
        self.D("<NC> A peer is within the NetConfig refresh interval")
      return needs_netconfig_request

    

    def __track_allowed_node_by_netmon(self, node_addr, dict_msg):
      """
      Track if this session is allowed to send messages to node using net-mon data

      Parameters
      ----------
      node_addr : str
          The address of the edge node that sent the message.

      dict_msg : dict
          The message received from the communication server as a heartbeat of the object from netconfig
      """
      needs_netconfig = False
      node_whitelist = dict_msg.get(PAYLOAD_DATA.NETMON_WHITELIST, [])
      node_secured = dict_msg.get(PAYLOAD_DATA.NETMON_NODE_SECURED, False)
      node_online = dict_msg.get(PAYLOAD_DATA.NETMON_STATUS_KEY) == PAYLOAD_DATA.NETMON_STATUS_ONLINE
      node_alias = dict_msg.get(PAYLOAD_DATA.NETMON_EEID, None)
      node_eth_address = dict_msg.get(PAYLOAD_DATA.NETMON_ETH_ADDRESS, None)
      
      if isinstance(node_whitelist, list) and len(node_whitelist) > 0:
        self._dct_node_whitelist[node_addr] = node_whitelist
      # end if whitelist present
      
      if node_online:
        self.__track_online_node(
          node_addr=node_addr,
          node_id=node_alias,
          node_eth_address=node_eth_address
        )
      
      client_is_allowed = self.bc_engine.contains_current_address(node_whitelist)
      can_send = not node_secured or client_is_allowed or self.bc_engine.address == node_addr      
      self._dct_can_send_to_node[node_addr] = can_send
      if can_send:
        if node_online:
          # only attempt to request pipelines if the node is online and if not recently requested
          needs_netconfig= self.__needs_netconfig_request(node_addr)
        else:
          self.D("<NC> Skipping NetConfig refresh for an offline peer")
      # endif node seen for the first time
      return needs_netconfig
    
    
    def __process_node_pipelines(
      self, 
      node_addr : str, 
      pipelines : list, 
      plugins_statuses : list
    ):
      """
      Given a list of pipeline configurations, create or update the pipelines for a node
      including the liveness of the plugins required for app monitoring      
      """
      new_pipelines = []
      if node_addr not in self._dct_online_nodes_pipelines:
        self._dct_online_nodes_pipelines[node_addr] = {}
      for config in pipelines:
        pipeline_name = config[PAYLOAD_DATA.NAME]
        pipeline: Pipeline = self._dct_online_nodes_pipelines[node_addr].get(
          pipeline_name, None
        )
        if pipeline is not None:
          pipeline._sync_configuration_with_remote(
            config={k.upper(): v for k, v in config.items()},
            plugins_statuses=plugins_statuses,
          )
        else:
          pipeline : Pipeline = self.__create_pipeline_from_config(
            node_addr=node_addr, config=config, plugins_statuses=plugins_statuses
          )
          self._dct_online_nodes_pipelines[node_addr][pipeline_name] = pipeline
          new_pipelines.append(pipeline)
      return new_pipelines

    def __on_heartbeat(
      self,
      dict_msg: dict,
      msg_node_addr,
      msg_pipeline,
      msg_signature,
      msg_instance,
      verified_sender=None,
    ):
      """
      Handle a heartbeat message received from the communication server.

      Parameters
      ----------
      dict_msg : dict
          The message received from the communication server

      msg_node_addr : str
          The address of the ratio1 Edge Protocol edge node that sent the message.

      msg_pipeline : str
          The name of the pipeline that sent the message.

      msg_signature : str
          The signature of the plugin that sent the message.

      msg_instance : str
          The name of the instance that sent the message.

      verified_sender : str, optional
          Authenticated selected-node sender whose observation can become ready
          after required internal heartbeat processing succeeds.
      """
      # extract relevant data from the message

      if dict_msg.get(HB.HEARTBEAT_VERSION) == HB.V2:
        str_data = self.log.decompress_text(dict_msg[HB.ENCODED_DATA])
        data = json.loads(str_data)
        dict_msg = {**dict_msg, **data}

      self._dct_online_nodes_last_heartbeat[msg_node_addr] = dict_msg

      msg_node_id = dict_msg[PAYLOAD_DATA.EE_ID]
      msg_node_eth_addr = dict_msg.get(PAYLOAD_DATA.EE_ETH_ADDR, None)
      # track the node based on heartbeat - a normal heartbeat means the node is online
      # however this can lead to long wait times for the first heartbeat for all nodes
      self.__track_online_node(
        node_addr=msg_node_addr,
        node_id=msg_node_id,
        node_eth_address=msg_node_eth_addr
      )

      msg_active_configs = dict_msg.get(HB.CONFIG_STREAMS)
      whitelist = dict_msg.get(HB.EE_WHITELIST, [])
      if isinstance(whitelist, list) and len(whitelist) > 0:
        self._dct_node_whitelist[msg_node_addr] = whitelist
      is_allowed = self.bc_engine.contains_current_address(whitelist)
      if msg_active_configs is None:
        msg_active_configs = []      
      # at this point we dont return if no active configs are present
      # as the protocol should NOT send a heartbeat with active configs to
      # the entire network, only to the interested parties via net-config
      self.D(
        f"<HB> Received heartbeat with {len(msg_active_configs)} pipelines "
        f"and {len(whitelist)} allowlist entries. Local address allowed: {bool(is_allowed)}",
        verbosity=2,
      )

      if len(msg_active_configs) > 0:
        # this is for legacy and custom implementation where heartbeats still contain
        # the pipeline configuration.
        received_plugins = dict_msg.get(HB.ACTIVE_PLUGINS, [])
        self.D(f'<HB> Processing {len(msg_active_configs)} advertised pipelines', color='y')
        new_pipeliens = self.__process_node_pipelines(
          node_addr=msg_node_addr, pipelines=msg_active_configs,
          plugins_statuses=received_plugins,
        )

      # TODO: move this call in `__on_message_default_callback`
      if self.__maybe_ignore_message(msg_node_addr):
        return

      # pass the heartbeat message to open transactions
      with self.__open_transactions_lock:
        open_transactions_copy = self.__open_transactions.copy()
      # end with
      for transaction in open_transactions_copy:
        transaction.handle_heartbeat(dict_msg)

      self.__track_allowed_node_by_hb(msg_node_addr, dict_msg)

      if (
        verified_sender is not None
        and getattr(self, "_heartbeat_observation_monitor", None) is not None
      ):
        self._heartbeat_observation_monitor.record_valid_observation(
          verified_sender,
          source="heartbeat",
        )

      # call the custom callback, if defined
      if self.custom_on_heartbeat is not None:
        _invoke_application_callback(self.custom_on_heartbeat, self, msg_node_addr, dict_msg)

      return

    def __on_notification(self, dict_msg: dict, msg_node_addr, msg_pipeline, msg_signature, msg_instance):
      """
      Handle a notification message received from the communication server.

      Parameters
      ----------
      dict_msg : dict
          The message received from the communication server
      msg_node_addr : str
          The address of the ratio1 Edge Protocol edge node that sent the message.
      msg_pipeline : str
          The name of the pipeline that sent the message.
      msg_signature : str
          The signature of the plugin that sent the message.
      msg_instance : str
          The name of the instance that sent the message.
      """
      # extract relevant data from the message
      notification_type = dict_msg.get(STATUS_TYPE.NOTIFICATION_TYPE)

      if self.__maybe_ignore_message(msg_node_addr):
        return False

      color = None if notification_type == STATUS_TYPE.STATUS_NORMAL else 'r'
      self.D("Received a notification", color=color, verbosity=2)

      # call the pipeline and instance defined callbacks
      for pipeline in self.own_pipelines:
        if msg_node_addr == pipeline.node_addr and msg_pipeline == pipeline.name:
          pipeline._on_notification(msg_signature, msg_instance, Payload(dict_msg))
          # since we found the pipeline, we can stop searching
          # because the pipelines have unique names
          break

      # pass the notification message to open transactions
      with self.__open_transactions_lock:
        open_transactions_copy = self.__open_transactions.copy()
      # end with
      for transaction in open_transactions_copy:
        transaction.handle_notification(dict_msg)
      # call the custom callback, if defined
      if self.custom_on_notification is not None:
        _invoke_application_callback(self.custom_on_notification, self, msg_node_addr, Payload(dict_msg))

      return
    
    
    def _netmon_check_oracles_cadence(self):
      """
      This methods checks the when the netmon messages were received in the minute "bins" to
      determine if the oracles are sending messages at the expected cadence.
      """
      msg = "Netmon second bins:\n{}".format(self._netmon_second_bins)
      for oracle_addr in self._netmon_elapsed_by_oracle:
        timestamps = self._netmon_elapsed_by_oracle[oracle_addr]
        if len(timestamps) > 2:
          elapsed = np.diff(timestamps)
          avg_elapsed = np.mean(elapsed)
          msg += f"\n - Oracle '{self.get_node_alias(oracle_addr)}' <{self._shorten_addr(oracle_addr)}> avg netmon interval: {avg_elapsed:.2f}s in {len(timestamps)} responses"
        else:
          msg += f"\n - Oracle '{self.get_node_alias(oracle_addr)}' <{self._shorten_addr(oracle_addr)}> responded 1 time, no average available"
      self.P(msg, color='y', verbosity=2)
      return
    
    
    def __maybe_process_net_mon(
      self, 
      dict_msg: dict,  
      msg_pipeline : str, 
      msg_signature : str,
      sender_addr: str,
    ):
      """Process a valid NetMon payload and report whether state was updated.

      Returns
      -------
      bool
          ``True`` only when a non-empty current-network map was committed.
      """
      processed = False
      REQUIRED_PIPELINE = DEFAULT_PIPELINES.ADMIN_PIPELINE
      REQUIRED_SIGNATURE = PLUGIN_SIGNATURES.NET_MON_01
      msg_pipeline = msg_pipeline.lower() if msg_pipeline is not None else None
      msg_signature = msg_signature.upper() if msg_signature is not None else None
      if msg_pipeline == REQUIRED_PIPELINE.lower() and msg_signature == REQUIRED_SIGNATURE.upper():
        # handle net mon message
        sender_addr = sender_addr or dict_msg.get(PAYLOAD_DATA.EE_SENDER, None)
        dict_msg = PAYLOAD_DATA.maybe_decode_netmon_payload(dict_msg, log=self.log)
        current_network = dict_msg.get(PAYLOAD_DATA.NETMON_CURRENT_NETWORK, {})        
        if current_network:
          # received valid netmon current network          
          if self._eth_enabled:
            dct_msg = PAYLOAD_DATA.maybe_convert_netmon_whitelist(dict_msg)
            current_network = dct_msg.get(PAYLOAD_DATA.NETMON_CURRENT_NETWORK, {})
          # end if eth enabled

          # first we record the second of the minute
          second_bin = self.log.second_of_minute()
          self._netmon_second_bins[second_bin] += 1
          self._netmon_elapsed_by_oracle[sender_addr].append(tm())
          
          self.__at_least_a_netmon_received = True
          self.__current_network_statuses[sender_addr] = current_network
          processed = True
          online_addresses = []
          all_addresses = []
          lst_netconfig_request = []
          self.D(f"<NM> Processing a network status summary with {len(current_network)} entries")
          for _ , node_data in current_network.items():
            needs_netconfig = False
            node_addr = node_data.get(PAYLOAD_DATA.NETMON_ADDRESS, None)
            all_addresses.append(node_addr)
            is_online = node_data.get(PAYLOAD_DATA.NETMON_STATUS_KEY) == PAYLOAD_DATA.NETMON_STATUS_ONLINE
            node_alias = node_data.get(PAYLOAD_DATA.NETMON_EEID, None)
            if is_online:
              # no need to call here __track_online_node as it is already called 
              # in below in __track_allowed_node_by_netmon
              online_addresses.append(node_addr)
            # end if is_online
            if node_addr is not None:
              needs_netconfig = self.__track_allowed_node_by_netmon(node_addr, node_data)
            # end if node_addr
            if needs_netconfig:
              lst_netconfig_request.append(node_addr)
          # end for each node in network map
          self.Pd(f"<NM> Network status summary reports {len(online_addresses)} of {len(all_addresses)} nodes online")
          first_request = len(self._dct_netconfig_pipelines_requests) == 0
          if len(lst_netconfig_request) > 0 or first_request:
            str_msg = "First request for" if first_request else "Requesting"
            msg = f"<NC> {str_msg} pipelines from at least {len(lst_netconfig_request)} nodes"
            if first_request:
              self.P(msg, color='y')
            else:
              self.Pd(msg, verbosity=2)            
            self.__request_pipelines_from_net_config_monitor()
          # end if needs netconfig
          nr_peers = sum(self._dct_can_send_to_node.values())
          if nr_peers > 0 and not self.__at_least_one_node_peered:                
            self.__at_least_one_node_peered = True
            self.P(
              f"<NM> Received a network status summary with {nr_peers} permitted peers",
              color='g'
            )
          # end for each node in network map
        # end if current_network is valid
      # end if NET_MON_01
      return processed

    def __maybe_process_net_config(
      self, 
      dict_msg: dict,  
      msg_pipeline : str, 
      msg_signature : str,
      sender_addr: str,
    ):
      # TODO: bleo if session is in debug mode then for each net-config show what pipelines have
      # been received
      REQUIRED_PIPELINE = DEFAULT_PIPELINES.ADMIN_PIPELINE
      REQUIRED_SIGNATURE = PLUGIN_SIGNATURES.NET_CONFIG_MONITOR
      if isinstance(msg_pipeline, str) and msg_pipeline.lower() == REQUIRED_PIPELINE.lower() and msg_signature.upper() == REQUIRED_SIGNATURE.upper():
        # extract data
        sender_addr = dict_msg.get(PAYLOAD_DATA.EE_SENDER, None)
        if self.client_address == sender_addr:
          self.D("<NC> Ignoring message from self", color='d')
          return
        receiver = dict_msg.get(PAYLOAD_DATA.EE_DESTINATION, None)
        if not isinstance(receiver, list):
          receiver = [receiver]
        op = dict_msg.get(NET_CONFIG.NET_CONFIG_DATA, {}).get(NET_CONFIG.OPERATION, "UNKNOWN")
        # drop any incoming request as we are not a net-config provider just a consumer
        if op == NET_CONFIG.REQUEST_COMMAND:
          self.Pd("<NC> Ignoring an inbound NetConfig request")
          return
        
        # check if I am allowed to see this payload
        if not self.bc_engine.contains_current_address(receiver):
          self.P("<NC> Ignoring NetConfig addressed to other recipients", color='d')
          return                

        # encryption check. By now all should be decrypted
        is_encrypted = dict_msg.get(PAYLOAD_DATA.EE_IS_ENCRYPTED, False)
        if not is_encrypted:
          self.P("<NC> Ignoring an unencrypted NetConfig message", color='r')
          return
        net_config_data = dict_msg.get(NET_CONFIG.NET_CONFIG_DATA, {})
        received_pipelines = net_config_data.get(NET_CONFIG.PIPELINES, [])
        received_plugins = net_config_data.get(NET_CONFIG.PLUGINS_STATUSES, [])
        self.D(f"<NC> Received {len(received_pipelines)} pipeline definitions")
        new_pipelines = self.__process_node_pipelines(
          node_addr=sender_addr, pipelines=received_pipelines,
          plugins_statuses=received_plugins
        )
        if len(new_pipelines) > 0:
          self.P(f'<NC> Received {len(new_pipelines)} new pipelines', color='y')
      return True
      

    # TODO: maybe convert dict_msg to Payload object
    #       also maybe strip the dict from useless info for the user of the sdk
    #       Add try-except + sleep
    def __on_payload(
      self, 
      dict_msg: dict, 
      msg_node_addr, 
      msg_pipeline, 
      msg_signature, 
      msg_instance,
      trusted_summary=False,
    ) -> bool | None:
      """
      Handle a payload message received from the communication server.

      Parameters
      ----------
      dict_msg : dict
          The message received from the communication server
          
      msg_node_addr : str
          The address of the ratio1 Edge Protocol edge node that sent the message.
          
      msg_pipeline : str
          The name of the pipeline that sent the message.
          
      msg_signature : str
          The signature of the plugin that sent the message.
          
      msg_instance : str
          The name of the instance that sent the message.
      trusted_summary : bool, optional
          Whether the raw NetMon envelope already passed the reduced-mode
          signature, sender, path, and freshness boundary.

      Returns
      -------
      bool or None
          False for intentionally declined payloads, otherwise returns normally.

      Examples
      --------
      >>> session._GenericSession__on_payload(message, sender, pipeline, signature, instance)  # doctest: +SKIP

      Notes
      -----
      Summary-discovery NetMon payloads require raw authorization even when
      formatter decoding changes their routing fields.
      """
      observation_config = getattr(self, "_heartbeat_observation_config", None)
      # Decoded routing cannot grant the trust that the raw envelope lacked.
      if (
        not trusted_summary
        and observation_config is not None
        and observation_config.mode == HEARTBEAT_MODE_SUMMARY_DISCOVERY
        and str(msg_pipeline).lower() == DEFAULT_PIPELINES.ADMIN_PIPELINE.lower()
        and str(msg_signature).upper() == PLUGIN_SIGNATURES.NET_MON_01.upper()
      ):
        return False

      # extract relevant data from the message
      msg_data = dict_msg

      if trusted_summary:
        dict_msg = PAYLOAD_DATA.maybe_decode_netmon_payload(dict_msg, log=self.log)
        observation_policy = getattr(
          self,
          "_heartbeat_observation_policy",
          None,
        )
        if observation_policy is not None:
          valid_summary_content = observation_policy.validate_summary_content(
            dict_msg
          ).accepted
        else:
          current_network = dict_msg.get(PAYLOAD_DATA.NETMON_CURRENT_NETWORK)
          valid_summary_content = isinstance(current_network, dict) and bool(
            current_network
          )
        if not valid_summary_content:
          return False
        processed_summary = self.__maybe_process_net_mon(
          dict_msg=dict_msg,
          msg_pipeline=msg_pipeline,
          msg_signature=msg_signature,
          sender_addr=msg_node_addr,
        )
        if (
          processed_summary
          and getattr(self, "_heartbeat_observation_monitor", None) is not None
        ):
          self._heartbeat_observation_monitor.record_valid_observation(
            msg_node_addr,
            source="summary",
          )
        if self.__maybe_ignore_message(msg_node_addr):
          return None if processed_summary else False
      else:
        if self.__maybe_ignore_message(msg_node_addr):
          return False
        self.__maybe_process_net_mon(
          dict_msg=dict_msg,
          msg_pipeline=msg_pipeline,
          msg_signature=msg_signature,
          sender_addr=msg_node_addr,
        )

      self.__maybe_process_net_config(
        dict_msg=dict_msg, 
        msg_pipeline=msg_pipeline, 
        msg_signature=msg_signature, 
        sender_addr=msg_node_addr
      )

      # call the pipeline and instance defined callbacks
      for pipeline in self.own_pipelines:
        if msg_node_addr == pipeline.node_addr and msg_pipeline == pipeline.name:
          pipeline._on_data(msg_signature, msg_instance, Payload(dict_msg))
          # since we found the pipeline, we can stop searching
          # because the pipelines have unique names
          break

      # pass the payload message to open transactions
      with self.__open_transactions_lock:
        open_transactions_copy = self.__open_transactions.copy()
      # end with
      for transaction in open_transactions_copy:
        transaction.handle_payload(dict_msg)
      if self.custom_on_payload is not None:
        _invoke_application_callback(
          self.custom_on_payload,
          self,  # session
          msg_node_addr,    # node_addr
          msg_pipeline,     # pipeline
          msg_signature,    # plugin signature
          msg_instance,     # plugin instance name
          Payload(msg_data) # the actual payload
        )

      return

  # Main loop
  if True:
    def __start_blockchain(self, bc_engine, blockchain_config, user_config=False):
      if bc_engine is not None:
        self.bc_engine = bc_engine        
        return

      try:
        if EE_VPN_IMPL and self._eth_enabled:
          self.P("Disabling ETH for VPN implementation", color='r')
          self._eth_enabled = False
        eth_enabled = self._eth_enabled
        self.Pd(f"Starting default bc_engine: {user_config=}, {eth_enabled=}")
        self.bc_engine = DefaultBlockEngine(
          log=self.log,
          name=self.name,
          config=blockchain_config,
          verbosity=self._verbosity,
          user_config=user_config,
          eth_enabled=eth_enabled, 
        )
        if self.__selected_evm_network is not None:
          self.bc_engine.reset_network(self.__selected_evm_network)
      except:
        raise ValueError("Failure in private blockchain setup:\n{}".format(traceback.format_exc()))
      
      # extra setup flag for re-connections with same multiton instance
      self.bc_engine.set_eth_flag(self._eth_enabled)
      return

    def __start_main_loop_thread(self):
      """Start reconnect processing and wait for mode-specific readiness.

      Returns
      -------
      None
      """
      self._main_loop_thread = Thread(target=self.__main_loop, daemon=True)

      self.__running_main_loop_thread = not self.__closing
      self._main_loop_thread.start()
      
      mode = self._heartbeat_observation_config.mode
      start_wait = tm()
      if mode == HEARTBEAT_MODE_FULL_NETWORK:
        self.Pd(
          f"Blocking main thread for 1st NET_MON_01 with timeout={self.START_TIMEOUT}..."
        )
        elapsed = 0
        while not self.__at_least_a_netmon_received and self._communication_should_continue():
          elapsed = tm() - start_wait
          if elapsed > self.START_TIMEOUT:
            self.P(
              "Timeout waiting for NET_MON_01 message. No connections.",
              color='r',
              show=True,
            )
            break
          sleep(0.1)
        if self.__at_least_a_netmon_received:
          self.Pd(
            f"Received NET_MON_01 message after {elapsed:.1f}s. Resuming the main thread..."
          )
        return

      self.Pd(
        "Waiting for {} observation readiness with timeout={}...".format(
          mode,
          self._heartbeat_observation_config.observation_timeout_seconds,
        )
      )
      while True:
        if not self._communication_should_continue():
          return
        observation = self._heartbeat_observation_monitor.snapshot()
        if observation["state"] in ["ready", "degraded"]:
          break
        sleep(0.1)
      if observation["state"] == "degraded":
        self.P(
          "Heartbeat observation degraded: {}".format(observation["reason"]),
          color='r',
        )
      return

    def __handle_open_transactions(self):
      with self.__open_transactions_lock:
        solved_transactions = [i for i, transaction in enumerate(self.__open_transactions) if transaction.is_solved()]
        solved_transactions.reverse()

        for idx in solved_transactions:
          self.__open_transactions[idx].callback()
          self.__open_transactions.pop(idx)
      return

    @property
    def _connected(self):
      """
      Check if the session is connected to the communication server.
      """
      raise NotImplementedError

    def __maybe_reconnect(self) -> None:
      """
      Attempt reconnecting to the communication server if an unexpected disconnection ocurred,
      using the credentials provided when creating this instance.

      This method should be called in a user-defined main loop.
      This method is called in `run` method, in the main loop.
      """
      if self._connected == False:
        self._connect()
      return

    def __close_own_pipelines(self, wait=True):
      """
      Close all pipelines that were created by or attached to this session.

      Parameters
      ----------
      wait : bool, optional
          If `True`, will wait for the transactions to finish. Defaults to `True`
      """
      # iterate through all CREATED pipelines from this session and close them
      transactions = []

      for pipeline in self.own_pipelines:
        transactions.extend(pipeline._close())

      self.P("Closing own pipelines: {}".format([p.name for p in self.own_pipelines]))

      if wait:
        self.wait_for_transactions(transactions)
        self.P("Closed own pipelines.")
      return

    def _communication_close(self):
      """
      Close the communication server connection.
      """
      raise NotImplementedError

    def _communication_should_continue(self):
      """Return whether transport setup should keep retrying.

      Returns
      -------
      bool
          ``True`` during initial setup and reconnects, until shutdown is
          requested. Startup precedes the main-loop thread.
      """
      return not self.__closing

    def close(self, close_pipelines=False, wait_close=True, **kwargs):
      """
      Close the session, releasing all resources and closing all threads
      Resources are released in the main loop thread, so this method will block until the main loop thread exits.
      This method is blocking.

      Parameters
      ----------
      close_pipelines : bool, optional
          close all the pipelines created by or attached to this session (basically calling `.close_own_pipelines()` for you), by default False
      wait_close : bool, optional
          If `True`, will wait for the main loop thread to exit. Defaults to `True`
      """

      if close_pipelines:
        self.__close_own_pipelines(wait=wait_close)

      # Startup must not overwrite a shutdown requested by an early callback.
      self.__closing = True
      self.__running_main_loop_thread = False

      # wait for the main loop thread to exit
      while not self.__closed_everything and wait_close:
        sleep(0.1)

      return


    def close_pipeline(self, node_addr : str, pipeline_name : str):
      """
      Close a pipeline created by this session.

      Parameters
      ----------
      node_addr : str
          The address of the edge node that owns the pipeline.
          
      pipeline_name : str
          The name of the pipeline to close.
      """
      pipeline : Pipeline = self._dct_online_nodes_pipelines.get(node_addr, {}).get(pipeline_name, None)
      if pipeline is not None:
        self.P(
          f"Closing known pipeline <{pipeline_name}> from <{node_addr}>",
          color='y'
        )
        pipeline.close()
      else:
        self.P(
          "No known pipeline found. Sending close to <{}> for <{}>".format(
            node_addr, pipeline_name
          ),
          color='y'
        )
        self._send_command_archive_pipeline(node_addr, pipeline_name)        
      return


    def _connect(self) -> None:
      """
      Connect to the communication server using the credentials provided when creating this instance.
      """
      raise NotImplementedError

    def _send_raw_message(self, to, msg, communicator='default', **kwargs):
      """
      Send a message to a node.

      Parameters
      ----------
      to : str
          The name of the ratio1 Edge Protocol edge node that will receive the message.
      msg : dict or str
          The message to send.
      """
      raise NotImplementedError

    def _send_command(self, to, command, **kwargs):
      """
      Send a command to a node.

      Parametersc
      ----------
      to : str
          The name of the ratio1 Edge Protocol edge node that will receive the command.
      command : str or dict
          The command to send.
      """
      raise NotImplementedError

    def _send_payload(self, payload):
      """
      Send a payload to a node.
      Parameters
      ----------
      payload : dict or str
          The payload to send.
      """
      raise NotImplementedError

    def __release_callback_threads(self):
      """Close callback admission, drain accepted entries, and join consumers."""
      for message_buffer in [
        self._payload_messages,
        self._notif_messages,
        self._hb_messages,
      ]:
        message_buffer.close(discard=False)
      self.__running_callback_threads = False

      self._payload_thread.join()
      self._notif_thread.join()
      self._hb_thread.join()
      return

    def __main_loop(self):
      """
      The main loop of this session. This method is called in a separate thread.
      This method runs on a separate thread from the main thread, and it is responsible for handling all messages received from the communication server.
      We use it like this to avoid blocking the main thread, which is used by the user.
      """
      self.__start_main_loop_time = tm()
      while self.__running_main_loop_thread and self._communication_should_continue():
        self.__maybe_reconnect()
        self.__handle_open_transactions()
        sleep(0.1)
      # end while self.running

      self.P("Main loop thread exiting...", verbosity=2)
      self.P("Comms closing...", verbosity=2)
      self._communication_close()
      self.__release_callback_threads()
      self.__closed_everything = True
      return

    def run(self, wait=True, close_session=True, close_pipelines=False):
      """
      This simple method will lock the main thread in a loop.

      Parameters
      ----------
      wait : bool, float, callable
          If `True`, will wait forever.
          If `False`, will not wait at all
          If type `float` and > 0, will wait said amount of seconds
          If type `float` and == 0, will wait forever
          If type `callable`, will call the function until it returns `False`
          Defaults to `True`
      close_session : bool, optional
          If `True` will close the session when the loop is exited.
          Defaults to `True`
      close_pipelines : bool, optional
          If `True` will close all pipelines initiated by this session when the loop is exited.
          This flag is ignored if `close_session` is `False`.
          Defaults to `False`
      """
      _start_timer = tm()
      try:
        bool_loop_condition = isinstance(wait, bool) and wait
        number_loop_condition = isinstance(wait, (int, float)) and (wait == 0 or (tm() - _start_timer) < wait)
        callable_loop_condition = callable(wait) and wait()
        while (bool_loop_condition or number_loop_condition or callable_loop_condition) and not self.__closed_everything:
          sleep(0.1)
          bool_loop_condition = isinstance(wait, bool) and wait
          number_loop_condition = isinstance(wait, (int, float)) and (wait == 0 or (tm() - _start_timer) < wait)
          callable_loop_condition = callable(wait) and wait()
        self.P("Exiting loop...", verbosity=2)
      except KeyboardInterrupt:
        self.P("CTRL+C detected. Stopping loop.", color='r', verbosity=1)

      if close_session:
        self.close(close_pipelines, wait_close=True)

      return

    def sleep(self, wait=True, close_session=True, close_pipelines=False):
      """
      Sleep for a given amount of time.

      Parameters
      ----------
      wait : bool, float, callable
          If `True`, will wait forever.
          If `False`, will not wait at all
          If type `float` and > 0, will wait said amount of seconds
          If type `float` and == 0, will wait forever
          If type `callable`, will call the function until it returns `False`
          Defaults to `True`
      """
      _start_timer = tm()
      try:
        bool_loop_condition = isinstance(wait, bool) and wait
        number_loop_condition = isinstance(wait, (int, float)) and (wait == 0 or (tm() - _start_timer) < wait)
        callable_loop_condition = callable(wait) and wait()
        while (bool_loop_condition or number_loop_condition or callable_loop_condition):
          sleep(0.1)
          bool_loop_condition = isinstance(wait, bool) and wait
          number_loop_condition = isinstance(wait, (int, float)) and (wait == 0 or (tm() - _start_timer) < wait)
          callable_loop_condition = callable(wait) and wait()
        self.P("Exiting loop...", verbosity=2)
      except KeyboardInterrupt:
        self.P("CTRL+C detected. Stopping loop.", color='r', verbosity=1)
        
      if close_session:
        self.close(close_pipelines, wait_close=True)        
      return
    
    def wait(
      self, 
      seconds=10, 
      close_session_on_timeout=True, 
      close_pipeline_on_timeout=False,
      **kwargs,
    ):
      """
      Wait for a given amount of time.

      Parameters
      ----------
      seconds : int, float, optional
          The amount of time to wait, by default 10
          
      close_session_on_timeout : bool, optional
          If `True`, will close the session when the time is up, by default True
          
      close_pipeline_on_timeout : bool, optional
          If `True`, will close the pipelines when the time is up, by default False
          
      **kwargs : dict
          Additional or replacement parameters to be passed to the `run` method:
            `close_session` : bool - If `True` will close the session when the loop is exited.
            `close_pipelines` : bool - If `True` will close all pipelines initiated by this session when the loop is exited.
          
      """
      if "close_pipelines" in kwargs:
        close_pipeline_on_timeout = kwargs.get("close_pipelines")
      if "close_session" in kwargs:
        close_session_on_timeout = kwargs.get("close_session")
      self.run(
        wait=seconds, 
        close_session=close_session_on_timeout, 
        close_pipelines=close_pipeline_on_timeout,
      )
      return    

  # Utils
  if True:
    
    def __validate_deeploy_network_and_get_api_url(self, block_engine):
      """
      Validate the network configuration and oracle setup for Deeploy operations.
      
      Parameters
      ----------
      block_engine : DefaultBlockEngine
          The blockchain engine instance to validate
          
      Returns
      -------
      tuple
          A tuple containing (current_network, api_base_url)
          
      Raises
      ------
      ValueError
          If no oracles are found for the wallet on the current network
      """
      current_network = block_engine.current_evm_network
      api_base_url = block_engine.get_deeploy_url()

      wallet_nodes = block_engine.web3_get_wallet_nodes(block_engine.eth_address)
      oracles_on_the_network = block_engine.web3_get_oracles(current_network)
      if len(set(wallet_nodes) & set(oracles_on_the_network)) == 0:
        raise ValueError(
          f"No oracles found for the wallet {block_engine.eth_address} on {current_network} network. Please check your configuration.")

      return current_network, api_base_url
    
    def __load_user_config(self, dotenv_path):
      """Load general SDK config and capture per-session MQTT overrides.

      Parameters
      ----------
      dotenv_path : str or None
        Explicit dotenv file to load, or None to use SDK discovery.

      Returns
      -------
      bool
        Whether a saved SDK home configuration was loaded.

      Examples
      --------
      >>> # Session(dotenv_path="broker.env") loads that broker's settings.
      """
      home_env = {}  # Keep broker settings within the file that supplied them.
      dotenv_env = {}
      self.__user_config_loaded = load_user_defined_config(verbose=not self.silent, env=home_env)
      if dotenv_path is not None or not self.__user_config_loaded:
        dotenv_env = load_dotenv(dotenv_path=dotenv_path, verbose=self.__debug_env, load_env=False) or {}
      self.__broker_file_envs = tuple({key: env[key] for key in MQTT_ENV_KEYS if key in env}
                                      for env in (dotenv_env, home_env))  # Explicit dotenv takes precedence over home config.
      self.__broker_env = {key: os.environ[key] for key in MQTT_ENV_KEYS if key in os.environ}  # Capture process inputs separately.
      file_env = {**home_env, **dotenv_env}  # Preserve ordinary settings and their existing file precedence.
      os.environ.update({key: value for key, value in file_env.items() if key.upper() not in SESSION_FILE_PRIVATE_KEYS})
      if not self.silent:
        log_with_color(f"Loaded SDK configuration keys: {sorted(file_env)}", color='y')
      
      if self.name is None:
        from ratio1.logging.logger_mixins.utils_mixin import _UtilsMixin
        random_name = _UtilsMixin.get_random_name()
        default = EE_SDK_ALIAS_DEFAULT + '-' + random_name
        self.name = os.environ.get(EE_SDK_ALIAS_ENV_KEY, default)
        if EE_SDK_ALIAS_ENV_KEY not in os.environ:
          if not self.silent:
            log_with_color(f"Using default SDK alias: {self.name}. Writing the user config file...", color='y')
            set_client_alias(self.name)
          #end with
        else:
          if not self.silent:
            log_with_color(f"SDK Alias (from env): {self.name}.", color='y')
        #end if
      #end name is None      
      return self.__user_config_loaded

    def __env_qos(self, *keys):
      """
      Return the first nonempty QoS override using historical integer syntax.

      Parameters
      ----------
      *keys : str
        Environment variable names in descending precedence order.

      Returns
      -------
      int or None
        MQTT QoS in ``[0, 1, 2]``, or ``None`` when every key is unset or empty.

      Raises
      ------
      ValueError
        If the selected value cannot be converted by ``int`` or is out of range.
      """
      value = next((os.getenv(key) for key in keys if os.getenv(key) not in [None, ""]), None)
      if value is None:
        return None
      invalid_message = (
        f"Invalid MQTT QoS {value!r}. Expected one of 0, 1, 2."
      )
      try:
        # Preserve legacy signs, leading zeroes and other int-compatible forms.
        normalized = int(value)
      except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(invalid_message) from exc
      if normalized not in [0, 1, 2]:
        raise ValueError(invalid_message)
      return normalized

    def __apply_channel_qos_from_env(self):
      qos_overrides = [
        ("CTRL_CHANNEL", self.__env_qos("EE_MQTT_HEARTBEAT_QOS", "MQTT_HEARTBEAT_QOS")),
        ("CONFIG_CHANNEL", self.__env_qos("EE_MQTT_COMMAND_QOS", "MQTT_COMMAND_QOS")),
      ]
      for channel_name, qos in qos_overrides:
        if qos is None:
          continue
        channel_cfg = self._config.get(channel_name)
        if not isinstance(channel_cfg, dict):
          raise ValueError(f"Cannot set QoS for missing MQTT channel '{channel_name}'")
        # Keep SDK-generated commands aligned with edge-node rollout knobs. The
        # heartbeat/command meaning is attached to the MQTT topic, not the legacy
        # communicator name that happens to publish or receive it.
        channel_cfg[comm_ct.QOS] = qos
      return
    
    @staticmethod
    def __mqtt_host(value):
      """Validate a broker hostname before passing it to MQTT.

      Parameters
      ----------
      value : object
        An unqualified configuration value for a primary or alternate host.

      Returns
      -------
      str
        A hostname or IP address without a URL, port or environment reference.

      Examples
      --------
      >>> GenericSession._GenericSession__mqtt_host("localhost")
      'localhost'
      """
      host = value.strip() if isinstance(value, str) else ""  # Config files may pad values.
      if re.fullmatch(r"[a-zA-Z0-9._-]+", host) and host.casefold() not in ("none", "null") and host.strip(".-"):
        return host  # Accept host aliases and IPv4 literals without resolving them.
      try:
        IPv6Address(host)  # IPv6 literals are the only hosts allowed to contain a colon.
      except ValueError:
        raise ValueError("Invalid MQTT HOST; set a hostname or IP address without a URL or port.") from None
      return host

    @staticmethod
    def __mqtt_port(value):
      """Validate the port of the chosen broker profile.

      Parameters
      ----------
      value : int, str or None
        Listener port, or None for the established SDK default.

      Returns
      -------
      int
        A port in the range from 1 to 65535.

      Examples
      --------
      >>> GenericSession._GenericSession__mqtt_port(None)
      8883
      """
      if value is None:
        return _MQTT_DEFAULT_PORT  # Older issuers may omit the port or sign JSON null.
      if isinstance(value, str) and re.fullmatch(r"0*[0-9]{1,5}", value.strip()):
        value = int(value.strip().lstrip("0") or "0")  # Environment values use decimal port strings.
      if type(value) is not int or not 1 <= value <= 65535:
        raise ValueError("Invalid MQTT PORT; set an integer between 1 and 65535.")
      return value

    def __mqtt_hosts(self, value):
      """Validate an explicit list of alternate hosts before transport starts.

      Parameters
      ----------
      value : list, tuple, str or None
        Hostnames, their JSON representation, or None for no alternates.

      Returns
      -------
      list of str
        The authorized alternate hosts in the platform's configured order.

      Examples
      --------
      >>> # HOSTS=[] selects only the primary broker.
      """
      if value is None:
        return []  # An absent list is equivalent to primary-only.
      if isinstance(value, str):
        try:
          value = json.loads(value)  # dAuth and environment variables also use JSON.
        except ValueError:
          raise ValueError("Invalid MQTT HOSTS; set a list of hostnames.") from None
      if not isinstance(value, (tuple, list)):
        raise ValueError("Invalid MQTT HOSTS; set a list of hostnames.")
      return [self.__mqtt_host(host) for host in value]  # Reject any invalid entry before the first dial.

    def __mqtt_profiles_match(self, first, second):
      """Check whether two settings sources disagree on a broker identity.

      Parameters
      ----------
      first, second : dict
        Broker profiles containing any of HOST, USER and PORT.

      Returns
      -------
      bool
        True if every identity field set by both sources agrees.

      Examples
      --------
      >>> # An explicit port of 8883 matches the equivalent environment string.
      """
      for field in _MQTT_BROKER_ID:
        a, b = first.get(field), second.get(field)  # Missing fields assert no identity.
        if a is None or b is None:
          continue
        if field == comm_ct.PORT:
          try:
            a, b = self.__mqtt_port(a), self.__mqtt_port(b)  # Compare environment and numeric port forms.
          except ValueError:
            return False  # An invalid port cannot affirm a compatible profile.
        elif field == comm_ct.HOST and isinstance(a, str) and isinstance(b, str):
          a, b = a.strip().casefold(), b.strip().casefold()  # DNS names are case-insensitive.
        if a != b:
          return False
      return True

    def __apply_dauth_broker(self, grants):
      """Resolve a broker profile and authorize its credentials and failover.

      Parameters
      ----------
      grants : dict or None
        Verified dAuth settings belonging to this session when available.

      Returns
      -------
      None

      Examples
      --------
      >>> # Session(config={"HOSTS": []}) uses the signed primary only.
      """
      env = self.__broker_env  # Process environment can retain settings from an older client.
      grants = grants or {}
      explicit = {
        comm_ct.HOST: self.__host, comm_ct.USER: self.__user, comm_ct.PASS: self.__pwd,
        comm_ct.PORT: self.__port, comm_ct.SECURED: self.__secured, comm_ct.SUBTOPIC: self.__subtopic,
      }
      direct, aliases, legacy = {}, {}, {}
      for field, keys in MQTT_ENV_FIELDS.items():
        local = self._config.get(field) if field in self.__config_fields else None  # Skip the SDK defaults.
        direct[field] = explicit.get(field) if local is None else local  # Config wins over constructor.
        aliases[field] = next((env[key] for key in keys[:-1] if env.get(key) not in (None, "")), None)
        legacy[field] = env.get(keys[-1]) or None  # Legacy dAuth aliases may be ambient.
      files = []
      for file_env in self.__broker_file_envs:
        profile = {field: next((file_env[key] for key in keys if file_env.get(key) not in (None, "")), None)
                   for field, keys in MQTT_ENV_FIELDS.items()}
        if not (profile[comm_ct.HOST] and profile[comm_ct.USER]):
          # A legacy password or alternate list belongs to the host and account in the same file.
          if not re.fullmatch(r"\[\s*\]", profile[comm_ct.HOSTS] or ""):
            profile[comm_ct.HOSTS] = None  # An explicitly empty pool can still disable failover safely.
          password_aliases = MQTT_ENV_FIELDS[comm_ct.PASS][:-1]  # Explicitly local password aliases can be split across inputs.
          profile[comm_ct.PASS] = next((file_env[key] for key in password_aliases if file_env.get(key)), None)
        files.append(profile)

      # Assemble compatible local layers without allowing a lower source to replace a selected destination.
      preferred = {key: value for key, value in direct.items() if value is not None}
      local_password = direct[comm_ct.PASS]  # The caller explicitly provided a password for this Session.
      signed_override = local_password
      local_file_ca = None
      for source in (*files, aliases):
        if source is aliases and not aliases[comm_ct.HOST] and not self.__mqtt_profiles_match(preferred, legacy):
          continue  # Unbound ambient options cannot cross a conflicting legacy profile.
        if self.__mqtt_profiles_match(preferred, source):
          for key, value in source.items():
            if value is not None:
              preferred.setdefault(key, value)
          if local_password is None:
            local_password = source[comm_ct.PASS]  # Legacy passwords without a matching identity were already excluded.
          if signed_override is None and all(source.get(key) is not None for key in _MQTT_BROKER_ID):
            signed_override = source[comm_ct.PASS]  # A file must affirm the complete identity to replace a fresh grant.
          if local_file_ca is None and source is not aliases:
            local_file_ca = source[comm_ct.CERT_PATH]  # Only a compatible file can override signed trust.
      local = preferred.copy()
      legacy_matches_local = self.__mqtt_profiles_match(preferred, legacy)
      legacy_has_identity = bool(legacy[comm_ct.HOST] and legacy[comm_ct.USER])
      if legacy_matches_local:
        for key, value in legacy.items():
          if key in (comm_ct.PASS, comm_ct.HOSTS) and not legacy_has_identity:
            continue  # A legacy password or pool cannot attach to a separately supplied broker identity.
          if value is not None:
            local.setdefault(key, value)

      # Evaluate explicit values even when a signed reply could fill the same field.
      if preferred.get(comm_ct.HOST) is not None:
        self.__mqtt_host(preferred[comm_ct.HOST])
      if preferred.get(comm_ct.PORT) is not None:
        self.__mqtt_port(preferred[comm_ct.PORT])

      assigned = {field: grants.get(keys[-1]) for field, keys in MQTT_ENV_FIELDS.items()}
      assigned[comm_ct.SECURED] = grants.get(ENVIRONMENT.EE_MQTT_SECURED, grants.get(ENVIRONMENT.EE_SECURED))
      assigned_present = any(key in grants for key in (ENVIRONMENT.EE_MQTT_HOST, ENVIRONMENT.EE_MQTT_HOSTS,
                                                       ENVIRONMENT.EE_MQTT_USER, ENVIRONMENT.EE_MQTT_PORT,
                                                       ENVIRONMENT.EE_MQTT))
      # A caller must establish the local destination to override an incompatible signed or ambient identity.
      local_user = preferred.get(comm_ct.USER)
      if local_password is None and legacy_matches_local and legacy_has_identity:
        local_password = legacy[comm_ct.PASS]  # The legacy account has its own matching destination.
      if local_user is None and legacy_matches_local and legacy_has_identity:
        local_user = legacy[comm_ct.USER]  # An unbound ambient account cannot complete a conflicting profile.
      local_complete = bool(preferred.get(comm_ct.HOST) and local_user and local_password)
      assigned_complete = False
      if assigned_present:
        try:
          assigned[comm_ct.HOST] = self.__mqtt_host(assigned[comm_ct.HOST])
          signed_port = assigned[comm_ct.PORT]
          if isinstance(signed_port, str) and not signed_port.strip():
            signed_port = None  # Some stock issuers sign an empty port setting.
          assigned[comm_ct.PORT] = self.__mqtt_port(signed_port)  # Compare the effective signed port.
          assigned_complete = all(isinstance(assigned[key], str) and assigned[key].strip()
                                  for key in (comm_ct.USER, comm_ct.PASS))
        except ValueError:
          if not local_complete:
            raise  # The reason identifies the invalid field without including the value.
      matches_assigned = (self.__mqtt_profiles_match(preferred, assigned)
                          and self.__mqtt_profiles_match(legacy, assigned))
      use_assigned = assigned_complete and matches_assigned
      if assigned_present and not matches_assigned and not local_complete:
        raise ValueError(
          "MQTT broker profile conflicts with the signed assignment. Remove stale MQTT settings "
          "or configure a complete local profile with its own HOST, USER and password. "
          "No password can be reused across conflicting broker profiles."
        )
      if assigned_present and not assigned_complete and not local_complete:
        raise ValueError("Incomplete signed MQTT profile. Obtain a grant with a HOST, USER and password or configure a local profile.")

      # An unbound file/ambient password must not override a fresh verified assignment.
      if use_assigned:
        resolved = {**assigned, **preferred}
        signed_login = signed_override is None  # Only a verified login receives the signed host pool.
        resolved[comm_ct.PASS] = assigned[comm_ct.PASS] if signed_login else signed_override
      else:
        resolved = local
        signed_login = False
        if assigned_present:
          resolved[comm_ct.PASS] = local_password  # A conflicting or incomplete grant requires a bound local password.
          resolved[comm_ct.USER] = local_user

      if resolved.get(comm_ct.HOST) is None:
        raise ValueError("No MQTT HOST specified. Configure a local broker or obtain a complete signed dAuth profile.")
      resolved[comm_ct.HOST] = self.__mqtt_host(resolved[comm_ct.HOST])
      resolved[comm_ct.PORT] = self.__mqtt_port(resolved.get(comm_ct.PORT))
      user = resolved.get(comm_ct.USER)
      if not isinstance(user, str) or not user.strip():
        raise ValueError("No user specified for MQTT. Set USER in the selected broker profile.")
      password = resolved.get(comm_ct.PASS)
      if not isinstance(password, str) or not password.strip():
        raise ValueError("No password specified for MQTT. Set a password in the selected broker profile.")

      local_hosts = preferred.get(comm_ct.HOSTS)  # An explicit [] overrides all fallback hosts.
      if signed_login:
        signed_hosts = self.__mqtt_hosts(assigned[comm_ct.HOSTS])
        supplied_hosts = legacy[comm_ct.HOSTS] if local_hosts is None else local_hosts
        supplied_list = self.__mqtt_hosts(supplied_hosts)
        allowed = {host.casefold() for host in [resolved[comm_ct.HOST], *signed_hosts]}
        if any(host.casefold() not in allowed for host in supplied_list):
          raise ValueError("MQTT HOSTS includes an endpoint outside the assigned broker profile. Remove the unsigned fallback.")
        if local_hosts is None:
          use_legacy_pool = supplied_hosts is not None and (legacy_has_identity or not supplied_list)
          local_hosts = supplied_hosts if use_legacy_pool else assigned[comm_ct.HOSTS]
      elif not use_assigned:
        local_hosts = local.get(comm_ct.HOSTS)  # Only compatible local layers may supply local failover.
      fallback_hosts = self.__mqtt_hosts(local_hosts)  # Validate even a custom list before opening any MQTT connection.
      resolved.pop(comm_ct.HOSTS, None)  # Only install the candidate list authorized above.
      self._config[comm_ct.HOSTS] = local_hosts  # Remove any unsigned default pool when using another profile.

      # Explicit local policy takes priority. A selected signed profile only accepts preferred overrides.
      tls = (preferred if use_assigned else local).get(comm_ct.SECURED)
      assigned_tls = assigned[comm_ct.SECURED]
      assigned_tls = "TRUE" if assigned_tls is None else str(assigned_tls).strip().upper()  # Legacy grants default to TLS.
      if tls is None and (signed_login or (use_assigned and assigned_tls not in ("FALSE", "0"))):
        tls = assigned_tls  # Keep signed-login behavior and validate flags for a selected signed profile.
      if tls is None:
        primary = resolved[comm_ct.HOST].casefold()  # Compare normalized names without resolving or following aliases.
        port = resolved[comm_ct.PORT]
        tls = port == _MQTT_DEFAULT_PORT  # Independent port 8883 listeners use TLS by default.
        if assigned_complete and (primary, port) == (assigned[comm_ct.HOST].casefold(), assigned[comm_ct.PORT]):
          if assigned_tls in ("TRUE", "1"):
            tls = True  # All local candidates share transport, so a fallback cannot downgrade a TLS primary.
          elif assigned_tls in ("FALSE", "0") and all(host.casefold() == primary for host in fallback_hosts):
            try:
              self.__mqtt_hosts(assigned[comm_ct.HOSTS])  # A malformed assignment cannot opt a local login into plaintext.
            except ValueError:
              pass  # The independent local default remains in effect.
            else:
              tls = False  # The signed plaintext setting only covers this endpoint.

      tls = str(tls).strip().upper()
      if tls not in ("TRUE", "1", "FALSE", "0"):
        raise ValueError("Invalid MQTT SECURED setting; set it to true or false.")
      resolved[comm_ct.SECURED] = tls in ("TRUE", "1")
      if signed_login and not resolved[comm_ct.SECURED] and assigned_tls not in ("FALSE", "0"):
        raise ValueError("No password specified for the plaintext MQTT listener. Set a local password or enable TLS.")

      # Explicit trust comes before signed trust; environment trust is the compatibility fallback.
      local_ca = direct[comm_ct.CERT_PATH] or local_file_ca
      signed_ca = None
      if use_assigned and not (local_hosts and not signed_login):
        signed_ca = next((grants[key] for key in (ENVIRONMENT.EE_CERT_PATH, ENVIRONMENT.EE_MQTT_CERT)
                          if isinstance(grants.get(key), str) and grants[key].strip().upper() not in ("", "NONE", "NULL")), None)
      resolved[comm_ct.CERT_PATH] = local_ca or signed_ca or local.get(comm_ct.CERT_PATH)
      resolved[comm_ct.SUBTOPIC] = resolved.get(comm_ct.SUBTOPIC) or self.default_config[comm_ct.SUBTOPIC]
      self._config.update((field, value) for field, value in resolved.items() if value is not None)

    def __apply_session_comm_options(self):
      """Apply MQTT options that are independent of broker authentication.

      Parameters
      ----------
      None

      Returns
      -------
      None

      Examples
      --------
      >>> # Session startup applies channel QoS and sender identifiers here.
      """
      disable_addressed_payload_subs = os.getenv(ENVIRONMENT.EE_DISABLE_ADDRESSED_PAYLOAD_SUBS)
      if disable_addressed_payload_subs is not None:
        self._config[comm_ct.DISABLE_ADDRESSED_PAYLOAD_SUBS] = str(disable_addressed_payload_subs).strip().upper() in ['TRUE', '1', 'YES']

      self.__apply_channel_qos_from_env()
      self._config.setdefault(comm_ct.EE_ID, self.name)
      self._config.setdefault(comm_ct.EE_ADDR, self.bc_engine.address)

      return

    def __aliases_to_addresses(self):
      """
      Convert the aliases to addresses.
      """
      dct_aliases = {v: k for k, v in self.__dct_node_address_to_alias.items()}
      return dct_aliases

    def get_node_address(self, node):
      """
      A public wrapper for __get_node_address.
      """
      return self.__get_node_address(node)


    def __get_node_address(self, node):
      """
      Get the address of a node. If node is an address, return it. Else, return the address of the node.
      This method is used to convert the alias of a node to its address if needed however it is 
      not recommended to use it as it was created for backward compatibility reasons.

      Parameters
      ----------
      node : str
          Address or Name of the node.

      Returns
      -------
      str
          The address of the node.
      """
      result = None
      is_address = self.bc_engine.address_is_valid(node)
      if is_address:
        # node seems to be already an address
        result = node
      elif node in self.__dct_node_eth_addr_to_node_addr.keys():
        # node is an eth address
        result = self.__dct_node_eth_addr_to_node_addr.get(node, None)
      else:
        # maybe node is a name
        aliases = self.__aliases_to_addresses()
        result = aliases.get(node, None)
      return result

    def __prepare_message(
        self, msg_data, encrypt_message: bool = True,
        destination: any = None, destination_id: str = None,
        session_id: str = None, additional_data: dict = None
    ):
      """
      Prepare and maybe encrypt a message for sending.

      Parameters
      ----------
      msg_data : dict
          The message to send.
          
      encrypt_message : bool
          If True, will encrypt the message.
          
      destination : str or list, optional
          The destination address or list of addresses, by default None
          
      destination_id : str, optional
          The destination id, by default None
          IMPORTANT: this will be deprecated soon in favor of the direct use of the address
          
      additional_data : dict, optional
          Additional data to send, by default None
          This has to be dict!

      Returns
      -------
      msg_to_send : dict
          The message to send.

      Examples
      --------
      >>> session._GenericSession__prepare_message({'message': 'hello'}, encrypt_message=False)  # doctest: +SKIP
      """
      if destination is None and destination_id is not None:
        # Initial code `str_enc_data = self.bc_engine.encrypt(str_data, destination_id)` could not work under any
        # circumstances due to the fact that encrypt requires the public key of the receiver not the alias
        # of the receiver. The code below is a workaround to encrypt the message
        # TODO: furthermore the code will be migrated to the use of the address of the worker
        destination = self.get_addr_by_name(destination_id)
        assert destination is not None, (f"Node {destination_id} is currently unknown. "
                                         f"Please check your network configuration.")
      # endif only destination_id provided

      if isinstance(destination, list):
        # In case of a list of destinations, if any of them is an alias it must be converted to an address.
        # In case any destination provided is unknown, a warning will be shown.
        # For an address to be unknown it means it was not yet seen by the current sdk session.
        # If all the destination addresses are unknown, an error will be raised.
        destination_addresses = []
        unknown_count = 0
        unknown_positions = []
        for position, dest in enumerate(destination, 1):
          dest_addr = self.__get_node_address(dest)
          if dest_addr is not None:
            destination_addresses.append(dest_addr)
          else:
            unknown_count += 1
            if len(unknown_positions) < 3:
              unknown_positions.append(position)  # Keep a bounded, one-based reference to the caller's input.
          # endif dest_addr found
        # endfor destination list
        if unknown_count > 0:
          notice = f"Could not resolve {unknown_count} destinations"
          if destination_addresses:
            positions = ', '.join(map(str, unknown_positions))
            remaining = unknown_count - len(unknown_positions)
            more = f', {remaining} more' if remaining else ''
            notice += f' (positions {positions}{more})'
          self.P(notice, color='r')
          if len(destination_addresses) > 0:
            self.P(f"Attempting to send to {len(destination_addresses)} known destinations", color='y')
        if len(destination_addresses) < 1:
          msg = "No known destinations found. Please check your network configuration."
          self.P(msg, color='r', show=True)
          raise ValueError(msg)
        # endif unknown destinations
        destination = destination_addresses
      elif isinstance(destination, str):
        destination = self.__get_node_address(destination)
      # endif destination is list

      # This part is duplicated with the creation of payloads
      if encrypt_message and destination is not None:
        str_data = json.dumps(msg_data)
        str_enc_data = self.bc_engine.encrypt(
          plaintext=str_data, receiver_address=destination
        )
        msg_data = {
          comm_ct.COMM_SEND_MESSAGE.K_EE_IS_ENCRYPTED: True,
          comm_ct.COMM_SEND_MESSAGE.K_EE_ENCRYPTED_DATA: str_enc_data,
        }
      else:
        msg_data[comm_ct.COMM_SEND_MESSAGE.K_EE_IS_ENCRYPTED] = False
        if encrypt_message:
          msg_data[comm_ct.COMM_SEND_MESSAGE.K_EE_ENCRYPTED_DATA] = "Error! No receiver address found!"
      # endif encrypt_message and destination available
      msg_to_send = {
        **msg_data,
        PAYLOAD_DATA.EE_DESTINATION: destination,
        comm_ct.COMM_SEND_MESSAGE.K_EE_ID: destination_id,
        comm_ct.COMM_SEND_MESSAGE.K_SESSION_ID: session_id or self.name,
        comm_ct.COMM_SEND_MESSAGE.K_INITIATOR_ID: self.name,
        comm_ct.COMM_SEND_MESSAGE.K_SENDER_ADDR: self.bc_engine.address,
        comm_ct.COMM_SEND_MESSAGE.K_TIME: dt.now().strftime("%Y-%m-%d %H:%M:%S.%f"),
      }
      if additional_data is not None and isinstance(additional_data, dict):
        msg_to_send.update(additional_data)
      # endif additional_data provided
      return msg_to_send

    def _send_command_to_box(self, command, worker, payload, show_command=True, session_id=None, **kwargs):
      """
      Send a command to a node.

      Parameters
      ----------
      command : str
          The command to send.
          
      worker : str
          The name of the ratio1 Edge Protocol edge node that will receive the command.
          
          Observation: this approach will be deprecated soon in favor of the direct use of 
          the address that will not require the node to be already "seen" by the session.
          
      payload : dict
          The payload to send.
      show_command : bool, optional
          If True, will print the complete command that is being sent, by default False
      
          
      """

      show_command = show_command or self.__show_commands

      if len(kwargs) > 0:
        self.D("Ignoring extra kwargs: {}".format(kwargs), verbosity=2)

      critical_data = {
        comm_ct.COMM_SEND_MESSAGE.K_ACTION: command,
        comm_ct.COMM_SEND_MESSAGE.K_PAYLOAD: payload,
      }

      msg_to_send = self.__prepare_message(
        msg_data=critical_data,
        encrypt_message=self.encrypt_comms,
        destination_id=worker,
        session_id=session_id,
      )
      self.bc_engine.sign(msg_to_send, use_digest=True)
      if show_command:
        self.Pd(
          "Sending command '{}' to '{}':\n{}".format(command, worker, json.dumps(msg_to_send, indent=2)),
          color='y',
          verbosity=1
        )
      self._send_command(worker, msg_to_send, debug=show_command)
      return

    def _send_command_create_pipeline(self, worker, pipeline_config, **kwargs):
      self._send_command_to_box(COMMANDS.UPDATE_CONFIG, worker, pipeline_config, **kwargs)
      return

    def _send_command_delete_pipeline(self, worker, pipeline_name, **kwargs):
      # TODO: remove this command calls from examples
      self._send_command_to_box(COMMANDS.DELETE_CONFIG, worker, pipeline_name, **kwargs)
      return

    def _send_command_archive_pipeline(self, worker, pipeline_name, **kwargs):
      self._send_command_to_box(COMMANDS.ARCHIVE_CONFIG, worker, pipeline_name, **kwargs)
      return

    def _send_command_update_pipeline_config(self, worker, pipeline_config, **kwargs):
      self._send_command_to_box(COMMANDS.UPDATE_CONFIG, worker, pipeline_config, **kwargs)
      return

    def _send_command_update_instance_config(self, worker, pipeline_name, signature, instance_id, instance_config, **kwargs):
      payload = {
        PAYLOAD_DATA.NAME: pipeline_name,
        PAYLOAD_DATA.SIGNATURE: signature,
        PAYLOAD_DATA.INSTANCE_ID: instance_id,
        PAYLOAD_DATA.INSTANCE_CONFIG: {k.upper(): v for k, v in instance_config.items()}
      }
      self._send_command_to_box(COMMANDS.UPDATE_PIPELINE_INSTANCE, worker, payload, **kwargs)
      return

    def _send_command_batch_update_instance_config(self, worker, lst_updates, **kwargs):
      for update in lst_updates:
        assert isinstance(update, dict), "All updates must be dicts"
        assert PAYLOAD_DATA.NAME in update, "All updates must have a pipeline name"
        assert PAYLOAD_DATA.SIGNATURE in update, "All updates must have a plugin signature"
        assert PAYLOAD_DATA.INSTANCE_ID in update, "All updates must have a plugin instance id"
        assert PAYLOAD_DATA.INSTANCE_CONFIG in update, "All updates must have a plugin instance config"
        assert isinstance(update[PAYLOAD_DATA.INSTANCE_CONFIG], dict), \
            "All updates must have a plugin instance config as dict"
      self._send_command_to_box(COMMANDS.BATCH_UPDATE_PIPELINE_INSTANCE, worker, lst_updates, **kwargs)

    def _send_command_pipeline_command(self, worker, pipeline_name, command, payload=None, command_params=None, **kwargs):
      if isinstance(command, str):
        command = {command: True}
      if payload is not None:
        command.update(payload)
      if command_params is not None:
        command[COMMANDS.COMMAND_PARAMS] = command_params

      pipeline_command = {
        PAYLOAD_DATA.NAME: pipeline_name,
        COMMANDS.PIPELINE_COMMAND: command,
      }
      self._send_command_to_box(COMMANDS.PIPELINE_COMMAND, worker, pipeline_command, **kwargs)
      return

    def _send_command_instance_command(self, worker, pipeline_name, signature, instance_id, command, payload=None, command_params=None, **kwargs):
      if command_params is None:
        command_params = {}
      if isinstance(command, str):
        command_params[command] = True
        command = {}
      if payload is not None:
        command = {**command, **payload}

      command[COMMANDS.COMMAND_PARAMS] = command_params

      instance_command = {COMMANDS.INSTANCE_COMMAND: command}
      self._send_command_update_instance_config(
        worker, pipeline_name, signature, instance_id, instance_command, **kwargs)
      return

    def _send_command_stop_node(self, worker, **kwargs):
      self._send_command_to_box(COMMANDS.STOP, worker, None, **kwargs)
      return

    def _send_command_restart_node(self, worker, **kwargs):
      self._send_command_to_box(COMMANDS.RESTART, worker, None, **kwargs)
      return

    def _send_command_request_heartbeat(self, worker, full_heartbeat=False, **kwargs):
      command = COMMANDS.FULL_HEARTBEAT if full_heartbeat else COMMANDS.TIMERS_ONLY_HEARTBEAT
      self._send_command_to_box(command, worker, None, **kwargs)

    def _send_command_reload_from_disk(self, worker, **kwargs):
      self._send_command_to_box(COMMANDS.RELOAD_CONFIG_FROM_DISK, worker, None, **kwargs)
      return

    def _send_command_archive_all(self, worker, **kwargs):
      self._send_command_to_box(COMMANDS.ARCHIVE_CONFIG_ALL, worker, None, **kwargs)
      return

    def _send_command_delete_all(self, worker, **kwargs):
      self._send_command_to_box(COMMANDS.DELETE_CONFIG_ALL, worker, None, **kwargs)
      return

    def _register_transaction(self, session_id: str, lst_required_responses: list = None, timeout=0, on_success_callback: callable = None, on_failure_callback: callable = None) -> Transaction:
      """
      Register a new transaction.

      Parameters
      ----------
      session_id : str
          The session id.
      lst_required_responses : list[Response], optional
          The list of required responses, by default None
      timeout : int, optional
          The timeout, by default 0
      on_success_callback : _type_, optional
          The on success callback, by default None
      on_failure_callback : _type_, optional
          The on failure callback, by default None
      Returns
      -------
      Transaction
          The transaction object
      """
      transaction = Transaction(
        log=self.log,
        session_id=session_id,
        lst_required_responses=lst_required_responses or [],
        timeout=timeout,
        on_success_callback=on_success_callback,
        on_failure_callback=on_failure_callback,
      )

      with self.__open_transactions_lock:
        self.__open_transactions.append(transaction)
      return transaction

    def __create_pipeline_from_config(
      self, 
      node_addr : str, 
      config : dict,
      plugins_statuses : list = None,
    ):
      pipeline_config = {k.lower(): v for k, v in config.items()}
      name = pipeline_config.pop('name', None)
      plugins = pipeline_config.pop('plugins', None)

      pipeline = Pipeline(
        is_attached=True,
        session=self,
        log=self.log,
        node_addr=node_addr,
        name=name,
        plugins=plugins,
        existing_config=pipeline_config,
        plugins_statuses=plugins_statuses,
      )

      return pipeline

  # API
  if True:
    @ property
    def server(self):
      """
      The hostname of the server.
      """
      return self._config[comm_ct.HOST]

    def create_pipeline(self, *,
                        node,
                        name,
                        data_source="Void",
                        config={},
                        plugins=[],
                        on_data=None,
                        on_notification=None,
                        max_wait_time=0,
                        pipeline_type=None,
                        debug=False,
                        **kwargs) -> Pipeline:
      """
      Create a new pipeline on a node. A pipeline is the equivalent of the "config file" used by the ratio1 Edge Protocol edge node team internally.

      A `Pipeline` is a an object that encapsulates a one-to-many, data acquisition to data processing, flow of data.

      A `Pipeline` contains one thread of data acquisition (which does not mean only one source of data), and many
      processing units, usually named `Plugins`.

      An `Instance` is a running thread of a `Plugin` type, and one may want to have multiple `Instances`, because each can be configured independently.

      As such, one will work with `Instances`, by referring to them with the unique identifier (Pipeline, Plugin, Instance).

      In the documentation, the following refer to the same thing:
        `Pipeline` == `Stream`

        `Plugin` == `Signature`

      This call can busy-wait for a number of seconds to listen to heartbeats, in order to check if an ratio1 Edge Protocol edge node is online or not.
      If the node does not appear online, a warning will be displayed at the stdout, telling the user that the message that handles the
      creation of the pipeline will be sent, but it is not guaranteed that the specific node will receive it.

      Parameters
      ----------
      node : str
          Address or Name of the ratio1 Edge Protocol edge node that will handle this pipeline.
      name : str
          Name of the pipeline. This is good to be kept unique, as it allows multiple parties to overwrite each others configurations.
      data_source : str, optional
          This is the name of the DCT plugin, which resembles the desired functionality of the acquisition. Defaults to Void.
      config : dict, optional
          This is the dictionary that contains the configuration of the acquisition source, by default {}
      plugins : list, optional
          List of dictionaries which contain the configurations of each plugin instance that is desired to run on the box.
          Defaults to []. Should be left [], and instances should be created with the api.
      on_data : Callable[[Pipeline, str, str, dict], None], optional
          Callback that handles messages received from any plugin instance.
          As arguments, it has a reference to this Pipeline object, the signature and the instance of the plugin
          that sent the message and the payload itself.
          This callback acts as a default payload processor and will be called even if for a given instance
          the user has defined a specific callback.
          Defaults to None.
      on_notification : Callable[[Pipeline, dict], None], optional
          Callback that handles notifications received from any plugin instance.
          As arguments, it has a reference to this Pipeline object, along with the payload itself.
          This callback acts as a default payload processor and will be called even if for a given instance
          the user has defined a specific callback.
          Defaults to None.
      max_wait_time : int, optional
          The maximum time to busy-wait, allowing the Session object to listen to node heartbeats
          and to check if the desired node is online in the network, by default 0.
      **kwargs :
          The user can provide the configuration of the acquisition source directly as kwargs.

      Returns
      -------
      Pipeline
          A `Pipeline` object.

      """

      found = self.wait_for_node(node, timeout=max_wait_time, verbose=False)

      if not found:
        raise Exception("Unable to attach to pipeline. Node does not exist")

      node_addr = self.__get_node_address(node)
      pipeline_type = pipeline_type or Pipeline
      pipeline = pipeline_type(
          self,
          self.log,
          node_addr=node_addr,
          name=name,
          type=data_source,
          config=config,
          plugins=plugins,
          on_data=on_data,
          on_notification=on_notification,
          is_attached=False,
          debug=debug,
          **kwargs
      )
      self.own_pipelines.append(pipeline)
      return pipeline
    
    def get_addr_by_name(self, name):
      """
      Get the address of a node by its name.
      This function should be used with caution and it was created for backward compatibility reasons.
      
      Parameters
      ----------
      
      name : str
          The name of the node.
          
      Returns
      -------
      str
          The address of the node.      
      """
      return self.__get_node_address(name)      
      

    def get_node_alias(self, node_addr):
      """
      Get the alias of a node.

      Parameters
      ----------
      node_addr : str
          The address of the node.

      Returns
      -------
      str
          The name of the node.
      """
      return self.__dct_node_address_to_alias.get(node_addr, None)

    def get_addr_by_eth_address(self, eth_address):
      """
      Get the address of a node by its eth address.

      Parameters
      ----------
      eth_address : str
          The eth address of the node.

      Returns
      -------
      str
          The address of the node.
      """
      return self.__dct_node_eth_addr_to_node_addr.get(eth_address, None)

    def get_eth_address_by_addr(self, node_addr):
      """
      Get the eth address of a node by its address.

      Parameters
      ----------
      node_addr : str
          The address of the node.

      Returns
      -------
      str
          The eth address of the node.
      """
      return self.bc_engine.node_address_to_eth_address(node_addr)

    def get_active_nodes(self):
      """
      Get the list of all ratio1 Edge Protocol edge nodes addresses that sent a message since this 
      session was created, and that are considered online.

      Returns
      -------
      list
          List of addresses of all the ratio1 Edge Protocol edge nodes that are considered online

      """
      return [k for k, v in self._dct_node_last_seen_time.items() if (tm() - v) < self.online_timeout]

    def get_allowed_nodes(self):
      """
      Get the list of all active ratio1 Edge Protocol edge nodes to whom this 
      ssion can send messages. This is based on the last heartbeat received from each individual node.

      Returns
      -------
      list[str]
          List of names of all the active ratio1 Edge Protocol edge nodes to whom this session can send messages
      """
      active_nodes = self.get_active_nodes()
      return [node for node in self._dct_can_send_to_node if self._dct_can_send_to_node[node] and node in active_nodes]

    def get_active_pipelines(self, node):
      """
      Get a dictionary with all the pipelines that are active on this ratio1 Edge Protocol edge node

      Parameters
      ----------
      node : str
          Address or Name of the ratio1 Edge Protocol edge node

      Returns
      -------
      dict
          The key is the name of the pipeline, and the value is the entire config dictionary of that pipeline.

      """
      node_address = self.__get_node_address(node)
      return self._dct_online_nodes_pipelines.get(node_address, None)

    def get_active_supervisors(self):
      """
      Get the list of all active supervisors.

      Supervisor status can arrive through direct heartbeats or through
      supervisor netmon reports. Netmon is used as a fallback because some
      nodes can be active and visible in discovery before their heartbeat
      includes the supervisor flag.

      Returns
      -------
      list
          List of names of all the active supervisors
      """
      active_nodes = self.get_active_nodes()
      active_node_set = set(active_nodes)
      netmon_supervisors = set()
      current_network_statuses = getattr(self, "_GenericSession__current_network_statuses", {})
      for network_status in current_network_statuses.values():
        for node_key, node_info in network_status.items():
          if not node_info.get(PAYLOAD_DATA.NETMON_IS_SUPERVISOR, False):
            continue
          node_addr = node_info.get(PAYLOAD_DATA.NETMON_ADDRESS, node_key)
          if node_addr in active_node_set:
            netmon_supervisors.add(node_addr)
          elif node_key in active_node_set:
            netmon_supervisors.add(node_key)

      active_supervisors = []
      for node in active_nodes:
        last_hb = self._dct_online_nodes_last_heartbeat.get(node, None)
        is_supervisor = last_hb is not None and last_hb.get(HB.EE_IS_SUPER, False)
        if is_supervisor or node in netmon_supervisors:
          active_supervisors.append(node)

      return active_supervisors

    def get_last_hb(self):
      """
      Get the last heartbeat of all nodes.

      Returns
      -------
      dict
          A dictionary with the last heartbeat of all nodes.
          Where the key is the node address and the value is the last heartbeat.
      """
      return self._dct_online_nodes_last_heartbeat


    def attach_to_pipeline(self, *,
                           node,
                           name,
                           on_data=None,
                           on_notification=None,
                           max_wait_time=0) -> Pipeline:
      """
      Create a Pipeline object and attach to an existing pipeline on an ratio1 Edge Protocol edge node.
      Useful when one wants to treat an existing pipeline as one of his own,
      or when one wants to attach callbacks to various events (on_data, on_notification).

      A `Pipeline` is a an object that encapsulates a one-to-many, data acquisition to data processing, flow of data.

      A `Pipeline` contains one thread of data acquisition (which does not mean only one source of data), and many
      processing units, usually named `Plugins`.

      An `Instance` is a running thread of a `Plugin` type, and one may want to have multiple `Instances`, because each can be configured independently.

      As such, one will work with `Instances`, by reffering to them with the unique identifier (Pipeline, Plugin, Instance).

      In the documentation, the following reffer to the same thing:
        `Pipeline` == `Stream`

        `Plugin` == `Signature`

      This call can busy-wait for a number of seconds to listen to heartbeats, in order to check if an ratio1 Edge Protocol edge node is online or not.
      If the node does not appear online, a warning will be displayed at the stdout, telling the user that the message that handles the
      creation of the pipeline will be sent, but it is not guaranteed that the specific node will receive it.


      Parameters
      ----------
      node : str
          Address or Name of the ratio1 Edge Protocol edge node that handles this pipeline.
      name : str
          Name of the existing pipeline.
      on_data : Callable[[Pipeline, str, str, dict], None], optional
          Callback that handles messages received from any plugin instance.
          As arguments, it has a reference to this Pipeline object, the signature and the instance of the plugin
          that sent the message and the payload itself.
          This callback acts as a default payload processor and will be called even if for a given instance
          the user has defined a specific callback.
          Defaults to None.
      on_notification : Callable[[Pipeline, dict], None], optional
          Callback that handles notifications received from any plugin instance.
          As arguments, it has a reference to this Pipeline object, along with the payload itself.
          This callback acts as a default payload processor and will be called even if for a given instance
          the user has defined a specific callback.
          Defaults to None.
      max_wait_time : int, optional
          The maximum time to busy-wait, allowing the Session object to listen to node heartbeats
          and to check if the desired node is online in the network, by default 0.

      Returns
      -------
      Pipeline
          A `Pipeline` object.

      Raises
      ------
      Exception
          Node does not exist (it is considered offline because the session did not receive any heartbeat)
      Exception
          Node does not host the desired pipeline
      """

      found = self.wait_for_node(node, timeout=max_wait_time, verbose=False)

      if not found:
        raise Exception("Unable to attach to pipeline. Node does not exist")

      node_addr = self.__get_node_address(node)

      if name not in self._dct_online_nodes_pipelines[node_addr]:
        raise Exception("Unable to attach to pipeline. Pipeline does not exist")

      pipeline: Pipeline = self._dct_online_nodes_pipelines[node_addr][name]

      if on_data is not None:
        pipeline._add_on_data_callback(on_data)
      if on_notification is not None:
        pipeline._add_on_notification_callback(on_notification)

      self.own_pipelines.append(pipeline)

      return pipeline

    def create_or_attach_to_pipeline(self, *,
                                     node,
                                     name,
                                     data_source="Void",
                                     config={},
                                     plugins=[],
                                     on_data=None,
                                     on_notification=None,
                                     max_wait_time=0,
                                     **kwargs) -> Pipeline:
      """
      Create a new pipeline on a node, or attach to an existing pipeline on an ratio1 Edge Protocol edge node.

      Parameters
      ----------
      node : str
          Address or Name of the ratio1 Edge Protocol edge node that will handle this pipeline.
          
      name : str
          Name of the pipeline. This is good to be kept unique, as it allows multiple parties to overwrite each others configurations.
          
      data_source : str
          This is the name of the DCT plugin, which resembles the desired functionality of the acquisition.
          Defaults to "Void" - no actual data acquisition.
          
      config : dict, optional
          This is the dictionary that contains the configuration of the acquisition source, by default {}
          
      plugins : list
          List of dictionaries which contain the configurations of each plugin instance that is desired to run on the box. 
          Defaults to []. Should be left [], and instances should be created with the api.
          
      on_data : Callable[[Pipeline, str, str, dict], None], optional
          Callback that handles messages received from any plugin instance. 
          As arguments, it has a reference to this Pipeline object, the signature and the instance of the plugin
          that sent the message and the payload itself.
          This callback acts as a default payload processor and will be called even if for a given instance
          the user has defined a specific callback.
          Defaults to None.
          
      on_notification : Callable[[Pipeline, dict], None], optional
          Callback that handles notifications received from any plugin instance. 
          As arguments, it has a reference to this Pipeline object, along with the payload itself. 
          This callback acts as a default payload processor and will be called even if for a given instance
          the user has defined a specific callback.
          Defaults to None.
          
      max_wait_time : int, optional
          The maximum time to busy-wait, allowing the Session object to listen to node heartbeats
          and to check if the desired node is online in the network, by default 0.
          
      **kwargs :
          The user can provide the configuration of the acquisition source directly as kwargs.

      Returns
      -------
      Pipeline
          A `Pipeline` object.
      """

      try:
        pipeline = self.attach_to_pipeline(
          node=node,
          name=name,
          on_data=on_data,
          on_notification=on_notification,
          max_wait_time=max_wait_time,
        )
      except Exception as e:
        self.D("Failed to attach to pipeline: {}".format(e))
        pipeline = self.create_pipeline(
          node=node,
          name=name,
          data_source=data_source,
          config=config,
          plugins=plugins,
          on_data=on_data,
          on_notification=on_notification,
          **kwargs
        )
      else:
        possible_new_configuration = {**config, **{k.upper(): v for k, v in kwargs.items()}}
        if plugins:
          # Keep explicitly supplied runner choices separate from any saved rows in config.
          pipeline.update_full_configuration(config=possible_new_configuration, plugins=plugins)
        elif possible_new_configuration:
          pipeline.update_full_configuration(config=possible_new_configuration)

      return pipeline

    def wait_for_transactions(self, transactions: list[Transaction]):
      """
      Wait for the transactions to be solved.

      Parameters
      ----------
      transactions : list[Transaction]
          The transactions to wait for.
      """
      while not self.are_transactions_finished(transactions):
        sleep(0.1)
      return

    def are_transactions_finished(self, transactions: list[Transaction]):
      if transactions is None:
        return True
      return all([transaction.is_finished() for transaction in transactions])

    def wait_for_all_sets_of_transactions(self, lst_transactions: list[list[Transaction]]):
      """
      Wait for all sets of transactions to be solved.

      Parameters
      ----------
      lst_transactions : list[list[Transaction]]
          The list of sets of transactions to wait for.
      """
      all_finished = False
      while not all_finished:
        all_finished = all([self.are_transactions_finished(transactions) for transactions in lst_transactions])
      return

    def wait_for_any_set_of_transactions(self, lst_transactions: list[list[Transaction]]):
      """
      Wait for any set of transactions to be solved.

      Parameters
      ----------
      lst_transactions : list[list[Transaction]]
          The list of sets of transactions to wait for.
      """
      any_finished = False
      while not any_finished:
        any_finished = any([self.are_transactions_finished(transactions) for transactions in lst_transactions])
      return

    def wait_for_any_node(self, timeout=15, verbose=True):
      """
      Wait for any node to appear online.

      Parameters
      ----------
      timeout : int, optional
          The timeout, by default 15

      Returns
      -------
      bool
          True if any node is online, False otherwise.
      """
      if verbose:
        self.P("Waiting for any node to appear online...")

      _start = tm()
      found = len(self.get_active_nodes()) > 0
      while (tm() - _start) < timeout and not found:
        sleep(0.1)
        found = len(self.get_active_nodes()) > 0
      # end while

      if verbose:
        if found:
          self.P("Found nodes {} online.".format(self.get_active_nodes()))
        else:
          self.P("No nodes found online in {:.1f}s.".format(tm() - _start), color='r')
      return found

    def wait_for_node(self, node, /, timeout=15, verbose=True):
      """
      Wait for a node to appear online.

      Parameters
      ----------
      node : str
          The address or name of the ratio1 Edge Protocol edge node.
      timeout : int, optional
          The timeout, by default 15

      Returns
      -------
      bool
          True if the node is online, False otherwise.
      """
      short_addr = self._shorten_addr(node)
      if verbose:
        self.Pd("Waiting for node '{}' to appear online...".format(short_addr))

      _start = tm()
      found = self.check_node_online(node)
      while (tm() - _start) < timeout and not found:
        sleep(0.1)
        found = self.check_node_online(node)
      # end while

      if verbose:
        if found:
          self.P("Node '{}' is online.".format(short_addr))
        else:
          self.P("Node '{}' did not appear online in {:.1f}s.".format(short_addr, tm() - _start), color='r')
      return found

    def wait_for_node_configs(
      self, node, /, 
      timeout=15, verbose=True, 
      attempt_additional_requests=True
    ):
      """
      Wait for the node to have its configurations loaded.

      Parameters
      ----------
      node : str
          The address or name of the ratio1 Edge Protocol edge node.
      timeout : int, optional
          The timeout, by default 15
      verbose : bool, optional
          If `True`, print progress logs while waiting. Defaults to `True`.
      attempt_additional_requests : bool, optional
          If `True`, request the node configuration immediately when it is not
          yet cached and retry once again after half of the timeout. Defaults to
          `True`.

      Returns
      -------
      bool
          True if the node has its configurations loaded, False otherwise.
      """
      short_addr = self._shorten_addr(node)
      self.P("Waiting for node '{}' to have its configurations loaded...".format(short_addr))

      node_addr = self.__get_node_address(node)
      if node_addr is None:
        self.P(f"Cannot request configurations for unknown node '{node}'.", color='r')
        return False

      node_alias = self.get_node_alias(node_addr=node_addr)
      _start = tm()
      found = self.check_node_config_received(node)
      additional_request_sent = False
      request_time_thr = timeout / 2
      if not found and attempt_additional_requests:
        try:
          # Send one explicit request right away for interactive queries instead
          # of relying on a delayed passive refresh.
          self.__request_pipelines_from_net_config_monitor(node_addr, force=True)
        except Exception as e:
          self.P(f"Failed to request configurations of node <{node_alias}> '{node_addr}': {e}", color='r')
      while (tm() - _start) < timeout and not found:
        sleep(0.1)
        found = self.check_node_config_received(node)
        if not found and not additional_request_sent and (tm() - _start) > request_time_thr and attempt_additional_requests:
          try:
            self.P("Re-requesting configurations of node <{}> '{}'...".format(node_alias, short_addr), show=True)
            self.__request_pipelines_from_net_config_monitor(node_addr, force=True)
            additional_request_sent = True
          except Exception as e:
            self.P(f"Failed to re-request configurations of node <{node_alias}> '{node_addr}': {e}", color='r')
          #end try
        # end if additional request
      # end while

      if verbose:
        if found:
          self.P(f"Received configurations of node <{node_alias}> '{short_addr}'.")
        else:
          self.P(f"Node <{node_alias}> '{short_addr}' did not send configs in {(tm() - _start)}. Client might not be authorized!", color='r')
      return found

    def check_node_config_received(self, node):
      """
      Check if the SDK received the configuration of the specified node.
      Parameters
      ----------
      node : str
          The address or name of the Ratio1 edge node.

      Returns
      -------
      bool
          True if the configuration of the node was received, False otherwise.
      """
      node = self.__get_node_address(node)
      return node in self._dct_online_nodes_pipelines

    def is_peered(self, node, return_full_address=False):
      """
      Public method for checking if a node is peered with the current session.
      Parameters
      ----------
      node : str
          The address or name of the Ratio1 edge node.

      Returns
      -------
      bool
          True if the node is peered, False otherwise.
      """
      node_addr = self.__get_node_address(node)
      if return_full_address:
        return self._dct_can_send_to_node.get(node_addr, False), node_addr
      return self._dct_can_send_to_node.get(node_addr, False)

    def get_last_seen_time(self, node, *, default_value=0):
      """
      Get the last time the node was seen.
      Parameters
      ----------
      node : str
          The address or name of the Ratio1 edge node.

      default_value : float, optional
          The default value to return if the node was not seen, by default 0.
          In case the user needs a specific default value, it can be provided here.

      Returns
      -------
      float or type(default_value)
          The last time the node was seen.
      """
      node = self.__get_node_address(node)
      return self._dct_node_last_seen_time.get(node, default_value)

    def check_node_online(self, node, /):
      """
      Check if a node is online.

      Parameters
      ----------
      node : str
          The address or name of the Ratio1 edge node.

      Returns
      -------
      bool
          True if the node is online, False otherwise.
      """
      node = self.__get_node_address(node)
      return node in self.get_active_nodes()

    def create_chain_dist_custom_job(
      self,
      main_node_process_real_time_collected_data,
      main_node_finish_condition,
      main_node_finish_condition_kwargs,
      main_node_aggregate_collected_data,
      worker_node_code,
      nr_remote_worker_nodes,
      node=None,
      worker_node_plugin_config={},
      worker_node_pipeline_config={},
      on_data=None,
      on_notification=None,
      deploy=False,
    ):

      pipeline: Pipeline = self.create_pipeline(
        node=node,
        name=self.log.get_unique_id(),
        data_source="Void"
      )

      instance = pipeline.create_chain_dist_custom_plugin_instance(
        main_node_process_real_time_collected_data=main_node_process_real_time_collected_data,
        main_node_finish_condition=main_node_finish_condition,
        finish_condition_kwargs=main_node_finish_condition_kwargs,
        main_node_aggregate_collected_data=main_node_aggregate_collected_data,
        worker_node_code=worker_node_code,
        nr_remote_worker_nodes=nr_remote_worker_nodes,
        worker_node_plugin_config=worker_node_plugin_config,
        worker_node_pipeline_config=worker_node_pipeline_config,
        on_data=on_data,
        on_notification=on_notification,
      )

      if deploy:
        pipeline.deploy()

      return pipeline, instance

    def maybe_clean_kwargs(
      self, _kwargs: dict,
      caller_method_name: str,
      solver_method_name: str,
      parameters_to_remove: list[str]
    ):
      """
      This method is used to clean the kwargs dictionary before passing it to a solver method.
      It can also print warnings
      Parameters
      ----------
      _kwargs : dict
          The kwargs dictionary to clean.
      caller_method_name : str
          The name of the method that is calling this method.
      solver_method_name : str
          The name of the solver method that will receive the cleaned kwargs.
      parameters_to_remove : list[str]
          A list of parameters to remove from the kwargs dictionary.

      Returns
      -------
      res : dict
          The cleaned kwargs dictionary.
      """

      for _key in parameters_to_remove:
        if not isinstance(_key, str):
          continue
        # endif param_name not str
        if _key in _kwargs:
          _kwargs.pop(_key)
          warn_msg = f"WARNING! The '{caller_method_name}' passes its own `{_key}`, so the parameter is not used."
          warn_msg += f" Use '{solver_method_name}' instead if you want to use the `{_key}` parameter."
          self.log.P(warn_msg, color='y', show=True)
        # endif _key in _kwargs
      # endfor parameters to remove

      return _kwargs

    def create_web_app(
      self,
      *,
      node,
      name="Ratio1 Web App",
      signature=PLUGIN_SIGNATURES.GENERIC_WEB_APP,
      tunnel_engine="ngrok",
      tunnel_engine_enabled=True,
      cloudflare_token=None,
      ngrok_edge_label=None,
      ngrok_use_api=True,
      endpoints=None,
      extra_debug=False,
      data_source="Void",
      summary="Ratio1 WebApp created via SDK",
      description=None,
      **kwargs
    ):
      """
      Create a new generic web app on a node.
      If this uses tunnelling, the app will be exposed using either
      a cloudflare token, an ngrok edge label or an automatically generated URL.
      The URL can be automatically generated only in case of ngrok usage(which will also be discontinued).
      
      Parameters
      ----------
      
      node : str
          Address or Name of the ratio1 Edge Protocol edge node that will handle this web app.
          
      name : str
          Name of the web app.
          
      signature : str, optional
          The signature of the plugin that will be used. Defaults to PLUGIN_SIGNATURES.CUSTOM_WEBAPI_01.

      tunnel_engine : str, optional
          The tunnel engine to use for exposing the web app. Defaults to "ngrok".
          It can also be "cloudflare" for Cloudflare Tunnel.

      tunnel_engine_enabled : bool, optional
          If True, will use the specified tunnel engine to expose the web app. Defaults to True.

      ngrok_edge_label : str, optional
          The label of the edge node that will be used to expose the HTTP server. Defaults to None.

      cloudflare_token : str, optional
          The Cloudflare token to use for exposing the web app. Defaults to None.

      endpoints : list[dict], optional
          A list of dictionaries defining the endpoint configuration. Defaults to None.
      """
      ngrok_kwargs = {}
      cloudflare_kwargs = {}      

      if tunnel_engine_enabled:
        if tunnel_engine == "ngrok":
          if ngrok_edge_label is None:
            ngrok_edge_label = os.environ.get("EE_NGROK_EDGE_LABEL", None)
            if ngrok_edge_label is not None:
              self.P("Using ngrok edge label from environment variable EE_NGROK_EDGE_LABEL", color='g')
          if not isinstance(ngrok_edge_label, str):
            ngrok_edge_label = None
            warn_msg = f"WARNING! Without a pre-defined `ngrok_edge_label`, the URL will be generated automatically, "
            warn_msg += "but it will not be persistent across restarts."
            self.P(warn_msg, color='y', show=True)
            # raise ValueError(f"`ngrok_edge_label` must be a string when using ngrok tunnel engine. {type(ngrok_edge_label)} provided")
          # endif ngrok edge label not valid
          ngrok_kwargs = {
            "ngrok_edge_label": ngrok_edge_label,
            "ngrok_use_api": ngrok_use_api,
          }
        elif tunnel_engine == "cloudflare":
          if cloudflare_token is None:
            cloudflare_token = os.environ.get("EE_CLOUDFLARE_TOKEN", None)
            if cloudflare_token is not None:
              self.P("Using Cloudflare token from environment variable EE_CLOUDFLARE_TOKEN", color='g')
          if not isinstance(cloudflare_token, str):
            cloudflare_token = None
            warn_msg = f"WARNING! Without a pre-defined `cloudflare_token`, the URL will be generated automatically, "
            warn_msg += "but it will not be persistent across restarts."
            self.P(warn_msg, color='y', show=True)
          cloudflare_kwargs = {
            "cloudflare_token": cloudflare_token,
          }
        else:
          raise ValueError("Unsupported tunnel engine: {}".format(tunnel_engine))
      # endif tunnel engine enabled
      
      pipeline_name = name.replace(" ", "_").lower()

      pipeline: WebappPipeline = self.create_pipeline(
        node=node,
        name=pipeline_name,
        pipeline_type=WebappPipeline,
        extra_debug=extra_debug,
        data_source=data_source, # default TYPE is "Void"
      )

      instance = pipeline.create_plugin_instance(
        signature=signature,
        instance_id=self.log.get_unique_id(),
        tunnel_engine_enabled=tunnel_engine_enabled,
        tunnel_engine=tunnel_engine,
        api_title=name,
        api_summary=summary,
        api_description=description,
        **ngrok_kwargs,
        **cloudflare_kwargs,
        **kwargs
      )
      
      if endpoints is not None:
        for endpoint in endpoints:
          assert isinstance(endpoint, dict), "Each endpoint must be a dictionary defining the endpoint configuration."
          instance.add_new_endpoint(**endpoint)
        # end for
      # end if we have endpoints defined in the call

      return pipeline, instance

    def create_custom_webapi(
      self,
      *,
      node,
      name="Ratio1 Custom Web API",
      tunnel_engine="ngrok",
      tunnel_engine_enabled=True,
      ngrok_edge_label=None,
      cloudflare_token=None,
      endpoints=None,
      extra_debug=False,
      summary="Ratio1 Web API created via SDK",
      description=None,
      **kwargs):
      """
      Creates a custom Web API with endpoints on a node using custom code.
      If this uses tunnelling, the app will be exposed using either
      a cloudflare token, an ngrok edge label or an automatically generated URL.
      The URL can be automatically generated only in case of ngrok usage(which will also be discontinued).

      Parameters
      ----------

      node : str
          Address or Name of the ratio1 Edge Protocol edge node that will handle this web app.

      name : str
          Name of the web app.

      tunnel_engine : str, optional
          The tunnel engine to use for exposing the web app. Defaults to "ngrok".
          It can also be "cloudflare" for Cloudflare Tunnel.

      tunnel_engine_enabled : bool, optional
          If True, will use the specified tunnel engine to expose the web app. Defaults to True.

      ngrok_edge_label : str, optional
          The label of the edge node that will be used to expose the HTTP server. Defaults to None.

      cloudflare_token : str, optional
          The Cloudflare token to use for exposing the web app. Defaults to None.

      endpoints : list[dict], optional
          A list of dictionaries defining the endpoint configuration. Defaults to None.
          
      Returns
      -------
      
      Returns the pipeline that has been created and requires a further pipeline.deploy() call to be deployed.
      
      
      Example 
      -------
      
      ```
      pipeline, instance = session.create_custom_webapi(
        node="node_name",
        name="My Custom Web API",
        tunnel_engine='cloudflare',
        cloudflare_token="<cloudflare_token>",
        endpoints=[
          {
            "path": "/my_endpoint",
            "method": "GET",
            "handler": my_handler_function,
          },
        ],
        extra_debug=True,
        summary="My Custom Web API",
        description="This is a custom web API created via the SDK.",
      )
      
      url = pipeline.deploy() # deploy the pipeline and get the URL due to the fact that we do not have a pre-defined edge label
      ```
      

      """
      kwargs = self.maybe_clean_kwargs(
        _kwargs=kwargs,
        caller_method_name="create_custom_webapi",
        solver_method_name="create_web_app",
        parameters_to_remove=["signature"]
      )
      return self.create_web_app(
        node=node,
        name=name,
        signature=PLUGIN_SIGNATURES.CUSTOM_WEBAPI_01,
        tunnel_engine=tunnel_engine,
        tunnel_engine_enabled=tunnel_engine_enabled,
        cloudflare_token=cloudflare_token,
        ngrok_edge_label=ngrok_edge_label,
        endpoints=endpoints,
        extra_debug=extra_debug,
        summary=summary,
        description=description,
        **kwargs
      )

    def create_container_web_app(
      self,
      *,
      node,
      name="Ratio1 Container Web App",
      tunnel_engine_enabled=True,
      tunnel_engine="ngrok",
      cloudflare_token=None,
      ngrok_edge_label=None,
      extra_debug=False,
      summary="Ratio1 Container WebApp created via SDK",
      description=None,
      **kwargs
    ):
      """
      Create a new container web app on a node.

      Parameters
      ----------

      node : str
          Address or Name of the ratio1 Edge Protocol edge node that will handle this web app.

      name : str
          Name of the container web app.

      tunnel_engine : str, optional
          The tunnel engine to use for exposing the web app. Defaults to "ngrok".
          It can also be "cloudflare" for Cloudflare Tunnel.

      tunnel_engine_enabled : bool, optional
          If True, will use the specified tunnel engine to expose the web app. Defaults to True.

      ngrok_edge_label : str, optional
          The label of the edge node that will be used to expose the HTTP server. Defaults to None.

      cloudflare_token : str, optional
          The Cloudflare token to use for exposing the web app. Defaults to None.

      **kwargs
          Additional runner settings, including the boolean app controls
          ``allow_app_env_overrides`` and ``allow_app_volume_reset``.

      Returns
      -------
      tuple[WebappPipeline, Instance]
          Pipeline and its container app instance, ready for deployment.

      Examples
      --------
      >>> pipeline, app = session.create_container_web_app(node=node, image='nginx:stable',
      ...                                                  allow_app_env_overrides=True)  # doctest: +SKIP
      """
      kwargs = self.maybe_clean_kwargs(
        _kwargs=kwargs,
        caller_method_name="create_container_web_app",
        solver_method_name="create_web_app",
        parameters_to_remove=["signature"]
      )
      return self.create_web_app(
        node=node,
        name=name,
        signature=PLUGIN_SIGNATURES.CONTAINER_APP_RUNNER,
        tunnel_engine=tunnel_engine,
        tunnel_engine_enabled=tunnel_engine_enabled,
        cloudflare_token=cloudflare_token,
        ngrok_edge_label=ngrok_edge_label,
        extra_debug=extra_debug,
        summary=summary,
        description=description,
        **kwargs
      )

    def create_worker_web_app(
      self,
      *,
      node,
      name="Ratio1 Worker Web App",
      tunnel_engine_enabled=True,
      tunnel_engine="cloudflare",
      cloudflare_token=None,
      ngrok_edge_label=None,
      extra_debug=False,
      summary="Ratio1 Worker WebApp created via SDK",
      description=None,
      # Worker app specific parameters
      vcs_data=None,
      image="node:22",
      build_and_run_commands=None,
      cr_data=None,
      env=None,
      dynamic_env=None,
      port=None,
      endpoint_url=None,
      endpoint_poll_interval=30,
      container_resources=None,
      volumes=None,
      file_volumes=None,
      restart_policy="always",
      image_pull_policy="always",
      image_poll_interval=300,
      vcs_poll_interval=60,
      **kwargs
    ):
      """
      Create a new worker web app on a node.

      Parameters
      ----------

      node : str
          Address or Name of the ratio1 Edge Protocol edge node that will handle this web app.

      name : str
          Name of the worker web app.

      tunnel_engine : str, optional
          The tunnel engine to use for exposing the web app. Defaults to "cloudflare".
          It can also be "ngrok" for ngrok tunnel.

      tunnel_engine_enabled : bool, optional
          If True, will use the specified tunnel engine to expose the web app. Defaults to True.

      ngrok_edge_label : str, optional
          The label of the edge node that will be used to expose the HTTP server. Defaults to None.

      cloudflare_token : str, optional
          The Cloudflare token to use for exposing the web app. Defaults to None.

      vcs_data : dict, required
          Version control system data containing:
          - PROVIDER: "github" (currently only GitHub is supported)
          - USERNAME: GitHub username for cloning (if private repo)
          - TOKEN: GitHub personal access token for cloning (if private repo)
          - REPO_OWNER: GitHub repository owner (user or org)
          - REPO_NAME: GitHub repository name
          - BRANCH: branch to monitor for updates (defaults to "main")
          - POLL_INTERVAL: seconds between Git commit checks (defaults to 60)

      image : str, optional
          Docker image to use for the container. Defaults to "node:22".

      build_and_run_commands : list, optional
          List of commands to run in the container for building and running the app.
          Defaults to ["npm install", "npm run build", "npm start"].

      cr_data : dict, optional
          Container registry data containing:
          - SERVER: container registry URL (defaults to 'docker.io')
          - USERNAME: registry username
          - PASSWORD: registry password or token

      env : dict, optional
          Environment variables for the container.

      dynamic_env : dict, optional
          Dynamic environment variables for the container.

      port : int, optional
          Internal container port if it's a web app.

      endpoint_url : str, optional
          Endpoint to poll for health checks, e.g., "/health" or "/edgenode".

      endpoint_poll_interval : int, optional
          Seconds between endpoint health checks. Defaults to 30.

      container_resources : dict, optional
          Container resource limits containing:
          - cpu: CPU limit (e.g., "0.5" for half a CPU, "1.0" for one CPU core)
          - gpu: GPU limit (defaults to 0)
          - memory: Memory limit (e.g., "512m" for 512MB)
          - ports: List of container ports or dict of host_port: container_port mappings

      volumes : dict, optional
          Dictionary mapping host paths to container paths for directory volumes.
          Example: {"/host/data": "/container/data"}

      file_volumes : dict, optional
          Dictionary mapping logical names to file configurations for creating and mounting
          files with dynamic content. Each entry should contain:
          - content: String content to write to the file
          - mounting_point: Full path where file will be mounted in container
          Example: {"config": {"content": "port=8080", "mounting_point": "/app/config.txt"}}

      restart_policy : str, optional
          Container restart policy. Defaults to "always".

      image_pull_policy : str, optional
          Image pull policy. Defaults to "always".

      image_poll_interval : int, optional
          Seconds between Docker image checks. Defaults to 300.

      vcs_poll_interval : int, optional
          Seconds between Git commit checks. Defaults to 60.

      **kwargs
          Additional runner settings, including the boolean app controls
          ``allow_app_env_overrides`` and ``allow_app_volume_reset``.

      Returns
      -------
      tuple[WebappPipeline, Instance]
          Pipeline and its worker app instance, ready for deployment.

      Examples
      --------
      >>> pipeline, app = session.create_worker_web_app(node=node, vcs_data=repository,
      ...                                               allow_app_volume_reset=True)  # doctest: +SKIP
      """
      if vcs_data is None:
        raise ValueError("vcs_data is required for worker web apps. Please provide repository information.")

      # Set default values
      if build_and_run_commands is None:
        build_and_run_commands = ["npm install", "npm run build", "npm start"]
      
      if cr_data is None:
        cr_data = {"SERVER": "docker.io", "USERNAME": None, "PASSWORD": None}
      
      if container_resources is None:
        container_resources = {"cpu": 1, "gpu": 0, "memory": "512m", "ports": []}

      # Prepare worker app specific configuration
      worker_config = {
        "VCS_DATA": {**vcs_data, "POLL_INTERVAL": vcs_poll_interval},
        "IMAGE": image,
        "BUILD_AND_RUN_COMMANDS": build_and_run_commands,
        "CR_DATA": cr_data,
        "ENV": env or {},
        "DYNAMIC_ENV": dynamic_env or {},
        "PORT": port,
        "ENDPOINT_URL": endpoint_url,
        "ENDPOINT_POLL_INTERVAL": endpoint_poll_interval,
        "CONTAINER_RESOURCES": container_resources,
        "VOLUMES": volumes or {},
        "FILE_VOLUMES": file_volumes or {},
        "RESTART_POLICY": restart_policy,
        "IMAGE_PULL_POLICY": image_pull_policy,
        "IMAGE_POLL_INTERVAL": image_poll_interval,
        "CAR_VERBOSE": 100,
      }

      kwargs = self.maybe_clean_kwargs(
        _kwargs=kwargs,
        caller_method_name="create_worker_web_app",
        solver_method_name="create_web_app",
        parameters_to_remove=["signature"]
      )
      
      return self.create_web_app(
        node=node,
        name=name,
        signature=PLUGIN_SIGNATURES.WORKER_APP_RUNNER,
        tunnel_engine=tunnel_engine,
        tunnel_engine_enabled=tunnel_engine_enabled,
        cloudflare_token=cloudflare_token,
        ngrok_edge_label=ngrok_edge_label,
        extra_debug=extra_debug,
        summary=summary,
        description=description,
        **worker_config,
        **kwargs
      )

    def deeploy_launch_container_app(
        self,
        docker_image: str,
        port: int,
        signer_private_key_path: str,
        logger,
        request_id: str,
        job_id: int,
        target_nodes = [],
        signer_private_key_password='',
        ngrok_edge_label='',
        docker_cr_username='',
        docker_cr_password='',
        docker_cr='docker.io',
        container_resources=None,
        name="simple_container",
        target_nodes_count=0,
        request_timeout=(10, 30),
        *,
        allow_app_env_overrides: bool | None = None,
        allow_app_volume_reset: bool | None = None,
        **kwargs
    ):
      """
      Launch a containerized application on the Ratio1 Edge Protocol network using the Deeploy API.
      
      This method deploys a Docker container to specified edge nodes through the Deeploy service.
      It handles authentication, network validation, payload signing, and API communication.

      HTTP 202 returns a durable operation_id, not workload readiness. Persist
      request_id before calling and reuse it after timeout or lost acceptance;
      poll deeploy_get_deployment_status for execution and recovery progress.

      Parameters
      ----------
      request_id : str
          Caller-persisted stable mutation identity, reused after uncertain acceptance.
      job_id : int
          Existing paid job to deploy.
      request_timeout : float or tuple
          HTTP connect/read timeout, default (10, 30) seconds.
      docker_image : str
          The Docker image name to deploy (e.g., 'nginx:latest', 'myapp:v1.0')
          
      port : int
          The port number that the container exposes for external access
          
      signer_private_key_path : str
          Path to the PEM file containing the private key used for signing the deployment request
          
      logger : Logger
          Logger instance for recording deployment activities and errors
          
      target_nodes : list, optional
          List of specific node addresses to deploy the container to.
          If empty, uses target_nodes_count instead. Defaults to []
          
      signer_private_key_password : str, optional
          Password for the private key file if it's encrypted. Defaults to ''
          
      ngrok_edge_label : str, optional
          Ngrok edge label for exposing the container to the internet. Defaults to ''
          
      docker_cr_username : str, optional
          Username for private Docker registry authentication. Defaults to ''
          
      docker_cr_password : str, optional
          Password for private Docker registry authentication. Defaults to ''
          
      docker_cr : str, optional
          Docker registry URL. Defaults to 'docker.io'
          
      container_resources : dict, optional
          Resource limits and requests for the container (CPU, memory, etc.). Defaults to None
          
      name : str, optional
          Application alias/name for identification. Defaults to "simple_container"
          
      target_nodes_count : int, optional
          Number of nodes to deploy to when target_nodes is not specified. Defaults to 0

      allow_app_env_overrides : bool or None, optional
          Allow the app to change its own startup environment. None leaves the
          choice to the coordinator's default.

      allow_app_volume_reset : bool or None, optional
          Allow the app to erase data in its runner-managed fixed-size volumes.
          None leaves the choice to the coordinator's default.
          
      **kwargs : dict
          Additional parameters passed to the deployment request

      Returns
      -------
      dict
          JSON response from the Deeploy API containing deployment status and details

      Raises
      ------
      ValueError
          - If neither target_nodes nor target_nodes_count is specified
          - If the private key file path is invalid or doesn't exist
          - If no oracles are found for the wallet on the current network
          
      Exception
          If there's an error during the deployment process (network, API, signing, etc.)

      Notes
      -----
      - The method automatically validates network configuration and oracle availability
      - The deployment request is cryptographically signed using the provided private key
      - Container restart and image pull policies are set to 'always' by default
      - The function creates a temporary blockchain engine instance for this operation

      Examples
      --------
      Deploy a simple web application:
      
      >>> response = session.deeploy_launch_container_app(
      ...     docker_image="nginx:latest",
      ...     port=80,
      ...     allow_app_env_overrides=True,
      ...     signer_private_key_path="/path/to/private_key.pem",
      ...     logger=my_logger,
      ...     request_id="persisted-create-id", job_id=7,
      ...     target_nodes_count=2,
      ...     name="my_web_server"
      ... )
      
      Deploy to specific nodes with ngrok exposure:
      
      >>> response = session.deeploy_launch_container_app(
      ...     docker_image="myapp:v1.0",
      ...     port=8080,
      ...     signer_private_key_path="/path/to/key.pem",
      ...     logger=my_logger,
      ...     request_id="persisted-create-id", job_id=7,
      ...     target_nodes=["node1_address", "node2_address"],
      ...     ngrok_edge_label="my-app-edge",
      ...     container_resources={"cpu": 1, "memory": "512m"}
      ... )
      """

      if target_nodes_count == 0 and len(target_nodes) == 0:
        raise ValueError("You must specify at least one target node to deploy the container app.")

      app_params = {
        DEEPLOY_CT.DEEPLOY_RESOURCES.CONTAINER_RESOURCES: container_resources,
        DEEPLOY_CT.DEEPLOY_KEYS.APP_PARAMS_CR: docker_cr,
        DEEPLOY_CT.DEEPLOY_KEYS.APP_PARAMS_CR_USER: docker_cr_username,
        DEEPLOY_CT.DEEPLOY_KEYS.APP_PARAMS_CR_PASSWORD: docker_cr_password,
        DEEPLOY_CT.DEEPLOY_KEYS.APP_PARAMS_RESTART_POLICY: DEEPLOY_CT.DEEPLOY_POLICY_VALUES.ALWAYS,
        DEEPLOY_CT.DEEPLOY_KEYS.APP_PARAMS_IMAGE_PULL_POLICY: DEEPLOY_CT.DEEPLOY_POLICY_VALUES.ALWAYS,
        DEEPLOY_CT.DEEPLOY_KEYS.APP_PARAMS_NGROK_EDGE_LABEL: ngrok_edge_label,
        DEEPLOY_CT.DEEPLOY_KEYS.APP_PARAMS_ENV: {
        },
        DEEPLOY_CT.DEEPLOY_KEYS.APP_PARAMS_DYNAMIC_ENV: {
        },
        DEEPLOY_CT.DEEPLOY_KEYS.APP_PARAMS_IMAGE: docker_image,
        DEEPLOY_CT.DEEPLOY_KEYS.APP_PARAMS_PORT: port,
      }
      requested_controls = {
        option: enabled for option, enabled in (
          ('allow_app_env_overrides', allow_app_env_overrides),
          ('allow_app_volume_reset', allow_app_volume_reset),
        ) if enabled is not None
      }
      request_params = {"request_id": request_id, "job_id": job_id}
      if requested_controls:
        # Sign the caller's independent choices. The coordinator assigns the nested worker version.
        app_params.update(authored_runner_app_controls(requested_controls))
        request_params[RUNNER_APP_CONTROLS.REQUEST_VERSION_FIELD] = RUNNER_APP_CONTROLS.CURRENT_VERSION
      api_base_url, request_body = self.__generate_deeploy_request(
        logger=logger, signer_private_key_path=signer_private_key_path,
        signer_private_key_password=signer_private_key_password,
        app_alias=name, signature=DEEPLOY_CT.DEEPLOY_PLUGIN_SIGNATURES.CONTAINER_APP_RUNNER,
        target_nodes=target_nodes, target_nodes_count=target_nodes_count,
        app_params=app_params, request_params=request_params,
      )
      return self.__post_deeploy_request(
        api_base_url, DEEPLOY_CT.DEEPLOY_REQUEST_PATHS.CREATE_PIPELINE,
        request_body, request_timeout,
      )


    def deeploy_simple_telegram_bot(
        self,
        signer_private_key_path: str,
        logger,
        request_id: str,
        job_id: int,
        target_nodes = [],
        target_nodes_count=0,
        signer_private_key_password='',
        name="deeploy_simple_tg_bot",

        signature=PLUGIN_SIGNATURES.TELEGRAM_BASIC_BOT_01,
        message_handler=None,
        processing_handler=None,
        telegram_bot_token=None,
        telegram_bot_token_env_key=ENVIRONMENT.TELEGRAM_BOT_TOKEN_ENV_KEY,
        telegram_bot_name=None,
        telegram_bot_name_env_key=ENVIRONMENT.TELEGRAM_BOT_NAME_ENV_KEY,
        request_timeout=(10, 30),
        **kwargs
    ):
      """
      Deploy a simple Telegram bot on the Ratio1 Edge Protocol network using the Deeploy API.
      
      This method deploys a custom Telegram bot with user-defined message handling logic to specified edge nodes 
      through the Deeploy service. It processes Python functions, converts them to deployable format, and handles 
      authentication, network validation, payload signing, and API communication.

      HTTP 202 returns a durable operation_id, not workload readiness. Persist
      request_id before calling and reuse it after timeout or lost acceptance;
      poll deeploy_get_deployment_status for execution and recovery progress.

      Parameters
      ----------
      request_id : str
          Caller-persisted stable mutation identity, reused after uncertain acceptance.
      job_id : int
          Existing paid job to deploy.
      request_timeout : float or tuple
          HTTP connect/read timeout, default (10, 30) seconds.
      signer_private_key_path : str
          Path to the PEM file containing the private key used for signing the deployment request
          
      logger : Logger
          Logger instance for recording deployment activities and errors
          
      target_nodes : list, optional
          List of specific node addresses to deploy the Telegram bot to.
          If empty, uses target_nodes_count instead. Defaults to []
          
      target_nodes_count : int, optional
          Number of nodes to deploy to when target_nodes is not specified. Defaults to 0
          
      signer_private_key_password : str, optional
          Password for the private key file if it's encrypted. Defaults to ''
          
      name : str, optional
          Application alias/name for identification. Defaults to "deeploy_simple_tg_bot"
          
      signature : str, optional
          The signature of the plugin that will be used. Defaults to PLUGIN_SIGNATURES.TELEGRAM_BASIC_BOT_01
          
      message_handler : callable
          Python function that handles incoming Telegram messages. Must accept exactly 2 arguments: (plugin, message, user)
          This function will be serialized and deployed to the edge nodes
          
      processing_handler : callable, optional
          Python function that runs in a processing loop within the Telegram bot plugin.
          Runs in parallel with the message handler. Defaults to None
          
      telegram_bot_token : str, optional
          The Telegram bot token obtained from @BotFather. If None, will be retrieved from environment variable.
          Defaults to None
          
      telegram_bot_token_env_key : str, optional
          Environment variable key that holds the Telegram bot token. 
          Defaults to ENVIRONMENT.TELEGRAM_BOT_TOKEN_ENV_KEY
          
      telegram_bot_name : str, optional
          The Telegram bot name/username. If None, will be retrieved from environment variable or use the app name.
          Defaults to None
          
      telegram_bot_name_env_key : str, optional
          Environment variable key that holds the Telegram bot name.
          Defaults to ENVIRONMENT.TELEGRAM_BOT_NAME_ENV_KEY
          
      **kwargs : dict
          Additional parameters passed to the deployment request

      Returns
      -------
      dict
          JSON response from the Deeploy API containing deployment status and details

      Raises
      ------
      ValueError
          - If neither target_nodes nor target_nodes_count is specified
          - If the private key file path is invalid or doesn't exist
          - If no oracles are found for the wallet on the current network
          - If message_handler is not provided or not callable
          - If message_handler doesn't have exactly 2 arguments
          - If Telegram bot token is not provided via parameter or environment variable
          
      Exception
          If there's an error during the deployment process (network, API, signing, etc.)

      Notes
      -----
      - The method automatically validates network configuration and oracle availability
      - The deployment request is cryptographically signed using the provided private key
      - The message_handler function is serialized to base64 and deployed to edge nodes
      - The processing_handler (if provided) runs in parallel with message handling
      - The function creates a temporary blockchain engine instance for this operation
      - Telegram bot token is obfuscated in logs for security
      - Both message_handler and processing_handler are validated and processed using BaseCodeChecker

      Examples
      --------
      Deploy a simple echo bot:
      
      >>> def my_message_handler(plugin, message):
      ...     # Echo back the received message
      ...     return f"You said: {message}"
      ...
      >>> response = session.deeploy_simple_telegram_bot(
      ...     signer_private_key_path="/path/to/private_key.pem",
      ...     logger=my_logger,
      ...     request_id="persisted-create-id", job_id=7,
      ...     target_nodes_count=2,
      ...     name="echo_bot",
      ...     message_handler=my_message_handler,
      ...     telegram_bot_token="123456:ABC-DEF1234ghIkl-zyx57W2v1u123ew11"
      ... )
      
      Deploy a bot with processing loop to specific nodes:
      
      >>> def handle_message(plugin, message):
      ...     # Custom message handling logic
      ...     if message.lower() == "status":
      ...         return "Bot is running!"
      ...     return "Hello from the edge!"
      ...
      >>> def background_processor(plugin):
      ...     # Background processing task
      ...     plugin.log("Processing task executed")
      ...
      >>> response = session.deeploy_simple_telegram_bot(
      ...     signer_private_key_path="/path/to/key.pem",
      ...     logger=my_logger,
      ...     request_id="persisted-create-id", job_id=7,
      ...     target_nodes=["node1_address", "node2_address"],
      ...     name="smart_bot",
      ...     message_handler=handle_message,
      ...     processing_handler=background_processor,
      ...     telegram_bot_name="MySmartBot"
      ... )

      """

      if target_nodes_count == 0 and len(target_nodes) == 0:
        raise ValueError("You must specify at least one target node to deploy the container app.")

      #####################################################

      assert callable(message_handler), "The `message_handler` method parameter must be provided."

      if telegram_bot_token is None:
        telegram_bot_token = os.getenv(telegram_bot_token_env_key)
        if telegram_bot_token is None:
          message = f"Warning! No Telegram bot token provided as via env '{telegram_bot_token_env_key}' or explicitly as `telegram_bot_token` param."
          raise ValueError(message)

      if telegram_bot_name is None:
        telegram_bot_name = os.getenv(telegram_bot_name_env_key, name)
        if telegram_bot_name is None:
          message = f"Warning! No Telegram bot name provided as via env '{telegram_bot_name_env_key}' or explicitly as `telegram_bot_name` param."
          raise ValueError(message)

      base_code_checker_inst = BaseCodeChecker()

      func_name, func_args, func_base64_code = base_code_checker_inst._get_method_data(message_handler)

      proc_func_args, proc_func_base64_code = [], None
      if processing_handler is not None:
        _, proc_func_args, proc_func_base64_code = base_code_checker_inst._get_method_data(processing_handler)

      if len(func_args) != 2:
        raise ValueError("The message handler function must have exactly 3 arguments: `plugin`, `message` and `user`.")

      self.P(f"Creating telegram bot {telegram_bot_name}...", color='b')


      #####################################################
      app_params = {
        DEEPLOY_CT.DEEPLOY_KEYS.APP_PARAMS_TELEGRAM_BOT_TOKEN: telegram_bot_token,
        DEEPLOY_CT.DEEPLOY_KEYS.APP_PARAMS_TELEGRAM_BOT_NAME: telegram_bot_name,
        DEEPLOY_CT.DEEPLOY_KEYS.APP_PARAMS_MESSAGE_HANDLER: func_base64_code,
        DEEPLOY_CT.DEEPLOY_KEYS.APP_PARAMS_MESSAGE_HANDLER_ARGS: func_args,  # mandatory message and user
        DEEPLOY_CT.DEEPLOY_KEYS.APP_PARAMS_MESSAGE_HANDLER_NAME: func_name,  # not mandatory
        DEEPLOY_CT.DEEPLOY_KEYS.APP_PARAMS_PROCESSING_HANDLER: proc_func_base64_code,  # not mandatory
        DEEPLOY_CT.DEEPLOY_KEYS.APP_PARAMS_PROCESSING_HANDLER_ARGS: proc_func_args,  # not mandatory
      }

      api_base_url, request_body = self.__generate_deeploy_request(
        logger=logger,
        signer_private_key_path=signer_private_key_path,
        signer_private_key_password=signer_private_key_password,
        app_alias=name,
        signature=signature,
        target_nodes=target_nodes,
        target_nodes_count=target_nodes_count,
        app_params=app_params,
        request_params={"request_id": request_id, "job_id": job_id},
      )


      return self.__post_deeploy_request(
        api_base_url, DEEPLOY_CT.DEEPLOY_REQUEST_PATHS.CREATE_PIPELINE,
        request_body, request_timeout,
      )


    def deeploy_custom_code(self,
                            signer_private_key_path: str,
                            logger,
                            request_id: str,
                            job_id: int,
                            custom_code=None,
                            target_nodes=[],
                            target_nodes_count=0,
                            signer_private_key_password='',
                            name="deeploy_custom_code",
                            signature=PLUGIN_SIGNATURES.CUSTOM_EXEC_01,
                            config={},
                            request_timeout=(10, 30),
                            ):
      """
      Deploy custom Python code on the Ratio1 Edge Protocol network using the Deeploy API.
      HTTP 202 returns a durable operation_id, not workload readiness. Persist
      request_id before calling and reuse it after timeout or lost acceptance;
      poll deeploy_get_deployment_status for execution and recovery progress.

      Parameters
      ----------
      request_id : str
          Caller-persisted stable mutation identity, reused after uncertain acceptance.
      job_id : int
          Existing paid job to deploy.
      request_timeout : float or tuple
          HTTP connect/read timeout, default (10, 30) seconds.
      signer_private_key_path : str
          Path to the PEM file containing the private key used for signing the deployment request
          
      logger : Logger
          Logger instance for recording deployment activities and errors
          
      custom_code : callable
          Python function to deploy. Must be a callable function that will be serialized and deployed to edge nodes.
          The function will be validated for syntax errors before deployment.
          
      target_nodes : list, optional
          List of specific node addresses to deploy the custom code to.
          If empty, uses target_nodes_count instead. Defaults to []
          
      target_nodes_count : int, optional
          Number of nodes to deploy to when target_nodes is not specified. Defaults to 0
          
      signer_private_key_password : str, optional
          Password for the private key file if it's encrypted. Defaults to ''
          
      name : str, optional
          Application alias/name for identification. Defaults to "deeploy_custom_code"
          
      signature : str, optional
          The signature of the plugin that will be used. Defaults to PLUGIN_SIGNATURES.CUSTOM_EXEC_01
          
      config : dict, optional
          Additional configuration parameters to pass to the deployed custom code.
          These parameters will be available to the custom code at runtime. Defaults to {}

      Returns
      -------
      dict
          JSON response from the Deeploy API containing deployment status and details

      """
      if target_nodes_count == 0 and len(target_nodes) == 0:
        raise ValueError("You must specify at least one target node to deploy the container app.")

      #####################################################

      assert callable(custom_code), "The `custom_code` method parameter must be provided."

      base_code_checker_inst = BaseCodeChecker()

      plain_code = base_code_checker_inst.get_function_source_code(custom_code)
      custom_code_base64, error_messages = base_code_checker_inst.code_to_base64(plain_code, return_errors=True)
      if error_messages:
        raise ValueError(f"Custom code has errors: {error_messages}")
      #####################################################
      app_params = {
        DEEPLOY_CT.DEEPLOY_KEYS.APP_PARAMS_CODE: custom_code_base64,
        **config
      }

      api_base_url, request_body = self.__generate_deeploy_request(
        logger=logger,
        signer_private_key_path=signer_private_key_path,
        signer_private_key_password=signer_private_key_password,
        app_alias=name,
        signature=signature,
        target_nodes=target_nodes,
        target_nodes_count=target_nodes_count,
        app_params=app_params,
        request_params={"request_id": request_id, "job_id": job_id},
      )

      return self.__post_deeploy_request(
        api_base_url, DEEPLOY_CT.DEEPLOY_REQUEST_PATHS.CREATE_PIPELINE,
        request_body, request_timeout,
      )


    def deeploy_close(self, logger, signer_private_key_path: str,
                      app_id: str, request_id: str, job_id: int, expected_revision: int,
                      signer_private_key_password='', request_timeout=(10, 30)):
      """Accept deletion of an entire job and return its durable operation.

      Parameters
      ----------
      logger : Logger
          SDK logger used by the request signer.
      signer_private_key_path, signer_private_key_password : str
          Signing key path and optional password.
      app_id : str
          Current application identifier.
      request_id : str
          Caller-persisted identity. Reuse exactly this ID after uncertain acceptance.
      job_id : int
          Paid job whose entire placement will be stopped.
      expected_revision : int
          Revision of the current pipeline, or 0 for an existing pipeline
          without revision metadata. Stale mutations are rejected by Deeploy.
      request_timeout : float or tuple
          Bounded HTTP timeout, defaulting to 10 seconds to connect and 30 to read.

      Returns
      -------
      dict
          HTTP 202 acceptance containing operation_id; poll until cleanup completes.
          Acceptance does not mean workloads have stopped. Partial deletion is unsupported.
      """
      if type(expected_revision) is not int or expected_revision < 0:
        raise ValueError("expected_revision must be a nonnegative integer.")
      api_base_url, request_body = self.__generate_deeploy_request(
        logger=logger, signer_private_key_path=signer_private_key_path,
        signer_private_key_password=signer_private_key_password,
        request_params={"app_id": app_id, "request_id": request_id,
                        "job_id": job_id, "expected_revision": expected_revision},
      )
      return self.__post_deeploy_request(
        api_base_url, DEEPLOY_CT.DEEPLOY_REQUEST_PATHS.DELETE_PIPELINE,
        request_body, request_timeout,
      )

    def deeploy_get_read_auth(self, logger, signer_private_key_path,
                              signer_private_key_password=''):
      """Sign the nonce-only envelope once for repeated status reads.

      Parameters
      ----------
      logger : Logger
          SDK logger used by the request signer.
      signer_private_key_path, signer_private_key_password : str
          Signing key path and optional password.

      Returns
      -------
      tuple
          Configured API base URL and reusable signed auth dictionary. Pass these
          to deeploy_get_deployment_status; renew auth when the API returns 401.
      """
      url, body = self.__generate_deeploy_request(
        logger, signer_private_key_path, signer_private_key_password,
      )
      return url, body[DEEPLOY_CT.DEEPLOY_KEYS.REQUEST]

    def deeploy_get_deployment_status(self, api_base_url, auth, *, operation_id=None,
                                      job_id=None, request_id=None, kind=None,
                                      events_limit=None, after_event_cursor=None,
                                      request_timeout=(10, 30)):
      """Read operation progress from any Deeploy oracle using reusable auth.

      Parameters
      ----------
      api_base_url : str
          Selected oracle URL, including its Deeploy API base path.
      auth : dict
          Nonce-only signed dictionary returned by deeploy_get_read_auth.
      operation_id, request_id : str, optional
          Select an operation directly or recover an uncertain acceptance using
          request_id plus job_id and kind. Omit both to read the job's latest operation.
      job_id : int, optional
          Job selector or scope for request_id lookup.
      kind : str, optional
          Operation kind when recovering an uncertain acceptance.
      events_limit : int, optional
          Maximum recent events requested from the server.
      after_event_cursor : int, optional
          Resume the event page after this server-provided cursor.
      request_timeout : float or tuple
          Bounded HTTP connect/read timeout.

      Returns
      -------
      dict
          Progress, per-node state, recovery and freshness. Polling transport errors
          do not indicate deployment failure; keep the last observed operation.
      """
      if operation_id and request_id:
        raise ValueError("Choose operation_id or request_id, not both.")
      if not operation_id and not request_id and job_id is None:
        raise ValueError("operation_id, request_id or job_id is required.")
      if request_id and (job_id is None or kind is None):
        raise ValueError("request_id lookup requires job_id and kind.")
      if set(auth) != {"nonce", "EE_ETH_SIGN", "EE_ETH_SENDER"}:
        raise ValueError("auth must be a signed nonce-only Deeploy envelope.")
      request = dict(auth)
      request.update({key: value for key, value in dict(
        operation_id=operation_id, job_id=job_id, request_id=request_id, kind=kind,
        events_limit=events_limit, after_event_cursor=after_event_cursor,
      ).items() if value is not None})
      return self.__post_deeploy_request(
        api_base_url, DEEPLOY_CT.DEEPLOY_REQUEST_PATHS.GET_DEPLOYMENT_STATUS,
        {DEEPLOY_CT.DEEPLOY_KEYS.REQUEST: request}, request_timeout,
      )

    def __post_deeploy_request(self, api_base_url, endpoint, body, request_timeout):
      """Send one bounded HTTP request without retrying a mutation implicitly.

      Parameters
      ----------
      api_base_url, endpoint : str
          Deeploy destination and endpoint name.
      body : dict
          Signed request envelope.
      request_timeout : float or tuple
          Positive finite connect/read timeout, required for every request.

      Returns
      -------
      dict
          API JSON, including HTTP 202 acceptance. HTTP failures remain exceptions
          so callers can distinguish admission uncertainty from operation failure.
      """
      import math
      timeouts = request_timeout if isinstance(request_timeout, tuple) else (request_timeout,)
      if not timeouts or any(isinstance(value, bool) or not isinstance(value, (int, float))
                             or not math.isfinite(value) or value <= 0 for value in timeouts):
        raise ValueError("request_timeout must contain positive finite seconds.")
      response = requests.post(f"{api_base_url.rstrip('/')}/{endpoint}", json=body,
                               timeout=request_timeout)
      response.raise_for_status()
      return response.json()

    def __generate_deeploy_request(self,
                                   logger,
                                   signer_private_key_path,
                                   signer_private_key_password,
                                   app_alias=None,
                                   signature=None,
                                   target_nodes=None,
                                   target_nodes_count=0,
                                   app_params={},
                                   request_params={}):
      """
      Generate a signed Deeploy API request for deploying applications to edge nodes.
      
      This method creates a properly formatted and cryptographically signed request
      that can be sent to the Deeploy API for deploying various types of applications
      (containers, custom code, Telegram bots, etc.) to the Ratio1 Edge Protocol network.

      Parameters
      ----------
      logger : Logger
          Logger instance for recording request generation activities and errors
          
      signer_private_key_path : str
          Path to the PEM file containing the private key used for signing the request
          
      signer_private_key_password : str
          Password for the private key file if it's encrypted
          
      app_alias : str, optional
          Application alias/name for identification in the Deeploy system.
          Required for creation requests, not needed for deletion or query operations.
          Defaults to None
          
      signature : str, optional
          The plugin signature that identifies the type of application to deploy
          (e.g., CONTAINER_APP_RUNNER, TELEGRAM_BASIC_BOT_01, CUSTOM_EXEC_01).
          Required for creation requests, not needed for deletion or query operations.
          Defaults to None
          
      target_nodes : list, optional
          List of specific node addresses to deploy the application to.
          If empty, uses target_nodes_count instead.
          Required for creation requests, optional for other operations.
          Defaults to None
          
      target_nodes_count : int, optional
          Number of nodes to deploy to when target_nodes is not specified.
          Used when you want Deeploy to automatically select nodes.
          Defaults to 0
          
      app_params : dict, optional
          Application-specific parameters that will be passed to the deployed application.
          These parameters vary depending on the application type and signature.
          Defaults to {}
          
      request_params : dict, optional
          Additional parameters to include in the request payload.
          These are typically metadata or configuration options for the deployment process.
          Defaults to {}

      Returns
      -------
      tuple
          A tuple containing (api_base_url, request_body) where:
          - api_base_url (str): The base URL for the Deeploy API endpoint
          - request_body (dict): The complete signed request payload ready for HTTP transmission

      Examples
      --------
      Generate a request for deploying a container application:
      
      >>> api_url, request = session.__generate_deeploy_request(
      ...     logger=my_logger,
      ...     signer_private_key_path="/path/to/private_key.pem",
      ...     signer_private_key_password="",
      ...     app_alias="my_web_app",
      ...     signature="CONTAINER_APP_RUNNER",
      ...     target_nodes=["node1_address", "node2_address"],
      ...     target_nodes_count=0,
      ...     app_params={"image": "nginx:latest", "port": 80},
      ...     request_params={"request_id": "persisted-create-id", "job_id": 7}
      ... )
      
      Generate a request for deleting an application (no signature/app_alias needed):
      
      >>> api_url, request = session.__generate_deeploy_request(
      ...     logger=my_logger,
      ...     signer_private_key_path="/path/to/private_key.pem",
      ...     signer_private_key_password="",
      ...     request_params={"app_id": "my_app_12345", "job_id": 7,
      ...                     "request_id": "persisted-delete-id", "expected_revision": 1}
      ... )
      """

      if request_params:
        request_id = request_params.get("request_id")
        if not isinstance(request_id, str) or not request_id.strip():
          raise ValueError("A caller-persisted request_id is required.")
        if type(request_params.get("job_id")) is not int or request_params["job_id"] < 0:
          raise ValueError("job_id must be a nonnegative integer.")
      request_body = {DEEPLOY_CT.DEEPLOY_KEYS.REQUEST: dict(request_params)}
      if signature is not None:
        request_body[DEEPLOY_CT.DEEPLOY_KEYS.REQUEST][DEEPLOY_CT.DEEPLOY_KEYS.TARGET_NODES_COUNT] = target_nodes_count

      # Add creation-specific fields only if provided
      if app_alias is not None:
        request_body[DEEPLOY_CT.DEEPLOY_KEYS.REQUEST][DEEPLOY_CT.DEEPLOY_KEYS.APP_ALIAS] = app_alias
      if signature is not None:
        request_body[DEEPLOY_CT.DEEPLOY_KEYS.REQUEST][DEEPLOY_CT.DEEPLOY_KEYS.PLUGIN_SIGNATURE] = signature
      if target_nodes is not None:
        request_body[DEEPLOY_CT.DEEPLOY_KEYS.REQUEST][DEEPLOY_CT.DEEPLOY_KEYS.TARGET_NODES] = target_nodes
      if app_params:
        request_body[DEEPLOY_CT.DEEPLOY_KEYS.REQUEST][DEEPLOY_CT.DEEPLOY_KEYS.APP_PARAMS] = app_params

      # Check if PK exists
      if not os.path.isfile(signer_private_key_path):
        raise ValueError("Private key path is not valid.")

      # Create a block engine instance with the private key
      block_engine = DefaultBlockEngine(
        log=logger,
        name="deeploy_request_block_engine",
        config={
          BCct.K_PEM_FILE: signer_private_key_path,
          BCct.K_PASSWORD: signer_private_key_password,
        }
      )

      # Set the nonce for the request
      nonce = f"0x{int(time.time() * 1000):x}"
      request_body[DEEPLOY_CT.DEEPLOY_KEYS.REQUEST][DEEPLOY_CT.DEEPLOY_KEYS.NONCE] = nonce

      # Sign the payload using eth_sign_payload
      block_engine.eth_sign_payload(
        payload=request_body[DEEPLOY_CT.DEEPLOY_KEYS.REQUEST],
        indent=1,
        no_hash=True,
        message_prefix="Please sign this message for Deeploy: "
      )

      _, api_base_url = self.__validate_deeploy_network_and_get_api_url(block_engine)
      return api_base_url, request_body

    def __is_assets_valid(self, assets, mandatory=True, raise_exception=True, default_field_values=None):
      if assets is None:
        if mandatory:
          msg = "Assets field is mandatory, but was not specified."
          self.log.P(msg, color='r', show=True)
          if raise_exception:
            raise ValueError(msg)
          else:
            return False
        # endif mandatory
        return True
      # endif assets is None
      if not isinstance(assets, dict):
        return False

      # Fill in default values.
      if not isinstance(default_field_values, dict):
        default_field_values = {}
      assets = {**default_field_values, **assets}

      mandatory_fields = [
        "url",
        "operation",
        "asset_filter",
      ]
      non_mandatory_fields = [
        "username",
        "token",
      ]
      for field in mandatory_fields:
        field_value = assets.get(field, None)
        if not isinstance(field_value, str):
          msg = f"Assets field '{field}' is mandatory and should be a string, instead got {type(field_value)}."
          self.log.P(msg, color='r', show=True)
          if raise_exception:
            raise ValueError(msg)
          else:
            return False
      # endfor mandatory fields
      missing_fields = []
      for field in non_mandatory_fields:
        field_value = assets.get(field, None)
        if field_value is None:
          # Not specified.
          missing_fields.append(field)
        elif not isinstance(assets[field], str):
          # Invalid type.
          msg = (f"Assets field '{field}' is optional, but if specified it should be a string.\n"
                 f"Got instead {type(field_value)}.")
          self.log.P(msg, color='r', show=True)
          if raise_exception:
            raise ValueError(msg)
          else:
            return False
        # endif invalid type
      # endfor non-mandatory fields
      if len(missing_fields) > 0:
        msg = (f"Warning! Assets fields {missing_fields} are missing from the `assets` object,"
               f"but are only necessary if the repository is private.")
        self.log.P(msg, color='y', show=True)
      # endif missing fields
      return True


    def __is_static_directory_valid(self, static_directory, raise_exception=True):
      if not isinstance(static_directory, str):
        msg = f"Static directory should be a string, instead got {type(static_directory)}."
        self.log.P(msg, color='r', show=True)
        if raise_exception:
          raise ValueError(msg)
        else:
          return False
      # endif not string
      if os.path.isabs(static_directory):
        msg = f"Static directory should be a relative path, instead got an absolute path."
        self.log.P(msg, color='r', show=True)
        if raise_exception:
          raise ValueError(msg)
        else:
          return False
      return True


    def create_http_server(
        self,
        *,
        node,
        name="Ratio1 HTTP Server",
        tunnel_engine="ngrok",
        tunnel_engine_enabled=True,
        ngrok_edge_label=None,
        cloudflare_token=None,
        endpoints=None,
        extra_debug=False,
        summary="Ratio1 HTTP Server created via SDK",
        description=None,
        assets=None,
        static_directory=None,
        default_route=None,
        **kwargs
    ):
      """
      Create a new HTTP server on a node.

      Parameters
      ----------


      node : str
          Address or Name of the ratio1 Edge Protocol edge node that will handle this web app.

      name : str
          Name of the web app.

      tunnel_engine : str, optional
          The tunnel engine to use for exposing the web app. Defaults to "ngrok".
          It can also be "cloudflare" for Cloudflare Tunnel.

      tunnel_engine_enabled : bool, optional
          If True, will use the specified tunnel engine to expose the web app. Defaults to True.

      ngrok_edge_label : str, optional
          The label of the edge node that will be used to expose the HTTP server. Defaults to None.

      cloudflare_token : str, optional
          The Cloudflare token to use for exposing the web app. Defaults to None.

      endpoints : list[dict], optional
          A list of dictionaries defining the endpoint configuration. Defaults to None.

      assets : dict, optional
          A dictionary defining the assets configuration. Defaults to None.

      static_directory : str, optional
          The path to the static directory. Defaults to None.

      default_route : str, optional
          The default route. Defaults to None.

      Returns
      -------
      tuple
          `Pipeline` and a `Instance` objects tuple.
      """
      self.__is_assets_valid(assets, mandatory=True, default_field_values={"operation": "release_asset"})
      static_directory = static_directory or '.'
      self.__is_static_directory_valid(static_directory, raise_exception=True)
      endpoints = self.__maybe_add_root_endpoint(endpoints)
      kwargs = self.maybe_clean_kwargs(
        _kwargs=kwargs,
        caller_method_name="create_http_server",
        solver_method_name="create_web_app",
        parameters_to_remove=["signature"]
      )
      return self.create_web_app(
        node=node,
        name=name,
        signature=PLUGIN_SIGNATURES.GENERIC_HTTP_SERVER,
        tunnel_engine=tunnel_engine,
        tunnel_engine_enabled=tunnel_engine_enabled,
        cloudflare_token=cloudflare_token,
        ngrok_edge_label=ngrok_edge_label,
        endpoints=endpoints,
        extra_debug=extra_debug,
        summary=summary,
        description=description,
        assets=assets,
        static_directory=static_directory,
        default_route=default_route,
        **kwargs
      )

    
    def create_and_deploy_balanced_web_app(
      self,
      *,
      nodes,
      name,
      ngrok_edge_label=None,
      cloudflare_token=None,
      tunnel_engine="ngrok",
      signature=PLUGIN_SIGNATURES.GENERIC_WEB_APP,
      endpoints=None,
      extra_debug=False,
      **kwargs
    ):
      """
      Create a new web app on a list of nodes.

      IMPORTANT:
        The web app will be exposed using ngrok from multiple nodes that all will share the
        same edge label so the ngrok_edge_label is mandatory.

      Parameters
      ----------

      nodes : list
          List of addresses or Names of the ratio1 Edge Protocol edge nodes that will handle this web app.

      name : str
          Name of the web app.

      signature : str
          The signature of the plugin that will be used. Defaults to PLUGIN_SIGNATURES.CUSTOM_WEBAPI_01.

      ngrok_edge_label : str
          The label of the edge node that will be used to expose the web app. This is mandatory due to the fact
          that the web app will be exposed using ngrok from multiple nodes that all will share the same edge label.

      cloudflare_token : str, optional
          The Cloudflare token to use for exposing the web app. Defaults to None.

      tunnel_engine : str, optional
          The tunnel engine to use for exposing the web app. Defaults to "ngrok".
          It can also be "cloudflare" for Cloudflare Tunnel.

      endpoints : list[dict], optional
          A list of dictionaries defining the endpoint configuration. Defaults to None.



      """

      ngrok_use_api = kwargs.pop('ngrok_use_api', True)

      if tunnel_engine == "ngrok" and ngrok_edge_label is None:
        err_msg = f"The `ngrok_edge_label` parameter is mandatory when creating a balanced web app tunneled with ngrok."
        err_msg += "This is needed in order for all instances to respond to the same URL."
        raise ValueError(err_msg)
      elif tunnel_engine == "cloudflare" and cloudflare_token is None:
        err_msg = f"The `cloudflare_token` parameter is mandatory when creating a balanced web app tunneled with cloudflare."
        err_msg += "This is needed in order for all instances to respond to the same URL."
        raise ValueError(err_msg)
      # endif ngrok used and ngrok_edge_label is None

      kwargs = self.maybe_clean_kwargs(
        _kwargs=kwargs,
        caller_method_name="create_and_deploy_balanced_web_app",
        solver_method_name="create_web_app",
        parameters_to_remove=[
          "tunnel_engine_enabled"
        ]
      )

      pipelines, instances = [], []

      for node in nodes:
        self.P("Creating web app on node {}...".format(node), color='b')

        pipeline, instance = self.create_web_app(
          node=node,
          name=name,
          signature=signature,
          tunnel_engine=tunnel_engine,
          tunnel_engine_enabled=True,
          cloudflare_token=cloudflare_token,
          ngrok_edge_label=ngrok_edge_label,
          ngrok_use_api=ngrok_use_api,
          endpoints=endpoints,
          extra_debug=extra_debug,
          **kwargs
        )
        pipeline.deploy()
        pipelines.append(pipeline)
        instances.append(instance)
      # end for
      return pipelines, instances


    def __maybe_add_root_endpoint(self, endpoints):
      """
      This will add index.html to root if it s not already present.

      Parameters
      ----------
      endpoints : list[dict]
          The list of endpoint routings.

      Returns
      -------
      list[dict]
          The list of endpoint routings with the root endpoint added if it was not already present.
      """
      default_root_endpoint_routing = {
        "endpoint_type": "html",
        "web_app_file_name": "index.html",
        "endpoint_route": "/",
      }
      if endpoints is None:
        return [default_root_endpoint_routing]
      has_root = False
      for endpoint in endpoints:
        if endpoint.get("endpoint_route", None) == "/":
          has_root = True
          break
      # end for
      if not has_root:
        endpoints.append(default_root_endpoint_routing)
      return endpoints


    def create_and_deploy_balanced_http_server(
        self,
        *,
        nodes,
        name="Ratio1 HTTP Server",
        ngrok_edge_label=None,
        cloudflare_token=None,
        tunnel_engine="ngrok",
        endpoints=None,
        extra_debug=False,
        summary="Ratio1 HTTP Server created via SDK",
        description=None,
        assets=None,
        static_directory=None,
        default_route=None,
        **kwargs
    ):
      """
      Create a new HTTP server on a list of nodes.

      Parameters
      ----------

      nodes : list
          List of addresses or Names of the ratio1 Edge Protocol edge nodes that will handle this HTTP server.

      name : str
          Name of the HTTP server.

      ngrok_edge_label : str, optional
          The label of the edge node that will be used to expose the HTTP server. Defaults to None.

      endpoints : list[dict], optional
          A list of dictionaries defining the endpoint configuration. Defaults to None.

      assets : dict, optional
          A dictionary defining the assets configuration. Defaults to None.

      static_directory : str, optional
          The path to the static directory. Defaults to None.

      default_route : str, optional
          The default route. Defaults to None.

      Returns
      -------
      tuple
          `Pipeline` and a `Instance` objects tuple.
      """
      self.__is_assets_valid(assets, mandatory=True, default_field_values={"operation": "release_asset"})
      static_directory = static_directory or '.'
      self.__is_static_directory_valid(static_directory, raise_exception=True)
      endpoints = self.__maybe_add_root_endpoint(endpoints)
      return self.create_and_deploy_balanced_web_app(
        nodes=nodes,
        name=name,
        signature=PLUGIN_SIGNATURES.GENERIC_HTTP_SERVER,
        tunnel_engine=tunnel_engine,
        cloudflare_token=cloudflare_token,
        ngrok_edge_label=ngrok_edge_label,
        endpoints=endpoints,
        extra_debug=extra_debug,
        summary=summary,
        description=description,
        assets=assets,
        static_directory=static_directory,
        default_route=default_route,
        **kwargs
      )


    def create_telegram_simple_bot(
      self,
      *,
      node,
      name,
      signature=PLUGIN_SIGNATURES.TELEGRAM_BASIC_BOT_01,
      message_handler=None,
      processing_handler=None,
      telegram_bot_token=None,
      telegram_bot_token_env_key=ENVIRONMENT.TELEGRAM_BOT_TOKEN_ENV_KEY,
      telegram_bot_name=None,
      telegram_bot_name_env_key=ENVIRONMENT.TELEGRAM_BOT_NAME_ENV_KEY,
      instance_id=None,
      **kwargs
    ):
      """
      Create a new basic Telegram bot on a node.
      
      Parameters
      ----------
      
      node : str
          Address or Name of the ratio1 Edge Protocol edge node that will handle this Telegram bot.
          
      name : str
          Name of the Telegram bot. 
          
      signature : str, optional 
          The signature of the plugin that will be used. Defaults to PLUGIN_SIGNATURES.TELEGRAM_BASIC_BOT_01.
          
      message_handler : callable, optional  
          The message handler function that will be called when a message is received. Defaults to None.

      processing_handler : callable, optional
          The processor handler function that will be called in a processing loop within the
          Telegram bot plugin in parallel with the message handler. Defaults to None.

      telegram_bot_token : str, optional  
          The Telegram bot token. Defaults to None.
          
      telegram_bot_token_env_key : str, optional
          The environment variable key that holds the Telegram bot token. Defaults to ENVIRONMENT.TELEGRAM_BOT_TOKEN_ENV_KEY.
          
      telegram_bot_name : str, optional
          The Telegram bot name. Defaults to None.
          
      telegram_bot_name_env_key : str, optional 
          The environment variable key that holds the Telegram bot name. Defaults to ENVIRONMENT.TELEGRAM_BOT_NAME_ENV_KEY.

      instance_id : str, optional
          Stable plugin instance id. When omitted, a unique id is generated as before.
          
      Returns
      -------
      tuple 
          `Pipeline` and a `Instance` objects tuple.
      """
      assert callable(message_handler), "The `message_handler` method parameter must be provided."
      
      if telegram_bot_token is None:
        telegram_bot_token = os.getenv(telegram_bot_token_env_key)
        if telegram_bot_token is None:
          message = f"Warning! No Telegram bot token provided as via env '{telegram_bot_token_env_key}' or explicitly as `telegram_bot_token` param."
          raise ValueError(message)
        
      if telegram_bot_name is None:
        telegram_bot_name = os.getenv(telegram_bot_name_env_key, name)
        if telegram_bot_name is None:
          message = f"Warning! No Telegram bot name provided as via env '{telegram_bot_name_env_key}' or explicitly as `telegram_bot_name` param."
          raise ValueError(message)
      

      pipeline: Pipeline = self.create_pipeline(
        node=node,
        name=name,
        # default TYPE is "Void"
      )
      
      func_name, func_args, func_base64_code = pipeline._get_method_data(message_handler)
      
      proc_func_args, proc_func_base64_code =[], None
      if processing_handler is not None:
        _, proc_func_args, proc_func_base64_code = pipeline._get_method_data(processing_handler)

      if len(func_args) != 3:
        raise ValueError("The message handler function must have exactly 4 arguments: `plugin`, `message`, `user` and `chat_id`.")
      
      obfuscated_token = telegram_bot_token[:4] + "*" * (len(telegram_bot_token) - 4)      
      self.P(f"Creating telegram bot {telegram_bot_name} with token {obfuscated_token}...", color='b')      
      instance = pipeline.create_plugin_instance(
        signature=signature,
        instance_id=instance_id or self.log.get_unique_id(),
        telegram_bot_token=telegram_bot_token,
        telegram_bot_name=telegram_bot_name,
        message_handler=func_base64_code,
        message_handler_args=func_args, # mandatory message and user
        message_handler_name=func_name, # not mandatory
        processing_handler=proc_func_base64_code, # not mandatory
        processing_handler_args=proc_func_args, # not mandatory
        **kwargs
      )      
      return pipeline, instance
    
    
    def create_telegram_conversational_bot(
      self,
      *,
      node,
      name,
      signature=PLUGIN_SIGNATURES.TELEGRAM_CONVERSATIONAL_BOT_01,
      telegram_bot_token=None,
      telegram_bot_token_env_key=ENVIRONMENT.TELEGRAM_BOT_TOKEN_ENV_KEY,
      telegram_bot_name=None,
      telegram_bot_name_env_key=ENVIRONMENT.TELEGRAM_BOT_NAME_ENV_KEY,      
      processing_handler=None,
      system_prompt=None,
      agent_type="API",
      api_token_env_key=ENVIRONMENT.TELEGRAM_API_AGENT_TOKEN_ENV_KEY,
      api_token=None,
      rag_source_url=None,
      **kwargs
    ):
      
      """
      Create a new conversational Telegram bot on a node.
      
      Parameters
      ----------
      
      node : str
          Address or Name of the ratio1 Edge Protocol edge node that will handle this Telegram bot.
          
      name : str
          Name of the Telegram bot. 
          
      signature : str, optional 
          The signature of the plugin that will be used. Defaults to PLUGIN_SIGNATURES.TELEGRAM_BASIC_BOT_01.
          
      telegram_bot_token : str, optional  
          The Telegram bot token. Defaults to None.
          
      telegram_bot_token_env_key : str, optional
          The environment variable key that holds the Telegram bot token. Defaults to ENVIRONMENT.TELEGRAM_BOT_TOKEN_ENV_KEY.
          
      telegram_bot_name : str, optional
          The Telegram bot name. Defaults to None.
          
      telegram_bot_name_env_key : str, optional 
          The environment variable key that holds the Telegram bot name. Defaults to ENVIRONMENT.TELEGRAM_BOT_NAME_ENV_KEY.
          
      system_prompt : str, optional
          The system prompt. Defaults to None.
          
      agent_type : str, optional
          The agent type. Defaults to "API".
          
      api_token_env_key : str, optional
          The environment variable key that holds the API token. Defaults to ENVIRONMENT.TELEGRAM_API_AGENT_TOKEN_ENV_KEY.
          
      api_token : str, optional 
          The API token. Defaults to None.
          
      rag_source_url : str, optional
          The RAG database source URL upon which the bot will be able to generate responses. Defaults to None.
          
      Returns
      -------
      tuple 
          `Pipeline` and a `Instance` objects tuple.
      """      
      if agent_type == "API":
        if api_token is None:
          api_token = os.getenv(api_token_env_key)
          if api_token is None:
            message = f"Warning! No API token provided as via env {ENVIRONMENT.TELEGRAM_API_AGENT_TOKEN_ENV_KEY} or explicitly as `api_token` param."
            raise ValueError(message)
      
      if telegram_bot_token is None:
        telegram_bot_token = os.getenv(telegram_bot_token_env_key)
        if telegram_bot_token is None:
          message = f"Warning! No Telegram bot token provided as via env {ENVIRONMENT.TELEGRAM_BOT_TOKEN_ENV_KEY} or explicitly as `telegram_bot_token` param."
          raise ValueError(message)
        
      if telegram_bot_name is None:
        telegram_bot_name = os.getenv(telegram_bot_name_env_key)
        if telegram_bot_name is None:
          message = f"Warning! No Telegram bot name provided as via env {ENVIRONMENT.TELEGRAM_BOT_NAME_ENV_KEY} or explicitly as `telegram_bot_name` param."
          raise ValueError(message)

      

      pipeline: Pipeline = self.create_pipeline(
        node=node,
        name=name,
        # default TYPE is "Void"
      )

      proc_func_args, proc_func_base64_code =[], None
      if processing_handler is not None:
        _, proc_func_args, proc_func_base64_code = pipeline._get_method_data(processing_handler)
      
      
      obfuscated_token = telegram_bot_token[:4] + "*" * (len(telegram_bot_token) - 4)      
      self.P(f"Creating telegram bot {telegram_bot_name} with token {obfuscated_token}...", color='b')      
      instance = pipeline.create_plugin_instance(
        signature=signature,
        instance_id=self.log.get_unique_id(),

        telegram_bot_token=telegram_bot_token,
        telegram_bot_name=telegram_bot_name,

        processing_handler=proc_func_base64_code, # not mandatory
        processing_handler_args=proc_func_args, # not mandatory

        system_prompt=system_prompt,
        agent_type=agent_type,
        api_token=api_token,
        rag_source_url=rag_source_url,
        **kwargs
      )      
      return pipeline, instance    
    

    def broadcast_instance_command_and_wait_for_response_payload(
      self,
      instances,
      require_responses_mode="any",
      command={},
      payload=None,
      command_params=None,
      timeout=10,
      response_params_key="COMMAND_PARAMS"
    ):
      # """
      # Send a command to multiple instances and wait for the responses.
      # This method can wait until any or all of the instances respond.

      # """
      """
      Send a command to multiple instances and wait for the responses.
      This method can wait until any or all of the instances respond.

      Parameters
      ----------

      instances : list[Instance]
          The list of instances to send the command to.
      require_responses_mode : str, optional
          The mode to wait for the responses. Can be 'any' or 'all'.
          Defaults to 'any'.
      command : str | dict, optional
          The command to send. Defaults to {}.
      payload : dict, optional
          The payload to send. This contains metadata, not used by the Edge Node. Defaults to None.
      command_params : dict, optional
          The command parameters. Can be instead of `command`. Defaults to None.
      timeout : int, optional
          The timeout in seconds. Defaults to 10.
      response_params_key : str, optional
          The key in the response that contains the response parameters.
          Defaults to 'COMMAND_PARAMS'.

      Returns
      -------
      response_payload : Payload
          The response payload.
      """

      if len(instances) == 0:
        self.P("Warning! No instances provided.", color='r', verbosity=1)
        return None

      lst_result_payload = [None] * len(instances)
      uid = self.log.get_uid()

      def wait_payload_on_data(pos):
        def custom_func(pipeline, data):
          nonlocal lst_result_payload, pos
          if response_params_key in data and data[response_params_key].get("SDK_REQUEST") == uid:
            lst_result_payload[pos] = data
          return
        # end def custom_func
        return custom_func
      # end def wait_payload_on_data

      lst_attachment_instance = []
      for i, instance in enumerate(instances):
        attachment = instance.temporary_attach(on_data=wait_payload_on_data(i))
        lst_attachment_instance.append((attachment, instance))
      # end for

      if payload is None:
        payload = {}
      payload["SDK_REQUEST"] = uid

      lst_instance_transactions = []
      for instance in instances:
        instance_transactions = instance.send_instance_command(
          command=command,
          payload=payload,
          command_params=command_params,
          wait_confirmation=False,
          timeout=timeout,
        )
        lst_instance_transactions.append(instance_transactions)
      # end for send commands

      if require_responses_mode == "all":
        self.wait_for_all_sets_of_transactions(lst_instance_transactions)
      elif require_responses_mode == "any":
        self.wait_for_any_set_of_transactions(lst_instance_transactions)

      start_time = tm()

      condition_all = any([x is None for x in lst_result_payload]) and require_responses_mode == "all"
      condition_any = all([x is None for x in lst_result_payload]) and require_responses_mode == "any"
      while tm() - start_time < 3 and (condition_all or condition_any):
        sleep(0.1)
        condition_all = any([x is None for x in lst_result_payload]) and require_responses_mode == "all"
        condition_any = all([x is None for x in lst_result_payload]) and require_responses_mode == "any"
      # end while

      for attachment, instance in lst_attachment_instance:
        instance.temporary_detach(attachment)
      # end for detach

      return lst_result_payload

    def get_client_address(self):
      return self.bc_engine.address
    
    @property
    def client_address(self):
      return self.get_client_address()

    
    def get_node_whitelist(self, node):
      """
      Get the whitelist of a node.
      Parameters
      ----------
      node : str
          The address or name of the Ratio1 edge node.

      Returns
      -------
      list[str]
          The whitelist of the node.
      """
      node = self.__get_node_address(node)
      wl = self._dct_node_whitelist.get(node, [])
      res = []
      for addr in wl:
        alias = self.get_node_alias(addr)
        paddr = self.bc_engine.maybe_add_prefix(addr)
        res.append(paddr + '  ' + str(alias))
      return res


    def __wait_for_supervisors_net_mon_data(
      self, 
      supervisor=None, 
      timeout=10, 
      min_supervisors=2
    ):
      # the following loop will wait for the desired number of supervisors to appear online
      # for the current session
      start = tm()      
      self.Pd(f"Waiting for {min_supervisors} supervisors to appear online, {timeout=}...")
      result = False
      while (tm() - start) < timeout:
        if supervisor is not None:
          if supervisor in self.__current_network_statuses:
            result = True
            break
        elif len(self.__current_network_statuses) >= min_supervisors:
          result = True
          break
        sleep(0.1)
      elapsed = tm() - start      
      # end while
      # done waiting for supervisors
      return result, elapsed
      
      
    def get_all_nodes_pipelines(self):
      # TODO: Bleo inject this function in __on_hb and maybe_process_net_config and dump result
      return self._dct_online_nodes_pipelines

    
    def get_network_known_nodes(
      self, 
      timeout=10, 
      online_only=False, 
      supervisors_only=False,
      min_supervisors=2,
      allowed_only=False,
      supervisor=None,
      alias_filter=None,
      df_only=False,
      debug=False,
      eth=False,
      all_info=False,
      include_resources=False,
    ):
      """
      This function will return a Pandas dataframe  known nodes in the network based on
      all the net-mon messages received so far.
      
      Parameters
      ----------
      
      timeout : int, optional
          The maximum time to wait for the desired number of supervisors to appear online.
          Defaults to 10.
          
      online_only : bool, optional  
          If True, will return only the online nodes. Defaults to False.
      
      supervisors_only : bool, optional
          If True, will return only the supervisors. Defaults to False.
          
      min_supervisors : int, optional 
          The minimum number of supervisors to wait for. Defaults to 2.
          
      allowed_only : bool, optional 
          If True, will return only the allowed nodes. Defaults to False.
          
      supervisor : str, optional  
          The supervisor to wait for. Defaults to None.
          
      alias_filter : str, optional
          If provided, will filter the nodes by a alias partial string. Defaults to None.
          
      df_only : bool, optional
          If True, will return only the Pandas dataframe. Defaults to False.
          
          
      eth: bool, optional
          If True, will use the nodes eth addresses instead of internal. Defaults to False.
          It will also display extra info about node wallets (ETH and $R1 balances)
          
      all_info: bool, optional
          If True, will return all the information. Defaults to False.

      include_resources : bool, optional
          Include total and Deeploy-allocated CPU cores, memory and disk GiB
          in TCPU, PCPU, TRAM, PRAM, TDISK and PDISK columns, in that order.
          Missing configs are requested from selected peered nodes with one
          shared collection timeout, using ``timeout`` seconds. Missing data
          remains unknown. Defaults to False.
          
      Returns
      -------
      
      dict
          A "doct-dict" dictionary containing the report, the reporter and the number of supervisors.
            .report : DataFrame - The report containing the known nodes in the network.
            .reporter : str - The reporter of the report.
            .reporter_alias : str - The alias of the reporter.
            .nr_super : int - The number of supervisors.
            .elapsed : float - The elapsed time.
          

      
      """
      mapping = OrderedDict({
        'Address': PAYLOAD_DATA.NETMON_ADDRESS,
        'Alias'  : PAYLOAD_DATA.NETMON_EEID,
        'Seen ago' : PAYLOAD_DATA.NETMON_LAST_SEEN,
        'Version' : PAYLOAD_DATA.NETMON_NODE_VERSION,
        # 'State': PAYLOAD_DATA.NETMON_STATUS_KEY,
        'Uptime' : PAYLOAD_DATA.NETMON_UPTIME,
        # 'Last probe' : PAYLOAD_DATA.NETMON_LAST_REMOTE_TIME,
        'Zone' : PAYLOAD_DATA.NETMON_NODE_UTC,
        'Oracle' : PAYLOAD_DATA.NETMON_IS_SUPERVISOR,
        'Peered' : PAYLOAD_DATA.NETMON_WHITELIST,
        **({
          'TCPU': PAYLOAD_DATA.NETMON_NODE_TOTAL_CPU,
          'TRAM': PAYLOAD_DATA.NETMON_NODE_TOTAL_MEM,
          'TDISK': PAYLOAD_DATA.NETMON_NODE_TOTAL_DISK,
        } if include_resources else {}),
        'R1FS ID'  : PAYLOAD_DATA.NETMON_NODE_R1FS_ID,
        'R1FS On'  : PAYLOAD_DATA.NETMON_NODE_R1FS_ONLINE,
        'R1FS Relay' : PAYLOAD_DATA.NETMON_NODE_R1FS_RELAY,
        'Comm Relay' : PAYLOAD_DATA.NETMON_NODE_COMM_RELAY,
      })
      if all_info:
        mapping = OrderedDict({
          # we assign dummy integer values to the computed columns 
          # and we will filter them 
          'ETH Address': 1,
          **mapping
        })
      if eth or all_info:
        mapping = OrderedDict({
          **mapping,
          'ETH' : 2,
          '$R1' : 3,
        })        
      # end if eth or all_info
      res = OrderedDict()
      for k in mapping:
        res[k] = []

      reverse_mapping = {v: k for k, v in mapping.items()}

      result, elapsed = self.__wait_for_supervisors_net_mon_data(
        supervisor=supervisor,
        timeout=timeout,
        min_supervisors=min_supervisors,
      )
      best_super = 'ERROR'
      best_super_alias = 'ERROR'
      resource_nodes = []
      
      if len(self.__current_network_statuses) > 0:
        best_info = {}
        for supervisor, net_info in self.__current_network_statuses.items():
          if len(net_info) > len(best_info):
            best_info = net_info
            best_super = supervisor
        best_super_alias = None
        # done found best supervisor
        nodes_for_eth = []
        for _, node_info in best_info.items():
          is_online = node_info.get(PAYLOAD_DATA.NETMON_STATUS_KEY, None) == PAYLOAD_DATA.NETMON_STATUS_ONLINE
          is_supervisor = node_info.get(PAYLOAD_DATA.NETMON_IS_SUPERVISOR, False)
          # the following will get the whitelist for the current inspected  node
          # without calling self.get_allowed_nodes but instead using the netmon data
          whitelist = node_info.get(PAYLOAD_DATA.NETMON_WHITELIST, [])
          version = node_info.get(PAYLOAD_DATA.NETMON_NODE_VERSION, '0.0.0')
          client_is_allowed = self.bc_engine.contains_current_address(whitelist)          
          if allowed_only and not client_is_allowed:
            continue
          if online_only and not is_online:
            continue
          if supervisors_only and not is_supervisor:
            continue
          resource_nodes.append(node_info.get(PAYLOAD_DATA.NETMON_ADDRESS))
          for key, column in reverse_mapping.items():
            if isinstance(key, int):
              # if the key is an integer, then it is a computed column
              continue
            val = node_info.get(key, None)
            if key == PAYLOAD_DATA.NETMON_LAST_REMOTE_TIME:
              # val hols a string '2024-12-23 23:50:16.462155' and must be converted to a datetime
              val = dt.strptime(val, '%Y-%m-%d %H:%M:%S.%f')              
              val = val.replace(microsecond=0) # strip the microseconds
            elif key in [PAYLOAD_DATA.NETMON_NODE_R1FS_ID, PAYLOAD_DATA.NETMON_NODE_R1FS_RELAY]:
              val = self._shorten_addr(val)
            elif key == PAYLOAD_DATA.NETMON_LAST_SEEN:
              # convert val (seconds) to a human readable format
              val = seconds_to_short_format(val)
            elif key == PAYLOAD_DATA.NETMON_ADDRESS:
              if self.bc_engine._remove_prefix(val) == self.bc_engine._remove_prefix(best_super):
                # again self.get_node_alias(best_super) might not work if using the hb data
                best_super_alias = node_info.get(PAYLOAD_DATA.NETMON_EEID, None)
              val = self.bc_engine._add_prefix(val)
              add_balance = False
              if all_info:
                val_eth = self.bc_engine.node_address_to_eth_address(val)
                res['ETH Address'].append(val_eth)
                eth_addr = val_eth
                add_balance = True
              elif eth:
                val = self.bc_engine.node_address_to_eth_address(val)
                eth_addr = val
                add_balance = True
              if add_balance:
                nodes_for_eth.append(eth_addr)
                # eth_balance = self.bc_engine.web3_get_balance_eth(eth_addr)
                # r1_balance = self.bc_engine.web3_get_balance_r1(eth_addr)
                # res['ETH'].append(round(eth_balance,4))
                # res['$R1'].append(round(r1_balance,4))
            elif key == PAYLOAD_DATA.NETMON_WHITELIST:
              val = client_is_allowed
            elif key == PAYLOAD_DATA.NETMON_NODE_TOTAL_CPU:
              val = resource_cpu_cores(val)
            elif key in (PAYLOAD_DATA.NETMON_NODE_TOTAL_MEM, PAYLOAD_DATA.NETMON_NODE_TOTAL_DISK):
              val = resource_size_gib(val, default_unit='g')
            elif key in [PAYLOAD_DATA.NETMON_STATUS_KEY, PAYLOAD_DATA.NETMON_NODE_VERSION]:
              val = val.split(' ')[0]
            res[column].append(val)                        
        # end for
        if len(nodes_for_eth) > 0:
          balances = self.bc_engine.web3_get_addresses_balances(nodes_for_eth)
          self.P("Executed web3_get_addresses_balances: {}".format(balances))
          for _addr in nodes_for_eth:
            eth_balance = balances[_addr]['ethBalance']
            r1_balance = balances[_addr]['r1Balance']
            res['ETH'].append(round(eth_balance,4))
            res['$R1'].append(round(r1_balance,4))
          # end for
        # end if
      # end if
      
      pd.options.display.float_format = '{:.1f}'.format
      df_res = pd.DataFrame(res)
      if alias_filter is not None:
        df_res = df_res[df_res['Alias'].str.contains(alias_filter, case=False, na=False)]
      if include_resources:
        # Keep transport addresses separate from ETH display addresses, and
        # fetch only the filtered peered nodes with missing configurations.
        selected_nodes = [resource_nodes[index] for index in df_res.index]
        pending = [
          node for node, peered in zip(selected_nodes, df_res['Peered'])
          if peered and self._dct_online_nodes_pipelines.get(node) is None
        ]
        if pending and timeout > 0:
          self.__request_pipelines_from_net_config_monitor(pending, force=True)
          deadline = tm() + timeout
          while pending:
            pending = [node for node in pending if self._dct_online_nodes_pipelines.get(node) is None]
            remaining = deadline - tm()
            if not pending or remaining <= 0:
              break
            sleep(min(0.1, remaining))
        allocations = [
          pipeline_allocations(self._dct_online_nodes_pipelines.get(node))
          for node in selected_nodes
        ]
        df_res.insert(df_res.columns.get_loc('TCPU') + 1, 'PCPU', [item[0] for item in allocations])
        df_res.insert(df_res.columns.get_loc('TRAM') + 1, 'PRAM', [item[1] for item in allocations])
        df_res.insert(df_res.columns.get_loc('TDISK') + 1, 'PDISK', [item[2] for item in allocations])
      if not all_info:
        DROPPABLE = ['State', 'Last probe', 'R1FS ID', "Zone"]
        to_drop = [x for x in DROPPABLE if x in df_res.columns]
        if to_drop:
          df_res = df_res.drop(
            columns=to_drop
          )
      # endif not all_info filter some columns
      dct_result = _DotDict({
        SESSION_CT.NETSTATS_REPORT : df_res,
        SESSION_CT.NETSTATS_REPORTER : best_super,
        SESSION_CT.NETSTATS_REPORTER_ALIAS : best_super_alias,
        SESSION_CT.NETSTATS_NR_SUPERVISORS : len(self.__current_network_statuses),
        SESSION_CT.NETSTATS_ELAPSED : elapsed,
      })
      if debug:
        self.P(f"Peering:\n{json.dumps(self._dct_can_send_to_node, indent=2)}", color='y')
        self.P(f"Used netmon data from {best_super} ({best_super_alias}):\n{json.dumps(best_info, indent=2)}", color='y')
      if df_only:
        return dct_result[SESSION_CT.NETSTATS_REPORT]
      return dct_result


  def date_to_readable(self, date, check_none=False, start_time=None, pending_threshold=SHOW_PENDING_THRESHOLD):
    """
    Convert a date to a human-readable format.

    Parameters
    ----------

    date : str
        The date to convert.
    check_none : bool, optional
        If True, and the date is None it will check if too much time passed from the start time.
        If too much time passed, it will return 'Error!', otherwise, it will return 'Pending'.
        If False, it will return 'Never' if the date is None.
        Defaults to False.
    start_time : str, optional
        The start time to compare with the date in case it is None. Defaults to None.
    pending_threshold : int, optional
        The threshold in seconds to consider a date as pending. Defaults to SHOW_PENDING_THRESHOLD.
        If the time passed since start_time is greater than pending_threshold and
        check_none is set to True, it will return 'Error!'.

    Returns
    -------

    str
        The human-readable date.
    """
    if date is None:
      if not check_none or start_time is None:
        return 'Never'
      # endif not check_none
      start_dt = self.log.str_to_date(start_time, fmt='%Y-%m-%d %H:%M:%S.%f')
      since_start = (dt.now() - start_dt).total_seconds()
      if since_start > pending_threshold:
        return 'Error!'
      return 'Pending'
    # endif date is None
    if date.startswith('1970'):
      return 'Never'
    if '.' in date:
      date = date.split('.')[0]
    return date


  def get_nodes_apps(
    self, 
    node=None, 
    alias_filter=None,
    app_filter=None,
    supervisors_only=False,
    owner=None, 
    show_full=False, 
    as_json=False, 
    show_errors=False, 
    as_df=False,
    timeout=15,
  ):
    """
    Get the workload status of a node.
    
    Parameters
    ----------

    node : str, optional
        The address or name of the ratio1 Edge Protocol edge node. Defaults to None.

    alias_filter : str, optional
        A case-insensitive substring filter applied to node aliases when no
        explicit node is provided. Defaults to None.

    app_filter : str, optional
        A case-insensitive substring filter applied to application names and
        plugin signatures. Defaults to None.

    supervisors_only : bool, optional
        If True and no explicit node is provided, inspect only active
        supervisor nodes. Defaults to False.
    
    owner : str, optional
        The owner of the apps to filter. Defaults to None.
        
    show_full : bool, optional  
        If True, will show the full configuration of the apps. Defaults to False.
        
    as_json : bool, optional
        If True, will return the result as a JSON. Defaults to False.
        
    show_errors : bool, optional 
        If True, will show the errors. Defaults to False.
    
    as_df : bool, optional  
        If True, will return the result as a Pandas DataFrame. Defaults to False.
    timeout : float, optional
        Maximum seconds to wait for node discovery when a specific node is
        requested and for per-node configuration collection. Defaults to 15.
 

    Returns
    -------

    list or pandas.DataFrame or None
        Workload rows include CPU cores and RAM limits from each instance's
        pipeline configuration, with ``-`` for unreported allocations. RAM
        retains its configured units. JSON mode returns unmodified configs.
        
        
    """
    lst_plugin_instance_data = []
    if node is None:
      nodes = self.get_active_supervisors() if supervisors_only else self.get_active_nodes()
      if alias_filter is not None:
        # Filter candidate nodes before requesting configurations so the CLI
        # only waits on nodes whose aliases match the requested substring.
        nodes = [
          current_node for current_node in nodes
          if alias_filter.lower() in str(self.get_node_alias(current_node) or "").lower()
        ]
      if len(nodes) == 0:
        if as_df:
          return self.log.colored_dataframe(lst_plugin_instance_data, color_condition=lambda x: False)
        return lst_plugin_instance_data
      # Start config collection for the current active snapshot in parallel so
      # slow nodes do not lose the head start while the CLI loops over them.
      if len(nodes) > 0:
        self.__request_pipelines_from_net_config_monitor(nodes, force=True)
    else:
      nodes = [node]
    found_nodes = []
    wait_for_online = node is not None
    for current_node in nodes:
      short_addr = self._shorten_addr(current_node)
      node_found = True
      if wait_for_online:
        # Only the explicit single-node path needs an online wait. Multi-node
        # discovery already starts from `get_active_nodes()`.
        node_found = self.wait_for_node(current_node, timeout=timeout)
      if node_found:
        found_nodes.append(current_node)
      else:
        continue
      
      # 3. Check if the node is peered with the client
      is_allowed = self.is_peered(current_node)
      if not is_allowed:
        if show_errors:
          log_with_color(f"Node {short_addr} is not peered with this client. Skipping..", color='r')
        continue
      
      # 4. Wait for node to send the configuration.
      self.wait_for_node_configs(current_node, timeout=timeout)
      apps = self.get_active_pipelines(current_node)
      if apps is None:
        if show_errors:
          log_with_color(f"No apps found on node {short_addr}. Client might not be authorized", color='r')
        continue
      
      # 5. Maybe exclude admin application.
      if not show_full:
        apps = {k: v for k, v in apps.items() if str(k).lower() != 'admin_pipeline'}

      app_filter_text = str(app_filter).lower() if app_filter is not None else None

      if app_filter is not None:
        # Keep app-name matches, and also keep pipelines that contain at
        # least one plugin signature match so row rendering can display it.
        apps = {
          app_name: app_data for app_name, app_data in apps.items()
          if app_filter_text in str(app_name).lower()
          or any(
            app_filter_text in str(getattr(instance, "signature", "")).lower()
            for instance in getattr(app_data, "lst_plugin_instances", [])
          )
        }
        
      # 6. Show the apps
      if as_json:
        # Will print a big JSON with all the app configurations.
        lst_plugin_instance_data.append({k: v.get_full_config() for k, v in apps.items()})
      else:
        for pipeline_name, pipeline in apps.items():
          pipeline_owner = pipeline.config.get("INITIATOR_ADDR")
          if owner is not None and owner != pipeline_owner:
            continue
          pipeline_alias = pipeline.config.get("INITIATOR_ID")
          pipeline_name_matches_filter = (
            app_filter_text is None or app_filter_text in str(pipeline_name).lower()
          )
          for instance in pipeline.lst_plugin_instances:
            plugin_name_matches_filter = (
              app_filter_text is None
              or app_filter_text in str(getattr(instance, "signature", "")).lower()
            )
            if not pipeline_name_matches_filter and not plugin_name_matches_filter:
              continue
            instance_status = instance.get_status()
            if len(instance_status) == 0:
              # this instance is only present in config but is NOT loaded so ignore it
              continue
            resources = instance.config.get(DEEPLOY_CT.DEEPLOY_RESOURCES.CONTAINER_RESOURCES)
            if not isinstance(resources, dict):
              resources = {}
            cpu = resources.get('cpu')
            memory = resources.get('memory')
            start_time = instance_status.get(HB.ACTIVE_PLUGINS_INFO.INIT_TIMESTAMP)
            last_probe = instance_status.get(HB.ACTIVE_PLUGINS_INFO.EXEC_TIMESTAMP)
            last_data = instance_status.get(HB.ACTIVE_PLUGINS_INFO.LAST_PAYLOAD_TIME)
            dates = [start_time, last_data]
            error_dates = [
              instance_status.get(HB.ACTIVE_PLUGINS_INFO.FIRST_ERROR_TIME),
              instance_status.get(HB.ACTIVE_PLUGINS_INFO.LAST_ERROR_TIME),
            ]
            dates = [self.date_to_readable(x, check_none=False) for x in dates]
            error_dates = [self.date_to_readable(x, check_none=False) for x in error_dates]
            last_probe = self.date_to_readable(last_probe, check_none=True, start_time=start_time)

            lst_plugin_instance_data.append({
              'Node'  : current_node,
              'Node Alias'  : self.get_node_alias(current_node),
              'Owner' : pipeline_owner,
              'Owner Alias' : pipeline_alias,
              'App': pipeline_name,
              'CPU': cpu if cpu is not None else '-',
              'RAM': memory if memory is not None else '-',
              'Plugin': instance.signature,
              'Id': instance.instance_id,
              'Start' : dates[0],
              'Probe' : last_probe,
              'Data' : dates[1],
              'LastError': error_dates[1],
            })
          # endfor instances in app
        # endfor apps
      # endif as_json or as dict-for-df
    # endfor nodes  
    if len(found_nodes) == 0:
      log_with_color(f'Node(s) {nodes} not found. Please check the configuration.', color='r')
      return 
    if as_df:
      color_condition = lambda x: (x['LastError'] != 'Never' or x['Probe'] == 'Error!')
      df = self.log.colored_dataframe(lst_plugin_instance_data, color_condition=color_condition)
      if not (df.empty or df.shape[0] == 0):
        df['Node'] = df['Node'].apply(lambda x: self._shorten_addr(x))
        df['Owner'] = df['Owner'].apply(lambda x: self._shorten_addr(x))
      # end if not empty
      return df
    return lst_plugin_instance_data
  
