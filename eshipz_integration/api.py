"""Methods behind the Eshipz buttons on the Shipment form."""

import frappe
from frappe import _
from frappe.utils import cint, cstr, get_datetime, get_system_timezone, getdate

from eshipz_integration import booking, payload, tracking
from eshipz_integration.client import EshipzClient
from eshipz_integration.exceptions import EshipzError


def get_shipment(name):
	doc = frappe.get_doc("Shipment", name)
	doc.check_permission("write")
	if doc.docstatus != 1:
		frappe.throw(_("Submit the Shipment first"))
	if not booking.get_settings().enabled:
		frappe.throw(_("Turn on Eshipz in Eshipz Settings first"))
	return doc


def stop(error):
	# Keep the API log of the failed call, then show the message
	frappe.db.commit()
	frappe.throw(error.message.replace("\n", "<br>"), title=_("Eshipz"))


@frappe.whitelist(methods=["POST"])
def get_couriers(shipment):
	"""Couriers for this route in the order they would be tried. Books nothing."""
	doc = get_shipment(shipment)
	try:
		services, log = booking.get_candidates(EshipzClient(), doc, booking.get_settings())
	except EshipzError as e:
		stop(e)
	return {"services": services, "log": log}


@frappe.whitelist(methods=["POST"])
def book_now(shipment, service=None):
	doc = get_shipment(shipment)
	if doc.awb_number:
		frappe.throw(_("This Shipment already has AWB {0}").format(doc.awb_number))
	if cstr(doc.eshipz_booking_status) not in booking.BOOKABLE_STATES:
		frappe.throw(_("Booking status is {0}").format(_(doc.eshipz_booking_status)))
	try:
		payload.build_shipment(doc, booking.get_settings())
	except EshipzError as e:
		stop(e)
	service = frappe.parse_json(service) if service else None
	if service:
		service = {
			key: service.get(key) for key in ("vendor_id", "slug", "description", "service_type", "amount")
		}
		if not (service["slug"] and service["service_type"]):
			frappe.throw(_("Choose a courier"))
	booking.book(doc.name, service)
	return frappe.db.get_value(
		"Shipment", doc.name, ["eshipz_booking_status", "awb_number", "carrier", "eshipz_error"], as_dict=True
	)


@frappe.whitelist(methods=["POST"])
def check_booking(shipment):
	"""Needs Review: look for our reference in Eshipz again."""
	doc = get_shipment(shipment)
	return booking.check_uncertain_booking(doc.name, alert=False)


@frappe.whitelist(methods=["POST"])
def confirm_not_booked(shipment):
	"""The user has checked the Eshipz portal and found no booking, so it may be booked again."""
	doc = get_shipment(shipment)
	if doc.eshipz_booking_status != "Needs Review":
		frappe.throw(_("Booking status is {0}").format(_(doc.eshipz_booking_status)))
	booking.set_state(doc.name, "Failed", _("Confirmed as not booked by {0}").format(frappe.session.user))
	doc.add_comment("Info", _("Confirmed that Eshipz has no booking for {0}").format(doc.eshipz_reference))


@frappe.whitelist(methods=["POST"])
def cancel_booking(shipment):
	doc = get_shipment(shipment)
	if doc.tracking_status == "Delivered":
		frappe.throw(_("This Shipment is already delivered"))
	booking.cancel_with_courier(doc.name)


@frappe.whitelist(methods=["POST"])
def cancelled_in_portal(shipment):
	"""For a booking whose Eshipz order number is unknown and that the user cancelled in the portal."""
	doc = get_shipment(shipment)
	if doc.eshipz_booking_status != "Booked" or doc.shipment_id:
		frappe.throw(_("Use Cancel Booking instead"))
	booking.clear_booking(doc)


@frappe.whitelist(methods=["POST"])
def get_label(shipment):
	doc = get_shipment(shipment)
	url = booking.fetch_label(doc.name) or doc.eshipz_label_url
	if not url:
		frappe.throw(_("Eshipz sent no label for this booking. Print it from the Eshipz portal."))
	return url


@frappe.whitelist(methods=["POST"])
def sync_tracking(shipment):
	doc = get_shipment(shipment)
	if not doc.awb_number or doc.eshipz_booking_status != "Booked":
		frappe.throw(_("This Shipment has no Eshipz booking"))
	try:
		return tracking.sync_batch(EshipzClient(), [doc], doc.name)
	except EshipzError as e:
		stop(e)


@frappe.whitelist(methods=["POST"])
def ndr_action(shipment, action, comments=None, date=None, name=None, phone=None, address=None, pincode=None):
	"""action: RE-ATTEMPT, EDIT_DETAILS or RETURN."""
	doc = get_shipment(shipment)
	if action not in ("RE-ATTEMPT", "EDIT_DETAILS", "RETURN"):
		frappe.throw(_("Unknown action"))
	if not doc.awb_number or doc.eshipz_booking_status != "Booked":
		frappe.throw(_("This Shipment has no Eshipz booking"))
	if doc.tracking_status in tracking.CLOSED:
		frappe.throw(_("Tracking is already closed: {0}").format(_(doc.tracking_status)))

	data = {}
	if date:
		if getdate(date) < getdate():
			frappe.throw(_("Choose today or a later date"))
		data["deferred_date"] = to_epoch_ms(date)
	if action == "RE-ATTEMPT" and not date:
		frappe.throw(_("Choose the new delivery date"))
	if action == "EDIT_DETAILS":
		if phone:
			phone = payload.clean_phone(phone) or frappe.throw(_("Enter a valid 10-digit phone number"))
		for key, value in (("name", name), ("phone", phone), ("address", address), ("pincode", pincode)):
			if value:
				data[key] = cstr(value).strip()
		if not set(data) - {"deferred_date"}:
			frappe.throw(_("Enter at least one corrected detail"))

	instruction = {
		"waybill": doc.awb_number,
		"slug": doc.carrier,
		"action": action,
		"comments": cstr(comments)[:500],
	}
	if data:
		instruction["action_data"] = data
	try:
		EshipzClient().ndr_request(instruction, doc.name)
	except EshipzError as e:
		stop(e)
	frappe.db.set_value("Shipment", doc.name, "eshipz_ndr_status", "Action Sent")
	doc.add_comment(
		"Info",
		_("Eshipz instruction sent: {0}. {1}").format(action, frappe.utils.escape_html(cstr(comments))),
	)


def to_epoch_ms(date):
	"""10:00 on that day in the site's time zone."""
	from zoneinfo import ZoneInfo

	moment = get_datetime(f"{getdate(date)} 10:00:00").replace(tzinfo=ZoneInfo(get_system_timezone()))
	return cint(moment.timestamp()) * 1000


@frappe.whitelist(methods=["POST"])
def test_connection(origin, destination):
	"""Settings page: a read-only call that proves the API Token works."""
	frappe.only_for("System Manager")
	try:
		return EshipzClient().pincode_serviceability(cstr(origin).strip(), cstr(destination).strip())
	except EshipzError as e:
		stop(e)
