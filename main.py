import argparse
import asyncio
import datetime as dt
import html
import io
import logging
import os
import re
import shutil
import sys
import tempfile
import time
from collections import defaultdict
from typing import Callable, Dict, List, Optional, Set, Tuple

import httpx
import pandas as pd
from dotenv import load_dotenv
from playwright.async_api import BrowserContext, Page, TimeoutError as PWTimeoutError, async_playwright

from scraper_db import (
    fetch_meroshare_asba_credentials,
    fetch_meroshare_credentials,
    finalized_purchase_rows_to_payload,
    list_meroshare_credential_user_ids,
    transactions_records_to_payload,
    scrip_ltp_rows_to_payload,
    upsert_purchase_sources,
    upsert_scrip_ltp,
    upsert_transactions,
)

load_dotenv()

logger = logging.getLogger(__name__)

ProgressCallback = Callable[[int, str], None]
ASBA_KITTA = 20  # units applied per IPO


def send_ipo_applied_email(to: Optional[str], companies: List[str], kitta: int) -> bool:
    """One SendGrid email per run listing applied IPOs. Never raises: no email/key = skip."""
    key = os.environ.get("SENDGRID_API_KEY", "").strip()
    frm = os.environ.get("SENDGRID_FROM_EMAIL", "").strip()
    if not (to and companies and key and frm):
        return False
    lines = "\n".join(f"- {c}: {kitta} units" for c in companies)
    rows = "".join(
        f'<tr><td style="padding:12px 16px;border-top:1px solid #eef0f3;color:#111827">{html.escape(c)}</td>'
        f'<td style="padding:12px 16px;border-top:1px solid #eef0f3;text-align:right;color:#111827;'
        f'font-weight:600">{kitta} units</td></tr>'
        for c in companies
    )
    when = dt.datetime.now().strftime("%b %d, %Y")
    html_body = f"""<!DOCTYPE html><html><body style="margin:0;padding:24px;background:#f4f5f7;
font-family:-apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif">
<table role="presentation" width="100%" style="max-width:520px;margin:0 auto;background:#fff;
border-radius:12px;border-collapse:separate;overflow:hidden;border:1px solid #e5e7eb">
<tr><td style="background:#0f766e;padding:20px 24px;color:#fff">
<div style="font-size:12px;letter-spacing:.08em;text-transform:uppercase;opacity:.85">MeroShare ASBA</div>
<div style="font-size:20px;font-weight:700;margin-top:4px">IPO application submitted</div></td></tr>
<tr><td style="padding:20px 24px 8px;color:#374151;font-size:14px">
{len(companies)} application(s) submitted on {when}.</td></tr>
<tr><td style="padding:8px 8px 16px"><table role="presentation" width="100%" style="border-collapse:collapse;font-size:14px">
<tr><th align="left" style="padding:8px 16px;color:#6b7280;font-size:12px;font-weight:600">Company</th>
<th align="right" style="padding:8px 16px;color:#6b7280;font-size:12px;font-weight:600">Applied</th></tr>
{rows}</table></td></tr>
<tr><td style="padding:16px 24px;background:#f9fafb;color:#6b7280;font-size:12px">
Check allotment status in MeroShare once results are published.</td></tr>
</table></body></html>"""
    try:
        r = httpx.post(
            "https://api.sendgrid.com/v3/mail/send",
            headers={"Authorization": f"Bearer {key}"},
            json={
                "personalizations": [{"to": [{"email": to}]}],
                "from": {"email": frm},
                "subject": f"IPO applied: {', '.join(companies)}",
                "content": [
                    {
                        "type": "text/plain",
                        "value": f"MeroShare ASBA applications submitted:\n\n{lines}\n",
                    },
                    {"type": "text/html", "value": html_body},
                ],
            },
            timeout=30,
        )
        r.raise_for_status()
        logger.info("[info] IPO email sent (%s application(s))", len(companies))
        return True
    except Exception as e:
        logger.warning("[warn] IPO email failed (applications unaffected): %s", e)
        return False


def _emit_progress(
    progress_callback: Optional[ProgressCallback],
    progress: int,
    message: str,
) -> None:
    if progress_callback is None:
        return
    try:
        progress_callback(progress, message)
    except Exception:
        logger.exception("Progress callback failed at %s%%: %s", progress, message)


def _asba_progress_after_scrape(
    progress_callback: Optional[ProgressCallback],
    asba_progress: int,
    message: str,
) -> None:
    """Map ASBA apply progress (roughly 40–100) onto 90–100 after a completed scrape."""
    mapped = 90 + int(max(0, min(100, asba_progress) - 40) * 10 / 60)
    _emit_progress(progress_callback, min(mapped, 100), message)

# Default MeroShare URL (adjust if needed)
MEROSHARE_URL = "https://meroshare.cdsc.com.np/"
_ASBA_FORM_STEP_DELAY = 2

MEROSHARE_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36"
)


async def login_meroshare(
    page: Page,
    username: str,
    password: str,
    dp_name: str,
    *,
    after_login: str = "transaction",
) -> bool:
    """Login to MeroShare and return True if successful.

    after_login:
        "transaction" — open My Transaction History (default).
        "purchase" — open My Purchase Source (#/purchase).
        "portfolio" — stay on post-login home (no extra navigation).
        "asba" — open ASBA (#/asba).
    """
    # SPA: "domcontentloaded" is often too early; "load" + attached-state waits
    # match Selenium's presence_of_element_located (DOM present, not necessarily visible yet).
    await page.goto(MEROSHARE_URL, wait_until="load", timeout=60_000)
    await asyncio.sleep(2)

    try:
        await page.wait_for_selector(".select2-selection.select2-selection--single", timeout=60000)

        await page.click(".select2-selection.select2-selection--single")
        await page.wait_for_timeout(1000)
        # dp_dropdown = page.locator(".select2-selection.select2-selection--single").first
        # await dp_dropdown.scroll_into_view_if_needed()
        # await asyncio.sleep(0.5)
        # try:
        #     await dp_dropdown.click(timeout=15_000)
        # except PWTimeoutError:
        #     await dp_dropdown.evaluate("el => el.click()")
        # await asyncio.sleep(1)

        search_field = page.locator(".select2-search__field")
        await search_field.wait_for(state="visible", timeout=10_000)
        await search_field.fill("")
        await search_field.fill(dp_name)
        await asyncio.sleep(1)

        option_xpath = (
            f"//li[contains(@class, 'select2-results__option') "
            f"and contains(text(), '{dp_name}')]"
        )
        option = page.locator(f"xpath={option_xpath}")
        await option.wait_for(state="visible", timeout=10_000)
        await option.click()
        await asyncio.sleep(1)

        username_input = page.locator("#username")
        await username_input.wait_for(state="visible", timeout=10_000)
        await username_input.fill("")
        await username_input.fill(username)

        password_input = page.locator("#password")
        await password_input.wait_for(state="visible", timeout=10_000)
        await password_input.fill("")
        await password_input.fill(password)

        login_button = page.locator("button.btn.sign-in[type='submit']")
        await login_button.wait_for(state="visible", timeout=10_000)
        await login_button.click()

        await asyncio.sleep(3)
        await asyncio.sleep(2)
        current_url = page.url
        if "login" in current_url.lower():
            try:
                errs = page.locator(".error, .alert-danger, [class*='error']")
                if await errs.count() > 0:
                    error_text = (await errs.first.inner_text()).strip()
                    logger.error("[error] Login failed: %s", error_text)
                    return False
            except Exception:
                pass
            logger.error("[error] Login failed: Still on login page")
            return False

        await asyncio.sleep(2)
        if after_login == "transaction":
            try:
                tx_link = page.locator(
                    "xpath=//a[contains(@href, 'transaction') or "
                    "contains(., 'My Transaction History')]"
                )
                await tx_link.wait_for(state="visible", timeout=10_000)
                await tx_link.click()
                await asyncio.sleep(3)
                if "transaction" not in page.url.lower():
                    await page.goto(f"{MEROSHARE_URL}#/transaction", wait_until="domcontentloaded")
                    await asyncio.sleep(3)
            except Exception as e:
                logger.warning(
                    "[warn] Could not navigate to My Transactions via link, trying direct URL: %s",
                    e,
                )
                await page.goto(f"{MEROSHARE_URL}#/transaction", wait_until="domcontentloaded")
                await asyncio.sleep(3)
        elif after_login == "purchase":
            await page.goto(f"{MEROSHARE_URL}#/purchase", wait_until="domcontentloaded")
            await asyncio.sleep(3)
        elif after_login == "portfolio":
            await page.goto(f"{MEROSHARE_URL}#/portfolio", wait_until="domcontentloaded")
            await asyncio.sleep(3)
        elif after_login == "asba":
            await page.goto(f"{MEROSHARE_URL}#/asba", wait_until="domcontentloaded")
            await asyncio.sleep(3)
        return True

    except Exception as e:
        logger.error("[error] Login error: %s", e)
        return False


async def _click_locator(locator, *, timeout: float = 30_000) -> None:
    """Click a MeroShare/Angular control; fall back to JS click if actionability fails."""
    await locator.wait_for(state="visible", timeout=timeout)
    await locator.scroll_into_view_if_needed(timeout=timeout)
    await asyncio.sleep(0.2)
    try:
        await locator.click(timeout=5_000)
    except PWTimeoutError:
        await locator.evaluate("el => el.click()")


async def _ensure_asba_list_page(page: Page) -> None:
    """Navigate to the ASBA listing index when on an apply sub-route or another page."""
    if re.search(r"#/asba/apply/", page.url, re.I):
        await page.goto(f"{MEROSHARE_URL}#/asba", wait_until="domcontentloaded")
        await asyncio.sleep(2)
    elif "#/asba" not in page.url.lower():
        await page.goto(f"{MEROSHARE_URL}#/asba", wait_until="domcontentloaded")
        await asyncio.sleep(2)


async def _wait_for_asba_apply_form(page: Page) -> None:
    """Wait for in-page SPA navigation to the ASBA apply form."""
    await page.wait_for_url(re.compile(r".*#/asba/apply/.*"), timeout=30_000)
    await page.wait_for_selector("#selectBank", timeout=30_000)


async def _click_asba_apply_and_get_form_page(
    page: Page,
    context: BrowserContext,
    apply_btn,
) -> Tuple[Page, bool]:
    """
    Click Apply and return (page with the form, is_new_tab).
    MeroShare usually navigates in-page to #/asba/apply/<id>; older flows may open a tab.
    """
    new_page_task = asyncio.create_task(context.wait_for_event("page"))
    form_task = asyncio.create_task(_wait_for_asba_apply_form(page))

    await _click_locator(apply_btn)

    done, pending = await asyncio.wait(
        [new_page_task, form_task],
        return_when=asyncio.FIRST_COMPLETED,
        timeout=30,
    )
    for task in pending:
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, PWTimeoutError):
            pass

    if not done:
        raise PWTimeoutError("Apply click did not open apply form")

    if new_page_task in done:
        exc = new_page_task.exception()
        if exc is not None:
            raise exc
        new_page = new_page_task.result()
        await new_page.wait_for_load_state("domcontentloaded")
        return new_page, True

    exc = form_task.exception()
    if exc is not None:
        raise exc
    return page, False


async def _fill_asba_application_form(
    form_page: Page,
    *,
    crn: str,
    transaction_pin: str,
    applied_kitta: int,
) -> None:
    delay = _ASBA_FORM_STEP_DELAY

    await form_page.wait_for_selector("#selectBank", timeout=30_000)
    await asyncio.sleep(delay)
    await form_page.select_option("#selectBank", index=1)
    await asyncio.sleep(delay)
    await form_page.select_option("#accountNumber", index=1)
    await asyncio.sleep(delay)
    await form_page.fill("#appliedKitta", str(applied_kitta))
    await asyncio.sleep(delay)
    await form_page.fill("[name='crnNumber']", crn)
    await asyncio.sleep(delay)

    disclaimer = form_page.locator("#disclaimer")
    await disclaimer.wait_for(state="visible", timeout=30_000)
    if not await disclaimer.is_checked():
        await _click_locator(disclaimer)
    await form_page.wait_for_function(
        "() => document.querySelector('#disclaimer')?.checked === true",
        timeout=10_000,
    )
    await asyncio.sleep(delay)

    proceed_btn = form_page.locator(
        "button.btn-primary[type='submit']:has(span:text-is('Proceed'))"
    )
    await form_page.wait_for_selector(
        "button.btn-primary[type='submit']:not([disabled]):has(span:text-is('Proceed'))",
        timeout=30_000,
    )
    await asyncio.sleep(delay)
    await _click_locator(proceed_btn)
    await form_page.wait_for_load_state("domcontentloaded")

    pin_input = form_page.locator("#transactionPIN, [name='transactionPIN']")
    await pin_input.wait_for(state="visible", timeout=30_000)
    await asyncio.sleep(delay)
    await pin_input.fill(transaction_pin)
    await pin_input.dispatch_event("input")
    await pin_input.dispatch_event("change")
    await asyncio.sleep(delay)

    apply_btn = form_page.locator(
        "div.confirm-page-btn button.btn-primary[type='submit']:has(span:text-is('Apply '))"
    )
    await form_page.wait_for_selector(
        "div.confirm-page-btn button.btn-primary[type='submit']:not([disabled]):has(span:text-is('Apply '))",
        timeout=30_000,
    )
    await asyncio.sleep(delay)
    await _click_locator(apply_btn)
    await form_page.wait_for_load_state("domcontentloaded")


async def apply_asba_ipo_listings(
    page: Page,
    context: BrowserContext,
    *,
    crn: str,
    transaction_pin: str,
    applied_kitta: int = ASBA_KITTA,
    progress_callback: Optional[ProgressCallback] = None,
) -> List[str]:
    """Apply for every IPO listing on the ASBA page. Returns company names applied for."""
    await _ensure_asba_list_page(page)

    listings = page.locator(".company-list")
    try:
        await listings.first.wait_for(state="attached", timeout=15_000)
    except PWTimeoutError:
        logger.info("[info] No ASBA company list found")
        return []

    listing_count = await listings.count()
    if listing_count == 0:
        logger.info("[info] No ASBA company list found")
        return []

    logger.info("[info] ASBA company list: found %s listing(s)", listing_count)
    if listing_count == 0:
        return []

    applied: List[str] = []
    ipo_total = 0
    for i in range(listing_count):
        listing = listings.nth(i)
        share_type = listing.locator(".share-of-type").first
        if await share_type.count() == 0:
            continue
        share_text = (await share_type.inner_text()).strip()
        if "IPO" not in share_text.upper():
            continue
        ipo_total += 1

    if ipo_total == 0:
        logger.info("[info] No IPO listings found on ASBA page")
        return []

    processed = 0
    for i in range(listing_count):
        await _ensure_asba_list_page(page)
        listings = page.locator(".company-list")
        if i >= await listings.count():
            break

        listing = listings.nth(i)
        share_type = listing.locator(".share-of-type").first
        if await share_type.count() == 0:
            continue
        share_text = (await share_type.inner_text()).strip()
        if "IPO" not in share_text.upper():
            continue

        processed += 1
        name_el = listing.locator(".company-name").first
        company = (
            (await name_el.inner_text()).strip().splitlines()[0]
            if await name_el.count()
            else ""
        ) or f"IPO listing {processed}"
        _emit_progress(
            progress_callback,
            40 + int(processed * 50 / max(ipo_total, 1)),
            f"Applying for IPO listing {processed}/{ipo_total}",
        )
        logger.info(
            "[info] ASBA IPO apply %s/%s (share type: %s)",
            processed,
            ipo_total,
            share_text,
        )

        apply_btn = listing.locator("button.btn-issue").first
        if await apply_btn.count() == 0:
            apply_btn = listing.locator("button:has(i:text-is('Apply'))").first
        if await apply_btn.count() == 0:
            apply_btn = listing.get_by_role("button", name="Apply").first
        if await apply_btn.count() == 0:
            logger.warning(
                "[warn] No Apply button found for listing %s (%s)", i + 1, share_text
            )
            continue

        try:
            form_page, is_new_tab = await _click_asba_apply_and_get_form_page(
                page, context, apply_btn
            )
        except PWTimeoutError:
            logger.warning(
                "[warn] Apply click did not open apply form for listing %s", i + 1
            )
            continue

        try:
            await _fill_asba_application_form(
                form_page,
                crn=crn,
                transaction_pin=transaction_pin,
                applied_kitta=applied_kitta,
            )
            applied.append(company)
            logger.info(
                "[info] ASBA IPO application submitted for %s (%s/%s)",
                company,
                len(applied),
                ipo_total,
            )
        except Exception as e:
            logger.warning("[warn] ASBA IPO apply failed for listing %s: %s", i + 1, e)
        finally:
            if is_new_tab and not form_page.is_closed():
                await form_page.close()
            elif not is_new_tab:
                await _ensure_asba_list_page(page)
            else:
                await asyncio.sleep(1)

    return applied


async def scrape_transactions(
    page: Page, download_dir: str
) -> List[Dict[str, str]]:
    """Download transactions CSV (Date filter) and return rows as records."""
    records: List[Dict[str, str]] = []
    abs_download = os.path.abspath(download_dir)
    os.makedirs(abs_download, exist_ok=True)

    try:
        if "transaction" not in page.url.lower():
            await page.goto(f"{MEROSHARE_URL}#/transaction", wait_until="domcontentloaded")
            await asyncio.sleep(3)

        await page.wait_for_selector(".transaction-radio-btn", timeout=10_000)
        date_radio = page.locator("#radio-range")
        await date_radio.wait_for(state="attached", timeout=10_000)
        await date_radio.evaluate("el => el.scrollIntoView({block: 'center'})")
        await asyncio.sleep(0.3)
        await date_radio.evaluate("el => el.click()")
        await asyncio.sleep(1)

        await page.wait_for_selector("div.button-grouping", timeout=10_000)

        try:
            csv_button = page.locator(
                "xpath=//div[contains(@class,'button-grouping')]"
                "//button[contains(.,'CSV')]"
            ).first
            await csv_button.wait_for(state="visible", timeout=10_000)
        except PWTimeoutError:
            csv_button = page.locator(
                "xpath=//div[contains(@class,'button-grouping')]"
                "//button[.//i[contains(@class,'msi-download-csv')]]"
            ).first
            await csv_button.wait_for(state="visible", timeout=10_000)

        await csv_button.evaluate("el => el.scrollIntoView({block: 'center'})")
        await asyncio.sleep(0.3)

        async with page.expect_download(timeout=90_000) as download_info:
            await csv_button.evaluate("el => el.click()")
        download = await download_info.value
        suggested = download.suggested_filename
        if not suggested or not suggested.lower().endswith(".csv"):
            suggested = "meroshare_transactions.csv"
        dest = os.path.join(abs_download, suggested)
        await download.save_as(dest)

        df = pd.read_csv(dest)
        try:
            os.remove(dest)
        except OSError:
            pass
        df.columns = df.columns.str.strip()

        for _, row in df.iterrows():
            if "total" in str(row.values).lower():
                continue
            record = row.to_dict()
            record = {k: (str(v) if pd.notna(v) else "") for k, v in record.items()}
            records.append(record)

    except Exception as e:
        logger.exception("[error] Scraping error: %s", e)

    return records


def _tx_csv_balance_series(df: pd.DataFrame) -> pd.Series:
    """Current units per Scrip: last row per symbol after sorting by S.N descending (newest last)."""
    work = df.copy()
    work.columns = work.columns.str.strip()
    # MeroShare sometimes exports "S.N." instead of "S.N".
    if "S.N" not in work.columns and "S.N." in work.columns:
        work = work.rename(columns={"S.N.": "S.N"})
    if "Scrip" not in work.columns or "S.N" not in work.columns:
        return pd.Series(dtype=float)
    mask = ~work.apply(
        lambda r: "total" in str(r.values).lower(), axis=1
    )
    work = work.loc[mask].copy()
    work["_sn"] = pd.to_numeric(work["S.N"], errors="coerce")
    work = work.dropna(subset=["_sn"])
    work["Scrip"] = work["Scrip"].astype(str).str.strip()
    work = work[work["Scrip"] != ""]
    work = work.sort_values("_sn", ascending=False)
    bal_col = "Balance After Transaction"
    if bal_col not in work.columns:
        return pd.Series(dtype=float)

    def _bal(v: object) -> float:
        if v is None or (isinstance(v, float) and pd.isna(v)):
            return 0.0
        s = str(v).strip()
        if s in ("", "-", "nan"):
            return 0.0
        try:
            return float(s.replace(",", ""))
        except ValueError:
            return 0.0

    work["_bal"] = work[bal_col].map(_bal)
    last = work.groupby("Scrip", sort=False).last()
    return last["_bal"]


def open_scrips_from_transaction_records(records: List[Dict[str, str]]) -> List[str]:
    """Scrips with balance > 0 from in-memory transaction rows (same logic as MeroShare export)."""
    if not records:
        return []
    df = pd.DataFrame(records)
    bal = _tx_csv_balance_series(df)
    open_syms = bal[bal > 0].index.tolist()
    return sorted(open_syms, key=str.upper)


async def _find_purchase_script_input(page: Page):
    """Locate the scrip field on My Purchase Source (name=script or fallbacks)."""
    selectors = [
        'input[name="script"]',
        '[name="script"]',
        '[name="scrip"]',
        'input[name="scrip"]',
    ]
    last_err: Optional[Exception] = None
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            await loc.wait_for(state="visible", timeout=10_000)
            if await loc.is_visible():
                return loc
        except Exception as e:
            last_err = e
            continue
    raise RuntimeError(
        f"Could not find purchase scrip input (tried script/scrip). Last error: {last_err}"
    )


async def _clear_purchase_input(loc) -> None:
    """Clear scrip field; JS + events for SPA frameworks, then keyboard clear."""
    try:
        await loc.evaluate(
            """el => {
            el.value='';
            el.dispatchEvent(new Event('input',{bubbles:true}));
            el.dispatchEvent(new Event('change',{bubbles:true}));
        }"""
        )
    except Exception:
        pass
    try:
        await loc.click()
        mod = "Meta" if sys.platform == "darwin" else "Control"
        await loc.press(f"{mod}+A")
        await loc.press("Backspace")
    except Exception:
        pass
    await loc.fill("")


async def _find_purchase_result_tables(page: Page, timeout: float = 28.0):
    """
    Wait for result tables after Search. Results often load asynchronously; a short
    fixed sleep misses them. Try Bootstrap table class variants, then any visible
    <table> with rows.
    """
    selectors = [
        "table.table",
        "table.table-striped",
        "table.table-bordered",
        "table.table-hover",
        "table.table-sm",
        ".table-responsive table",
        "div.table-responsive table",
    ]
    deadline = time.time() + timeout
    while time.time() < deadline:
        for sel in selectors:
            loc = page.locator(sel)
            n = await loc.count()
            visible = []
            for i in range(n):
                item = loc.nth(i)
                if await item.is_visible():
                    visible.append(item)
            if visible:
                return visible
        await asyncio.sleep(0.4)

    fallback = []
    tables = page.locator("table")
    n = await tables.count()
    for i in range(n):
        t = tables.nth(i)
        if not await t.is_visible():
            continue
        rows = t.locator("tr")
        if await rows.count() >= 1:
            fallback.append(t)
    return fallback


async def scrape_purchase_sources(
    page: Page,
    scrips: List[str],
    *,
    pause_sec: float = 1.5,
    progress_callback: Optional[ProgressCallback] = None,
) -> List[Dict[str, str]]:
    """For each scrip, search My Purchase Source; each result table maps to canonical purchase rows."""
    all_rows: List[Dict[str, str]] = []
    await page.goto(f"{MEROSHARE_URL}#/purchase", wait_until="domcontentloaded")
    await asyncio.sleep(2.5)

    try:
        await _find_purchase_script_input(page)
    except Exception as e:
        logger.error("[error] Purchase page did not load expected input: %s", e)
        return all_rows

    to_scrape = [str(s).strip() for s in scrips if str(s).strip()]
    for i, sym in enumerate(to_scrape, start=1):
        if to_scrape:
            progress = 60 + int((i - 1) * 18 / len(to_scrape))
            _emit_progress(
                progress_callback,
                progress,
                f"Processing purchase sources ({i}/{len(to_scrape)}): {sym}",
            )
        logger.info(
            "[info] Scraping purchase source for scrip %s/%s: %s",
            i,
            len(to_scrape),
            sym,
        )
        try:
            inp = await _find_purchase_script_input(page)
            await _clear_purchase_input(inp)
            await asyncio.sleep(0.15)
            await inp.fill(sym)

            try:
                search_btn = page.locator(
                    "xpath=//button[contains(., 'Search') or contains(., 'SEARCH')]"
                ).first
                await search_btn.wait_for(state="visible", timeout=10_000)
            except PWTimeoutError:
                search_btn = page.locator(
                    "button.btn[type='submit'], input[type='submit']"
                ).first
                await search_btn.wait_for(state="visible", timeout=10_000)

            await search_btn.evaluate("el => el.scrollIntoView({block: 'center'})")
            await asyncio.sleep(0.2)
            await search_btn.evaluate("el => el.click()")
            await asyncio.sleep(0.45)

            tables = await _find_purchase_result_tables(page, timeout=28.0)
            dfs: List[pd.DataFrame] = []
            for table in tables:
                html = await table.evaluate("el => el.outerHTML") or ""
                if not html.strip():
                    continue
                try:
                    parsed = pd.read_html(io.StringIO(html))
                except (ValueError, ImportError) as parse_err:
                    logger.warning(
                        "[warn] read_html failed for %r: %s", sym, parse_err
                    )
                    continue
                if parsed:
                    tdf = parsed[0]
                    tdf.columns = tdf.columns.str.strip()
                    dfs.append(tdf)

            if not dfs:
                logger.warning(
                    "[warn] No parseable purchase tables for scrip %r "
                    "(after waiting for table selectors)",
                    sym,
                )
                await asyncio.sleep(pause_sec)
                continue
            for tdf in dfs:
                all_rows.extend(_normalize_purchase_table_df(tdf, sym))

        except Exception as e:
            logger.warning(
                "[warn] Purchase source scrape failed for %r: %s", sym, e
            )
        await asyncio.sleep(pause_sec)
    return all_rows


def _portfolio_header_key(name: object) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(name).strip().lower())


def _portfolio_pick_col(df: pd.DataFrame, *keys: str) -> Optional[str]:
    idx = {_portfolio_header_key(c): c for c in df.columns}
    for key in keys:
        if key in idx:
            return idx[key]
    return None


async def scrape_portfolio_ltp(
    page: Page,
    scrips: List[str],
) -> List[Dict[str, str]]:
    """Scrape portfolio table and return latest LTP for requested scrips."""
    out_by_scrip: Dict[str, Dict[str, str]] = {}
    want = {str(s).strip().upper() for s in scrips if str(s).strip()}
    if not want:
        return []

    await page.goto(f"{MEROSHARE_URL}#/portfolio", wait_until="domcontentloaded")
    await asyncio.sleep(3)

    tables = await _find_purchase_result_tables(page, timeout=20.0)
    dfs: List[pd.DataFrame] = []
    for table in tables:
        html = await table.evaluate("el => el.outerHTML") or ""
        if not html.strip():
            continue
        try:
            parsed = pd.read_html(io.StringIO(html))
        except (ValueError, ImportError):
            continue
        for df in parsed:
            df.columns = df.columns.map(lambda c: str(c).strip())
            dfs.append(df)

    for df in dfs:
        scrip_col = _portfolio_pick_col(df, "scrip")
        ltp_col = _portfolio_pick_col(
            df,
            "lasttransactionpriceltp",
            "lasttransactionprice",
            "ltp",
        )
        if scrip_col is None or ltp_col is None:
            continue
        for _, row in df.iterrows():
            if "total" in str(row.values).lower():
                continue
            scrip = str(row.get(scrip_col, "")).strip()
            if not scrip:
                continue
            scrip_u = scrip.upper()
            if scrip_u not in want:
                continue
            ltp = _purchase_parse_float(row.get(ltp_col))
            if ltp is None:
                continue
            out_by_scrip[scrip_u] = {"Scrip": scrip, "LTP": str(ltp)}

    return list(out_by_scrip.values())


def _purchase_col_index(df: pd.DataFrame) -> Dict[str, str]:
    """Lowercase stripped header -> original column name."""
    return {str(c).strip().lower(): c for c in df.columns}


def _purchase_pick_col(cmap: Dict[str, str], *candidates: str) -> Optional[str]:
    for name in candidates:
        key = name.strip().lower()
        if key in cmap:
            return cmap[key]
    return None


def _purchase_cell_str(row: pd.Series, col: Optional[str]) -> str:
    if col is None or col not in row.index:
        return ""
    v = row[col]
    if pd.isna(v):
        return ""
    s = str(v).strip()
    if s.lower() == "nan":
        return ""
    return s


def _purchase_parse_float(val: object) -> Optional[float]:
    if val is None or (isinstance(val, float) and pd.isna(val)):
        return None
    s = str(val).strip()
    if s in ("", "-", "nan"):
        return None
    try:
        return float(s.replace(",", ""))
    except ValueError:
        return None


def _purchase_format_quantity(q: float) -> str:
    if abs(q - round(q)) < 1e-9:
        return str(int(round(q)))
    t = f"{q:.10f}".rstrip("0").rstrip(".")
    return t if t else "0"


def _purchase_format_rate(r: float) -> str:
    return _purchase_format_quantity(r)


def _canonical_purchase_source(raw: str) -> str:
    t = (raw or "").strip()
    if not t:
        return "ON_MARKET"
    return t.upper().replace("-", "_")


def _normalize_purchase_table_df(
    df: pd.DataFrame, query_scrip: str
) -> List[Dict[str, str]]:
    """
    Map one parsed HTML table to canonical purchase fields (no wide concat).
    """
    df = df.copy()
    df.columns = df.columns.str.strip()
    cmap = _purchase_col_index(df)

    scrip_col = _purchase_pick_col(cmap, "scrip")
    date_col = _purchase_pick_col(cmap, "transaction date")
    qty_tq = _purchase_pick_col(cmap, "transaction quantity")
    qty_generic = _purchase_pick_col(cmap, "quantity")
    qty_wacc = _purchase_pick_col(cmap, "wacc calculated quantity")
    rate_detail = _purchase_pick_col(cmap, "rate")
    rate_wacc = _purchase_pick_col(cmap, "wacc rate")
    src_col = _purchase_pick_col(cmap, "purchase source")

    qty_candidates = [
        c
        for c in (qty_tq, qty_wacc, qty_generic)
        if c is not None
    ]
    seen: Set[str] = set()
    qty_cols_ordered: List[str] = []
    for c in qty_candidates:
        if c not in seen:
            seen.add(c)
            qty_cols_ordered.append(c)

    out: List[Dict[str, str]] = []
    sym = str(query_scrip).strip()

    for _, row in df.iterrows():
        if "total" in str(row.values).lower():
            continue

        scrip = _purchase_cell_str(row, scrip_col) or sym
        tx_date = _purchase_cell_str(row, date_col)

        qty_raw: Optional[float] = None
        for qc in qty_cols_ordered:
            q = _purchase_parse_float(row[qc])
            if q is not None and q > 0:
                qty_raw = q
                break
        if qty_raw is None or qty_raw <= 0:
            continue

        rate_s = ""
        r: Optional[float] = None
        if rate_detail is not None:
            r = _purchase_parse_float(row[rate_detail])
        if r is None and rate_wacc is not None:
            r = _purchase_parse_float(row[rate_wacc])
        if r is not None:
            rate_s = _purchase_format_rate(r)

        src = _canonical_purchase_source(_purchase_cell_str(row, src_col))

        out.append(
            {
                "Scrip": scrip,
                "Transaction Date": tx_date,
                "Quantity": _purchase_format_quantity(qty_raw),
                "Rate": rate_s,
                "Purchase Source": src,
            }
        )

    return out


def _purchase_tx_date_index(
    tx_records: List[Dict[str, str]],
) -> Dict[Tuple[str, str], List[str]]:
    """
    Map (scrip_upper, quantity_str) -> transaction dates (Credit Quantity match).
    quantity_str normalized like _purchase_format_quantity for lookup.
    """
    idx: Dict[Tuple[str, str], List[str]] = defaultdict(list)
    for rec in tx_records:
        scrip = str(rec.get("Scrip", "")).strip()
        if not scrip:
            continue
        cq = _purchase_parse_float(rec.get("Credit Quantity", ""))
        if cq is None or cq <= 0:
            continue
        date = str(rec.get("Transaction Date", "")).strip()
        if not date:
            continue
        qkey = _purchase_format_quantity(cq)
        idx[(scrip.upper(), qkey)].append(date)
    return {k: sorted(set(v)) for k, v in idx.items()}


def _purchase_fill_dates_from_transactions(
    purchase_rows: List[Dict[str, str]],
    tx_records: Optional[List[Dict[str, str]]],
) -> None:
    if not tx_records:
        return
    index = _purchase_tx_date_index(tx_records)
    for rec in purchase_rows:
        d = (rec.get("Transaction Date") or "").strip()
        if d:
            continue
        scrip = (rec.get("Scrip") or "").strip()
        qty = (rec.get("Quantity") or "").strip()
        if not scrip or not qty:
            continue
        qf = _purchase_parse_float(qty)
        if qf is None or qf <= 0:
            continue
        qkey = _purchase_format_quantity(qf)
        dates = index.get((scrip.upper(), qkey))
        if not dates:
            continue
        rec["Transaction Date"] = dates[0]


def finalize_purchase_sources_rows(
    records: List[Dict[str, str]],
    transaction_records: Optional[List[Dict[str, str]]],
) -> Tuple[List[Dict[str, str]], str]:
    """Canonical purchase rows (no scraped_at column) and scrape timestamp ISO string."""
    rows = [dict(r) for r in records]
    _purchase_fill_dates_from_transactions(rows, transaction_records)
    ts = dt.datetime.now(dt.timezone.utc).astimezone()
    scraped = ts.isoformat(timespec="seconds")
    finalized: List[Dict[str, str]] = []
    for r in rows:
        src = _canonical_purchase_source(r.get("Purchase Source", ""))
        finalized.append(
            {
                "Scrip": (r.get("Scrip") or "").strip(),
                "Transaction Date": (r.get("Transaction Date") or dt.date.today().isoformat()).strip(),
                "Quantity": (r.get("Quantity") or "").strip(),
                "Rate": (r.get("Rate") or "").strip(),
                "Purchase Source": src,
            }
        )
    return finalized, scraped


class ScraperError(Exception):
    """Raised when the MeroShare scrape cannot complete successfully."""


async def async_run_scraper(
    user_id: str,
    *,
    headless: bool = True,
    progress_callback: Optional[ProgressCallback] = None,
) -> None:
    """
    Load credentials for user_id, run Playwright scrape, upsert transactions and purchase_sources.
    Raises ScraperError on expected failures; may propagate other exceptions from I/O or Playwright.
    """
    _emit_progress(progress_callback, 5, "Starting scraper")
    try:
        creds = fetch_meroshare_credentials(user_id)
    except ValueError as e:
        raise ScraperError(str(e)) from e
    except Exception as e:
        raise ScraperError(
            "Could not load or decrypt credentials (check ENCRYPTION_KEY, Supabase env): "
            f"{e}"
        ) from e

    tmp_download = tempfile.mkdtemp(prefix="meroshare_tx_dl_")
    os.makedirs(os.path.abspath(tmp_download), exist_ok=True)
    try:
        async with async_playwright() as p:
            _emit_progress(progress_callback, 10, "Launching browser")
            launch_kwargs = {
                "headless": headless,
                "args": ["--no-sandbox", "--disable-dev-shm-usage"],
            }
            chrome_bin = os.environ.get("CHROME_BIN", "").strip()
            if chrome_bin:
                launch_kwargs["executable_path"] = chrome_bin

            browser = await p.chromium.launch(**launch_kwargs)
            context = await browser.new_context(
                accept_downloads=True,
                user_agent=MEROSHARE_USER_AGENT,
                viewport={"width": 1200, "height": 1200},
                ignore_https_errors=True,
            )
            page = await context.new_page()
            try:
                _emit_progress(progress_callback, 20, "Logging into MeroShare")
                logger.info("[info] Logging into MeroShare with DP: %s", creds.dp_id)
                scraped_at = (
                    dt.datetime.now(dt.timezone.utc)
                    .astimezone()
                    .isoformat(timespec="seconds")
                )
                uid = user_id

                if not await login_meroshare(
                    page,
                    creds.username,
                    creds.password,
                    creds.dp_id,
                    after_login="transaction",
                ):
                    raise ScraperError("Login failed")
                logger.info("[info] Login successful, scraping transactions...")
                _emit_progress(progress_callback, 40, "Fetching transactions")
                records = await scrape_transactions(page, tmp_download)
                if not records:
                    raise ScraperError("No transactions data found")
                logger.info(
                    "[info] Transactions: scraped %s row(s) from MeroShare",
                    len(records),
                )
                tx_payload = transactions_records_to_payload(
                    uid, records, scraped_at
                )
                logger.info(
                    "[info] Transactions: %s row(s) in DB payload "
                    "(after filtering totals/empty scrip)",
                    len(tx_payload),
                )
                upsert_transactions(tx_payload)

                purchase_rows = None
                ps_payload = None
                ltp_rows = None
                ltp_payload = None
                open_syms = open_scrips_from_transaction_records(records)
                if not open_syms:
                    logger.warning(
                        "[warn] No open positions in transaction data; "
                        "skipping purchase source"
                    )
                    _emit_progress(
                        progress_callback,
                        80,
                        "No open positions; skipping portfolio/LTP",
                    )
                    _emit_progress(progress_callback, 90, "Saving/upserting data")
                else:
                    _emit_progress(progress_callback, 60, "Fetching purchase sources")
                    logger.info(
                        "[info] Scraping purchase source for %s open scrip(s)...",
                        len(open_syms),
                    )
                    purchase_rows = await scrape_purchase_sources(
                        page,
                        open_syms,
                        progress_callback=progress_callback,
                    )
                    logger.info(
                        "[info] Purchase sources: scraped %s row(s) from MeroShare",
                        len(purchase_rows),
                    )
                    if purchase_rows:
                        fin, _ = finalize_purchase_sources_rows(
                            purchase_rows, records
                        )
                        ps_payload = finalized_purchase_rows_to_payload(
                            uid, fin, scraped_at
                        )
                        logger.info(
                            "[info] Purchase sources: finalized %s row(s), "
                            "DB payload %s row(s)",
                            len(fin),
                            len(ps_payload),
                        )
                        if len(fin) > 0 and len(ps_payload) == 0:
                            logger.warning(
                                "[warn] Purchase rows were finalized but none matched "
                                "the DB payload (check transaction dates, quantity, and rate)."
                            )
                        upsert_purchase_sources(ps_payload)
                    else:
                        logger.warning("[warn] No purchase source rows collected")

                    _emit_progress(progress_callback, 80, "Fetching portfolio/LTP")
                    logger.info(
                        "[info] Scraping portfolio LTP for %s open scrip(s)...",
                        len(open_syms),
                    )
                    ltp_rows = await scrape_portfolio_ltp(page, open_syms)
                    logger.info(
                        "[info] Portfolio LTP: scraped %s row(s) from MeroShare",
                        len(ltp_rows),
                    )
                    ltp_payload = scrip_ltp_rows_to_payload(uid, ltp_rows, scraped_at)
                    _emit_progress(progress_callback, 90, "Saving/upserting data")
                    upsert_scrip_ltp(ltp_payload)

                summary = (
                    f"[info] Scrape summary: transactions {len(records)} scraped → "
                    f"{len(tx_payload)} upserted"
                )
                if open_syms:
                    pr = len(purchase_rows) if purchase_rows is not None else 0
                    pu = len(ps_payload) if ps_payload is not None else 0
                    lr = len(ltp_rows) if ltp_rows is not None else 0
                    lu = len(ltp_payload) if ltp_payload is not None else 0
                    summary += (
                        f"; purchase {pr} scraped → {pu} upserted"
                        f"; ltp {lr} scraped → {lu} upserted"
                    )
                logger.info("%s", summary)

                if creds.crn and creds.transaction_pin:
                    _emit_progress(
                        progress_callback, 95, "Applying for ASBA IPO listings"
                    )
                    try:
                        applied = await apply_asba_ipo_listings(
                            page,
                            context,
                            crn=creds.crn,
                            transaction_pin=creds.transaction_pin,
                            progress_callback=(
                                (lambda p, m: _asba_progress_after_scrape(
                                    progress_callback, p, m
                                ))
                                if progress_callback
                                else None
                            ),
                        )
                        logger.info(
                            "[info] ASBA apply after scrape: %s application(s) submitted",
                            len(applied),
                        )
                        send_ipo_applied_email(creds.notify_email, applied, ASBA_KITTA)
                    except Exception as e:
                        logger.warning(
                            "[warn] ASBA apply after scrape failed (scrape data saved): %s",
                            e,
                        )
                else:
                    logger.info(
                        "[info] Skipping ASBA apply after scrape: "
                        "save CRN and transaction PIN in meroshare_credentials"
                    )

                _emit_progress(progress_callback, 100, "Completed")
            finally:
                await browser.close()
    finally:
        shutil.rmtree(tmp_download, ignore_errors=True)


async def async_run_asba_apply(
    user_id: str,
    *,
    headless: bool = True,
    progress_callback: Optional[ProgressCallback] = None,
) -> None:
    """
    Load credentials for user_id, log into MeroShare, and apply for IPO listings on ASBA.
    Raises ScraperError on expected failures.
    """
    _emit_progress(progress_callback, 5, "Starting ASBA apply")
    try:
        creds = fetch_meroshare_asba_credentials(user_id)
    except ValueError as e:
        raise ScraperError(str(e)) from e
    except Exception as e:
        raise ScraperError(
            "Could not load or decrypt credentials (check ENCRYPTION_KEY, Supabase env): "
            f"{e}"
        ) from e

    try:
        async with async_playwright() as p:
            _emit_progress(progress_callback, 10, "Launching browser")
            launch_kwargs = {
                "headless": headless,
                "args": ["--no-sandbox", "--disable-dev-shm-usage"],
            }
            chrome_bin = os.environ.get("CHROME_BIN", "").strip()
            if chrome_bin:
                launch_kwargs["executable_path"] = chrome_bin

            browser = await p.chromium.launch(**launch_kwargs)
            context = await browser.new_context(
                accept_downloads=True,
                user_agent=MEROSHARE_USER_AGENT,
                viewport={"width": 1200, "height": 1200},
                ignore_https_errors=True,
            )
            page = await context.new_page()
            try:
                _emit_progress(progress_callback, 20, "Logging into MeroShare")
                logger.info("[info] Logging into MeroShare with DP: %s", creds.dp_id)
                if not await login_meroshare(
                    page,
                    creds.username,
                    creds.password,
                    creds.dp_id,
                    after_login="asba",
                ):
                    raise ScraperError("Login failed")
                logger.info("[info] Login successful, scanning ASBA listings...")
                _emit_progress(progress_callback, 35, "Scanning ASBA IPO listings")
                applied = await apply_asba_ipo_listings(
                    page,
                    context,
                    crn=creds.crn or "",
                    transaction_pin=creds.transaction_pin or "",
                    progress_callback=progress_callback,
                )
                logger.info(
                    "[info] ASBA apply finished: %s application(s) submitted", len(applied)
                )
                send_ipo_applied_email(creds.notify_email, applied, ASBA_KITTA)
                _emit_progress(
                    progress_callback,
                    100,
                    f"Completed ({len(applied)} IPO application(s) submitted)",
                )
            finally:
                await browser.close()
    except ScraperError:
        raise
    except Exception as e:
        raise ScraperError(f"ASBA apply failed: {e}") from e


def run_asba_apply(
    user_id: str,
    *,
    headless: bool = True,
    progress_callback: Optional[ProgressCallback] = None,
) -> None:
    asyncio.run(
        async_run_asba_apply(
            user_id,
            headless=headless,
            progress_callback=progress_callback,
        )
    )


def run_scraper(
    user_id: str,
    *,
    headless: bool = True,
    progress_callback: Optional[ProgressCallback] = None,
) -> None:
    try:
        asyncio.run(
            async_run_scraper(
                user_id,
                headless=headless,
                progress_callback=progress_callback,
            )
        )
    except Exception as e:
        # A broken transaction scrape must not cost the user an IPO: ASBA runs last in
        # the scrape, so retry it alone. Login failures would just fail again; skip those.
        if "Login failed" in str(e):
            raise
        logger.warning(
            "[warn] Scrape failed for user_id=%s (%s); trying ASBA apply alone", user_id, e
        )
        try:
            run_asba_apply(user_id, headless=headless)
        except Exception as asba_err:
            logger.warning("[warn] ASBA-only fallback failed: %s", asba_err)
        raise


def main():
    parser = argparse.ArgumentParser(
        description=(
            "Scrape MeroShare and upsert into Supabase: export transaction history in-browser, "
            "upsert transactions, then scrape My Purchase Source for open scrips. "
            "Pass --user-id or --all-credential-users. Purchase rows come from HTML tables."
        )
    )
    scope = parser.add_mutually_exclusive_group(required=True)
    scope.add_argument(
        "--user-id",
        metavar="UUID",
        help=(
            "Supabase auth user id: load MeroShare credentials from meroshare_credentials, "
            "decrypt password (ENCRYPTION_KEY), upsert transactions and purchase_sources"
        ),
    )
    scope.add_argument(
        "--all-credential-users",
        action="store_true",
        help="Run the scraper once for each user_id in meroshare_credentials",
    )
    scope.add_argument(
        "--test-email",
        metavar="USERNAME",
        help="Send a test IPO email to this MeroShare username's notify_email (no MeroShare login)",
    )
    parser.add_argument(
        "--no-headless",
        action="store_true",
        help="Run Chrome in visible mode",
    )
    parser.add_argument(
        "--asba",
        action="store_true",
        help="Apply for IPO listings on MeroShare ASBA instead of scraping transactions",
    )

    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(message)s",
        stream=sys.stderr,
        force=True,
    )

    if args.test_email:
        from supabase_client import supabase

        rows = (
            supabase.table("meroshare_credentials")
            .select("notify_email")
            .eq("username", args.test_email)
            .execute()
            .data
        )
        to = rows[0].get("notify_email") if rows else None
        if not to:
            logger.error("[error] No notify_email saved for username %s", args.test_email)
            sys.exit(1)
        if not send_ipo_applied_email(to, ["TEST Company Ltd"], ASBA_KITTA):
            logger.error("[error] Test email not sent (check SENDGRID_* secrets)")
            sys.exit(1)
        return

    headless = not args.no_headless
    runner = run_asba_apply if args.asba else run_scraper
    task_label = "ASBA apply" if args.asba else "scrape"

    if args.all_credential_users:
        user_ids = list_meroshare_credential_user_ids()
        if not user_ids:
            logger.info(
                "[info] No rows in meroshare_credentials; nothing to %s (exit 0)",
                task_label,
            )
            return
        failed = 0
        for uid in user_ids:
            logger.info("[info] Starting %s for user_id=%s", task_label, uid)
            try:
                runner(uid, headless=headless)
            except ScraperError as e:
                logger.error("[error] user_id=%s: %s", uid, e)
                failed += 1
            except Exception as e:
                logger.exception("[error] user_id=%s: %s", uid, e)
                failed += 1
        if failed:
            logger.error(
                "[error] Batch finished with %s failure(s) out of %s user(s)",
                failed,
                len(user_ids),
            )
            sys.exit(1)
        return

    try:
        runner(args.user_id, headless=headless)
    except ScraperError as e:
        logger.error("[error] %s", e)
        sys.exit(1)


if __name__ == "__main__":
    main()
