"""All Eshipz answers here are mocked, in the format of https://apidocs.eshipz.com. No real call is made."""

import json
from contextlib import nullcontext
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import patch

import frappe
import requests
from erpnext.stock.doctype.shipment.test_shipment import create_test_delivery_note, create_test_shipment
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, add_to_date, now_datetime, today
from pypdf import PdfWriter
from urllib3.exceptions import NewConnectionError

from eshipz_integration import api, booking, payload, tracking

fetch_label = booking.fetch_label
SECRET = "test-webhook-key"


class Answer:
	def __init__(self, body=None, status=200, headers=None):
		self.status_code = status
		self.headers = headers or {}
		self.body = body
		self.text = json.dumps(body)

	def json(self):
		if self.body is None:
			raise ValueError
		return self.body


def service(slug, vendor, *types, code=200, amount=None):
	return {
		"code": code,
		"slug": slug,
		"vendor_id": vendor,
		"description": f"{slug} account",
		"technicality": [
			{
				"service_type": None if code >= 400 else name,
				"error_message": "Service is not available" if code >= 400 else None,
				"total_charge": {"amount": amount, "currency": "INR"},
			}
			for name in types
		],
	}


def services(*rates):
	return Answer({"data": {"rates": list(rates)}, "meta": {"code": 200, "message": "OK"}})


def booked(awb="81202144973", slug="bluedart", order_id="EZ430569199"):
	return Answer(
		{
			"data": {
				"files": {"label": {"label_meta": {"awb": awb, "url": f"https://files.example/{awb}.pdf"}}},
				"order_id": order_id,
				"service_type": "Ground",
				"slug": slug,
				"status": "created",
				"tracking_link": "",
				"tracking_numbers": [awb],
				"rate": {"total_charge": {"amount": "", "currency": "INR"}},
			},
			"meta": {"code": 200, "message": "OK"},
		}
	)


class FakeEshipz:
	"""Answers by endpoint. A list gives one answer per call, and an exception is raised."""

	def __init__(self, **answers):
		self.answers = answers
		self.calls = []

	def __call__(self, method, url, json=None, headers=None, **kwargs):
		path = url.split("eshipz.com")[1]
		self.calls.append((path, json, headers))
		key = {
			"/api/v2/services": "services",
			"/api/v1/create-shipments": "create",
			"/api/v1/create-shipments/rule-based": "rules",
			"/api/v1/cancel": "cancel",
			"/api/v2/trackings": "track",
			"/api/v1/pickup": "pickup",
			"/alt-instruction/api/v1/ndr-request": "ndr",
		}[path]
		answer = self.answers[key]
		if isinstance(answer, list):
			answer = answer.pop(0)
		if isinstance(answer, Exception):
			raise answer
		return answer

	def count(self, path):
		return sum(1 for call in self.calls if call[0] == path)

	def bodies(self, path):
		return [call[1] for call in self.calls if call[0] == path]


CREATE = "/api/v1/create-shipments"


class TestEshipz(IntegrationTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		settings = frappe.get_doc("Eshipz Settings")
		settings.update(
			{
				"enabled": 1,
				"api_token": "test-token",
				"base_url": "https://app.eshipz.com",
				"auto_book_on_submit": 1,
				"schedule_pickup": 0,
				"purpose": "commercial",
				"allocation_method": "Priority List",
				"fallback_to_any_courier": 0,
				"max_couriers_to_try": 3,
				"max_attempts": 3,
				"pickup_contact_name": "Dispatch Desk",
				"pickup_phone": "9829012345",
				"pickup_email": "dispatch@trove.test",
				"sync_tracking": 1,
				"webhook_secret": SECRET,
				"alert_recipients": "Administrator@erp.test",
			}
		)
		settings.set("courier_priority", [])
		settings.append(
			"courier_priority", {"priority": 1, "courier_slug": "bluedart", "service_type": "Ground"}
		)
		settings.append("courier_priority", {"priority": 2, "courier_slug": "delhivery"})
		settings.save()
		for patcher in (
			# Nothing may ever reach the real Eshipz from a test
			patch("eshipz_integration.client.requests.request", FakeEshipz(track=Answer([]))),
			patch("eshipz_integration.booking.enqueue_booking"),
			patch("eshipz_integration.booking.fetch_label"),
		):
			patcher.start()
			self.addCleanup(patcher.stop)

	def make_shipment(self, submit=True, **values):
		note = create_test_delivery_note()
		note.submit()
		doc = create_test_shipment([note], do_not_insert=True)
		doc.update(values)
		for fieldname, phone in (
			("pickup_address_name", "9829011111"),
			("delivery_address_name", "+91 98765-43210"),
		):
			frappe.db.set_value(
				"Address",
				doc.get(fieldname),
				{
					"country": "India",
					"pincode": "302031",
					"state": "Rajasthan",
					"city": "Jaipur",
					"phone": phone,
				},
			)
		doc.insert()
		if submit:
			doc.submit()
		return doc

	def run_booking(self, doc, fake, chosen=None):
		with patch("eshipz_integration.client.requests.request", fake):
			booking.book(doc.name, chosen)
		doc.reload()
		return doc

	def booked_shipment(self, awb):
		fake = FakeEshipz(services=services(service("bluedart", "V1", "Ground")), create=booked(awb))
		return self.run_booking(self.make_shipment(), fake)

	# Booking

	def test_books_first_priority_courier(self):
		doc = self.make_shipment()
		self.assertEqual(doc.eshipz_booking_status, "Queued")
		fake = FakeEshipz(
			services=services(
				service("delhivery", "V2", "Surface"), service("bluedart", "V1", "Apex", "Ground")
			),
			create=booked("AWB-PRIO"),
		)
		self.run_booking(doc, fake)

		self.assertEqual(doc.eshipz_booking_status, "Booked")
		self.assertEqual(
			(doc.status, doc.awb_number, doc.carrier, doc.shipment_id),
			("Booked", "AWB-PRIO", "bluedart", "EZ430569199"),
		)
		body = fake.bodies(CREATE)[0]
		self.assertEqual(
			(body["slug"], body["service_type"], body["vendor_id"]), ("bluedart", "Ground", "V1")
		)
		self.assertEqual(body["customer_reference"], doc.name)
		self.assertEqual(body["shipment"]["ship_from"]["phone"], "9829012345")
		self.assertEqual(body["shipment"]["ship_from"]["contact_name"], "Dispatch Desk")
		self.assertEqual(body["charged_weight"]["value"], 25)
		self.assertEqual(fake.calls[0][2]["X-API-TOKEN"], "test-token")

	def test_second_run_never_books_again(self):
		doc = self.booked_shipment("AWB-ONCE")
		fake = FakeEshipz(services=services(service("bluedart", "V1", "Ground")), create=booked("AWB-TWICE"))
		self.run_booking(doc, fake)
		self.assertEqual(fake.calls, [])
		self.assertEqual(doc.awb_number, "AWB-ONCE")

	def test_running_booking_cannot_be_claimed(self):
		doc = self.make_shipment()
		self.assertTrue(booking.claim(doc.name))
		self.assertIsNone(booking.claim(doc.name))

	def test_refused_courier_falls_to_next(self):
		doc = self.make_shipment()
		fake = FakeEshipz(
			services=services(service("bluedart", "V1", "Ground"), service("delhivery", "V2", "Surface")),
			create=[
				Answer({"meta": {"code": 400, "message": "Area not covered"}}, 400),
				booked("AWB-NEXT", "delhivery"),
			],
		)
		self.run_booking(doc, fake)
		self.assertEqual((doc.eshipz_booking_status, doc.carrier), ("Booked", "delhivery"))
		self.assertIn("Area not covered", doc.eshipz_allocation_log)

	def test_error_inside_http_200(self):
		doc = self.make_shipment()
		fake = FakeEshipz(
			services=services(service("bluedart", "V1", "Ground")),
			create=Answer({"data": None, "meta": {"code": 400, "message": "Invalid pincode"}}),
		)
		self.run_booking(doc, fake)
		self.assertEqual(doc.eshipz_booking_status, "Failed")
		self.assertIn("Invalid pincode", doc.eshipz_error)

	def test_no_listed_courier_available(self):
		doc = self.make_shipment()
		rates = services(service("dtdc", "V9", "Lite"), service("bluedart", "V1", "Ground", code=400))
		fake = FakeEshipz(services=rates)
		self.run_booking(doc, fake)
		self.assertEqual(doc.eshipz_booking_status, "Failed")
		self.assertEqual(fake.count(CREATE), 0)
		self.assertIn("Service is not available", doc.eshipz_allocation_log)

		frappe.db.set_single_value("Eshipz Settings", "fallback_to_any_courier", 1)
		frappe.clear_document_cache("Eshipz Settings", "Eshipz Settings")
		self.run_booking(doc, FakeEshipz(services=rates, create=booked("AWB-ANY", "dtdc")))
		self.assertEqual((doc.eshipz_booking_status, doc.carrier), ("Booked", "dtdc"))

	def test_weight_and_payment_rules(self):
		settings = frappe.get_doc("Eshipz Settings")
		settings.courier_priority[0].max_weight = 10
		settings.courier_priority[1].payment_mode = "COD"
		settings.append("courier_priority", {"priority": 3, "courier_slug": "dtdc"})
		settings.save()
		doc = self.make_shipment()
		fake = FakeEshipz(
			services=services(
				service("bluedart", "V1", "Ground"),
				service("delhivery", "V2", "Surface"),
				service("dtdc", "V3", "Costly", amount=90),
				service("dtdc", "V4", "Cheap", amount=40),
			),
			create=booked("AWB-RULE", "dtdc"),
		)
		self.run_booking(doc, fake)
		self.assertEqual(fake.bodies(CREATE)[0]["service_type"], "Cheap")
		self.assertEqual(doc.shipment_amount, 40)

	def test_eshipz_rules_mode(self):
		frappe.db.set_single_value("Eshipz Settings", "allocation_method", "Eshipz Rules")
		frappe.clear_document_cache("Eshipz Settings", "Eshipz Settings")
		fake = FakeEshipz(rules=booked("AWB-ESR", "gati"))
		doc = self.run_booking(self.make_shipment(), fake)
		self.assertEqual((doc.carrier, len(fake.calls)), ("gati", 1))

	def test_cod(self):
		with self.assertRaises(frappe.ValidationError):
			self.make_shipment(eshipz_payment_mode="COD")
		doc = self.make_shipment(eshipz_payment_mode="COD", eshipz_cod_amount=1500)
		fake = FakeEshipz(services=services(service("bluedart", "V1", "Ground")), create=booked("AWB-COD"))
		self.run_booking(doc, fake)
		body = fake.bodies(CREATE)[0]
		self.assertTrue(body["is_cod"])
		self.assertEqual(body["collect_on_delivery"]["amount"], 1500)

	# Uncertain answers

	def test_timeout_adopts_existing_booking(self):
		doc = self.make_shipment()
		fake = FakeEshipz(
			services=services(service("bluedart", "V1", "Ground")),
			create=requests.exceptions.ReadTimeout("slow"),
			track=Answer(
				[
					{
						"order_id": doc.name,
						"tracking_number": "AWB-FOUND",
						"slug": "bluedart",
						"checkpoints": [],
					}
				]
			),
		)
		self.run_booking(doc, fake)
		self.assertEqual((doc.eshipz_booking_status, doc.awb_number), ("Booked", "AWB-FOUND"))
		self.assertEqual(fake.count(CREATE), 1)

	def test_timeout_without_trace_needs_review(self):
		doc = self.make_shipment()
		fake = FakeEshipz(
			services=services(service("bluedart", "V1", "Ground"), service("delhivery", "V2", "Surface")),
			create=requests.exceptions.ReadTimeout("slow"),
			track=Answer([]),
		)
		self.run_booking(doc, fake)
		self.assertEqual(doc.eshipz_booking_status, "Needs Review")
		# The next courier must not be tried, and another run must not send anything
		self.assertEqual(fake.count(CREATE), 1)
		again = FakeEshipz()
		self.run_booking(doc, again)
		self.assertEqual(again.calls, [])
		with self.assertRaises(frappe.ValidationError):
			doc.cancel()

		api.confirm_not_booked(doc.name)
		self.run_booking(
			doc,
			FakeEshipz(services=services(service("bluedart", "V1", "Ground")), create=booked("AWB-LATER")),
		)
		self.assertEqual(doc.awb_number, "AWB-LATER")

	def test_server_error_needs_review(self):
		doc = self.make_shipment()
		fake = FakeEshipz(
			services=services(service("bluedart", "V1", "Ground")), create=Answer(None, 502), track=Answer([])
		)
		self.run_booking(doc, fake)
		self.assertEqual(doc.eshipz_booking_status, "Needs Review")

	def test_interrupted_worker_is_checked(self):
		doc = self.make_shipment()
		booking.claim(doc.name)
		frappe.db.set_value(
			"Shipment", doc.name, "eshipz_last_attempt", add_to_date(now_datetime(), minutes=-30)
		)
		fake = FakeEshipz(track=Answer([]))
		with patch("eshipz_integration.client.requests.request", fake):
			booking.process_pending()
		doc.reload()
		self.assertEqual(doc.eshipz_booking_status, "Needs Review")
		self.assertEqual(fake.count(CREATE), 0)

	def test_no_connection_is_retried_then_fails(self):
		doc = self.make_shipment()
		down = requests.exceptions.ConnectionError(frappe._dict(reason=NewConnectionError(None, "down")))
		self.run_booking(doc, FakeEshipz(services=down))
		self.assertEqual(doc.eshipz_booking_status, "Retry Scheduled")
		self.assertGreater(doc.eshipz_next_retry, now_datetime())

		frappe.db.set_value(
			"Shipment", doc.name, "eshipz_next_retry", add_to_date(now_datetime(), minutes=-1)
		)
		with patch("eshipz_integration.booking.enqueue_booking") as queue:
			booking.process_pending()
		self.assertIn(doc.name, [call.args[0] for call in queue.call_args_list])

		self.run_booking(doc, FakeEshipz(services=down))
		self.run_booking(doc, FakeEshipz(services=down))
		self.assertEqual(doc.eshipz_booking_status, "Failed")

	def test_rate_limit_and_bad_token(self):
		doc = self.make_shipment()
		self.run_booking(doc, FakeEshipz(services=Answer({}, 429, {"Retry-After": "60"})))
		self.assertEqual(doc.eshipz_booking_status, "Retry Scheduled")
		self.run_booking(doc, FakeEshipz(services=Answer({}, 401)))
		self.assertEqual(doc.eshipz_booking_status, "Failed")
		self.assertIn("API Token", doc.eshipz_error)

	# Checks before booking

	def test_missing_data_stops_submit(self):
		doc = self.make_shipment(submit=False)
		frappe.db.set_value("Address", doc.delivery_address_name, {"phone": "", "pincode": "30203"})
		frappe.db.set_value("Contact", doc.delivery_contact_name, {"phone": "", "mobile_no": ""})
		with self.assertRaises(frappe.ValidationError) as error:
			doc.submit()
		self.assertIn("phone", str(error.exception))
		self.assertIn("30203", str(error.exception))

	def test_do_not_book(self):
		self.assertEqual(self.make_shipment(eshipz_do_not_book=1).eshipz_booking_status, "Skipped")

	def test_disabled_app_changes_nothing(self):
		frappe.db.set_single_value("Eshipz Settings", "enabled", 0)
		frappe.clear_document_cache("Eshipz Settings", "Eshipz Settings")
		self.assertFalse(self.make_shipment().eshipz_booking_status)

	def test_phone_cleaning(self):
		for value in ("+91 98765-43210", "09876543210", "919876543210", "9876543210"):
			self.assertEqual(payload.clean_phone(value), "9876543210")
		self.assertIsNone(payload.clean_phone("12345"))

	def test_declared_value_is_shared_between_boxes(self):
		doc = self.make_shipment()
		parcels = payload.get_parcels(doc, "IN")
		total = sum(row["quantity"] * row["items"][0]["price"]["amount"] for row in parcels)
		self.assertAlmostEqual(total, doc.value_of_goods, places=1)

	# Cancellation

	def test_cancel_booking_then_book_again(self):
		doc = self.booked_shipment("AWB-CANCEL")
		fake = FakeEshipz(cancel=Answer({"status": "success"}))
		with patch("eshipz_integration.client.requests.request", fake):
			api.cancel_booking(doc.name)
		doc.reload()
		self.assertEqual(fake.bodies("/api/v1/cancel"), [{"order_id": ["EZ430569199"]}])
		self.assertEqual((doc.eshipz_booking_status, doc.docstatus), ("Cancelled", 1))
		self.assertFalse(doc.awb_number)

		fake = FakeEshipz(services=services(service("bluedart", "V1", "Ground")), create=booked("AWB-NEW"))
		self.run_booking(doc, fake)
		self.assertEqual(fake.bodies(CREATE)[0]["customer_reference"], f"{doc.name}-R2")

	def test_shipment_cancel_needs_courier_cancel(self):
		doc = self.booked_shipment("AWB-DOC")
		with patch(
			"eshipz_integration.client.requests.request", FakeEshipz(cancel=Answer({"msg": "Picked up"}, 400))
		):
			with self.assertRaises(frappe.ValidationError):
				doc.cancel()
		doc.reload()
		self.assertEqual((doc.docstatus, doc.awb_number), (1, "AWB-DOC"))

		with patch(
			"eshipz_integration.client.requests.request", FakeEshipz(cancel=Answer({"status": "success"}))
		):
			doc.cancel()
		doc.reload()
		self.assertEqual(
			(doc.docstatus, doc.status, doc.eshipz_booking_status), (2, "Cancelled", "Cancelled")
		)
		self.assertFalse(doc.awb_number)

	def test_amended_shipment_starts_clean(self):
		doc = self.booked_shipment("AWB-AMEND")
		with patch(
			"eshipz_integration.client.requests.request", FakeEshipz(cancel=Answer({"status": "success"}))
		):
			doc.cancel()
		amended = frappe.copy_doc(doc)
		amended.amended_from = doc.name
		amended.docstatus = 0
		amended.awb_number = "AWB-AMEND"
		amended.insert()
		self.assertFalse(amended.awb_number or amended.eshipz_reference or amended.eshipz_booking_status)

	# Label

	def test_label_is_saved_as_private_file(self):
		doc = self.booked_shipment("AWB-LABEL")

		def download(content):
			raw = SimpleNamespace(read=lambda size, decode_content: content)
			return nullcontext(SimpleNamespace(raw=raw, raise_for_status=lambda: None))

		with patch("eshipz_integration.booking.requests.get", return_value=download(b"<html>expired</html>")):
			self.assertIsNone(fetch_label(doc.name))
		with patch("eshipz_integration.booking.requests.get", return_value=download(b"%PDF-1.4 damaged")):
			self.assertIsNone(fetch_label(doc.name))
		pdf = PdfWriter()
		pdf.add_blank_page(288, 432)
		buffer = BytesIO()
		pdf.write(buffer)
		with patch("eshipz_integration.booking.requests.get", return_value=download(buffer.getvalue())):
			url = fetch_label(doc.name)
		doc.reload()
		self.assertTrue(url.startswith("/private/files/"))
		self.assertEqual(doc.eshipz_label, url)

	# Tracking

	def point(self, tag, time, remark, subtag=None):
		return {
			"tag": tag,
			"subtag": subtag or tag,
			"date": f"{time} GMT",
			"remark": remark,
			"city": "Mumbai",
		}

	def sync(self, awb, *points):
		answer = Answer([{"tracking_number": awb, "order_id": "x", "checkpoints": list(points)}])
		with patch("eshipz_integration.client.requests.request", FakeEshipz(track=answer)):
			tracking.sync_active_shipments()

	def test_failed_delivery_then_delivered(self):
		doc = self.booked_shipment("AWB-NDR")
		picked = self.point("PickedUp", "Tue, 29 Dec 2026 10:00:00", "Picked up")
		failed = self.point("AttemptFail", "Wed, 30 Dec 2026 11:00:00", "Customer not available")
		self.sync("AWB-NDR", failed, picked)
		doc.reload()
		self.assertEqual((doc.tracking_status, doc.eshipz_ndr_status), ("In Progress", "Open"))
		self.assertEqual(doc.eshipz_ndr_reason, "Customer not available")

		fake = FakeEshipz(ndr=Answer({"status": "success"}))
		with patch("eshipz_integration.client.requests.request", fake):
			api.ndr_action(doc.name, "RE-ATTEMPT", comments="Call first", date=add_days(today(), 1))
		sent = fake.bodies("/alt-instruction/api/v1/ndr-request")[0][0]
		self.assertEqual(
			(sent["waybill"], sent["slug"], sent["action"]), ("AWB-NDR", "bluedart", "RE-ATTEMPT")
		)
		self.assertEqual(len(str(sent["action_data"]["deferred_date"])), 13)

		# The same old events again must not reopen it
		self.sync("AWB-NDR", failed, picked)
		doc.reload()
		self.assertEqual(doc.eshipz_ndr_status, "Action Sent")

		self.sync(
			"AWB-NDR", self.point("Delivered", "Thu, 31 Dec 2026 12:00:00", "Delivered"), failed, picked
		)
		doc.reload()
		self.assertEqual(
			(doc.status, doc.tracking_status, doc.eshipz_ndr_status), ("Completed", "Delivered", "Resolved")
		)
		self.assertEqual(frappe.db.count("Eshipz Tracking Event", {"shipment": doc.name}), 3)

	def test_return_to_origin(self):
		doc = self.booked_shipment("AWB-RTO")
		self.sync("AWB-RTO", self.point("RTO", "Wed, 30 Dec 2026 11:00:00", "Return started", "RTOInTransit"))
		doc.reload()
		self.assertEqual((doc.tracking_status, doc.eshipz_ndr_status), ("In Progress", "RTO"))
		self.sync("AWB-RTO", self.point("Delivered", "Sat, 02 Jan 2027 11:00:00", "Delivered to shipper"))
		doc.reload()
		self.assertEqual((doc.tracking_status, doc.eshipz_ndr_status), ("Returned", "Returned"))
		self.assertNotEqual(doc.status, "Completed")

	def test_classify(self):
		for tag, subtag, expected in (
			("Delivered", "Delivered", "delivered"),
			("InTransit", "InTransit", "transit"),
			("Undelivered", None, "ndr"),
			("Exception", "DeliveryException", "ndr"),
			("Exception", "InTransitException", "transit"),
			("RTO", "RTODelivered", "returned"),
			("RTOInTransit", None, "rto"),
			("Lost", None, "lost"),
			("OutForDelivery", None, "transit"),
		):
			self.assertEqual(tracking.classify(tag, subtag), expected, (tag, subtag))

	def call_webhook(self, data, key=SECRET):
		request = frappe._dict(get_json=lambda silent=True: data)
		with (
			patch.object(frappe.local, "request", request, create=True),
			patch("frappe.get_request_header", lambda name, default=None: key),
		):
			return tracking.webhook()

	def test_webhook(self):
		doc = self.booked_shipment("AWB-HOOK")
		data = {
			"order_id": doc.name,
			"tracking_status": "Delivered",
			"tracking_sub_status": "Delivered",
			"tracking_checkpoint_datetime": "2026-12-31T15:33:00",
			"tracking_number": "AWB-HOOK",
			"tracking_msg": "SHIPMENT DELIVERED at 2026-12-31T15:33:00",
			"slug": "bluedart",
		}
		for key in ("", "wrong"):
			with self.assertRaises(frappe.AuthenticationError):
				self.call_webhook(data, key)
		self.assertEqual(self.call_webhook({**data, "tracking_number": "UNKNOWN"}), {"status": "ignored"})
		self.assertEqual(self.call_webhook(data), {"status": "ok"})
		self.call_webhook(data)
		# A late, older event must not move a delivered Shipment back
		self.call_webhook(
			{**data, "tracking_status": "InTransit", "tracking_checkpoint_datetime": "2026-12-30T09:00:00"}
		)
		doc.reload()
		self.assertEqual((doc.tracking_status, doc.tracking_status_info), ("Delivered", "SHIPMENT DELIVERED"))
		self.assertEqual(str(doc.eshipz_delivered_on), "2026-12-31 15:33:00")
		self.assertEqual(frappe.db.count("Eshipz Tracking Event", {"shipment": doc.name}), 2)

	# Safety

	def test_token_is_never_logged(self):
		doc = self.booked_shipment("AWB-LOG")
		logs = frappe.get_all("Eshipz API Log", {"shipment": doc.name}, ["request", "response", "error"])
		self.assertEqual(len(logs), 2)
		self.assertNotIn("test-token", json.dumps(logs))

	def test_buttons_need_write_permission(self):
		doc = self.booked_shipment("AWB-PERM")
		frappe.set_user("Guest")
		self.addCleanup(frappe.set_user, "Administrator")
		with self.assertRaises(frappe.PermissionError):
			api.cancel_booking(doc.name)

	def test_report(self):
		self.booked_shipment("AWB-REPORT")
		from eshipz_integration.eshipz_integration.report.eshipz_shipments.eshipz_shipments import execute

		_columns, data, _message, chart, summary = execute(
			{"from_date": today(), "to_date": add_days(today(), 30)}
		)
		self.assertIn("AWB-REPORT", [row.awb_number for row in data])
		self.assertTrue(chart["data"]["labels"])
		self.assertEqual(summary[0]["value"], len(data))
