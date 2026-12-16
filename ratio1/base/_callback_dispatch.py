"""Track fixed failure stages at SDK message-consumer boundaries."""

from contextvars import ContextVar


_CALLBACK_FAILURE_STAGE = ContextVar('sdk_callback_failure_stage', default=None)


def _mark_callback_failure_stage(stage):
  """Record a known failing stage inside an active message consumer.

  Parameters
  ----------
  stage : str
    SDK-defined error category.

  Returns
  -------
  None

  Examples
  --------
  >>> _mark_callback_failure_stage('decode')
  """
  if _CALLBACK_FAILURE_STAGE.get() is not None:
    _CALLBACK_FAILURE_STAGE.set(stage)


def _invoke_application_callback(callback, *args):
  """Invoke a registered application callback and retain its failure origin.

  Parameters
  ----------
  callback : callable
    Registered session, pipeline or instance callback.
  *args : tuple
    Original positional callback arguments.

  Returns
  -------
  object
    Original callback result.

  Examples
  --------
  >>> _invoke_application_callback(str, 1)
  '1'
  """
  try:
    return callback(*args)
  except Exception:
    _mark_callback_failure_stage('application_callback')
    raise  # Leave exception and queue handling at their existing boundary.
