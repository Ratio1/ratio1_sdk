# Runtime notes

Non-obvious behavior and contracts that are easy to break, grouped by subsystem. Read the section
for the area you change. Keep each entry current: edit or delete it when the code changes.

## Sessions and addressing

- `Session` owns comms and callbacks, `Pipeline` groups plugin instances, `Instance` is one plugin
  instance, and `CustomPluginTemplate` mirrors the on-node plugin API for remote code.
- Node addresses use the `0xai_` prefix. The session `name` becomes `INITIATOR_ID` and
  `SESSION_ID`. `EE_PAYLOAD_PATH` is `[node, pipeline, signature, instance]` and still carries the
  node alias, not the address (TODO in `ratio1/base/generic_session.py`).
- Pipeline and instance configs are normalized to uppercase; pipeline config embeds `PLUGINS`.
  `attach_*` flows use the config reported in heartbeats; notifications resolve `Transaction`s.
- Heartbeats and net-config update `_dct_can_send_to_node`: only whitelisted or unsecured nodes are
  sendable. Net-config requests go to `admin_pipeline`/`NET_CONFIG_MONITOR`, at most every
  `SDK_NETCONFIG_REQUEST_DELAY` (300 s) per node.

## MQTT and comms

- The default session has three communicators (payloads, heartbeats plus control, notifications),
  each with its own thread and queue. Inbound handling is JSON, optional decrypt, formatter decode
  (`EE_FORMATTER` through `IOFormatterWrapper`), then session, pipeline, instance and transaction
  callbacks.
- Topics come from `CONFIG_CHANNEL`, `CTRL_CHANNEL`, `NOTIF_CHANNEL` and `PAYLOADS_CHANNEL`. The code
  default root topic is `naeural` (override with `EE_ROOT_TOPIC`); `SUBTOPIC` is `address` or
  `alias`.
- Receive callbacks admit into a bounded FIFO that rejects the newest message without blocking
  Paho; saturation and post-close rejections are counted separately. It is process-local, not
  durable.
- Readiness, SUBACK waiters and publish accounting belong to one client generation. Take the client
  lock before subscription/lifecycle locks and keep Paho calls and waits outside them. A handoff
  that returns after its generation retired is abandoned, not pending. Publish states (local
  rejection, Paho handoff, QoS completion, abandoned) never prove the node executed anything.
- `MQTTWrapper.get_receive_diagnostics()` and `MqttSession.get_mqtt_receive_diagnostics()`
  show broker request and acknowledgement independently of the wrapper's readiness policy.
  The 10-second CONNACK timeout spans short client retries. SUBACK times out 10 seconds after
  an outstanding subscribe handoff. A SUBACK resolves its matching request. Other pending
  requests keep their deadline while an existing grant remains effective. The 60-second silence
  watch starts after broker-confirmed receive subscriptions. The standalone SDK enables it
  when the full-network receiver actually subscribes to its fixed broadcast heartbeat filter.
  Wildcard or shared filters do not establish that the receiver expects broadcast heartbeats.
  Any delivery on a mixed broadcast and addressed receiver renews its channel-wide watch.
- MQTT logging calls run on one worker that drains an ordered, bounded process-wide queue and exits
  when idle. Broker callbacks, receive admission, and connection teardown proceed independently of the
  logging sink. A blocked custom sink can delay other log text in that process.
  `diagnostic_logs_dropped` counts events from the wrapper that could not be queued.
  A child created by fork starts with a fresh diagnostics queue for its new wrappers.
- MQTT logs identify the wrapper by a process-local ordinal and the client by its generation.
  When the wrapper uses the SDK logger's ID generator, use `client_id_suffix` to match the
  final underscore-separated component of the unchanged MQTT client ID in broker logs.
  Wrappers with a custom ID generator expose only the local ordinal and generation. The broker
  candidate number is its one-based slot in the deduplicated primary and fallback list. `route-N` is the one-based index in the effective receive-filter order.
  A filter's first matching delivery is timed against its own broker acknowledgement and
  shows pending subscription status if it came earlier. An overlapping match contributes
  once to the channel's delivery count. Delivery timestamps and counts reset with the client. `received_total`,
  `reconnect_count`, and `processed_count` cover the wrapper lifetime, so processing buffered
  messages cannot imply delivery on the new client. Standalone sessions count a returned
  handler after decode and dispatch checks. The snapshot reports a historical safe failure
  code even after recovery.
- Initial subscriptions run before the session main-loop thread starts, so cancellation reads a
  sticky shutdown request, not the running flag. Test the first constructor connection explicitly:
  later reconnects can hide missing startup subscriptions (`tests/test_mqtt_session_startup_live.py`).
- Session startup requires a complete verified dAuth profile or a compatible local MQTT profile.
  The signed profile uses port 8883 and TLS when the issuer omits those settings. A local profile
  can choose its own endpoint, account and TLS policy. Explicit config and constructor passwords
  override the selected destination. A file can override a signed password when it also specifies
  the matching host, user and port. Session startup keeps the ten protected dAuth credentials from
  SDK config files out of the process environment. The stock CLI also defers those keys and the
  Session's MQTT settings during startup. `EE_MQTT` and a nonempty `EE_MQTT_HOSTS` require the same
  file or legacy process profile to provide a compatible host and user. `EE_PASS` and `AIXP_PASS` may be
  supplied separately for a deliberately configured local broker. Explicit loaders and separate
  R1FS constructor inputs still support local provisioning.
- Signed credentials may use only the signed primary and `EE_MQTT_HOSTS` list. Explicit `HOSTS`
  may narrow that list. Use `[]` for the primary only. Local credentials use the local pool.
  `MQTTWrapper` selects candidates per communicator, visits all before reporting a failed burst,
  and retries the last good endpoint first. Candidates share port, auth, TLS and network. Test with
  `tests/test_mqtt_broker_failover.py` plus the lifecycle and startup tests.
- A local Session honors an explicit `SECURED` setting. With that setting omitted, a complete
  verified dAuth assignment supplies the transport for a matching hostname and effective port.
  The local pool keeps TLS if the matching primary requires it. Signed plaintext applies only
  to the matching endpoint. An independent local profile defaults to TLS on 8883 and plaintext
  on other ports. A TLS assignment's password still requires TLS.
- QoS config keeps the historical `int(value)` conversion, then checks `[0, 1, 2]`: bools, numeric
  floats (truncated) and integer strings like `01`, `+1`, `0_1` pass; `"true"`, `"1.0"` and
  out-of-range values fail. Do not reuse this leniency for TLS or new settings
  (`tests/test_mqtt_channel_qos.py`).
- Addressed payloads (`EE_DESTINATION`) fan out only when the payload channel has an addressed topic
  template such as `TARGETED_TOPIC`; otherwise the SDK sends one broadcast.
  `EE_DISABLE_ADDRESSED_PAYLOAD_SUBS` is the receive-side rollout flag.

## Heartbeats and observation modes

- `Session` defaults to `full_network` (global CTRL subscription). `selected_nodes` subscribes to
  exact addressed CTRL topics and checks signed raw heartbeat identity and freshness before
  formatter decoding. `summary_discovery` has no CTRL subscription and learns nodes only from fresh
  signed `NET_MON_01` payloads by configured trusted addresses. Modes are fixed for a session's
  lifetime, never fall back to global CTRL, and report status through
  `get_heartbeat_observation_status()`.
- Formatter decoding can overwrite routing fields. In `summary_discovery`, reject decoded NetMon
  messages without raw-envelope authorization before discovery or callbacks; tests must leave the
  worker filter unset so it cannot hide a missing guard.
- Heartbeat v2 callbacks keep `ENCODED_DATA` and also merge the decompressed body into the same
  dict, so callback-level sizes double-count that section compared with the wire.

## Signing, encryption and dAuth

- `DefaultBlockEngine` is ECDSA secp256k1; payloads can be signed and AES-GCM encrypted, also to
  several recipients (`EE_IS_ENCRYPTED`, `EE_ENCRYPTED_DATA`).
- Signing canon `v2` includes `SIGN_CANON_V` in the signed hash, so older SDKs that hash unknown
  fields still verify it; `v1` stays supported. Without `SIGN_CANON_V`, verification tries the
  current encoder without that field, then `v1`. Stats buckets are `v1`, `v2` and `unversioned`
  (a verification path, not a wire version). Cross-version checks: `xperimental/sign/test_sign2.py`.
- Canon verification stats use one coalescing background writer. Hot-path callers can pass
  `persist_canon_stats=False` and flush after their worker drains.
- `dauth_autocomplete` posts a signed request to `EE_DAUTH_URL` (or the network default) with a
  timeout; it may fill `EE_*` environment keys and whitelist addresses.
- `get_dauth_job_secret_bundle(job_id, revision=None)` signs the immutable
  `DEEPLOY_SPECS.secret_revision` and validates the response and decrypted bundle against it.
  Omitting the revision is allowed only for existing unversioned pipelines; explicit revisions
  never fall back. Rejections carry `retryable`: authorization, revocation and malformed responses
  raise `ValueError`; transport, unavailable replicas and registry RPC failures raise
  `RuntimeError`. The placeholder is `DAUTH_SECRET_PLACEHOLDER` (`__R1_DAUTH_SECRET__`).
- `reconcile_dauth_job_secrets()` sends signed lifecycle prepare/status/commit/revoke/delete and
  reconcile requests, binds replies to the operation, plan and action, and returns redacted configs
  and their CID, never bundles. It never retries: a timeout can follow a successful write, and
  Core's coordinator journal owns recovery.
- dAuth clients log no request or answer body that carries secrets. Of an answer they log the
  server's alias and address and the names of the keys it sets. `dauth_autocomplete` also logs the
  `error` of a refusal as the server sent it, and the text of an answer whose HTTP status is not
  200. `reconcile_dauth_job_secrets` logs a signed refusal with the server's alias and the action
  only: the `error` of that answer stays out of the log and out of the raised error
  (`tests/test_dauth_reconciliation_client.py`).
- `reconcile_dauth_job_secrets` names one refusal. A refusal whose `reason` field (`DAUTH_REASON`)
  is `record_too_large` (`DAUTH_REASON_RECORD_TOO_LARGE`: the chain store refused a secret record of
  the job for its size, the new revision's or the current one's kept for a rollback) raises
  `DauthSecretRecordTooLarge`, a `ValueError`, with the client's own fixed text, once the answer's
  signature, signer and nonce passed. Any other `reason`, or none, raises the `RuntimeError` of
  every other refusal. The set of codes is closed: a new one needs a change here and in dAuth.
- Oracle registry reads in `ratio1/bc/evm.py` share a 600-second process-wide cache per network,
  RPC endpoint, contract and method, also used by `web3_is_dauth_oracle`. Refreshes serialize per
  entry, an expired snapshot never authorizes after a failed refresh, and registry changes can take
  ten minutes to appear. A failed refresh is remembered per entry for three times the time its
  read took (`ORACLE_REGISTRY_FAILURE_FACTOR`, public: the edge node's dAuth server imports it),
  counted from the failure on the monotonic clock: until then the registry is not read,
  and every caller gets a copy of that read's error at once, made for it, with no traceback, cause
  or context of another caller. The memory keeps a copy too, but a copy keeps the error's arguments:
  for a timeout or a refused connection they hold the caught transport error, whose traceback still
  reaches the failed read's frames and local data until the registry answers again. An endpoint
  that never answers holds a caller about 20 s once in 80 s per registry, not on every call, and
  the registry stays unanswered for up to 60 s after such an endpoint answers again (120 s when the
  connection never completes to a host name of two addresses). A read that fails within
  milliseconds (an error answer, a refused connection) is made again milliseconds later. One line
  is logged when a registry's read first fails, and none again until it has answered
  (`tests/test_evm_oracle_registry_cache.py`).
- The engine's RPC client (`_rpc_provider` in `ratio1/bc/evm.py`) gives retryable reads two
  10-second attempts. A connected endpoint that never answers raises after about 20 seconds.
  A connection that never completes costs 10 seconds per address on each attempt. The client
  caches successful chain ID responses per client and thread. It disables the library's cache
  threshold lookup so overlapping reads cannot switch off caching. Each `network=` call builds
  its own client (`tests/test_evm_rpc_bounds.py`).
- A raw signed transaction uses a separate 30-second HTTP request. The client disables retries and
  redirects and verifies that the acknowledgement matches the hash of the submitted bytes. RPC
  rejections, including `already known`, surface as errors. A transport failure can leave acceptance
  unknown. Receipt polling starts after acknowledgement and uses the caller's receipt timeout.

## Deeploy and webapps

- Deeploy HTTP helpers need a caller-persisted `request_id` and a paid `job_id`. A timeout means
  acceptance is unknown: retry the same intent and ID or check `deeploy_get_deployment_status`.
  HTTP 202 means durably accepted, not ready. `deeploy_close` needs `expected_revision` and deletes
  the whole job. `deeploy_get_read_auth` signs only a nonce; the server authorizes each poll result.
- API base URLs come from the EVM network config (`EE_DEEPLOY_API_URL`).
- `WebappPipeline` reads `APP_URL` or `NGROK_URL` from payloads; tunnel engines are `ngrok` and
  `cloudflare`.
- The upgraded worker resets saved `CONTAINER_APP_RUNNER` and `WORKER_APP_RUNNER` permissions
  from earlier policies, including existing worker overrides. Optional permissions default to off.
  Networking defaults to Automatic, which still follows declared R1FS, CStore and semaphore dependencies.
- For direct SDK deployments, set a flat permission such as `writable_root=True` at creation or in
  `instance.update_instance_config(writable_root=True)`, then deploy. Use `edge_node_networking=None`
  to restore Automatic. The SDK stores these decisions in version 2 grant maps on the base row and
  eligible overlay layers. Copies and ordinary edits keep version 2 grants. Use an instance delta
  to make new flat permission choices on an existing runner.
- A complete pipeline export passed as `config=` retains saved v2 grants when a pipeline is
  created on another worker. Pass deliberate permission choices through `plugins=` in
  `create_pipeline()` or `create_or_attach_to_pipeline()`, or through the instance APIs.
- The SDK mirrors its full rows and permission deltas for workers that implement the previous
  typed flat settings. Those workers keep their old local policy until they receive updated settings.

### App startup changes and volume resets

Standard `CONTAINER_APP_RUNNER` and `WORKER_APP_RUNNER` instances have two independent
app controls. `allow_app_env_overrides=True` lets the application request changes to
its startup environment. `allow_app_volume_reset=True` lets it request erasure of
data in its runner-managed fixed-size volumes. New instances default both controls
to off. The options accept booleans in `create_plugin_instance()`, the direct web app
helpers, and explicitly authored `plugins=`. App controls belong on the base
instance, outside per-node overlays. Existing `SYNC` settings and the six v2
runner security choices use their existing configuration.

```python
pipeline, app = session.create_container_web_app(
    node=node_address,
    name="example",
    image="nginx:stable",
    tunnel_engine_enabled=False,
    allow_app_env_overrides=True,
)
pipeline.deploy()

app_id = app.instance_id
pipeline = session.attach_to_pipeline(node=node_address, name="example")
app = pipeline.attach_to_plugin_instance("CONTAINER_APP_RUNNER", app_id)
app.update_instance_config(allow_app_env_overrides=False)
pipeline.deploy()
```

An attached edit only changes the controls you provide. A saved pipeline copied
with `get_full_config()` and restored through `config=` retains independently
versioned settings. Older copies with raw `ENV_OVERRIDES` or `RESET` values
default those settings to off. On an upgraded worker, already accepted
environment overrides continue to apply after you disable new requests.

For a Deeploy launch, use the same named arguments in
`deeploy_launch_container_app()`. When supplied, the signed request includes
`runner_app_controls_version: 1` and the selected nested `ENABLED` values.
The updated coordinator adds each admitted control's worker version.

An older coordinator may forward the `ENABLED` values without their individual
version, so an upgraded worker will keep those controls off. An older worker treats
omitted control blocks as enabled. A complete direct SDK deployment carries explicit
disabled values for unselected controls, and an attached edit carries an explicit
disabled value when you pass `False`. On an older worker, disabling new environment
requests also prevents saved overrides from applying during that launch. Update
the worker to retain saved overrides while requests are disabled.

## R1FS and IPFS

- `R1FSEngine` transfers through an IPFS relay configured by `EE_IPFS_RELAY`,
  `EE_SWARM_KEY_CONTENT_BASE64` and `EE_IPFS_RELAY_API`; downloads land under `_local_cache/_output`.
- The daemon is always launched with an empty Bootstrap list. Kubo 0.35 dials Bootstrap peers while
  the daemon is still being built, before Bitswap watches connections, and a link opened that early
  never carries a block request for as long as it lives (pings and circuits still work on it). A
  relay within about a millisecond loses that race on most starts. `R1FSEngine` holds the configured
  peers back, and once the daemon API answers it runs `swarm connect` for each and puts it back in
  the list, so later re-dials behave as before. Right before each such dial it runs
  `swarm disconnect /p2p/<peer id>`, so a connection the peer opened while the daemon was being
  built is not kept as "already connected" (in the lab 7 of 40 starts were blind without it, 0 of
  40 with it, for about 40 ms more per start). Proof of block transfer is a want that reaches the
  relay (`ipfs bitswap wantlist --peer=<node>` on the relay), not a peer line or a ping.
- When the relay is not connected after the daemon is up, the `maybe_start_ipfs` call that launched
  the daemon dials it up to 6 times, 10 s apart (each try but the last bounded at 10 s), before
  R1FS is left off for the run. The last try is the single dial of before (90 s bound) and ends
  with the same red line; each failed try before it also prints the command runner's red line and
  a yellow next-try line. A call that finds the daemon already running (a serving process) dials
  once, as before. With the relay down, the bounds the launching call waits for the relay add up to
  285 s (5 s disconnect and 90 s held-back dial at the launch, five 10 s tries and five 10 s pauses,
  a 90 s last try); in the lab, with each dial failing after 4 to 5 s, such a start ended about
  84 s later than a normal one, and a relay back about 25 s into the start was connected on the
  second try, about 19 s later.
- A failed read of a CID the relay had already accepted prints one boxed red `RELAY DATA PATH` line
  (at most one per 600 s) with the direct-link state and the Bitswap ledger for the relay. The
  background relay pass then closes the relay link by peer id and dials it once (at most one
  reconnect per printed line), and says the outcome in a second boxed red line; in the lab this
  repaired 10 of 10 blind links, and the next read succeeded in 0.2 to 0.3 s.
- CIDs are accepted only as bare CIDs (ASCII letters and digits, at most 255; `is_pinned`,
  `is_cid_available` and `cleanup_downloads` still handle None and "" as before), and any other
  value is refused before any file is deleted or any `ipfs` command or relay request runs. A
  file name (`fn`) given to `add_json`, `add_pickle`, `calculate_json_cid` or `calculate_pickle_cid`
  must be a plain name and is refused before anything is written; `add_yaml` does not refuse its
  `fn` and uses it only when it has no path part. A download is checked only after `get_file`
  removed the previous `<local_folder>/<cid>` (a link there is removed itself, whether its target
  exists or not) and `ipfs get` wrote the new one. A root that is a link or not a folder, or a
  folder that does not hold exactly one entry, is refused and left on disk, with nothing read,
  written or deleted through a link. An entry that is a link or not a regular file is refused
  before it is opened. A file name stored in the object's metadata that is not a plain name is
  refused after that metadata was read and decrypted, but before any plaintext is written. In
  these last two cases `<local_folder>/<cid>` is then removed.
- The same-host relay workaround is opt-in (`EE_R1FS_SAMEHOST_RELAY_FIX`), because local
  control-plane reachability did not prove block transfer. It requires the relay to appear on the
  exact local multiaddr before changing filters or bootstrap, records state in
  `${IPFS_PATH}/.r1fs_samehost_relay_fix.json` (including cached negative proofs) and restarts the
  daemon only when config changed. Enable it by default only with transfer-path evidence.

## CLI and logging

- `r1ctl` stores user config in `~/.ratio1/config`; `reset_config` copies `.env` when present; the
  default alias is `R1SDK` (`EE_SDK_ALIAS`).
- On Windows, `os.execv` splits a multi-word `python -c` payload, so `r1ctl update` passes a
  whitespace-free base64 launcher (`ratio1/cli/package_update.py`). Keep a Windows process
  replacement check whenever the updater changes.
- `BaseLogger` persists asynchronously through a bounded writer queue, enqueuing deltas by index.
  Flushes trigger on idle time, buffered lines or errors; idle flush is evaluated on the next log
  call, so a quiet burst waits for the next call or shutdown. A forced save with a full queue saves
  synchronously; a non-forced overflow counts the lines as dropped. Telemetry:
  `get_log_writer_telemetry`.
- `xperimental/logger/logger_tester.py --ci` stress-tests the logger and checks that at least 50
  threads × 200 lines are fully persisted.
