(() => {
	const COLORS = {
		Queued: "blue",
		Booking: "blue",
		"Retry Scheduled": "orange",
		Failed: "red",
		"Needs Review": "red",
	};
	const settings = frappe.listview_settings["Shipment"] || {};
	const original = settings.get_indicator;
	settings.add_fields = [
		...(settings.add_fields || []),
		"status",
		"tracking_status",
		"eshipz_booking_status",
		"eshipz_ndr_status",
	];
	settings.get_indicator = function (doc) {
		if (doc.docstatus === 1) {
			if (doc.eshipz_ndr_status === "Open") {
				return [__("Delivery Failed"), "red", "eshipz_ndr_status,=,Open"];
			}
			const color = COLORS[doc.eshipz_booking_status];
			if (color) {
				return [
					__(doc.eshipz_booking_status),
					color,
					`eshipz_booking_status,=,${doc.eshipz_booking_status}`,
				];
			}
			if (["Delivered", "Returned", "Lost"].includes(doc.tracking_status)) {
				const colors = { Delivered: "green", Returned: "orange", Lost: "red" };
				return [
					__(doc.tracking_status),
					colors[doc.tracking_status],
					`tracking_status,=,${doc.tracking_status}`,
				];
			}
		}
		return original && original(doc);
	};
	frappe.listview_settings["Shipment"] = settings;
})();
