import json
from contextlib import contextmanager

import httpx
import respx

from app.services import novaposhta as np
from tests.conftest import CITY_REF, WH_REF

NP_URL = "https://api.novaposhta.ua/v2.0/json/"


@contextmanager
def np_router(calls: list | None = None, fail: bool = False):
    """Мок API НП: города и отделения Киева."""

    def handler(request: httpx.Request):
        body = json.loads(request.content)
        assert body["apiKey"] == "test-np-key"
        if calls is not None:
            calls.append(body["calledMethod"])
        if fail:
            return httpx.Response(500)
        props = body["methodProperties"]
        if body["calledMethod"] == "getCities":
            data = [{"Ref": CITY_REF, "Description": "Київ", "AreaDescription": "Київська"}]
            if "FindByString" in props and not "київ".startswith(props["FindByString"].lower()[:4]):
                data = []
            return httpx.Response(200, json={"success": True, "data": data, "errors": []})
        if body["calledMethod"] == "getWarehouses":
            assert props["CityRef"] == CITY_REF
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "errors": [],
                    "data": [
                        {
                            "Ref": "aaaaaaaa-0000-0000-0000-000000000012",
                            "Number": "12",
                            "Description": "Відділення №12: вул. Хрещатик, 1",
                            "CategoryOfWarehouse": "Branch",
                            "WarehouseStatus": "Working",
                        },
                        {
                            "Ref": WH_REF,
                            "Number": "1",
                            "Description": "Відділення №1: вул. Пирогівський шлях, 135",
                            "CategoryOfWarehouse": "Branch",
                            "WarehouseStatus": "Working",
                        },
                        {
                            "Ref": "bbbbbbbb-0000-0000-0000-000000005001",
                            "Number": "5001",
                            "Description": "Поштомат №5001: вул. Хрещатик, 22",
                            "CategoryOfWarehouse": "Postomat",
                            "WarehouseStatus": "Working",
                        },
                        {
                            "Ref": "cccccccc-0000-0000-0000-000000000099",
                            "Number": "99",
                            "Description": "Відділення №99 (закрито)",
                            "CategoryOfWarehouse": "Branch",
                            "WarehouseStatus": "Closed",
                        },
                    ],
                },
            )
        return httpx.Response(200, json={"success": False, "errors": ["unknown"], "data": []})

    with respx.mock(assert_all_called=False) as router:
        router.post(NP_URL).mock(side_effect=handler)
        yield router


async def test_city_search_is_cached(session):
    calls = []
    with np_router(calls):
        first = await np.search_cities(session, "Київ")
        second = await np.search_cities(session, "київ")
    assert [c.label for c in first] == ["Київ (Київська обл.)"]
    assert first == second
    assert calls == ["getCities"]  # второй запрос — из кэша


async def test_short_query_does_not_call_api(session):
    calls = []
    with np_router(calls):
        assert await np.search_cities(session, "К") == []
    assert calls == []


async def test_warehouses_sorted_filtered_and_closed_hidden(session):
    with np_router():
        items = await np.city_warehouses(session, CITY_REF)
    assert [w.number for w in items] == ["1", "12", "5001"]
    assert items[2].kind == "postomat"
    assert [w.number for w in np.filter_warehouses(items, "№12")] == ["12"]
    assert [w.number for w in np.filter_warehouses(items, "1")] == ["1", "12"]
    assert [w.number for w in np.filter_warehouses(items, "хрещатик поштомат")] == ["5001"]


async def test_np_down_raises(session):
    with np_router(fail=True):
        try:
            await np.search_cities(session, "Київ")
        except np.NovaPoshtaError:
            pass
        else:
            raise AssertionError("expected NovaPoshtaError")


async def test_api_endpoints(client):
    with np_router():
        r = await client.get("/api/np/cities", params={"q": "Київ"})
        assert r.status_code == 200 and r.json()["items"][0]["ref"] == CITY_REF
        r = await client.get("/api/np/warehouses", params={"city_ref": CITY_REF, "q": "5001"})
        assert r.json()["items"][0]["kind_label"] == "Поштомат"
    r = await client.get("/api/np/warehouses", params={"city_ref": "bad"})
    assert r.status_code == 400
