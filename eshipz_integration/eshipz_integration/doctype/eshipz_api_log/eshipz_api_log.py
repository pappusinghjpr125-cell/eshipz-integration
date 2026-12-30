import frappe
from frappe.model.document import Document
from frappe.query_builder import Interval
from frappe.query_builder.functions import Now


class EshipzAPILog(Document):
	@staticmethod
	def clear_old_logs(days=60):
		table = frappe.qb.DocType("Eshipz API Log")
		frappe.db.delete(table, filters=(table.creation < (Now() - Interval(days=days))))
