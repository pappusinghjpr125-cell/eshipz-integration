"""Builds Eshipz request bodies from an ERPNext Shipment."""

import re

import frappe
from frappe import _
from frappe.utils import cint, cstr, flt, getdate, validate_email_address

from eshipz_integration.exceptions import EshipzConfigError


def build_shipment(doc, settings):
	"""The `shipment` block shared by the service check and the booking call."""
	problems = []
	ship_from = get_pickup_party(doc, settings, problems)
	ship_to = get_delivery_party(doc, problems)
	for row in doc.shipment_parcel:
		if not (flt(row.length) > 0 and flt(row.width) > 0 and flt(row.height) > 0):
			problems.append(_("Parcel row {0}: enter length, width and height in cm").format(row.idx))
	if not doc.shipment_parcel:
		problems.append(_("Add at least one parcel"))
	if is_cod(doc) and flt(doc.eshipz_cod_amount) <= 0:
		problems.append(_("Enter the COD Amount"))
	if problems:
		raise EshipzConfigError(_("Correct this before booking:") + "\n- " + "\n- ".join(problems))

	return {
		"is_reverse": False,
		"is_to_pay": False,
		"ship_from": ship_from,
		"ship_to": ship_to,
		"return_to": dict(ship_from),
		"parcels": get_parcels(doc, ship_from["country"]),
	}


def build_service_request(doc, settings):
	shipment = build_shipment(doc, settings)
	shipment.update(
		{
			"purpose": settings.purpose or "commercial",
			"is_cod": is_cod(doc),
			"collect_on_delivery": get_cod(doc),
		}
	)
	return {"is_document": doc.shipment_type == "Documents", "shipment": shipment}


def build_booking(doc, settings, reference, service=None):
	invoices = get_invoices(doc)
	service = service or {}
	return {
		"billing": {"paid_by": "shipper"},
		"vendor_id": service.get("vendor_id"),
		"description": service.get("description"),
		"slug": service.get("slug"),
		"service_type": service.get("service_type"),
		"purpose": settings.purpose or "commercial",
		"order_source": "erpnext",
		"parcel_contents": cstr(doc.description_of_content)[:200],
		"is_document": doc.shipment_type == "Documents",
		"charged_weight": {"unit": "KG", "value": get_total_weight(doc)},
		"customer_reference": reference,
		"invoice_number": ", ".join(row["invoice_number"] for row in invoices),
		"invoice_date": invoices[0]["invoice_date"] if invoices else "",
		"is_cod": is_cod(doc),
		"collect_on_delivery": get_cod(doc),
		"shipment": build_shipment(doc, settings),
		"gst_invoices": invoices,
	}


def is_cod(doc):
	return doc.get("eshipz_payment_mode") == "COD"


def get_cod(doc):
	return {"amount": flt(doc.eshipz_cod_amount, 2) if is_cod(doc) else 0, "currency": get_currency(doc)}


def get_currency(doc):
	company = doc.pickup_company or frappe.defaults.get_global_default("company")
	return (company and frappe.get_cached_value("Company", company, "default_currency")) or "INR"


def get_total_weight(doc):
	return flt(sum(flt(row.weight) * max(cint(row.count), 1) for row in doc.shipment_parcel), 3)


def get_pickup_party(doc, settings, problems):
	address = frappe.get_doc("Address", doc.pickup_address_name)
	user = {}
	if doc.pickup_contact_person:
		user = (
			frappe.db.get_value(
				"User", doc.pickup_contact_person, ["full_name", "email", "mobile_no", "phone"], as_dict=True
			)
			or {}
		)
	contact = get_contact(doc.pickup_contact_name)
	party = make_party(
		address,
		company_name=doc.pickup,
		# The fixed pickup contact in Eshipz Settings wins over the user who created the Shipment
		contact_name=first(
			settings.pickup_contact_name, contact.get("name"), user.get("full_name"), doc.pickup
		),
		phones=(
			settings.pickup_phone,
			address.phone,
			contact.get("phone"),
			user.get("mobile_no"),
			user.get("phone"),
		),
		emails=(settings.pickup_email, address.email_id, contact.get("email"), user.get("email")),
		address_type="business",
	)
	check_party(party, _("Pickup"), problems)
	return party


def get_delivery_party(doc, problems):
	address = frappe.get_doc("Address", doc.delivery_address_name)
	contact = get_contact(doc.delivery_contact_name)
	company_name = doc.delivery_to
	if doc.delivery_to_type == "Customer":
		company_name = frappe.db.get_value("Customer", doc.delivery_customer, "customer_name")
	elif doc.delivery_to_type == "Supplier":
		company_name = frappe.db.get_value("Supplier", doc.delivery_supplier, "supplier_name")
	party = make_party(
		address,
		company_name=company_name or doc.delivery_to,
		contact_name=first(contact.get("name"), company_name, address.address_title),
		phones=(contact.get("phone"), address.phone),
		emails=(contact.get("email"), address.email_id, doc.delivery_contact_email),
		address_type="residential" if doc.get("eshipz_delivery_type") == "Residential" else "business",
	)
	check_party(party, _("Delivery"), problems)
	return party


def get_contact(name):
	if not name:
		return {}
	row = frappe.db.get_value(
		"Contact", name, ["first_name", "last_name", "mobile_no", "phone", "email_id"], as_dict=True
	)
	if not row:
		return {}
	return {
		"name": " ".join(filter(None, (row.first_name, row.last_name))),
		"phone": first(row.mobile_no, row.phone),
		"email": row.email_id,
	}


def make_party(address, company_name, contact_name, phones, emails, address_type):
	country = cstr(frappe.get_cached_value("Country", address.country, "code") or "IN").upper()
	return {
		"contact_name": cstr(contact_name),
		"company_name": cstr(company_name),
		"street1": cstr(address.address_line1).strip(),
		"street2": cstr(address.address_line2).strip(),
		"city": cstr(address.city).strip(),
		"state": cstr(address.state).strip(),
		"postal_code": re.sub(r"\s", "", cstr(address.pincode)),
		"country": country,
		"phone": first(*(clean_phone(phone, country) for phone in phones)) or "",
		"email": first(*(clean_email(email) for email in emails)) or "",
		"tax_id": cstr(address.get("gstin")),
		"type": address_type,
	}


def check_party(party, label, problems):
	for key, title in (
		("street1", _("address line 1")),
		("city", _("city")),
		("state", _("state")),
		("postal_code", _("PIN code")),
		("phone", _("a valid phone number")),
	):
		if not party[key]:
			problems.append(_("{0}: {1} is missing").format(label, title))
	if (
		party["country"] == "IN"
		and party["postal_code"]
		and not re.fullmatch(r"[1-9]\d{5}", party["postal_code"])
	):
		problems.append(_("{0}: PIN code {1} is not valid").format(label, party["postal_code"]))


def clean_phone(phone, country="IN"):
	digits = re.sub(r"\D", "", cstr(phone))
	if country == "IN":
		digits = digits.lstrip("0")
		if len(digits) == 12 and digits.startswith("91"):
			digits = digits[2:]
		return digits if len(digits) == 10 else None
	return digits if len(digits) >= 6 else None


def clean_email(email):
	email = cstr(email).strip()
	if not email or email.endswith("@example.com"):
		return None
	return validate_email_address(email) or None


def get_parcels(doc, country):
	currency = get_currency(doc)
	total_weight = get_total_weight(doc)
	rows = []
	for parcel in doc.shipment_parcel:
		count = max(cint(parcel.count), 1)
		share = (flt(parcel.weight) * count / total_weight) if total_weight else 0
		if len(doc.shipment_parcel) == 1 and count == 1:
			items = get_items(doc, country, currency, flt(parcel.weight))
		else:
			items = []
		if not items:
			# ERPNext does not record which item is in which box, so declare each box's share of the value
			items = [
				{
					"description": cstr(doc.description_of_content)[:100],
					"origin_country": country,
					"sku": "",
					"hs_code": "",
					"variant": "",
					"quantity": 1,
					"price": {
						"amount": flt(flt(doc.value_of_goods) * share / count, 2),
						"currency": currency,
					},
					"weight": {"value": flt(parcel.weight, 3), "unit": "kg"},
				}
			]
		rows.append(
			{
				"description": cstr(doc.description_of_content)[:100],
				"box_type": "custom",
				"quantity": count,
				"weight": {"value": flt(parcel.weight, 3), "unit": "kg"},
				"dimension": {
					"length": flt(parcel.length),
					"width": flt(parcel.width),
					"height": flt(parcel.height),
					"unit": "cm",
				},
				"items": items,
			}
		)
	return rows


def get_delivery_note_items(doc):
	names = [row.delivery_note for row in doc.shipment_delivery_note]
	if not names:
		return []
	fields = [
		"parent",
		"item_code",
		"item_name",
		"qty",
		"base_amount",
		"against_sales_invoice",
		"weight_per_unit",
	]
	if frappe.get_meta("Delivery Note Item").has_field("gst_hsn_code"):
		fields.append("gst_hsn_code")
	return frappe.get_all(
		"Delivery Note Item", filters={"parent": ["in", names]}, fields=fields, order_by="parent, idx"
	)


def get_items(doc, country, currency, parcel_weight):
	rows = get_delivery_note_items(doc)
	total_qty = sum(flt(row.qty) for row in rows)
	return [
		{
			"description": cstr(row.item_name)[:100],
			"origin_country": country,
			"sku": row.item_code,
			"hs_code": cstr(row.get("gst_hsn_code")),
			"variant": "",
			"quantity": flt(row.qty),
			# Line total, the same as Eshipz's own ERPNext app sends
			"price": {"amount": flt(row.base_amount, 2), "currency": currency},
			"weight": {
				"value": flt(parcel_weight * flt(row.qty) / total_qty, 3) if total_qty else parcel_weight,
				"unit": "kg",
			},
		}
		for row in rows
	]


def get_invoices(doc):
	"""Sales Invoices behind the Delivery Notes, or the Delivery Notes themselves when not yet invoiced."""
	delivery_notes = [row.delivery_note for row in doc.shipment_delivery_note]
	if not delivery_notes:
		return []

	invoices = {
		row.against_sales_invoice for row in get_delivery_note_items(doc) if row.against_sales_invoice
	}
	invoices.update(
		frappe.get_all(
			"Sales Invoice Item",
			filters={"delivery_note": ["in", delivery_notes], "docstatus": 1},
			pluck="parent",
			distinct=True,
		)
	)
	doctype, names = ("Sales Invoice", invoices) if invoices else ("Delivery Note", set(delivery_notes))
	fields = ["name", "posting_date", "base_grand_total"]
	has_ewaybill = frappe.get_meta(doctype).has_field("ewaybill")
	if has_ewaybill:
		fields.append("ewaybill")

	rows = []
	for row in frappe.get_all(
		doctype, filters={"name": ["in", list(names)], "docstatus": 1}, fields=fields, order_by="name"
	):
		ewaybill = cstr(row.get("ewaybill"))
		rows.append(
			{
				"invoice_number": row.name,
				"invoice_date": cstr(row.posting_date),
				"invoice_value": flt(row.base_grand_total, 2),
				"ewaybill_number": ewaybill,
				"ewaybill_date": get_ewaybill_date(ewaybill),
			}
		)
	return rows


def get_ewaybill_date(number):
	if not number or not frappe.db.exists("DocType", "e-Waybill Log"):
		return ""
	created = frappe.db.get_value("e-Waybill Log", number, "created_on")
	return cstr(getdate(created)) if created else ""


def first(*values):
	return next((value for value in values if value), None)
