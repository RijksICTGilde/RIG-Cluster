"""Log in through the wall in a browser and print what the upstream received.

Usage: ui_wall_login.py --wall http://127.0.0.1:4180 --user admin --password <pw>

Walks the oauth2-proxy sign-in button and the Keycloak form, then reports the json the
echo upstream returns, which names the token in the Authorization header.
"""

import argparse

from playwright.sync_api import sync_playwright


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--wall", required=True)
    parser.add_argument("--user", required=True)
    parser.add_argument("--password", required=True)
    args = parser.parse_args()

    with sync_playwright() as play:
        browser = play.chromium.launch(args=["--ignore-certificate-errors"])
        page = browser.new_context(ignore_https_errors=True).new_page()
        page.goto(f"{args.wall}/", wait_until="domcontentloaded")
        button = page.locator("a.btn, button:has-text('Sign in')").first
        if button.count():
            button.click()
            page.wait_for_load_state("domcontentloaded")
        # The login page of the realm uses nldd web components, so the input sits inside.
        page.locator("#username input").fill(args.user)
        page.locator("#password input").fill(args.password)
        page.locator("#kc-login").click()
        page.wait_for_load_state("networkidle")
        print("url  :", page.url)
        print("body :", page.inner_text("body")[:900])
        # Does a header the client sends itself reach the upstream, or does the wall replace it?
        smuggled = page.evaluate(
            "() => fetch('/', {headers: {'Authorization': 'Bearer gesmokkeld'}}).then(r => r.text())"
        )
        print("eigen Authorization meegestuurd ->", smuggled.replace("\n", " ")[:600])
        browser.close()


if __name__ == "__main__":
    main()
