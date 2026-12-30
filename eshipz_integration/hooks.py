app_name = "eshipz_integration"
app_title = "Eshipz Integration"
app_publisher = "Pappu Singh"
app_description = "Eshipz courier booking, labels, tracking and NDR/RTO for ERPNext Shipments"
app_email = "pappu.s@jaipurism.com"
app_license = "mit"
required_apps = ["erpnext"]

add_to_apps_screen = [
	{
		"name": app_name,
		"logo": "/assets/eshipz_integration/images/logo.svg",
		"title": "Eshipz",
		"route": "/desk/eshipz",
		"has_permission": "eshipz_integration.install.has_app_permission",
	}
]

after_install = "eshipz_integration.install.after_install"
after_migrate = "eshipz_integration.install.after_migrate"
before_uninstall = "eshipz_integration.install.before_uninstall"

doctype_js = {"Shipment": "public/js/shipment.js"}
doctype_list_js = {"Shipment": "public/js/shipment_list.js"}

doc_events = {
	"Shipment": {
		"before_insert": "eshipz_integration.booking.reset_copied_fields",
		"validate": "eshipz_integration.booking.validate_shipment",
		"before_submit": "eshipz_integration.booking.before_submit",
		"on_submit": "eshipz_integration.booking.on_submit",
		"before_cancel": "eshipz_integration.booking.before_cancel",
	}
}

scheduler_events = {
	"cron": {
		"*/10 * * * *": ["eshipz_integration.booking.process_pending"],
		"*/30 * * * *": ["eshipz_integration.tracking.sync_active_shipments"],
	},
	"hourly": ["eshipz_integration.booking.fetch_missing_labels"],
}

# Logs and tracking history must not stop a Shipment from being deleted
ignore_links_on_delete = ["Eshipz API Log", "Eshipz Tracking Event"]

default_log_clearing_doctypes = {"Eshipz API Log": 60}
