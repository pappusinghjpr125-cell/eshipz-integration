"""Thin HTTP client for the Eshipz REST API. Reference: https://apidocs.eshipz.com"""

import json
import time

import frappe
import requests
from frappe import _
from frappe.utils import cint

from eshipz_integration.exceptions import (
	EshipzConfigError,
	EshipzRejected,
	EshipzTemporary,
	EshipzUncertain,
)

DEFAULT_BASE_URL = "https://app.eshipz.com"
TIMEOUT = (10, 60)
# Eshipz documents 300 requests per 2 minutes in one place and per 1 minute in another.
# Stay well below the lower limit.
RATE_WINDOW_SECONDS = 120
RATE_LIMIT = 240
MAX_LOG_LENGTH = 60000


class EshipzClient:
	def __init__(self, settings=None):
		self.settings = settings or frappe.get_cached_doc("Eshipz Settings")
		self.token = self.settings.get_password("api_token", raise_exception=False)
		if not self.token:
			raise EshipzConfigError(_("Enter the API Token in Eshipz Settings"))
		self.base_url = (self.settings.base_url or DEFAULT_BASE_URL).rstrip("/")

	def get_services(self, payload, shipment=None):
		return self._request("POST", "/api/v2/services", payload, shipment)

	def create_shipment(self, payload, shipment=None, rule_based=False):
		path = "/api/v1/create-shipments" + ("/rule-based" if rule_based else "")
		return self._request("POST", path, payload, shipment)

	def cancel(self, order_id, shipment=None):
		return self._request("POST", "/api/v1/cancel", {"order_id": [order_id]}, shipment)

	def schedule_pickup(self, payload, shipment=None):
		return self._request("POST", "/api/v1/pickup", payload, shipment)

	def track(self, track_ids, shipment=None):
		"""track_ids: AWBs, Eshipz ids or our own references (max 50 in one call)."""
		result = self._request(
			"POST", "/api/v2/trackings", {"track_id": ",".join(track_ids)}, shipment, read_only=True
		)
		if not isinstance(result, list):
			return []
		return [row for row in result if isinstance(row, dict)]

	def ndr_request(self, instruction, shipment=None):
		return self._request("POST", "/alt-instruction/api/v1/ndr-request", [instruction], shipment)

	def pincode_serviceability(self, origin, destination):
		payload = {"origin_zip": origin, "destination_zip": destination}
		return self._request("POST", "/api/v1/pincode-serviceability", payload, read_only=True)

	def _request(self, method, path, payload, shipment=None, read_only=False):
		self._respect_rate_limit()
		started = time.monotonic()
		log = {"shipment": shipment, "endpoint": path, "request": payload}
		response = None
		try:
			response = requests.request(
				method,
				self.base_url + path,
				headers={"X-API-TOKEN": self.token, "Content-Type": "application/json"},
				json=payload,
				timeout=TIMEOUT,
				allow_redirects=False,
			)
			log["status_code"] = response.status_code
			result = self._parse(response)
			log["success"] = 1
			return result
		except requests.exceptions.ConnectTimeout as e:
			log["error"] = str(e)
			raise EshipzTemporary(_("Could not connect to Eshipz")) from e
		except requests.exceptions.RequestException as e:
			log["error"] = str(e)
			if is_not_sent(e):
				raise EshipzTemporary(_("Could not connect to Eshipz")) from e
			raise EshipzUncertain(_("Eshipz did not answer in time")) from e
		except Exception as e:
			log["error"] = str(e)
			raise
		finally:
			log["duration_ms"] = cint((time.monotonic() - started) * 1000)
			log["response"] = response.text if response is not None else None
			write_log(log)

	def _parse(self, response):
		code = response.status_code
		try:
			body = response.json()
		except ValueError:
			body = None

		if code == 429:
			raise EshipzTemporary(
				_("Eshipz rate limit reached"), code, body, cint(response.headers.get("Retry-After")) or 60
			)
		if code in (401, 403):
			raise EshipzConfigError(
				_("Eshipz refused the API Token (HTTP {0}). Check Eshipz Settings.").format(code), code, body
			)
		if 400 <= code < 500:
			raise EshipzRejected(extract_message(body) or _("Eshipz error HTTP {0}").format(code), code, body)
		if code >= 300:
			raise EshipzUncertain(
				_("Eshipz server error HTTP {0}. {1}").format(code, extract_message(body) or ""), code, body
			)
		if body is None:
			raise EshipzUncertain(_("Eshipz sent an unreadable answer"), code)

		# Some errors come back as HTTP 200 with the real code inside the body
		inner = get_inner_code(body)
		if inner >= 500:
			raise EshipzUncertain(extract_message(body) or _("Eshipz server error"), inner, body)
		if inner >= 400:
			raise EshipzRejected(extract_message(body) or _("Rejected by Eshipz"), inner, body)
		return body

	def _respect_rate_limit(self):
		window = int(time.time() // RATE_WINDOW_SECONDS)
		key = frappe.cache.make_key(f"eshipz_rate:{window}")
		count = frappe.cache.incr(key)
		if count == 1:
			frappe.cache.expire(key, RATE_WINDOW_SECONDS * 2)
		if count > RATE_LIMIT:
			raise EshipzTemporary(_("Too many Eshipz requests just now"), retry_after=RATE_WINDOW_SECONDS)


def is_not_sent(error):
	"""True only if no connection was ever made, so Eshipz cannot have acted on the request."""
	reason = getattr(error.args[0], "reason", None) if error.args else None
	return type(reason).__name__ in ("NewConnectionError", "NameResolutionError", "ConnectTimeoutError")


def get_inner_code(body):
	if not isinstance(body, dict):
		return 0
	meta = body.get("meta")
	if isinstance(meta, dict) and str(meta.get("code") or "").isdigit():
		return cint(meta["code"])
	status = body.get("status")
	return cint(status) if str(status or "").isdigit() else 0


def extract_message(body):
	if isinstance(body, str):
		return body[:500]
	if not isinstance(body, dict):
		return None
	meta = body.get("meta") if isinstance(body.get("meta"), dict) else {}
	parts = []
	for source, keys in (
		(meta, ("message", "details")),
		(body, ("msg", "message", "error", "remark", "remarks")),
	):
		for key in keys:
			value = source.get(key)
			if value and value not in ("OK", "Success"):
				parts.append(value if isinstance(value, str) else json.dumps(value))
	if not parts and isinstance(body.get("status"), str) and not body["status"].isdigit():
		parts.append(body["status"])
	return " | ".join(dict.fromkeys(parts))[:500] or None


def write_log(log):
	"""Never let logging break a booking. The API Token is sent in a header, so it is never logged."""
	try:
		doc = frappe.new_doc("Eshipz API Log")
		doc.update(
			{
				"shipment": log.get("shipment"),
				"endpoint": log.get("endpoint"),
				"status_code": log.get("status_code"),
				"success": log.get("success") or 0,
				"duration_ms": log.get("duration_ms"),
				"request": json.dumps(log.get("request"), indent=1, default=str)[:MAX_LOG_LENGTH],
				"response": (log.get("response") or "")[:MAX_LOG_LENGTH],
				"error": (log.get("error") or "")[:1000],
			}
		)
		doc.insert(ignore_permissions=True, ignore_links=True)
	except Exception:
		frappe.log_error(title="Eshipz: could not write API log")
