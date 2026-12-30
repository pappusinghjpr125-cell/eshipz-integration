frappe.provide("eshipz");

frappe.ui.form.on("Shipment", {
	setup(frm) {
		frappe.realtime.on("eshipz_update", (data) => {
			if (data.name === frm.doc.name && !frm.is_dirty()) frm.reload_doc();
		});
	},

	refresh(frm) {
		if (frm.doc.docstatus !== 1 || !frm.has_perm("write")) return;
		const status = frm.doc.eshipz_booking_status || "";
		const add = (label, action) => frm.add_custom_button(label, action, __("Eshipz"));

		if (["", "Failed", "Skipped", "Cancelled", "Retry Scheduled"].includes(status) && !frm.doc.awb_number) {
			add(__("Book Courier"), () => eshipz.book(frm));
			add(__("Choose Courier"), () => eshipz.choose(frm));
		}
		if (status === "Needs Review") {
			add(__("Check in Eshipz"), () =>
				eshipz.call(frm, "check_booking").then((r) => {
					frappe.show_alert(
						r.message
							? { message: __("Booking found"), indicator: "green" }
							: { message: __("No booking found yet"), indicator: "orange" }
					);
				})
			);
			add(__("Confirm Not Booked"), () =>
				frappe.confirm(
					__(
						"Look for reference {0} in the Eshipz portal first. If a booking exists there, booking again will send two couriers. Is there really no booking?",
						[`<b>${frappe.utils.escape_html(frm.doc.eshipz_reference)}</b>`]
					),
					() => eshipz.call(frm, "confirm_not_booked")
				)
			);
		}
		if (status === "Booked") {
			add(__("Print Label"), () => eshipz.label(frm));
			if (frm.doc.tracking_url) {
				add(__("Open Tracking Page"), () => window.open(frm.doc.tracking_url, "_blank", "noopener"));
			}
			if (!["Delivered", "Returned", "Lost"].includes(frm.doc.tracking_status)) {
				add(__("Update Tracking"), () => eshipz.call(frm, "sync_tracking"));
				add(__("Failed Delivery Action"), () => eshipz.ndr(frm));
				if (frm.doc.shipment_id) {
					add(__("Cancel Booking"), () =>
						frappe.confirm(__("Cancel AWB {0} with the courier?", [frm.doc.awb_number]), () =>
							eshipz.call(frm, "cancel_booking")
						)
					);
				} else {
					add(__("Cancelled in Portal"), () =>
						frappe.confirm(
							__("Have you already cancelled AWB {0} in the Eshipz portal?", [frm.doc.awb_number]),
							() => eshipz.call(frm, "cancelled_in_portal")
						)
					);
				}
			}
		}
		add(__("Tracking History"), () =>
			frappe.set_route("List", "Eshipz Tracking Event", { shipment: frm.doc.name })
		);
		eshipz.headline(frm, status);
	},
});

eshipz.headline = function (frm, status) {
	const text = (value) => frappe.utils.escape_html(value || "");
	if (frm.doc.eshipz_ndr_status === "Open") {
		frm.dashboard.set_headline(
			__("Delivery failed: {0}. Use Eshipz > Failed Delivery Action.", [text(frm.doc.eshipz_ndr_reason)]),
			"red"
		);
	} else if (status === "Failed" || status === "Needs Review") {
		frm.dashboard.set_headline(`${__(status)}: ${text(frm.doc.eshipz_error)}`, "red");
	} else if (status === "Retry Scheduled") {
		frm.dashboard.set_headline(
			__("Eshipz could not be reached. Next try: {0}", [
				frappe.datetime.str_to_user(frm.doc.eshipz_next_retry),
			]),
			"orange"
		);
	}
};

eshipz.call = function (frm, method, args = {}) {
	return frappe
		.call({
			method: `eshipz_integration.api.${method}`,
			args: { shipment: frm.doc.name, ...args },
			freeze: true,
			freeze_message: __("Talking to Eshipz..."),
		})
		.then((r) => frm.reload_doc().then(() => r));
};

eshipz.book = function (frm, service) {
	const run = () =>
		eshipz.call(frm, "book_now", service ? { service } : {}).then((r) => {
			const result = r.message || {};
			if (result.eshipz_booking_status === "Booked") {
				frappe.show_alert({
					message: __("Booked with {0}, AWB {1}", [result.carrier, result.awb_number]),
					indicator: "green",
				});
			}
		});
	service ? run() : frappe.confirm(__("Book a courier for this Shipment now?"), run);
};

eshipz.choose = function (frm) {
	eshipz.call(frm, "get_couriers").then((r) => {
		const { services = [], log = [] } = r.message || {};
		const text = (value) => frappe.utils.escape_html(String(value ?? ""));
		if (!services.length) {
			frappe.msgprint({ title: __("No courier available"), message: log.map(text).join("<br>") });
			return;
		}
		const rows = services
			.map(
				(service, index) => `<tr>
					<td>${index + 1}</td>
					<td>${text(service.slug)}<div class="text-muted small">${text(service.description)}</div></td>
					<td>${text(service.service_type)}</td>
					<td class="text-right">${service.amount ? format_currency(service.amount, "INR") : "-"}</td>
					<td class="text-right"><button class="btn btn-xs btn-primary" data-index="${index}">${__(
					"Book"
				)}</button></td>
				</tr>`
			)
			.join("");
		const dialog = new frappe.ui.Dialog({
			title: __("Choose Courier"),
			size: "large",
			fields: [{ fieldname: "list", fieldtype: "HTML" }],
		});
		dialog.fields_dict.list.$wrapper.html(`
			<table class="table table-bordered">
				<thead><tr><th>#</th><th>${__("Courier")}</th><th>${__("Service")}</th>
				<th class="text-right">${__("Price")}</th><th></th></tr></thead>
				<tbody>${rows}</tbody>
			</table>
			<div class="text-muted small">${log.map(text).join("<br>")}</div>`);
		dialog.$wrapper.on("click", "[data-index]", (event) => {
			dialog.hide();
			eshipz.book(frm, services[$(event.currentTarget).data("index")]);
		});
		dialog.show();
	});
};

eshipz.label = function (frm) {
	// Open the tab first, or the browser blocks it as a pop-up
	const tab = window.open("", "_blank");
	eshipz
		.call(frm, "get_label")
		.then((r) => {
			if (tab) tab.location = r.message;
		})
		.catch(() => tab && tab.close());
};

eshipz.ndr = function (frm) {
	const is_edit = "eval:doc.action=='Correct address or phone'";
	const actions = {
		"Deliver again": "RE-ATTEMPT",
		"Correct address or phone": "EDIT_DETAILS",
		"Return to us (RTO)": "RETURN",
	};
	const dialog = new frappe.ui.Dialog({
		title: __("Failed Delivery Action"),
		fields: [
			{
				fieldname: "action",
				fieldtype: "Select",
				label: __("Action"),
				options: Object.keys(actions),
				default: "Deliver again",
				reqd: 1,
			},
			{
				fieldname: "date",
				fieldtype: "Date",
				label: __("Deliver On"),
				default: frappe.datetime.add_days(frappe.datetime.get_today(), 1),
				depends_on: "eval:doc.action!='Return to us (RTO)'",
			},
			{ fieldname: "name", fieldtype: "Data", label: __("Receiver Name"), depends_on: is_edit },
			{ fieldname: "phone", fieldtype: "Data", label: __("Phone"), depends_on: is_edit },
			{ fieldname: "address", fieldtype: "Small Text", label: __("Address"), depends_on: is_edit },
			{ fieldname: "pincode", fieldtype: "Data", label: __("PIN Code"), depends_on: is_edit },
			{ fieldname: "comments", fieldtype: "Small Text", label: __("Note to Courier") },
		],
		primary_action_label: __("Send to Courier"),
		primary_action(values) {
			dialog.hide();
			values.action = actions[values.action];
			if (values.action === "RETURN") delete values.date;
			eshipz.call(frm, "ndr_action", values);
		},
	});
	dialog.show();
};
