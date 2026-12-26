# PyDataMap.py
import asyncio
import json
import math
import re
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

import folium
from folium.plugins import MarkerCluster
import pandas as pd
from geopy.geocoders import Nominatim
from geopy.extra.rate_limiter import RateLimiter
from playwright.async_api import async_playwright

CACHE_FILE = Path("geocode_cache.json")

ESRI_TILE_URL = 'https://server.arcgisonline.com/ArcGIS/rest/services/World_Street_Map/MapServer/tile/{z}/{y}/{x}'
ESRI_ATTR = 'Tiles &copy; Esri &mdash; Source: Esri, DeLorme, NAVTEQ, USGS, Intermap, iPC, NRCAN, Esri Japan, METI, Esri China (Hong Kong), Esri (Thailand), TomTom, 2012'

# Each Meetup Pro network this project tracks. PyData keeps its original
# filenames so existing links (GitHub Pages, README, anyone's bookmarks)
# keep working; new networks get their own prefix instead of being folded
# into the pydata_* files.
#
# Manually-added (non-Meetup) groups for every network live together in one
# shared CSV (manual_csv_file, currently groups_manual.csv) rather than one
# manual CSV per network — see load_manual_groups() for how rows are
# filtered to the right network via their 'network' column.
NETWORKS = {
    'pydata': {
        'label': 'PyData',
        'meetup_pro_url': 'https://www.meetup.com/pro/pydata/',
        'csv_file': 'pydata_groups.csv',
        'manual_csv_file': 'groups_manual.csv',
        'min_expected_groups': 135,
        'map_prefix': 'pydata',
    },
    'psf': {
        'label': 'PSF Python Network',
        'meetup_pro_url': 'https://www.meetup.com/pro/python-software-foundation-meetups/',
        'csv_file': 'psf_groups.csv',
        'manual_csv_file': 'groups_manual.csv',
        'min_expected_groups': 90,
        'map_prefix': 'psf',
    },
    'pytexas': {
        'label': 'PyTexas',
        'meetup_pro_url': 'https://www.meetup.com/pro/pytexas/',
        'csv_file': 'pytexas_groups.csv',
        'manual_csv_file': 'groups_manual.csv',
        'min_expected_groups': 5,
        'map_prefix': 'pytexas',
    },
}

NETWORK_LABELS = {key: cfg['label'] for key, cfg in NETWORKS.items()}

# Columns that should always be whole numbers (never floats or sets)
INT_COLUMNS = ['members', 'past_events_count', 'organizer_count', 'days_since_last_event', 'pro_network_misses', 'upcoming_events_count']


def sanitise_int(value, default=None):
    """Coerce a value to int, handling NaN, sets, floats, and strings."""
    if isinstance(value, set):
        value = next(iter(value), None)
    try:
        if value is None or (isinstance(value, float) and math.isnan(value)):
            return default
        return int(float(value))
    except (TypeError, ValueError):
        return default


def sanitise_dataframe(df):
    """Ensure integer columns are stored as nullable integers in the DataFrame."""
    for col in INT_COLUMNS:
        if col in df.columns:
            df[col] = df[col].apply(lambda x: sanitise_int(x))
            df[col] = pd.array(df[col], dtype=pd.Int64Dtype())
    return df


def is_pro_flag(value):
    """True only for a real True. Blank cells in the CSV load as NaN, which is
    truthy, so plain truthiness counted non-Pro rows (e.g. PSF's manual
    pyladies.com groups) as cached Pro groups and made the completeness check
    compare against an inflated total."""
    return value is True or (not isinstance(value, float) and bool(value))


def get_cached_groups(csv_file, network_key):
    if Path(csv_file).exists():
        df = pd.read_csv(csv_file)
        if 'in_pro_network' not in df.columns:
            df['in_pro_network'] = False
        if 'pro_network_misses' not in df.columns:
            df['pro_network_misses'] = 0
        if 'non_meetup' not in df.columns:
            df['non_meetup'] = False
        else:
            df['non_meetup'] = df['non_meetup'].fillna(False).astype(bool)
        # Rows with a non-blank 'source' were added via the manual CSV at some
        # point (discord/conference/university/github/etc.) and are always
        # non-Meetup, regardless of what non_meetup was saved as previously —
        # this self-heals rows that were merged in before the non_meetup
        # column existed and got defaulted to False.
        if 'source' in df.columns:
            has_source = df['source'].notna() & (df['source'].astype(str).str.strip() != '')
            df.loc[has_source, 'non_meetup'] = True
        # Every row in this file belongs to this network. Older CSVs (from
        # before multi-network support) won't have the column at all.
        if 'network' not in df.columns:
            df['network'] = network_key
        else:
            df['network'] = df['network'].fillna(network_key)
        # Backwards compat: derive count from old boolean column if present
        if 'upcoming_events_count' not in df.columns:
            if 'has_upcoming_events' in df.columns:
                df['upcoming_events_count'] = df['has_upcoming_events'].apply(lambda x: 1 if x else 0)
            else:
                df['upcoming_events_count'] = 0
        df = sanitise_dataframe(df)
        return df.to_dict(orient='records')
    return None


def load_manual_groups(manual_csv_file, network_key):
    """Load manually-added (non-Meetup) groups for one network.

    All networks' manually-added groups live together in one shared CSV
    (rather than a separate manual CSV per network) so a group that's
    relevant to more than one network only needs to be entered once. Each
    row's 'network' column says which network(s) it belongs to — a single
    key (e.g. 'pydata') or a comma-separated list (e.g. 'pydata,psf') for a
    group that should appear on more than one network's maps. Only rows
    whose network column includes network_key are returned.
    """
    if not manual_csv_file:
        return []
    manual_path = Path(manual_csv_file)
    if not manual_path.exists():
        return []
    df = pd.read_csv(manual_path)
    df = sanitise_dataframe(df)
    if 'source' not in df.columns:
        df['source'] = 'manual'

    if 'network' not in df.columns:
        raise ValueError(
            f"{manual_path} is missing a required 'network' column — since "
            "manual groups for every network now live in one shared file, "
            "each row must say which network(s) it belongs to (e.g. "
            "'pydata' or 'pydata,psf')."
        )

    def _belongs_to_network(value):
        networks = [n.strip() for n in str(value or '').split(',') if n.strip()]
        return network_key in networks

    df = df[df['network'].apply(_belongs_to_network)].copy()

    # Manual groups have no Meetup presence and therefore no reliable
    # activity data (upcoming/past events). Default them to non_meetup so
    # they render with a neutral marker instead of active/inactive styling,
    # unless the CSV explicitly overrides this per-row.
    if 'non_meetup' not in df.columns:
        df['non_meetup'] = True
    else:
        df['non_meetup'] = df['non_meetup'].fillna(True).astype(bool)
    records = df.to_dict(orient='records')
    print(f"Loaded {len(records)} manual groups for '{network_key}' from {manual_path}")
    return records


# Scrape all groups listed on a Meetup Pro network page (e.g.
# meetup.com/pro/pydata or meetup.com/pro/python-software-foundation-meetups).
# Every Meetup Pro network page has the same structure, so this one scraper
# works for any of them — just point it at a different pro_network_url.
_EXTRACT_GROUPS_JS = '''
    () => {
        const results = [];
        document.querySelectorAll('[data-testid="group"]').forEach(el => {
            const link = el.querySelector('a');
            const url = link?.href || '';
            if (!url) return;
            const text = el.innerText;
            const memberMatch = text.match(/([\\d,]+)\\s*members?/i);
            const ratingMatch = text.match(/^([\\d.]+)$/m);
            const lines = text.split('\\n').map(l => l.trim()).filter(Boolean);
            const firstLine = lines[0] || '';
            const locationMatch = firstLine.match(/^([^,]+),\\s*(\\d+)$/);
            const cleanUrl = url.split('?')[0];
            results.push({
                name: el.querySelector('h3')?.textContent?.trim() || '',
                url: cleanUrl,
                urlname: cleanUrl.match(/meetup\\.com\\/([^\\/]+)/)?.[1] || '',
                members: memberMatch ? parseInt(memberMatch[1].replace(/,/g, '')) : null,
                city: locationMatch ? locationMatch[1] : firstLine.split(',')[0],
                rating: ratingMatch ? parseFloat(ratingMatch[1]) : null,
            });
        });
        return results;
    }
'''


async def scrape_meetup_pro_network(pro_network_url, network_key):
    # The Pro network page only renders ~20 cards at a time (infinite scroll),
    # and on GitHub Actions runners the scroll never loads more, so scrolling
    # topped out at 20 groups every run. The page itself fetches the *complete*
    # active group list in one GraphQL call (getProNetworkGroupsGeoByUrlname,
    # first=500), so read that response instead and keep the scroll loop only
    # as a fallback if the call is not seen or comes back empty.
    api_nodes = []

    async def on_response(response):
        try:
            post = response.request.post_data or ''
            if 'getProNetworkGroupsGeoByUrlname' not in post:
                return
            body = await response.json()
            edges = body['data']['proNetwork']['groupsSearch']['edges']
            api_nodes.extend(e['node'] for e in edges)
        except Exception as exc:  # response shape changed / not JSON: fall back to scrolling
            print(f"[{network_key}] Could not read Pro groups API response: {exc}")

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        page = await browser.new_page(viewport={'width': 1280, 'height': 800})
        page.on('response', lambda r: asyncio.ensure_future(on_response(r)))
        await page.goto(pro_network_url)
        await page.wait_for_selector('[data-testid="group"]')
        await page.wait_for_timeout(3000)  # let the groups API response land

        all_groups = {}
        for g in await page.evaluate(_EXTRACT_GROUPS_JS):
            all_groups[g['url']] = g

        if api_nodes:
            by_key = {g['url'].rstrip('/').lower(): g for g in all_groups.values()}
            groups = []
            seen = set()
            for n in api_nodes:
                url = (n.get('link') or '').split('?')[0]
                # The page can issue the groups query more than once (PSF returned
                # 256 = 2 x 128), so de-duplicate by URL.
                if not url or url.rstrip('/').lower() in seen:
                    continue
                seen.add(url.rstrip('/').lower())
                rendered = by_key.get(url.rstrip('/').lower(), {})
                groups.append({
                    'name': n.get('name') or rendered.get('name', ''),
                    'url': url,
                    'urlname': re.search(r'meetup\.com/([^/]+)', url).group(1) if re.search(r'meetup\.com/([^/]+)', url) else '',
                    'members': rendered.get('members'),   # only known for cards rendered on screen
                    'city': n.get('city') or rendered.get('city', ''),
                    'rating': rendered.get('rating'),
                })
            await browser.close()
            print(f"[{network_key}] Groups API: {len(groups)} groups")
            for g in groups:
                g['in_pro_network'] = True
                g['network'] = network_key
            return groups

        print(f"[{network_key}] Groups API response not seen; falling back to scrolling")
        await page.mouse.move(640, 400)

        last_count = 0
        stable_count = 0
        iterations = 0
        max_iterations = 200  # hard safety cap (~8-15 min worst case)
        required_stable = 10

        while stable_count < required_stable and iterations < max_iterations:
            iterations += 1

            for g in await page.evaluate(_EXTRACT_GROUPS_JS):
                if g['url'] not in all_groups:
                    all_groups[g['url']] = g

            await page.mouse.wheel(0, 2000)
            await page.wait_for_timeout(2000)

            if len(all_groups) == last_count:
                stable_count += 1
            else:
                stable_count = 0
            last_count = len(all_groups)

        hit_max_iterations = iterations >= max_iterations
        await browser.close()

    groups = list(all_groups.values())
    print(
        f"[{network_key}] Scroll loop: {len(groups)} groups after {iterations} iterations "
        f"(hit max iterations: {hit_max_iterations})"
    )

    for g in groups:
        g['in_pro_network'] = True
        g['network'] = network_key

    return groups


# Get public data from main group page - no login required
async def get_group_details_public(page, group_url):
    # Use domcontentloaded instead of networkidle — Meetup keeps background
    # connections alive indefinitely, causing networkidle to never fire.
    await page.goto(group_url, wait_until='domcontentloaded', timeout=15000)

    # Wait for the key content to be present rather than relying on network state
    try:
        await page.wait_for_selector('h1', timeout=10000)
    except Exception:
        pass  # proceed anyway and let the evaluate scrape what it can

    details = await page.evaluate('''
        () => {
            const text = document.body.innerText;

            const pastMatch = text.match(/Past events\\s*(\\d+)/);
            const pastEventsCount = pastMatch ? parseInt(pastMatch[1]) : 0;

            const organizerMatch = text.match(/and (\\d+) others/);
            let organizerCount = organizerMatch ? parseInt(organizerMatch[1]) + 1 : null;

            const organizerLink = document.querySelector('a[href*="/members/?op=leaders"]');
            const primaryOrganizer = organizerLink?.previousElementSibling?.innerText?.trim() || 
                                     organizerLink?.parentElement?.querySelector('img')?.alt?.replace('Photo of the user ', '') ||
                                     null;

            let lastEventDate = null;
            if (pastEventsCount > 0) {
                const allTimeElements = document.querySelectorAll('time[datetime]');
                for (const timeEl of allTimeElements) {
                    const parent = timeEl.closest('a[href*="/events/"]');
                    if (parent && parent.href.includes('eventOrigin=group_past_events')) {
                        lastEventDate = timeEl.getAttribute('datetime');
                        break;
                    }
                }

                if (!lastEventDate) {
                    const pastSection = document.evaluate(
                        "//h2[contains(text(), 'Past events')]/following::time[@datetime][1]",
                        document,
                        null,
                        XPathResult.FIRST_ORDERED_NODE_TYPE,
                        null
                    ).singleNodeValue;
                    if (pastSection) {
                        lastEventDate = pastSection.getAttribute('datetime');
                    }
                }

                if (!lastEventDate) {
                    const now = new Date();
                    allTimeElements.forEach(timeEl => {
                        if (!lastEventDate) {
                            const dt = timeEl.getAttribute('datetime');
                            if (dt) {
                                const eventDate = new Date(dt.split('[')[0]);
                                if (eventDate < now) {
                                    lastEventDate = dt;
                                }
                            }
                        }
                    });
                }
            }

            const upcomingEventCards = document.querySelectorAll('a[href*="eventOrigin=group_upcoming_events"]');
            const upcomingEventsCount = upcomingEventCards.length;

            // Scrape member count from the individual group page as a reliable source
            const memberMatch = text.match(/([\\d,]+)\\s*members/i);
            const members = memberMatch ? parseInt(memberMatch[1].replace(/,/g, '')) : null;

            return {
                members: members,
                past_events_count: pastEventsCount,
                organizer_count: organizerCount,
                primary_organizer: primaryOrganizer,
                last_event_date: lastEventDate,
                upcoming_events_count: upcomingEventsCount
            };
        }
    ''')

    base = group_url.rstrip('/')
    details['events_url'] = f"{base}/events/"
    details['leaders_url'] = f"{base}/members/?op=leaders"

    if details.get('past_events_count', 0) > 0 and details.get('last_event_date'):
        try:
            date_str = details['last_event_date'].split('[')[0]
            last_event = datetime.fromisoformat(date_str.replace('Z', '+00:00'))
            now = datetime.now(timezone.utc)
            details['days_since_last_event'] = (now - last_event).days
        except Exception:
            details['days_since_last_event'] = None
    else:
        details['days_since_last_event'] = None

    return details


# Load existing cache or return default structure
def load_cache():
    if CACHE_FILE.exists():
        with open(CACHE_FILE) as f:
            return json.load(f)
    return {
        "hints": {},
        "coords": {}
    }


# Save cache to file
def save_cache(cache):
    with open(CACHE_FILE, 'w') as f:
        json.dump(cache, f, indent=2)


# Get the geocoding query for a group. Prefers the city Meetup itself
# reports for the group (scraped alongside the name) over trying to parse a
# location out of the group's freeform name — that name-based fallback only
# works for a "PyData {City}" naming convention and falls apart for names
# like "PyLadies London", "Django London", "Python User Group Freiburg",
# emoji-laden names, etc. from less consistently-named networks. New/tiny
# groups sometimes show a "New group" placeholder instead of a real city;
# fall back to the name heuristic in that case.
def get_query_for_group(name, city, cache):
    if name in cache['hints']:
        return cache['hints'][name]
    city = str(city or '').strip()
    if city and city.lower() not in ('new group', 'unknown', 'nan'):
        return city
    return name.replace('PyData ', '').replace(' Meetup', '').replace(' Group', '').replace('PyData', '')


# Geocode groups with caching. Every group is kept in the result even if it
# couldn't be geocoded — it just won't have lat/lon and so won't get a
# marker until a hint or coordinate fix is added. Dropping ungeocodable
# groups entirely (as this used to do) is much worse: on a network with
# less consistent naming than PyData's, that can silently throw away most
# of a fresh scrape.
def geocode_groups(groups):
    cache = load_cache()

    geolocator = Nominatim(user_agent="pydata_mapper", timeout=10)
    geocode = RateLimiter(geolocator.geocode, min_delay_seconds=1.5)

    results = []
    cache_hits = 0
    api_calls = 0
    geocoded_count = 0

    for group in groups:
        name = group['name']
        query = get_query_for_group(name, group.get('city'), cache)

        if query is None:
            print(f"⊘ {name} (skipped)")
            results.append({**group, 'query': query})
            continue

        if query in cache['coords']:
            cached = cache['coords'][query]
            results.append({
                **group,
                'query': query,
                'lat': cached['lat'],
                'lon': cached['lon']
            })
            print(f"✓ {name} -> {query} ({cached['lat']:.2f}, {cached['lon']:.2f}) [cached]")
            cache_hits += 1
            geocoded_count += 1
            continue

        try:
            location = geocode(query)
            if location:
                cache['coords'][query] = {
                    'lat': location.latitude,
                    'lon': location.longitude,
                    'display_name': location.address
                }
                results.append({
                    **group,
                    'query': query,
                    'lat': location.latitude,
                    'lon': location.longitude
                })
                print(f"✓ {name} -> {query} ({location.latitude:.2f}, {location.longitude:.2f})")
                api_calls += 1
                geocoded_count += 1
            else:
                print(f"✗ {name} -> {query} (not found — kept without coordinates)")
                results.append({**group, 'query': query})
        except Exception as e:
            print(f"✗ {name} -> {query} (error: {type(e).__name__} — kept without coordinates)")
            results.append({**group, 'query': query})

    save_cache(cache)

    print(f"\nRetained {len(results)} of {len(groups)} groups ({geocoded_count} with coordinates, {len(results) - geocoded_count} need a hint)")
    print(f"Cache hits: {cache_hits}, API calls: {api_calls}")

    return results


# Extract country from cached display_name
def get_country_from_cache(query):
    cache = load_cache()
    if query in cache['coords']:
        display_name = cache['coords'][query].get('display_name', '')
        parts = display_name.split(', ')
        if parts:
            return parts[-1].strip()
    return None


# Calculate fill color and opacity for layers map (green/blue active styling)
def get_marker_style_layers(group):
    if group.get('non_meetup'):
        return '#ee9041', 0.7  # neutral marker — non-Meetup groups have no activity data
    if (group.get('upcoming_events_count') or 0) > 0:
        fill_color = '#22c55e'  # green
        fill_opacity = 0.9
    else:
        fill_color = '#0000FF'  # blue
        days = group.get('days_since_last_event')
        if days is None:
            fill_opacity = 0.1
        else:
            days = max(days, 0)  # guard: log1p raises on days <= -1 (e.g. future-dated last event)
            fill_opacity = max(0.4, 0.9 - (math.log1p(days) / math.log1p(365)))
    return fill_color, fill_opacity


# Calculate fill color and opacity for inactive map (red inactive, faint blue active)
def get_marker_style_inactive(group):
    if group.get('non_meetup'):
        return '#ee9041', 0.7  # neutral marker — non-Meetup groups have no activity data
    days = group.get('days_since_last_event')
    if (group.get('upcoming_events_count') or 0) > 0 or (days is not None and days < 100):
        fill_color = '#0000FF'  # blue
        fill_opacity = 0.1
    else:
        fill_color = '#FF0000'  # red
        if days is None:
            fill_opacity = 0.9  # Never had events - bright red
        else:
            days = max(days, 0)
            fill_opacity = min(0.9, 0.1 + (math.log1p(days) / math.log1p(365)) * 0.8)
    return fill_color, fill_opacity


# Parse the alt_urls field into a list of (label, url) tuples.
# Format: entries separated by '|', each entry optionally labelled as
# 'Label::https://example.com'. A bare URL with no '::' label gets an
# auto-generated label from its domain. Lets a group carry its old Meetup
# link (or LinkedIn, Discord, etc.) alongside its current one without
# needing a second row / second marker.
def parse_alt_urls(value):
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return []
    if not isinstance(value, str) or not value.strip():
        return []

    links = []
    for entry in value.split('|'):
        entry = entry.strip()
        if not entry:
            continue
        if '::' in entry:
            label, url = entry.split('::', 1)
            label, url = label.strip(), url.strip()
        else:
            url = entry
            label = urlparse(url).netloc or url
        if url:
            links.append((label, url))
    return links


# Render alt_urls as a small HTML fragment of extra links, or '' if none
def format_alt_links_html(g):
    links = parse_alt_urls(g.get('alt_urls'))
    if not links:
        return ''
    rendered = ' · '.join(f"<a href='{url}' target='_blank'>{label}</a>" for label, url in links)
    return f"<br>🔗 Also: {rendered}"


# Merge groups scraped from multiple Meetup Pro networks into one list, one
# row per unique Meetup URL. If the same group shows up in more than one
# network's scrape, it's kept as a single row (so it only ever gets one
# marker) with a 'networks' field listing every network it belongs to,
# rather than being silently dropped or duplicated.
def merge_all_networks(networks_data):
    merged = {}
    order = []
    for network_key, groups in networks_data.items():
        for g in groups:
            url = g.get('url')
            if not url:
                continue
            if url in merged:
                existing_networks = str(merged[url].get('networks') or '').split(',')
                existing_networks = [n for n in existing_networks if n]
                if network_key not in existing_networks:
                    existing_networks.append(network_key)
                merged[url]['networks'] = ','.join(existing_networks)
            else:
                g = {**g, 'networks': network_key}
                merged[url] = g
                order.append(url)
    return [merged[url] for url in order]


# Render a group's network membership as a small HTML fragment, or '' if it
# only belongs to one network (the map's own title/branding already makes
# that obvious, so this is only useful on the combined map for groups that
# are cross-listed in more than one network).
def format_networks_html(g):
    networks = str(g.get('networks') or g.get('network') or '').split(',')
    networks = [n for n in networks if n]
    if len(networks) <= 1:
        return ''
    labels = [NETWORK_LABELS.get(n, n) for n in networks]
    return f"<br>🐍 {' + '.join(labels)}"


# Build popup HTML for a group
def build_popup_html(g):
    header = f"""<b><a href='{g['url']}' target='_blank'>{g['name']}</a></b><br>
        📍 {g.get('city', 'Unknown')}"""

    # Meetup-derived stats (members, past/upcoming events, Meetup leaders
    # link) are meaningless for groups with no Meetup presence — skip them
    # rather than showing misleading zeros or a fabricated Leaders link.
    if g.get('non_meetup'):
        return f"""
        {header}{format_networks_html(g)}{format_alt_links_html(g)}
    """

    days = g.get('days_since_last_event')
    days_str = f"{days} days ago" if days is not None else "Never"
    upcoming_count = g.get('upcoming_events_count') or 0
    upcoming_str = f"{upcoming_count} ✓" if upcoming_count > 0 else "No"
    past_count = g.get('past_events_count') or 0
    members = g.get('members') or 0

    return f"""
        {header}{format_networks_html(g)}<br>
        👥 {members} members<br>
        📅 {past_count} past events<br>
        ⏱️ Last event: {days_str}<br>
        🔜 Upcoming: {upcoming_str}<br>
        <a href='{g.get('events_url', '')}' target='_blank'>Events</a> |
        <a href='{g.get('leaders_url', '')}' target='_blank'>Leaders</a>{format_alt_links_html(g)}
    """


# Round coords to group nearby markers (2 decimal places ≈ 1km)
def coord_key(lat, lon, precision=2):
    return (round(lat, precision), round(lon, precision))


# When several groups share (near-)identical coordinates - usually because
# they were geocoded to the same city centroid - they get wrapped in a
# MarkerCluster so they don't fully overlap. But Leaflet's
# disableClusteringAtZoom setting means that once you zoom in past that
# level, clustering switches off entirely and markers render at their raw
# coordinates - if those coordinates are genuinely identical, the markers
# end up perfectly stacked with no spiderfy affordance to spread them back
# out, making everything past the first one basically unclickable. Nudging
# each marker a small distance from the shared point (arranged evenly on a
# small circle) means there's always a real, clickable point for each one
# at any zoom level, regardless of whether clustering is currently active.
def spread_coincident_coords(lat, lon, index, total):
    if total <= 1:
        return lat, lon
    radius_deg = 0.006  # roughly 650m at the equator - enough to separate markers, small enough to still read as "the same city"
    angle = 2 * math.pi * index / total
    lat_offset = radius_deg * math.cos(angle)
    # Longitude degrees cover less physical distance the further from the
    # equator you are, so widen the longitude offset to compensate and keep
    # the spread visually circular rather than squashed near the poles.
    lon_offset = radius_deg * math.sin(angle) / max(math.cos(math.radians(lat)), 0.01)
    return lat + lat_offset, lon + lon_offset


# Create a circle marker for a group
def create_marker(g, style='orange'):
    members = max(1, g.get('members') or 1)

    if style == 'layers':
        fill_color, fill_opacity = get_marker_style_layers(g)
        radius = max(5, math.log(members) * 2)
        popup = folium.Popup(build_popup_html(g), max_width=300)
        tooltip = f"{g['name']} ({members} members)"
    elif style == 'inactive':
        fill_color, fill_opacity = get_marker_style_inactive(g)
        radius = max(5, math.log(members) * 2)
        popup = folium.Popup(build_popup_html(g), max_width=300)
        tooltip = f"{g['name']} ({members} members)"
    else:
        fill_color = '#ee9041'
        fill_opacity = 0.7
        radius = 8
        popup = f"<a href='{g['url']}' target='_blank'>{g['name']}</a>{format_networks_html(g)}{format_alt_links_html(g)}"
        tooltip = g['name']

    return folium.CircleMarker(
        location=[g['lat'], g['lon']],
        radius=radius,
        popup=popup,
        tooltip=tooltip,
        color=fill_color,
        fill=True,
        fill_color=fill_color,
        fill_opacity=fill_opacity,
        weight=0
    )


def add_hash_navigation(world_map):
    hash_script = """
    <script>
    (function() {
        function parseHash() {
            var hash = window.location.hash;
            if (hash) {
                var parts = hash.replace('#', '').split('/');
                if (parts.length === 3) {
                    var zoom = parseInt(parts[0]);
                    var lat = parseFloat(parts[1]);
                    var lng = parseFloat(parts[2]);
                    if (!isNaN(zoom) && !isNaN(lat) && !isNaN(lng)) {
                        return {zoom: zoom, lat: lat, lng: lng};
                    }
                }
            }
            return null;
        }
        
        var checkMap = setInterval(function() {
            for (var key in window) {
                if (window[key] instanceof L.Map) {
                    var map = window[key];
                    clearInterval(checkMap);
                    var view = parseHash();
                    if (view) {
                        map.setView([view.lat, view.lng], view.zoom);
                    }
                    
                    map.on('moveend', function() {
                        var center = map.getCenter();
                        var zoom = map.getZoom();
                        history.replaceState(null, null, '#' + zoom + '/' + center.lat.toFixed(4) + '/' + center.lng.toFixed(4));
                    });
                    break;
                }
            }
        }, 100);
    })();
    </script>
    """
    world_map.get_root().html.add_child(folium.Element(hash_script))


def make_base_map(location=[30, 0], zoom_start=2):
    world_map = folium.Map(location=location, zoom_start=zoom_start, tiles=None)
    folium.TileLayer(
        tiles=ESRI_TILE_URL,
        attr=ESRI_ATTR,
        name='Esri World Street Map',
    ).add_to(world_map)
    return world_map


def _add_markers_to_map(world_map, groups_enriched, style):
    coord_groups = defaultdict(list)
    for g in groups_enriched:
        # A missing key means "never geocoded this run" (fresh dicts from
        # geocode_groups); a present-but-NaN value means the same thing
        # after a round trip through the CSV, where an absent value comes
        # back as float('nan') rather than a missing key. pd.isna() catches
        # both, plus an outright missing key (g.get returns None).
        if pd.isna(g.get('lat')) or pd.isna(g.get('lon')):
            continue
        key = coord_key(g['lat'], g['lon'])
        coord_groups[key].append(g)

    for key, groups in coord_groups.items():
        if len(groups) == 1:
            create_marker(groups[0], style=style).add_to(world_map)
        else:
            cluster = MarkerCluster(
                options={
                    'spiderfyOnMaxZoom': True,
                    'disableClusteringAtZoom': 12,
                    # Give spiderfied markers more room to spread out so
                    # the 2nd/3rd marker in a small cluster isn't sitting
                    # right on top of the others.
                    'spiderfyDistanceMultiplier': 3,
                }
            ).add_to(world_map)
            for i, g in enumerate(groups):
                lat, lon = spread_coincident_coords(g['lat'], g['lon'], i, len(groups))
                create_marker({**g, 'lat': lat, 'lon': lon}, style=style).add_to(cluster)


# Create simple world map with orange circle markers (only cluster overlapping)
def create_world_map(groups_enriched, output_file='pydata_world_map.html'):
    world_map = make_base_map()
    _add_markers_to_map(world_map, groups_enriched, style='orange')
    add_hash_navigation(world_map)
    world_map.save(output_file)
    print(f"Saved {output_file}")


# Create world map with activity-based styling
def create_world_map_layers(groups_enriched, output_file='pydata_world_map_active.html'):
    world_map = make_base_map()
    _add_markers_to_map(world_map, groups_enriched, style='layers')
    add_hash_navigation(world_map)
    world_map.save(output_file)
    print(f"Saved {output_file}")


# Create world map highlighting inactive groups
def create_world_map_inactive(groups_enriched, output_file='pydata_world_map_inactive.html'):
    world_map = make_base_map()
    _add_markers_to_map(world_map, groups_enriched, style='inactive')
    add_hash_navigation(world_map)
    world_map.save(output_file)
    print(f"Saved {output_file}")


# Create world map showing only groups outside the Pro network
def create_world_map_non_pro(groups_enriched, output_file='pydata_world_map_non_pro.html'):
    non_pro = [g for g in groups_enriched if not g.get('in_pro_network', True)]
    world_map = make_base_map()
    _add_markers_to_map(world_map, non_pro, style='orange')
    add_hash_navigation(world_map)
    world_map.save(output_file)
    print(f"Saved {output_file} ({len(non_pro)} non-Pro groups)")


# Re-geocode cached groups whose stored query no longer matches their hint
# (e.g. a hint was added after the group was first geocoded). geocode_groups
# only ever sees new groups, so without this a later hint never reaches
# groups already in the CSV. Only explicit hints trigger this, not the
# city/name fallback, so unhinted groups are never re-geocoded.
def refresh_stale_locations(groups, label=''):
    cache = load_cache()

    def norm(q):
        return '' if q is None or (isinstance(q, float) and math.isnan(q)) else str(q)

    stale = [g for g in groups
             if g['name'] in cache['hints']
             and norm(cache['hints'][g['name']]) != norm(g.get('query'))]
    if not stale:
        return

    print(f"[{label}] Re-geocoding {len(stale)} groups whose location hint changed...", flush=True)
    refreshed = {g['url']: g for g in geocode_groups(stale)}
    for g in stale:
        r = refreshed.get(g['url'])
        if r and r.get('lat') is not None:
            g['query'] = r['query']
            g['lat'] = r['lat']
            g['lon'] = r['lon']
            g['country'] = get_country_from_cache(r['query'])


# Load cached enrichment data from CSV
def load_enrichment_cache(csv_file='pydata_groups.csv'):
    cache = {}
    if Path(csv_file).exists():
        df = pd.read_csv(csv_file)
        df = sanitise_dataframe(df)
        for _, row in df.iterrows():
            cache[row['url']] = row.to_dict()
    return cache


# Run the full scrape -> geocode -> enrich -> manual-merge pipeline for one
# Meetup Pro network, save its CSV, and return the enriched group list.
async def process_network(network_key, cfg):
    label = cfg['label']
    csv_file = cfg['csv_file']

    print("=" * 60)
    print(f"[{label}] Fetching groups from cache...")
    groups = get_cached_groups(csv_file, network_key)
    print("=" * 60)

    print(f"[{label}] Looking for new groups on Meetup...")
    new_groups = await scrape_meetup_pro_network(cfg['meetup_pro_url'], network_key)
    pro_urls = {g['url'] for g in new_groups}
    print(f"[{label}] Found {len(new_groups)} groups in Pro network")

    if new_groups:
        print(f"[{label}] Found {len(new_groups)} new groups\n", flush=True)

        print("=" * 60, flush=True)
        print(f"[{label}] Geocoding new groups...")
        groups_with_coords = geocode_groups(new_groups)
        for g in groups_with_coords:
            g['country'] = get_country_from_cache(g.get('query', ''))

        print("=" * 60, flush=True)
        print(f"[{label}] Append new groups to cache...")
        if groups is not None:
            existing_urls = set(g['url'] for g in groups)
            combined_groups = groups + [g for g in groups_with_coords if g['url'] not in existing_urls]
        else:
            combined_groups = groups_with_coords

        # Only update pro network status if scrape looks complete.
        # If the scrape returned fewer than 80% of cached groups, it was likely
        # a partial load — skip the update to avoid false removals.
        cached_pro_count = sum(1 for g in combined_groups if is_pro_flag(g.get('in_pro_network', False)))
        if len(new_groups) < cached_pro_count * 0.8:
            print(
                f"\n⚠️  [{label}] Scrape returned only {len(new_groups)} groups vs "
                f"{cached_pro_count} cached Pro groups "
                f"— skipping Pro network status update to avoid false removals."
            )
        else:
            # Use a miss counter — only mark as removed after 3 consecutive misses.
            for g in combined_groups:
                was_pro = is_pro_flag(g.get('in_pro_network', False))
                now_pro = g['url'] in pro_urls

                if now_pro:
                    # Confirmed present — reset miss counter
                    g['in_pro_network'] = True
                    g['pro_network_misses'] = 0
                elif was_pro:
                    # Not seen this run — increment miss counter
                    misses = int(g.get('pro_network_misses') or 0) + 1
                    g['pro_network_misses'] = misses
                    if misses >= 3:
                        print(f"  ⚠️  [{label}] No longer in Pro network (confirmed {misses}x): {g['name']}")
                        g['in_pro_network'] = False
                    else:
                        print(f"  ⚠️  [{label}] Not seen in Pro network (miss {misses}/3): {g['name']} — keeping for now")
                        g['in_pro_network'] = True  # keep until confirmed absent
                else:
                    g['in_pro_network'] = False
                    g['pro_network_misses'] = 0

        refresh_stale_locations(combined_groups, label)

        df = pd.DataFrame(combined_groups)
        df = sanitise_dataframe(df)
        df.to_csv(csv_file, index=False)

        print(f"[{label}] Reloading cache...")
        groups = get_cached_groups(csv_file, network_key)

    print("\n" + "=" * 60)
    if len(groups) < cfg['min_expected_groups']:
        raise Exception(
            f"[{label}] Expected at least {cfg['min_expected_groups']} groups in cache, "
            f"found {len(groups)}. Scrape may have been incomplete."
        )

    print(f"[{label}] Enriching {len(groups)} groups with event details...")
    print("=" * 60, flush=True)

    enrichment_cache = load_enrichment_cache(csv_file)
    print(f"[{label}] Loaded {len(enrichment_cache)} groups from enrichment cache\n", flush=True)

    all_groups_enriched = []
    fresh_count = 0
    cached_count = 0
    failed_count = 0

    SCRAPE_RETRIES = 2  # number of retry attempts before falling back to cache
    # A driver-level crash (e.g. Playwright's Firefox frame manager hitting
    # an internal error, as seen in CI) leaves the browser unusable for
    # every remaining group in this network, not just the one that
    # triggered it — retrying against a dead browser just burns
    # SCRAPE_RETRIES x 2s per group before falling back to cache anyway.
    # Detect that specifically (rather than treating it like an ordinary
    # per-page failure), try restarting the browser a couple of times to
    # recover from a one-off crash, and once that budget is exhausted skip
    # straight to cache for everything remaining instead of repeating the
    # same doomed retries group after group.
    BROWSER_RESTART_LIMIT = 2
    browser_restarts = 0
    browser_unusable = False

    async def launch_browser(p):
        browser = await p.firefox.launch(headless=True)
        page = await browser.new_page(viewport={'width': 1280, 'height': 800})
        return browser, page

    async with async_playwright() as p:
        browser, page = await launch_browser(p)

        for i, group in enumerate(groups):
            print(f"[{label}][{i + 1}/{len(groups)}] {group['name']}...", end=' ', flush=True)

            details = None
            last_error = None

            if browser_unusable:
                print("(browser unavailable, skipping straight to cache)", end=' ', flush=True)
            else:
                for attempt in range(1 + SCRAPE_RETRIES):
                    try:
                        details = await get_group_details_public(page, group['url'] + '/')
                        break  # success — exit retry loop
                    except Exception as e:
                        last_error = e
                        if not browser.is_connected() or page.is_closed():
                            break  # dead browser — retrying it further is pointless
                        if attempt < SCRAPE_RETRIES:
                            print(f"retrying ({attempt + 1}/{SCRAPE_RETRIES})...", end=' ', flush=True)
                            await asyncio.sleep(2)

                browser_dead = details is None and (not browser.is_connected() or page.is_closed())
                if browser_dead:
                    if browser_restarts < BROWSER_RESTART_LIMIT:
                        browser_restarts += 1
                        print(
                            f"browser crashed ({type(last_error).__name__}), restarting "
                            f"({browser_restarts}/{BROWSER_RESTART_LIMIT})...",
                            end=' ', flush=True,
                        )
                        try:
                            await browser.close()
                        except Exception:
                            pass
                        try:
                            browser, page = await launch_browser(p)
                            details = await get_group_details_public(page, group['url'] + '/')
                        except Exception as e:
                            last_error = e
                    else:
                        browser_unusable = True
                        print(
                            f"browser crashed ({type(last_error).__name__}) and restart budget "
                            "exhausted — falling back to cache for the rest of this network's run.",
                            end=' ', flush=True,
                        )

            if details is not None:
                enriched = {**group, **details}
                # Prefer member count from individual page if the Pro listing
                # scrape missed it (details['members'] is the more reliable source)
                if not details.get('members') and group.get('members'):
                    enriched['members'] = group['members']
                all_groups_enriched.append(enriched)
                days = details.get('days_since_last_event')
                days_str = f"{days} days ago" if days is not None else "never"
                upcoming = details.get('upcoming_events_count', 0)
                upcoming_str = f"✓ {upcoming}" if upcoming > 0 else "✗"
                members_str = f", members: {enriched.get('members', '?')}"
                print(f"✓ {details.get('past_events_count', 0) or 0} events, last: {days_str}, upcoming: {upcoming_str}{members_str}", flush=True)
                fresh_count += 1
            else:
                # All attempts failed — fall back to cache
                cached = enrichment_cache.get(group['url'])
                if cached and 'past_events_count' in cached:
                    enriched = {**group}
                    for key in ['past_events_count', 'organizer_count', 'primary_organizer',
                                'last_event_date', 'upcoming_events_count', 'days_since_last_event',
                                'events_url', 'leaders_url']:
                        if key in cached and cached.get(key) is not None:
                            enriched[key] = cached[key]
                    all_groups_enriched.append(enriched)
                    days = enriched.get('days_since_last_event')
                    days_str = f"{days} days ago" if days is not None else "never"
                    upcoming = enriched.get('upcoming_events_count', 0) or 0
                    upcoming_str = f"✓ {upcoming}" if upcoming > 0 else "✗"
                    print(f"⟳ {enriched.get('past_events_count', 0) or 0} events, last: {days_str}, upcoming: {upcoming_str} [cached]", flush=True)
                    cached_count += 1
                else:
                    reason = type(last_error).__name__ if last_error is not None else 'browser unavailable'
                    print(f"✗ {reason} (no cache)", flush=True)
                    all_groups_enriched.append(group)
                    failed_count += 1

        try:
            await browser.close()
        except Exception:
            pass  # already dead if it crashed earlier — nothing to clean up

    print("\n" + "=" * 60)
    print(f"[{label}] Enrichment complete: {fresh_count} fresh, {cached_count} cached, {failed_count} failed")

    manual_groups = load_manual_groups(cfg.get('manual_csv_file'), network_key)
    if manual_groups:
        meetup_urls = {g['url'] for g in all_groups_enriched}
        new_manual = [g for g in manual_groups if g['url'] not in meetup_urls]
        all_groups_enriched = all_groups_enriched + new_manual
        print(f"[{label}] Added {len(new_manual)} manual groups (total: {len(all_groups_enriched)})")

    df = pd.DataFrame(all_groups_enriched)
    df = sanitise_dataframe(df)
    df.to_csv(csv_file, index=False)
    print(f"[{label}] Saved {csv_file}", flush=True)

    return all_groups_enriched


async def main():
    networks_data = {}

    for network_key, cfg in NETWORKS.items():
        # One network having a bad run (a partial scrape, a sanity-check
        # failure, etc.) shouldn't take down every other network's maps —
        # skip it, leave its previously-saved CSV/maps untouched, and carry
        # on so the rest of the run still completes.
        try:
            groups_enriched = await process_network(network_key, cfg)
            networks_data[network_key] = groups_enriched

            print(f"[{cfg['label']}] Generating maps...")
            print("=" * 60, flush=True)
            prefix = cfg['map_prefix']
            create_world_map(groups_enriched, f'{prefix}_world_map.html')
            create_world_map_layers(groups_enriched, f'{prefix}_world_map_active.html')
            create_world_map_inactive(groups_enriched, f'{prefix}_world_map_inactive.html')
            create_world_map_non_pro(groups_enriched, f'{prefix}_world_map_non_pro.html')
        except Exception as e:
            print("\n" + "=" * 60)
            print(f"⚠ [{cfg['label']}] failed: {type(e).__name__}: {e}")
            print(f"⚠ Skipping this network for this run — its CSV and maps are left as-is.")
            print("=" * 60, flush=True)

    if not networks_data:
        print("\n" + "=" * 60)
        print("No networks succeeded this run — skipping combined maps.")
        print("=" * 60, flush=True)
        return

    print("\n" + "=" * 60)
    print("Generating combined maps across all networks...")
    print("=" * 60, flush=True)
    all_groups = merge_all_networks(networks_data)
    create_world_map(all_groups, 'all_python_world_map.html')
    create_world_map_layers(all_groups, 'all_python_world_map_active.html')
    create_world_map_inactive(all_groups, 'all_python_world_map_inactive.html')
    print(f"Combined map covers {len(all_groups)} unique groups across {len(networks_data)} networks")

    print("\n" + "=" * 60)
    print("Done!")
    print("=" * 60, flush=True)


if __name__ == "__main__":
    asyncio.run(main())