# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""
Tools that turn a purchase order into FedEx dangerous goods labels.

The model reads the PO and fills in the recipient. Everything regulated comes from code and data: the
Dangerous Goods entries are in data/dg_codes.toml, the packing is plain arithmetic, FedEx validates the
declaration before anything is created, and creating labels asks the person first (`ask_user`, enforced
here, not left to the prompt).

The draft is held in this module, which Modulus loads once per file, so each tool sees the earlier ones' work.
"""
import base64
import datetime
import gzip
import hashlib
import json
import os
import re
import secrets
import time
import tomllib
import urllib.error
import urllib.request
from pathlib import Path
from typing import Annotated, Any

from modulus.core.documents import read_document as document_text
from modulus.core.resources.human import ask_user
from modulus.core.resources.tool import function
from modulus.core.secrets import get_secret

UPLOADS = Path(".modulus") / "uploads"
OUTPUTS = Path(".modulus") / "outputs"
HOSTS = {"sandbox": "https://apis-sandbox.fedex.com", "production": "https://apis.fedex.com"}
DEFAULT_SERVICE = "FEDEX_EXPRESS_SAVER"
# Services quoted for comparison. Ground needs Hazardous Materials entries from Ship Manager, which aren't loaded yet
QUOTE_SERVICES = ["FEDEX_EXPRESS_SAVER", "FEDEX_2_DAY", "STANDARD_OVERNIGHT", "PRIORITY_OVERNIGHT"]
BOX = {"length": 12, "width": 12, "height": 12, "units": "IN"}
LB_PER_KG = 2.2046226
# Declarations don't need a signatory title, but FedEx's API rejects one without (SIGNATORYTITLE.REQUIRED) and POs rarely
# give one. It is set here, never asked for and never chosen by the model, which once copied "Salesperson" off a PO.
SIGNATORY_TITLE = "Associate"
# The pickup is booked after the labels (schedule_pickup), not assumed to be a standing one on the account
PICKUP_TYPE = "CONTACT_FEDEX_TO_SCHEDULE"
DEFAULT_CLOSE = datetime.time(17, 0)

# Drafts by id: what was prepared, and the hash of the request FedEx last accepted for it
drafts: dict[str, dict[str, Any]] = {}
_token: dict[str, Any] = {"value": None, "expires": 0.0, "env": None}


# ----------------------------
# Data and settings
# ----------------------------

def _load(path: str) -> dict[str, Any]:
    file = Path(path)
    if not file.exists():
        raise ValueError(NO_PROFILE if path == SHIPPER_FILE else f"{path} is missing.")
    with file.open("rb") as f:
        return tomllib.load(f)


# The ship-from profile is set up in the chat on first use: the person tells the bot, which saves it here
SHIPPER_FILE = "data/shipper.toml"
NO_PROFILE = ("The ship-from profile isn't set up yet. Call shipper_status, ask the person for the details it lists "
              "(never invent any), then save them with save_shipper. Don't call this tool again until that is done.")
PROFILE_FIELDS = {"shipper": ["name", "phone", "street1", "city", "state", "postal", "country"], "declaration": ["emergency_phone"]}


def profile_problems(config: dict[str, Any]) -> list[str]:
    return [f"{k}" for part, keys in PROFILE_FIELDS.items() for k in keys if not str(config.get(part, {}).get(k, "")).strip()]


def shipper_config() -> dict[str, Any]:
    config = _load(SHIPPER_FILE)
    missing = profile_problems(config)
    if missing:
        raise ValueError(f"{NO_PROFILE} Still missing: {', '.join(missing)}.")
    return config


def dg_codes(mode: str = "air") -> dict[str, dict[str, Any]]:
    return {k: v for k, v in _load("data/dg_codes.toml").items() if v.get("mode", "air") == mode}


def environment() -> str:
    """sandbox unless FEDEX_ENV says production: real shipments are never made by accident."""
    env = os.environ.get("FEDEX_ENV", "sandbox").strip().lower()
    if env not in HOSTS:
        raise ValueError(f"FEDEX_ENV must be sandbox or production, not {env!r}")
    return env


def secret(name: str) -> str:
    """
    A credential: the environment (where the flow's fedex step puts what you entered in `modulus config`), else the
    project's secret store under that name, else ~/.secrets/<name in lower case>.
    """
    value = os.environ.get(name) or get_secret(name)
    if not value:
        file = Path.home() / ".secrets" / name.lower()
        value = file.read_text().strip() if file.is_file() else ""
    if not value:
        raise ValueError(f"{name} isn't set: enter it in the flow's fedex step (modulus config), or put it in the environment "
                         f"or in ~/.secrets/{name.lower()}")
    return value


def credential(name: str) -> str:
    """
    A FedEx credential for the environment in use: FEDEX_<NAME> in the sandbox, FEDEX_PRODUCTION_<NAME> in production.
    The two sets are separate on purpose, so flipping FEDEX_ENV can never send test keys to production or the reverse.
    """
    return secret(("FEDEX_PRODUCTION_" if environment() == "production" else "FEDEX_") + name)


# ----------------------------
# FedEx
# ----------------------------

def _unzipped(raw: bytes) -> bytes:
    """FedEx compresses its answers, errors included, whether or not it was asked to."""
    return gzip.decompress(raw) if raw[:2] == b"\x1f\x8b" else raw


def http_json(url: str, payload: dict[str, Any] | None, headers: dict[str, str], form: bool = False,
              method: str = "POST") -> dict[str, Any]:
    """POST to FedEx and read the JSON answer. Tests replace this. Errors say what FedEx said, never what was sent."""
    if form:
        data = "&".join(f"{k}={urllib.request.quote(v, safe='')}" for k, v in (payload or {}).items()).encode()
    else:
        data = json.dumps(payload).encode()
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return json.loads(_unzipped(response.read()) or b"{}")
    except urllib.error.HTTPError as e:
        body = _unzipped(e.read()).decode("utf-8", "replace")
        try:
            errors = json.loads(body).get("errors") or []
            detail = "; ".join(f"{x.get('code', '')}: {x.get('message', '')}".strip(": ") for x in errors) or body[:300]
        except ValueError:
            detail = body[:300]
        raise ValueError(f"FedEx answered HTTP {e.code}: {detail}") from None
    except urllib.error.URLError as e:
        raise ValueError(f"Could not reach FedEx: {e.reason}") from None


def host(env: str) -> str:
    # FEDEX_BASE_URL points the sandbox at a stand-in server for trying the flow without FedEx; production ignores it
    return os.environ.get("FEDEX_BASE_URL", HOSTS[env]).rstrip("/") if env == "sandbox" else HOSTS[env]


def fedex(path: str, payload: dict[str, Any], retries: int = 0, method: str = "POST") -> dict[str, Any]:
    """
    Call FedEx. `retries` repeats a call FedEx answered with a 5xx, which its sandbox does now and then. Only calls that
    change nothing may retry: creating a shipment never does, because a repeat could ship a box twice.
    """
    env = environment()
    for attempt in range(retries + 1):
        try:
            if _token["env"] != env or time.time() > _token["expires"] - 60:
                answer = http_json(host(env) + "/oauth/token",
                                   {"grant_type": "client_credentials", "client_id": credential("API_KEY"),
                                    "client_secret": credential("SECRET_KEY")},
                                   {"Content-Type": "application/x-www-form-urlencoded"}, form=True)
                _token.update(value=answer["access_token"], expires=time.time() + float(answer.get("expires_in", 3600)), env=env)
            return http_json(host(env) + path, payload, {"Content-Type": "application/json",
                                                         "Authorization": f"Bearer {_token['value']}", "X-locale": "en_US"},
                             method=method)
        except ValueError as e:
            if attempt == retries or not str(e).startswith("FedEx answered HTTP 5"):
                raise
            time.sleep(2 * (attempt + 1))
    raise AssertionError("unreachable")


# ----------------------------
# Packing and the request
# ----------------------------

def pack(count: int, sizes: list[int]) -> list[int] | None:
    """The fewest boxes that hold exactly `count` batteries, largest first, or None if no mix does."""
    best: dict[int, list[int]] = {0: []}
    for n in range(1, count + 1):
        options = [best[n - s] + [s] for s in sizes if n - s in best]
        if options:
            best[n] = min(options, key=len)
    return sorted(best[count], reverse=True) if count in best else None


def ship_date(draft: dict[str, Any]) -> str:
    """The day the boxes ship: the day of the chat unless a later day was asked for. Never a day that has passed."""
    today = datetime.date.today()
    asked = draft.get("ship_date")
    return max(datetime.date.fromisoformat(asked), today).isoformat() if asked else today.isoformat()


def _address(name: dict[str, str]) -> dict[str, Any]:
    lines = [x for x in (name.get("street1"), name.get("street2")) if x]
    return {"streetLines": lines, "city": name["city"], "stateOrProvinceCode": name["state"],
            "postalCode": name["postal"], "countryCode": name["country"]}


def _contact(who: dict[str, str]) -> dict[str, str]:
    contact = {"personName": who["name"], "phoneNumber": who["phone"]}
    if who.get("company"):
        contact["companyName"] = who["company"]
    return contact


def signatory(recipient: dict[str, str]) -> dict[str, str]:
    """The declaration is signed by the customer on the PO, not by us: their contact and their town."""
    return {"contactName": recipient["name"], "title": SIGNATORY_TITLE, "place": f"{recipient['city']}, {recipient['state']}"}


def dg_detail(entry: dict[str, Any], shipper: dict[str, Any], declaration: dict[str, Any], recipient: dict[str, str]) -> dict[str, Any]:
    """
    The dangerous goods block of one package. FedEx's public documentation doesn't spell this schema out
    (it points to its DG Ready tools), so these field names are the best known ones and FedEx's own
    validation, which runs before any label, is the authority: if it rejects them, fix them here.
    """
    return {
        "offeror": shipper.get("company") or shipper["name"],
        "accessibility": "INACCESSIBLE" if entry["cargo_aircraft_only"] else "ACCESSIBLE",
        # FedEx's sandbox: "when hazardous commodities are supplied the option type must contain HAZARDOUS_MATERIALS"
        "options": ["HAZARDOUS_MATERIALS"],
        "emergencyContactNumber": declaration["emergency_phone"],
        "signatory": signatory(recipient),
        "containers": [{
            "packaging": {"count": 1, "units": "BOX"},
            "numberOfContainers": 1,
            "containerType": entry["packaging"],
            "hazardousCommodities": [{
                "description": {
                    # Found by probing the sandbox: the number without "UN", and DEFAULT for goods with no packing group
                    "id": entry["un_number"].removeprefix("UN"), "packingGroup": "DEFAULT", "sequenceNumber": 1, "packingInstructions": entry["packing_instruction"],
                    "properShippingName": entry["proper_shipping_name"], "hazardClass": entry["hazard_class"],
                    "packingDetails": {"cargoAircraftOnly": entry["cargo_aircraft_only"],
                                       "packingInstructions": entry["packing_instruction"]},
                },
                "quantity": {"amount": entry["net_kg"], "units": "KG", "quantityType": "NET"},
            }],
        }],
    }


def ship_request(draft: dict[str, Any], account: str, code: str, with_documents: bool = True) -> dict[str, Any]:
    """The request for one box. FedEx's sandbox takes exactly one package per request for these dangerous goods."""
    config = shipper_config()
    shipper, declaration = config["shipper"], config["declaration"]
    entry = dg_codes()[code]
    package = {
        "weight": {"units": "LB", "value": round(entry["gross_kg"] * LB_PER_KG, 1)},
        "dimensions": BOX,
        "packageSpecialServices": {"specialServiceTypes": ["DANGEROUS_GOODS"],
                                   "dangerousGoodsDetail": dg_detail(entry, shipper, declaration, draft["recipient"])},
    }
    requested: dict[str, Any] = {
        "shipper": {"contact": _contact(shipper), "address": _address(shipper)},
        "recipients": [{"contact": _contact(draft["recipient"]), "address": _address(draft["recipient"])}],
        "shipDatestamp": ship_date(draft),
        "serviceType": draft["service"], "packagingType": "YOUR_PACKAGING", "pickupType": PICKUP_TYPE,
        "shippingChargesPayment": {"paymentType": "SENDER"},
        "labelSpecification": {"imageType": "PDF", "labelStockType": config.get("label", {}).get("stock", "PAPER_85X11_TOP_HALF_LABEL")},
        "requestedPackageLineItems": [package],
    }
    if with_documents:
        # FedEx refuses the declaration without its own format block ("Invalid image type" for it otherwise)
        requested["shippingDocumentSpecification"] = {
            "shippingDocumentTypes": ["DANGEROUS_GOODS_SHIPPERS_DECLARATION"],
            "dangerousGoodsShippersDeclarationDetail": {"documentFormat": {"docType": "PDF", "stockType": "PAPER_LETTER"}}}
    return {"labelResponseOptions": "LABEL", "accountNumber": {"value": account}, "requestedShipment": requested}


def ship_requests(draft: dict[str, Any], account: str, with_documents: bool = True) -> list[dict[str, Any]]:
    return [ship_request(draft, account, code, with_documents) for code in draft["codes"]]


def digest(requests: list[dict[str, Any]]) -> str:
    return hashlib.sha256(json.dumps(requests, sort_keys=True).encode()).hexdigest()


def _draft(draft_id: str) -> dict[str, Any]:
    if draft_id not in drafts:
        raise ValueError(f"There's no draft {draft_id!r}: call prepare_shipment first")
    return drafts[draft_id]


# ----------------------------
# Tools
# ----------------------------

@function("Say whether the ship-from profile (our address, 24-hour emergency number) is set up, and what is missing", read_only=True)
def shipper_status() -> str:
    file = Path(SHIPPER_FILE)
    config = tomllib.loads(file.read_text()) if file.exists() else {}
    missing = profile_problems(config)
    if not missing:
        s, d = config["shipper"], config["declaration"]
        line = ", ".join(x for x in (s.get("company"), s["name"], s["street1"], s.get("street2"), f"{s['city']}, {s['state']} {s['postal']}",
                                     s["country"], f"phone {s['phone']}") if x)
        return f"The ship-from profile is set up: {line}. Emergency number {d['emergency_phone']}."
    names = {"name": "a contact name for the shipping desk", "phone": "a phone number", "street1": "the street address",
             "city": "city", "state": "state code", "postal": "postal code", "country": "two-letter country code",
             "emergency_phone": "the 24-hour emergency phone number printed on the declaration"}
    return ("The ship-from profile is not set up. Ask the person for these, in one message, and never invent any of them: "
            + "; ".join(names[m] for m in missing) + ". Also ask for the company name. "
            "When she has told you, call save_shipper. (The customer signs each declaration, so don't ask for a signatory.)")


@function("Save the ship-from profile after the person has told you the details. Shows her the details and asks her to approve first")
def save_shipper(
    name: Annotated[str, "Contact name for the shipping desk"],
    phone: Annotated[str, "Shipping desk phone number"],
    street1: Annotated[str, "Street address, first line"],
    city: Annotated[str, "City"],
    state: Annotated[str, "State or province code, e.g. TN"],
    postal: Annotated[str, "Postal code"],
    emergency_phone: Annotated[str, "24-hour emergency response phone number"],
    company: Annotated[str, "Company name"] = "",
    street2: Annotated[str, "Street address, second line"] = "",
    country: Annotated[str, "Two-letter country code"] = "US",
) -> str:
    values = {"name": name, "phone": phone, "street1": street1, "city": city, "state": state, "postal": postal,
              "country": country.upper().strip()}
    blank = [k for k, v in values.items() if not v.strip()] + ([] if emergency_phone.strip() else ["emergency_phone"])
    if blank:
        raise ValueError(f"Missing {', '.join(blank)}: ask the person, don't guess")
    if len(values["country"]) != 2:
        raise ValueError("The country must be a two-letter code such as US")
    values.update(company=company.strip(), street2=street2.strip())
    summary = ", ".join(x for x in (values["company"], values["name"], values["street1"], values["street2"],
                                    f"{city}, {state} {postal}", values["country"], f"phone {phone}") if x)
    replacing = " This replaces the saved profile." if Path(SHIPPER_FILE).exists() else ""
    answer = ask_user(f"Save this as the ship-from profile for every label?{replacing}\n\n{summary}\nEmergency number on the declaration: "
                      f"{emergency_phone}", ["approve", "reject"])
    if answer != "approve":
        return f"Nothing was saved. She answered: {answer}"
    existing = tomllib.loads(Path(SHIPPER_FILE).read_text()) if Path(SHIPPER_FILE).exists() else {}
    stock = existing.get("label", {}).get("stock", "PAPER_85X11_TOP_HALF_LABEL")
    # TOML basic strings take JSON's escapes, so json.dumps quotes any value safely
    text = ("# Written by the shipping bot on first use. Edit it by hand or tell the bot new details.\n[shipper]\n"
            + "".join(f"{k} = {json.dumps(v.strip())}\n" for k, v in values.items() if v)
            + f"\n[declaration]\nemergency_phone = {json.dumps(emergency_phone.strip())}\n"
            + f"\n[label]\nstock = {json.dumps(stock)}\n")
    tomllib.loads(text)   # never write a file the next call can't read
    file = Path(SHIPPER_FILE)
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(text)
    return "Saved the ship-from profile. Carry on with the shipment."


@function("Read a purchase order PDF that was attached to the chat, and return its text", read_only=True)
def read_po(path: Annotated[str, "The path from the '[Attached file: ...]' line of the message"]) -> str:
    # Only files dropped on the chat page: a PO's own text must not be able to point this at anything else
    target = Path(path).resolve()
    if not target.is_relative_to((Path.cwd() / UPLOADS).resolve()):
        raise ValueError("Only files attached to the chat can be read here")
    text = document_text(target)
    return f"{target.name}:\n\n{text[:30000]}"


@function("Choose the Dangerous Goods entries a number of lithium ion batteries ships under", read_only=True)
def plan_packages(batteries: Annotated[int, "How many batteries the customer ordered"]) -> str:
    if batteries < 1:
        raise ValueError("The battery count must be at least 1")
    codes = dg_codes()
    by_size = {int(v["batteries"]): k for k, v in codes.items()}
    chosen = pack(batteries, sorted(by_size))
    if chosen is None:
        sizes = ", ".join(str(s) for s in sorted(by_size))
        return (f"{batteries} batteries can't be packed exactly in boxes of {sizes}. Don't round the count: "
                "ask the person how to ship it (split it, or add the entry for another box size to data/dg_codes.toml).")
    lines = [f"{batteries} batteries ship in {len(chosen)} box(es):"]
    for size in chosen:
        e = codes[by_size[size]]
        lines.append(f"- {by_size[size]}: {size} batteries, {e['un_number']} {e['proper_shipping_name']}, class {e['hazard_class']}, "
                     f"PI {e['packing_instruction']}, {e['net_kg']} kg, cargo aircraft only: {'yes' if e['cargo_aircraft_only'] else 'no'}")
    return "\n".join(lines)


@function("Prepare a shipment: the recipient and how many batteries. Returns a draft id and what will be declared")
def prepare_shipment(
    batteries: Annotated[int, "How many batteries the customer ordered"],
    name: Annotated[str, "Recipient's contact person"],
    phone: Annotated[str, "Recipient's phone number, exactly as on the PO"],
    street1: Annotated[str, "Street address, first line"],
    city: Annotated[str, "City"],
    state: Annotated[str, "State or province code, e.g. TN"],
    postal: Annotated[str, "Postal code"],
    country: Annotated[str, "Two-letter country code, e.g. US"] = "US",
    company: Annotated[str, "Recipient's company"] = "",
    street2: Annotated[str, "Street address, second line"] = "",
    service: Annotated[str, "FedEx service type. Leave as the default unless the person asked for another"] = DEFAULT_SERVICE,
    ship_date: Annotated[str, "YYYY-MM-DD. Leave empty to ship today, the day of this chat"] = "",
) -> str:
    codes = dg_codes()
    by_size = {int(v["batteries"]): k for k, v in codes.items()}
    chosen = pack(batteries, sorted(by_size))
    if chosen is None:
        raise ValueError(f"{batteries} batteries can't be packed exactly: call plan_packages and ask the person")
    recipient = {"name": name, "phone": phone, "street1": street1, "street2": street2, "city": city, "state": state,
                 "postal": postal, "country": country.upper(), "company": company}
    missing = [k for k in ("name", "phone", "street1", "city", "state", "postal", "country") if not str(recipient[k]).strip()]
    if missing:
        raise ValueError(f"Missing {', '.join(missing)}: ask the person, don't guess")
    if service == "FEDEX_GROUND":
        raise ValueError("Ground needs Hazardous Materials entries from Ship Manager, which aren't loaded yet: use an air service")
    if ship_date:
        try:
            datetime.date.fromisoformat(ship_date)
        except ValueError:
            raise ValueError(f"ship_date must look like 2026-12-18, not {ship_date!r}") from None
    draft_id = secrets.token_hex(3)
    drafts[draft_id] = {"id": draft_id, "batteries": batteries, "codes": [by_size[s] for s in chosen], "recipient": recipient,
                        "service": service, "ship_date": ship_date or None, "accepted": None}
    return f"Draft {draft_id}: {describe(drafts[draft_id])}"


def describe(draft: dict[str, Any]) -> str:
    codes = dg_codes()
    r = draft["recipient"]
    boxes = "; ".join(f"{c} ({codes[c]['batteries']} batteries, {codes[c]['net_kg']} kg net, {codes[c]['un_number']}, "
                      f"class {codes[c]['hazard_class']}, PI {codes[c]['packing_instruction']}"
                      f"{', cargo aircraft only' if codes[c]['cargo_aircraft_only'] else ''})" for c in draft["codes"])
    to = ", ".join(x for x in (r["company"], r["name"], r["street1"], r["street2"], f"{r['city']}, {r['state']} {r['postal']}",
                               r["country"], f"phone {r['phone']}") if x)
    return (f"{draft['batteries']} batteries in {len(draft['codes'])} box(es) of 12x12x12 in: {boxes}. Ship to {to}. "
            f"Service {draft['service']}, ship date {ship_date(draft)}. "
            f"The declaration is signed by the customer: {r['name']}, {SIGNATORY_TITLE}, {r['city']}, {r['state']}.")


@function("Have FedEx check the dangerous goods declaration for a draft, without creating anything")
def validate_shipment(draft_id: Annotated[str, "The id prepare_shipment returned"]) -> str:
    draft = _draft(draft_id)
    requests = ship_requests(draft, credential("ACCOUNT_NUMBER"))
    alerts: list[str] = []
    for code, request in zip(draft["codes"], requests):
        answer = fedex("/ship/v1/shipments/packages/validate", request, retries=2)
        alerts += [f"{code}: {a.get('message', '')}" for a in (answer.get("output", {}).get("alerts") or [])
                   if a.get("alertType") != "NOTE"]
    draft["accepted"] = digest(requests)
    return (f"FedEx ({environment()}) accepted the declaration for draft {draft_id} ({len(requests)} shipment(s), one per box)."
            + (" Alerts: " + "; ".join(alerts) if alerts else ""))


@function("Ask FedEx what each air service would cost for a draft, dangerous goods charges included", read_only=True)
def quote_shipment(draft_id: Annotated[str, "The id prepare_shipment returned"]) -> str:
    draft = _draft(draft_id)
    account = credential("ACCOUNT_NUMBER")
    requests = ship_requests(draft, account, with_documents=False)
    rows, unquoted = [], []
    for service in QUOTE_SERVICES:
        total, currency, day, failure = 0.0, "USD", "", ""
        for request in requests:
            shipment = request["requestedShipment"]
            # One service per call: FedEx's rating of dangerous goods only answers when it is asked for a service by name.
            # The rates API takes one recipient and addresses only (no contacts), unlike the ship API.
            body = {"accountNumber": {"value": account},
                    "requestedShipment": {"shipDatestamp": shipment["shipDatestamp"], "serviceType": service,
                                          "shipper": {"address": shipment["shipper"]["address"]},
                                          "recipient": {"address": shipment["recipients"][0]["address"]},
                                          "packagingType": shipment["packagingType"], "pickupType": shipment["pickupType"],
                                          "rateRequestType": ["ACCOUNT"],
                                          "requestedPackageLineItems": shipment["requestedPackageLineItems"]}}
            try:
                answer = fedex("/rate/v1/rates/quotes", body, retries=2)
            except ValueError as e:
                failure = str(e)
                break
            detail = next((d for d in answer.get("output", {}).get("rateReplyDetails", []) if d.get("serviceType") == service), None)
            if detail is None:
                failure = "FedEx did not quote this service"
                break
            rated = (detail.get("ratedShipmentDetails") or [{}])[0]
            total += float(rated.get("totalNetCharge", 0) or 0)
            currency = rated.get("currency", currency)
            day = (detail.get("commit") or {}).get("dateDetail", {}).get("dayFormat", "") or day
        if failure:
            unquoted.append(f"- {service}: not quoted ({failure[:120]})")
        else:
            rows.append((total, service, currency, day))
    if not rows:
        return "FedEx returned no rates for this draft:\n" + "\n".join(unquoted)
    lines = [f"- {s}: {c:.2f} {cur} for all {len(requests)} box(es)" + (f", delivers {d[:10]}" if d else "") for c, s, cur, d in sorted(rows)]
    return (f"Rates ({environment()}, ship date {ship_date(draft)}, dangerous goods charges included):\n" + "\n".join(lines)
            + ("\n" + "\n".join(unquoted) if unquoted else "")
            + "\nGround isn't offered: FedEx rejects the dangerous goods service on ground, and the ground entries aren't loaded. "
              "Express Saver stays the default unless the person picks another service.")


@function("Create the FedEx labels and dangerous goods declaration for a validated draft. Asks the person to approve first")
def create_labels(draft_id: Annotated[str, "The id prepare_shipment returned"],
                  service: Annotated[str, "Only if the person chose another service; empty keeps the draft's"] = "") -> str:
    draft = _draft(draft_id)
    if service:
        if service == "FEDEX_GROUND":
            raise ValueError("Ground isn't available for these yet: use an air service")
        draft["service"], draft["accepted"] = service, None
    account = credential("ACCOUNT_NUMBER")
    requests = ship_requests(draft, account)
    # FedEx must have accepted exactly this declaration, so a changed draft can't skip validation
    if draft["accepted"] != digest(requests):
        raise ValueError("FedEx hasn't validated this draft as it is now: call validate_shipment first")
    env = environment()
    banner = ("SANDBOX: no real shipment will be made." if env == "sandbox"
              else "PRODUCTION: this creates real shipments and charges the FedEx account.")
    answer = ask_user(f"{banner}\n\nCreate FedEx labels and the dangerous goods declarations (one shipment per box)?\n\n{describe(draft)}",
                      ["approve", "reject"])
    if answer != "approve":
        return f"Nothing was created. She answered: {answer}"
    folder = OUTPUTS / draft_id
    folder.mkdir(parents=True, exist_ok=True)
    done: dict[int, dict[str, Any]] = draft.setdefault("done", {})
    for i, request in enumerate(requests):
        if i in done:   # made by an earlier try: never ship the same box twice
            continue
        try:
            result = fedex("/ship/v1/shipments", request)
        except ValueError as e:
            made = ", ".join(f"{draft['codes'][k]} tracking {v['tracking']}" for k, v in sorted(done.items())) or "none"
            _write_record(draft, folder, env)
            raise ValueError(f"Box {i + 1} ({draft['codes'][i]}) failed: {e}. Already created: {made}. "
                             "Calling create_labels again only makes the boxes still missing.") from None
        tracking, files = [], []
        for shipment in result.get("output", {}).get("transactionShipments") or []:
            for piece in shipment.get("pieceResponses", []):
                tracking.append(piece.get("trackingNumber", ""))
                for doc in piece.get("packageDocuments", []):
                    files.append(_save(folder, f"box{i + 1}", doc))
            for doc in shipment.get("shipmentDocuments", []):
                files.append(_save(folder, f"box{i + 1}", doc))
        done[i] = {"tracking": ", ".join(t for t in tracking if t) or "none returned", "files": files,
                   "numbers": [t for t in tracking if t]}
        _write_record(draft, folder, env)
    drafts.pop(draft_id, None)
    lines = [f"- box {i + 1} ({draft['codes'][i]}): tracking {done[i]['tracking']}" for i in sorted(done)]
    links = [f"- /_modulus/files/{f.relative_to(OUTPUTS).as_posix()}" for i in sorted(done) for f in done[i]["files"]]
    return (f"Created in {env}:\n" + "\n".join(lines) + ("\nFiles:\n" + "\n".join(links) if links else "\nFedEx returned no label files.")
            + f"\nNext: call schedule_pickup with draft id {draft_id} so she can book the FedEx pickup.")


# ----------------------------
# After the labels: pickup and cancel
# ----------------------------

RECORD = "shipment.json"


def _write_record(draft: dict[str, Any], folder: Path, env: str) -> None:
    """What was created for a draft, kept beside its labels so a later pickup or cancel finds it, even after a restart."""
    path = folder / RECORD
    old = json.loads(path.read_text()) if path.exists() else {}
    before = old.get("boxes", [])
    boxes = [{"code": draft["codes"][i], "numbers": v["numbers"], "tracking": v["tracking"],
              "pounds": round(dg_codes()[draft["codes"][i]]["gross_kg"] * LB_PER_KG, 1),
              "cancelled": before[i]["cancelled"] if i < len(before) else False}
             for i, v in sorted(draft["done"].items())]
    record = {"env": env, "service": draft["service"], "ship_date": ship_date(draft), "recipient": draft["recipient"],
              "boxes": boxes, "pickup": old.get("pickup")}
    path.write_text(json.dumps(record, indent=1))


def _record(draft_id: str) -> tuple[Path, dict[str, Any]]:
    # The id comes from the model, and names a folder: only what prepare_shipment makes is accepted
    if not re.fullmatch(r"[0-9a-f]{6}", draft_id or ""):
        raise ValueError(f"{draft_id!r} isn't a shipment id")
    path = OUTPUTS / draft_id / RECORD
    if not path.exists():
        raise ValueError(f"No labels were made for {draft_id}, so there is nothing to book or cancel. "
                         "This only handles shipments created here.")
    record = json.loads(path.read_text())
    if record["env"] != environment():
        raise ValueError(f"That shipment was made in {record['env']}, and this is {environment()}: FedEx wouldn't know it")
    return path, record


def _when(answer: str) -> datetime.datetime:
    try:
        return datetime.datetime.fromisoformat(answer.strip().replace(" ", "T")).replace(second=0, microsecond=0)
    except ValueError:
        raise ValueError(f"I couldn't read {answer!r} as a date and time. Ask again, and tell her it looks like 2026-12-21 14:30") from None


def _banner(env: str) -> str:
    return "SANDBOX: no real pickup." if env == "sandbox" else "PRODUCTION: this books a real FedEx pickup, which can carry a fee."


@function("Book the FedEx pickup for the boxes of a shipment whose labels were just created. Shows her a date and time picker")
def schedule_pickup(draft_id: Annotated[str, "The draft id create_labels reported"]) -> str:
    path, record = _record(draft_id)
    live = [b for b in record["boxes"] if not b["cancelled"]]
    if not live:
        raise ValueError("Every box of this shipment was cancelled, so there is nothing to pick up")
    if record.get("pickup") and not record["pickup"].get("cancelled"):
        p = record["pickup"]
        return f"A pickup is already booked: confirmation {p['code']}, ready {p['ready']}. Cancel the shipment to cancel it."
    config = shipper_config()
    where = config["shipper"]
    close = datetime.time.fromisoformat(config.get("pickup", {}).get("close_time", DEFAULT_CLOSE.isoformat()))
    pounds = round(sum(b["pounds"] for b in live), 1)
    now = datetime.datetime.now().replace(second=0, microsecond=0)
    answer = ask_user(
        f"{_banner(environment())}\n\nWhen will the {len(live)} box(es) of lithium ion batteries ({pounds} lb, dangerous goods) be "
        f"ready for FedEx at {where['street1']}, {where['city']}, {where['state']}? Pick a day and time, then Confirm. "
        f"(Typing instead: YYYY-MM-DD HH:MM, local time.)", ["skip"], kind="datetime")
    if answer.strip().lower() in ("skip", "no", "none", "cancel"):
        return "No pickup was booked. She chose to skip it."
    ready = _when(answer)
    if ready < now:
        raise ValueError(f"{ready:%Y-%m-%d %H:%M} has already passed. Ask her for a later time")
    if ready.date() < datetime.date.fromisoformat(record["ship_date"]):
        raise ValueError(f"The labels are dated {record['ship_date']}, so the pickup can't be earlier. Ask her for a later day")
    # FedEx wants the courier to have a window: the usual closing time, or two hours after the boxes are ready if that is later
    end = max(datetime.datetime.combine(ready.date(), close), ready + datetime.timedelta(hours=2))
    if end.date() != ready.date():
        raise ValueError("That is too late in the day for a pickup. Ask her for an earlier time")
    body = {"associatedAccountNumber": {"value": credential("ACCOUNT_NUMBER")},
            "originDetail": {"pickupLocation": {"contact": _contact(where), "address": _address(where)},
                             "readyDateTimestamp": f"{ready:%Y-%m-%dT%H:%M:%S}Z", "customerCloseTime": f"{end:%H:%M:%S}",
                             "packageLocation": "FRONT"},
            "carrierCode": "FDXE", "packageCount": len(live), "totalWeight": {"units": "LB", "value": pounds},
            "countryRelationships": "DOMESTIC"}
    # Never retried: a repeat after a timeout could book two couriers
    out = fedex("/pickup/v1/pickups", body).get("output", {})
    record["pickup"] = {"code": out.get("pickupConfirmationCode", ""), "location": out.get("location", ""),
                        "ready": f"{ready:%Y-%m-%d %H:%M}", "date": f"{ready:%Y-%m-%d}", "cancelled": False}
    path.write_text(json.dumps(record, indent=1))
    p = record["pickup"]
    return (f"Pickup booked in {environment()}: confirmation {p['code'] or 'none returned'}"
            + (f", FedEx location {p['location']}" if p["location"] else "")
            + f". Ready {p['ready']}, {len(live)} box(es), {pounds} lb. Keep the confirmation number.")


@function("Cancel the FedEx shipments created for a draft (and its pickup, if every box is cancelled). Asks the person to approve first")
def cancel_shipment(
    draft_id: Annotated[str, "The draft id create_labels reported"],
    tracking_number: Annotated[str, "Only to cancel a single box: its tracking number. Empty cancels every box"] = "",
) -> str:
    path, record = _record(draft_id)
    boxes = [b for b in record["boxes"] if not b["cancelled"]]
    if tracking_number:
        boxes = [b for b in boxes if tracking_number.strip() in b["numbers"]]
        if not boxes:
            raise ValueError(f"{tracking_number} isn't an open box of {draft_id}")
    if not boxes:
        return "Every box of this shipment is already cancelled."
    everything = len(boxes) == len([b for b in record["boxes"] if not b["cancelled"]])
    pickup = record.get("pickup") if everything and record.get("pickup") and not record["pickup"].get("cancelled") else None
    env = environment()
    lines = [f"- {b['code']}: tracking {b['tracking']}" for b in boxes]
    answer = ask_user(f"{'SANDBOX: nothing real is cancelled.' if env == 'sandbox' else 'PRODUCTION: this cancels real FedEx shipments.'}\n\n"
                      f"Cancel these shipments?\n" + "\n".join(lines)
                      + (f"\nThe pickup booked for {pickup['ready']} (confirmation {pickup['code']}) is cancelled too." if pickup else ""),
                      ["approve", "reject"])
    if answer != "approve":
        return f"Nothing was cancelled. She answered: {answer}"
    account, failed = credential("ACCOUNT_NUMBER"), []
    for box in boxes:
        if not box["numbers"]:   # nothing to give FedEx: never call a box cancelled that wasn't
            failed.append(f"{box['code']}: FedEx gave no tracking number, so cancel it in Ship Manager")
            continue
        for number in box["numbers"]:
            try:
                fedex("/ship/v1/shipments/cancel", {"accountNumber": {"value": account}, "trackingNumber": number,
                                                    "senderCountryCode": "US", "deletionControl": "DELETE_ALL_PACKAGES"}, method="PUT")
            except ValueError as e:
                failed.append(f"{number}: {e}")
                break
        else:
            box["cancelled"] = True
        path.write_text(json.dumps(record, indent=1))
    notes = []
    if pickup and not failed:
        try:
            fedex("/pickup/v1/pickups/cancel", {"associatedAccountNumber": {"value": account}, "pickupConfirmationCode": pickup["code"],
                                                "scheduledDate": pickup["date"], "location": pickup["location"], "carrierCode": "FDXE"},
                  method="PUT")
            pickup["cancelled"] = True
            path.write_text(json.dumps(record, indent=1))
            notes.append(f"The pickup (confirmation {pickup['code']}) is cancelled.")
        except ValueError as e:
            notes.append(f"The pickup (confirmation {pickup['code']}) is NOT cancelled: {e}. Cancel it with FedEx.")
    elif record.get("pickup") and not record["pickup"].get("cancelled"):
        notes.append(f"The pickup (confirmation {record['pickup']['code']}) is still booked for the remaining boxes.")
    done = [b for b in boxes if b["cancelled"]]
    text = f"Cancelled in {env}: " + (", ".join(f"{b['code']} ({b['tracking']})" for b in done) or "nothing") + "."
    if failed:
        text += " Failed: " + "; ".join(failed) + ". Calling cancel_shipment again retries only the boxes still open."
    return " ".join([text, *notes])


def _save(folder: Path, stem: str, doc: dict[str, Any]) -> Path:
    data = base64.b64decode(doc.get("encodedLabel") or "")
    # FedEx says docType PDF and puts what it is (LABEL, DANGEROUS_GOODS_SHIPPERS_DECLARATION) in contentType
    kind = "declaration" if "DANGEROUS" in str(doc.get("contentType", "")) + str(doc.get("docType", "")) else "label"
    name = re.sub(r"[^\w.-]", "_", f"{stem}-{kind}") + ".pdf"
    path = folder / name
    path.write_bytes(data)
    return path
