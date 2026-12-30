# Eshipz Integration for ERPNext v16

Books couriers through Eshipz from the ERPNext **Shipment**, saves the label, follows the delivery and handles failed deliveries and returns. ERPNext core is not changed.

## Install on Frappe Cloud

1. Create a **private** GitHub repository and push this folder to it (`pyproject.toml` must be at the top level).
2. Frappe Cloud > your Bench Group > Apps > Add App > add it from GitHub, then deploy.
3. Take a backup, then your Site > Apps > Install App > Eshipz Integration.

Try it on a staging copy of the site first.

Own server:

```bash
bench get-app <your repository URL>
bench --site <site> install-app eshipz_integration
bench build --app eshipz_integration && bench restart
```

The scheduler must be on. It runs retries and tracking.

## Set up

Open **Eshipz Settings**. The app does nothing until **Enable Eshipz** is ticked.

1. Enter the **API Token** and save. Press **Test Connection** and enter two PIN codes. This books nothing.
2. Fill in **Pickup Contact**: name, 10-digit phone, email.
3. Fill in **Courier Priority**. 1 is tried first. Use Eshipz's courier codes, such as `bluedart`. If the list is empty, the cheapest available service is used.
4. Add your email under **Send Alerts To**.
5. In the Eshipz portal, add the tracking webhook (v2):
   - URL: the **Webhook URL** shown in settings
   - Authentication: header, name `X-Eshipz-Webhook-Key`, value from **Show Webhook Key**

### First booking

Untick **Book courier when a Shipment is submitted**. Submit one Shipment and use **Eshipz > Choose Courier**. Check the label, the declared value and the AWB in the Eshipz portal, then cancel it with **Eshipz > Cancel Booking**. If all is right, tick automatic booking.

## Daily use

| Booking Status | Meaning | What to do |
|---|---|---|
| Queued, Booking | In progress | Wait |
| Booked | AWB received | Eshipz > Print Label |
| Retry Scheduled | Eshipz could not be reached | Nothing, it retries |
| Failed | Refused, or a detail is wrong | Read the message, correct it, Eshipz > Book Courier |
| Needs Review | Eshipz gave no clear answer | Look for the reference in the Eshipz portal, then **Check in Eshipz** or **Confirm Not Booked** |

- To ship without Eshipz, tick **Do Not Book with Eshipz** before you submit.
- Failed delivery: **Eshipz > Failed Delivery Action** to deliver again, correct the address or phone, or return the parcel.
- Cancelling a Shipment cancels the courier first. If the courier refuses, the Shipment stays.
- Numbers and problems: the **Eshipz** workspace and the **Eshipz Shipments** report.

## How duplicate bookings are prevented

- One Shipment can be claimed by one worker only, and the claim is saved before the request goes out.
- After a timeout or a server error nothing is sent again. The app looks up the Shipment's reference in Eshipz and takes over the booking if it exists. If not, a person decides.
- Another courier is tried only after a clear refusal.

## RapidShyp

Installing the app hides the old RapidShyp fields on Shipment. Their data stays, and uninstalling shows them again. While Eshipz is enabled, "Book with RapidShyp" is cleared on submit. A Shipment with a RapidShyp AWB is not booked automatically.

## Not confirmed by Eshipz's public documentation

Check these on your account:

- **Failed delivery and return status names.** The full list is not published. The app recognises the usual names. If one is missed, add it to **Extra Failed Delivery Tags**.
- **Prices.** Eshipz's sample answers have empty prices. Without prices, couriers are taken in Eshipz's order.
- **Item value.** The line total is sent, as in Eshipz's own ERPNext app. Check it on the first label.
- **Boxes.** With more than one box, each box declares a share of the value by weight, because ERPNext does not record which item is in which box.

## Tests

Every Eshipz answer is mocked. Use a test site, never the live one:

```bash
bench --site <test-site> run-tests --app eshipz_integration
```

## Uninstall

`bench --site <site> uninstall-app eshipz_integration` removes the app's fields, logs and tracking history. AWB numbers stay in ERPNext's own fields.
