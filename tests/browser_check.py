"""Exercise stored/DOM escaping using browser fixtures, on the runner only."""

import json
import os
from playwright.sync_api import sync_playwright


with sync_playwright() as p:
    browser = p.chromium.launch()
    page = browser.new_page(http_credentials={"username": "pv", "password": os.environ["PV_DACH_API_TOKEN"]})
    payload = '<img src=x onerror="window.exploited=true">'
    row = {"id": 1, "plz": "81371", "street": payload, "housenumber": "1' autofocus onfocus='window.exploited=true", "city": payload, "status": 0}
    page.route("**/api/addresses?*", lambda route: route.fulfill(json=[row]))
    page.goto("http://127.0.0.1:9000/view")
    page.evaluate("filterAddresses('view')")
    page.wait_for_selector(".address-item")
    assert page.locator(".addr-street").inner_text() == payload
    assert page.locator(".address-item img").count() == 0
    assert not page.evaluate("Boolean(window.exploited)")
    assert page.evaluate("getSelectedAddresses('view')[0].housenumber") == row["housenumber"]
    page.route("**/api/address/1", lambda route: route.fulfill(json={**row, "fields": {"street": payload, "reasoning": '</textarea>' + payload}}))
    page.evaluate("loadEditor(1)")
    page.wait_for_selector("#editor-fields textarea")
    assert page.locator("#editor-fields img").count() == 0
    assert not page.evaluate("Boolean(window.exploited)")
    browser.close()
print("Browser escaping checks passed")
