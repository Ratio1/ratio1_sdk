import json
import os

from collections import namedtuple
from contextvars import ContextVar
# copy: each caller answered from the memory of a failed registry read gets an error object of its own.
from copy import copy, deepcopy
from threading import Lock
from time import monotonic

from datetime import timezone, datetime

from eth_account import Account
from eth_utils import keccak, to_checksum_address
from eth_account.messages import encode_defunct

from ..const.base import EE_VPN_IMPL_ENV_KEY, dAuth, BCctbase, ETHVarTypes, EVM_ABI_DATA
from ..const.evm_net import EVM_NET_DATA, EvmNetData

EE_VPN_IMPL = str(os.environ.get(EE_VPN_IMPL_ENV_KEY, False)).lower() in [
  'true', '1', 'yes', 'y', 't', 'on'
]

_ORACLE_REGISTRY_TTL = 10 * 60
# A failed registry read is remembered for this many times the time the read took: until then the registry is
# not read again and its callers get the error of that read at once. A read the endpoint never answers takes
# about 20 s and is remembered 60 s, so a thread that asks all the time is held a quarter of the time, where
# every call held it; a read that fails in milliseconds is made again milliseconds later, as before.
# Public: the dAuth server of the edge node imports it to wait as long before its own next read, which would
# otherwise fail from this memory without a read.
ORACLE_REGISTRY_FAILURE_FACTOR = 3
_ORACLE_REGISTRY_CACHE = {}
_ORACLE_REGISTRY_CACHE_LOCK = Lock()
_PRIVATE_ORACLE_LOOKUP = ContextVar("private_oracle_lookup", default=False)  # Scoped to signing-grant verification.

Web3Vars = namedtuple(
  "Web3Vars", [  
    "w3", 
    "rpc_url", 
    "network", 
    "genesis_date",
    "epoch_length_seconds",
    "nd_contract_address", 
    "r1_contract_address", 
    "proxy_contract_address",  
    "controller_contract_address",
    "poai_manager_address",
    "attestation_registry_address",
    "dauth_oracle_registry_address",
  ]
)


if not EE_VPN_IMPL:
  from web3 import Web3
  from web3.logs import DISCARD

  class _RPCProvider(Web3.HTTPProvider):
    """Use a separate HTTP policy for signed transaction submissions.

    Reads use the regular provider settings. A second provider gives raw
    submissions time to receive an acknowledgement without replaying them.

    Parameters
    ----------
    rpc_url : str
      Address of the RPC endpoint used by both providers.

    Returns
    -------
    _RPCProvider
      A provider with separate read and submission settings.

    Examples
    --------
    >>> provider = _RPCProvider("https://rpc.example")
    """

    def __init__(self, rpc_url):
      """Configure independent HTTP providers for reads and submissions.

      Both providers address the same RPC endpoint and keep their settings
      throughout concurrent calls.

      Parameters
      ----------
      rpc_url : str
        Address of the RPC endpoint.

      Returns
      -------
      None

      Examples
      --------
      >>> _RPCProvider("https://rpc.example").get_request_kwargs()["timeout"]
      10
      """
      # Only successful chain ID responses may be cached on the read path.
      super().__init__(
        rpc_url, request_kwargs={"timeout": 10}, cache_allowed_requests=True, cacheable_requests={"eth_chainId"},
      )
      # No automatic retry or redirect can replay a signed submission after an ambiguous failure.
      self._submission_provider = Web3.HTTPProvider(
        rpc_url, request_kwargs={"timeout": 30, "allow_redirects": False}, exception_retry_configuration=None,
      )

    def make_request(self, method, params):
      """Route raw submissions and verify successful acknowledgements.

      Only a result matching the hash of the submitted bytes acknowledges
      the transaction. RPC rejections and transport errors propagate normally.

      Parameters
      ----------
      method : str
        JSON-RPC method name.
      params : list or tuple
        JSON-RPC parameters, with the signed transaction as hex for a raw submission.

      Returns
      -------
      dict
        The RPC response, including any rejection returned by the endpoint.

      Examples
      --------
      >>> response = provider.make_request("eth_chainId", [])  # doctest: +SKIP
      """
      if method != "eth_sendRawTransaction":
        return super().make_request(method, params)  # Keep the existing read deadline, retries and cache.

      # Give the RPC one chance to acknowledge the exact signed bytes.
      response = self._submission_provider.make_request(method, params)
      if "result" in response and "error" not in response:
        expected_hash = Web3.to_hex(keccak(hexstr=params[0]))  # Ethereum hashes the signed wire encoding.
        tx_hash = response["result"]  # A null, malformed or different hash cannot acknowledge this transaction.
        if not isinstance(tx_hash, str) or tx_hash.lower() != expected_hash:
          raise ValueError(f"RPC acknowledgement did not match signed transaction hash {expected_hash}.")
      return response  # Web3 still validates the JSON-RPC response and formats the result/error.
else:
  class Web3:
    """
    VPS enabled. Web3 is not available.
    """


def _rpc_provider(rpc_url):
  """
  Build the HTTP provider of an RPC client with a bound on what one call can cost.

  A read request may take 10 s, a read call gets 2 tries, and the chain id of the endpoint is kept once fetched.
  A signed transaction submission makes one request with a 30 s timeout.
  Left to the client library, one request may take 30 s, a call gets 5 tries, and every contract read fetches
  the chain id twice (measured on web3 7.16: 3 HTTP requests per license read; with this provider 1, after the
  first read on a thread).

  Parameters
  ----------
  rpc_url : str
    Address of the RPC endpoint.

  Returns
  -------
  web3.HTTPProvider
    The provider to hand to ``Web3``.

  Notes
  -----
  A read the endpoint takes a connection for and never answers ends after about 20 s (2 tries of 10 s and one
  pause of 0.125 s) by raising the timeout to the caller; before, 5 tries of 30 s could hold the calling thread
  for over 150 s. A connection that never completes is bounded per address: each try gives 10 s to every address
  the host name resolves to, one after the other, so the call ends after about 20 s for one address and about
  40 s for two (measured: 20.1 s and 40.2 s). A license read is one call once its thread knows the chain id; a
  thread's first read adds the chain id fetch.
  The timeout is the one ``requests`` applies to the connection and to each read, so it does not limit a slow,
  steady answer. The tries apply to the methods and errors the library already tries again (a timeout, an HTTP
  error status): only their number changes.

  A signed transaction can be accepted before its acknowledgement arrives. Its timeout or RPC error is
  given to the caller without submitting the same signed bytes again.

  The library keeps the chain id per provider and per thread, and keeps only a successful answer, so a failed
  fetch is asked again by the next call. No other answer is kept. The provider is built with no validation
  threshold for kept answers (``None``): a chain id answer needs none. Left unset, the library looks one up when
  it first keeps an answer: it turns the keeping off, asks for the chain id once more and turns the keeping back
  to what it found, with no lock. Of two threads whose first reads overlap, the second can find it off and put
  "off" back last, and every later read on that provider is then 3 requests again. With ``None`` the lookup
  never runs, and the first read on a provider is 2 requests (the chain id, the read), not 3.

  Examples
  --------
  >>> w3 = Web3(_rpc_provider("https://rpc.example"))
  >>> w3.provider.exception_retry_configuration.retries
  2
  """
  provider = _RPCProvider(rpc_url)  # Configure the transport policy before serving requests.
  # Web3 7.2 caches chain ID directly. Later versions expose a validation threshold
  # whose automatic lookup can race simultaneous first reads. Set it before any RPC.
  if hasattr(provider, "request_cache_validation_threshold"):
    provider.request_cache_validation_threshold = None
  # 2 tries in place of the library's 5: with the timeout, a connected call that gets no answer costs about 20 s.
  provider.exception_retry_configuration.retries = 2
  # The provider for the caller to wrap in a Web3 client.
  return provider


class _EVMMixin:
  """Provide EVM-backed operations to the block engine.

  Resolve network settings, query contracts and verify EVM identities, including
  oracle membership used by dAuth.

  Parameters
  ----------
  None

  Returns
  -------
  _EVMMixin
    An instance providing the EVM methods. The block engine supplies its
    network configuration and logging.

  Notes
  -----
  Registry methods share a process-wide cache. Membership decisions cannot use
  a roster after expiry when refreshing it fails.

  Examples
  --------
  >>> addresses = engine.web3_get_oracles(network="devnet")  # doctest: +SKIP
  """
  _SAFE_SIGNATURE_MAGIC_VALUE = b"\x16\x26\xba\x7e"
  _SAFE_SIGNATURE_ABI = [
    {
      "constant": True,
      "inputs": [
        {"name": "_hash", "type": "bytes32"},
        {"name": "_signature", "type": "bytes"},
      ],
      "name": "isValidSignature",
      "outputs": [{"name": "magicValue", "type": "bytes4"}],
      "payable": False,
      "stateMutability": "view",
      "type": "function",
    }
  ]

  # EVM address methods
  if True:
    @staticmethod
    def is_valid_evm_address(address: str) -> bool:
      """
      Check if the input string is a valid Ethereum (EVM) address using basic heuristics.

      Parameters
      ----------
      address : str
          The address string to verify.

      Returns
      -------
      bool
          True if `address` meets the basic criteria for an EVM address, False otherwise.
      """
      # Basic checks:
      # A) Must start with '0x'
      # B) Must be exactly 42 characters in total
      # C) All remaining characters must be valid hexadecimal digits
      if not isinstance(address, str):
        return False
      if not address.startswith("0x"):
        return False
      if len(address) != 42:
        return False
      
      hex_part = address[2:]
      # Ensure all characters in the hex part are valid hex digits
      return all(c in "0123456789abcdefABCDEF" for c in hex_part)
    
    @property
    def eth_types(self) -> ETHVarTypes:
      return ETHVarTypes
    
    @staticmethod
    def is_valid_eth_address(address: str) -> bool:
      """
      Check if the input string is a valid Ethereum (EVM) address using basic heuristics.

      Parameters
      ----------
      address : str
          The address string to verify.

      Returns
      -------
      bool
          True if `address` meets the basic criteria for an EVM address, False otherwise.
      """
      return _EVMMixin.is_valid_evm_address(address)


    def _get_eth_address(self, pk=None):
      if pk is None:
        pk = self.public_key
      raw_public_key = pk.public_numbers()

      # Compute Ethereum-compatible address
      x = raw_public_key.x.to_bytes(32, 'big')
      y = raw_public_key.y.to_bytes(32, 'big')
      uncompressed_key = b'\x04' + x + y
      keccak_hash = keccak(uncompressed_key[1:])  # Remove 0x04 prefix
      eth_address = "0x" + keccak_hash[-20:].hex()
      eth_address = to_checksum_address(eth_address)
      return eth_address    


    def _get_eth_account(self):
      private_key_bytes = self.private_key.private_numbers().private_value.to_bytes(32, 'big')
      return Account.from_key(private_key_bytes)

    def _get_eth_account_from_private_key(self, private_key: str):
      assert isinstance(private_key, str), "Private key must be a string"
      key = private_key.strip()
      if key.startswith("0x"):
        key = key[2:]
      assert len(key) == 64, "Private key must be 32 bytes (64 hex chars)"
      int(key, 16)  # raises if not valid hex
      key = "0x" + key
      return Account.from_key(key)
    
    
    def node_address_to_eth_address(self, address):
      """
      Converts a node address to an Ethereum address.

      Parameters
      ----------
      address : str
          The node address convert.

      Returns
      -------
      str
          The Ethereum address.
      """
      public_key = self._address_to_pk(address)
      return self._get_eth_address(pk=public_key)


    def is_node_address_in_eth_addresses(self, node_address: str, lst_eth_addrs) -> bool:
      """
      Check if the node address is in the list of Ethereum addresses

      Parameters
      ----------
      node_address : str
        the node address.
        
      lst_eth_addrs : list
        list of Ethereum addresses.

      Returns
      -------
      bool
        True if the node address is in the list of Ethereum addresses.

      """
      eth_addr = self.node_address_to_eth_address(node_address)
      return eth_addr in lst_eth_addrs    
  
  
  # EVM networks
  if True:
    def reset_network(self, network: str):
      assert network.lower() in dAuth.EVM_NET_DATA, f"Invalid network: {network}"
      os.environ[dAuth.DAUTH_NET_ENV_KEY] = network      
      return self.get_evm_network()
    
    def get_evm_network(self) -> str:
      """
      Get the current network and keep the engine's RPC client built for it.

      The network is the value of the ``EE_EVM_NET`` environment key, or the SDK default ("mainnet") when the
      key is not set. On the first call, and whenever it differs from the network of the previous call, the
      engine's ``web3`` client is built for the RPC endpoint of that network.

      Returns
      -------
      str
        The network name, or "VPN" when the VPN implementation is enabled (no client is built then).

      Notes
      -----
      The client is built with ``_rpc_provider``: two 10 s attempts for supported reads, one 30 s attempt for
      signed submissions, and the chain id kept after its first fetch. A client built again starts without a chain id.

      Examples
      --------
      >>> engine.get_evm_network()  # EE_EVM_NET is not set
      'mainnet'
      """
      if EE_VPN_IMPL:
        return "VPN"        
      network = os.environ.get(dAuth.DAUTH_NET_ENV_KEY, dAuth.DAUTH_SDK_NET_DEFAULT)
      
      if not self._first_checks_done[dAuth.DAUTH_NET_ENV_KEY]:
        if dAuth.DAUTH_NET_ENV_KEY not in os.environ:
          self.P(f"Using default {network=}...", verbosity=2)
        else:
          self.P(f"Using {network=} from `{dAuth.DAUTH_NET_ENV_KEY}` env key...", verbosity=2)
        self._first_checks_done[dAuth.DAUTH_NET_ENV_KEY] = True
      # done first checks
      
      if not hasattr(self, "current_evm_network") or self.current_evm_network != network:
        self.current_evm_network = network
        network_data = self.get_network_data(network)
        rpc_url = network_data[dAuth.EvmNetData.DAUTH_RPC_KEY]
        # The engine's client, with the per-request timeout, the 2 tries and the kept chain id of _rpc_provider.
        self.web3 = Web3(_rpc_provider(rpc_url))
        self.P(f"Resetting Web3 for {network=} via {rpc_url=}...")
      return network
    
    @property
    def evm_network(self):
      if EE_VPN_IMPL:
        return "VPN"
      return self.get_evm_network()

    
    def get_network_data(self, network: str) -> dict:
      assert isinstance(network, str) and network.lower() in dAuth.EVM_NET_DATA, f"Invalid network: {network}"
      return dAuth.EVM_NET_DATA[network.lower()]
    

    @property
    def network_rpc(self):
      return self.get_network_data(self.evm_network)[dAuth.EvmNetData.DAUTH_RPC_KEY]


    @property
    def nd_contract_address(self):
      return self.get_network_data(self.evm_network)[dAuth.EvmNetData.DAUTH_ND_ADDR_KEY]
    
    @property
    def r1_contract_address(self):
      return self.get_network_data(self.evm_network)[dAuth.EvmNetData.DAUTH_R1_ADDR_KEY]


    def _get_web3_vars(self, network=None) -> Web3Vars:
      """
      Collect the RPC client and the chain data of a network.

      Parameters
      ----------
      network : str, optional
        The network to read. When omitted, the engine's own network and its kept client are used. When given,
        a client is built for this call and not kept.

      Returns
      -------
      Web3Vars
        The client (``w3``), the address of the RPC endpoint, the network name, its genesis date (UTC), the
        epoch length in seconds and the contract addresses of the network.

      Raises
      ------
      AssertionError
        When the network is not one of the known networks (raised by ``get_network_data``).

      Notes
      -----
      Both clients are built with ``_rpc_provider``: two 10 s attempts for supported reads and one 30 s attempt
      for signed submissions. A named network uses a new client and fetches its chain id on every call.

      Examples
      --------
      >>> engine._get_web3_vars().network  # EE_EVM_NET is not set
      'mainnet'
      >>> engine._get_web3_vars("testnet").rpc_url == engine.get_network_data("testnet")["EE_DAUTH_RPC"]
      True
      """
      if network is None:
        network = self.evm_network
        w3 = self.web3
      else:
        w3 = None
        
      network_data = self.get_network_data(network)
      nd_contract_address = network_data[dAuth.EvmNetData.DAUTH_ND_ADDR_KEY]
      rpc_url = network_data[dAuth.EvmNetData.DAUTH_RPC_KEY]
      r1_contract_address = network_data[dAuth.EvmNetData.DAUTH_R1_ADDR_KEY]
      proxy_contract_address = network_data[dAuth.EvmNetData.DAUTH_PROXYAPI_ADDR_KEY]
      str_genesis_date = network_data[dAuth.EvmNetData.EE_GENESIS_EPOCH_DATE_KEY]
      controller_contract_address = network_data[dAuth.EvmNetData.DAUTH_CONTROLLER_ADDR_KEY]
      poai_manager_address = network_data[dAuth.EvmNetData.DAUTH_POAI_MANAGER_ADDR_KEY]
      attestation_registry_address = network_data[dAuth.EvmNetData.DAUTH_ATTESTATION_REGISTRY_ADDR_KEY]
      dauth_oracle_registry_address = network_data[dAuth.EvmNetData.DAUTH_ORACLE_REGISTRY_ADDR_KEY]
      genesis_date = self.log.str_to_date(str_genesis_date).replace(tzinfo=timezone.utc)
      ep_sec = (
        network_data[dAuth.EvmNetData.EE_EPOCH_INTERVAL_SECONDS_KEY] * 
        network_data[dAuth.EvmNetData.EE_EPOCH_INTERVALS_KEY]
      )

      if w3 is None:
        # A client for this one call on a named network, with the same timeout and tries. It is not kept, so
        # the chain id is still fetched on each such call.
        w3 = Web3(_rpc_provider(rpc_url))
        if not _PRIVATE_ORACLE_LOOKUP.get():
          self.P(f"Created temporary Web3 for {network=} via {rpc_url=}...", verbosity=2)
      #end if
      
      result = Web3Vars(
        w3=w3, 
        rpc_url=rpc_url, 
        network=network,
        genesis_date=genesis_date,
        epoch_length_seconds=ep_sec,
        nd_contract_address=nd_contract_address, 
        r1_contract_address=r1_contract_address, 
        proxy_contract_address=proxy_contract_address, 
        controller_contract_address=controller_contract_address,
        poai_manager_address=poai_manager_address,
        attestation_registry_address=attestation_registry_address,
        dauth_oracle_registry_address=dauth_oracle_registry_address,
      )
      return result

  # Epoch handling
  if True:    
    def get_epoch_id(self, date : any, network: str = None):
      """
      Given a date as string or datetime, returns the epoch id - ie the number of days since 
      the genesis epoch.

      Parameters
      ----------
      date : str or date
        The date as string that will be converted to epoch id.
      """
      w3vars = self._get_web3_vars(network)
      if isinstance(date, str):
        # remove milliseconds from string
        date = date.split('.')[0]
        date = self.log.str_to_date(date)
        # again this is correct to replace in order to have a timezone aware date
        # and not consider the local timezone. the `date` string naive should be UTC offsetted
        date = date.replace(tzinfo=timezone.utc) 
      # compute difference between date and self.__genesis_date in seconds
      elapsed_seconds = (date - w3vars.genesis_date).total_seconds()
      
      # the epoch id starts from 0 - the genesis epoch
      # the epoch id is the number of days since the genesis epoch
      # # TODO: change this if we move to start-from-one offset by adding +1
      # OBS: epoch always ends at AB:CD:59 no matter what 
      epoch_id = int(elapsed_seconds / w3vars.epoch_length_seconds) 
      return epoch_id


    def get_current_date(self):
      # we convert local time to UTC time
      return datetime.now(timezone.utc)


    def get_time_epoch(self):
      """
      Returns the current epoch id.
      """
      return self.get_epoch_id(self.get_current_date())

    
    def get_current_epoch(self):
      """
      Returns the current epoch id using `get_time_epoch`.
      """
      return self.get_time_epoch()    
    
  ## End Epoch handling
      

  # EVM signing methods (internal)
  if True:
    def eth_hash_message(self, types, values, as_hex=False):
      """
      Hashes a message using the keccak256 algorithm.

      Parameters
      ----------
      types : list
          The types of the values.
          
      values : list of any
          The values to hash.

      Returns
      -------
      bytes
          The hash of the message in hexadecimal format.
      """
      message = Web3.solidity_keccak(types, values)
      if as_hex:
        return message.hex()
      return message
    
    
    def eth_sign_message(
      self, 
      types : list, values : list, 
      payload: dict = None,
      verbose: bool = False,
      no_hash: bool = False,
    ):
      """
      Signs a message using the private key.

      Parameters
      ----------
      types : list
          The types of the values.
          
      values : list of any
          The values to sign.
          
      payload: dict, optional
          If provided, the payload will be completed with the signature based on
          the `values` and `types` provided. The default is None.
          
      no_hash : bool, optional
          This is used to skip the hashing of the message. The default is False.

      Returns
      -------
      str
          The signature of the message.
          
      Notes
      -----
      
      This function is using the `eth_account` property generated from the private key via
      the `_get_eth_account` method at the time of the object creation.
      """
      if verbose:
        msg_size = len(values)
        self.P(f"Signing {msg_size=} with {types=}")
      if no_hash:
        assert len(values) == 1 and isinstance(values[0], str), "Only one str value is allowed for no hashing."
        message_hash = values[0].encode('utf-8')
      else:
        message_hash = self.eth_hash_message(types, values, as_hex=False)
      signable_message = encode_defunct(primitive=message_hash)
      signed_message = Account.sign_message(signable_message, private_key=self.eth_account.key)
      if hasattr(signed_message, "message_hash"): # backward compatibility
        signed_message_hash = signed_message.message_hash
      else:
        signed_message_hash = signed_message.messageHash
      signature = signed_message.signature.hex()
      signature = "0x" + signature if not signature.startswith("0x") else signature
      if payload is not None:
        payload[BCctbase.ETH_SIGN] = signature
        payload[BCctbase.ETH_SENDER] = self.eth_address      
      return {
          "message_hash": message_hash.hex(),
          "r": hex(signed_message.r),
          "s": hex(signed_message.s),
          "v": signed_message.v,
          "signature": signature,
          "signed_message": signed_message_hash.hex(),
          "sender" : self.eth_address,
          "eth_signed_data" : types,
      }
      

    def eth_verify_message_signature(
      self, 
      values: list, 
      types: list, 
      signature: str, 
      raise_if_error=False,
      no_hash=False,
      expected_signer: str = None,
    ):
      """
      Verifies an EVM-compatible signature by:
        1) Recomputing the message hash from the provided types/values.
        2) Recovering the signer's address from the signature.
        3) Returning the recovered address or None if verification fails.

      Parameters
      ----------
      values : list
        The original values that were signed.
        
      types : list
        The type definitions (e.g., ["address", "uint256[]", "uint256[]"]).
        Must match exactly what was used to produce the signature.
        
      signature : str
        The signature in hex form (e.g. "0x1234abcd...").
      
      expected_signer : str, optional
        If provided, verification is considered successful only for this address.
        If EOA recovery does not match, a Safe EIP-1271 contract check is attempted
        against this address.

      Returns
      -------
      str or None
        The recovered address as a string (in checksum format), or None if verification fails.
      """
      result = None
      error = None
      message_hash = None
      signable_message = None
      try:
        if no_hash:
          message_hash = values[0].encode('utf-8')
        else:
          message_hash = self.eth_hash_message(types, values, as_hex=False)
        signable_message = encode_defunct(primitive=message_hash)
      except Exception as exc:
        error = exc

      try:
        signature_bytes = bytes.fromhex(signature.removeprefix("0x"))
      except Exception as exc:
        signature_bytes = None
        error = exc

      if signature_bytes is not None and signable_message is not None:
        try:
          recovered_address = Account.recover_message(signable_message, signature=signature_bytes)
          if expected_signer is None:
            result = recovered_address
          elif recovered_address.lower() == expected_signer.lower():
            result = recovered_address
          else:
            error = Exception(
              "Recovered address {} does not match expected signer {}.".format(
                recovered_address, expected_signer
              )
            )
        except Exception as exc:
          error = exc

      if (
        result is None
        and expected_signer is not None
        and signature_bytes is not None
        and message_hash is not None
      ):
        try:
          if self._eth_verify_safe_signature(
            expected_signer=expected_signer,
            message_hash=message_hash,
            signature_bytes=signature_bytes,
          ):
            result = Web3.to_checksum_address(expected_signer)
          else:
            error = Exception("Safe EIP-1271 signature verification failed.")
        except Exception as exc:
          error = exc

      if result is None:
        if error is None:
          error = Exception("Signature verification failed.")
        if raise_if_error:
          raise error
        self.P("Signature verification failed: {}".format(error), color='r')
      return result   

    def _eth_verify_safe_signature(
      self,
      expected_signer: str,
      message_hash: bytes,
      signature_bytes: bytes,
    ) -> bool:
      if EE_VPN_IMPL:
        return False
      if not self.is_valid_eth_address(expected_signer):
        return False

      safe_address = Web3.to_checksum_address(expected_signer)
      prefix = b"\x19Ethereum Signed Message:\n" + str(len(message_hash)).encode("utf-8")
      safe_message_hash = keccak(prefix + message_hash)
      contract = self.web3.eth.contract(address=safe_address, abi=self._SAFE_SIGNATURE_ABI)
      magic_value = contract.functions.isValidSignature(safe_message_hash, signature_bytes).call()

      if isinstance(magic_value, str):
        magic_value = bytes.fromhex(magic_value.removeprefix("0x"))
      else:
        magic_value = bytes(magic_value)
      return magic_value[:4] == self._SAFE_SIGNATURE_MAGIC_VALUE
         


    def eth_sign_text(
      self, 
      message, 
      signature_only=True,
      no_hash: bool = False,
    ):
      """
      Signs a text message using the private key.

      Parameters
      ----------
      message : str
          The message to sign.
          
      signature_only : bool, optional
          Whether to return only the signature. The default is True

      Returns
      -------
      str
          The signature of the message.
      """
      types = ["string"]
      values = [message]
      result = self.eth_sign_message(
        types, values,
        no_hash=no_hash,
      )
      if signature_only:
        return result["signature"]
      return result   


    def eth_verify_text_signature(
      self, 
      text: str, 
      signature: str, 
      no_hash=False,
      message_prefix: str = "",
      raise_if_error=False,
      expected_signer: str = None,
    ):
      """
      Verifies the signature of a message by checking if the recovered address matches the expected sender.

      Parameters
      ----------
      message : str
          The message that was signed.
          
      signature : str
          The signature in hex form (e.g. "0x1234abcd...").                
          
      no_hash : bool, optional
          If True, the message is not hashed before verification. The default is False.
          This is useful for raw text messages that are not hashed such as the ones signed by
          wallets.
          
      message_prefix : str, optional
          A prefix to be added to the message before hashing (or signing). The default is "".
                  
      Returns
      -------
      str
          The address of the signer or None if the signature is invalid
      """
      types = ["string"]
      values = [message_prefix + text]
      result = self.eth_verify_message_signature(
        values=values, types=types, signature=signature, no_hash=no_hash,
        expected_signer=expected_signer,
        raise_if_error=raise_if_error
      )
      return result
      
    
    
    def eth_sign_payload(
      self, 
      payload: dict, 
      add_data=True,
      indent=0,
      no_hash=False,
      message_prefix: str = "",
    ):
      """
      Signs a payload using the private key.
      
      Parameters
      ----------
      
      payload : dict
          The payload to sign. Must be a dictionary.
          
      add_data : bool, optional
          Whether to add the signature and sender address to the payload. The default is True.
          
      indent : int, optional
          The indentation level for the JSON string. The default is 0.
          
      no_hash : bool, optional
          If True, the message is not hashed before signing. The default is False.
          This is useful for raw text messages that are not hashed such as the ones signed by
          wallets.
          
          
      Returns
      -------
      
      str: 
          The signature of the payload.
          
      """
      assert isinstance(payload, dict), "Data must be a dictionary" 
      str_data = self.safe_dict_to_json(payload, indent=indent)
      str_message = message_prefix + str_data
      signature = self.eth_sign_text(
        str_message, signature_only=True, no_hash=no_hash
      )
      if add_data:
        payload[BCctbase.ETH_SIGN] = signature
        payload[BCctbase.ETH_SENDER] = self.eth_address
      return signature
    

    def eth_verify_payload_signature(
      self, 
      payload: dict, 
      no_hash=False, 
      message_prefix: str = "",
      indent=0,
      raise_if_error=False,
      verify_safe: bool = False,
    ):
      """
      Verifies the signature of a payload by checking if the recovered address matches 
      the expected sender.
      
      Parameters
      ----------
      
      payload : dict
          The payload that was signed. Must contain the keys ETH_SENDER and ETH_SIGN.
          
      no_hash : bool, optional
          If True, the message is not hashed before verification. The default is False.
          This is useful for raw text messages that are not hashed such as the ones signed by
          wallets.
          
      message_prefix : str, optional
          A prefix to be added to the message before hashing (or signing). The default is "".
          
      
      indent : int, optional
          The indentation level for the JSON string. The default is 0.

      verify_safe : bool, optional
          If True, when EOA recovery fails or mismatches, an EIP-1271 Safe
          verification is attempted against `ETH_SENDER`. The default is False.
                  
      Returns
      -------
      str
          The address of the signer or None if the signature is invalid
      """
      result = None
      _payload = deepcopy(payload)
      sender = _payload.pop(BCctbase.ETH_SENDER, None)
      signature = _payload.pop(BCctbase.ETH_SIGN, None)
      error_msg = ""
      if sender is None or signature is None:
        error_msg += "Payload must contain both ETH_SENDER and ETH_SIGN fields. "
      if not self.is_valid_eth_address(sender):
        error_msg += "Invalid Ethereum address in ETH_SENDER field. "
      
      if error_msg:
        if raise_if_error:
          raise Exception(error_msg)
        else:
          self.P(error_msg, color='r')
          result = None
      else:
        str_data = self.safe_dict_to_json(_payload, indent=indent)
        result = self.eth_verify_text_signature(
          text=str_data, signature=signature, message_prefix=message_prefix,
          no_hash=no_hash,
          raise_if_error=raise_if_error,
          expected_signer=sender if verify_safe else None,
        )
        if result is None or result.lower() != sender.lower():
          if raise_if_error:
            raise Exception("Signature verification failed.")
          else:
            self.P("Signature verification failed.", color='r')
          result = None
      # end if
      return result
      
      
    @staticmethod
    def pack_epoch_availabilities(epochs_vals):
      """
      Pack per-epoch availability values into the compact bytes payload used by
      ND/MND reward claim signatures.

      Parameters
      ----------
      epochs_vals : list of int
          Availability values, each in the inclusive range [0, 255].

      Returns
      -------
      str
          Hex string containing one byte per availability value.
      """
      packed = bytearray()
      for val in epochs_vals:
        int_val = int(val)
        if int_val < 0 or int_val > 255:
          raise ValueError(f"Invalid epoch availability value: {val}")
        packed.append(int_val)
      return "0x" + packed.hex()


    @staticmethod
    def validate_epoch_availability_range(epochs, epochs_vals):
      """
      Validate and normalize the contiguous epoch range used for packed
      availability signatures.

      Parameters
      ----------
      epochs : list of int
          Epoch identifiers. They must be sorted, contiguous, and gap-free.

      epochs_vals : list of int
          Availability values corresponding positionally to ``epochs``.

      Returns
      -------
      tuple
          The normalized ``from_epoch`` and ``to_epoch`` values.
      """
      if len(epochs) != len(epochs_vals):
        raise ValueError("Epochs and availability values must have the same length.")
      if len(epochs) == 0:
        raise ValueError("At least one epoch is required for signing.")

      normalized_epochs = [int(epoch) for epoch in epochs]
      from_epoch = normalized_epochs[0]
      to_epoch = normalized_epochs[-1]
      expected_len = to_epoch - from_epoch + 1
      if expected_len != len(epochs_vals):
        raise ValueError(
          "Epochs must form a contiguous range matching the availability values."
        )
      for index, epoch in enumerate(normalized_epochs):
        expected_epoch = from_epoch + index
        if epoch != expected_epoch:
          raise ValueError(
            "Epochs must be sorted, contiguous, and gap-free for packed availability signing."
          )
      return from_epoch, to_epoch


    def eth_sign_node_epochs(
      self, 
      node, 
      epochs, 
      epochs_vals, 
      signature_only=True, 
      use_evm_node_addr=True
    ):
      """
      Signs the node availability

      Parameters
      ----------
      node : str
          The node address to sign. Either the node address or the Ethereum address based on `use_evm_node_addr`.
          
      epochs : list of int
          The epochs to sign.
          
      epochs_vals : list of int
          The values for each epoch.

      Notes
      -----
      The signed EVM payload is compact and uses
      ``node, from_epoch, to_epoch, packed_availabilities``. Epoch ids are
      still accepted here so callers can keep using the natural oracle range
      shape while the resulting signature matches the ND/MND packed claim
      contract payload.
          
      signature_only : bool, optional
          Whether to return only the signature. The default is True.
          
      use_evm_node_addr : bool, optional
          Whether to use the Ethereum address of the node. The default is True.

      Returns
      -------
      str
          The signature of the message.
      """
      from_epoch, to_epoch = self.validate_epoch_availability_range(epochs, epochs_vals)
      packed_availabilities = self.pack_epoch_availabilities(epochs_vals)
      if use_evm_node_addr:
        types = [
          ETHVarTypes.ETH_ADDR,
          ETHVarTypes.ETH_INT,
          ETHVarTypes.ETH_INT,
          ETHVarTypes.ETH_BYTES,
        ]
      else:
        types = [
          ETHVarTypes.ETH_STR,
          ETHVarTypes.ETH_INT,
          ETHVarTypes.ETH_INT,
          ETHVarTypes.ETH_BYTES,
        ]
      values = [node, from_epoch, to_epoch, packed_availabilities]
      result = self.eth_sign_message(types, values)
      result["from_epoch"] = from_epoch
      result["to_epoch"] = to_epoch
      result["packed_availabilities"] = packed_availabilities
      if signature_only:
        return result["signature"]
      return result
    
        
      
    
    
  ### Web3 functions
  if True:     
    def web3_hash_message(self, types, values, as_hex=False):
      """
      Hashes a message using the keccak256 algorithm.

      Parameters
      ----------
      types : list
          The types of the values.
          
      values : list of any
          The values to hash.

      Returns
      -------
      bytes
          The hash of the message in hexadecimal format.
      """
      return self.eth_hash_message(types, values, as_hex=as_hex)
    
    def web3_sign_message(self, types, values):
      """
      Signs a message using the private key.

      Parameters
      ----------
      types : list
          The types of the values.
          
      values : list of any
          The values to sign.

      Returns
      -------
      str
          The signature of the message.
          
      Notes
      -----

      """
      return self.eth_sign_message(types, values)
    
    def web3_to_checksum_address(self, address: str) -> str:
      """
      Converts an Ethereum address to its checksum format.

      Parameters
      ----------
      address : str
          The Ethereum address to convert.

      Returns
      -------
      str
          The checksum address.
      """
      return to_checksum_address(address)
          
    def web3_is_node_licensed(self, address : str, network=None, debug=False) -> bool:
      """
      Check if the address has a valid license

      Parameters
      ----------
      address : str
        the address to check.
      """
      if EE_VPN_IMPL:
        self.P("VPN implementation. Skipping Ethereum check.", color='r')
        return False
      assert self.is_valid_eth_address(address), "Invalid Ethereum address"

      w3vars = self._get_web3_vars(network)
      contract = w3vars.w3.eth.contract(
        address=w3vars.controller_contract_address, 
        abi=EVM_ABI_DATA.CONTROLLER_ABI,
      )
      if debug:
        self.P(f"Checking if {address} ({w3vars.network}) is allowed...")

      result = contract.functions.isNodeActive(address).call()
      return result


    def _get_cached_oracle_registry(self, w3vars, address, abi, method):
      """Read one registry through a process-wide, ten-minute cache that remembers a failed read for a while.

      The addresses a registry method returns are kept for ten minutes per network, RPC endpoint, contract and
      method, for every engine of the process. When no list is kept, or the kept one is older than that, the
      registry is read again. A read that fails is remembered for three times the time it took
      (``ORACLE_REGISTRY_FAILURE_FACTOR``): until then the registry is not read, and every call for it raises
      the error of that read at once. The expired list is never returned in its place.

      Parameters
      ----------
      w3vars : Web3Vars
        Resolved network and RPC endpoint.
      address : str
        Registry contract address.
      abi : list
        Contract ABI containing the registry list method.
      method : str
        Zero-argument contract method returning oracle addresses.

      Returns
      -------
      list
        A copy of the registry addresses, including an empty registry.

      Raises
      ------
      Exception
        What the registry read raised (a timeout, a connection or HTTP error of the RPC client, an RPC error),
        when no list younger than ten minutes is kept: by the read itself, and by every call made within three
        times the read's duration after it, which gets a copy of that error made for it and makes no read.

      Notes
      -----
      One lock per registry serializes refreshes across engines and threads.
      Expired entries are never served on RPC failure; the exception propagates.
      Changes to registry membership can take up to ten minutes to be observed.

      Before a failed read was remembered, every call made while the list was expired and the endpoint failed
      made the read again, on its own thread: 20.2 s each against an endpoint that takes a request and never
      answers (two tries of 10 s), and a thread that had waited for the lock then made its own. Now such a
      read is remembered for 60 s from the moment it failed: the caller that makes it waits as before, a
      caller waiting for the lock gets its error when it ends, and the callers after that get it at once, so a
      thread that asks all the time is held a quarter of the time. A read that fails quickly is remembered as
      briefly (an HTTP error answer after 0.13 s for 0.4 s, a refused connection or an RPC error answer after
      a few milliseconds for three times as many), so one such failure costs the callers after it no more than
      it did before: once the endpoint answers again, so does the registry, within that time. Measured with
      one thread asking without a pause, 25% of its time went into reads that fail after 0.13 s and 34 to 38%
      into reads that fail within milliseconds, as the time a call spends around its read is not counted. The
      memory only turns a read into its last error: no call is given a list that a read of its own would not
      have returned.

      The time a read took is measured on the monotonic clock, so setting the wall clock does not change how
      long a failure is remembered. That time has no upper bound here: a read that takes longer is remembered
      longer in proportion (a connection that never completes takes about 20 s per address of the host name,
      so 40 s and a memory of 120 s for two addresses), and the registry stays unanswered that long after such
      an endpoint answers again.

      The call whose read failed gets the read's own error. The memory keeps a copy of it (``copy.copy``: the
      read's type, text and attributes, with no traceback, cause or context), and each call answered from the
      memory raises a further copy made for it. So the traceback such a call logs shows only that call's own
      frames and the error it was handling, if any: never another call's, which with one shared object reached
      the next caller's log, its text included. The copy keeps the read error's arguments as they are, though:
      for a timeout or a refused connection, the RPC client's error wraps the transport error it caught, and
      that error keeps its traceback, so the memory and every copy still reach the frames of the failed read, up
      to its caller, and their local data, as before; an HTTP error answer wraps none. The copy is let go when
      the registry is read successfully again. An interrupt of the program during the read
      (``KeyboardInterrupt``) is not an error of the read and is not remembered.

      One line is logged when a registry's read fails after its last one answered (or as its first read), with
      the time the read took and the error's text cut to 400 characters. Further failures and cached errors
      are quiet. The first successful read after the outage logs recovery once, even if the roster is empty.
      The recovery log identifies the registry method and the network. A cached
      roster and later healthy refreshes are quiet.

      Examples
      --------
      >>> read = engine._get_cached_oracle_registry
      >>> read(w3vars, w3vars.controller_contract_address, EVM_ABI_DATA.CONTROLLER_ABI, "getOracles")
      ['0x000000000000000000000000000000000000dEaD']
      >>> read(w3vars, w3vars.controller_contract_address, EVM_ABI_DATA.CONTROLLER_ABI, "getOracles")  # no read
      ['0x000000000000000000000000000000000000dEaD']
      """
      key = (w3vars.network.lower(), w3vars.rpc_url, address.lower(), method)
      with _ORACLE_REGISTRY_CACHE_LOCK:
        # A registry starts with no failed read: none to wait out (time 0 is always past), so its first read is
        # made at once, and no error kept, so its first failed read is logged.
        entry = _ORACLE_REGISTRY_CACHE.setdefault(key, {"lock": Lock(), "failed_until": 0, "failure": None})
      with entry["lock"]:
        if "addresses" not in entry or monotonic() >= entry["expires_at"]:
          if monotonic() < entry["failed_until"]:
            # The last read failed and less than three times its own duration has passed since: its error
            # again, at once and without a read, where each call made the failing read again (20.2 s each for
            # an endpoint that never answers). Each call gets a copy made for it (the read's type, text and
            # attributes), so the traceback and handled error Python gives it are this call's own. Before, every call
            # raised one shared object, which kept the handled error of whichever call raised it before, and its
            # text, for the next caller's log.
            raise copy(entry["failure"])
          contract = w3vars.w3.eth.contract(address=address, abi=abi)
          started_at = monotonic()
          try:
            # The registry read, as before; inside a try so that a failure can be remembered.
            addresses = tuple(getattr(contract.functions, method)().call())
          except Exception as failure:
            # The moment the read failed, on the same clock as its start: one that setting the wall clock does
            # not move, so the time the read took is the time that passed.
            failed_at = monotonic()
            if entry["failure"] is None and not _PRIVATE_ORACLE_LOOKUP.get():
              self.P(f"Registry read {method} on {w3vars.network} failed after {failed_at - started_at:.3f} s; "
                     f"its failed reads are not logged again until it answers: {failure!r:.400}", color='r')
            # Remember the error for three times the time the read took, from now, under the registry's lock: a
            # read that hung 20 s is not made again for 60 s, one that failed within milliseconds is made again
            # three times as many milliseconds later. A caller that waited for the lock finds the error and makes
            # no read of its own. What is kept is a copy, with no traceback, cause or context of its own; a transport
            # error it wraps in its arguments (a timeout, a refused connection) keeps the frames of this call and
            # their local data until the registry answers again, as the read's own error did.
            entry.update(failure=copy(failure),
                         # The end of the memory, by the public factor the edge node's dAuth server waits by too.
                         failed_until=failed_at + ORACLE_REGISTRY_FAILURE_FACTOR * (failed_at - started_at))
            # The caller of the failed read gets its error, as before.
            raise
          # A retained failure distinguishes the first successful refresh from ordinary cache fills.
          if entry["failure"] is not None:
            # The registry lock and the failure cleared below make recovery a one-time transition.
            self.P(f"Registry read {method} on {w3vars.network} recovered", color='g')
          # The list is kept for ten minutes, and the copy of an earlier failed read's error is let go; the next
          # failed read is logged again.
          entry.update(addresses=addresses, expires_at=started_at + _ORACLE_REGISTRY_TTL, failure=None)
        return list(entry["addresses"])


    def web3_get_oracles(self, network=None, debug=False) -> list:
      """
      Get the oracle list, cached for ten minutes per network and contract.

      Parameters
      ----------
      network : str, optional
        The network to use. The default is None.
      debug : bool, optional
        Log the selected network and RPC endpoint.

      Returns
      -------
      list
        A copy of the oracle addresses. Expired-cache refresh errors propagate.
      """
      w3vars = self._get_web3_vars(network)
      if debug:
        self.P(f"Getting oracles for {w3vars.network} via {w3vars.rpc_url}...")

      return self._get_cached_oracle_registry(
        w3vars, w3vars.controller_contract_address, EVM_ABI_DATA.CONTROLLER_ABI, "getOracles",
      )


    def web3_get_dauth_oracles(self, network=None, debug=False) -> list:
      """
      Get the dAuth oracle list, cached for ten minutes per network and contract.

      Parameters
      ----------
      network : str, optional
        The network to use. The default is None.
      debug : bool, optional
        Log the selected network and RPC endpoint.

      Returns
      -------
      list
        A copy of the dAuth addresses. Expired-cache refresh errors propagate.
      """
      w3vars = self._get_web3_vars(network)
      if debug:
        self.P(f"Getting dAuth oracles for {w3vars.network} via {w3vars.rpc_url}...")

      return self._get_cached_oracle_registry(
        w3vars, w3vars.dauth_oracle_registry_address,
        EVM_ABI_DATA.DAUTH_ORACLE_REGISTRY_ABI, "getDAuthOracles",
      )


    def web3_is_dauth_oracle(self, address: str, network=None, debug=False) -> bool:
      """
      Check membership using the shared ten-minute dAuth registry cache.

      Parameters
      ----------
      address : str
        The address to check.

      network : str, optional
        The network to use. The default is None.
      debug : bool, optional
        Log the selected network and RPC endpoint.

      Returns
      -------
      bool
        True if the address is in the cached registry, False otherwise.
        Expired-cache refresh errors propagate rather than denying membership.
      """
      if EE_VPN_IMPL:
        self.P("VPN implementation. Skipping Ethereum check.", color='r')
        return False
      assert self.is_valid_eth_address(address), "Invalid Ethereum address"

      return address.lower() in {
        oracle.lower() for oracle in self.web3_get_dauth_oracles(network=network, debug=debug)
      }

    
    def web3_get_balance_eth(self, address=None, network=None):
      """
      Get the ETH balance of the address

      Parameters
      ----------
      address : str
          The address to check.

      Returns
      -------
      float
          The balance of the address.
      """
      if address is None:
        address = self.eth_address
      assert self.is_valid_eth_address(address), "Invalid Ethereum address"

      w3vars = self._get_web3_vars(network)
      balance_wei = w3vars.w3.eth.get_balance(address)
      balance_eth = w3vars.w3.from_wei(balance_wei, 'ether')
      return float(balance_eth)


    def web3_send_eth(
      self, 
      to_address, 
      amount_eth, 
      extra_buffer_eth=0.005, 
      network=None,
      wait_for_tx=True,
      timeout=120,
      return_receipt=False,
      raise_if_error=False,
    ):
      """
      Send ETH from the account associated with this object to another address,
      ensuring there is enough balance to cover the transfer amount, gas costs,
      and an additional buffer.

      Parameters
      ----------
      to_address : str
          The recipient Ethereum address.
          
      amount_eth : float
          The amount of ETH to send.
          
      extra_buffer_eth : float, optional
          An additional amount (in ETH) as a safety margin. Default is 0.005 ETH.
          
      network : str, optional
          The network to use. Default is None.
      
      wait_for_tx : bool, optional
          Whether to wait for the transaction to be mined. Default is True.
          
      timeout : int, optional 
          The maximum time to wait for the transaction to be mined, in seconds. Default is 120 seconds.
          
      return_receipt : bool, optional
          If True, returns the transaction receipt instead of the transaction hash. Default is False.
          
      raise_if_error : bool, optional
          If True, raises an exception if the transaction fails. Default is False.

      Returns
      -------
      str
          The transaction hash of the broadcasted transaction.
      """
      w3vars = self._get_web3_vars(network=network)
      network = w3vars.network
      
      # Get the sender's address from the object's stored attribute (assumed available)
      from_address = self.eth_address

      # Fetch the current balance (in Wei)
      balance_wei = w3vars.w3.eth.get_balance(from_address)
      
      # Define gas parameters for a standard ETH transfer.
      gas_limit = 21000  # typical gas limit for a simple ETH transfer
      gas_price = w3vars.w3.to_wei('50', 'gwei')  # example gas price; you may choose a dynamic approach
      
      # Calculate the total gas cost.
      gas_cost = gas_limit * gas_price
      
      # Convert transfer amount and buffer to Wei.
      amount_wei = w3vars.w3.to_wei(amount_eth, 'ether')
      extra_buffer = w3vars.w3.to_wei(extra_buffer_eth, 'ether')
      
      # Compute the total cost: amount to send + gas cost + extra buffer.
      total_cost = amount_wei + gas_cost + extra_buffer
      
      # Check if the balance is sufficient.
      if balance_wei < total_cost:
        msg = "Insufficient funds: your balance is less than the required amount plus gas cost and buffer."
        if raise_if_error:
          raise Exception(msg)
        else:
          self.P(msg, color='r')
          return None
      
      # Get the nonce for the transaction.
      nonce = w3vars.w3.eth.get_transaction_count(from_address)
      
      chain_id = w3vars.w3.eth.chain_id
          
      # Build the transaction dictionary.
      tx = {
        'nonce': nonce,
        'to': to_address,
        'value': amount_wei,
        'gas': gas_limit,
        'gasPrice': gas_price,
        'chainId': chain_id,
      }
      
      self.P(f"Executing transaction on {network} via {w3vars.rpc_url}:\n {json.dumps(tx, indent=2)}")
          
      # Sign the transaction with the account's private key.
      signed_tx = w3vars.w3.eth.account.sign_transaction(tx, self.eth_account.key)
      
      # Broadcast the signed transaction.
      tx_hash = w3vars.w3.eth.send_raw_transaction(signed_tx.raw_transaction)
      
      if wait_for_tx:
        # Wait for the transaction receipt with the specified timeout.
        self.P("Waiting for transaction to be mined...")
        tx_receipt = w3vars.w3.eth.wait_for_transaction_receipt(tx_hash, timeout=timeout)
        tx_hash_hex = tx_receipt.transactionHash.hex()
        self.P(f"Transaction mined: {tx_hash_hex}", color='g')
        if return_receipt:          
          return tx_receipt
        else:
          return tx_hash_hex
      else:
        return tx_hash.hex()


    def web3_get_balance_r1(self, address=None, network=None):
      """
      Get the R1 balance of the address

      Parameters
      ----------
      address : str
          The address to check.

      Returns
      -------
      float
          The balance of the address.
      """
      if address is None:
        address = self.eth_address
      assert self.is_valid_eth_address(address), "Invalid Ethereum address"

      w3vars = self._get_web3_vars(network)
      token_contract = w3vars.w3.eth.contract(
        address=w3vars.r1_contract_address, abi=EVM_ABI_DATA.ERC20_ABI
      )

      try:
        decimals = token_contract.functions.decimals().call()
      except Exception:
        decimals = 18  # default to 18 if the decimals call fails
      raw_balance = token_contract.functions.balanceOf(address).call()
      human_balance = raw_balance / (10 ** decimals)
      return float(human_balance)


    def web3_send_r1(
      self,
      to_address: str,
      amount: float,
      extra_buffer_eth: float = 0.005,
      wait_for_tx: bool = False,
      timeout: int = 120,
      network: str = None,
      return_receipt=False,
      raise_if_error=False,
    ):
      """
      Send R1 tokens from the default account (self.eth_address) to the specified address.

      Parameters
      ----------
      to_address : str
        The recipient's Ethereum address.
          
      amount : float
        The amount of R1 tokens to send (in human-readable units).
          
      extra_buffer_eth : float, optional
        Additional ETH (in Ether) as a buffer for gas fees. Default is 0.005 ETH.
          
      wait_for_tx : bool, optional
        If True, waits for the transaction to be mined and returns the receipt.
        If False, returns immediately with the transaction hash.
          
      timeout : int, optional
        Maximum number of seconds to wait for the transaction receipt. Default is 120.
          
      network : str, optional
        The network to use. If None, uses the default self.evm_network.

      return_receipt: bool, optional
        If True, returns the transaction receipt instead of the transaction hash.
          
      raise_if_error : bool, optional
        If True, raises an exception if the transaction fails. Default is False.  
          
      Returns
      -------
        If wait_for_tx is False, returns the transaction hash as a string.
        If wait_for_tx is True, returns the transaction receipt as a dict.
      """
      assert self.is_valid_eth_address(to_address), "Invalid Ethereum address"

      w3vars = self._get_web3_vars(network)
      network = w3vars.network
      token_contract = w3vars.w3.eth.contract(
        address=w3vars.r1_contract_address, abi=EVM_ABI_DATA.ERC20_ABI
      )
      
      # Get the token's decimals (default to 18 if not available).
      try:
        decimals = token_contract.functions.decimals().call()
      except Exception:
        decimals = 18
      # Convert the human-readable amount to the token's smallest unit.
      token_amount = int(amount * (10 ** decimals))
      
      # Ensure the sender has enough R1 token balance.
      sender_balance = token_contract.functions.balanceOf(self.eth_address).call()
      if sender_balance < token_amount:
        msg = "Insufficient funds: your $R1 balance is less than the required amount."
        if raise_if_error:
          raise Exception(msg)
        else:
          self.P(msg, color='r')
          return None
      
      # Estimate gas fees for the token transfer.
      gas_price = w3vars.w3.eth.gas_price  # This fetches the current suggested gas price from the network.
      estimated_gas = token_contract.functions.transfer(
        to_address, token_amount
      ).estimate_gas(
        {'from': self.eth_address}
      )
      gas_cost = estimated_gas * gas_price
      # Check that the sender's ETH balance can cover gas costs plus an extra buffer.
      eth_balance = w3vars.w3.eth.get_balance(self.eth_address)
      extra_buffer = w3vars.w3.to_wei(extra_buffer_eth, 'ether')
      if eth_balance < gas_cost + extra_buffer:
        raise Exception("Insufficient ETH balance to cover gas fees and extra buffer.")
      # Get the transaction count for the nonce.
      nonce = w3vars.w3.eth.get_transaction_count(self.eth_address)
      # Programmatically determine the chainId.
      chain_id = w3vars.w3.eth.chain_id

      # Build the transaction for the ERC20 transfer.
      tx = token_contract.functions.transfer(to_address, token_amount).build_transaction({
        'from': self.eth_address,
        'nonce': nonce,
        'gas': estimated_gas,
        'gasPrice': gas_price,
        'chainId': chain_id,
      })
      self.P(f"Executing transaction on {network} via {w3vars.rpc_url}:\n {json.dumps(dict(tx), indent=2)}")
      
      # Sign the transaction using the internal account (via _get_eth_account).
      eth_account = self._get_eth_account()
      signed_tx = w3vars.w3.eth.account.sign_transaction(tx, eth_account.key)
      # Broadcast the transaction.
      tx_hash = w3vars.w3.eth.send_raw_transaction(signed_tx.raw_transaction)
      
      if wait_for_tx:
        # Wait for the transaction receipt if required.
        tx_receipt = w3vars.w3.eth.wait_for_transaction_receipt(tx_hash, timeout=timeout)
        tx_hash_hex = tx_receipt.transactionHash.hex()
        self.P(f"Transaction mined: {tx_hash_hex}", color='g')
        if return_receipt:          
          return tx_receipt
        else:
          return tx_hash_hex
      else:
        return tx_hash.hex()


    def web3_get_node_info(
      self,
      node_address: str,
      network: str = None,
      raise_if_issue: bool = False,
    ):      
      """
      Retrieve license details for the specified node using getNodeLicenseDetails().

      Parameters
      ----------
      node_address : str
        The node address (must be a valid Ethereum address).
          
      network : str, optional
        The network to use. If None, defaults to self.evm_network.
          
      raise_if_issue : bool, optional
        If True, raises an exception based on custom criteria (e.g., if node is banned).
        Default is False.

      Returns
      -------
      dict
        A dictionary containing all license details returned by getNodeLicenseDetails.
      """
      assert self.is_valid_eth_address(node_address), "Invalid Ethereum address"

      w3vars = self._get_web3_vars(network)
      network = w3vars.network
      contract = w3vars.w3.eth.contract(
        address=w3vars.proxy_contract_address,
        abi=EVM_ABI_DATA.PROXY_ABI,
      )
      self.P(f"`getNodeLicenseDetails` on {network} via {w3vars.rpc_url}", verbosity=2)

      result_tuple = contract.functions.getNodeLicenseDetails(node_address).call()
      # Unpack the tuple into a dictionary for readability.
      details = {
        "network": network,
        "licenseType": result_tuple[0],
        "licenseId": result_tuple[1],
        "owner": result_tuple[2],
        "nodeAddress": result_tuple[3],
        "totalAssignedAmount": result_tuple[4],
        "totalClaimedAmount": result_tuple[5],
        "lastClaimEpoch": result_tuple[6],
        "assignTimestamp": result_tuple[7],
        "lastClaimOracle": result_tuple[8],
        "isBanned": result_tuple[9],
        "isValid": True, # default to True; set to False if any issues are detected
      }

      
      no_owner = details["owner"] == "0x0000000000000000000000000000000000000000"
      no_real_addr = details["nodeAddress"] == "0x0000000000000000000000000000000000000000"
      is_banned = details["isBanned"]
      
      is_valid = not (
        no_owner or no_real_addr or is_banned
      )
      details['isValid'] = is_valid

      self.P(f"Node Info:\n{json.dumps(details, indent=2)}", verbosity=2)

      if not is_valid:
        if raise_if_issue:
          msg = f"Node {node_address} is not valid."
          raise Exception(msg)
        else:
          pass
      #end if
      return details
    
    
    def web3_get_wallet_nodes(self, address: str, network:str = None):
      """
      Retrieve all nodes associated with a given wallet address.

      Parameters
      ----------
      wallet_addr : str
        The Ethereum wallet address to check.
          
      network : str, optional
        The network to use. If None, defaults to self.evm_network.

      Returns
      -------
      list of dict
        A list of dictionaries containing node details.
      """
      assert self.is_valid_eth_address(address), "Invalid Ethereum address"

      w3vars = self._get_web3_vars(network)
      network = w3vars.network
      contract = w3vars.w3.eth.contract(
        address=w3vars.proxy_contract_address,
        abi=EVM_ABI_DATA.PROXY_ABI,
      )
      self.P(f"`getWalletNodes` on {network} via {w3vars.rpc_url}", verbosity=2)

      result = contract.functions.getWalletNodes(address).call()
      return result
    
    def web3_get_addresses_balances(
      self, 
      addresses: list, 
      network: str = None,
    ):
      """
      Retrieve the ETH and R1 balances of multiple addresses in a single call.

      Parameters
      ----------
      addresses : list of str
        The list of Ethereum addresses to check.
          
      network : str, optional
        The network to use. If None, defaults to self.evm_network.

      Returns
      -------
      dict
        A dictionary mapping each address to its balances.
      """
      assert isinstance(addresses, list), "Addresses must be a list"
      assert all(self.is_valid_eth_address(addr) for addr in addresses), "All addresses must be valid Ethereum addresses"

      w3vars = self._get_web3_vars(network)
      network = w3vars.network
      contract = w3vars.w3.eth.contract(
        address=w3vars.proxy_contract_address,
        abi=EVM_ABI_DATA.PROXY_ABI,
      )
      self.P(f"`getAddressesBalances` on {network} via {w3vars.rpc_url}", verbosity=2)

      result = contract.functions.getAddressesBalances(addresses).call()
      balances = {}
      for item in result:
        addr = item[0]
        eth_balance = item[1] / (10 ** 18)
        r1_balance = item[2] / (10 ** 18)
        balances[addr] = {
          "ethBalance": float(eth_balance),
          "r1Balance": float(r1_balance),
        }
      return balances

    def web3_get_job_details(
      self,
      job_id: int,
      network: str = None
    ):      
      """
      Retrieve license details for the specified node using getNodeLicenseDetails().

      Parameters
      ----------
      job_id : int
        The job ID to retrieve details for.

      network : str, optional
        The network to use. If None, defaults to self.evm_network.

      Returns
      -------
      dict
        A dictionary containing all job details returned by getJobDetails.
      """
      assert isinstance(job_id, int), "Invalid job ID"

      w3vars = self._get_web3_vars(network)
      network = w3vars.network
      contract = w3vars.w3.eth.contract(
        address=w3vars.poai_manager_address,
        abi=EVM_ABI_DATA.POAI_MANAGER_ABI
      )
      self.P(f"`getJobDetails` on {network} via {w3vars.rpc_url}", verbosity=2)

      result_tuple = contract.functions.getJobDetails(job_id).call()
      details = self._format_job_details(result_tuple, network)
      self.P(f"Job Details:\n{json.dumps(details, indent=2)}", verbosity=2)
      return details

    def web3_get_all_active_jobs(
      self,
      network: str = None
    ):
      """
      Retrieve all active jobs tracked by the PoAI manager.

      Parameters
      ----------
      network : str, optional
        The network to use. Defaults to the current engine network.

      Returns
      -------
      list[dict]
        A list with the job details for every active job.
      """
      w3vars = self._get_web3_vars(network)
      network = w3vars.network
      contract = w3vars.w3.eth.contract(
        address=w3vars.poai_manager_address,
        abi=EVM_ABI_DATA.POAI_MANAGER_ABI
      )
      self.P(f"`getAllActiveJobs` on {network} via {w3vars.rpc_url}", verbosity=2)

      raw_jobs = contract.functions.getAllActiveJobs().call()
      jobs = [self._format_job_details(job, network) for job in raw_jobs]
      self.P(f"Active jobs found: {len(jobs)}", verbosity=2)
      return jobs

    def web3_get_block_number(self, network: str = None):
      """
      Return the latest block number of the network.

      Parameters
      ----------
      network : str, optional
        The network to use. Defaults to the current engine network.

      Returns
      -------
      int
        The latest block number.
      """
      w3vars = self._get_web3_vars(network)
      return int(w3vars.w3.eth.block_number)

    def web3_get_nd_link_events(self, from_block: int, to_block: int, network: str = None):
      """
      Return the ND `LinkNode` and `UnlinkNode` events in a block range.

      Both events are read with a single `eth_getLogs` call, so the range must
      fit the RPC block-range limit.

      Parameters
      ----------
      from_block : int
        First block of the range (inclusive).
      to_block : int
        Last block of the range (inclusive).
      network : str, optional
        The network to use. Defaults to the current engine network.

      Returns
      -------
      list[dict]
        Events in chain order. Each has `event` ("LinkNode" or "UnlinkNode"),
        `license_id`, `owner` (the transaction sender), `node_address`,
        `block_number` and `log_index`.

      Notes
      -----
      Events are not paired; do not assume a `LinkNode` follows an `UnlinkNode`.
      Transferring or burning a license unlinks its node with no link, and a
      relink can take two transactions in different ranges. For a transfer,
      `owner` is the transfer's sender (the seller or an approved operator).
      """
      w3vars = self._get_web3_vars(network)
      contract = w3vars.w3.eth.contract(
        address=to_checksum_address(w3vars.nd_contract_address),
        abi=EVM_ABI_DATA.ND_ABI,
      )
      events_by_topic = {
        "0x" + keccak(text="LinkNode(address,uint256,address)").hex(): (contract.events.LinkNode(), "to", "nodeAddress"),
        "0x" + keccak(text="UnlinkNode(address,uint256,address)").hex(): (contract.events.UnlinkNode(), "owner", "oldNodeAddress"),
      }
      self.P(f"`eth_getLogs` ND links {from_block}..{to_block} on {w3vars.network} via {w3vars.rpc_url}", verbosity=2)
      raw_logs = w3vars.w3.eth.get_logs({
        "address": contract.address,
        "topics": [list(events_by_topic)],
        "fromBlock": int(from_block),
        "toBlock": int(to_block),
      })

      events = []
      for raw_log in raw_logs:
        event, owner_key, node_key = events_by_topic["0x" + bytes(raw_log["topics"][0]).hex()]
        args = event.process_log(raw_log)["args"]
        events.append({
          "event": event.event_name,
          "license_id": int(args["licenseId"]),
          "owner": to_checksum_address(args[owner_key]),
          "node_address": to_checksum_address(args[node_key]),
          "block_number": int(raw_log["blockNumber"]),
          "log_index": int(raw_log["logIndex"]),
        })
      events.sort(key=lambda item: (item["block_number"], item["log_index"]))
      return events

    def web3_submit_attestation(
      self,
      function_name: str,
      function_args: list,
      signature_types: list,
      signature_values: list,
      tx_private_key: str,
      wait_for_tx: bool = False,
      timeout: int = 120,
      network: str = None,
      return_receipt=False,
    ):
      """
      Submit a generic attestation transaction to AttestationRegistry.

      The node signature is produced in SDK from `signature_types` and
      `signature_values`, then appended as the last argument in the contract
      function call.
      """
      assert isinstance(function_name, str) and len(function_name.strip()) > 0, "function_name is required"
      assert isinstance(function_args, (list, tuple)), "function_args must be a list/tuple"
      assert isinstance(signature_types, (list, tuple)) and len(signature_types) > 0, "signature_types are required"
      assert isinstance(signature_values, (list, tuple)) and len(signature_values) > 0, "signature_values are required"
      assert len(signature_types) == len(signature_values), "signature_types and signature_values length mismatch"
      assert isinstance(tx_private_key, str) and len(tx_private_key.strip()) > 0, "tx_private_key is required"

      sign_data = self.eth_sign_message(
        types=list(signature_types),
        values=list(signature_values),
      )
      node_signature = sign_data.get("signature")
      if not isinstance(node_signature, str) or len(node_signature.strip()) == 0:
        raise Exception("Failed to generate node signature for attestation.")

      w3vars = self._get_web3_vars(network)
      network = w3vars.network
      contract_address = w3vars.attestation_registry_address

      signer_account = self._get_eth_account_from_private_key(tx_private_key)
      from_address = signer_account.address

      contract = w3vars.w3.eth.contract(
        address=contract_address,
        abi=EVM_ABI_DATA.ATTESTATION_REGISTRY_ABI
      )
      contract_fn = getattr(contract.functions, function_name, None)
      if contract_fn is None:
        raise ValueError(f"Attestation function '{function_name}' not found in registry ABI.")
      tx_fn = contract_fn(*list(function_args), node_signature)

      gas_price = w3vars.w3.eth.gas_price
      estimated_gas = tx_fn.estimate_gas({"from": from_address})
      gas_cost = estimated_gas * gas_price
      eth_balance = w3vars.w3.eth.get_balance(from_address)
      if eth_balance < gas_cost:
        raise Exception("Insufficient ETH balance to cover gas fees.")

      nonce = w3vars.w3.eth.get_transaction_count(from_address)
      chain_id = w3vars.w3.eth.chain_id
      tx = tx_fn.build_transaction({
        "from": from_address,
        "nonce": nonce,
        "gas": estimated_gas,
        "gasPrice": gas_price,
        "chainId": chain_id,
      })
      self.P(
        f"Submitting attestation on {network} via {w3vars.rpc_url} from {from_address}"
      )

      signed_tx = w3vars.w3.eth.account.sign_transaction(tx, signer_account.key)
      tx_hash = w3vars.w3.eth.send_raw_transaction(signed_tx.raw_transaction)

      if wait_for_tx:
        tx_receipt = w3vars.w3.eth.wait_for_transaction_receipt(tx_hash, timeout=timeout)
        tx_hash_hex = tx_receipt.transactionHash.hex()
        self.P(f"Transaction mined: {tx_hash_hex}", color='g')
        if return_receipt:
          return tx_receipt
        return tx_hash_hex
      return tx_hash.hex()

    def web3_get_escrow_active_jobs(
      self,
      escrow_address: str,
      network: str = None
    ):
      """
      Retrieve active jobs from a specific escrow contract.

      Parameters
      ----------
      escrow_address : str
        The escrow contract address.

      network : str, optional
        The network to use. Defaults to the current engine network.

      Returns
      -------
      list[dict]
        Active jobs for the given escrow.
      """
      assert self.is_valid_eth_address(escrow_address), "Invalid escrow address"

      w3vars = self._get_web3_vars(network)
      network = w3vars.network
      contract = w3vars.w3.eth.contract(
        address=escrow_address,
        abi=EVM_ABI_DATA.CSP_ESCROW_ABI
      )
      self.P(f"`getActiveJobs` on {network} via {w3vars.rpc_url} (escrow {escrow_address})", verbosity=2)

      raw_jobs = contract.functions.getActiveJobs().call()
      jobs = [self._format_escrow_job_details(job, network, escrow_address) for job in raw_jobs]
      self.P(f"Escrow active jobs found: {len(jobs)}", verbosity=2)
      return jobs

    def web3_get_escrow_active_job_ids(
      self,
      escrow_address: str,
      network: str = None
    ):
      """
      Retrieve active job IDs from a specific escrow contract.

      Parameters
      ----------
      escrow_address : str
        The escrow contract address.

      network : str, optional
        The network to use. Defaults to the current engine network.

      Returns
      -------
      list[int]
        Active job identifiers for the given escrow.
      """
      jobs = self.web3_get_escrow_active_jobs(
        escrow_address=escrow_address,
        network=network
      )
      job_ids = [int(job.get("jobId")) for job in jobs if job.get("jobId") is not None]
      return job_ids

    def web3_get_csp_escrow_owner(self, escrow_address: str, network: str = None):
      """
      Retrieve the current owner for a CSP escrow from PoAI Manager.
      """
      assert self.is_valid_eth_address(escrow_address), "Invalid escrow address"

      w3vars = self._get_web3_vars(network)
      contract = w3vars.w3.eth.contract(
        address=w3vars.poai_manager_address,
        abi=EVM_ABI_DATA.POAI_MANAGER_ABI,
      )
      owner = contract.functions.escrowToOwner(escrow_address).call()
      return to_checksum_address(owner)

    def web3_get_csp_escrow_owner_transfer_from_tx(
      self,
      tx_hash: str,
      log_index: int = None,
      network: str = None,
    ):
      """
      Resolve and validate a CSP escrow owner transfer event from a mined tx.
      """
      if not isinstance(tx_hash, str) or not tx_hash.startswith("0x"):
        raise ValueError("Invalid transaction hash")
      if log_index is not None:
        log_index = int(log_index)

      w3vars = self._get_web3_vars(network)
      contract = w3vars.w3.eth.contract(
        address=w3vars.poai_manager_address,
        abi=EVM_ABI_DATA.POAI_MANAGER_ABI,
      )
      receipt = w3vars.w3.eth.get_transaction_receipt(tx_hash)
      receipt_status = getattr(receipt, "status", receipt.get("status", None))
      if receipt_status != 1:
        raise ValueError(f"Transaction {tx_hash} did not succeed")

      manager_address = to_checksum_address(w3vars.poai_manager_address)
      matching_logs = []
      decoded_logs = contract.events.CspEscrowOwnerTransferred().process_receipt(
        receipt,
        errors=DISCARD,
      )
      for event_log in decoded_logs:
        event_address = to_checksum_address(event_log["address"])
        if event_address != manager_address:
          continue
        event_log_index = int(event_log["logIndex"])
        if log_index is not None and event_log_index != log_index:
          continue
        matching_logs.append(event_log)

      if len(matching_logs) == 0:
        raise ValueError("No CspEscrowOwnerTransferred event found in transaction")
      if log_index is None and len(matching_logs) > 1:
        raise ValueError("Multiple CspEscrowOwnerTransferred events found; provide log_index")

      event_log = matching_logs[0]
      args = event_log["args"]
      escrow = to_checksum_address(args["escrow"])
      old_owner = to_checksum_address(args["oldOwner"])
      new_owner = to_checksum_address(args["newOwner"])

      current_owner = self.web3_get_csp_escrow_owner(
        escrow_address=escrow,
        network=w3vars.network,
      )
      if current_owner.lower() != new_owner.lower():
        raise ValueError(
          f"Escrow {escrow} is currently owned by {current_owner}, not transfer recipient {new_owner}"
        )

      block_number = getattr(receipt, "blockNumber", receipt.get("blockNumber", None))
      return {
        "network": w3vars.network,
        "tx_hash": tx_hash,
        "log_index": int(event_log["logIndex"]),
        "block_number": int(block_number) if block_number is not None else None,
        "escrow": escrow,
        "old_owner": old_owner,
        "new_owner": new_owner,
      }

    def web3_submit_node_update(
      self,
      job_id: int,
      nodes: list,
      wait_for_tx: bool = False,
      timeout: int = 120,
      network: str = None,
      return_receipt=False,
    ):
      """
      Submit nodes update for a given job.

      Parameters
      ----------
      job_id : int
        The job ID to update.
          
      nodes : list
        The list of new nodes running the job.
          
      network : str, optional
        The network to use. If None, uses the default self.evm_network.

      Returns
      -------
        The transaction hash.
      """
      assert isinstance(job_id, int), "Invalid job ID"
      assert isinstance(nodes, list), "Nodes must be a list"

      w3vars = self._get_web3_vars(network)
      network = w3vars.network
      poai_manager_contract = w3vars.w3.eth.contract(
        address=w3vars.poai_manager_address, abi=EVM_ABI_DATA.POAI_MANAGER_ABI
      )
      
      # Estimate gas fees for the token transfer.
      gas_price = w3vars.w3.eth.gas_price  # This fetches the current suggested gas price from the network.
      # Linear in node count covers _cacheNodesForJob + consensus + updateActiveNodes worst case.
      estimated_gas = 700_000 + 150_000 * len(nodes)
      gas_cost = estimated_gas * gas_price
      # Check that the sender's ETH balance can cover gas costs plus an extra buffer.
      eth_balance = w3vars.w3.eth.get_balance(self.eth_address)
      if eth_balance < gas_cost:
        raise Exception("Insufficient ETH balance to cover gas fees.")
      # Get the transaction count for the nonce.
      nonce = w3vars.w3.eth.get_transaction_count(self.eth_address)
      # Programmatically determine the chainId.
      chain_id = w3vars.w3.eth.chain_id

      # Build the transaction for the ERC20 transfer.
      tx = poai_manager_contract.functions.submitNodeUpdate(job_id, nodes).build_transaction({
        'from': self.eth_address,
        'nonce': nonce,
        'gas': estimated_gas,
        'gasPrice': gas_price,
        'chainId': chain_id,
      })
      self.P(f"Executing transaction on {network} via {w3vars.rpc_url}:\n {json.dumps(dict(tx), indent=2)}")
      
      # Sign the transaction using the internal account (via _get_eth_account).
      eth_account = self._get_eth_account()
      signed_tx = w3vars.w3.eth.account.sign_transaction(tx, eth_account.key)
      # Broadcast the transaction.
      tx_hash = w3vars.w3.eth.send_raw_transaction(signed_tx.raw_transaction)
      
      if wait_for_tx:
        # Wait for the transaction receipt if required.
        tx_receipt = w3vars.w3.eth.wait_for_transaction_receipt(tx_hash, timeout=timeout)
        tx_hash_hex = tx_receipt.transactionHash.hex()
        self.P(f"Transaction mined: {tx_hash_hex}", color='g')
        if return_receipt:          
          return tx_receipt
        else:
          return tx_hash_hex
      else:
        return tx_hash.hex()

    def web3_allocate_rewards_across_all_escrows(
      self,
      network: str = None,
      wait_for_tx=True,
      timeout=120,
      return_receipt=False,
    ):
      """
      Allocate rewards across all escrows.

      Parameters
      ----------
      network : str, optional
        The network to use. If None, uses the default self.evm_network.

      Returns
      -------
        The transaction hash.
      """
      w3vars = self._get_web3_vars(network)
      network = w3vars.network
      poai_manager_contract = w3vars.w3.eth.contract(
        address=w3vars.poai_manager_address, abi=EVM_ABI_DATA.POAI_MANAGER_ABI
      )
      
      # Estimate gas fees for the token transfer.
      gas_price = w3vars.w3.eth.gas_price  # This fetches the current suggested gas price from the network.
      estimated_gas = poai_manager_contract.functions.allocateRewardsAcrossAllEscrows().estimate_gas(
        {'from': self.eth_address}
      )
      gas_cost = estimated_gas * gas_price
      # Check that the sender's ETH balance can cover gas costs plus an extra buffer.
      eth_balance = w3vars.w3.eth.get_balance(self.eth_address)
      if eth_balance < gas_cost:
        raise Exception("Insufficient ETH balance to cover gas fees.")
      # Get the transaction count for the nonce.
      nonce = w3vars.w3.eth.get_transaction_count(self.eth_address)
      # Programmatically determine the chainId.
      chain_id = w3vars.w3.eth.chain_id

      # Build the transaction for the ERC20 transfer.
      tx = poai_manager_contract.functions.allocateRewardsAcrossAllEscrows().build_transaction({
        'from': self.eth_address,
        'nonce': nonce,
        'gas': estimated_gas,
        'gasPrice': gas_price,
        'chainId': chain_id,
      })
      self.P(f"Executing transaction on {network} via {w3vars.rpc_url}:\n {json.dumps(dict(tx), indent=2)}")
      
      # Sign the transaction using the internal account (via _get_eth_account).
      eth_account = self._get_eth_account()
      signed_tx = w3vars.w3.eth.account.sign_transaction(tx, eth_account.key)
      # Broadcast the transaction.
      tx_hash = w3vars.w3.eth.send_raw_transaction(signed_tx.raw_transaction)
      
      if wait_for_tx:
        # Wait for the transaction receipt if required.
        tx_receipt = w3vars.w3.eth.wait_for_transaction_receipt(tx_hash, timeout=timeout)
        tx_hash_hex = tx_receipt.transactionHash.hex()
        self.P(f"Transaction mined: {tx_hash_hex}", color='g')
        if return_receipt:          
          return tx_receipt
        else:
          return tx_hash_hex
      else:
        return tx_hash.hex()

    def web3_get_unvalidated_job_ids(
      self,
      oracle_address: str,
      network: str = None
    ):
      """
      Retrieve all the jobs that are pending validation and
      have not been validated by the given oracle.

      Parameters
      ----------
      oracle_address : str
        The oracle address to check for.
          
      network : str, optional
        The network to use. If None, defaults to self.evm_network.

      Returns
      -------
      list
        A list of unvalidated job IDs.
      """
      w3vars = self._get_web3_vars(network)
      network = w3vars.network
      contract = w3vars.w3.eth.contract(
        address=w3vars.poai_manager_address,
        abi=EVM_ABI_DATA.POAI_MANAGER_ABI
      )
      self.P(f"`getUnvalidatedJobIds` on {network} via {w3vars.rpc_url}", verbosity=2)

      result = contract.functions.getUnvalidatedJobIds(oracle_address).call()
      self.P(f"Unvalidated Job IDs: {result}", verbosity=2)
      return result

    def web3_get_first_closable_job_id(
      self,
      network: str = None
    ):
      """
      Retrieve the ID of the first job that can be closed using getFirstClosableJobId().

      Parameters
      ----------
      network : str, optional
        The network to use. If None, defaults to self.evm_network.

      Returns
      -------
      int or None
        The ID of the first closable job, or None if no such job exists.
      """
      w3vars = self._get_web3_vars(network)
      network = w3vars.network
      contract = w3vars.w3.eth.contract(
        address=w3vars.poai_manager_address,
        abi=EVM_ABI_DATA.POAI_MANAGER_ABI
      )
      self.P(f"`getFirstClosableJobId` on {network} via {w3vars.rpc_url}", verbosity=2)

      result = contract.functions.getFirstClosableJobId().call()
      if result == 0:
        result = None
      self.P(f"First closable job ID: {result}", verbosity=2)
      return result

    def web3_get_is_last_epoch_allocated(
      self,
      network: str = None
    ):
      """
      Check if the last epoch has been allocated using getIsLastEpochAllocated().

      Parameters
      ----------
      network : str, optional
        The network to use. If None, defaults to self.evm_network.

      Returns
      -------
      bool
        True if the last epoch has been allocated, False otherwise.
      """
      w3vars = self._get_web3_vars(network)
      network = w3vars.network
      contract = w3vars.w3.eth.contract(
        address=w3vars.poai_manager_address,
        abi=EVM_ABI_DATA.POAI_MANAGER_ABI
      )
      self.P(f"`getIsLastEpochAllocated` on {network} via {w3vars.rpc_url}", verbosity=2)

      result = contract.functions.getIsLastEpochAllocated().call()
      self.P(f"Last epoch allocated: {result}", verbosity=2)
      return result
    
    def web3_get_user_escrow_details(self, address: str, network: str = None):
      """
      Retrieve escrow details for a given wallet address.

      Parameters
      ----------
      address : str
        The Ethereum wallet address to check.
          
      network : str, optional
        The network to use. If None, defaults to self.evm_network.

      Returns
      -------
      dict
        A dictionary containing the user escrow details.
      """
      assert self.is_valid_eth_address(address), "Invalid Ethereum address"

      w3vars = self._get_web3_vars(network)
      network = w3vars.network
      contract = w3vars.w3.eth.contract(
        address=w3vars.proxy_contract_address,
        abi=EVM_ABI_DATA.PROXY_ABI,
      )
      self.P(f"`getUserEscrowDetails` on {network} via {w3vars.rpc_url}", verbosity=2)

      result = contract.functions.getUserEscrowDetails(address).call()
      details = {
        "network": network,
        "isActive": result[0],
        "escrowAddress": result[1],
        "escrowOwner": result[2],
        "permissions": result[3],
      }
      return details
    
    def _format_job_details(self, raw_job_details, network: str):
      """
      Normalize the job details tuple returned by the PoAI Manager contract.
      """
      return {
        "network": network,
        "jobId": raw_job_details[0],
        "projectHash": "0x" + raw_job_details[1].hex(),
        "requestTimestamp": raw_job_details[2],
        "startTimestamp": raw_job_details[3],
        "lastNodesChangeTimestamp": raw_job_details[4],
        "jobType": raw_job_details[5],
        "pricePerEpoch": raw_job_details[6],
        "lastExecutionEpoch": raw_job_details[7],
        "numberOfNodesRequested": raw_job_details[8],
        "balance": raw_job_details[9],
        "lastAllocatedEpoch": raw_job_details[10],
        "activeNodes": raw_job_details[11],
        "escrowAddress": raw_job_details[12],
        "escrowOwner": raw_job_details[13],
      }

    def _format_escrow_job_details(self, raw_job_details, network: str, escrow_address: str):
      """
      Normalize the job details tuple returned by CspEscrow.getActiveJobs.
      """
      return {
        "network": network,
        "jobId": raw_job_details[0],
        "projectHash": "0x" + raw_job_details[1].hex(),
        "requestTimestamp": raw_job_details[2],
        "startTimestamp": raw_job_details[3],
        "lastNodesChangeTimestamp": raw_job_details[4],
        "jobType": raw_job_details[5],
        "pricePerEpoch": raw_job_details[6],
        "lastExecutionEpoch": raw_job_details[7],
        "numberOfNodesRequested": raw_job_details[8],
        "balance": raw_job_details[9],
        "lastAllocatedEpoch": raw_job_details[10],
        "activeNodes": raw_job_details[11],
        "escrowAddress": escrow_address,
      }

  def get_deeploy_url(self):
    """
    Returns the deeploy URL from the environment or the network data

    Returns
    -------
    str
      the deeploy URL.

    """
    current_network = self.current_evm_network
    deeploy_api_base_url = EVM_NET_DATA[current_network][EvmNetData.EE_DEEPLOY_API_URL_KEY]
    return deeploy_api_base_url
