class EshipzError(Exception):
	"""Base error. `message` is safe to show to a user."""

	def __init__(self, message, status_code=None, response=None):
		super().__init__(message)
		self.message = message
		self.status_code = status_code
		self.response = response


class EshipzConfigError(EshipzError):
	"""Settings or Shipment data must be corrected. Retrying cannot help."""


class EshipzRejected(EshipzError):
	"""Eshipz or the courier clearly refused the request. Nothing was booked."""


class EshipzTemporary(EshipzError):
	"""The request certainly did not reach Eshipz (no connection, rate limit). Safe to retry."""

	def __init__(self, message, status_code=None, response=None, retry_after=None):
		super().__init__(message, status_code, response)
		self.retry_after = retry_after


class EshipzUncertain(EshipzError):
	"""No clear answer (timeout, 5xx). The request may have been carried out. Never repeat it blindly."""
