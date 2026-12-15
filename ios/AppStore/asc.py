"""Small App Store Connect API helper for CI.

  python3 asc.py team    <bundle-id> <AuthKey.p8>   prints the Team ID (registers the bundle ID if missing)
  python3 asc.py prepare <bundle-id> <AuthKey.p8>   readies version for review: newest processed build,
                                                    review notes + contact, content rights, free price,
                                                    all territories
  python3 asc.py submit  <bundle-id> <AuthKey.p8>   submits the prepared version for App Review

Reads ASC_KEY_ID and ASC_ISSUER_ID (and APPLE_TEAM_ID, REVIEW_FIRST_NAME, REVIEW_LAST_NAME,
REVIEW_PHONE, REVIEW_EMAIL, VERSION) from the environment. App Privacy answers cannot be set
through the API: they are given once in App Store Connect.
"""
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

import jwt

API = "https://api.appstoreconnect.apple.com"
HERE = os.path.dirname(os.path.abspath(__file__))


class Client:
    def __init__(self, key_path):
        with open(key_path) as f:
            self.key = f.read()
        self.tok = None
        self.made = 0

    def token(self):
        now = int(time.time())
        if not self.tok or now - self.made > 600:
            self.tok = jwt.encode(
                {"iss": os.environ["ASC_ISSUER_ID"], "iat": now, "exp": now + 900, "aud": "appstoreconnect-v1"},
                self.key, algorithm="ES256", headers={"kid": os.environ["ASC_KEY_ID"], "typ": "JWT"})
            self.made = now
        return self.tok

    def call(self, method, path, body=None, ok_missing=False, fatal=True):
        url = path if path.startswith("http") else API + path
        req = urllib.request.Request(url, method=method, data=json.dumps(body).encode() if body else None,
                                     headers={"Authorization": "Bearer " + self.token(),
                                              "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                raw = r.read()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            if ok_missing and e.code == 404:
                return None
            detail = e.read().decode(errors="replace")[:800]
            msg = f"App Store Connect API {method} {path.split('?')[0]}: HTTP {e.code} {detail}"
            if fatal:
                print("::error::" + msg, file=sys.stderr)
                raise SystemExit(1)
            print("::warning::" + msg, file=sys.stderr)
            return None

    def all(self, path):
        out, url = [], path
        while url:
            page = self.call("GET", url)
            out += page.get("data", [])
            url = page.get("links", {}).get("next")
        return out


def q(params):
    return "?" + urllib.parse.urlencode(params)


def app_id(c, bundle_id):
    apps = c.call("GET", "/v1/apps" + q({"filter[bundleId]": bundle_id}))["data"]
    apps = [a for a in apps if a["attributes"]["bundleId"] == bundle_id]
    if not apps:
        print(f"::error::no app with bundle ID {bundle_id} in App Store Connect", file=sys.stderr)
        raise SystemExit(1)
    return apps[0]["id"]


def editable_version(c, aid):
    versions = c.call("GET", f"/v1/apps/{aid}/appStoreVersions" + q({"filter[platform]": "IOS", "limit": 20}))["data"]
    editable = {"PREPARE_FOR_SUBMISSION", "DEVELOPER_REJECTED", "REJECTED", "METADATA_REJECTED", "INVALID_BINARY"}
    for v in versions:
        state = v["attributes"].get("appVersionState") or v["attributes"].get("appStoreState")
        if state in editable:
            return v
    print("::error::no App Store version waiting for submission (already in review?)", file=sys.stderr)
    raise SystemExit(1)


def upload_report(c, aid):
    """Why an uploaded build never showed up: Apple's build upload records (App Store Connect API 4)."""
    for path in (f"/v1/apps/{aid}/buildUploads?limit=10", f"/v1/buildUploads?filter[app]={aid}&limit=10"):
        page = c.call("GET", path, fatal=False)
        if not page:
            continue
        rows = page.get("data", [])
        print(f"build uploads ({path.split('?')[0]}): {len(rows)}")
        for r in rows:
            print("  " + json.dumps(r.get("attributes", {}), ensure_ascii=False)[:1500], flush=True)
        return


def apps(_bundle_id, key_path):
    """Every app in the account: name, bundle ID, versions."""
    c = Client(key_path)
    for a in c.all("/v1/apps?limit=200"):
        at = a["attributes"]
        versions = c.call("GET", f"/v1/apps/{a['id']}/appStoreVersions?limit=5", fatal=False) or {}
        vs = ", ".join(f"{v['attributes']['versionString']} {v['attributes'].get('appVersionState') or v['attributes'].get('appStoreState')}"
                       for v in versions.get("data", []))
        print(f"{at['name']!r}  bundle={at['bundleId']}  id={a['id']}  [{vs}]", flush=True)


# MARK: commands

def team(bundle_id, key_path):
    if os.environ.get("APPLE_TEAM_ID"):
        return os.environ["APPLE_TEAM_ID"].strip()
    c = Client(key_path)
    found = [b for b in c.call("GET", "/v1/bundleIds" + q({"filter[identifier]": bundle_id, "limit": 50}))["data"]
             if b["attributes"]["identifier"] == bundle_id]
    if not found:
        print(f"registering bundle ID {bundle_id}", file=sys.stderr)
        made = c.call("POST", "/v1/bundleIds", {"data": {"type": "bundleIds", "attributes": {
            "identifier": bundle_id, "name": "TV", "platform": "IOS"}}})
        found = [made["data"]]
    return found[0]["attributes"].get("seedId", "")


def prepare(bundle_id, key_path):
    c = Client(key_path)
    aid = app_id(c, bundle_id)
    v = editable_version(c, aid)
    vid, vstr = v["id"], v["attributes"]["versionString"]
    print(f"version {vstr}: {v['attributes'].get('appVersionState') or v['attributes'].get('appStoreState')}", flush=True)

    # 1. newest processed build of this version
    build = None
    for attempt in range(40):    # up to 20 minutes for Apple to finish processing
        page = c.call("GET", "/v1/builds" + q({"filter[app]": aid, "sort": "-uploadedDate", "limit": 20,
                                                "include": "preReleaseVersion"}))
        versions = {x["id"]: x["attributes"].get("version") for x in page.get("included", [])
                    if x["type"] == "preReleaseVersions"}
        builds = page["data"]
        if attempt == 0:
            print(f"builds in App Store Connect: {len(builds)}")
            for b in builds:
                pv = versions.get(((b.get("relationships") or {}).get("preReleaseVersion") or {}).get("data", {}).get("id"))
                a = b["attributes"]
                print(f"  {pv} ({a.get('version')}): {a.get('processingState')}, uploaded {a.get('uploadedDate')}"
                      + (", expired" if a.get("expired") else ""), flush=True)
        def ver(b):
            return versions.get(((b.get("relationships") or {}).get("preReleaseVersion") or {}).get("data", {}).get("id"))
        mine = [b for b in builds if ver(b) == vstr]
        valid = [b for b in mine if b["attributes"].get("processingState") == "VALID" and not b["attributes"].get("expired")]
        if valid:
            build = valid[0]
            break
        if mine and all(b["attributes"].get("processingState") in ("INVALID", "FAILED") for b in mine):
            print("::error::Apple rejected the uploaded build during processing: see the e-mail from App Store Connect",
                  file=sys.stderr)
            raise SystemExit(1)
        if not mine and attempt >= 2:
            upload_report(c, aid)
            print(f"::error::no uploaded build for version {vstr}: upload one (workflow with 'upload')", file=sys.stderr)
            raise SystemExit(1)
        print(f"waiting for the build to finish processing ({mine[0]['attributes'].get('processingState') if mine else 'not visible yet'})…", flush=True)
        time.sleep(30)
    if not build:
        print("::error::the build is still processing: run again later", file=sys.stderr)
        raise SystemExit(1)
    if build["attributes"].get("usesNonExemptEncryption") is None:
        c.call("PATCH", f"/v1/builds/{build['id']}", {"data": {"type": "builds", "id": build["id"],
               "attributes": {"usesNonExemptEncryption": False}}}, fatal=False)
    c.call("PATCH", f"/v1/appStoreVersions/{vid}/relationships/build",
           {"data": {"type": "builds", "id": build["id"]}})
    print(f"build {build['attributes']['version']} selected")

    # 2. App Review information
    folder = "listing-cartv" if bundle_id.endswith(".cartv") else "listing"
    with open(os.path.join(HERE, folder, "metadata/review_information/notes.txt")) as f:
        notes = f.read().strip()
    attrs = {"notes": notes, "demoAccountRequired": False}
    for env, key in (("REVIEW_FIRST_NAME", "contactFirstName"), ("REVIEW_LAST_NAME", "contactLastName"),
                     ("REVIEW_PHONE", "contactPhone"), ("REVIEW_EMAIL", "contactEmail")):
        if os.environ.get(env, "").strip():
            attrs[key] = os.environ[env].strip()
    missing = [k for k in ("contactFirstName", "contactLastName", "contactPhone", "contactEmail") if k not in attrs]
    detail = c.call("GET", f"/v1/appStoreVersions/{vid}/appStoreReviewDetail", ok_missing=True)
    if detail and detail.get("data"):
        did = detail["data"]["id"]
        have = detail["data"]["attributes"]
        missing = [k for k in missing if not have.get(k)]
        if missing:
            # Apple only accepts an update that includes the whole contact; the notes saved earlier stay
            attrs = {}
        if attrs:
            c.call("PATCH", f"/v1/appStoreReviewDetails/{did}",
                   {"data": {"type": "appStoreReviewDetails", "id": did, "attributes": attrs}}, fatal=False)
    else:
        c.call("POST", "/v1/appStoreReviewDetails", {"data": {"type": "appStoreReviewDetails", "attributes": attrs,
               "relationships": {"appStoreVersion": {"data": {"type": "appStoreVersions", "id": vid}}}}})
    print("review notes saved" + (f"; contact still missing: {', '.join(missing)}" if missing else " with contact"))

    # 3. content rights: the app plays third-party streams the user adds
    c.call("PATCH", f"/v1/apps/{aid}", {"data": {"type": "apps", "id": aid,
           "attributes": {"contentRightsDeclaration": "USES_THIRD_PARTY_CONTENT"}}}, fatal=False)
    print("content rights declared")

    # 4. free
    schedule = c.call("GET", f"/v1/apps/{aid}/appPriceSchedule", ok_missing=True, fatal=False)
    if not (schedule and schedule.get("data")):
        points = c.call("GET", f"/v1/apps/{aid}/appPricePoints" + q({"filter[territory]": "USA", "limit": 200}))["data"]
        free = [p for p in points if float(p["attributes"].get("customerPrice") or 0) == 0]
        if free:
            c.call("POST", "/v1/appPriceSchedules", {
                "data": {"type": "appPriceSchedules", "relationships": {
                    "app": {"data": {"type": "apps", "id": aid}},
                    "baseTerritory": {"data": {"type": "territories", "id": "USA"}},
                    "manualPrices": {"data": [{"type": "appPrices", "id": "${price0}"}]}}},
                "included": [{"type": "appPrices", "id": "${price0}", "attributes": {"startDate": None},
                              "relationships": {"appPricePoint": {"data": {"type": "appPricePoints", "id": free[0]["id"]}}}}]},
                fatal=False)
            print("price: free")
    else:
        print("price already set")

    # 5. every territory, and new ones automatically
    avail = c.call("GET", f"/v1/apps/{aid}/appAvailabilityV2", ok_missing=True, fatal=False)
    if not (avail and avail.get("data")):
        territories = [t["id"] for t in c.all("/v1/territories?limit=200")]
        c.call("POST", "/v2/appAvailabilities", {
            "data": {"type": "appAvailabilities", "attributes": {"availableInNewTerritories": True},
                     "relationships": {
                         "app": {"data": {"type": "apps", "id": aid}},
                         "territoryAvailabilities": {"data": [{"type": "territoryAvailabilities", "id": f"${{{t}}}"} for t in territories]}}},
            "included": [{"type": "territoryAvailabilities", "id": f"${{{t}}}", "attributes": {"available": True},
                          "relationships": {"territory": {"data": {"type": "territories", "id": t}}}} for t in territories]},
            fatal=False)
        print(f"available in {len(territories)} countries and regions")
    else:
        print("availability already set")

    print("\nOnly App Privacy is left for App Store Connect (it cannot be set through the API)."
          + ("" if not missing else " Also the App Review contact."))


def submit(bundle_id, key_path):
    c = Client(key_path)
    aid = app_id(c, bundle_id)
    v = editable_version(c, aid)
    vid = v["id"]
    subs = c.call("GET", "/v1/reviewSubmissions" + q({"filter[app]": aid, "filter[platform]": "IOS",
                                                       "filter[state]": "READY_FOR_REVIEW,UNRESOLVED_ISSUES"}))["data"]
    if subs:
        sid = subs[0]["id"]
    else:
        sid = c.call("POST", "/v1/reviewSubmissions", {"data": {"type": "reviewSubmissions",
                     "attributes": {"platform": "IOS"},
                     "relationships": {"app": {"data": {"type": "apps", "id": aid}}}}})["data"]["id"]
    items = c.call("GET", f"/v1/reviewSubmissions/{sid}/items")["data"]
    if not items:
        c.call("POST", "/v1/reviewSubmissionItems", {"data": {"type": "reviewSubmissionItems", "relationships": {
            "reviewSubmission": {"data": {"type": "reviewSubmissions", "id": sid}},
            "appStoreVersion": {"data": {"type": "appStoreVersions", "id": vid}}}}})
    c.call("PATCH", f"/v1/reviewSubmissions/{sid}", {"data": {"type": "reviewSubmissions", "id": sid,
           "attributes": {"submitted": True}}})
    print(f"version {v['attributes']['versionString']} submitted for App Review")


if __name__ == "__main__":
    cmds = {"team": lambda b, k: print(team(b, k)), "prepare": prepare, "submit": submit, "apps": apps}
    if len(sys.argv) == 4 and sys.argv[1] in cmds:
        cmds[sys.argv[1]](sys.argv[2], sys.argv[3])
    else:
        print(__doc__)
        raise SystemExit(2)
