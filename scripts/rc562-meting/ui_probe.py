"""Drive the OpenBao 2.7.2 UI with a token planted in localStorage, and report what it shows.

Usage: ui_probe.py --base http://127.0.0.1:8200 --token <vault token> [--namespace zad-x]
                   [--route /ui/vault/secrets/kv/list] [--ttl 3600] [--shot out.png]

Prints the URL the UI settles on, whether the auth form is visible, the visible secret
names, and the console errors. Nothing here belongs in production: it is the measuring rod
for RC-562.
"""

import argparse
import json

from playwright.sync_api import sync_playwright

TOKEN_SEPARATOR = "☃"  # noqa: S105  the snowman the UI puts between backend and cluster id

OIDC_BACKEND = {
    "type": "oidc",
    "typeDisplay": "OIDC",
    "description": "Authenticate using JWT or OIDC provider.",
    "tokenPath": "client_token",
    "displayNamePath": "display_name",
    "formAttributes": ["role", "jwt"],
}


def token_entry(token: str, namespace: str, ttl: int, policies: list[str]) -> tuple[str, str]:
    """The localStorage key and value the UI's auth service writes for an oidc login."""
    name = f"vault-oidc{TOKEN_SEPARATOR}1"
    data = {
        "userRootNamespace": namespace,
        "displayName": "zad",
        "backend": OIDC_BACKEND,
        "token": token,
        "policies": policies,
        "renewable": True,
        "entity_id": "",
        "ttl": ttl,
        "tokenExpirationEpoch": None,
    }
    return name, json.dumps(data)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", required=True)
    parser.add_argument("--token", required=True)
    parser.add_argument("--namespace", default="")
    parser.add_argument("--route", default="/ui/vault/secrets/kv/list")
    parser.add_argument("--ttl", type=int, default=3600)
    parser.add_argument("--expired", action="store_true", help="plant an already expired token")
    parser.add_argument("--policy", action="append", default=[])
    parser.add_argument("--shot")
    args = parser.parse_args()

    name, value = token_entry(args.token, args.namespace, args.ttl, args.policy or ["default"])
    entry = json.loads(value)
    entry["tokenExpirationEpoch"] = 1_000_000_000_000 if args.expired else 4_000_000_000_000
    value = json.dumps(entry)

    with sync_playwright() as play:
        browser = play.chromium.launch()
        page = browser.new_page()
        errors: list[str] = []
        failed: list[str] = []
        page.on("console", lambda msg: errors.append(f"{msg.type}: {msg.text}"[:200]) if msg.type == "error" else None)
        page.on(
            "response",
            lambda res: failed.append(f"{res.status} {res.url.split('/v1/')[-1]}") if res.status >= 400 else None,
        )
        page.goto(f"{args.base}/ui/", wait_until="domcontentloaded")
        page.evaluate("([k, v]) => localStorage.setItem(k, v)", [name, value])
        page.goto(f"{args.base}{args.route}", wait_until="networkidle")
        page.wait_for_timeout(2500)

        auth_form = page.locator("form#auth-form, [data-test-auth-form]").count()
        print("url            :", page.url)
        print("title          :", page.title())
        print("auth form zichtbaar:", auth_form > 0)
        print("namespace-input:", page.locator("[data-test-namespace-input]").count())
        picker = page.locator("[data-test-namespace-toggle], .namespace-picker-trigger")
        if picker.count():
            picker.first.click()
            page.wait_for_timeout(1200)
            print("namespace-kiezer:", page.locator("[data-test-namespace-link]").all_inner_texts())
        body = page.inner_text("body")[:1200].replace("\n", " | ")
        print("body           :", body)
        print("4xx/5xx        :", sorted(set(failed)))
        print("console errors :", len(errors))
        if args.shot:
            page.screenshot(path=args.shot, full_page=True)
        browser.close()


if __name__ == "__main__":
    main()
