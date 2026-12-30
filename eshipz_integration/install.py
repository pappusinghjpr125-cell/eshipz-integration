import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

STATES = "\nQueued\nBooking\nBooked\nRetry Scheduled\nFailed\nNeeds Review\nSkipped\nCancelled"
NDR_STATES = "\nOpen\nAction Sent\nReattempting\nResolved\nRTO\nReturned"


def field(fieldname, fieldtype, label=None, after=None, **extra):
	values = {"fieldname": fieldname, "fieldtype": fieldtype, "label": label, "insert_after": after}
	if fieldtype not in ("Section Break", "Column Break") and "read_only" not in extra:
		values["read_only"] = 1
	if values.get("read_only"):
		values["no_copy"] = 1
	return {**values, **extra}


def get_custom_fields():
	rows = [
		field("eshipz_section", "Section Break", "Eshipz Booking"),
		field("eshipz_do_not_book", "Check", "Do Not Book with Eshipz", read_only=0),
		field(
			"eshipz_payment_mode",
			"Select",
			"Payment Mode",
			options="Prepaid\nCOD",
			default="Prepaid",
			read_only=0,
		),
		field(
			"eshipz_cod_amount",
			"Currency",
			"COD Amount",
			read_only=0,
			no_copy=1,
			non_negative=1,
			depends_on="eval:doc.eshipz_payment_mode=='COD'",
			mandatory_depends_on="eval:doc.eshipz_payment_mode=='COD'",
		),
		field(
			"eshipz_delivery_type",
			"Select",
			"Delivery Address Type",
			options="Business\nResidential",
			default="Business",
			read_only=0,
		),
		field("eshipz_col_1", "Column Break"),
		field(
			"eshipz_booking_status",
			"Select",
			"Booking Status",
			options=STATES,
			in_standard_filter=1,
			search_index=1,
		),
		field("eshipz_error", "Small Text", "Booking Message", depends_on="eshipz_error"),
		field("eshipz_next_retry", "Datetime", "Next Retry", depends_on="eshipz_next_retry"),
		field("eshipz_label", "Attach", "Shipping Label"),
		field("eshipz_reference", "Data", "Eshipz Reference"),
		field("eshipz_tracking_section", "Section Break", "Eshipz Tracking", depends_on="awb_number"),
		field("eshipz_tracking_tag", "Data", "Courier Status"),
		field("eshipz_tracking_subtag", "Data", "Courier Sub Status"),
		field("eshipz_last_location", "Data", "Last Location"),
		field("eshipz_last_event_time", "Datetime", "Last Event"),
		field("eshipz_col_2", "Column Break"),
		field("eshipz_expected_delivery", "Date", "Expected Delivery"),
		field("eshipz_delivered_on", "Datetime", "Delivered On"),
		field(
			"eshipz_ndr_status", "Select", "Failed Delivery Status", options=NDR_STATES, in_standard_filter=1
		),
		field("eshipz_ndr_reason", "Small Text", "Failed Delivery Reason"),
		field("eshipz_last_synced", "Datetime", "Last Synced"),
		field("eshipz_details_section", "Section Break", "Eshipz Details", collapsible=1),
		field("eshipz_allocation_log", "Small Text", "Courier Selection Log"),
		field("eshipz_col_3", "Column Break"),
		field("eshipz_vendor_id", "Data", "Eshipz Vendor ID"),
		field("eshipz_attempts", "Int", "Booking Attempts"),
		field("eshipz_last_attempt", "Datetime", "Last Attempt"),
		field("eshipz_label_url", "Small Text", "Label Link"),
	]
	after = "tracking_status_info"
	for row in rows:
		row["insert_after"] = after
		row["module"] = "Eshipz Integration"
		after = row["fieldname"]
	return {"Shipment": rows}


def has_app_permission():
	return bool(frappe.has_permission("Shipment", "read"))


def after_install():
	make_fields()
	set_rapidshyp_hidden(1)


def after_migrate():
	make_fields()


def before_uninstall():
	"""AWB numbers live in ERPNext's own fields and stay. Only this app's fields are removed."""
	set_rapidshyp_hidden(0)
	names = [row["fieldname"] for row in get_custom_fields()["Shipment"]]
	frappe.db.delete("Custom Field", {"dt": "Shipment", "fieldname": ["in", names]})
	frappe.clear_cache(doctype="Shipment")


def make_fields():
	create_custom_fields(get_custom_fields(), ignore_validate=True)


def set_rapidshyp_hidden(hidden):
	"""Eshipz replaces RapidShyp. Its old fields are hidden, not deleted, so past data stays."""
	names = frappe.get_all(
		"Custom Field",
		filters={"dt": "Shipment", "fieldname": ["like", "%rapidshyp%"], "hidden": 0 if hidden else 1},
		pluck="name",
	)
	for name in names:
		frappe.db.set_value("Custom Field", name, "hidden", hidden)
	if names:
		frappe.clear_cache(doctype="Shipment")
