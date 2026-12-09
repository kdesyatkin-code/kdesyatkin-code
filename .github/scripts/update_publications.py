#!/usr/bin/env python3
"""Auto-update of the "Publications & Data" section in the profile README.

Sources (public, no credentials required):
  1. ORCID public API  — https://pub.orcid.org/v3.0/<orcid>/works
  2. Zenodo search API — records whose creators carry the ORCID iD.

Deduplication is by DOI: Zenodo records are merged by concept DOI and the
newest published version is shown; works from different sources with the
same DOI appear once. Deleted Zenodo records (HTTP 404/410) are skipped.

Only the text between the AUTO-PUBLICATIONS markers in README.md is
replaced; the rest of the file is left byte-for-byte unchanged. The
generated block is fully deterministic, so re-running without new
publications produces no file change and (in CI) no commit.

Stdlib only — runs on a plain python3 (GitHub Actions ubuntu runner).
"""

import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

ORCID_ID = os.environ.get("PUBS_ORCID", "0009-0003-0223-5671")
README_PATH = os.environ.get("PUBS_README", "README.md")
BEGIN = "<!-- BEGIN AUTO-PUBLICATIONS -->"
END = "<!-- END AUTO-PUBLICATIONS -->"
NOTE = (
    "<!-- Секция генерируется автоматически workflow update-publications.yml "
    "(источники: ORCID + Zenodo, дедупликация по DOI). Не редактировать вручную: "
    "правок между маркерами они не переживут. -->"
)
ZENODO = "https://zenodo.org"
UA = "kdesyatkin-code-profile-publications-updater/1.0 (GitHub Actions)"

TYPE_LABELS = {
    "publication_preprint": "preprint · препринт",
    "publication_workingpaper": "working paper · рабочая статья",
    "publication": "publication · публикация",
    "dataset": "data set · набор данных",
    "software": "software · программное обеспечение",
    "other": "other · прочее",
}


def get_json(url, retries=4):
    """GET JSON with redirects, retries and exponential backoff."""
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": UA})
    delay = 5
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code in (404, 410):
                return None  # record gone (deleted)
            if exc.code in (403, 429, 500, 502, 503, 504) and attempt < retries - 1:
                retry_after = exc.headers.get("Retry-After")
                time.sleep(int(retry_after) if (retry_after or "").isdigit() else delay)
                delay *= 2
                continue
            raise
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError):
            if attempt < retries - 1:
                time.sleep(delay)
                delay *= 2
                continue
            raise


def norm_doi(doi):
    return re.sub(r"^https?://(dx\.)?doi\.org/", "", (doi or "").strip().lower())


def orcid_entries():
    """All DOIs declared on the ORCID record, plus fallback metadata per DOI."""
    data = get_json("https://pub.orcid.org/v3.0/%s/works" % urllib.parse.quote(ORCID_ID))
    entries = []
    for grp in (data.get("group") or []):
        for w in (grp.get("work") or grp.get("work-summary") or []):
            if "work-summary" in w:  # summary item itself
                item = w
                pubs = None
            else:
                item = w
            ws = (item.get("work-summary") or [item])[0]
            dois = [
                norm_doi(e.get("external-id-value"))
                for e in (item.get("external-ids", {}).get("external-id") or [])
                if e.get("external-id-type") == "doi"
            ]
            title = ((ws.get("title") or {}).get("title") or {}).get("value") or ""
            pdate = ((ws.get("publication-date") or {}) or {}).get("value") or ""
            wtype = ws.get("type") or ""
            entries.append({"dois": [d for d in dois if d], "title": title,
                            "date": pdate, "type": wtype})
    return entries


def zenodo_latest_versions():
    """Newest published version for every concept published by this ORCID owner."""
    concepts = {}
    start = 0
    while True:
        url = ("%s/api/records?q=%s&size=25&from=%d" %
               (ZENODO, urllib.parse.quote("creators.orcid:" + ORCID_ID), start))
        data = get_json(url)
        hits = data.get("hits", {}).get("hits", [])
        for h in hits:
            concepts[h.get("conceptdoi") or norm_doi(h.get("doi"))] = h
        total = data.get("hits", {}).get("total")
        start += 25
        if not isinstance(total, int) or start >= total or not hits:
            break
    return concepts


def zenodo_record_by_recid(recid):
    return get_json("%s/api/records/%s" % (ZENODO, recid))


def zenodo_newest_version(conceptrecid):
    """All versions of a concept, newest published first (defensive sort)."""
    url = ("%s/api/records?q=%s&all_versions=true&size=25" %
           (ZENODO, urllib.parse.quote("conceptrecid:%s" % conceptrecid)))
    data = get_json(url)
    hits = [h for h in data.get("hits", {}).get("hits", [])
            if h.get("status") == "published"]

    def key(h):
        m = h.get("metadata", {})
        return (m.get("publication_date") or h.get("publication_date") or "",
                h.get("created") or "", h.get("id") or 0)

    hits.sort(key=key, reverse=True)
    return hits[0] if hits else None


def record_fields(rec):
    m = rec.get("metadata", {})
    rt = m.get("resource_type", {}) or {}
    type_key = "%s_%s" % (rt.get("type"), rt.get("subtype"))
    label = TYPE_LABELS.get(type_key) or TYPE_LABELS.get(rt.get("type")) or rt.get("title") or "publication · публикация"
    license_id = (m.get("license") or {}).get("id") or ""
    version = m.get("version") or ""
    pubdate = m.get("publication_date") or rec.get("publication_date") or ""
    doi = norm_doi(rec.get("conceptdoi") or rec.get("doi"))  # concept DOI — стабильный ключ и ссылка
    html = ((rec.get("links") or {}).get("html")) or ("%s/records/%s" % (ZENODO, rec.get("id")))
    return {
        "key": "doi:" + doi,
        "doi": doi,
        "title": (m.get("title") or rec.get("title") or "").strip(),
        "type": label,
        "date": pubdate,
        "version": version,
        "license": license_id,
        "html": html,
    }


def collect():
    entries = {}  # dedup key -> display fields
    deleted_orcid_dois = set()

    # 1. Zenodo records of the owner (search by creator ORCID): concept -> newest version.
    for conceptdoi, hit in zenodo_latest_versions().items():
        recid = (hit.get("metadata") or {}).get("_conceptrecid") or hit.get("conceptrecid") or hit.get("id")
        rec = zenodo_newest_version(recid) or hit
        fields = record_fields(rec)
        entries[fields["key"]] = fields

    # 2. ORCID works: Zenodo DOIs resolve to their concept (dedup with 1);
    #    non-Zenodo DOIs become standalone entries.
    for e in orcid_entries():
        resolved = False
        for doi in e["dois"]:
            m = re.match(r"^10\.5281/zenodo\.(\d+)$", doi)
            if not m:
                continue
            rec = zenodo_record_by_recid(m.group(1))
            if rec is None:
                deleted_orcid_dois.add(doi)
                continue
            fields = record_fields(rec)
            entries[fields["key"]] = fields  # Zenodo record wins for the concept
            resolved = True
        if e["dois"] and not resolved and not all(d in deleted_orcid_dois for d in e["dois"]):
            for doi in e["dois"]:
                if doi in deleted_orcid_dois:
                    continue
                key = "doi:" + doi
                if key not in entries:
                    entries[key] = {
                        "key": key, "doi": doi, "title": e["title"],
                        "type": TYPE_LABELS.get(e["type"], "publication · публикация"),
                        "date": e["date"], "version": "", "license": "",
                        "html": "https://doi.org/" + doi,
                    }

    # Deleted concept (record 410) must not linger via stale badge keys.
    for key in list(entries):
        doi = key[4:]
        m = re.match(r"^10\.5281/zenodo\.(\d+)$", doi)
        if m and zenodo_record_by_recid(m.group(1)) is None:
            entries.pop(key)

    items = list(entries.values())
    items.sort(key=lambda x: (x["date"] or "", x["doi"]), reverse=True)
    return items


def render(items):
    lines = [NOTE, ""]
    if not items:
        lines.append("_Публикаций пока нет · No publications yet._")
    for it in items:
        badge = "[![DOI](https://zenodo.org/badge/DOI/%s.svg)](https://doi.org/%s)" % (it["doi"], it["doi"])
        meta_bits = [it["type"]]
        if it["date"]:
            meta_bits.append(it["date"])
        if it["version"]:
            meta_bits.append(it["version"])
        if it["license"]:
            meta_bits.append(it["license"].upper())
        title = "[%s](%s)" % (it["title"], it["html"])
        lines.append("- %s **%s** — %s" % (badge, title, " · ".join(meta_bits)))
    return "\n".join(lines)


def main():
    items = collect()
    block = render(items)

    with open(README_PATH, "r", encoding="utf-8") as fh:
        text = fh.read()

    if BEGIN not in text or END not in text:
        print("ERROR: markers not found in %s — README not touched." % README_PATH, file=sys.stderr)
        return 2

    pattern = re.compile(re.escape(BEGIN) + r".*?" + re.escape(END), re.DOTALL)
    replacement = BEGIN + "\n" + block + "\n" + END
    new_text = pattern.sub(lambda _m: replacement, text, count=1)

    if new_text == text:
        print("No changes (%d items). README untouched." % len(items))
        return 0

    with open(README_PATH, "w", encoding="utf-8") as fh:
        fh.write(new_text)
    print("Updated Publications & Data section (%d items)." % len(items))
    return 0


if __name__ == "__main__":
    sys.exit(main())
