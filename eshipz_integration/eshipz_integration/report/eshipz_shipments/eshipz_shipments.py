from collections import Counter

import frappe
from frappe import _

CHART_STATES = ("In Transit", "Delivered", "Delivery Failed", "Returning", "Returned", "Lost")


def execute(filters=None):
	data = get_data(frappe._dict(filters or {}))
	return get_columns(), data, None, get_chart(data), get_summary(data)


def get_columns():
	def column(fieldname, label, fieldtype="Data", width=120, options=None):
		return {
			"fieldname": fieldname,
			"label": label,
			"fieldtype": fieldtype,
			"width": width,
			"options": options,
		}

	return [
		column("name", _("Shipment"), "Link", 150, "Shipment"),
		column("pickup_date", _("Pickup Date"), "Date", 100),
		column("delivery_to", _("Deliver To"), width=180),
		column("eshipz_booking_status", _("Booking")),
		column("carrier", _("Courier"), width=110),
		column("carrier_service", _("Service"), width=110),
		column("awb_number", _("AWB Number"), width=130),
		column("tracking_status", _("Delivery"), width=100),
		column("eshipz_ndr_status", _("Failed Delivery")),
		column("tracking_status_info", _("Latest Update"), width=220),
		column("eshipz_last_location", _("Location"), width=140),
		column("eshipz_expected_delivery", _("Expected"), "Date", 100),
		column("eshipz_delivered_on", _("Delivered On"), "Datetime", 150),
		column("shipment_amount", _("Courier Charge"), "Currency"),
		column("eshipz_error", _("Booking Message"), width=260),
	]


def get_data(filters):
	conditions = {"docstatus": 1, "eshipz_booking_status": ["is", "set"]}
	if filters.from_date and filters.to_date:
		conditions["pickup_date"] = ["between", [filters.from_date, filters.to_date]]
	for key in ("eshipz_booking_status", "tracking_status", "eshipz_ndr_status", "carrier"):
		if filters.get(key):
			conditions[key] = filters[key]
	# get_list applies the user's own permissions
	return frappe.get_list(
		"Shipment",
		filters=conditions,
		fields=[column["fieldname"] for column in get_columns()],
		order_by="pickup_date desc, creation desc",
		limit=0,
	)


def get_state(row):
	if row.eshipz_booking_status != "Booked":
		return row.eshipz_booking_status
	if row.tracking_status in ("Delivered", "Returned", "Lost"):
		return row.tracking_status
	if row.eshipz_ndr_status in ("Open", "Action Sent"):
		return "Delivery Failed"
	return "Returning" if row.eshipz_ndr_status == "RTO" else "In Transit"


def get_chart(data):
	counts = Counter((row.carrier, get_state(row)) for row in data if row.carrier)
	couriers = sorted({courier for courier, _state in counts})
	if not couriers:
		return None
	datasets = [
		{"name": _(state), "values": [counts[(courier, state)] for courier in couriers]}
		for state in CHART_STATES
		if any(counts[(courier, state)] for courier in couriers)
	]
	return {
		"data": {"labels": couriers, "datasets": datasets},
		"type": "bar",
		"barOptions": {"stacked": 1},
	}


def get_summary(data):
	states = Counter(get_state(row) for row in data)
	closed = states["Delivered"] + states["Returned"] + states["Lost"]
	problems = states["Failed"] + states["Needs Review"] + states["Delivery Failed"]
	return [
		{"label": _("Shipments"), "value": len(data), "datatype": "Int"},
		{"label": _("In Transit"), "value": states["In Transit"], "datatype": "Int", "indicator": "Blue"},
		{"label": _("Delivered"), "value": states["Delivered"], "datatype": "Int", "indicator": "Green"},
		{
			"label": _("Need Action"),
			"value": problems,
			"datatype": "Int",
			"indicator": "Red" if problems else "Green",
		},
		{
			"label": _("Return Rate"),
			"value": states["Returned"] * 100 / closed if closed else 0,
			"datatype": "Percent",
			"indicator": "Orange",
		},
	]
