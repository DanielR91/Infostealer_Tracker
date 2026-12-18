#!/usr/bin/env python3
import os
import sys
import json
import time
import datetime
import requests

# Set base URL
API_BASE_URL = "https://api-pro.ransomware.live"
START_YEAR = 2025
MIN_REQUEST_INTERVAL_SECONDS = 1.05  # Stay safely under 60 req/min rate limit

# Manually load .env file if it exists to avoid external dependency issues
if os.path.exists(".env"):
    with open(".env") as f:
        for line in f:
            if line.strip() and not line.startswith("#"):
                parts = line.strip().split("=", 1)
                if len(parts) == 2:
                    os.environ[parts[0].strip()] = parts[1].strip()

# Retrieve API key
api_key = os.environ.get("RANSOMWARE_LIVE_API_KEY")

if not api_key:
    print("[ERROR] RANSOMWARE_LIVE_API_KEY environment variable is not set.")
    print("Please set it in your environment or in a .env file.")
    sys.exit(1)

# Configure headers
headers = {
    "X-API-KEY": api_key,
    "Accept": "application/json"
}

_last_request_ts = 0.0


def _respect_rate_limit():
    global _last_request_ts
    now = time.monotonic()
    elapsed = now - _last_request_ts
    if _last_request_ts > 0 and elapsed < MIN_REQUEST_INTERVAL_SECONDS:
        time.sleep(MIN_REQUEST_INTERVAL_SECONDS - elapsed)
    _last_request_ts = time.monotonic()


def make_request(endpoint, params=None, max_retries=3):
    url = f"{API_BASE_URL}{endpoint}"
    param_str = f" params={params}" if params else ""
    print(f"Fetching: {url}{param_str} ...")

    for attempt in range(max_retries):
        _respect_rate_limit()
        try:
            response = requests.get(url, headers=headers, params=params, timeout=30)
            if response.status_code == 200:
                return response.json()
            elif response.status_code == 401:
                print("[ERROR] Unauthorized (401). Check if your X-API-KEY is valid.")
                return None
            elif response.status_code == 404:
                print(f"[INFO] Endpoint returned 404 (no data) for {endpoint}{param_str}")
                return None
            elif response.status_code == 429:
                wait_s = 15 * (attempt + 1)
                print(f"[WARNING] Rate limited (429) on attempt {attempt + 1}/{max_retries}. Waiting {wait_s}s...")
                time.sleep(wait_s)
                continue
            elif response.status_code >= 500:
                wait_s = 5 * (attempt + 1)
                body = (response.text or "")[:300]
                print(f"[WARNING] Server error {response.status_code} on {endpoint}{param_str}: {body}. Retrying in {wait_s}s...")
                time.sleep(wait_s)
                continue
            else:
                body = (response.text or "")[:300]
                print(f"[ERROR] API returned status {response.status_code} for {endpoint}{param_str}: {body}")
                return None
        except Exception as e:
            wait_s = 5 * (attempt + 1)
            print(f"[WARNING] Connection error for {endpoint}{param_str} (attempt {attempt + 1}/{max_retries}): {e}")
            if attempt + 1 < max_retries:
                time.sleep(wait_s)

    print(f"[ERROR] Exhausted retries for {endpoint}{param_str}")
    return None


def ensure_list(response, name="response"):
    if response is None:
        return []
    if isinstance(response, list):
        return response
    if isinstance(response, dict):
        # Search for a list inside the dict keys
        for k, v in response.items():
            if isinstance(v, list):
                print(f"[DEBUG] Extracting list from '{name}.{k}' (length: {len(v)})")
                return v
        # Check if it's a dictionary of objects/dicts, e.g. {"id1": {...}, "id2": {...}}
        if response and all(isinstance(v, dict) for v in response.values()):
            print(f"[DEBUG] Converting dict values of {name} to list (length: {len(response)})")
            return list(response.values())
        print(f"[WARNING] Could not extract a list from {name} dict keys={list(response.keys())}")
    return []


def validate_key():
    res = make_request("/validate")
    if res:
        print(f"[SUCCESS] API Key is valid. Client identity: {res.get('client_id', 'Unknown')}")
        return True
    return False


def load_json_if_exists(path, default):
    if os.path.exists(path):
        try:
            with open(path) as f:
                return json.load(f)
        except Exception as e:
            print(f"[WARNING] Failed to load cached {path}: {e}")
    return default


def iter_year_months(start_year, end_year, end_month):
    """Yield (year, month) tuples from start_year-01 through end_year-end_month inclusive."""
    for y in range(start_year, end_year + 1):
        max_m = end_month if y == end_year else 12
        for m in range(1, max_m + 1):
            yield y, m


def sanitize_group_profile(profile):
    if isinstance(profile, dict):
        cleaned = dict(profile)
        cleaned.pop("client", None)
        return cleaned
    return profile


def slim_victim_record(v, v_id):
    """Keep only fields needed by the dashboard to keep victims.json fast and compact."""
    keep_fields = (
        "id",
        "victim",
        "group",
        "discovered",
        "attackdate",
        "country",
        "activity",
        "website",
        "infostealer",
        "press",
        "permalink",
    )
    slim = {}
    for field in keep_fields:
        val = v.get(field)
        if val not in (None, ""):
            slim[field] = val
    if "id" not in slim:
        slim["id"] = v_id
    return slim


def main():
    if not validate_key():
        print("[ERROR] Key validation failed. Exiting without modifying cached data.")
        sys.exit(1)

    os.makedirs("data", exist_ok=True)
    now_utc = datetime.datetime.now(datetime.timezone.utc)

    # Load existing cached victims indexed by YYYY-MM so a transient single-month error never drops data
    cached_victims = load_json_if_exists("data/victims.json", [])
    cached_by_month = {}
    if isinstance(cached_victims, list):
        for v in cached_victims:
            if isinstance(v, dict):
                disc = v.get("discovered") or ""
                if len(disc) >= 7:
                    cached_by_month.setdefault(disc[:7], []).append(v)

    # 1. Fetch victims month-by-month (Ransomware.live PRO API requires both `year` and `month`)
    print(f"\n--- Fetching victims month-by-month ({START_YEAR}-01 to {now_utc.year}-{now_utc.month:02d}) ---")
    raw_victims = []
    seen_ids = set()
    successful_months = 0
    failed_months = []

    for y, m in iter_year_months(START_YEAR, now_utc.year, now_utc.month):
        month_key = f"{y}-{m:02d}"
        resp = make_request("/victims/", params={"year": str(y), "month": f"{m:02d}"})
        if resp is None:
            failed_months.append(month_key)
            fallback = cached_by_month.get(month_key, [])
            if fallback:
                print(f"[WARNING] Using {len(fallback)} cached victims for failed month {month_key}")
                month_items = fallback
            else:
                month_items = []
        else:
            successful_months += 1
            month_items = ensure_list(resp, f"victims_{month_key}")

        for v in month_items:
            if not isinstance(v, dict):
                continue
            v_id = v.get("id") or f"{v.get('victim')}@{v.get('group')}"
            if v_id not in seen_ids:
                seen_ids.add(v_id)
                raw_victims.append((v_id, v))

    print(
        f"Retrieved {len(raw_victims)} unique victims across {successful_months} fetched months "
        f"({len(failed_months)} failed months)."
    )

    # Guard against wiping existing data if the API returned zero victims
    if len(raw_victims) == 0:
        print("[ERROR] Zero victims retrieved from API. Refusing to overwrite data/victims.json and data/summary.json.")
        sys.exit(1)

    # 2. Fetch SEC Form 8-K filings (2025 through current year)
    print(f"\n--- Fetching SEC 8-K filings ({START_YEAR} to {now_utc.year}) ---")
    sec_filings = []
    seen_filing_keys = set()
    sec_success_count = 0

    for y in range(now_utc.year, START_YEAR - 1, -1):
        resp = make_request("/8k", params={"year": str(y)})
        if resp is None:
            continue
        sec_success_count += 1
        for f in ensure_list(resp, f"sec_{y}"):
            if not isinstance(f, dict):
                continue
            f_key = (
                f.get("adsh")
                or f.get("link")
                or f.get("url")
                or f"{f.get('cik')}@{f.get('file_date') or f.get('filing_date')}"
            )
            if f_key not in seen_filing_keys:
                seen_filing_keys.add(f_key)
                sec_filings.append(f)

    if sec_success_count > 0:
        sec_filings.sort(key=lambda x: x.get("file_date") or x.get("filing_date") or "", reverse=True)
        with open("data/sec8k.json", "w") as f:
            json.dump(sec_filings, f, indent=2)
        print(f"Saved {len(sec_filings)} SEC 8-K filings to data/sec8k.json")
    else:
        print("[WARNING] All SEC 8-K requests failed. Keeping existing data/sec8k.json.")

    # Load existing cached groups details to avoid hitting endpoints repeatedly
    cached_groups = load_json_if_exists("data/groups.json", {})
    if not isinstance(cached_groups, dict):
        cached_groups = {}

    # 3. Process and Aggregate Data
    print("\n--- Aggregating threat intelligence metrics ---")

    total_domains_tracked = 0
    total_employees = 0
    total_users = 0
    total_thirdparties = 0

    family_aggregates = {}
    sector_exposure = {}
    country_exposure = {}
    country_totals = {}
    country_with_stealer = {}

    group_totals = {}
    group_with_stealer = {}

    monthly_ingestion = {}
    processed_victims = []

    for v_id, v in raw_victims:
        group_name = v.get("group")
        if not group_name:
            continue

        discovered_str = v.get("discovered") or ""
        country = v.get("country") or "Unknown"
        sector = v.get("activity") or "Unknown"
        infostealer = v.get("infostealer") if isinstance(v.get("infostealer"), dict) else {}

        # Tally total victims counts per country/group
        country_totals[country] = country_totals.get(country, 0) + 1
        group_totals[group_name] = group_totals.get(group_name, 0) + 1

        employees = infostealer.get("employees") or 0
        users = infostealer.get("users") or 0
        thirdparties = infostealer.get("thirdparties") or 0
        stealer_stats = infostealer.get("infostealer_stats")
        if not isinstance(stealer_stats, dict):
            stealer_stats = {}

        has_stealer = (
            employees > 0
            or users > 0
            or thirdparties > 0
            or len(stealer_stats) > 0
        )

        # Determine month for monthly trends (using discovered date)
        month_key = "Unknown"
        if len(discovered_str) >= 7:
            month_key = discovered_str[:7]  # e.g. "2026-05"

        if has_stealer:
            total_domains_tracked += 1
            total_employees += employees
            total_users += users
            total_thirdparties += thirdparties

            if month_key != "Unknown":
                monthly_ingestion[month_key] = monthly_ingestion.get(month_key, 0) + 1

            country_with_stealer[country] = country_with_stealer.get(country, 0) + 1
            group_with_stealer[group_name] = group_with_stealer.get(group_name, 0) + 1

            sector_exposure[sector] = sector_exposure.get(sector, 0) + employees + thirdparties
            country_exposure[country] = country_exposure.get(country, 0) + 1

            for family, count in stealer_stats.items():
                if family == "UNKNOWN" or not isinstance(count, (int, float)):
                    continue
                family_aggregates[family] = family_aggregates.get(family, 0) + int(count)

        processed_victims.append(slim_victim_record(v, v_id))

    # Sort processed victims by discovered date descending
    processed_victims.sort(key=lambda x: x.get("discovered", ""), reverse=True)

    # Save compact victims.json for fast frontend loading
    with open("data/victims.json", "w") as f:
        json.dump(processed_victims, f, separators=(",", ":"))
    print(f"Saved {len(processed_victims)} parsed victims to data/victims.json")

    monthly_data = [
        {"month": m, "count": monthly_ingestion[m]}
        for m in sorted(monthly_ingestion.keys())
        if m != "Unknown"
    ]
    family_stats = [
        {"name": k, "count": v}
        for k, v in sorted(family_aggregates.items(), key=lambda x: x[1], reverse=True)
    ]
    sector_stats = [
        {"name": k, "count": v}
        for k, v in sorted(sector_exposure.items(), key=lambda x: x[1], reverse=True)
    ]
    country_stats = [
        {"name": k, "count": v}
        for k, v in sorted(country_exposure.items(), key=lambda x: x[1], reverse=True)
    ]

    country_pct_stats = []
    for c, total in country_totals.items():
        if total >= 3:
            with_stealer = country_with_stealer.get(c, 0)
            pct = (with_stealer / total) * 100
            country_pct_stats.append({
                "name": c,
                "percent": pct,
                "total_victims": total,
                "stealer_victims": with_stealer,
            })
    country_pct_stats.sort(key=lambda x: x["percent"], reverse=True)

    group_pct_stats = []
    for g, total in group_totals.items():
        if total >= 3:
            with_stealer = group_with_stealer.get(g, 0)
            pct = (with_stealer / total) * 100
            group_pct_stats.append({
                "group": g,
                "percent": pct,
                "total_victims": total,
                "stealer_victims": with_stealer,
            })
    group_pct_stats.sort(key=lambda x: x["percent"], reverse=True)

    summary = {
        "totals": {
            "domains_tracked": total_domains_tracked,
            "employees_exposed": total_employees,
            "users_exposed": total_users,
            "thirdparties_exposed": total_thirdparties,
            "stealer_families_count": len(family_stats),
        },
        "families": family_stats,
        "monthly": monthly_data,
        "sectors": sector_stats,
        "countries": country_stats,
        "countries_pct": country_pct_stats,
        "groups_pct": group_pct_stats,
        "last_update": now_utc.isoformat().replace("+00:00", "Z"),
    }

    with open("data/summary.json", "w") as f:
        json.dump(summary, f, indent=2)
    print("Saved aggregated metrics to data/summary.json")

    # 4. Fetch group details for top 25 groups with most victims (with caching)
    print("\n--- Fetching ransomware group profiles (with caching) ---")
    top_groups = sorted(group_totals.items(), key=lambda x: x[1], reverse=True)[:25]
    groups_detailed = {}

    for g_name, count in top_groups:
        if g_name in cached_groups and isinstance(cached_groups[g_name], dict):
            print(f"Reusing cached profile for group: {g_name}")
            groups_detailed[g_name] = sanitize_group_profile(cached_groups[g_name])
        else:
            print(f"Fetching fresh profile for group: {g_name}")
            detail = make_request(f"/groups/{g_name}") or make_request(f"/group/{g_name}")
            if detail:
                groups_detailed[g_name] = sanitize_group_profile(detail)
            else:
                groups_detailed[g_name] = {
                    "description": f"No detailed profile available for group '{g_name}'. Tracked victims: {count}.",
                    "victims": count,
                    "firstseen": None,
                    "lastseen": None,
                    "locations": [],
                    "ttps": [],
                    "vulnerabilities": [],
                    "tools": [],
                }

    with open("data/groups.json", "w") as f:
        json.dump(groups_detailed, f, indent=2)
    print("Saved group profiles to data/groups.json")
    print("\nData synchronization pipeline complete!")


if __name__ == "__main__":
    main()
