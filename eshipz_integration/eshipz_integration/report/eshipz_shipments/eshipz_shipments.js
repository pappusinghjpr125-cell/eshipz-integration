frappe.query_reports["Eshipz Shipments"] = {
	filters: [
		{
			fieldname: "from_date",
			label: __("Pickup From"),
			fieldtype: "Date",
			default: frappe.datetime.add_months(frappe.datetime.get_today(), -1),
			reqd: 1,
		},
		{
			fieldname: "to_date",
			label: __("Pickup To"),
			fieldtype: "Date",
			default: frappe.datetime.add_days(frappe.datetime.get_today(), 7),
			reqd: 1,
		},
		{
			fieldname: "eshipz_booking_status",
			label: __("Booking"),
			fieldtype: "Select",
			options: "\nQueued\nBooking\nBooked\nRetry Scheduled\nFailed\nNeeds Review\nSkipped\nCancelled",
		},
		{
			fieldname: "tracking_status",
			label: __("Delivery"),
			fieldtype: "Select",
			options: "\nIn Progress\nDelivered\nReturned\nLost",
		},
		{
			fieldname: "eshipz_ndr_status",
			label: __("Failed Delivery"),
			fieldtype: "Select",
			options: "\nOpen\nAction Sent\nReattempting\nResolved\nRTO\nReturned",
		},
		{ fieldname: "carrier", label: __("Courier"), fieldtype: "Data" },
	],
};
