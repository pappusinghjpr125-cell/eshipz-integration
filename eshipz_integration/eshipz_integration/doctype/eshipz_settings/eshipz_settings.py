import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, flt, get_url, split_emails, validate_email_address

from eshipz_integration.payload import clean_phone


class EshipzSettings(Document):
	@property
	def webhook_url(self):
		return get_url("/api/method/eshipz_integration.tracking.webhook")

	def validate(self):
		self.base_url = (self.base_url or "").strip().rstrip("/")
		if not self.base_url.startswith("https://"):
			frappe.throw(_("The API URL must start with https://"))
		if self.pickup_phone and not clean_phone(self.pickup_phone):
			frappe.throw(_("Enter a valid 10-digit pickup phone number"))
		for email in split_emails(self.alert_recipients or ""):
			validate_email_address(email, throw=True)
		for row in self.courier_priority:
			row.courier_slug = (row.courier_slug or "").strip().lower()
			if cint(row.priority) < 1:
				frappe.throw(_("Row {0}: Priority must be 1 or more").format(row.idx))
			if flt(row.max_weight) and flt(row.max_weight) < flt(row.min_weight):
				frappe.throw(_("Row {0}: Max Weight is less than Min Weight").format(row.idx))
		if not self.webhook_secret:
			self.webhook_secret = frappe.generate_hash(length=40)

	@frappe.whitelist()
	def show_webhook_key(self):
		frappe.only_for("System Manager")
		return self.get_password("webhook_secret", raise_exception=False)
