import re
from playwright.sync_api import sync_playwright

with sync_playwright() as p:
    browser = p.chromium.connect_over_cdp("http://localhost:9222")
    page = browser.contexts[0].pages[0]

    # 1. Test if typing '(' triggers negative formatting in Sijilat's mask
    loss_inp = page.locator("tr", has_text="Accumelated losses").first.locator("input").first
    loss_inp.click()
    loss_inp.press("Control+a")
    loss_inp.press("Backspace")
    loss_inp.press_sequentially("(1695)", delay=40)
    loss_inp.press("Tab")
    print("After typing '(1695)', box shows:", loss_inp.input_value())

    # 2. Read Total Assets using exact <td> sibling selector
    total_assets_cell = page.locator("td", has_text=re.compile(r"^\s*Total Assets\s*$", re.IGNORECASE)).locator("xpath=following-sibling::td[1]")
    print("Live Total Assets cell:", total_assets_cell.inner_text().strip())