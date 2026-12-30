"""Courier booking for Shipments.

Booking states (Shipment.eshipz_booking_status):
  Queued -> Booking -> Booked
                    -> Retry Scheduled  request certainly did not reach Eshipz, retried automatically
                    -> Failed           refused, or data must be corrected
                    -> Needs Review     no clear answer; Eshipz is checked before anything is sent again
"""

from urllib.parse import quote, urlparse

import frappe
import requests
from frappe import _
from frappe.utils import add_to_date, cint, cstr, flt, get_datetime, now_datetime

from eshipz_integration import payload as payloads
from eshipz_integration.alerts import send_alert
from eshipz_integration.client import EshipzClient
from eshipz_integration.exceptions import (
	EshipzConfigError,
	EshipzError,
	EshipzRejected,
	EshipzTemporary,
	EshipzUncertain,
)

BOOKABLE_STATES = ("", "Queued", "Retry Scheduled", "Failed", "Skipped", "Cancelled")
STUCK_AFTER_MINUTES = 15
MAX_LABEL_SIZE = 15 * 1024 * 1024

EMPTY_ON_COPY = (
	"eshipz_booking_status",
	"eshipz_reference",
	"eshipz_vendor_id",
	"eshipz_label",
	"eshipz_label_url",
	"eshipz_error",
	"eshipz_attempts",
	"eshipz_last_attempt",
	"eshipz_next_retry",
	"eshipz_allocation_log",
	"eshipz_tracking_tag",
	"eshipz_tracking_subtag",
	"eshipz_last_location",
	"eshipz_last_event_time",
	"eshipz_last_synced",
	"eshipz_expected_delivery",
	"eshipz_delivered_on",
	"eshipz_ndr_status",
	"eshipz_ndr_reason",
)
CORE_EMPTY_ON_COPY = (
	"awb_number",
	"shipment_id",
	"service_provider",
	"carrier",
	"carrier_service",
	"shipment_amount",
	"tracking_url",
	"tracking_status",
	"tracking_status_info",
)


def get_settings():
	return frappe.get_cached_doc("Eshipz Settings")


# Document events


def reset_copied_fields(doc, method=None):
	"""An amended or duplicated Shipment must not inherit the old AWB."""
	if doc.get("eshipz_reference") or doc.amended_from:
		for fieldname in EMPTY_ON_COPY + CORE_EMPTY_ON_COPY:
			doc.set(fieldname, None)


def validate_shipment(doc, method=None):
	if payloads.is_cod(doc) and flt(doc.eshipz_cod_amount) <= 0:
		frappe.throw(_("Enter the COD Amount"))


def before_submit(doc, method=None):
	settings = get_settings()
	if not settings.enabled:
		return
	if doc.meta.has_field("book_with_rapidshyp"):
		doc.book_with_rapidshyp = 0
	if should_auto_book(doc, settings):
		try:
			payloads.build_shipment(doc, settings)
		except EshipzConfigError as e:
			frappe.throw(e.message.replace("\n", "<br>"), title=_("Eshipz"))


def on_submit(doc, method=None):
	settings = get_settings()
	if not settings.enabled:
		return
	if should_auto_book(doc, settings):
		doc.db_set("eshipz_booking_status", "Queued")
		enqueue_booking(doc.name)
	elif doc.get("eshipz_do_not_book"):
		doc.db_set("eshipz_booking_status", "Skipped")


def before_cancel(doc, method=None):
	status = doc.get("eshipz_booking_status")
	if status in ("Booking", "Needs Review"):
		frappe.throw(
			_("The Eshipz booking is {0}. Resolve it before you cancel this Shipment.").format(
				frappe.bold(_(status))
			)
		)
	if status == "Booked":
		if doc.tracking_status == "Delivered":
			frappe.throw(_("This Shipment is already delivered"))
		cancel_with_courier(doc.name)
		# This document is about to be saved, so take over what cancel_with_courier has just stored
		stored = frappe.db.get_value("Shipment", doc.name, EMPTY_ON_COPY + CORE_EMPTY_ON_COPY, as_dict=True)
		doc.update(stored)
	elif status in ("Queued", "Retry Scheduled"):
		doc.eshipz_booking_status = "Cancelled"


def should_auto_book(doc, settings):
	return bool(
		settings.auto_book_on_submit
		and not doc.get("eshipz_do_not_book")
		and not doc.awb_number
		and not doc.get("rapidshyp_awb")
	)


def enqueue_booking(name):
	frappe.enqueue(
		"eshipz_integration.booking.book",
		queue="default",
		timeout=600,
		job_id=f"eshipz-book-{name}",
		deduplicate=True,
		enqueue_after_commit=True,
		shipment=name,
	)


# Booking


def book(shipment, service=None):
	"""Book one Shipment. Safe to call twice: only one caller can claim it."""
	settings = get_settings()
	if not settings.enabled:
		return
	doc = claim(shipment)
	if not doc:
		return

	try:
		client = EshipzClient(settings)
		data, chosen = place_booking(client, doc, settings, service)
		save_booking(doc, data, chosen)
	except EshipzUncertain as e:
		mark_for_review(doc, e.message)
		check_uncertain_booking(doc.name)
	except EshipzTemporary as e:
		schedule_retry(doc, settings, e)
	except EshipzError as e:
		fail(doc, e.message)
	except Exception as e:
		# A bug on our side. The request may or may not have gone out, so do not repeat it.
		frappe.log_error(title=f"Eshipz booking {doc.name}")
		mark_for_review(doc, cstr(e)[:500])
	frappe.db.commit()


def claim(name):
	"""Take the row lock, check the state, mark as Booking and commit before any request goes out."""
	row = frappe.db.get_value(
		"Shipment",
		name,
		["docstatus", "eshipz_booking_status", "awb_number", "eshipz_reference", "eshipz_attempts"],
		as_dict=True,
		for_update=True,
	)
	if (
		not row
		or row.docstatus != 1
		or row.awb_number
		or cstr(row.eshipz_booking_status) not in BOOKABLE_STATES
	):
		frappe.db.commit()
		return None

	frappe.db.set_value(
		"Shipment",
		name,
		{
			"eshipz_booking_status": "Booking",
			"eshipz_reference": row.eshipz_reference or name,
			"eshipz_attempts": cint(row.eshipz_attempts) + 1,
			"eshipz_last_attempt": now_datetime(),
			"eshipz_next_retry": None,
			"eshipz_error": None,
		},
	)
	frappe.db.commit()
	return frappe.get_doc("Shipment", name)


def place_booking(client, doc, settings, service=None):
	"""Returns (response data, chosen service)."""
	if not service and settings.allocation_method == "Eshipz Rules":
		body = payloads.build_booking(doc, settings, doc.eshipz_reference)
		return client.create_shipment(body, doc.name, rule_based=True), None

	if service:
		candidates, log = [service], [_("Courier chosen by hand")]
	else:
		candidates, log = get_candidates(client, doc, settings)
	if not candidates:
		save_allocation_log(doc, log)
		raise EshipzRejected(_("No courier in your priority list serves this route. See Courier Selection Log."))

	last_error = None
	for candidate in candidates[: cint(settings.max_couriers_to_try) or 3]:
		label = f"{candidate['slug']} / {candidate['service_type']}"
		body = payloads.build_booking(doc, settings, doc.eshipz_reference, candidate)
		try:
			response = client.create_shipment(body, doc.name)
			if not parse_booking(response).get("awb"):
				raise EshipzUncertain(_("Eshipz accepted the booking but sent no AWB"))
			log.append(_("{0}: booked").format(label))
			save_allocation_log(doc, log)
			return response, candidate
		except EshipzRejected as e:
			# A clear refusal, so nothing was booked and the next courier can be tried
			log.append(_("{0}: refused, {1}").format(label, e.message))
			last_error = e
		except EshipzError as e:
			log.append(f"{label}: {e.message}")
			save_allocation_log(doc, log)
			raise
	save_allocation_log(doc, log)
	raise last_error


def save_allocation_log(doc, log):
	frappe.db.set_value(
		"Shipment", doc.name, "eshipz_allocation_log", "\n".join(log)[:5000], update_modified=False
	)


def get_candidates(client, doc, settings):
	"""Serviceable courier services, best first, with a readable log of the decision."""
	response = client.get_services(payloads.build_service_request(doc, settings), doc.name)
	services, log = parse_services(response)
	if not services:
		return [], [*log, _("Eshipz offered no service for this route")]

	weight = payloads.get_total_weight(doc)
	mode = "COD" if payloads.is_cod(doc) else "Prepaid"
	ranked, seen = [], set()
	for rule in sorted(settings.courier_priority, key=lambda row: (cint(row.priority), row.idx)):
		name = f"{rule.courier_slug} / {rule.service_type or _('any service')}"
		if rule.disabled:
			continue
		if rule.payment_mode not in (None, "", "Any", mode):
			log.append(_("Priority {0}, {1}: only for {2}").format(rule.priority, name, rule.payment_mode))
			continue
		if weight < flt(rule.min_weight) or (flt(rule.max_weight) and weight > flt(rule.max_weight)):
			log.append(
				_("Priority {0}, {1}: weight {2} kg is outside its range").format(rule.priority, name, weight)
			)
			continue
		matches = [service for service in services if matches_rule(service, rule)]
		if not matches:
			log.append(_("Priority {0}, {1}: not available on this route").format(rule.priority, name))
		for service in sort_by_price(matches):
			key = (service["vendor_id"], service["slug"], service["service_type"])
			if key not in seen:
				seen.add(key)
				ranked.append(service)

	if settings.fallback_to_any_courier or not settings.courier_priority:
		for service in sort_by_price(services):
			key = (service["vendor_id"], service["slug"], service["service_type"])
			if key not in seen:
				seen.add(key)
				ranked.append(service)

	if ranked:
		log.append(
			_("Order to try: {0}").format(", ".join(f"{s['slug']} / {s['service_type']}" for s in ranked[:5]))
		)
	return ranked, log


def matches_rule(service, rule):
	def same(a, b):
		return cstr(a).strip().lower() == cstr(b).strip().lower()

	return (
		same(service["slug"], rule.courier_slug)
		and (not rule.service_type or same(service["service_type"], rule.service_type))
		and (not rule.vendor_id or same(service["vendor_id"], rule.vendor_id))
	)


def sort_by_price(services):
	"""Cheapest first. Services without a price keep Eshipz's order and come last."""
	return sorted(services, key=lambda service: service["amount"] or float("inf"))


def parse_services(response):
	services, log = [], []
	rates = (response.get("data") or {}).get("rates") or [] if isinstance(response, dict) else []
	for rate in rates:
		options = rate.get("technicality") or []
		if cint(rate.get("code")) not in (200, 201):
			reason = next((o.get("error_message") for o in options if o.get("error_message")), None)
			log.append(f"{rate.get('slug')} ({rate.get('description')}): {reason or _('not available')}")
			continue
		for option in options:
			if option.get("error_message") or not option.get("service_type"):
				continue
			charge = option.get("total_charge") or {}
			services.append(
				{
					"vendor_id": rate.get("vendor_id"),
					"slug": rate.get("slug"),
					"description": rate.get("description"),
					"service_type": option["service_type"],
					"amount": flt(charge.get("amount")),
					"transit_time": option.get("transit_time"),
				}
			)
	return services, log


def parse_booking(response):
	data = response.get("data") if isinstance(response, dict) else None
	if not isinstance(data, dict):
		return {}
	label = ((data.get("files") or {}).get("label") or {}).get("label_meta") or {}
	numbers = data.get("tracking_numbers") or []
	charge = ((data.get("rate") or {}).get("total_charge")) or {}
	return {
		"awb": cstr(label.get("awb") or (numbers[0] if numbers else "")),
		"order_id": data.get("order_id"),
		"slug": data.get("slug"),
		"service_type": data.get("service_type"),
		"vendor_id": data.get("vendor_id"),
		"label_url": label.get("url"),
		"amount": flt(charge.get("amount")),
		"tracking_link": data.get("tracking_link"),
	}


def save_booking(doc, response, service=None):
	booking = parse_booking(response)
	if not booking.get("awb"):
		raise EshipzUncertain(_("Eshipz accepted the booking but sent no AWB"))
	service = service or {}
	slug = booking["slug"] or service.get("slug")
	frappe.db.set_value(
		"Shipment",
		doc.name,
		{
			"status": "Booked",
			"service_provider": "Eshipz",
			"shipment_id": booking["order_id"],
			"carrier": slug,
			"carrier_service": booking["service_type"] or service.get("service_type"),
			"awb_number": booking["awb"],
			"shipment_amount": booking["amount"] or flt(service.get("amount")),
			"tracking_url": booking["tracking_link"] or get_tracking_url(booking["awb"], slug),
			"tracking_status": "In Progress",
			"tracking_status_info": _("Booked"),
			"eshipz_booking_status": "Booked",
			"eshipz_vendor_id": booking["vendor_id"] or service.get("vendor_id"),
			"eshipz_label_url": booking["label_url"],
			"eshipz_error": None,
			"eshipz_next_retry": None,
		},
	)
	# The AWB is real from this moment. Save it before doing anything else that could fail.
	frappe.db.commit()
	notify_form(doc.name)
	if booking["label_url"]:
		frappe.enqueue(
			"eshipz_integration.booking.fetch_label",
			queue="short",
			job_id=f"eshipz-label-{doc.name}",
			deduplicate=True,
			shipment=doc.name,
		)
	settings = get_settings()
	if settings.schedule_pickup and doc.pickup_type != "Self delivery":
		try:
			schedule_pickup(doc.name)
		except EshipzError as e:
			send_alert(doc.name, _("Pickup was not scheduled"), e.message)


def get_tracking_url(awb, slug):
	return f"https://track.eshipz.com/track?awb={quote(cstr(awb))}&slug={quote(cstr(slug))}"


def schedule_pickup(name):
	doc = frappe.get_doc("Shipment", name)
	EshipzClient().schedule_pickup(
		{
			"vendor_id": doc.eshipz_vendor_id,
			"slug": doc.carrier,
			"order_id": [doc.shipment_id],
			"pick_datetime": get_datetime(f"{doc.pickup_date} {doc.pickup_from}").strftime(
				"%Y-%m-%dT%H:%M:%S"
			),
		},
		doc.name,
	)


# Outcomes


def set_state(name, booking_status, error=None, **values):
	values.update({"eshipz_booking_status": booking_status, "eshipz_error": cstr(error)[:1000] or None})
	frappe.db.set_value("Shipment", name, values)
	frappe.db.commit()
	notify_form(name)


def fail(doc, message):
	set_state(doc.name, "Failed", message)
	send_alert(doc.name, _("Courier booking failed"), message)


def mark_for_review(doc, message):
	set_state(doc.name, "Needs Review", message)


def schedule_retry(doc, settings, error):
	attempts = cint(doc.eshipz_attempts)
	if attempts >= (cint(settings.max_attempts) or 5):
		return fail(doc, _("{0}. Stopped after {1} attempts.").format(error.message, attempts))
	wait = max(cint(error.retry_after), 60 * 5 * 2 ** (attempts - 1))
	next_retry = add_to_date(now_datetime(), seconds=min(wait, 6 * 3600))
	set_state(doc.name, "Retry Scheduled", error.message, eshipz_next_retry=next_retry)


def check_uncertain_booking(name, alert=True):
	"""Ask Eshipz whether our reference exists. If it does, adopt that booking. Never books again."""
	doc = frappe.get_doc("Shipment", name)
	if doc.eshipz_booking_status != "Needs Review":
		return False
	found = None
	try:
		rows = EshipzClient().track([doc.eshipz_reference], name)
		found = next(
			(r for r in rows if r.get("tracking_number") and cstr(r.get("order_id")) == doc.eshipz_reference),
			None,
		)
	except EshipzError:
		pass

	if not found:
		if alert:
			send_alert(
				name,
				_("Check a courier booking"),
				_(
					"Eshipz gave no clear answer: {0}. Look for reference {1} in the Eshipz portal, then use the Eshipz buttons on the Shipment."
				).format(doc.eshipz_error, doc.eshipz_reference),
			)
		frappe.db.commit()
		return False

	slug = found.get("slug")
	set_state(
		name,
		"Booked",
		None,
		status="Booked",
		service_provider="Eshipz",
		carrier=slug,
		awb_number=found["tracking_number"],
		tracking_url=get_tracking_url(found["tracking_number"], slug),
		tracking_status="In Progress",
		tracking_status_info=_("Booking found in Eshipz after a timeout"),
	)
	return True


# Scheduler


def process_pending():
	settings = get_settings()
	if not settings.enabled:
		return
	now = now_datetime()
	stuck_before = add_to_date(now, minutes=-STUCK_AFTER_MINUTES)

	# A worker stopped in the middle of a booking: find out what happened before anything else
	for name in frappe.get_all(
		"Shipment",
		filters={
			"docstatus": 1,
			"eshipz_booking_status": "Booking",
			"eshipz_last_attempt": ["<", stuck_before],
		},
		pluck="name",
	):
		set_state(name, "Needs Review", _("Booking was interrupted"))
		check_uncertain_booking(name)

	for name in frappe.get_all(
		"Shipment",
		filters={
			"docstatus": 1,
			"eshipz_booking_status": "Needs Review",
			"eshipz_last_attempt": ["between", [add_to_date(now, hours=-24), stuck_before]],
		},
		pluck="name",
		limit=50,
	):
		check_uncertain_booking(name, alert=False)

	due = frappe.get_all(
		"Shipment",
		filters={
			"docstatus": 1,
			"eshipz_booking_status": "Retry Scheduled",
			"eshipz_next_retry": ["<=", now],
		},
		pluck="name",
		limit=100,
	)
	lost = frappe.get_all(
		"Shipment",
		filters={"docstatus": 1, "eshipz_booking_status": "Queued", "modified": ["<", stuck_before]},
		pluck="name",
		limit=100,
	)
	for name in due + lost:
		enqueue_booking(name)
	frappe.db.commit()


# Labels


def fetch_missing_labels():
	if not get_settings().enabled:
		return
	for name in frappe.get_all(
		"Shipment",
		filters={
			"docstatus": 1,
			"eshipz_booking_status": "Booked",
			"eshipz_label_url": ["is", "set"],
			"eshipz_label": ["is", "not set"],
			"eshipz_last_attempt": [">", add_to_date(now_datetime(), days=-3)],
		},
		pluck="name",
		limit=50,
	):
		fetch_label(name)


def fetch_label(shipment):
	"""Keep a private copy of the label PDF, because Eshipz's link may expire."""
	doc = frappe.get_doc("Shipment", shipment)
	if doc.eshipz_label or not doc.eshipz_label_url:
		return doc.eshipz_label
	if urlparse(doc.eshipz_label_url).scheme != "https":
		return None
	try:
		with requests.get(doc.eshipz_label_url, timeout=(10, 60), stream=True) as response:
			response.raise_for_status()
			content = response.raw.read(MAX_LABEL_SIZE + 1, decode_content=True)
	except requests.exceptions.RequestException:
		frappe.log_error(title=f"Eshipz label {shipment}")
		return None
	if len(content) > MAX_LABEL_SIZE or not content.startswith(b"%PDF"):
		frappe.log_error(title=f"Eshipz label {shipment}", message="The label is not a PDF or is too large")
		return None

	try:
		file = frappe.get_doc(
			{
				"doctype": "File",
				"file_name": f"label-{shipment}-{doc.awb_number}.pdf".replace("/", "-"),
				"attached_to_doctype": "Shipment",
				"attached_to_name": shipment,
				"attached_to_field": "eshipz_label",
				"is_private": 1,
				"content": content,
			}
		).insert(ignore_permissions=True)
	except Exception:
		# Frappe reads every PDF it stores. A damaged one must not break the button, the link still works.
		frappe.log_error(title=f"Eshipz label {shipment}")
		return None
	frappe.db.set_value("Shipment", shipment, "eshipz_label", file.file_url)
	frappe.db.commit()
	notify_form(shipment)
	return file.file_url


# Cancellation


def cancel_with_courier(name):
	"""Cancel with the courier. The Shipment itself stays submitted, so it can be booked again."""
	doc = frappe.get_doc("Shipment", name)
	if doc.eshipz_booking_status != "Booked":
		frappe.throw(_("There is no Eshipz booking to cancel"))
	if not doc.shipment_id:
		frappe.throw(
			_(
				"The Eshipz order number is not known. Cancel AWB {0} in the Eshipz portal, then use {1}."
			).format(doc.awb_number, frappe.bold(_("Cancelled in Portal")))
		)
	try:
		EshipzClient().cancel(doc.shipment_id, name)
	except EshipzError as e:
		# Keep the API log even though the document action stops here
		frappe.db.commit()
		frappe.throw(_("Eshipz did not cancel the booking: {0}").format(e.message), title=_("Eshipz"))
	clear_booking(doc)


def clear_booking(doc):
	"""Record a cancelled booking and prepare a new reference, so the old one is never matched again."""
	old = _("Cancelled AWB {0} ({1})").format(doc.awb_number, doc.carrier)
	frappe.db.set_value(
		"Shipment",
		doc.name,
		{
			"status": "Submitted",
			"awb_number": None,
			"shipment_id": None,
			"service_provider": None,
			"carrier": None,
			"carrier_service": None,
			"shipment_amount": 0,
			"tracking_url": None,
			"tracking_status": "",
			"tracking_status_info": old,
			"eshipz_booking_status": "Cancelled",
			"eshipz_reference": next_reference(doc),
			"eshipz_attempts": 0,
			"eshipz_vendor_id": None,
			"eshipz_label": None,
			"eshipz_label_url": None,
			"eshipz_ndr_status": "",
			"eshipz_tracking_tag": None,
			"eshipz_tracking_subtag": None,
			"eshipz_last_event_time": None,
		},
	)
	doc.add_comment("Info", old)
	# The courier has cancelled. That stays true even if a later step of this request fails.
	frappe.db.commit()
	notify_form(doc.name)


def next_reference(doc):
	base, _sep, number = cstr(doc.eshipz_reference or doc.name).rpartition("-R")
	if base == doc.name and number.isdigit():
		return f"{doc.name}-R{int(number) + 1}"
	return f"{doc.name}-R2"


def notify_form(name):
	frappe.publish_realtime(
		"eshipz_update", {"name": name}, doctype="Shipment", docname=name, after_commit=False
	)
