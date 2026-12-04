import json
import os
import random
import threading
import time
from pathlib import Path
from typing import Optional, Any

import requests
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError

PRODUCTS_URL = "https://echobrands.com/products/"
ORDERS_URLS = ["https://echobrands.com/my-account/orders/", "https://echobrands.com/my-account/my-pre-orders/"]
HEALTH_AFTER_SECONDS = 30 * 60
LOGIN_URL = "https://echobrands.com/my-account/"
ADMIN_AJAX_PATH = "/wp-admin/admin-ajax.php"
TARGET_ACTION = "wcpt_load_products"
REST_PRODUCTS_PATH = "/wp-json/mt-echobrands/v1/products"

DEFAULT_TIMEOUT_MS = 60_000
MAX_CONSECUTIVE_ERRORS_BEFORE_CONTEXT_RESTART = 10


def ts() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def log(msg: str) -> None:
    print(f"{ts()}  {msg}", flush=True)


def load_config(path: str = "config.json") -> dict:
    p = Path(path)
    if not p.exists():
        raise SystemExit(f"Missing {path}. Create it first.")
    with p.open("r", encoding="utf-8") as f:
        cfg = json.load(f)

    if not (cfg.get("webhook") or "").strip():
        raise SystemExit("config.json missing required key: webhook")

    return cfg


def load_last_count(state_file: str) -> Optional[int]:
    p = Path(state_file)
    if not p.exists():
        return None
    try:
        with p.open("r", encoding="utf-8") as f:
            data = json.load(f)
        v = data.get("last_count")
        return int(v) if v is not None else None
    except Exception:
        return None


def load_state(state_file: str) -> dict:
    try:
        with Path(state_file).open("r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_state(state_file: str, **changes) -> None:
    """Merge-write, so the count and the pay-alert memory never overwrite each other."""
    p = Path(state_file)
    data = load_state(state_file)
    data.update(changes)
    data["updated_at"] = ts()
    tmp = p.with_suffix(p.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(data, f)
    tmp.replace(p)


def save_last_count(state_file: str, count: int) -> None:
    save_state(state_file, last_count=int(count))


PAY_ROWS_JS = """() => {
  const out = [];
  document.querySelectorAll('table tbody tr').forEach(tr => {
    const pay = Array.from(tr.querySelectorAll('a')).find(a =>
      /(^|\\s)pay(\\s|$)/i.test(a.className) || /order-pay|pay_for_order/i.test(a.getAttribute('href') || '') || /^\\s*pay( now)?\\s*$/i.test(a.innerText || ''));
    if (!pay) return;
    const cell = sel => { const c = tr.querySelector(sel); return c ? c.innerText.trim().replace(/\\s+/g, ' ') : ''; };
    const cells = Array.from(tr.children).map(c => c.innerText.trim().replace(/\\s+/g, ' '));
    out.push({
      order: cell('[class*="order-number"]') || cells[0] || '',
      date: cell('[class*="order-date"]') || cells[1] || '',
      status: cell('[class*="order-status"]') || cells[2] || '',
      total: cell('[class*="order-total"]') || cells[3] || ''
    });
  });
  return {rows: out, tables: document.querySelectorAll('table tbody tr').length,
          account: !!document.querySelector('.woocommerce-MyAccount-navigation')};
}"""


def check_pay_orders(page, webhook: str, state_file: str) -> str:
    """Alert once per order when a Pay button shows up. Read-only: never clicks anything."""
    notified = load_state(state_file).get("pay_notified") or {}
    found, seen_rows, pages_ok = [], 0, 0
    for url in ORDERS_URLS:
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=DEFAULT_TIMEOUT_MS)
            if is_login_gate(page):
                continue
            res = page.evaluate(PAY_ROWS_JS)
            if not res.get("account"):
                continue
            pages_ok += 1
            seen_rows += int(res.get("tables", 0))
            for r in res.get("rows", []):
                r["url"] = url
                found.append(r)
        except Exception as e:
            log(f"Orders page skipped ({url.rstrip('/').split('/')[-1]}): {str(e).splitlines()[0][:120]}")
    if pages_ok == 0:
        return "orders: could not read (logged out or site error) - will retry next cycle"
    new = []
    for r in found:
        key = r["order"] or (r["date"] + r["total"])
        if key and key not in notified and key not in [k for k, _ in new]:
            new.append((key, r))
    if new:
        lines = ["@everyone 💳 Echo — order needs payment" if len(new) == 1 else f"@everyone 💳 Echo — {len(new)} orders need payment", ""]
        for _, r in new:
            bits = [b for b in (r["order"], r["total"], ("placed " + r["date"]) if r["date"] else "", r["status"]) if b]
            lines.append("• " + " · ".join(bits))
        lines.append("Pay: <" + new[0][1]["url"] + ">")
        discord_alert(webhook, "\n".join(lines)[:1900])
        for key, _ in new:
            notified[key] = ts()
        if len(notified) > 300:
            notified = dict(sorted(notified.items(), key=lambda kv: kv[1])[-300:])
        save_state(state_file, pay_notified=notified)
    return f"orders: {seen_rows} rows read, {len(found)} with Pay, {len(new)} new alert(s)"


def discord_alert(webhook: str, msg: str) -> None:
    r = requests.post(webhook, json={"content": msg}, timeout=20)
    r.raise_for_status()


def parse_bool(val: Any, default: bool = True) -> bool:
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    if isinstance(val, str):
        s = val.strip().lower()
        return s not in ("0", "false", "no", "off")
    return bool(val)


def is_wcpt_products_request(req) -> bool:
    try:
        if ADMIN_AJAX_PATH not in req.url:
            return False
        if req.method != "POST":
            return False
        post = req.post_data or ""
        return f"action={TARGET_ACTION}" in post
    except Exception:
        return False


def maybe_accept_cookies(page) -> None:
    try:
        btn = page.locator('button:has-text("Accept"), a:has-text("Accept")')
        if btn.count() > 0:
            btn.first.click(timeout=1500)
    except Exception:
        pass


def do_login(page, username: str, password: str) -> None:
    if not username or not password:
        raise RuntimeError("Logged out but no username/password provided in config.json.")

    log("Logging in…")
    page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=DEFAULT_TIMEOUT_MS)
    maybe_accept_cookies(page)

    user_sel = "input#username, input[name='username'], input[name='log']"
    pass_sel = "input#password, input[name='password']"
    submit_sel = "button[name='login'], button.woocommerce-button, button[type='submit'], input[type='submit']"
    remember_sel = "input#rememberme, input[name='rememberme']"

    page.wait_for_selector(user_sel, timeout=15_000)
    page.fill(user_sel, username)
    page.fill(pass_sel, password)

    try:
        page.check(remember_sel, timeout=1000)
    except Exception:
        pass

    page.click(submit_sel)
    page.wait_for_load_state("networkidle", timeout=DEFAULT_TIMEOUT_MS)

    page.goto(PRODUCTS_URL, wait_until="domcontentloaded", timeout=DEFAULT_TIMEOUT_MS)
    maybe_accept_cookies(page)

    if page.locator("text=Please login to view products").count() > 0:
        raise RuntimeError("Login failed (still seeing 'Please login to view products'). Check credentials.")

    log("Login OK.")


def is_login_gate(page) -> bool:
    try:
        return (
            page.locator("text=Please login to view products").count() > 0
            or page.locator("input#username, input[name='username'], input[name='log']").count() > 0
        )
    except Exception:
        return False


LAST_REST = {"url": "", "data": None}


def _get_json(page, url: str):
    r = page.context.request.get(url, headers={"accept": "application/json, text/plain, */*", "referer": PRODUCTS_URL},
                                 timeout=DEFAULT_TIMEOUT_MS)
    return r.json()


def _collect(found: dict, data) -> None:
    for it in (data or {}).get("products") or []:
        if isinstance(it, dict) and it.get("id") is not None:
            try:
                price = float(it.get("price"))
                price = price if price > 0 else None
            except (TypeError, ValueError):
                price = None
            found[str(it["id"])] = {"name": " ".join(str(it.get("name") or "").split()), "sku": str(it.get("sku") or ""), "price": price}


def fetch_all_products(page, expected_total: int):
    """Full product list {id: {name, sku}}, or None unless it adds up to exactly the site's own total."""
    base, first = LAST_REST["url"], LAST_REST["data"]
    if not base or not isinstance(first, dict):
        return None
    sep = "&" if "?" in base else "?"
    try:
        pages = int(first.get("x-wp-totalpages") or 1)
    except Exception:
        pages = 1
    attempts = [("first", None)] if pages <= 1 else [("per_page", None), ("page", 1), ("page", 0), ("paged", 1)]
    for name, start in attempts:
        found: dict = {}
        try:
            if name == "first":
                _collect(found, first)
            elif name == "per_page":
                _collect(found, _get_json(page, f"{base}{sep}per_page=500"))
            else:
                for n in range(start, start + pages):
                    _collect(found, _get_json(page, f"{base}{sep}{name}={n}"))
        except Exception as e:
            log(f"products list attempt '{name}' failed: {str(e).splitlines()[0][:120]}")
            continue
        if len(found) == expected_total:
            return found
    return None


def _money(p: dict, was: bool = False) -> str:
    v = p.get("price")
    if not isinstance(v, (int, float)):
        return ""
    return f" — {'was ' if was else ''}${v:,.2f}"


def product_changes(page, webhook: str, state_file: str, last, cur: int) -> bool:
    """Posts which products were added / removed. True if it sent the alert (so the plain count alert is skipped)."""
    new = fetch_all_products(page, cur)
    if new is None:
        log("products: full list unavailable this cycle - count alert only")
        return False
    old = load_state(state_file).get("products")
    if not isinstance(old, dict):
        save_state(state_file, products=new)
        log(f"products: baseline saved, {len(new)} tracked")
        return False
    added = sorted((new[k] for k in new if k not in old), key=lambda p: p["name"])
    removed = sorted((old[k] for k in old if k not in new), key=lambda p: p["name"])
    if not added and not removed:
        save_state(state_file, products=new)  # keeps stored prices current
        log(f"products: {len(new)} tracked, no change")
        return False
    bits = ([f"{len(added)} added"] if added else []) + ([f"{len(removed)} removed"] if removed else [])
    count = f"Products {len(old)} → {len(new)}" if len(old) != len(new) else f"Products {len(new)}"
    lines = [f"@everyone {'🟢' if added else '🔴'} Echo — {', '.join(bits)} ({count})"]
    for title, items in (("Added", added), ("Removed", removed)):
        if items:
            lines += ["", title] + [f"• {p['name']}{_money(p, title == 'Removed')}" for p in items[:15]]
            if len(items) > 15:
                lines.append(f"…and {len(items) - 15} more")
    discord_alert(webhook, "\n".join(lines)[:1900])
    save_state(state_file, products=new)
    log(f"products: +{len(added)} -{len(removed)} sent ({len(new)} tracked)")
    return True


def is_rest_products_response(resp) -> bool:
    try:
        return REST_PRODUCTS_PATH in resp.url and resp.status == 200
    except Exception:
        return False


def fetch_records_total(page, username: str, password: str) -> int:
    for attempt in range(2):
        try:
            # Load products page first. If logged out, login before waiting for API.
            page.goto(PRODUCTS_URL, wait_until="domcontentloaded", timeout=DEFAULT_TIMEOUT_MS)
            maybe_accept_cookies(page)

            if is_login_gate(page):
                do_login(page, username, password)

            # Echo changed from wcpt_load_products AJAX to REST products endpoint.
            with page.expect_response(is_rest_products_response, timeout=DEFAULT_TIMEOUT_MS) as resp_info:
                page.reload(wait_until="domcontentloaded", timeout=DEFAULT_TIMEOUT_MS)

            resp = resp_info.value

            # Playwright can sometimes lose the browser response body in headless mode.
            # Re-fetch the same REST URL through the authenticated browser context.
            api_resp = page.context.request.get(
                resp.url,
                headers={
                    "accept": "application/json, text/plain, */*",
                    "referer": PRODUCTS_URL,
                },
                timeout=DEFAULT_TIMEOUT_MS,
            )

            body = (api_resp.text() or "").strip()

            try:
                data = api_resp.json()
            except Exception:
                data = json.loads(body)

            products = data.get("products")
            if not isinstance(products, list):
                raise RuntimeError(
                    f"REST products JSON missing products list. "
                    f"Keys: {list(data.keys())[:20]} body_preview={body[:500]!r}"
                )

            LAST_REST["url"], LAST_REST["data"] = resp.url, data
            total = data.get("x-wp-total")
            if total is not None:
                return int(total)

            # Fallback only: this is page length, not true total, if x-wp-total is missing.
            return len(products)

        except PlaywrightTimeoutError:
            try:
                page.screenshot(path="debug-timeout.png", full_page=True)
            except Exception:
                pass

            try:
                body_text = page.locator("body").inner_text(timeout=5000)
            except Exception:
                body_text = ""

            if is_login_gate(page) and attempt == 0:
                do_login(page, username, password)
                continue

            raise RuntimeError(
                "No Echo products REST API response fired. "
                f"url={page.url!r}, title={page.title()!r}, "
                f"body_preview={body_text[:500]!r}"
            )

        except RuntimeError as e:
            if attempt == 0 and (
                "logged out" in str(e).lower()
                or "login" in str(e).lower()
                or "nonce" in str(e).lower()
            ):
                do_login(page, username, password)
                continue
            raise

    raise RuntimeError("Failed to fetch product count after re-login attempt.")


def main() -> None:
    cfg = load_config("config.json")

    webhook = (cfg.get("webhook") or "").strip()
    health_hook = (cfg.get("error_webhook") or "").strip() or webhook
    check_orders = parse_bool(cfg.get("check_orders", True), default=True)
    failing_since = [None]
    health_alerted = [False]
    username = (cfg.get("username") or "").strip()
    password = (cfg.get("password") or "").strip()

    poll_seconds = int(cfg.get("poll_seconds", 600))
    jitter_seconds = int(cfg.get("jitter_seconds", 45))
    headless = parse_bool(cfg.get("headless", True), default=True)
    state_file = str(cfg.get("state_file", "state.json"))
    user_data_dir = str(cfg.get("user_data_dir", "pw-user-data"))

    # ✅ Watchdog: kills the whole process if the loop stops making progress.
    # Uses monotonic time so clock changes don't break it.
    hang_limit = int(cfg.get("hang_limit_seconds", max(1200, poll_seconds * 2)))
    last_activity = [time.monotonic()]

    def touch():
        last_activity[0] = time.monotonic()

    def watchdog():
        while True:
            time.sleep(60)
            age = time.monotonic() - last_activity[0]
            if age > hang_limit:
                log(f"WATCHDOG: no activity for {int(age)}s (limit={hang_limit}s). Exiting for restart.")
                os._exit(1)

    threading.Thread(target=watchdog, daemon=True).start()

    last = load_last_count(state_file)
    failures = 0

    log(
        f"Starting monitor. headless={headless} poll={poll_seconds}s jitter=±{jitter_seconds}s "
        f"state={state_file} hang_limit={hang_limit}s"
    )

    while True:
        try:
            with sync_playwright() as p:
                # Relaunch the browser context if we break out (too many errors)
                while True:
                    context = p.chromium.launch_persistent_context(
                        user_data_dir=user_data_dir,
                        headless=headless,
                        viewport={"width": 1280, "height": 720},
                    )
                    try:
                        page = context.new_page()
                        page.set_default_timeout(DEFAULT_TIMEOUT_MS)
                        page.set_default_navigation_timeout(DEFAULT_TIMEOUT_MS)

                        try:
                            page.route(
                                "**/*",
                                lambda route: route.abort()
                                if route.request.resource_type in ("image", "font")
                                else route.continue_(),
                            )
                        except Exception:
                            pass

                        while True:
                            touch()
                            try:
                                cur = fetch_records_total(page, username, password)
                                touch()

                                if health_alerted[0]:
                                    try:
                                        discord_alert(health_hook, f"✅ Echo monitor recovered after {failures} failures. recordsTotal={cur}")
                                    except Exception:
                                        pass
                                failures = 0
                                failing_since[0] = None
                                health_alerted[0] = False

                                log(f"Checked: recordsTotal={cur}  (last={last})")

                                detailed = False
                                if last is not None:
                                    try:
                                        detailed = product_changes(page, webhook, state_file, last, cur)
                                    except Exception as pe:  # never blocks the count alert
                                        log(f"products check error: {str(pe)[:200]}")
                                    touch()

                                if last is None:
                                    last = cur
                                    save_last_count(state_file, last)
                                    log(f"Initialized last_count={last}")
                                elif cur != last:
                                    if not detailed:
                                        discord_alert(webhook, f"@everyone ✅ Product count changed: {last} → {cur}")
                                    last = cur
                                    save_last_count(state_file, last)
                                    log(f"Changed -> {last}")
                                else:
                                    log("No change.")
                                    save_last_count(state_file, last)  # heartbeat

                                if check_orders:
                                    try:
                                        log(check_pay_orders(page, webhook, state_file))
                                    except Exception as oe:  # the pay check can never break the product monitor
                                        log(f"orders check error: {str(oe)[:200]}")
                                    touch()

                                sleep_for = poll_seconds + (random.randint(-jitter_seconds, jitter_seconds) if jitter_seconds else 0)
                                sleep_for = max(30, sleep_for)
                                log(f"Sleeping {sleep_for}s")
                                time.sleep(sleep_for)

                            except KeyboardInterrupt:
                                raise

                            except Exception as e:
                                touch()
                                failures += 1
                                log(f"ERROR (#{failures}): {e}")

                                if failing_since[0] is None:
                                    failing_since[0] = time.monotonic()
                                if not health_alerted[0] and time.monotonic() - failing_since[0] >= HEALTH_AFTER_SECONDS:
                                    try:
                                        discord_alert(health_hook, f"⚠️ Echo monitor failing for 30+ min (x{failures}): {str(e)[:600]}")
                                        health_alerted[0] = True
                                    except Exception:
                                        pass

                                if failures >= MAX_CONSECUTIVE_ERRORS_BEFORE_CONTEXT_RESTART:
                                    log("Too many consecutive errors; restarting browser context.")
                                    break  # break inner loop -> close context -> relaunch

                                time.sleep(60)

                    finally:
                        try:
                            context.close()
                        except Exception:
                            pass

        except KeyboardInterrupt:
            log("Stopped.")
            return

        except Exception as fatal:
            log(f"FATAL Playwright error: {fatal}  (restarting in 30s)")
            try:
                discord_alert(health_hook, f"⚠️ Echo bot restarting after fatal error: {str(fatal)[:600]}")
            except Exception:
                pass
            time.sleep(30)


if __name__ == "__main__":
    main()
