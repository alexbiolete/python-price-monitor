"""One tick: run the searches that are due, save what changed, email one digest.

Cron (or the local loop) calls tick() often, e.g. every 5 minutes; the
database decides what actually runs:
  settings.enabled = 0          -> nothing runs
  settings.run_requested_at set -> every enabled search runs now ("Run all now"): it's turned
                                   into a request on each search, so every copy of the monitor
                                   (server, laptop) runs its own share
  searches.run_requested_at set -> that search runs now, even if disabled
  otherwise                     -> enabled searches whose interval has passed

PLATFORMS (in .env, or --platforms) limits a copy of the monitor to some
platforms: e.g. olx,vinted on the server and facebook on a laptop, so nothing
runs twice. --search runs chosen searches now.
"""

import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import time
from datetime import datetime, timedelta

from .db import from_db_time, json_list, json_object, to_db_time, utcnow
from . import photos, thumbs
from . import clean, rates, risk
from .emailer import by_product, fmt_price, render_digest, send_email
from .providers import PROVIDERS, get_provider_class
from .providers.base import ProviderError, SearchSpec, is_repost

log = logging.getLogger("price_monitor")

DUE_SLACK = timedelta(seconds=60)  # a 10-minute interval still runs on a tick that's a few seconds early


def env_number(key, default):
    raw = os.getenv(key)
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        raise SystemExit(f"{key} in .env must be a number, got {raw!r}")
    if value <= 0:
        raise SystemExit(f"{key} in .env must be positive, got {raw!r}")
    return value


def to_ron(price, currency):
    """Lei, for the searches' min/max (rates.py: BNR's rates)"""
    return rates.to_ron(price, currency)


def allowed_platforms(platforms=None):
    """The platforms this copy runs: --platforms, else PLATFORMS in .env, else all. Lowercase set,
    or None for all."""
    raw = platforms if platforms is not None else os.getenv("PLATFORMS")
    names = {p.strip().lower() for p in (raw or "").split(",") if p.strip()}
    return names or None


def due_searches(searches, settings, now):
    run_all = settings["run_requested_at"] is not None
    default_interval = settings["default_interval_minutes"] or 10
    due = []
    for s in searches:
        if s["run_requested_at"] is not None:
            due.append(s)
        elif not s["enabled"]:
            continue
        elif run_all:
            due.append(s)
        else:
            last = from_db_time(s["last_run_at"])
            cls = get_provider_class(s["platform"])
            minutes = max(s["interval_minutes"] or default_interval, cls.min_interval_minutes if cls else 0)
            interval = timedelta(minutes=minutes)
            if last is None or now - last >= interval - DUE_SLACK:
                due.append(s)
    return due


SELLER_KEYS = ("seller_reviews", "seller_rating", "seller_negative_reviews")


SAME_PHOTO_MAX = 10  # more ads than this with one photo: a placeholder image, not a copy


DUPLICATE_WITHIN_MINUTES = 30  # a new ad repeating one posted this close is a duplicate (settings.duplicate_within_minutes)
DUPLICATE_TITLE_MIN = 0.5  # share of title words two ads have in common to be the same item


def seller_key(db, platform, seller_id):
    """A one-way fingerprint of a seller, to tell two ads come from the same one without storing who:
    HMAC-SHA256 of platform and id, keyed with settings.seller_salt (made at random on first use).
    None without an id (Publi24, eBay, Facebook give none)."""
    if not seller_id:
        return None
    row = db.one("SELECT seller_salt FROM settings WHERE id = 1") or {}
    salt = row.get("seller_salt")
    if not salt:
        salt = secrets.token_hex(32)
        db.execute("UPDATE settings SET seller_salt = ? WHERE id = 1", (salt,))
    return hmac.new(salt.encode(), f"{platform}:{seller_id}".encode(), hashlib.sha256).hexdigest()[:32]


def _title_words(title):
    return set(re.findall(r"[a-z0-9]+", risk.plain(title)))


def same_item(a, b):
    """Two titles naming the same item: at least DUPLICATE_TITLE_MIN of their words in common"""
    wa, wb = _title_words(a), _title_words(b)
    return bool(wa and wb) and len(wa & wb) / len(wa | wb) >= DUPLICATE_TITLE_MIN


def find_duplicate_of(db, search_id, listing, key, posted, within=timedelta(minutes=DUPLICATE_WITHIN_MINUTES)):
    """The ad a new one repeats, in the same search and posted within `within` of it: the same seller
    (similar title, or the same price; a price tried again counts too), or the same photo (whoever posted
    it: one seller with two accounts). Its id, or None."""
    rows = db.all("SELECT id, title, price, seller_key, image_url FROM listings WHERE search_id = ? AND duplicate_of IS NULL"
                  " AND COALESCE(posted_at, first_seen) BETWEEN ? AND ? ORDER BY id",
                  (search_id, to_db_time(posted - within), to_db_time(posted + within)))
    for r in rows:
        if listing.image_url and r["image_url"] == listing.image_url:
            return r["id"]
        if key and r["seller_key"] == key and (r["price"] == listing.price or same_item(r["title"], listing.title)):
            return r["id"]
    return None


def codes_json(codes, good_codes):
    """listings.risk_codes (v27): the notes', red flags' and green flags' constants; None when there are none"""
    data = {**codes, "good": good_codes}
    return json.dumps(data, ensure_ascii=False) if any(data.values()) else None


def search_limits(search, low_key, high_key):
    """Two of a search's limits (its budget, or its prices) in lei: they're in its currency (v21; RON by
    default), converted at the current BNR rates. None: no limit."""
    rate = rates.rate_to_ron(search.get("currency") or "RON")
    return tuple(None if search.get(k) is None else search[k] * rate for k in (low_key, high_key))
DESCRIPTION_MAX = 10000  # characters of an ad's description stored


def process(db, search, listings, platform_label, now, drop_min_pct, max_age_days=None,
            provider=None, spec=None):
    """Store matching listings, flag possible scams; return what to report. Listings outside the
    search's budget, and ones older than its age limit, are stored too (for the price estimate and
    the dashboard's age filter), but never reported: only fresh ones in the budget are."""
    is_baseline = search["baseline_at"] is None
    oldest = now - timedelta(days=max_age_days) if max_age_days else None
    # Older than the age limit: stored, never reported (an ad without a date counts as fresh)
    is_old = lambda l: bool(oldest and l.posted_at and l.posted_at < oldest)  # noqa: E731
    # Posted before the search began, yet only found now (the platform started showing more results, an
    # old ad bumped up): new to the monitor, not new on the platform, so stored and never emailed
    began = from_db_time(search["baseline_at"])
    posted_before = lambda l: bool(began and l.posted_at and l.posted_at < began)  # noqa: E731
    includes = [k.lower() for k in json_list(search["include_keywords"]) if k.strip()]
    excludes = [k.lower() for k in json_list(search["exclude_keywords"]) if k.strip()]
    lo, hi = search_limits(search, "min_budget", "max_budget")
    # Its prices: outside them it's not the product (a game, a case, a part), so it isn't stored, unless
    # the search stores those too
    min_price, max_price = search_limits(search, "min_price", "max_price")
    skip_outside_prices = not search.get("store_outside_prices")
    stamp = to_db_time(now)
    state = spec.state if spec is not None else {}
    state.pop("skipped_old", None)  # ads over the age limit used to be skipped, and remembered here
    stats = {"matching": 0, "filtered": 0, "outside_budget": 0, "no_price": 0, "too_old": 0, "pages": 0, "sellers": 0,
             "same_photo": 0, "outside_prices": 0, "duplicates": 0, "posted_before": 0}
    fmt = lambda amount: fmt_price(amount, "RON")  # noqa: E731

    # 1. The search's filters. The budget only decides what's reported: ads outside it are kept
    candidates, seen = [], set()
    for l in listings:
        if l.price is None or not l.currency:
            stats["no_price"] += 1
            continue
        if l.external_id in seen:
            continue  # the same ad on two pages (promoted ads repeat)
        if not clean.listing(l):
            stats["filtered"] += 1  # no web link to it
            continue
        seen.add(l.external_id)
        price_ron = to_ron(l.price, l.currency)
        title = l.title.lower()
        if (includes and not any(k in title for k in includes)) or any(k in title for k in excludes):
            stats["filtered"] += 1
            continue
        if skip_outside_prices and ((min_price is not None and price_ron < min_price)
                                    or (max_price is not None and price_ron > max_price)):
            stats["outside_prices"] += 1
            continue
        in_budget = (lo is None or price_ron >= lo) and (hi is None or price_ron <= hi)
        candidates.append((l, price_ron, in_budget))
    # Fresh ones in the budget first, then fresh ones outside it, then old ones: so they get the item
    # pages a run may read (max_enrich) in that order
    candidates.sort(key=lambda c: (is_old(c[0]), not c[2]))

    # 2. What's typical here: the median of everything in the range (for "far below the typical price")
    typical = risk.typical_price([p for l, p, in_budget in candidates if in_budget and not is_old(l)])
    rows = {r["external_id"]: r for r in db.all(
        "SELECT id, external_id, price, currency, posted_at, risk_signals, description, pin_order, inactive_at, excluded_at, marked_suspicious_at FROM listings"
        " WHERE search_id = ?",
        (search["id"],))}
    # The photos of ads excluded in the dashboard, on this platform: an ad posted again under a new id
    # with the same photo (a bot reposting a bad ad, Vinted keeps the photo's address) is excluded too
    # Every ad's photo on this platform (and this run's), to note one whose photo other ads use too (a
    # copied photo, or the same ad posted again). A photo on very many ads is a placeholder, not counted
    photo_ads = {}
    for r in db.all("SELECT image_url, external_id FROM listings WHERE platform = ? AND image_url IS NOT NULL",
                    (search["platform"],)):
        photo_ads.setdefault(r["image_url"], set()).add(r["external_id"])
    for l, _, _ in candidates:
        if l.image_url:
            photo_ads.setdefault(l.image_url, set()).add(l.external_id)
    excluded_photos = {r["image_url"] for r in db.all(
        "SELECT DISTINCT image_url FROM listings WHERE platform = ? AND excluded_at IS NOT NULL"
        " AND image_url IS NOT NULL", (search["platform"],))}

    # Duplicates (the same ad posted again): on or off, and how close in time, as the settings say
    dup = db.one("SELECT duplicate_detection, duplicate_within_minutes FROM settings WHERE id = 1") or {}
    detect_duplicates = bool(dup.get("duplicate_detection", 1))
    duplicate_within = timedelta(minutes=max(1, int(dup.get("duplicate_within_minutes") or DUPLICATE_WITHIN_MINUTES)))

    new, drops = [], []
    budget = provider.max_enrich if provider is not None and provider.needs_enrich else 0
    seller_budget = provider.max_seller_lookups if provider is not None and provider.rates_sellers else 0
    for l, price_ron, in_budget in candidates:
        row = rows.get(l.external_id)
        stored_signals = json_object(row["risk_signals"]) if row and row["risk_signals"] else None

        # 3. The item's own page, for platforms that need it: new listings, or stored ones not read yet
        if provider is not None and provider.needs_enrich and stored_signals is None:
            if budget <= 0:
                if row is None:
                    continue  # read it on a later run, before it's reported
            else:
                budget -= 1
                stats["pages"] += 1
                provider.enrich(l)
                clean.listing(l)  # the item page may have added to it (e.g. the location)
        if stored_signals is not None and provider is not None and provider.needs_enrich:
            # Read from its page before (the page isn't read again); its title is checked again, for new rules
            signals = risk.with_current_phrases(stored_signals, l.title, row["description"])
        else:
            signals = risk.static_signals(l, search["platform"])
            if provider is not None and provider.rates_sellers:
                # The seller's rating: kept from an earlier run, else looked up (within the budget)
                kept = {k: v for k, v in (stored_signals or {}).items() if k in SELLER_KEYS}
                if "seller_reviews" in kept:
                    signals.update(kept)
                elif seller_budget > 0 and l.seller_id:
                    seller_budget -= 1
                    stats["sellers"] += 1
                    signals.update(provider.seller_signals(l) or {})
        others = len(photo_ads.get(l.image_url, ()) - {l.external_id}) if l.image_url else 0
        signals["same_photo_ads"] = others if others <= SAME_PHOTO_MAX else 0
        # Its photo on other platforms (photos.py): kept from an earlier run, worked out when photos are hashed
        if (stored_signals or {}).get("photo_elsewhere"):
            signals["photo_elsewhere"] = stored_signals["photo_elsewhere"]
        else:
            signals.pop("photo_elsewhere", None)
        # As read this run (the results, or the item's page); None: not read (a stored one keeps its own)
        description = clean.lines((l.signals or {}).get("description"))[:DESCRIPTION_MAX] or None
        level, score, reasons, notes, reason_points, codes = risk.assess(signals, price_ron, typical, fmt)
        good_level, good_score, good, good_codes = risk.good_signs(signals)
        old = is_old(l)  # after its page: that can show it's older than the id said
        stats["too_old" if old else "matching" if in_budget else "outside_budget"] += 1
        item = {"title": l.title, "url": l.url, "image_url": l.image_url, "location": l.location,
                "price": l.price, "currency": l.currency, "price_ron": price_ron,
                "platform_label": platform_label, "risk_level": level, "risk_reasons": reasons,
                "risk_notes": notes, "risk_good": good, "good_level": good_level, "price_detail": l.price_detail,
                "posted_at": l.posted_at or (row and from_db_time(row["posted_at"]))}
        risk_values = (level, score, json.dumps(reasons, ensure_ascii=False), json.dumps(signals, ensure_ascii=False),
                       json.dumps(notes, ensure_ascii=False) if notes else None,
                       json.dumps(good, ensure_ascii=False) if good else None, good_level, good_score,
                       json.dumps(reason_points) if reasons else None, codes_json(codes, good_codes))

        if row is None:
            same_photo = bool(l.image_url) and l.image_url in excluded_photos
            key = seller_key(db, search["platform"], l.seller_id)
            duplicate_of = find_duplicate_of(db, search["id"], l, key, l.posted_at or now, duplicate_within) if detect_duplicates else None
            cur = db.execute(
                "INSERT INTO listings (search_id, platform, external_id, title, url, image_url, price, currency,"
                " location, posted_at, first_seen, last_seen, risk_level, risk_score, risk_reasons, risk_signals,"
                " risk_notes, risk_good, good_level, good_score, risk_points, risk_codes, price_detail, price_ron, description, seller_key, duplicate_of)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (search["id"], search["platform"], l.external_id, l.title[:500], l.url, l.image_url,
                 l.price, l.currency, (l.location or None) and l.location[:200], to_db_time(l.posted_at),
                 stamp, stamp) + risk_values + ((l.price_detail or None) and l.price_detail[:300], price_ron, description,
                                                key, duplicate_of))
            db.execute("INSERT INTO price_history (listing_id, price, currency, seen_at) VALUES (?, ?, ?, ?)",
                       (cur.lastrowid, l.price, l.currency, stamp))
            if signals.get("uploaded_at"):  # its page shows it reposted since it was posted
                db.execute("INSERT INTO status_history (listing_id, status, seen_at) VALUES (?, 'reposted', ?)",
                           (cur.lastrowid, to_db_time(datetime.fromisoformat(signals["uploaded_at"]))))
            if same_photo:  # stored excluded, never emailed
                stats["same_photo"] += 1
                db.execute("UPDATE listings SET excluded_at = ? WHERE id = ?", (stamp, cur.lastrowid))
            elif duplicate_of:  # the same ad posted again: stored (marked), never emailed
                stats["duplicates"] += 1
            elif in_budget and not old and not is_baseline and search["notify_new"]:
                if posted_before(l):
                    stats["posted_before"] += 1
                else:
                    new.append(item)
            continue

        if row["inactive_at"] is not None:  # found sold or removed before, and it's back
            db.execute("INSERT INTO status_history (listing_id, status, seen_at) VALUES (?, 'active', ?)",
                       (row["id"], stamp))
        if l.price != row["price"] or l.currency != row["currency"]:
            # Only the platform's currency conversion moving (a foreign seller's price, shown converted)?
            by_rate = (provider is not None and provider.converts_currency and l.currency == row["currency"]
                       and signals.get("seller_currency") not in (l.currency,) and rates.rate_change(row["price"], l.price))
            db.execute("INSERT INTO price_history (listing_id, price, currency, seen_at, reason) VALUES (?, ?, ?, ?, ?)",
                       (row["id"], l.price, l.currency, stamp, "rate" if by_rate else None))
            if l.currency == row["currency"] and row["price"] > 0 and not by_rate:
                drop_pct = (row["price"] - l.price) / row["price"] * 100
                if in_budget and not old and drop_pct >= drop_min_pct and not is_baseline and search["notify_price_drops"] \
                        and row["marked_suspicious_at"] is None:  # marked suspicious in the dashboard: not emailed
                    drops.append({**item, "old_price": row["price"], "drop_pct": drop_pct})
        db.execute(
            "UPDATE listings SET title = ?, url = ?, image_url = ?, price = ?, currency = ?,"
            " location = COALESCE(?, location), posted_at = COALESCE(?, posted_at), last_seen = ?, inactive_at = NULL,"
            " risk_level = ?, risk_score = ?,"
            " risk_reasons = ?, risk_signals = ?, risk_notes = ?, risk_good = ?, good_level = ?, good_score = ?, risk_points = ?,"
            " risk_codes = ?, price_detail = ?, price_ron = ?, description = COALESCE(?, description) WHERE id = ?",
            (l.title[:500], l.url, l.image_url, l.price, l.currency, (l.location or None) and l.location[:200],
             to_db_time(l.posted_at), stamp) + risk_values + ((l.price_detail or None) and l.price_detail[:300], price_ron, description, row["id"]))

    # Stored before price_ron existed (v8) and not in this run's results: worked out from their price
    for r in db.all("SELECT id, price, currency FROM listings WHERE search_id = ? AND price_ron IS NULL",
                    (search["id"],)):
        db.execute("UPDATE listings SET price_ron = ? WHERE id = ?", (to_ron(r["price"], r["currency"]), r["id"]))

    if is_baseline:
        db.execute("UPDATE searches SET baseline_at = ? WHERE id = ?", (stamp, search["id"]))
    return new, drops, stats, is_baseline


def platform_label(name):
    """A platform's name as shown ("publi24" -> "Publi24")"""
    cls = get_provider_class(name)
    return cls.label if cls else name


def rescore(db, now=None, only=None):
    """Every stored listing's risk worked out again with the current rules (risk.py), from what it stored:
    its signals (and the current phrase lists on its title), the same photo on other ads of its platform
    and on other platforms (photos.py), and its search's typical price from the listings stored for it (in
    the budget, still up, within the age limit). For after the rules change; nothing is read from the
    platforms. `only`: just these listings' (ids). Returns how many changed."""
    now = now or utcnow()
    index = photos.Index(db, platform_label)
    settings = db.one("SELECT default_max_age_days FROM settings WHERE id = 1") or {}
    rates.load(db)  # for budgets in other currencies (nothing fetched)
    fmt = lambda amount: fmt_price(amount, "RON")  # noqa: E731
    changed = 0
    for search in db.all("SELECT * FROM searches"):
        rows = db.all("SELECT * FROM listings WHERE search_id = ?", (search["id"],))
        max_age = search.get("max_age_days") or settings.get("default_max_age_days")
        oldest = now - timedelta(days=max_age) if max_age else None
        lo, hi = search_limits(search, "min_budget", "max_budget")
        in_budget = lambda r: r["price_ron"] is not None and (lo is None or r["price_ron"] >= lo) \
            and (hi is None or r["price_ron"] <= hi)  # noqa: E731
        typical = risk.typical_price([r["price_ron"] for r in rows if in_budget(r) and r["inactive_at"] is None
                                      and not (oldest and r["posted_at"] and from_db_time(r["posted_at"]) < oldest)])
        photo_ads = {}
        for r in db.all("SELECT image_url, external_id FROM listings WHERE platform = ? AND image_url IS NOT NULL",
                        (search["platform"],)):
            photo_ads.setdefault(r["image_url"], set()).add(r["external_id"])
        for r in rows:
            if not r["risk_signals"] or r["price_ron"] is None or (only is not None and r["id"] not in only):
                continue
            signals = risk.with_current_phrases(json_object(r["risk_signals"]), r["title"], r["description"])
            others = len(photo_ads.get(r["image_url"], ()) - {r["external_id"]}) if r["image_url"] else 0
            signals["same_photo_ads"] = others if others <= SAME_PHOTO_MAX else 0
            elsewhere = index.elsewhere(r["id"])
            if elsewhere:
                signals["photo_elsewhere"] = elsewhere
            else:
                signals.pop("photo_elsewhere", None)
            level, score, reasons, notes, reason_points, codes = risk.assess(signals, r["price_ron"], typical, fmt)
            good_level, good_score, good, good_codes = risk.good_signs(signals)
            values = (level, score, json.dumps(reasons, ensure_ascii=False), json.dumps(signals, ensure_ascii=False),
                      json.dumps(notes, ensure_ascii=False) if notes else None, json.dumps(good, ensure_ascii=False) if good else None,
                      good_level, good_score, json.dumps(reason_points) if reasons else None, codes_json(codes, good_codes))
            if values != (r["risk_level"], r["risk_score"], r["risk_reasons"], r["risk_signals"], r["risk_notes"], r["risk_good"],
                          r["good_level"], r["good_score"], r["risk_points"], r["risk_codes"]):
                changed += 1
                db.execute("UPDATE listings SET risk_level = ?, risk_score = ?, risk_reasons = ?, risk_signals = ?,"
                           " risk_notes = ?, risk_good = ?, good_level = ?, good_score = ?, risk_points = ?, risk_codes = ? WHERE id = ?",
                           values + (r["id"],))
    db.commit()
    return changed


# The risk levels, lowest first ("none": no level); settings.email_max_risk is the highest one emailed
RISK_ORDER = ["none", "low", "medium", "high"]


def emailed(item, max_risk):
    """Whether a listing goes in the email: its risk level at most max_risk ("high", or unknown: all)"""
    if max_risk not in RISK_ORDER:
        return True
    return RISK_ORDER.index(item.get("risk_level") or "none") <= RISK_ORDER.index(max_risk)


RECHECK_EVERY = timedelta(hours=12)  # an ad a search stopped showing is re-checked at most this often


def reposted(db, row, uploaded, now):
    """The page shows the ad uploaded at `uploaded`: a "reposted" update if that's a repost of the
    ad (is_repost) and a new one (a day or more after the last repost it showed)"""
    posted = from_db_time(row["posted_at"])
    signals = json_object(row["risk_signals"]) if row["risk_signals"] else {}
    last = datetime.fromisoformat(signals["uploaded_at"]) if signals.get("uploaded_at") else None
    if not is_repost(posted, uploaded, now) or (last and uploaded - last < timedelta(days=1)):
        return False
    signals["uploaded_at"] = uploaded.isoformat()
    db.execute("UPDATE listings SET risk_signals = ? WHERE id = ?", (json.dumps(signals, ensure_ascii=False), row["id"]))
    db.execute("INSERT INTO status_history (listing_id, status, seen_at) VALUES (?, 'reposted', ?)",
               (row["id"], to_db_time(uploaded)))
    return True


def recheck(db, search, provider, now):
    """Stored ads this run didn't see (they fell off the results, or no longer match), and for
    providers with recheck_seen the ones it did see too: read their own pages, at most
    provider.max_check: first the ones gone from the results since their last read (likely just sold), then
    the longest unchecked, each of those at most every RECHECK_EVERY. A sold or removed ad gets inactive_at; one still
    up gets its price updated where the page shows it, and a "reposted" update when the page shows
    it uploaded again (Vinted). Returns (checked, gone, repriced, reposted)."""
    stamp = to_db_time(now)
    unseen = "" if provider.recheck_seen else " AND last_seen < ?"
    # Gone from the results since its page was last read (seen then, not this run): most likely just sold or
    # removed, so read at once, first, not RECHECK_EVERY after the last read
    vanished = "(last_seen < ? AND (checked_at IS NULL OR last_seen >= checked_at))"
    rows = db.all(
        "SELECT id, url, price, currency, posted_at, risk_signals FROM listings WHERE search_id = ? AND inactive_at IS NULL"
        + unseen + f" AND (checked_at IS NULL OR checked_at < ? OR {vanished})"
        f" ORDER BY {vanished} DESC, checked_at IS NOT NULL, checked_at, last_seen LIMIT %d" % provider.max_check,
        (search["id"],) + (() if provider.recheck_seen else (stamp,)) + (to_db_time(now - RECHECK_EVERY), stamp, stamp))
    checked = gone = repriced = reposts = 0
    for i, row in enumerate(rows):
        if i:
            time.sleep(provider.check_delay)
        try:
            result = provider.check(row["url"])
        except ProviderError as e:  # refused (rate limit): the rest wait for a later run
            log.warning("[%s] %s: stopped re-checking ads: %s", provider.label, search["name"], e)
            break
        except Exception as e:  # one bad page doesn't stop the others
            log.warning("[%s] %s: couldn't check %s: %s", provider.label, search["name"], row["url"], e)
            continue
        checked += 1
        db.execute("UPDATE listings SET checked_at = ? WHERE id = ?", (stamp, row["id"]))
        if result is None:
            continue
        if not result.gone and result.uploaded_at and reposted(db, row, result.uploaded_at, now):
            reposts += 1
        if result.gone:
            gone += 1
            db.execute("UPDATE listings SET inactive_at = ? WHERE id = ?", (stamp, row["id"]))
            db.execute("INSERT INTO status_history (listing_id, status, seen_at) VALUES (?, 'inactive', ?)",
                       (row["id"], stamp))
        elif result.price and result.currency and (result.price != row["price"] or result.currency != row["currency"]):
            repriced += 1
            db.execute("UPDATE listings SET price = ?, currency = ?, price_ron = ? WHERE id = ?",
                       (result.price, result.currency, to_ron(result.price, result.currency), row["id"]))
            db.execute("INSERT INTO price_history (listing_id, price, currency, seen_at) VALUES (?, ?, ?, ?)",
                       (row["id"], result.price, result.currency, stamp))
    return checked, gone, repriced, reposts


def tick(db, platforms=None, search_ids=None):
    """One check. platforms: limit to these (see allowed_platforms); search_ids: run these now.
    Skipped when another check is running on the same database."""
    if not db.try_lock():
        log.info("Another check is running on this database; skipping this one")
        return 0
    try:
        return _tick(db, platforms, search_ids)
    finally:
        db.unlock()


def _tick(db, platforms, search_ids):
    drop_min_pct = env_number("PRICE_DROP_MIN_PCT", 3)
    now = utcnow()
    allowed = allowed_platforms(platforms)

    settings = db.one("SELECT * FROM settings WHERE id = 1")
    # Every platform module, and whether this copy runs it, for the dashboard to offer
    db.execute("UPDATE settings SET providers = ?, last_tick_at = ? WHERE id = 1",
               (json.dumps([{"name": c.name, "label": c.label, "seller_info": list(c.seller_info),
                             "runs": allowed is None or c.name in allowed} for c in PROVIDERS.values()]), to_db_time(now)))
    db.commit()
    rates.refresh(db, now)  # BNR's exchange rates, at most every few hours
    if not settings["enabled"] and not search_ids:
        log.info("The monitor is turned off in settings; nothing to do")
        return 0

    # "Run all now": a request on every enabled search, so each copy runs its own share
    if settings["run_requested_at"] is not None:
        db.execute("UPDATE searches SET run_requested_at = ? WHERE enabled = 1",
                   (to_db_time(from_db_time(settings["run_requested_at"])),))
        db.execute("UPDATE settings SET run_requested_at = NULL WHERE id = 1 AND run_requested_at = ?",
                   (to_db_time(from_db_time(settings["run_requested_at"])),))
        db.commit()
        settings = {**settings, "run_requested_at": None}

    searches = [s for s in db.all("SELECT * FROM searches ORDER BY sort_order, id")
                if allowed is None or s["platform"].lower() in allowed]
    if search_ids:
        due = [s for s in searches if s["id"] in search_ids]
        missing = set(search_ids) - {s["id"] for s in due}
        if missing:
            log.warning("Not run: no search %s here%s", ", ".join(f"#{i}" for i in sorted(missing)),
                        f" (this copy runs {', '.join(sorted(allowed))})" if allowed else "")
    else:
        due = due_searches(searches, settings, now)
    if not due:
        log.info("No searches due (%d here%s)", len(searches),
                 f", platforms: {', '.join(sorted(allowed))}" if allowed else "")

    providers, last_platform, reports = {}, None, []
    max_risk = settings.get("email_max_risk") or "high"
    for s in due:
        cls = get_provider_class(s["platform"])
        status, error, result_count, match_count, state_json = "error", None, None, None, s["provider_state"]
        label = cls.label if cls else s["platform"]
        try:
            if cls is None:
                raise ProviderError(f"Unknown platform {s['platform']!r}; this monitor supports: "
                                    + ", ".join(sorted(PROVIDERS)))
            provider = providers.setdefault(cls.name, cls())
            if last_platform == cls.name:
                time.sleep(provider.search_delay)  # be polite between searches on one site
            last_platform = cls.name
            try:
                spec = SearchSpec(s["id"], s["name"], s["query_url"],
                                  json_object(s["options"]), json_object(s["provider_state"]))
            except (ValueError, TypeError):
                raise ProviderError("options is not valid JSON")

            listings = provider.search(spec)
            max_age = s.get("max_age_days") or settings.get("default_max_age_days")
            new, drops, stats, baseline = process(db, s, listings, label, now, drop_min_pct, max_age,
                                                  provider, spec)
            state_json = json.dumps(spec.state) if spec.state else None
            result_count, match_count = len(listings), stats["matching"]
            status = "ok" if listings else "empty"
            error = None if listings else "The platform returned no results; check the search URL and filters"
            flagged = sum(1 for x in new + drops if x["risk_level"])
            log.info("[%s] %s: %d results, %d matching, %d outside the budget (kept), %d filtered out,"
                     " %d outside its prices (not stored), %d older than %s days (kept, not emailed), %d without price, %d item pages read, %d sellers looked up,"
                     " %d excluded (same photo as an excluded ad), %d duplicates (not emailed), %d posted before the search began (not emailed)%s",
                     label, s["name"], len(listings), stats["matching"], stats["outside_budget"], stats["filtered"],
                     stats["outside_prices"], stats["too_old"],
                     max_age or "∞", stats["no_price"], stats["pages"], stats["sellers"], stats["same_photo"],
                     stats["duplicates"], stats["posted_before"], " (baseline saved, no email)" if baseline
                     else f"; {len(new)} new, {len(drops)} price drops, {flagged} flagged")
            if listings:  # a failed or empty run says nothing about the stored ads
                checked, gone, repriced, reposts = recheck(db, s, provider, now)
                if checked:
                    log.info("[%s] %s: re-checked %d ads' pages: %d gone, %d with a new price, %d reposted",
                             label, s["name"], checked, gone, repriced, reposts)
            # Only up to the risk level the settings email (the rest are stored and shown, not emailed)
            new, drops = [x for x in new if emailed(x, max_risk)], [x for x in drops if emailed(x, max_risk)]
            if new or drops:
                reports.append({"search": {**s, "platform_label": label}, "new": new, "drops": drops})
        except ProviderError as e:
            error = str(e)
            log.error("[%s] %s: %s", label, s["name"], error)
        except Exception as e:
            error = f"{type(e).__name__}: {e}"
            log.exception("[%s] %s failed; continuing with the others", label, s["name"])

        db.execute(
            "UPDATE searches SET provider_state = ?, last_run_at = ?, last_status = ?, last_error = ?,"
            " last_result_count = ?, last_match_count = ? WHERE id = ?",
            (state_json, to_db_time(now), status, (error or None) and error[:2000],
             result_count, match_count, s["id"]))
        if s["run_requested_at"] is not None:  # clear only the request we served
            db.execute("UPDATE searches SET run_requested_at = NULL WHERE id = ? AND run_requested_at = ?",
                       (s["id"], to_db_time(from_db_time(s["run_requested_at"]))))
        db.commit()

    # The ads' photos: a few saved each run (the ones found before fill in over a few runs), and the
    # old ones (ads gone long) deleted when the settings turn that on. Never fails the run
    try:
        saved, failed = thumbs.save_missing(db, now)
        deleted = thumbs.auto_delete_old(db, now)
        if saved or failed or deleted:
            log.info("Photos: %d saved, %d not (tried again later), %d old ones deleted", saved, failed, deleted)
    except Exception:
        log.exception("Saving the ads' photos failed; continuing")

    # Their fingerprints (photos.py): the same photo on another platform, a note on both ads. Never fails the run
    try:
        hashed = photos.hash_missing(db)
        if hashed:
            affected = photos.Index(db, platform_label).affected(hashed)
            changed = rescore(db, now, only=affected) if affected else 0
            log.info("Photos: %d fingerprinted, %d ads with the same photo on another platform (%d changed)",
                     len(hashed), len(affected), changed)
    except Exception:
        log.exception("Fingerprinting the ads' photos failed; continuing")

    if reports:
        to = settings["email_to"] or os.getenv("EMAIL_TO")
        merge = bool(settings.get("merge_emails", 1))  # one email for all products, or one per product
        for product, group in by_product(reports, merge):
            subject, html_body, text_body = render_digest(group, os.getenv("DASHBOARD_URL"), product)
            try:
                send_email(subject, html_body, text_body, to)
            except Exception:
                log.exception("Failed to send the email for %s", product)
    elif due:
        log.info("Nothing to report")
    return len(due)
