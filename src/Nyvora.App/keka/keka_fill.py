#!/usr/bin/env python3
"""
Fills one day on your Keka "All Timesheets" page (the weekly grid). It NEVER submits the week.

What it does, the way you do it by hand:
  1. opens the timesheet address (Edge, with its own saved sign-in),
  2. adds the project / work item row with "+ Add Time Entry" if this week does not have it yet,
  3. types the hours in that day's cell and the comment (Keka requires one),
  4. presses Save (only with --save) and waits for "Timesheet saved successfully".
"Submit weekly timesheet" is never clicked.

Exit codes (Nyvora reads these):
  0  done            10  sign in needed      11  page changed (something was not found)
  13 something else  14  playwright is not installed  15  the Edge profile is in use (close its window)

Needs the playwright package. Nyvora installs it into its own Python environment the first time (no browser download: it uses Edge).
"""
import argparse
import datetime
import json
import pathlib
import re
import sys
import time
from urllib.parse import urlparse

OK, SIGN_IN, CHANGED, FAILED, NO_PLAYWRIGHT, PROFILE_BUSY = 0, 10, 11, 13, 14, 15
SIGNED_OUT_WORDS = ("login", "signin", "sign-in", "microsoftonline", "accounts.google", "okta", "/auth", "sso")
MONTHS = ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]
WEEKDAYS = ["MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN"]


class Log:
    def __init__(self, folder):
        self.path = pathlib.Path(folder) / "keka.log"
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def __call__(self, msg):
        line = f"{datetime.datetime.now():%Y-%m-%d %H:%M:%S} {msg}"
        print(line, flush=True)
        try:
            with self.path.open("a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass


def finish(code, log, note=""):
    if note:
        log(note)
    print(f"RESULT {code}", flush=True)
    return code


def signed_out(page, host):
    url = page.url.lower()
    if urlparse(page.url).hostname != host or any(w in url for w in SIGNED_OUT_WORDS):
        return True
    try:
        return page.locator("input[type=password]").first.is_visible(timeout=1500)
    except Exception:
        return False


def hours_text(hours):
    """8 -> '8', 7.5 -> '7:30' (Keka shows hours as H:MM)."""
    h = float(hours)
    whole, minutes = int(h), int(round((h - int(h)) * 60))
    return str(whole) if minutes == 0 else f"{whole}:{minutes:02d}"


def day_header(page, date):
    """The column header cell for the date ('18 NOV' over 'WED'): the smallest visible element holding both."""
    # No word boundary after the month: the date and the weekday can run together in the page text ("18 NOVWED").
    pattern = re.compile(rf"(?<!\d)0?{date.day}\s*{MONTHS[date.month - 1]}", re.I)
    cells = page.locator("div,th,td,span,p").filter(has_text=pattern).filter(has_text=re.compile(WEEKDAYS[date.weekday()], re.I))
    best = None
    for i in range(min(cells.count(), 150)):
        el = cells.nth(i)
        try:
            if not el.is_visible():
                continue
            box = el.bounding_box()
        except Exception:
            continue
        if not box or box["width"] < 20 or box["width"] > 260:
            continue
        # The grid's header is the topmost match. (The "Comment Summary" list lower on the page also says "Fri, 20 Nov"
        # once the day has an entry, and it is a smaller element, so size must not decide.)
        if best is None or box["y"] < best[0]:
            best = (box["y"], el)
    if best is None:
        return None
    best[1].scroll_into_view_if_needed()  # the grid scrolls sideways
    return best[1].bounding_box()


# Keka's "Add Time Entry" list and other pop-up lists. A match inside one is never a grid row.
POPUP = "[data-nyvora-list], bs-dropdown-container, .dropdown-menu, [role=listbox], [role=menu], .cdk-overlay-container"


def in_popup(el):
    try:
        return bool(el.evaluate("(e, sel) => !!e.closest(sel)", POPUP))
    except Exception:
        return False


def work_item_row(page, text, below_y):
    """The visible work item title in the grid (not the dropdown): its box, or None."""
    found = page.get_by_text(text, exact=False)
    best = None
    for i in range(min(found.count(), 20)):
        el = found.nth(i)
        try:
            # Right after the work item is chosen the list can still be open and show the same words: that is not the row.
            if not el.is_visible() or in_popup(el):
                continue
            box = el.bounding_box()
        except Exception:
            continue
        if box and box["y"] > below_y and (best is None or box["y"] < best["y"]):
            best = box
    return best


def wait_for_row(page, text, below_y, seconds=10):
    """The grid's rows arrive a moment after its header: look for up to `seconds` before deciding the row is missing."""
    end = time.time() + seconds
    while True:
        row = work_item_row(page, text, below_y)
        if row or time.time() >= end:
            return row
        time.sleep(0.5)


def open_comment(page, column_x, row_y):
    """Click the 'Comment' label nearest to the day's column, below the row. True if one was clicked."""
    labels = page.get_by_text(re.compile(r"^\s*comment\s*$", re.I))
    best = None
    for i in range(min(labels.count(), 30)):
        el = labels.nth(i)
        try:
            if not el.is_visible():
                continue
            box = el.bounding_box()
        except Exception:
            continue
        if not box or box["y"] < row_y - 5:
            continue
        distance = abs(box["x"] + box["width"] / 2 - column_x)
        if best is None or distance < best[0]:
            best = (distance, el)
    if best is None:
        return False
    best[1].click()
    return True


def inventory(page):
    try:
        return page.evaluate(
            """() => [...document.querySelectorAll('input,textarea,select,button')]
                .filter(e => e.offsetParent !== null)
                .map(e => [e.tagName, e.type || '', e.getAttribute('aria-label') || '', e.placeholder || '',
                           (e.innerText || '').trim().slice(0, 40)].join(' | ')).slice(0, 60)"""
        )
    except Exception:
        return []


def changed(page, log, args, why):
    shot = pathlib.Path(args.log_dir) / "keka-last.png"
    try:
        page.screenshot(path=str(shot))
    except Exception:
        pass
    log(why)
    try:
        menu = page.locator("[data-nyvora-list], bs-dropdown-container")
        if menu.count() and menu.first.is_visible():
            log("Open list says: " + " / ".join(menu.first.inner_text().split())[:400])
            log("Open list html: " + menu.first.evaluate("e => e.outerHTML")[:1500])
    except Exception:
        pass
    log("Things on the page:")
    for line in inventory(page):
        log("   " + line)
    return finish(CHANGED, log, f"Screenshot: {shot}")


def visible_boxes(loc, limit=20):
    """Visible matches of a locator with their boxes, in page order."""
    out = []
    for i in range(min(loc.count(), limit)):
        el = loc.nth(i)
        try:
            if el.is_visible():
                box = el.bounding_box()
                if box:
                    out.append((el, box))
        except Exception:
            continue
    return out


def press(page, el, box):
    """Click an element; if another element sits on top of it (Keka's dropdown rows do), click its spot with the mouse."""
    try:
        el.click(timeout=3000)
    except Exception:
        page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)


# From the list's search box, walk up to the box that holds the whole list and tag it, so every later look stays inside it.
TAG_LIST = r"""
(input) => {
  document.querySelectorAll('[data-nyvora-list]').forEach(e => e.removeAttribute('data-nyvora-list'));
  const named = /(dropdown|popover|overlay|modal|picker|menu)/i;
  const ir = input.getBoundingClientRect();
  let e = input.parentElement, fallback = null;
  while (e && e !== document.body) {
    const tag = e.tagName.toLowerCase(), role = e.getAttribute('role') || '', cls = (e.getAttribute('class') || '');
    const r = e.getBoundingClientRect();
    const big = r.height > ir.height + 60; // the search box's own wrapper is not the list
    if (tag === 'bs-dropdown-container' || ((role === 'dialog' || role === 'listbox' || role === 'menu' || named.test(cls)) && big)) {
      e.setAttribute('data-nyvora-list', '1');
      return tag + (cls ? '.' + cls.trim().split(/\s+/).join('.') : '');
    }
    if (!fallback && r.height > ir.height + 120) fallback = e;
    e = e.parentElement;
  }
  if (!fallback) return null;
  fallback.setAttribute('data-nyvora-list', '1');
  return 'panel ' + fallback.tagName.toLowerCase();
}
"""


def find_list(page, fields):
    """The opened Add Time Entry list (found from its own search box, whatever Keka wraps it in), or None."""
    names = [fields["project_search_placeholder"], fields.get("work_item_search_placeholder", "Search work items")]
    for name in names:
        for el, _ in visible_boxes(page.get_by_placeholder(name, exact=True)):
            try:
                found = el.evaluate(TAG_LIST)
            except Exception:
                found = None
            if found:
                return page.locator("[data-nyvora-list]").first, found
    return None, None


def open_add_menu(page, fields, log):
    """Click 'Add Time Entry' and wait for its list. Tries the text, then its button, then a plain mouse click, but
    never clicks again once the list is open (a second click closes it)."""
    label = fields["add_entry"]
    menu, what = find_list(page, fields)
    if menu is not None:
        return menu
    spots = visible_boxes(page.get_by_text(label, exact=False))
    if not spots:
        return None
    el, box = spots[0]
    attempts = [
        lambda: el.click(timeout=3000),
        lambda: el.locator("xpath=ancestor-or-self::*[self::button or @role='button' or contains(@class,'btn')][1]").click(timeout=3000),
        lambda: page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2),
    ]
    for n, go in enumerate(attempts, 1):
        try:
            go()
        except Exception:
            pass
        end = time.time() + 5
        while time.time() < end:
            menu, what = find_list(page, fields)
            if menu is not None:
                log(f"The list opened ({what})")
                return menu
            time.sleep(0.3)
        log(f"'{label}' click way {n} did not open the list")
    return None


def pick(page, menu, text, exact):
    """Choose `text` in the opened list: the row's title element first, then any visible text match."""
    quoted = text.replace('"', '\\"')
    for loc in (menu.locator(f'[title="{quoted}"]'), menu.locator(f'[title*="{quoted.strip()}" i]'),
                menu.get_by_text(text, exact=exact)):
        spots = visible_boxes(loc)
        if spots:
            press(page, *spots[0])
            return True
    return False


def add_row(page, project, item, fields, log):
    """Add the project / work item row. Returns a reason string when a step failed, else None."""
    menu = open_add_menu(page, fields, log)
    if menu is None:
        return f"'{fields['add_entry']}' did not open a list."
    search = menu.get_by_placeholder(fields["project_search_placeholder"], exact=True).first
    if search.count() == 0:  # the box may carry no placeholder: take the first visible text box in the list
        search = menu.locator("input:visible").first
    try:
        search.wait_for(state="visible", timeout=8000)
    except Exception:
        return "The list opened but has no search box."
    search.fill(project)
    time.sleep(1)
    if not pick(page, menu, project, exact=True):
        return f"'{project}' is not in the list."
    time.sleep(1)
    items = page.get_by_placeholder(fields.get("work_item_search_placeholder", "Search work items"), exact=True)
    spots = visible_boxes(items)
    if spots:  # the list has its own work item search: narrow it so the item is on screen
        spots[0][0].fill(item)
        time.sleep(1)
    if not pick(page, menu, item, exact=False) and not pick(page, page.locator(POPUP), item, exact=False):
        return f"'{item}' is not in the list under '{project}'."
    return None


def confirm_in_menu(page, fields, log):
    """If the list is still open after choosing the work item, press its Add/Done/Apply button (never a never-click one)."""
    menu = page.locator("[data-nyvora-list], bs-dropdown-container")
    try:
        if not menu.first.is_visible():
            return
    except Exception:
        return
    blocked = [n.lower() for n in fields["never_click"]]
    for el, _ in visible_boxes(menu.first.get_by_role("button")):
        name = (el.inner_text() or "").strip()
        if re.fullmatch(r"(add|done|apply|ok|select)", name, re.I) and name.lower() not in blocked:
            log(f"The list stayed open; pressing '{name}' in it")
            try:
                el.click(timeout=3000)
            except Exception:
                pass
            return


def wait_for_grid(page, url, log, seconds=30):
    """Keka is a single-page app: wait until the grid has drawn. An error while it loads or re-routes is not the end;
    if it lands somewhere else than the timesheet, open the timesheet address once more."""
    grid = page.get_by_text(re.compile(r"Add Time Entry|Attendance hours", re.I)).first
    end, reopened, last = time.time() + seconds, False, ""
    while time.time() < end:
        try:
            grid.wait_for(state="visible", timeout=2000)
            return True
        except Exception as ex:
            last = f"{type(ex).__name__}: {str(ex).splitlines()[0] if str(ex) else ''}"
        try:
            here = page.url
        except Exception:
            here = ""
        if not reopened and "timesheet" not in here.lower() and urlparse(here).hostname == urlparse(url).hostname:
            log(f"The page moved to {here}; opening the timesheet address again")
            reopened = True
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=20000)
            except Exception:
                pass
        time.sleep(0.5)
    log(f"Last thing seen while waiting for the grid: {last}")
    return False


def fill_day(page, entry, fields, args, log, headless=False):
    date = datetime.date.fromisoformat(entry["date"])
    project, item = entry.get("project", ""), entry.get("task", "")
    if not project or not item:
        return changed(page, log, args, "No project or work item given (set them in Nyvora Settings).")

    if not wait_for_grid(page, args.url, log):
        return changed(page, log, args, f"The timesheet grid did not appear within 30 seconds (the page is {page.url}).")

    header = day_header(page, date)
    if header is None:
        return changed(page, log, args, f"The column for {date:%d %b} is not on the page. Open the week that holds it and try again.")
    below = header["y"] + header["height"]
    log(f"Day column at x={header['x']:.0f} y={header['y']:.0f}")

    row = wait_for_row(page, item, below, seconds=5 if headless else 10)
    if row is None and headless:
        # The hidden browser often cannot see this page properly; let the visible retry add the row.
        return changed(page, log, args, f"The hidden run could not see the '{item}' row; a window will try next.")
    if row is None:
        log(f"No '{item}' row this week; adding it")
        why = add_row(page, project, item, fields, log)
        if why:
            return changed(page, log, args, why)
        for n in range(20):
            time.sleep(0.5)
            row = work_item_row(page, item, below)
            if row:
                break
            if n == 5:
                confirm_in_menu(page, fields, log)
        if row is None:
            return changed(page, log, args, f"Chose '{project}' / '{item}' but no row appeared.")
    header = day_header(page, date) or header  # the grid may have shifted

    log(f"Row at y={row['y']:.0f}")
    x = header["x"] + header["width"] / 2
    y = row["y"] + row["height"] / 2
    page.mouse.click(x, y)
    time.sleep(0.4)
    page.keyboard.press("Control+A")
    page.keyboard.type(hours_text(entry["hours"]))
    log(f"Typed {hours_text(entry['hours'])} h for {date:%a %d %b}")

    comment = page.get_by_placeholder(re.compile(fields["comment_placeholder"], re.I)).first
    try:
        comment.wait_for(state="visible", timeout=3000)
    except Exception:
        # Same hours as already saved: Keka sees no change and does not open the box. Open it from the COMMENT label under the day.
        log("The comment box did not open by itself (same hours as before?); opening it from the day's COMMENT label")
        if not open_comment(page, x, row["y"]):
            return changed(page, log, args, "The comment box did not appear and no COMMENT label was found under the day.")
        try:
            comment.wait_for(state="visible", timeout=6000)
        except Exception:
            return changed(page, log, args, "The comment box did not appear after typing the hours.")
    comment.fill(entry["comment"])
    log("Typed the comment")
    try:
        page.get_by_text("All Timesheets", exact=True).first.click()  # click away so Keka takes the values
    except Exception:
        pass
    time.sleep(0.5)

    if not args.save:
        # No Save pressed: leave the window open (this run is not headless) so you can check it and press Save yourself.
        print("RESULT 0", flush=True)
        try:
            page.context.wait_for_event("close", timeout=30 * 60 * 1000)
        except Exception:
            pass
        return OK

    name = fields["save_button"]
    if name.lower() in [n.lower() for n in fields["never_click"]]:
        return changed(page, log, args, "Refusing to click a button on the never-click list.")
    save = page.get_by_role("button", name=name, exact=True)
    if save.count() == 0:
        return changed(page, log, args, "Filled, but there is no Save button.")
    save.first.click()
    log(f"Clicked '{name}'")
    try:
        page.get_by_text(re.compile(fields["saved_text"], re.I)).first.wait_for(state="visible", timeout=10000)
    except Exception:
        return changed(page, log, args, "Clicked Save but did not see Keka confirm it.")
    log("Keka confirmed the save (still not submitted).")
    return OK


def launch(p, args, headless):
    kw = dict(channel="msedge", headless=headless, args=["--no-first-run"])
    if args.browser_path:  # tests only
        kw = dict(executable_path=args.browser_path, headless=headless, args=["--no-sandbox"])
    if headless:
        kw["viewport"] = {"width": 1600, "height": 1000}  # a desktop-size page, not the small default
    else:
        kw["no_viewport"] = True
    for n in range(6):
        try:
            ctx = p.chromium.launch_persistent_context(args.profile, **kw)
            break
        except Exception as ex:
            if n == 5 or not ("existing browser session" in str(ex) or "already in use" in str(ex)):
                raise
            time.sleep(2)  # the Edge that ran just before is still closing; a window you left open never lets go
    page = ctx.pages[0] if ctx.pages else ctx.new_page()
    page.set_default_timeout(10000)
    page.goto(args.url, wait_until="domcontentloaded", timeout=45000)
    try:
        page.wait_for_load_state("networkidle", timeout=15000)
    except Exception:
        pass
    time.sleep(2)  # the page is a single-page app: give it a moment to draw
    return ctx, page


def wait_for_sign_in(page, host, log):
    log("Waiting for you to sign in (up to 10 minutes)...")
    end = time.time() + 600
    while time.time() < end:
        if not signed_out(page, host):
            time.sleep(2)  # let the session cookies settle
            return True
        time.sleep(2)
    return False


def attempt(p, args, fields, entry, host, log, headless):
    """One fill. Returns OK, SIGN_IN, CHANGED or FAILED (never raises)."""
    ctx = None
    page = None
    try:
        ctx, page = launch(p, args, headless)
        if signed_out(page, host):
            log(f"Not signed in (landed on {page.url}).")
            return SIGN_IN
        log(f"On {page.url}; filling {entry.get('date')}")
        return fill_day(page, entry, fields, args, log, headless=headless)
    except Exception as ex:  # Edge missing, profile in use, ...
        text = str(ex)
        if "existing browser session" in text or "already in use" in text:
            log("The Edge profile Nyvora uses is already open in a window. Close that window and try again.")
            return PROFILE_BUSY
        log(f"{type(ex).__name__}: {text.splitlines()[0] if text else ''}")
        try:
            page.screenshot(path=str(pathlib.Path(args.log_dir) / "keka-last.png"))
            for line in inventory(page):
                log("   " + line)
        except Exception:
            pass
        return FAILED
    finally:
        if ctx is not None:
            try:
                ctx.close()
            except Exception:
                pass


def show_window(p, args, log, sign_in_host=None):
    """Open a visible Edge window on the page. With a host: wait for the sign in and say whether it happened."""
    ctx = None
    try:
        ctx, page = launch(p, args, headless=False)
        if sign_in_host:
            return wait_for_sign_in(page, sign_in_host, log)
        try:  # leave it open so you can look, sign in or fix things yourself
            ctx.wait_for_event("close", timeout=10 * 60 * 1000)
        except Exception:
            pass
        return True
    except Exception as ex:
        log(f"Could not open a window: {type(ex).__name__}: {ex}")
        return False
    finally:
        if ctx is not None:
            try:
                ctx.close()
            except Exception:
                pass


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", required=True)
    ap.add_argument("--profile", required=True)
    ap.add_argument("--log-dir", required=True)
    ap.add_argument("--entry")
    ap.add_argument("--login", action="store_true", help="open Edge so you can sign in, then stop")
    ap.add_argument("--save", action="store_true", help="also press Save (a draft; never Submit). Without it the window stays open.")
    ap.add_argument("--browser-path", help=argparse.SUPPRESS)
    args = ap.parse_args()
    log = Log(args.log_dir)

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return finish(NO_PLAYWRIGHT, log, "playwright is not installed in this Python. (Nyvora normally sets this up itself.)")

    host = urlparse(args.url).hostname
    fields = json.loads(pathlib.Path(__file__).with_name("keka_fields.json").read_text(encoding="utf-8"))
    entry = json.loads(pathlib.Path(args.entry).read_text(encoding="utf-8")) if args.entry else {}
    entry = {str(k).lower(): v for k, v in entry.items()}  # the app writes lower-case names; accept any casing

    try:
        with sync_playwright() as p:
            if args.login:
                return finish(OK if show_window(p, args, log, host) else SIGN_IN, log,
                              "Sign in finished.")

            # Quietly in the background when it saves by itself; with a window when you asked to review and press Save.
            code = attempt(p, args, fields, entry, host, log, headless=args.save)
            if code == PROFILE_BUSY:
                return finish(PROFILE_BUSY, log)

            if code == SIGN_IN:
                log("Signed out: opening a window so you can sign in, then trying again.")
                if show_window(p, args, log, host):
                    code = attempt(p, args, fields, entry, host, log, headless=args.save)

            if code in (CHANGED, FAILED) and args.save:
                log("The background run did not work; trying once more in a visible window.")
                code = attempt(p, args, fields, entry, host, log, headless=False)
                if code == PROFILE_BUSY:
                    return finish(PROFILE_BUSY, log)

            if code == OK:
                return finish(OK, log, "Filled. Nyvora never submits the week: do that yourself when it is ready.")

            # Something is wrong: say so first, then open a window on the page so you can see it.
            result = finish(code, log, "Something went wrong; opening a window on the page.")
            if code in (CHANGED, FAILED, SIGN_IN):
                show_window(p, args, log)
            return result
    except Exception as ex:
        return finish(FAILED, log, f"{type(ex).__name__}: {ex}")


if __name__ == "__main__":
    sys.exit(main())
