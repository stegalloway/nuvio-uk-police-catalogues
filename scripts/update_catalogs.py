#!/usr/bin/env python3
"""Refresh two public, UK-policing Stremio catalogues using only TMDB metadata."""
import argparse
import concurrent.futures
import datetime as dt
import json
import os
import pathlib
import re
import time
import urllib.error
import urllib.parse
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parents[1]
EDITORIAL = ROOT / "config" / "editorial.json"
DISCOVERED = ROOT / "data" / "discovered.json"
REVIEW = ROOT / "data" / "review-queue.json"
# Every show ever put in the review queue. A show is queued once, so it never
# comes back after it has been shown (failsafe, 30 October 2026).
SEEN = ROOT / "data" / "review-seen.json"
# The TMDB fields behind each published row. Used when TMDB removes an entry, and to tell
# a show that has simply aged out from one that vanished because TMDB lost its data.
PUBLISHED = ROOT / "data" / "published.json"
TVMAZE_URL = "https://api.tvmaze.com"
TVMAZE_DAYS = 60  # UK schedule look-back; the seen list stops repeats, so the overlap is harmless
TVMAZE_BUDGET = 480  # seconds; a slow TVmaze must never use up the 20-minute job
DOCS = ROOT / "docs"
PAGE_SIZE = 20
BASE_URL = "https://api.themoviedb.org/3"
TODAY = dt.datetime.now(dt.timezone.utc).date()
UK_BROADCASTERS = {99, 4, 332, 26, 9, 214, 1892, 2461, 497, 259, 578}
UK_NETWORK_HINTS = ("bbc", "channel 4", "channel 5", "itv", "sky", "really", "5action", "5star", "5spike", "5 (", "uktv")
OFFSHORE_MARKERS = ("australian police", "australia police", "new south wales", "nypd", "lapd", "american police", "u.s. police", "indian police", "canadian police", "los angeles police")
STRONG_TITLE = re.compile(r"\b(police|cops?|coppers|detectives?|interceptors?|constables?|custody|bodycam|body\s+cam|armed\s+response|crime\s+squad|crime\s+unit|road\s+wars|patrol)\b", re.I)
INVESTIGATIONS = re.compile(r"detectiv|major crime|murder|cold case|forensic|suspect|corruption|undercover|investigat|manhunt|sex trafficking|hunting|case", re.I)
POLICE_CONTEXT = re.compile(r"\b(police|constabl|officers?|detectives?|policing|traffic\s+cop|metropolitan|criminal\s+investigation|crime\s+squad|police\s+force)\b", re.I)
NEGATIVE = re.compile(r"\b(fictional|scripted drama|crime drama|police procedural drama|mockumentary|satirical)\b", re.I)
# True crime: real cases told without police at the centre. Police-led shows keep their rows.
TRUE_CRIME_TITLE = re.compile(r"\b(murders?|murderers?|killers?|killings?|crimes?|criminals?|cold\s+case|trial|manhunt|missing|serial|ripper|forensics?|evil|vanish(?:ed|ing)?|disappear(?:ed|ance)?|abduct(?:ed|ion)|kidnap(?:ped|ping)?|stalk(?:er|ing)|poison(?:er|ing)?|con\s?man|heist|gangsters?)\b", re.I)
TRUE_CRIME_CONTEXT = re.compile(r"\b(murder(?:ed|er|s)?|killed|killers?|killing|convicted|trial|jury|verdict|victims?|investigation|disappearance|justice|sentenced|prison|crimes?)\b", re.I)

# UK shows TMDB lists with no genre at all never reach the documentary scan.
# These words send them to review (3 November 2026: 29 found, 4 picked).
NO_GENRE_WORDS = re.compile(r"\b(police|cops?|coppers|detectives?|constabulary|officers?|999|custody|interceptors?|"
                            r"murders?|murdered|killers?|killing|killed|crimes?|criminals?|forensic|manhunt|arrest(?:ed)?|"
                            r"prison|jail|court|trial|jury|convicted|victims?|investigation|missing|disappearance|"
                            r"serial|gang|fraud|scam|heist|poison(?:ed|ing)?)\b", re.I)

def load_json(path, default=None):
    return json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else default

def save_json(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    content = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    if not path.exists() or path.read_text(encoding="utf-8") != content:
        path.write_text(content, encoding="utf-8")

def write_catalog_pages(folder, slug, metas):
    """Serve count-based pagination, including offsets cached before a refresh."""
    save_json(folder / (slug + ".json"), {"metas": metas[:PAGE_SIZE]})
    pages = folder / slug
    total = len(metas)
    offsets = set(range(0, max(60, total + 2 * PAGE_SIZE), PAGE_SIZE))
    # Nuvio advances by the raw number returned: 20 + 8 requests skip=28.
    offsets.add(total)
    for path in pages.glob("skip=*.json"):
        match = re.fullmatch(r"skip=(\d+)\.json", path.name)
        if match:
            offsets.add(int(match.group(1)))
    # A cached old offset may now fall inside a larger catalogue. Keep its
    # subsequent pages reachable, and empty old routes after a smaller refresh.
    for skip in tuple(offsets):
        offsets.update(range(skip, total, PAGE_SIZE))
    for skip in sorted(offsets):
        save_json(pages / f"skip={skip}.json", {"metas": metas[skip:skip + PAGE_SIZE]})

class TMDB:
    def __init__(self, token):
        if not token:
            raise RuntimeError("TMDB_ACCESS_TOKEN GitHub Actions secret is missing")
        self.token = token
        self.cache = {}
    def get(self, path, query=None):
        url = BASE_URL + path
        if query: url += "?" + urllib.parse.urlencode(query)
        req = urllib.request.Request(url, headers={"Authorization":"Bearer " + self.token, "User-Agent":"Nuvio-UK-Police-Catalogues/1.0", "Accept":"application/json"})
        for attempt in range(4):
            try:
                with urllib.request.urlopen(req, timeout=25) as r:
                    return json.load(r)
            except urllib.error.HTTPError as exc:
                if exc.code not in (429, 500, 502, 503, 504) or attempt == 3: raise
            except (TimeoutError, urllib.error.URLError):
                if attempt == 3:raise
            time.sleep(2 ** attempt)
    def detail(self, tmdb_id):
        if tmdb_id not in self.cache:
            self.cache[tmdb_id] = self.get(f"/tv/{tmdb_id}", {"append_to_response":"external_ids,keywords"})
        return self.cache[tmdb_id]

def is_missing(exc):
    """TMDB answers 404 only for an entry it no longer has; anything else is treated as an outage."""
    return isinstance(exc, urllib.error.HTTPError) and exc.code == 404

def date_or_none(raw):
    try: return dt.date.fromisoformat(raw[:10]) if raw else None
    except ValueError: return None

def years_ago(years):
    try: return TODAY.replace(year=TODAY.year-years)
    except ValueError: return TODAY.replace(year=TODAY.year-years, day=28)

def months_ago(months):
    y,m=divmod(TODAY.year*12 + TODAY.month - 1 - months,12)
    return dt.date(y,m+1,min(TODAY.day,28))

def air_date(tv):
    episode=(tv.get("last_episode_to_air") or {})
    candidates=[date_or_none(episode.get("air_date")), date_or_none(tv.get("last_air_date"))]
    return max((x for x in candidates if x and x <= TODAY),default=None)

def eligible(tv, manual=False):
    if manual:return True
    first=date_or_none(tv.get("first_air_date"))
    latest=air_date(tv)
    return bool((first and years_ago(5)<=first<=TODAY) or (latest and latest>=months_ago(24)))

def category_from_text(tv):
    title=tv.get("name") or ""
    desc=tv.get("overview") or ""
    return "police-investigations" if INVESTIGATIONS.search(title) or (INVESTIGATIONS.search(desc) and not STRONG_TITLE.search(title)) else "on-duty"

def confidence(tv, true_crime=False):
    title=(tv.get("name") or "").lower()
    desc=(tv.get("overview") or "").lower()
    full=title+" "+desc
    first=date_or_none(tv.get("first_air_date"))
    network=tv.get("networks") or []
    network_match=any(x.get("id") in UK_BROADCASTERS or any(label in (x.get("name") or "").lower() for label in UK_NETWORK_HINTS) for x in network)
    doc=any(x.get("id") in (99,10764) for x in (tv.get("genres") or []))
    crime_genre=any(x.get("id")==80 for x in (tv.get("genres") or []))
    if ("GB" not in tv.get("origin_country",[]) or not doc or
        not first or first>TODAY or NEGATIVE.search(full) or any(x in full for x in OFFSHORE_MARKERS)):
        return None
    # A UK show on a channel not on the list (UK crime channels, streaming
    # services, or none on TMDB) is never added automatically, only reviewed
    # (3 November 2026: these were dropped silently before).
    review_only=not network_match
    specific=bool(STRONG_TITLE.search(title))
    context=bool(POLICE_CONTEXT.search(desc))
    category=category_from_text(tv)
    # A title with no policing context is only a review candidate.
    if not specific and not context:
        if not true_crime:return None
        specific=bool(TRUE_CRIME_TITLE.search(title))
        context=bool(TRUE_CRIME_CONTEXT.search(desc))
        if not specific or not context:
            # TMDB files it as a crime documentary: a person decides.
            if not crime_genre:return None
            review_only=True
        category="true-crime"
    score=2 + 4*int(specific) + 2*int(context)
    if any(x in full for x in ("britain","british","london","england","scotland","wales","west midlands","merseyside","geordie","manchester","county police")):
        score+=1
    return {"score":score,"category":category,
            "autoEligible":not review_only and specific and context and score>=8 and first>=months_ago(6)}

def no_genre_signals(tv, factual=False):
    """A UK show with no TMDB genre and crime wording: always a review candidate, never added automatically.

    factual=True is for shows TVmaze lists as non-scripted: TMDB sometimes tags those as Crime,
    Talk or Scripted (Britain's Hotel Murders, Crimewatch Live), so their TMDB genres are ignored."""
    title=tv.get("name") or ""
    full=(title+" "+(tv.get("overview") or "")).lower()
    first=date_or_none(tv.get("first_air_date"))
    if ("GB" not in tv.get("origin_country",[]) or (tv.get("genres") and not factual) or not first or first>TODAY or
        NEGATIVE.search(full) or any(x in full for x in OFFSHORE_MARKERS) or not NO_GENRE_WORDS.search(full)):
        return None
    police=STRONG_TITLE.search(title) or POLICE_CONTEXT.search(tv.get("overview") or "")
    return {"score":1,"category":category_from_text(tv) if police else "true-crime","autoEligible":False}

def review_details(tv):
    """What a person needs to judge a review candidate without opening TMDB."""
    overview=" ".join((tv.get("overview") or "").split())
    if len(overview)>240:overview=overview[:240].rsplit(" ",1)[0]+"…"
    return {"network":", ".join(x.get("name") or "" for x in tv.get("networks") or []),
            "episodes":tv.get("number_of_episodes"),"seasons":tv.get("number_of_seasons"),
            "overview":overview}

def title_key(name):
    return re.sub(r"[^a-z0-9]","",(name or "").casefold())

# Verified IMDb ids TMDB does not list yet. Most stream add-ons only accept IMDb
# ids. TMDB's own value wins as soon as it has one.
IMDB_FALLBACK={
    304549:"tt38818109",  # Inside the Arrest
    211398:"tt23888696",  # Fresh Cops
    237903:"tt29703961",  # Police 999: Clear & Present Danger
    88749:"tt10348734",   # Police Code Zero: Officer Under Attack
    245753:"tt31850389",  # Secrets of a Murder Detective
    306658:"tt39404128",  # The Man in the Mask: An Orkney Murder
    255054:"tt32499226",  # Cold Case Investigators: Solving Britain's Sex Crimes
}

def to_meta(tv):
    number=int(tv["id"])
    x=(tv.get("external_ids") or {}).get("imdb_id") or IMDB_FALLBACK.get(number,"")
    stream_id=x if re.fullmatch(r"tt\d+",x) else f"tmdb:{number}"
    artwork=tv.get("poster_path")
    if not artwork and x:
        poster=f"https://images.metahub.space/poster/medium/{x}/img"
    elif artwork:
        poster="https://image.tmdb.org/t/p/w500/"+artwork.lstrip("/")
    else:
        raise ValueError(f"No poster for TV {number}; candidate must remain in review queue")
    backdrop=tv.get("backdrop_path")
    return {
        "id":stream_id,"type":"series","name":tv.get("name") or str(number),
        "poster":poster,"posterShape":"poster",
        "description":tv.get("overview") or "","releaseInfo":(tv.get("first_air_date") or "")[:4],
        "genres":[x["name"] for x in tv.get("genres",[])],
        "background":("https://image.tmdb.org/t/p/w1280/"+backdrop.lstrip("/")) if backdrop else poster
    }

def looks_relevant(name, overview, genre_ids, true_crime):
    name=name or ""
    overview=overview or ""
    return bool(STRONG_TITLE.search(name) or
        (POLICE_CONTEXT.search(overview) and re.search(r"detectiv|crime|murder|999|police|interceptor|custody|forensic|manhunt",name,re.I)) or
        (true_crime and TRUE_CRIME_TITLE.search(name) and TRUE_CRIME_CONTEXT.search(overview)) or
        (true_crime and 80 in (genre_ids or [])))

def tvmaze_get(path, attempts=3):
    req=urllib.request.Request(TVMAZE_URL+path,headers={"User-Agent":"Nuvio-UK-Police-Catalogues/1.0","Accept":"application/json"})
    for attempt in range(attempts):
        try:
            with urllib.request.urlopen(req,timeout=25) as r:
                return json.load(r)
        except urllib.error.HTTPError as exc:
            if exc.code not in (429,500,502,503,504) or attempt==attempts-1:raise
        except (TimeoutError,urllib.error.URLError):
            if attempt==attempts-1:raise
        time.sleep(5*(attempt+1))

def tvmaze_schedule(days=TVMAZE_DAYS, get=tvmaze_get, pause=0.6, true_crime=True, report=None,
                    budget=TVMAZE_BUDGET, clock=time.monotonic):
    """Non-scripted UK shows with police or crime wording that aired in the last `days` days.

    Fails safe: scattered request errors are skipped; five in a row, or running past the time
    budget, ends the scan with what was read so far and the run carries on with TMDB alone.
    `report` receives {"complete", "failedRequests", "shows"} for status.json."""
    shows={}
    failures=streak=0
    started=clock()
    stopped=None
    paths=[path for back in range(days) for day in [(TODAY-dt.timedelta(days=back)).isoformat()]
           for path in (f"/schedule?country=GB&date={day}",f"/schedule/web?date={day}&country=GB")]
    for path in paths:
        if streak>=5 or clock()-started>budget:
            stopped="requests failing" if streak>=5 else "time budget"
            break
        day=re.search(r"date=([\d-]+)",path).group(1)
        try:
            episodes=get(path)
        except Exception as exc:
            failures+=1
            streak+=1
            print("TVMAZE_REQUEST_FAILED",day,type(exc).__name__)
            continue
        finally:
            if pause:time.sleep(pause)
        streak=0
        for ep in episodes or []:
            s=ep.get("show") or (ep.get("_embedded") or {}).get("show") or {}
            if not isinstance(s.get("id"),int) or s.get("type")=="Scripted" or "Drama" in (s.get("genres") or []):continue
            summary=re.sub(r"<[^>]+>","",s.get("summary") or "")
            if not looks_relevant(s.get("name"),summary,None,true_crime):continue
            channel=s.get("network") or s.get("webChannel") or {}
            old=shows.get(s["id"])
            shows[s["id"]]={"tvmazeId":s["id"],"name":s.get("name"),"network":channel.get("name"),
                            "premiered":s.get("premiered"),"lastAired":max(day,(old or {}).get("lastAired","")),
                            "imdb":(s.get("externals") or {}).get("imdb"),"tvdb":(s.get("externals") or {}).get("thetvdb"),
                            "overview":summary[:240],"url":s.get("url")}
    if stopped:print("TVMAZE_STOPPED_EARLY",stopped,"after",len(shows),"shows")
    print("TVMAZE_SHOWS",len(shows))
    if report is not None:
        # Scattered failures are normal; more than one request in ten means the scan cannot be relied on.
        report.update(complete=stopped is None and failures<=len(paths)//10,failedRequests=failures,shows=len(shows))
    return shows

class LookupFailed(Exception):
    """TMDB errored while matching a TVmaze show, so we cannot say it is missing from TMDB."""

def tmdb_for_tvmaze(tmdb, show):
    """The TMDB TV result for a TVmaze show, by IMDb then TheTVDB ID; None when TMDB lacks it."""
    failed=None
    for source,value in (("imdb_id",show.get("imdb")),("tvdb_id",show.get("tvdb"))):
        if not value:continue
        try:
            found=tmdb.get(f"/find/{value}",{"external_source":source}).get("tv_results") or []
        except Exception as exc:
            if not is_missing(exc):failed=exc
            continue
        if found and isinstance(found[0].get("id"),int):
            return found[0]
    # No usable ID: accept a TMDB search result only on an exact title and premiere-year match.
    if show.get("name"):
        query={"query":show["name"]}
        year=(show.get("premiered") or "")[:4]
        if year:query["first_air_date_year"]=year
        try:
            results=tmdb.get("/search/tv",query).get("results") or []
        except Exception as exc:
            raise LookupFailed(type(exc).__name__) from exc
        for item in results:
            if (title_key(item.get("name"))==title_key(show["name"]) and isinstance(item.get("id"),int)
                    and (not year or (item.get("first_air_date") or "")[:4]==year)):
                return item
    if failed:raise LookupFailed(type(failed).__name__) from failed
    return None

def discover(tmdb, editorial, previous, seeded, already, seen_ids=frozenset(), tvmaze=None, report=None):
    """Scan recent and historic UK TV documentary premieres. Double-confirm auto additions.

    `report` receives {"tvmazeLookupErrors", "candidatesGone"} for status.json."""
    past=years_ago(editorial["firstAiredWithinYears"])
    query={"with_origin_country":"GB","with_genres":"99|10764",
           "first_air_date.gte":past.isoformat(),"first_air_date.lte":TODAY.isoformat(),
           "sort_by":"first_air_date.desc","include_adult":"false"}
    page1=tmdb.get("/discover/tv",{**query,"page":1})
    count=min(int(page1.get("total_pages",0)),150)
    pages=[page1]
    if count>1:
        with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
            pages.extend(pool.map(lambda n:tmdb.get("/discover/tv",{**query,"page":n}),range(2,count+1)))
    # Returning series: a show first aired before the window still makes new episodes.
    # Filter on recent air dates so a new run is queued even when its first air date is old.
    returning={"with_origin_country":"GB","with_genres":"99|10764",
               "air_date.gte":months_ago(3).isoformat(),"air_date.lte":TODAY.isoformat(),
               "sort_by":"first_air_date.desc","include_adult":"false"}
    returning_first=tmdb.get("/discover/tv",{**returning,"page":1})
    returning_count=min(int(returning_first.get("total_pages",0)),20)
    pages.append(returning_first)
    if returning_count>1:
        with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
            pages.extend(pool.map(lambda n:tmdb.get("/discover/tv",{**returning,"page":n}),range(2,returning_count+1)))
    true_crime="true-crime" in editorial["categories"]
    # The same years with no genre filter, for shows TMDB lists without one.
    no_genre=set()
    wide={k:v for k,v in query.items() if k!="with_genres"}
    wide_first=tmdb.get("/discover/tv",{**wide,"page":1})
    wide_count=min(int(wide_first.get("total_pages",0)),500)
    wide_pages=[wide_first]
    if wide_count>1:
        with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
            wide_pages.extend(pool.map(lambda n:tmdb.get("/discover/tv",{**wide,"page":n}),range(2,wide_count+1)))
    for page in wide_pages:
        for item in page.get("results",[]):
            text=(item.get("name") or "")+" "+(item.get("overview") or "")
            if not item.get("genre_ids") and isinstance(item.get("id"),int) and NO_GENRE_WORDS.search(text):
                no_genre.add(item["id"])
    matches={}
    for page in pages:
        for item in page.get("results",[]):
            potential=looks_relevant(item.get("name"),item.get("overview"),item.get("genre_ids"),true_crime)
            if potential and isinstance(item.get("id"),int):
                matches[item["id"]]=item
    for page in wide_pages:
        for item in page.get("results",[]):
            if item.get("id") in no_genre:
                matches.setdefault(item["id"],item)
    # UK TV schedule from TVmaze: catches shows TMDB's discover lists miss. Each is mapped to
    # TMDB and then judged by the same rules; shows TMDB does not have are listed separately.
    not_on_tmdb=[]
    from_tvmaze=set()
    lookup_errors=0
    for show in (tvmaze or {}).values():
        try:
            found=tmdb_for_tvmaze(tmdb,show)
        except LookupFailed as exc:
            lookup_errors+=1
            print("TVMAZE_LOOKUP_FAILED",show.get("name"),exc)
            continue
        if found is None:
            not_on_tmdb.append(show)
            continue
        if not found.get("genre_ids"):no_genre.add(found["id"])
        matches.setdefault(found["id"],found)
        from_tvmaze.add(found["id"])
    previous_by_id={int(x["tmdbId"]):x for x in previous.get("candidates",[]) if isinstance(x.get("tmdbId"),int)}
    for tmdb_id,meta in list(previous_by_id.items()):
        if meta.get("status")=="pending" and tmdb_id not in matches and meta.get("lastSeen"):
            # Keep recently considered shows even if upstream pagination changes.
            if date_or_none(meta.get("lastSeen")) and date_or_none(meta["lastSeen"])>=months_ago(1):
                matches[tmdb_id]=meta
    # The seen list stops shows coming back after they leave the queue; it must not
    # drop a show that is still waiting in the queue (that lost Dashcam Justice, 9 Nov).
    pending={i for i,x in previous_by_id.items() if x.get("status")=="pending"}
    blocked=set(editorial.get("excludedTmdbIds",[]))|(set(seen_ids)-pending)
    # Titles already published, with their premiere years. A second TMDB entry for the same
    # title and year is a duplicate; a different year is usually a new series or a different
    # show, so a person decides (4 December 2026: these were dropped silently before).
    name_seen={}
    def remember(show):
        name_seen.setdefault(title_key(show.get("name")),set()).add((show.get("first_air_date") or "")[:4])
    for x in seeded.values(): remember(x)
    for id in already:
        if id in tmdb.cache:remember(tmdb.cache[id])
    review=[]
    new={slug:[] for slug in editorial["categories"]}
    error_count=0
    gone=0
    def check(tid):
        try:
            return tid,tmdb.detail(tid),None
        except Exception as exc:
            return tid,None,exc
    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
        fetched=list(pool.map(check,(x for x in matches if x not in blocked and x not in already)))
    for id,show,error in fetched:
        if error:
            # A candidate TMDB has deleted is simply dropped; one stale queue entry used to
            # fail every refresh for up to a month.
            if is_missing(error):gone+=1
            else:error_count+=1
            continue
        signals=(confidence(show,true_crime) or
                 (no_genre_signals(show,factual=id in from_tvmaze) if id in no_genre or id in from_tvmaze else None))
        old=previous_by_id.get(id,{})
        if not signals or not eligible(show):
            # A candidate only the TVmaze listing vouched for must survive a scan that missed that
            # listing. It is kept as it was, so its lastSeen still lets it expire after a month.
            seen_on=date_or_none(old.get("lastSeen"))
            if (not signals and eligible(show) and id not in from_tvmaze and old.get("source")=="tvmaze"
                    and old.get("status")=="pending" and seen_on and seen_on>=months_ago(1)):
                review.append(old)
            continue
        normalized=title_key(show.get("name"))
        year=(show.get("first_air_date") or "")[:4]
        twins=name_seen.get(normalized,set())
        if year in twins:
            print("SKIPPED_DUPLICATE_ENTRY",show.get("name"),year,id)
            continue
        first_seen=old.get("firstSeen") or TODAY.isoformat()
        observed=max(0,int(old.get("observations",0)))+1
        double_checked=(date_or_none(first_seen) or TODAY)<TODAY and observed>=2
        poster_ok=bool(show.get("poster_path") or (show.get("external_ids") or {}).get("imdb_id"))
        auto=signals["autoEligible"] and double_checked and poster_ok and not twins
        if auto:
            new[signals["category"]].append(id)
            remember(show)
            continue
        review.append({"tmdbId":id,"name":show.get("name"),"category":signals["category"],
                       "score":signals["score"],"firstAir":show.get("first_air_date"),
                       "lastAir":(air_date(show) or TODAY).isoformat(),"firstSeen":first_seen,
                       "lastSeen":TODAY.isoformat(),"observations":observed,
                       "status":"pending","eligibleForAuto":signals["autoEligible"],
                       "needsArtwork":not poster_ok,**review_details(show),
                       **({"sameTitleAs":sorted(twins)} if twins else {}),
                       **({"source":"tvmaze"} if id in from_tvmaze or old.get("source")=="tvmaze" else {})})
    if error_count:raise RuntimeError(f"TMDB candidate lookups failed for {error_count} titles; keeping last published catalogues intact")
    if report is not None:report.update(tvmazeLookupErrors=lookup_errors,candidatesGone=gone)
    review.sort(key=lambda x:(x["score"],x["firstAir"] or "",x["name"] or ""),reverse=True)
    not_on_tmdb.sort(key=lambda x:(x.get("lastAired") or "",x.get("name") or ""),reverse=True)
    return new,{"schema":1,"candidates":review[:250],"notOnTmdb":not_on_tmdb[:100]},len(pages)+len(wide_pages),len(matches)

KEPT_FIELDS=("id","name","first_air_date","last_air_date","poster_path","backdrop_path","overview","genres")

def snapshot(tv):
    """The part of a TMDB record needed to rebuild its row later."""
    record={key:tv.get(key) for key in KEPT_FIELDS}
    record["external_ids"]={"imdb_id":(tv.get("external_ids") or {}).get("imdb_id")}
    record["last_episode_to_air"]={"air_date":(tv.get("last_episode_to_air") or {}).get("air_date")}
    return record

def only_time_moved(new, old):
    """True when TMDB still reports at least the dates last published, so the calendar alone aged a show out."""
    before,now=air_date(old),air_date(new)
    return bool(date_or_none(new.get("first_air_date")) and (before is None or (now and now>=before)))

def render_outputs(tmdb, editorial, discovered, fresh, review, scan_pages, scan_candidates, write=True,
                   missing=frozenset(), published=None, health=None):
    """Build and publish the rows. `missing` are ids TMDB answered 404 for; `published` is the
    last data/published.json; `health` is extra scan information for status.json."""
    current={}
    manual={int(x) for x in editorial.get("manualExceptions",{})}
    excluded=set(editorial.get("excludedTmdbIds",[]))
    previous=(published or {}).get("shows",{})
    # Last good records of shows held back because TMDB lost their dates, so the reason stays true.
    kept_back=(published or {}).get("withheld",{})
    withheld={}
    approved_home={}
    for slug,category in editorial["categories"].items():
        for i in category["tmdbIds"]:approved_home.setdefault(i,slug)
    wanted,records,used_ids={},{},set()
    dropped,from_last=[],[]
    for slug,category in editorial["categories"].items():
        # An approved pick keeps its approved row even if discovery had filed it elsewhere.
        added=[i for i in discovered.get(slug,[])+fresh.get(slug,[])
               if i not in excluded and approved_home.get(i,slug)==slug]
        ids=list(dict.fromkeys(category["tmdbIds"]+added))
        wanted[slug]=set(ids)
        def drop(i,record,reason):
            dropped.append({"tmdbId":i,"name":(record or {}).get("name"),"category":slug,
                            "approved":i in category["tmdbIds"],"reason":reason,
                            "lastAired":str((air_date(record) if record else None) or "")})
        def last(i):
            return (previous.get(str(i)) or {}).get("record")
        entries=[]
        for i in ids:
            if i in missing:
                # TMDB no longer has the entry: keep the last published copy while it still qualifies.
                obj=last(i)
                if not obj:
                    drop(i,None,"removed from TMDB")
                    continue
                from_last.append({"tmdbId":i,"name":obj.get("name"),"category":slug,"why":"removed from TMDB"})
            else:
                obj=tmdb.detail(i)
            if not eligible(obj,manual=i in manual):
                good=last(i) or kept_back.get(str(i))
                if good and not only_time_moved(obj,good):
                    withheld[str(i)]=good
                    drop(i,obj,"TMDB dates missing or moved backwards")
                else:
                    drop(i,obj,"aged out of the 5-year / 24-month window")
                continue
            entries.append((i,obj))
        def order(pair):
            i,x=pair
            return (int(i not in manual),(air_date(x) or date_or_none(x.get("first_air_date")) or dt.date.min).isoformat(),
                    (x.get("first_air_date") or ""), x.get("name") or "")
        entries.sort(key=order,reverse=True)
        unique_names=set()
        metas=[]
        final_ids=[]
        for id,detail in entries:
            try: meta=to_meta(detail)
            except ValueError:
                old=last(id) or {}
                if not old.get("poster_path"):
                    drop(id,detail,"no artwork on TMDB or IMDb")
                    continue
                detail={**detail,"poster_path":old["poster_path"]}
                meta=to_meta(detail)
                from_last.append({"tmdbId":id,"name":detail.get("name"),"category":slug,"why":"poster missing"})
            canonical=(title_key(detail.get("name")),meta["releaseInfo"])
            if canonical in unique_names or meta["id"] in used_ids:
                drop(id,detail,"duplicate of another published entry")
                continue
            unique_names.add(canonical)
            used_ids.add(meta["id"])
            final_ids.append(id)
            metas.append(meta)
            records[str(id)]={"category":slug,"record":snapshot(detail)}
            if id in missing:records[str(id)]["removed"]=True
        current[slug]=(final_ids,metas)
    original=[(slug,len(ids)) for slug,(ids,_) in current.items()]
    for entry in dropped:
        print("NOT_PUBLISHED",entry["category"],entry["tmdbId"],entry["name"],"-",entry["reason"],entry["lastAired"])
    if any(len(ids)<editorial["categories"][slug].get("minimum",25) for slug,(ids,_) in current.items()):
        raise RuntimeError("Unexpected catalogue shrinkage: "+str(original)+". Refusing to publish.")
    unrecoverable=sorted(d["tmdbId"] for d in dropped
                         if d["reason"]=="removed from TMDB" or (d["approved"] and d["reason"].startswith("no artwork")))
    if unrecoverable and not previous:
        # The first run with data/published.json has nothing to fall back on, so it stays strict.
        raise RuntimeError(f"No earlier copy yet and these shows cannot be published: {unrecoverable}. Refusing to publish.")
    total=len(set().union(*wanted.values()))
    # Only shows that vanished since the last publish count. Ones already served from the old copy
    # (or never published) must not add up, month after month, into a permanent refusal.
    newly_gone=[i for i in missing if str(i) in previous and not previous[str(i)].get("removed")]
    if len(newly_gone)>max(5,total//10):
        raise RuntimeError(f"TMDB reports {len(newly_gone)} published shows as newly removed; treating that as an outage. "
                           "Refusing to publish.")
    for slug,(ids,_) in current.items():
        # Shows we published last time that are still wanted but gone for any reason other than
        # simply ageing out. A few can happen; many at once means bad data, so publish nothing.
        before={int(i):x["record"] for i,x in previous.items() if x.get("category")==slug}
        aged={d["tmdbId"] for d in dropped if d["category"]==slug and d["reason"].startswith("aged out")}
        lost=[i for i,old in before.items() if i in wanted[slug] and i not in ids
              and not (i in aged and only_time_moved(old if i in missing else tmdb.detail(i),old))]
        if len(lost)>max(3,len(before)//10):
            raise RuntimeError(f"{len(lost)} published {slug} shows would disappear without simply ageing out: "
                               f"{sorted(lost)}. Refusing to publish.")
    if not write:
        print("DRY_RUN_COUNTS",original,"NEW",fresh,"REVIEW",len(review["candidates"]))
        return current
    docs=DOCS
    manifest={"id":"uk.curated.policedocumentaries","name":"UK Police Documentaries",
              "description":"Hand-curated UK police factual series, refreshed daily using TMDB.",
              "version":"1.0.0","types":["series"],"resources":["catalog"],
              "catalogs":[{"type":"series","id":slug,"name":c["name"],"extra":[{"name":"skip","isRequired":False}]}
                          for slug,c in editorial["categories"].items()]}
    save_json(docs/"manifest.json",manifest)
    for slug,(ids,metas) in current.items():
        write_catalog_pages(docs/"catalog"/"series", slug, metas)
    save_json(DISCOVERED,{"schema":1,
             **{slug:list(dict.fromkeys(discovered.get(slug,[])+fresh.get(slug,[]))) for slug in editorial["categories"]}})
    save_json(REVIEW,review)
    save_json(PUBLISHED,{"schema":1,"shows":dict(sorted(records.items(),key=lambda x:int(x[0]))),
                         **({"withheld":dict(sorted(withheld.items(),key=lambda x:int(x[0])))} if withheld else {})})
    health=dict(health or {})
    if "tvmaze" in health:
        # How many runs in a row the scan has been incomplete; the watchdog speaks up at two.
        try:before=(load_json(docs/"status.json") or {}).get("tvmaze") or {}
        except ValueError:before={}
        health["tvmaze"]={**health["tvmaze"],
                          "incompleteRuns":0 if health["tvmaze"].get("complete") else before.get("incompleteRuns",0)+1}
    save_json(docs/"status.json",{
        "updatedAtUtc":dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat(),
        "counts":{slug:len(entries[1]) for slug,entries in current.items()},
        "approvedSeedCount":sum(len(x["tmdbIds"]) for x in editorial["categories"].values()),
        "newlyAutoAdded":fresh,"reviewCandidates":len(review["candidates"]),
        "scanPages":scan_pages,"screenedCandidates":scan_candidates,
        "firstAirCutoff":years_ago(5).isoformat(),"oldSeriesLastAirCutoff":months_ago(24).isoformat(),
        "discoveryPolicy":"New high-confidence UK police documentaries need two daily observations; ambiguous matches require review.",
        "notPublished":dropped,"usingLastPublished":from_last,**health,
        "source":"TMDB"})
    print("PUBLISHED_COUNTS",original,"NEW",fresh,"REVIEW",len(review["candidates"]))

def run():
    arg=argparse.ArgumentParser(description="Refresh the UK Police Documentaries addon.")
    arg.add_argument("--bootstrap",action="store_true",help="Publish the approved titles only; no new discovery.")
    arg.add_argument("--dry-run",action="store_true")
    options=arg.parse_args()
    editorial=load_json(EDITORIAL)
    discovered=load_json(DISCOVERED,{"schema":1})
    previous_review=load_json(REVIEW,{"schema":1,"candidates":[]})
    seen_ids=set(load_json(SEEN,{"schema":1,"tmdbIds":[]}).get("tmdbIds",[]))
    tmdb=TMDB(os.environ.get("TMDB_ACCESS_TOKEN"))
    ids=list(dict.fromkeys([i for c in editorial["categories"].values() for i in c["tmdbIds"]]+
                               [i for slug in editorial["categories"] for i in discovered.get(slug,[])]))
    missing=set()
    def get_detail(i):
        try:tmdb.detail(i)
        except Exception as exc:
            if not is_missing(exc):raise
            missing.add(i)
            print("TMDB_ENTRY_REMOVED",i)
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        for _ in pool.map(get_detail,ids):pass
    original_ids={i:tmdb.cache[i] for i in ids if i not in missing}
    fresh={slug:[] for slug in editorial["categories"]}
    review=previous_review
    scan_pages=scan_candidates=0
    health={}
    if not options.bootstrap:
        tvmaze_report,discovery={},{}
        tvmaze=tvmaze_schedule(true_crime="true-crime" in editorial["categories"],report=tvmaze_report)
        fresh,review,scan_pages,scan_candidates=discover(
            tmdb,editorial,previous_review,original_ids,set(ids),seen_ids,tvmaze,discovery)
        health={"tvmaze":tvmaze_report,**discovery}
        seen_ids|={c["tmdbId"] for c in review["candidates"]}
    render_outputs(tmdb,editorial,discovered,fresh,review,scan_pages,scan_candidates,write=not options.dry_run,
                   missing=missing,published=load_json(PUBLISHED,{"schema":1,"shows":{}}),health=health)
    # Saved only after the rows passed every guard, so a refused run never marks shows as seen.
    if not options.bootstrap and not options.dry_run:
        save_json(SEEN,{"schema":1,"tmdbIds":sorted(seen_ids)})

if __name__=="__main__":
    run()
