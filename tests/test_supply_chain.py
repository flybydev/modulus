# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

"""The hazmat shipping example (examples/supply-chain): packing, the FedEx request, approval and validation gates."""
import base64
import importlib.util
import shutil
from pathlib import Path

import pytest

from modulus.core.resources.human import NoOneToAsk, ask_kind, asking

EXAMPLE = Path(__file__).resolve().parent.parent / "examples" / "supply-chain"
SHIPPER = """
[shipper]
name = "Shipping Desk"
company = "Acme"
phone = "5555550100"
street1 = "1 Warehouse Way"
city = "Memphis"
state = "TN"
postal = "38118"
country = "US"

[declaration]
emergency_phone = "5555550199"
"""
RECIPIENT = dict(name="Sam Rivera", phone="5125550123", street1="100 Main St", city="Austin", state="TX", postal="78701",
                 company="Globex")


class FakeFedEx:
    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.methods: list[str] = []
        self.fail_cancel: set[str] = set()

    def __call__(self, url, payload, headers, form=False, method="POST"):
        self.calls.append((url, payload))
        self.methods.append(method)
        if url.endswith("/oauth/token"):
            return {"access_token": "t", "expires_in": 3600}
        if url.endswith("/shipments/cancel"):
            if payload["trackingNumber"] in self.fail_cancel:
                raise ValueError("FedEx answered HTTP 400: SHIPMENT.CANCEL.FAILED")
            return {"output": {"cancelledShipment": True}}
        if url.endswith("/pickups"):
            return {"output": {"pickupConfirmationCode": "PU123", "location": "LAXA"}}
        if url.endswith("/pickups/cancel"):
            return {"output": {"message": "cancelled"}}
        if url.endswith("/validate"):
            return {"output": {"alerts": []}}
        if url.endswith("/rates/quotes"):
            # FedEx answers a rating of dangerous goods only for the one service it was asked for
            price = {"FEDEX_EXPRESS_SAVER": 90.5, "FEDEX_2_DAY": 120.0, "STANDARD_OVERNIGHT": 300.0}
            service = payload["requestedShipment"].get("serviceType")
            if service not in price:
                raise ValueError("FedEx answered HTTP 400: SERVICE.PACKAGECOMBINATION.INVALID")
            return {"output": {"rateReplyDetails": [
                {"serviceType": service, "ratedShipmentDetails": [{"totalNetCharge": price[service], "currency": "USD"}]}]}}
        label = base64.b64encode(b"%PDF label").decode()
        # As FedEx's sandbox answers: both documents are package documents, told apart by contentType
        return {"output": {"transactionShipments": [{"pieceResponses": [
            {"trackingNumber": "111", "packageDocuments": [
                {"docType": "PDF", "contentType": "LABEL", "encodedLabel": label},
                {"docType": "PDF", "contentType": "DANGEROUS_GOODS_SHIPPERS_DECLARATION", "encodedLabel": label}]}]}]}}

    def paths(self):
        return [u.split(".com")[1] for u, _ in self.calls]

    def bodies(self, path):
        return [p for u, p in self.calls if u.endswith(path)]


@pytest.fixture
def shipping(tmp_path, monkeypatch):
    shutil.copytree(EXAMPLE / "data", tmp_path / "data")
    (tmp_path / "data" / "shipper.toml").write_text(SHIPPER)
    monkeypatch.chdir(tmp_path)
    for name in ("FEDEX_API_KEY", "FEDEX_SECRET_KEY", "FEDEX_ACCOUNT_NUMBER"):
        monkeypatch.setenv(name, "test-" + name.lower())
    monkeypatch.delenv("FEDEX_ENV", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))   # no real ~/.secrets
    spec = importlib.util.spec_from_file_location("supply_shipping", EXAMPLE / "functions" / "shipping.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.fake = FakeFedEx()
    monkeypatch.setattr(module, "http_json", module.fake)
    return module


def call(tool, **kwargs):
    return tool.fn(**kwargs) if hasattr(tool, "fn") else tool(**kwargs)


@pytest.mark.parametrize("count, boxes", [(2, [2]), (4, [4]), (6, [4, 2]), (8, [4, 4]), (10, [4, 4, 2]), (12, [4, 4, 4])])
def test_a_count_is_packed_into_the_fewest_boxes(shipping, count, boxes):
    assert shipping.pack(count, [2, 4]) == boxes


@pytest.mark.parametrize("count", [1, 3, 5, 7])
def test_a_count_no_box_mix_holds_is_not_rounded(shipping, count):
    assert shipping.pack(count, [2, 4]) is None
    with pytest.raises(ValueError, match="packed exactly"):
        call(shipping.prepare_shipment, batteries=count, **RECIPIENT)


def test_six_batteries_ship_as_a_two_and_a_four(shipping):
    text = call(shipping.prepare_shipment, batteries=6, **RECIPIENT)
    draft = next(iter(shipping.drafts.values()))
    assert draft["codes"] == ["LIO_BATT_4", "LIO_BATT_2"] and draft["service"] == "FEDEX_EXPRESS_SAVER"
    assert "UN3480" in text and "cargo aircraft only" in text


def test_each_box_is_its_own_request_declared_from_the_data_file(shipping):
    call(shipping.prepare_shipment, batteries=6, **RECIPIENT)
    draft = next(iter(shipping.drafts.values()))
    requests = shipping.ship_requests(draft, "ACCT")
    assert len(requests) == 2 and all(len(r["requestedShipment"]["requestedPackageLineItems"]) == 1 for r in requests)
    packages = [r["requestedShipment"]["requestedPackageLineItems"][0] for r in requests]
    assert [p["weight"]["value"] for p in packages] == [18.0, 10.0]
    assert all(p["dimensions"] == {"length": 12, "width": 12, "height": 12, "units": "IN"} for p in packages)
    detail = packages[0]["packageSpecialServices"]["dangerousGoodsDetail"]
    commodity = detail["containers"][0]["hazardousCommodities"][0]
    # What FedEx's sandbox accepted: the UN number without "UN", DEFAULT packing group, no packingType
    assert commodity["description"]["id"] == "3480" and commodity["description"]["packingGroup"] == "DEFAULT"
    assert "packingType" not in detail["containers"][0] and detail["options"] == ["HAZARDOUS_MATERIALS"]
    assert commodity["quantity"]["amount"] == 8.165
    assert requests[0]["requestedShipment"]["shippingDocumentSpecification"]["dangerousGoodsShippersDeclarationDetail"]
    assert commodity["description"]["packingDetails"]["cargoAircraftOnly"] is True and detail["accessibility"] == "INACCESSIBLE"


def test_the_ship_date_is_the_day_of_the_chat_unless_a_later_day_is_asked_for(shipping):
    import datetime
    today = datetime.date.today()
    call(shipping.prepare_shipment, batteries=2, **RECIPIENT)
    draft = next(iter(shipping.drafts.values()))
    assert shipping.ship_date(draft) == today.isoformat()
    assert shipping.ship_requests(draft, "A")[0]["requestedShipment"]["shipDatestamp"] == today.isoformat()
    later = (today + datetime.timedelta(days=3)).isoformat()
    call(shipping.prepare_shipment, batteries=2, ship_date=later, **RECIPIENT)
    assert shipping.ship_date(list(shipping.drafts.values())[-1]) == later
    # A date that has passed by the time it ships becomes today, so FedEx never gets a day gone by
    assert shipping.ship_date({"ship_date": "2020-01-01"}) == today.isoformat()
    with pytest.raises(ValueError, match="ship_date"):
        call(shipping.prepare_shipment, batteries=2, ship_date="12/18/2026", **RECIPIENT)


def test_missing_recipient_details_are_refused_not_guessed(shipping):
    with pytest.raises(ValueError, match="phone"):
        call(shipping.prepare_shipment, batteries=2, **{**RECIPIENT, "phone": " "})


def test_ground_is_not_offered_until_its_entries_are_loaded(shipping):
    with pytest.raises(ValueError, match="Ground"):
        call(shipping.prepare_shipment, batteries=2, service="FEDEX_GROUND", **RECIPIENT)


def test_labels_need_fedex_to_have_accepted_the_declaration_first(shipping):
    call(shipping.prepare_shipment, batteries=2, **RECIPIENT)
    draft_id = next(iter(shipping.drafts))
    with asking(lambda q, c: "approve"), pytest.raises(ValueError, match="validate_shipment first"):
        call(shipping.create_labels, draft_id=draft_id)
    assert not any(p.endswith("/ship/v1/shipments") for p in shipping.fake.paths())


def test_changing_a_validated_draft_requires_validating_again(shipping):
    call(shipping.prepare_shipment, batteries=2, **RECIPIENT)
    draft_id = next(iter(shipping.drafts))
    call(shipping.validate_shipment, draft_id=draft_id)
    shipping.drafts[draft_id]["recipient"]["city"] = "Dallas"
    with asking(lambda q, c: "approve"), pytest.raises(ValueError, match="validate_shipment first"):
        call(shipping.create_labels, draft_id=draft_id)


def test_nothing_is_created_when_she_rejects_or_cannot_be_asked(shipping):
    call(shipping.prepare_shipment, batteries=2, **RECIPIENT)
    draft_id = next(iter(shipping.drafts))
    call(shipping.validate_shipment, draft_id=draft_id)
    with asking(lambda q, c: "reject"):
        assert "Nothing was created" in call(shipping.create_labels, draft_id=draft_id)
    with pytest.raises(NoOneToAsk):
        call(shipping.create_labels, draft_id=draft_id)
    assert not any(p.endswith("/ship/v1/shipments") for p in shipping.fake.paths())


def test_an_approved_shipment_makes_one_shipment_per_box(shipping):
    call(shipping.prepare_shipment, batteries=6, **RECIPIENT)
    draft_id = next(iter(shipping.drafts))
    call(shipping.validate_shipment, draft_id=draft_id)
    asked = []
    with asking(lambda q, c: asked.append(q) or "approve"):
        result = call(shipping.create_labels, draft_id=draft_id)
    assert "SANDBOX" in asked[0] and "UN3480" in asked[0] and "Austin" in asked[0]
    assert result.count("tracking 111") == 2 and "/_modulus/files/" in result
    assert sum(p.endswith("/ship/v1/shipments") for p in shipping.fake.paths()) == 2
    saved = sorted((Path(".modulus/outputs") / draft_id).glob("*.pdf"))
    assert [f.name for f in saved] == ["box1-declaration.pdf", "box1-label.pdf", "box2-declaration.pdf", "box2-label.pdf"]
    assert all(f.read_bytes() == b"%PDF label" for f in saved)
    assert draft_id not in shipping.drafts


def test_a_failed_box_is_reported_and_a_retry_never_repeats_the_one_that_worked(shipping):
    call(shipping.prepare_shipment, batteries=6, **RECIPIENT)
    draft_id = next(iter(shipping.drafts))
    call(shipping.validate_shipment, draft_id=draft_id)
    real = shipping.fake
    created = []

    def flaky(url, payload, headers, form=False, method="POST"):
        if url.endswith("/ship/v1/shipments"):
            created.append(payload)
            if len(created) == 2:
                raise ValueError("FedEx answered HTTP 503: down")
        return real(url, payload, headers, form)

    shipping.http_json = flaky
    with asking(lambda q, c: "approve"), pytest.raises(ValueError, match=r"Box 2 .*Already created: LIO_BATT_4 tracking 111"):
        call(shipping.create_labels, draft_id=draft_id)
    with asking(lambda q, c: "approve"):
        result = call(shipping.create_labels, draft_id=draft_id)
    assert len(created) == 3 and "box 1" in result and "box 2" in result


def test_production_is_never_the_default(shipping, monkeypatch):
    assert shipping.environment() == "sandbox"
    monkeypatch.setenv("FEDEX_ENV", "prod")
    with pytest.raises(ValueError, match="sandbox or production"):
        shipping.environment()
    monkeypatch.setenv("FEDEX_BASE_URL", "http://localhost:9")
    monkeypatch.setenv("FEDEX_ENV", "production")
    assert shipping.host("production") == "https://apis.fedex.com"


def test_quotes_list_services_cheapest_first(shipping):
    call(shipping.prepare_shipment, batteries=2, **RECIPIENT)
    text = call(shipping.quote_shipment, draft_id=next(iter(shipping.drafts)))
    assert "dangerous goods charges included" in text
    assert text.index("FEDEX_EXPRESS_SAVER: 90.50") < text.index("FEDEX_2_DAY: 120.00") < text.index("STANDARD_OVERNIGHT: 300.00")
    # A service FedEx won't quote is listed as such, not dropped, and doesn't spoil the others
    assert "PRIORITY_OVERNIGHT: not quoted" in text and "Ground isn't offered" in text
    sent = [p for u, p in shipping.fake.calls if u.endswith("/rates/quotes")][0]["requestedShipment"]
    assert sent["shipDatestamp"] == shipping.ship_date({}) and "dangerousGoodsDetail" in str(sent["requestedPackageLineItems"])


def test_reads_are_retried_when_fedex_has_a_hiccup_but_creating_never_is(shipping, monkeypatch):
    monkeypatch.setattr(shipping.time, "sleep", lambda s: None)
    real = shipping.fake
    calls = {"rates": 0, "ship": 0}

    def hiccup(url, payload, headers, form=False, method="POST"):
        if url.endswith("/rates/quotes"):
            calls["rates"] += 1
            if calls["rates"] == 1:
                raise ValueError("FedEx answered HTTP 503: unavailable")
        if url.endswith("/ship/v1/shipments"):
            calls["ship"] += 1
            raise ValueError("FedEx answered HTTP 503: unavailable")
        return real(url, payload, headers, form)

    shipping.http_json = hiccup
    call(shipping.prepare_shipment, batteries=2, **RECIPIENT)
    draft_id = next(iter(shipping.drafts))
    assert "FEDEX_EXPRESS_SAVER" in call(shipping.quote_shipment, draft_id=draft_id)
    assert calls["rates"] == 5   # four services, one of them tried twice
    call(shipping.validate_shipment, draft_id=draft_id)
    with asking(lambda q, c: "approve"), pytest.raises(ValueError, match="Box 1"):
        call(shipping.create_labels, draft_id=draft_id)
    assert calls["ship"] == 1


def test_only_chat_uploads_can_be_read_as_a_po(shipping, tmp_path):
    outside = tmp_path / "secret.txt"
    outside.write_text("hunter2")
    with pytest.raises(ValueError, match="attached to the chat"):
        call(shipping.read_po, path=str(outside))
    with pytest.raises(ValueError, match="attached to the chat"):
        call(shipping.read_po, path=".modulus/uploads/../../secret.txt")


def test_credentials_come_from_the_secrets_folder_when_the_environment_has_none(shipping, monkeypatch, tmp_path):
    monkeypatch.delenv("FEDEX_API_KEY")
    monkeypatch.setenv("HOME", str(tmp_path))
    with pytest.raises(ValueError, match="~/.secrets/fedex_api_key"):
        shipping.secret("FEDEX_API_KEY")
    (tmp_path / ".secrets").mkdir()
    (tmp_path / ".secrets" / "fedex_api_key").write_text("abc\n")
    assert shipping.secret("FEDEX_API_KEY") == "abc"
    # The project's secret store comes before the home folder, and the environment before both
    from modulus.core.secrets import set_secret
    set_secret("FEDEX_API_KEY", "from-the-store")
    assert shipping.secret("FEDEX_API_KEY") == "from-the-store"
    monkeypatch.setenv("FEDEX_API_KEY", "from-the-environment")
    assert shipping.secret("FEDEX_API_KEY") == "from-the-environment"


def test_the_customer_signs_the_declaration_not_us(shipping):
    call(shipping.prepare_shipment, batteries=2, **RECIPIENT)
    draft = next(iter(shipping.drafts.values()))
    sig = shipping.ship_requests(draft, "A")[0]["requestedShipment"]["requestedPackageLineItems"][0][
        "packageSpecialServices"]["dangerousGoodsDetail"]["signatory"]
    # FedEx's API insists on a title, so it is always "Associate": never asked for and never taken from the PO
    assert sig == {"contactName": "Sam Rivera", "title": "Associate", "place": "Austin, TX"}
    assert "Acme" not in str(sig) and "signed by the customer: Sam Rivera, Associate" in shipping.describe(draft)


def test_without_a_profile_the_tools_say_how_to_set_it_up(shipping):
    Path("data/shipper.toml").unlink()
    text = call(shipping.shipper_status)
    assert "not set up" in text and "emergency" in text and "never invent" in text and "signatory, " not in text
    call(shipping.prepare_shipment, batteries=2, **RECIPIENT)
    draft_id = next(iter(shipping.drafts))
    for tool in (shipping.validate_shipment, shipping.quote_shipment):
        with pytest.raises(ValueError, match="shipper_status"):
            call(tool, draft_id=draft_id)


def test_a_half_filled_profile_lists_what_is_missing(shipping):
    Path("data/shipper.toml").write_text('[shipper]\nname = "Desk"\n')
    text = call(shipping.shipper_status)
    assert "phone number" in text and "emergency" in text and "a contact name" not in text


PROFILE = dict(name="Dana Cole", phone="5125550100", street1="9 Dock Rd", city="Austin", state="TX", postal="78701",
               emergency_phone="8005550199", company='Flyby "Robotics" Inc.')


def test_the_profile_is_saved_from_the_chat_after_she_approves_it(shipping):
    Path("data/shipper.toml").unlink()
    asked = []
    with asking(lambda q, c: asked.append((q, c)) or "approve"):
        assert "Saved" in call(shipping.save_shipper, **PROFILE)
    assert "9 Dock Rd" in asked[0][0] and "8005550199" in asked[0][0] and asked[0][1] == ["approve", "reject"]
    saved = shipping.tomllib.loads(Path("data/shipper.toml").read_text())
    # Quotes in a company name must survive, and there is no signatory: the customer signs
    assert saved["shipper"]["company"] == 'Flyby "Robotics" Inc.' and saved["shipper"]["country"] == "US"
    assert saved["declaration"] == {"emergency_phone": "8005550199"}
    assert "set up" in call(shipping.shipper_status)
    # and the shipment it was missing for now builds
    call(shipping.prepare_shipment, batteries=2, **RECIPIENT)
    request = shipping.ship_requests(next(iter(shipping.drafts.values())), "A")[0]
    assert request["requestedShipment"]["shipper"]["address"]["city"] == "Austin"


def test_nothing_is_saved_when_she_rejects_or_cannot_be_asked(shipping):
    Path("data/shipper.toml").unlink()
    with asking(lambda q, c: "reject"):
        assert "Nothing was saved" in call(shipping.save_shipper, **PROFILE)
    with pytest.raises(NoOneToAsk):
        call(shipping.save_shipper, **PROFILE)
    assert not Path("data/shipper.toml").exists()


def test_a_profile_is_never_saved_with_values_the_model_left_blank(shipping):
    Path("data/shipper.toml").unlink()
    with asking(lambda q, c: "approve"):
        with pytest.raises(ValueError, match="emergency_phone"):
            call(shipping.save_shipper, **{**PROFILE, "emergency_phone": " "})
        with pytest.raises(ValueError, match="two-letter"):
            call(shipping.save_shipper, **PROFILE, country="USA")
    assert not Path("data/shipper.toml").exists()


def test_saving_again_keeps_the_label_stock_and_says_it_replaces(shipping):
    Path("data/shipper.toml").write_text(SHIPPER + '\n[label]\nstock = "STOCK_4X6"\n')
    asked = []
    with asking(lambda q, c: asked.append(q) or "approve"):
        call(shipping.save_shipper, **PROFILE)
    assert "replaces" in asked[0]
    assert shipping.tomllib.loads(Path("data/shipper.toml").read_text())["label"]["stock"] == "STOCK_4X6"


def test_each_environment_has_its_own_credentials_and_production_never_borrows_the_sandbox_ones(shipping, monkeypatch):
    assert shipping.credential("API_KEY") == "test-fedex_api_key"
    monkeypatch.setenv("FEDEX_ENV", "production")
    with pytest.raises(ValueError, match="FEDEX_PRODUCTION_API_KEY"):
        shipping.credential("API_KEY")
    monkeypatch.setenv("FEDEX_PRODUCTION_API_KEY", "live-key")
    assert shipping.credential("API_KEY") == "live-key"


def made(shipping, batteries=6):
    """Labels created for a draft, as create_labels leaves them. Returns the draft id."""
    call(shipping.prepare_shipment, batteries=batteries, **RECIPIENT)
    draft_id = next(iter(shipping.drafts))
    call(shipping.validate_shipment, draft_id=draft_id)
    with asking(lambda q, c: "approve"):
        text = call(shipping.create_labels, draft_id=draft_id)
    assert f"schedule_pickup with draft id {draft_id}" in text
    return draft_id


def test_labels_ask_fedex_to_be_contacted_for_the_pickup(shipping):
    call(shipping.prepare_shipment, batteries=2, **RECIPIENT)
    draft = next(iter(shipping.drafts.values()))
    assert shipping.ship_requests(draft, "A")[0]["requestedShipment"]["pickupType"] == "CONTACT_FEDEX_TO_SCHEDULE"


def tomorrow_at(hour):
    import datetime
    return (datetime.datetime.now() + datetime.timedelta(days=1)).replace(hour=hour, minute=0, second=0, microsecond=0)


def test_a_pickup_is_booked_from_the_time_she_picks(shipping):
    draft_id = made(shipping)
    asked = []

    def picker(question, choices):
        asked.append((question, choices, ask_kind()))
        return tomorrow_at(14).strftime("%Y-%m-%dT%H:%M")

    with asking(picker):
        text = call(shipping.schedule_pickup, draft_id=draft_id)
    # A date and time picker, with a way to skip, that says what it is for
    assert asked[0][1] == ["skip"] and asked[0][2] == "datetime" and "2 box(es)" in asked[0][0] and "SANDBOX" in asked[0][0]
    body = shipping.fake.bodies("/pickup/v1/pickups")[0]
    origin = body["originDetail"]
    assert origin["readyDateTimestamp"].startswith(tomorrow_at(14).strftime("%Y-%m-%dT14:00:00"))
    assert origin["customerCloseTime"] == "17:00:00" and origin["pickupLocation"]["address"]["city"] == "Memphis"
    assert body["packageCount"] == 2 and body["totalWeight"] == {"units": "LB", "value": 28.0} and body["carrierCode"] == "FDXE"
    assert "PU123" in text
    # Booked once: asking again doesn't book a second courier
    with asking(picker):
        assert "already booked" in call(shipping.schedule_pickup, draft_id=draft_id)
    assert len(shipping.fake.bodies("/pickup/v1/pickups")) == 1


def test_skipping_the_picker_books_nothing(shipping):
    draft_id = made(shipping)
    with asking(lambda q, c: "skip"):
        assert "No pickup was booked" in call(shipping.schedule_pickup, draft_id=draft_id)
    assert not shipping.fake.bodies("/pickup/v1/pickups")


def test_a_pickup_time_that_cannot_work_is_refused_before_fedex_hears_of_it(shipping):
    import datetime
    draft_id = made(shipping)
    past = (datetime.datetime.now() - datetime.timedelta(hours=3)).strftime("%Y-%m-%d %H:%M")
    for answer, match in ((past, "passed"), ("next tuesday", "couldn't read"),
                          (tomorrow_at(23).replace(minute=30).strftime("%Y-%m-%dT%H:%M"), "too late")):
        with asking(lambda q, c, a=answer: a), pytest.raises(ValueError, match=match):
            call(shipping.schedule_pickup, draft_id=draft_id)
    assert not shipping.fake.bodies("/pickup/v1/pickups")
    with pytest.raises(NoOneToAsk):
        call(shipping.schedule_pickup, draft_id=draft_id)


def test_a_late_pickup_gets_a_two_hour_window(shipping):
    draft_id = made(shipping)
    with asking(lambda q, c: tomorrow_at(16).strftime("%Y-%m-%dT%H:%M")):
        call(shipping.schedule_pickup, draft_id=draft_id)
    assert shipping.fake.bodies("/pickup/v1/pickups")[0]["originDetail"]["customerCloseTime"] == "18:00:00"


def test_pickup_and_cancel_only_know_shipments_made_here(shipping):
    for tool in (shipping.schedule_pickup, shipping.cancel_shipment):
        with pytest.raises(ValueError, match="isn't a shipment id"):
            call(tool, draft_id="../../etc")
        with pytest.raises(ValueError, match="nothing to book or cancel"):
            call(tool, draft_id="abcdef")


def test_cancelling_needs_her_approval_and_cancels_every_box_and_the_pickup(shipping):
    draft_id = made(shipping)
    with asking(lambda q, c: tomorrow_at(14).strftime("%Y-%m-%dT%H:%M")):
        call(shipping.schedule_pickup, draft_id=draft_id)
    with asking(lambda q, c: "reject"):
        assert "Nothing was cancelled" in call(shipping.cancel_shipment, draft_id=draft_id)
    with pytest.raises(NoOneToAsk):
        call(shipping.cancel_shipment, draft_id=draft_id)
    assert not shipping.fake.bodies("/ship/v1/shipments/cancel")
    asked = []
    with asking(lambda q, c: asked.append(q) or "approve"):
        text = call(shipping.cancel_shipment, draft_id=draft_id)
    assert "SANDBOX" in asked[0] and "pickup" in asked[0] and "cancelled" in text.lower()
    cancels = shipping.fake.bodies("/ship/v1/shipments/cancel")
    assert [c["trackingNumber"] for c in cancels] == ["111", "111"] and cancels[0]["accountNumber"]["value"] == "test-fedex_account_number"
    pickup = shipping.fake.bodies("/pickup/v1/pickups/cancel")[0]
    assert pickup["pickupConfirmationCode"] == "PU123" and pickup["location"] == "LAXA"
    assert [m for u, m in zip(shipping.fake.paths(), shipping.fake.methods) if "cancel" in u] == ["PUT", "PUT", "PUT"]
    # Done is done: nothing more to cancel, and no pickup for boxes that are gone
    with asking(lambda q, c: "approve"):
        assert "already cancelled" in call(shipping.cancel_shipment, draft_id=draft_id)
        with pytest.raises(ValueError, match="nothing to pick up"):
            call(shipping.schedule_pickup, draft_id=draft_id)


def test_cancelling_one_box_leaves_the_pickup_for_the_other(shipping, monkeypatch):
    draft_id = made(shipping)
    record = shipping.json.loads((Path(".modulus/outputs") / draft_id / "shipment.json").read_text())
    # Both boxes came back as tracking 111 in the fake: give them their own numbers
    for i, box in enumerate(record["boxes"]):
        box["numbers"], box["tracking"] = [f"90{i}"], f"90{i}"
    (Path(".modulus/outputs") / draft_id / "shipment.json").write_text(shipping.json.dumps(record))
    with asking(lambda q, c: tomorrow_at(14).strftime("%Y-%m-%dT%H:%M")):
        call(shipping.schedule_pickup, draft_id=draft_id)
    with asking(lambda q, c: "approve"):
        text = call(shipping.cancel_shipment, draft_id=draft_id, tracking_number="900")
        assert "still booked" in text
        with pytest.raises(ValueError, match="isn't an open box"):
            call(shipping.cancel_shipment, draft_id=draft_id, tracking_number="900")
    assert [c["trackingNumber"] for c in shipping.fake.bodies("/ship/v1/shipments/cancel")] == ["900"]
    assert not shipping.fake.bodies("/pickup/v1/pickups/cancel")


def test_a_box_fedex_would_not_cancel_is_reported_and_retried_alone(shipping):
    draft_id = made(shipping)
    record_path = Path(".modulus/outputs") / draft_id / "shipment.json"
    record = shipping.json.loads(record_path.read_text())
    for i, box in enumerate(record["boxes"]):
        box["numbers"], box["tracking"] = [f"90{i}"], f"90{i}"
    record_path.write_text(shipping.json.dumps(record))
    shipping.fake.fail_cancel = {"901"}
    with asking(lambda q, c: "approve"):
        text = call(shipping.cancel_shipment, draft_id=draft_id)
        assert "Failed" in text and "901" in text and "900" in text.split("Failed")[0]
        shipping.fake.fail_cancel = set()
        call(shipping.cancel_shipment, draft_id=draft_id)
    # The retry only touched the box still open
    assert [c["trackingNumber"] for c in shipping.fake.bodies("/ship/v1/shipments/cancel")] == ["900", "901", "901"]


def test_a_shipment_made_in_the_sandbox_cannot_be_booked_or_cancelled_in_production(shipping, monkeypatch):
    draft_id = made(shipping)
    monkeypatch.setenv("FEDEX_ENV", "production")
    with pytest.raises(ValueError, match="made in sandbox"):
        call(shipping.schedule_pickup, draft_id=draft_id)


FEDEX_ENV_NAMES = ("FEDEX_ENV", "FEDEX_API_KEY", "FEDEX_SECRET_KEY", "FEDEX_ACCOUNT_NUMBER", "FEDEX_PRODUCTION_API_KEY")


def forget_fedex_env(monkeypatch):
    """Start with none of the FedEx variables, and put things back as they were afterwards, whatever the step sets."""
    for name in FEDEX_ENV_NAMES:
        monkeypatch.setenv(name, "placeholder")
        monkeypatch.delenv(name)


def fedex_node():
    """The example's `fedex` step type and the context a flow step gives it."""
    from modulus.core.nodes import NodeContext, load_node_types
    types = load_node_types(EXAMPLE)
    assert not types.errors and types.get("fedex")
    return types.get("fedex"), NodeContext("ship", "fedex", "ship it", [("@input", "ship it")], {}, None, EXAMPLE, {}, input="ship it")


def test_the_fedex_step_sets_the_environment_and_credentials_and_passes_nothing_on(monkeypatch):
    forget_fedex_env(monkeypatch)
    step, ctx = fedex_node()
    import os
    # An unset step changes no credentials, and the environment is the sandbox unless production is chosen on purpose
    assert step.run("ship it", {}, ctx) == "" and os.environ["FEDEX_ENV"] == "sandbox" and "FEDEX_API_KEY" not in os.environ
    assert step.run("ship it", {"api_key": "k1", "secret_key": "s1", "account_number": "a1"}, ctx) == ""
    assert (os.environ["FEDEX_API_KEY"], os.environ["FEDEX_SECRET_KEY"], os.environ["FEDEX_ACCOUNT_NUMBER"]) == ("k1", "s1", "a1")
    # Production has names of its own, so the test keys above are never what production signs in with
    step.run("ship it", {"environment": "production", "api_key": "live"}, ctx)
    assert os.environ["FEDEX_ENV"] == "production" and os.environ["FEDEX_PRODUCTION_API_KEY"] == "live"
    assert os.environ["FEDEX_API_KEY"] == "k1"


def test_the_fedex_step_takes_its_keys_from_the_secret_store_and_the_agent_never_sees_them(tmp_path, monkeypatch):
    from modulus.core.models import FlowConfig, StepConfig
    from modulus.core.nodes import load_node_types
    from modulus.core.resources.agent import Agent
    from modulus.core.resources.flow import Flow
    from modulus.core.secrets import set_secret
    from tests.fakes import ScriptedLLM
    monkeypatch.chdir(tmp_path)
    forget_fedex_env(monkeypatch)
    set_secret("FEDEX_API_KEY", "key-from-the-store-123")
    llm = ScriptedLLM("done")
    flow = Flow(FlowConfig("ship", steps={
        "fedex": StepConfig("fedex", type="fedex", params={"api_key": "@secret:FEDEX_API_KEY"}, next=["shipping"]),
        "shipping": StepConfig("shipping", agent="shipping")}),
        {"shipping": Agent("shipping", llm)}, load_node_types(EXAMPLE), tmp_path)
    result = flow.run("please ship this PO")
    import os
    assert result.output == "done" and os.environ["FEDEX_API_KEY"] == "key-from-the-store-123"
    # The model got the message exactly as sent: no step output, and no key, in its prompt
    assert llm.messages[0][-1].content == "please ship this PO"
    assert "key-from-the-store" not in str(llm.messages) and "key-from-the-store" not in str(result.trace)


def test_a_key_written_into_the_flow_file_is_a_verify_problem(tmp_path, monkeypatch):
    from modulus.core.nodes import load_node_types
    from modulus.core.secrets import set_secret
    step = load_node_types(EXAMPLE).get("fedex")
    problems = list(step.check({"api_key": "sk-typed-straight-in", "secret_key": "@secret:NOT_THERE", "account_number": "@env:FEDEX_ACCOUNT"}))
    assert any("api_key" in p and "can't be written in the file" in p for p in problems), problems
    assert any("secret_key" in p and "NOT_THERE" in p and "isn't set" in p for p in problems), problems
    assert not any("account_number" in p for p in problems)
    monkeypatch.chdir(tmp_path)
    set_secret("NOT_THERE", "now-it-is")
    assert not any("secret_key" in p for p in step.check({"secret_key": "@secret:NOT_THERE"}))
