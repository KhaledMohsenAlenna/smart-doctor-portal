def search(client, **params):
    return client.get("/api/v1/doctors", query_string=params)


def ids(resp):
    return [i["doctor_id"] for i in resp.json["items"]]


def test_search_is_public_and_hides_inactive_doctor_and_clinic(client, directory):
    r = search(client)
    assert r.status_code == 200
    assert set(ids(r)) == {directory["d1"], directory["d2"]}


def test_nearest_open_slot_and_ordering(client, directory):
    r = search(client)
    first = r.json["items"][0]
    assert first["doctor_id"] == directory["d1"]               # has a slot -> first
    assert first["next_slot_utc"].startswith(directory["tomorrow"].date().isoformat())
    assert r.json["items"][1]["next_slot_utc"] is None         # d2 has no slots
    assert first["clinic"]["timezone"] == "Africa/Cairo"


def test_filter_by_specialty_and_name(client, directory):
    assert ids(search(client, specialty_id=directory["derma"])) == [directory["d2"]]
    assert ids(search(client, q="ahmed")) == [directory["d1"]]
    assert ids(search(client, q="zzz")) == []


def test_filter_by_date_uses_open_slots_only(client, directory):
    day = directory["tomorrow"].date().isoformat()
    assert ids(search(client, date=day)) == [directory["d1"]]
    assert ids(search(client, date="2020-01-01")) == []


def test_pagination_and_validation(client, directory):
    r = search(client, page_size=1, page=2)
    assert r.status_code == 200 and len(r.json["items"]) == 1 and r.json["total"] == 2
    assert search(client, page_size=500).status_code == 422
    assert search(client, page="abc").status_code == 422
    assert search(client, date="31-12-2026").status_code == 422


def test_sql_injection_attempt_is_harmless(client, directory):
    r = search(client, q="' OR 1=1 --")
    assert r.status_code == 200 and r.json["items"] == []


def test_filters_endpoint_lists_only_active_clinics(client, directory):
    r = client.get("/api/v1/doctors/filters")
    assert r.status_code == 200
    assert [c["name"] for c in r.json["clinics"]] == ["Nile Clinic"]
    assert {s["name"] for s in r.json["specialties"]} == {"Cardiology", "Dermatology"}
