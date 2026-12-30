"""Tracking updates from the Eshipz webhook and from the scheduled sync."""

import hashlib
import hmac
import re
from datetime import datetime

import frappe
from frappe import _
from frappe.utils import cstr, get_datetime, now_datetime

from eshipz_integration.alerts import send_alert
from eshipz_integration.client import EshipzClient
from eshipz_integration.exceptions import EshipzError

BATCH_SIZE = 50
MAX_PER_RUN = 500
CLOSED = ("Delivered", "Returned", "Lost")
WEBHOOK_HEADER = "X-Eshipz-Webhook-Key"

# Eshipz's public docs do not list every tag, so tags are matched loosely and more can be added in Settings
RTO_WORDS = ("rto", "returntoorigin", "returned", "returning")
NDR_WORDS = (
	"attemptfail",
	"failedattempt",
	"undelivered",
	"notdelivered",
	"nondelivered",
	"deliveryfail",
	"deliveryexception",
	"ndr",
)


def classify(tag, subtag=None, settings=None):
	"""Returns delivered, returned, lost, rto, ndr or transit."""
	settings = settings or frappe.get_cached_doc("Eshipz Settings")
	words = [normalise(tag), normalise(subtag)]
	extra_ndr = [normalise(word) for word in cstr(settings.extra_ndr_tags).split(",") if word.strip()]

	def has(options):
		return any(option in word for word in words if word for option in options)

	if has(RTO_WORDS):
		return "returned" if has(("rtodelivered", "returned", "deliveredtoorigin")) else "rto"
	if has(NDR_WORDS) or has(extra_ndr):
		return "ndr"
	if "delivered" in words:
		return "delivered"
	if has(("lost",)):
		return "lost"
	return "transit"


def normalise(value):
	return re.sub(r"[^a-z]", "", cstr(value).lower())


# Scheduled sync


def sync_active_shipments():
	settings = frappe.get_cached_doc("Eshipz Settings")
	if not (settings.enabled and settings.sync_tracking):
		return
	rows = frappe.get_all(
		"Shipment",
		filters={
			"docstatus": 1,
			"eshipz_booking_status": "Booked",
			"awb_number": ["is", "set"],
			"tracking_status": ["not in", CLOSED],
		},
		fields=["name", "awb_number"],
		order_by="eshipz_last_synced asc, creation asc",
		limit=MAX_PER_RUN,
	)
	if not rows:
		return
	try:
		client = EshipzClient(settings)
		for start in range(0, len(rows), BATCH_SIZE):
			sync_batch(client, rows[start : start + BATCH_SIZE])
			frappe.db.commit()
	except EshipzError as e:
		frappe.log_error(title="Eshipz tracking sync", message=e.message)


def sync_batch(client, rows, shipment=None):
	names = {cstr(row.awb_number): row.name for row in rows}
	results = client.track(list(names), shipment)
	for result in results:
		name = names.get(cstr(result.get("tracking_number")))
		if not name:
			continue
		try:
			apply_result(name, result)
		except Exception:
			frappe.db.rollback()
			frappe.log_error(title=f"Eshipz tracking {name}")
	for row in rows:
		frappe.db.set_value("Shipment", row.name, "eshipz_last_synced", now_datetime(), update_modified=False)
	return len(results)


def apply_result(name, result):
	events = [
		{
			"tag": point.get("tag") or point.get("subtag"),
			"subtag": point.get("subtag"),
			"city": point.get("city"),
			"remark": point.get("remark"),
			"time": parse_time(point.get("date")),
		}
		for point in result.get("checkpoints") or []
	]
	events = sorted((event for event in events if event["time"]), key=lambda event: event["time"])
	apply_events(name, events, "Sync")

	values = {}
	if parse_time(result.get("expected_delivery_date")):
		values["eshipz_expected_delivery"] = parse_time(result["expected_delivery_date"]).date()
	if values:
		frappe.db.set_value("Shipment", name, values, update_modified=False)


def parse_time(value):
	"""Eshipz labels courier-local times as GMT, so the clock time is kept as it is."""
	if not value:
		return None
	for fmt in ("%a, %d %b %Y %H:%M:%S GMT", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S"):
		try:
			return datetime.strptime(cstr(value)[:29], fmt)
		except ValueError:
			continue
	try:
		return get_datetime(value).replace(tzinfo=None)
	except Exception:
		return None


def apply_events(name, events, source):
	"""Store new events and move the Shipment forward. Repeated or late events change nothing."""
	if not events:
		return
	doc = frappe.db.get_value(
		"Shipment",
		name,
		[
			"name",
			"awb_number",
			"tracking_status",
			"eshipz_last_event_time",
			"eshipz_ndr_status",
			"eshipz_tracking_tag",
		],
		as_dict=True,
		for_update=True,
	)
	settings = frappe.get_cached_doc("Eshipz Settings")
	last_time = doc.eshipz_last_event_time and get_datetime(doc.eshipz_last_event_time)
	fresh = []
	for event in events:
		is_new = insert_event(doc, event, source)
		if is_new and (not last_time or event["time"] >= last_time):
			fresh.append(event)
	if not fresh:
		return

	values, ndr_status, new_ndr = {}, cstr(doc.eshipz_ndr_status), None
	status = cstr(doc.tracking_status)
	for event in fresh:
		kind = classify(event["tag"], event["subtag"], settings)
		if status in CLOSED and kind not in ("returned", "delivered"):
			continue
		if kind == "delivered" and ndr_status == "RTO":
			# "Delivered" during a return means it came back to us
			kind = "returned"
		if kind == "delivered":
			status = "Delivered"
			values.update({"status": "Completed", "eshipz_delivered_on": event["time"]})
			ndr_status = "Resolved" if ndr_status else ""
			new_ndr = None
		elif kind == "returned":
			status, ndr_status, new_ndr = "Returned", "Returned", None
		elif kind == "lost":
			status = "Lost"
		elif kind == "rto":
			status, ndr_status, new_ndr = "In Progress", "RTO", None
		elif kind == "ndr":
			status, ndr_status, new_ndr = "In Progress", "Open", event
			values["eshipz_ndr_reason"] = cstr(event["remark"])[:500]
		else:
			status = status or "In Progress"
			if ndr_status in ("Open", "Action Sent") and normalise(event["tag"]) == "outfordelivery":
				ndr_status = "Reattempting"
				new_ndr = None

	latest = fresh[-1]
	values.update(
		{
			"tracking_status": status,
			"tracking_status_info": cstr(latest["remark"] or latest["tag"])[:140],
			"eshipz_ndr_status": ndr_status,
			"eshipz_tracking_tag": latest["tag"],
			"eshipz_tracking_subtag": latest["subtag"],
			"eshipz_last_event_time": latest["time"],
		}
	)
	if latest["city"]:
		values["eshipz_last_location"] = cstr(latest["city"])[:140]
	frappe.db.set_value("Shipment", name, values)

	if new_ndr:
		send_alert(name, _("Delivery failed"), new_ndr["remark"] or _("The courier could not deliver"))
	elif status == "Lost" and doc.tracking_status != "Lost":
		send_alert(name, _("Shipment lost"), latest["remark"])
	elif ndr_status in ("RTO", "Returned") and doc.eshipz_ndr_status != ndr_status:
		send_alert(
			name,
			_("Shipment is returning") if ndr_status == "RTO" else _("Shipment returned"),
			latest["remark"],
		)


def insert_event(doc, event, source):
	"""The key holds the clock minute, because the webhook and the sync may differ in seconds."""
	key = "|".join(
		(
			doc.name,
			cstr(doc.awb_number),
			event["time"].strftime("%Y-%m-%d %H:%M"),
			normalise(event["tag"]),
			normalise(event["remark"]),
		)
	)
	name = hashlib.sha1(key.encode()).hexdigest()[:20]
	if frappe.db.exists("Eshipz Tracking Event", name):
		return False
	row = frappe.get_doc(
		{
			"doctype": "Eshipz Tracking Event",
			"shipment": doc.name,
			"awb_number": doc.awb_number,
			"event_time": event["time"],
			"tag": cstr(event["tag"])[:140],
			"subtag": cstr(event["subtag"])[:140],
			"location": cstr(event["city"])[:140],
			"remark": cstr(event["remark"])[:500],
			"source": source,
		}
	)
	row.name = name
	row.flags.name_set = True
	row.insert(ignore_permissions=True, ignore_if_duplicate=True)
	return True


# Webhook


@frappe.whitelist(allow_guest=True, methods=["POST"])
def webhook():
	"""Eshipz posts tracking updates here. The secret header is set in the Eshipz portal."""
	settings = frappe.get_cached_doc("Eshipz Settings")
	secret = settings.get_password("webhook_secret", raise_exception=False)
	given = cstr(frappe.get_request_header(WEBHOOK_HEADER))
	if not (settings.enabled and secret and hmac.compare_digest(given.encode(), secret.encode())):
		raise frappe.AuthenticationError

	data = frappe.request.get_json(silent=True)
	if not isinstance(data, dict):
		return {"status": "ignored"}
	awb = cstr(data.get("tracking_number"))
	name = awb and frappe.db.get_value(
		"Shipment", {"awb_number": awb, "docstatus": 1, "eshipz_booking_status": "Booked"}, "name"
	)
	if not name:
		return {"status": "ignored"}

	message = cstr(data.get("tracking_msg"))
	remark, _sep, message_time = message.rpartition(" at ")
	event_time = parse_time(data.get("tracking_checkpoint_datetime")) or parse_time(message_time)
	if not parse_time(message_time):
		remark = message
	order_id = data.get("eshipz_ref_id")
	if order_id and not frappe.db.get_value("Shipment", name, "shipment_id"):
		frappe.db.set_value("Shipment", name, "shipment_id", cstr(order_id)[:140])
	apply_events(
		name,
		[
			{
				"tag": data.get("tracking_status"),
				"subtag": data.get("tracking_sub_status"),
				"city": None,
				"remark": remark.strip(),
				"time": event_time or now_datetime().replace(microsecond=0),
			}
		],
		"Webhook",
	)
	return {"status": "ok"}
