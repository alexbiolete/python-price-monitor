"""Photo fingerprints (listings.photo_hash, v28), to find the same photo on another platform, where it has
another address: a note on each ad, no points ("same photo on Publi24 (1 ad)"), and the dashboard links them.

The fingerprint is a 64-bit difference hash of the ad's saved photo (listing_thumbs: its middle square,
80x80), so a copy resized or saved again still matches: two photos at most BITS_APART bits apart are the
same. Made from the saved copies, so only ads with one (in the budget, pinned or marked suspicious) get one,
a run after the copy is saved. A photo on more than SAME_PHOTO_MAX ads is a placeholder, and blank (one
colour, a hash of 0) matches everything: neither counts.

Each run hashes the copies saved since the last (the ones saved before this existed, all on the first run),
then works out again the risk of those with a match and of their matches (runner.rescore); a run keeps an
ad's matches from its stored signals ("photo_elsewhere") as it keeps a seller's rating.
"""

import io
import logging

log = logging.getLogger("price_monitor")

BITS_APART = 6
SAME_PHOTO_MAX = 10  # as runner.SAME_PHOTO_MAX: more ads than this with one photo is a placeholder
PER_RUN = 3000  # copies hashed in a run at most (about a millisecond each)
_MASK = (1 << 64) - 1


def dhash(data):
    """The photo's difference hash: 9x8 grey, each pixel brighter than the one to its right or not; as a
    signed 64-bit number (what a BIGINT and SQLite hold)"""
    from PIL import Image  # only here: the rest of the monitor runs without Pillow

    with Image.open(io.BytesIO(data)) as img:
        pixels = list(img.convert("L").resize((9, 8), Image.LANCZOS).getdata())
    value = 0
    for row in range(8):
        for col in range(8):
            value = (value << 1) | (pixels[row * 9 + col] > pixels[row * 9 + col + 1])
    return value - (1 << 64) if value >= 1 << 63 else value


def apart(a, b):
    """How many of the two hashes' 64 bits differ"""
    return bin((a ^ b) & _MASK).count("1")


def hash_missing(db, limit=PER_RUN):
    """Hashes the saved copies of ads without a hash yet; returns their ids. One that can't be read stays
    without (tried again on the next run)"""
    rows = db.all("SELECT t.listing_id, t.data FROM listing_thumbs t JOIN listings l ON l.id = t.listing_id"
                  " WHERE t.data IS NOT NULL AND l.photo_hash IS NULL LIMIT ?", (limit,))
    done = []
    for r in rows:
        try:
            value = dhash(bytes(r["data"]))
        except Exception as e:  # not an image after all
            log.debug("Photo of listing %s not hashed: %s", r["listing_id"], e)
            continue
        db.execute("UPDATE listings SET photo_hash = ? WHERE id = ?", (value, r["listing_id"]))
        done.append(r["listing_id"])
    db.commit()
    return done


class Index:
    """Every hashed ad (blank ones left out), to look up an ad's matches on the other platforms"""

    def __init__(self, db, label):
        self.label = label  # platform name -> its label ("publi24" -> "Publi24")
        self.rows = [(r["id"], r["platform"], r["external_id"], int(r["photo_hash"])) for r in db.all(
            "SELECT id, platform, external_id, photo_hash FROM listings WHERE photo_hash IS NOT NULL AND photo_hash <> 0")]
        self.by_id = {r[0]: r for r in self.rows}

    def matches(self, listing_id):
        """The listings with its photo (any platform, itself left out); none for a placeholder"""
        me = self.by_id.get(listing_id)
        if me is None:
            return []
        found = [r for r in self.rows if r[0] != listing_id and apart(r[3], me[3]) <= BITS_APART]
        ads = {(r[1], r[2]) for r in found} - {(me[1], me[2])}
        return [] if len(ads) > SAME_PHOTO_MAX else found

    def elsewhere(self, listing_id):
        """Its photo on other platforms: {platform's label: how many ads}, in the labels' order; {} for none"""
        me = self.by_id.get(listing_id)
        counts = {}
        for r in self.matches(listing_id):
            if r[1] != me[1]:
                counts.setdefault(r[1], set()).add(r[2])
        return {self.label(p): len(ads) for p, ads in sorted(counts.items(), key=lambda kv: self.label(kv[0]))}

    def affected(self, ids):
        """Of these (just hashed), the ones with a match on another platform, and those matches: the ads
        whose note changes"""
        out = set()
        for i in ids:
            me = self.by_id.get(i)
            if me is None:
                continue
            other = [r[0] for r in self.matches(i) if r[1] != me[1]]
            if other:
                out.add(i)
                out.update(other)
        return out
