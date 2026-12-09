"""Open the login step in a browser and report what the UI of OpenBao does next.

Usage: ui_login_step.py --base http://127.0.0.1:8901 --project proef4 --id-token-file f
                        [--watch 70] [--shot out.png]

Prints the URL the UI settles on, whether an auth form appeared, what the page shows, and
every /v1/auth/token/renew-self the UI fired, which is what answers the TTL question.
"""

import argparse
from pathlib import Path

from playwright.sync_api import sync_playwright


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", required=True)
    parser.add_argument("--project", required=True)
    parser.add_argument("--id-token-file", required=True)
    parser.add_argument("--watch", type=int, default=0, help="seconds to keep the page open")
    parser.add_argument("--click-reauthenticate", action="store_true")
    parser.add_argument("--shot")
    args = parser.parse_args()

    id_token = Path(args.id_token_file).read_text().strip()
    with sync_playwright() as play:
        browser = play.chromium.launch()
        context = browser.new_context(extra_http_headers={"Authorization": f"Bearer {id_token}"})
        page = context.new_page()
        calls: list[str] = []
        page.on("request", lambda req: calls.append(req.url.split("/v1/")[-1]) if "/v1/" in req.url else None)
        page.goto(f"{args.base}/zad/vault/{args.project}", wait_until="networkidle")
        page.wait_for_timeout(2500)
        print("url            :", page.url)
        print("auth form      :", page.locator("form#auth-form, [data-test-auth-form]").count() > 0)
        print("body           :", page.inner_text("body")[:400].replace("\n", " | "))
        print("token in url   :", "token" in page.url.lower())
        if args.watch:
            page.wait_for_timeout(args.watch * 1000)
            print("renew-self     :", calls.count("auth/token/renew-self"))
            print("na wachten     :", page.inner_text("body")[:260].replace("\n", " | "))
        if args.click_reauthenticate:
            page.get_by_text("Reauthenticate").first.click()
            page.wait_for_timeout(3000)
            print("na Reauthenticate:", page.url)
        if args.shot:
            page.screenshot(path=args.shot, full_page=True)
        browser.close()


if __name__ == "__main__":
    main()
