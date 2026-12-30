import frappe
from frappe import _
from frappe.utils import escape_html, get_link_to_form, split_emails


def send_alert(shipment, subject, message):
	"""Desk notification and email to the people listed in Eshipz Settings. Never raises."""
	try:
		recipients = split_emails(frappe.get_cached_doc("Eshipz Settings").alert_recipients or "")
		if not recipients:
			return
		title = f"{shipment}: {subject}"
		users = frappe.get_all("User", filters={"name": ["in", recipients], "enabled": 1}, pluck="name")
		for user in users:
			frappe.get_doc(
				{
					"doctype": "Notification Log",
					"type": "Alert",
					"for_user": user,
					"subject": escape_html(title),
					"email_content": escape_html(message or ""),
					"document_type": "Shipment",
					"document_name": shipment,
				}
			).insert(ignore_permissions=True)
		if frappe.db.exists("Email Account", {"enable_outgoing": 1, "default_outgoing": 1}):
			frappe.sendmail(
				recipients=recipients,
				subject=title,
				message=f"<p>{escape_html(message or '')}</p><p>{get_link_to_form('Shipment', shipment)}</p>",
				reference_doctype="Shipment",
				reference_name=shipment,
			)
	except Exception:
		frappe.log_error(title=_("Eshipz: alert not sent"))
