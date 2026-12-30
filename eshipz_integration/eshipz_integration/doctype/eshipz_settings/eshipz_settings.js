frappe.ui.form.on("Eshipz Settings", {
	refresh(frm) {
		frm.add_custom_button(__("Test Connection"), () => {
			if (frm.is_dirty()) {
				frappe.msgprint(__("Save first"));
				return;
			}
			frappe.prompt(
				[
					{ fieldname: "origin", fieldtype: "Data", label: __("Pickup PIN Code"), reqd: 1 },
					{ fieldname: "destination", fieldtype: "Data", label: __("Delivery PIN Code"), reqd: 1 },
				],
				(values) =>
					frappe
						.call({
							method: "eshipz_integration.api.test_connection",
							args: values,
							freeze: true,
						})
						.then((r) => {
							const data = (r.message && r.message.data) || {};
							frappe.msgprint({
								title: __("Eshipz answered"),
								indicator: "green",
								message: [
									__("Prepaid delivery: {0}", [data.prepaid_delivery ? __("Yes") : __("No")]),
									__("COD delivery: {0}", [data.cod_delivery ? __("Yes") : __("No")]),
								].join("<br>"),
							});
						}),
				__("Check a Route"),
				__("Check")
			);
		});
		frm.add_custom_button(__("Show Webhook Key"), () =>
			frm.call("show_webhook_key").then((r) =>
				frappe.msgprint({
					title: __("Webhook Key"),
					message: `<code>${frappe.utils.escape_html(r.message || __("Save first"))}</code>`,
				})
			)
		);
	},
});
