# Hazmat shipping assistant

A supply chain engineer drops a customer purchase order (a PDF) on the chat page. The assistant reads it, picks the
Dangerous Goods entries to ship it under, has FedEx check the declaration, and after she approves, creates the labels
and the dangerous goods declaration as PDFs she can open from the chat.

```bash
modulus config                                     # open the ship flow, select the fedex step and enter the FedEx details (below)
modulus verify
modulus run                                        # chat page on port 8092
```

**FedEx credentials** go in the flow's first step, **fedex**, in the node editor (`modulus config`). Its API key, secret key
and account number are masked fields: paste a value and the editor keeps it in the project's secret store
(`.modulus/secrets/`) and writes only `@secret:NAME` into `flows/ship.toml`. The step's **environment** is `sandbox` unless you
choose `production`, and it wins over a `FEDEX_ENV` set in the shell, so production is never on by accident. The step
passes the request on untouched, so no key reaches the model or the run history. The sandbox needs the TEST account number
from the portal's Test Key tab, not your real one. A credential left unset falls back to the `FEDEX_*` environment variable, a
secret of that name, or `~/.secrets/<name in lower case>`. Production uses its own names (`FEDEX_PRODUCTION_API_KEY`, and so
on), which the step fills in when its environment is production, so test keys are never sent to production.

On first use the assistant asks for your ship-from address and 24-hour emergency number, shows them to you, and after you
approve saves them to `data/shipper.toml` (not committed). Tell it new details later and it replaces the file after another
approval. `data/shipper.example.toml` shows the format if you would rather write the file yourself.

It uses the FedEx **sandbox** unless the fedex step's environment is `production`. Every label needs a click on the approval card, and
FedEx must have accepted exactly that declaration first (`validate_shipment`).

After the labels the assistant offers the FedEx pickup: a date and time picker appears in the chat (or she skips it), and
`schedule_pickup` books it for the boxes just made, from the ship-from address, with a courier window of 17:00 or two hours
after the ready time, whichever is later (set `[pickup] close_time = "18:00"` in `data/shipper.toml` to change the 17:00).
Labels are requested with `CONTACT_FEDEX_TO_SCHEDULE`, so FedEx expects that pickup. `cancel_shipment` cancels the boxes made
for a draft after she approves, and the booked pickup too when every box is cancelled. It only handles shipments this
assistant made; what it made is remembered in `.modulus/outputs/<draft id>/shipment.json`, so it still works after a restart.
Pickups need the **Pickup API** added to the FedEx Developer Portal project (without it FedEx answers 403).

## How it decides

- **Model:** the local Qwen server named in `agents/shipping.toml` (any OpenAI-compatible server works). It reads the PO
  and fills in the recipient. It never chooses the regulated fields.
- **Packing:** `data/dg_codes.toml` has one entry per box size (`LIO_BATT_2`, `LIO_BATT_4`), copied from Ship Manager's
  Dangerous Goods Report. A PO for 6 ships as a 4 and a 2. A count the boxes can't hold exactly (an odd number) is
  refused, not rounded. Add an entry for another box size and the packer uses it.
- **Service and date:** FedEx Express Saver shipping today, unless she says otherwise. `quote_shipment` lists what each air service would cost.
- **Ground:** not offered yet. It needs the entries from Ship Manager's Hazardous Materials report in `data/dg_codes.toml`
  with `mode = "ground"`.

## What FedEx's sandbox taught us

FedEx's public documentation doesn't spell out the dangerous goods request for a standalone UN3480, so the request in
`dg_detail` was found by probing the sandbox's validation (nothing was created while probing). What it accepts:

- `description.id` is the number without "UN" (`3480`), with `packingGroup` set to `DEFAULT` (UN3480 has none).
- `options` must contain `HAZARDOUS_MATERIALS`, and the container must not carry a `packingType`.
- One package per request, so a PO for 6 makes two shipments (one per box).
- The declaration is returned only when the request carries `dangerousGoodsShippersDeclarationDetail` with a
  `documentFormat`. Label and declaration both come back as `packageDocuments`, told apart by `contentType`.
- Rating dangerous goods only works when the request names one service (`serviceType`) and `YOUR_PACKAGING`; without
  them FedEx answers 400, 500 or 503. `quote_shipment` therefore asks once per service and box, retries FedEx's occasional
  5xx, and lists any service it couldn't quote. The quotes include the dangerous goods charges (about twice the base rate
  for these boxes). Ground rejects the DANGEROUS_GOODS service.
- The ship date is set when the person chats (today), or a later day if asked, and is never a day that has passed.

The sandbox declaration reads `UN 3480, Lithium ion batteries, 9, 1 Fibreboard box X 8.165 KG, 965`, cargo aircraft only,
with the emergency number from `data/shipper.toml`, the customer as signatory (see below), and "TEST LABEL - DO NOT SHIP".

## Before shipping for real

- Sandbox acceptance is not production acceptance. Have someone who ships dangerous goods read a declaration and label
  from the sandbox, and try production (set the fedex step's environment to `production`) for one real box before relying on it. Your FedEx
  account must be authorized for dangerous goods.
- "Pkg Group A" in Ship Manager is not sent: FedEx takes `DEFAULT`. The declaration shows no IATA section (IA or IB), so
  check that the printed declaration matches what Ship Manager prints for the same entry.
- The weight on each box is the declared one in `dg_codes.toml`. The box on the scale must match it.
- The customer signs the declaration, not us: the signatory is the contact on the PO, with their town. Declarations don't
  need a signatory title, but FedEx's API rejects one without (`SIGNATORYTITLE.REQUIRED`), so the code always prints
  "Associate" (`SIGNATORY_TITLE` in `functions/shipping.py`). The assistant never asks for a title and never picks one. The offeror printed on it is still our company. Have whoever owns your dangerous goods program confirm
  that a customer-signed declaration meets your carrier's and the regulations' requirements, since the signature normally
  certifies the offeror's packing and classification.
- The declaration's signature, place and date are for the signatory to complete on paper.
- FedEx lays out the "Nature and Quantity of Dangerous Goods" block itself, in three lines (`UN 3480, Lithium ion batteries , 9,`
  then `1 Fibreboard box X 8.165 KG`, then `965`). Nothing we send has a line break, and changing the fields we send does
  not change the layout, so it can't be set to one line from here.
