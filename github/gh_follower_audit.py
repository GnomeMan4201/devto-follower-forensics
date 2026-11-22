#!/usr/bin/env python3
"""GitHub follower audit. Python 3 standard library only.

  GITHUB_TOKEN=... python3 gh_follower_audit.py TARGET_LOGIN [--expand]

Pulls every follower of TARGET, then for each one: profile, up to 100 repos,
and up to 300 public events (GitHub keeps ~90 days). Scores each account,
finds coordination clusters, and with --expand walks the follow graph of the
clusters it finds to look for more members.

Writes (owner-only permissions) to the current folder:
  gh_cache.json          raw API responses, so reruns are cheap
  gh_followers.csv       one row per follower: features, class, reasons
  gh_clusters.json       clusters with members and shared fingerprints
  gh_expansion.csv       accounts found by --expand (not followers of TARGET)
  gh_summary.md          aggregate only, no logins: safe for public logs

Classes describe follow behaviour, not whether a person exists:
  A_organic         ordinary follow graph, nothing below matched
  B_mass_follower   following >= 20k, or >= 3k and >= 2x followers
  B_f4f_ring        following >= 3k and roughly equal to followers
  C_declared_alt    bio says spam/alt follow account or points to a "main"
  D_cluster         shares a fingerprint with >= 2 other accounts (see clusters)
  E_dormant_empty   no own repos, no events in window, <= 5 followers, no profile
Missing fields stay missing: nothing is defaulted, and reasons say what fired.
"""
import csv, json, os, re, sys, time, unicodedata, urllib.request, urllib.error
from collections import Counter, defaultdict
from datetime import datetime, timezone

API = "https://api.github.com"
TOKEN = os.environ.get("GH_AUDIT_TOKEN") or os.environ.get("GITHUB_TOKEN")
CACHE_FN = "gh_cache.json"
cache = json.load(open(CACHE_FN)) if os.path.exists(CACHE_FN) else {}
calls = 0


def save(fn, obj):
    with open(fn, "w") as f:
        json.dump(obj, f)
    os.chmod(fn, 0o600)


def get(path):
    """GET with cache, rate-limit wait and retries. Returns None on 404/410."""
    global calls
    if path in cache:
        return cache[path]
    hdr = {"accept": "application/vnd.github+json", "user-agent": "gh-follower-audit/0.1",
           "x-github-api-version": "2022-11-28"}
    if TOKEN:
        hdr["authorization"] = f"Bearer {TOKEN}"
    for attempt in range(6):
        try:
            with urllib.request.urlopen(urllib.request.Request(API + path, headers=hdr), timeout=30) as r:
                calls += 1
                data = json.loads(r.read() or b"null")
                rem = int(r.headers.get("x-ratelimit-remaining", "100"))
                if rem < 5:
                    wait = int(r.headers.get("x-ratelimit-reset", "0")) - time.time() + 5
                    print(f"  rate limit low, sleeping {int(wait)}s", flush=True)
                    time.sleep(max(wait, 1))
                cache[path] = data
                if calls % 50 == 0:
                    save(CACHE_FN, cache)
                return data
        except urllib.error.HTTPError as e:
            if e.code in (404, 410, 451):
                cache[path] = None
                return None
            if e.code in (403, 429):
                reset = e.headers.get("x-ratelimit-reset")
                wait = (int(reset) - time.time() + 5) if reset else 30 * (attempt + 1)
                print(f"  HTTP {e.code}, sleeping {int(min(wait, 3700))}s", flush=True)
                time.sleep(max(1, min(wait, 3700)))
                continue
            time.sleep(3 * (attempt + 1))
        except Exception:
            time.sleep(3 * (attempt + 1))
    return None


def pages(path, limit_pages=50):
    out, p = [], 1
    sep = "&" if "?" in path else "?"
    while p <= limit_pages:
        b = get(f"{path}{sep}per_page=100&page={p}")
        if not b:
            break
        out += b
        if len(b) < 100:
            break
        p += 1
    return out


def ts(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00")) if s else None


def features(login):
    u = get(f"/users/{login}")
    if u is None:
        return {"login": login, "missing": "profile"}
    repos = pages(f"/users/{login}/repos?type=owner&sort=pushed", limit_pages=1)
    events = pages(f"/users/{login}/events/public", limit_pages=3)
    own = [r for r in repos if not r.get("fork")]
    ev_types = Counter(e.get("type") for e in events)
    ev_days = {e["created_at"][:10] for e in events if e.get("created_at")}
    ev_hours = Counter(int(e["created_at"][11:13]) for e in events if e.get("created_at"))
    repo_days = Counter(r["created_at"][:10] for r in repos if r.get("created_at"))
    created, now = ts(u.get("created_at")), datetime.now(timezone.utc)
    bio = (u.get("bio") or "").strip()
    return {
        "login": u.get("login", login),
        "id": u.get("id"),
        "created_at": u.get("created_at"),
        "updated_at": u.get("updated_at"),
        "age_days": (now - created).days if created else None,
        "public_repos": u.get("public_repos"),
        "followers": u.get("followers"),
        "following": u.get("following"),
        "name": u.get("name"),
        "company": u.get("company"),
        "blog": u.get("blog"),
        "location": u.get("location"),
        "bio": bio,
        "repos_seen": len(repos),
        "fork_share": round(1 - len(own) / len(repos), 2) if repos else None,
        "own_empty": sum(1 for r in own if not r.get("size")),
        "own_stars": sum(r.get("stargazers_count") or 0 for r in own),
        "max_repos_one_day": max(repo_days.values()) if repo_days else 0,
        "events_seen": len(events),
        "event_days": len(ev_days),
        "follow_events": ev_types.get("FollowEvent", 0),
        "watch_events": ev_types.get("WatchEvent", 0),
        "push_events": ev_types.get("PushEvent", 0),
        "top_event": ev_types.most_common(1)[0][0] if ev_types else None,
        "active_hours": len(ev_hours),
        "last_event": max((e["created_at"] for e in events if e.get("created_at")), default=None),
    }


SPAM_RE = re.compile(r"spam ?(follow|acc)|alt acc|follow (back )?my main|\bmain ?(acc)?\s*[:@]|f main @"
                     r"|block if unwanted|follow for follow|f4f|follow back", re.I)


def bio_template(b):
    """Collapse a bio to its shape so templated personas line up."""
    b = re.sub(r"[A-Z][a-z]+", "W", b or "")
    b = re.sub(r"[a-z]+", "w", b)
    b = re.sub(r"\d+", "9", b)
    return re.sub(r"\s+", " ", b).strip()[:40]


def fingerprints(f):
    fp = []
    if f.get("updated_at"):
        fp.append(("updated_minute", f["updated_at"][:16]))
    t = bio_template(f.get("bio"))
    if len(t) >= 20 and ("•" in (f.get("bio") or "") or "|" in (f.get("bio") or "") or "&" in (f.get("bio") or "")):
        fp.append(("bio_shape", t))
    return fp


def close(a, b, tol=0.15, repo_tol=15):
    """Counts agree within tolerance: repos +-repo_tol, followers/following +-tol."""
    try:
        return (abs(a["public_repos"] - b["public_repos"]) <= repo_tol
                and abs(a["followers"] - b["followers"]) <= tol * max(a["followers"], b["followers"], 20)
                and abs(a["following"] - b["following"]) <= tol * max(a["following"], b["following"], 20))
    except (TypeError, KeyError):
        return False


def tight_core(rows, members, min_size):
    """Largest subset of members whose counts all sit close to one member's."""
    ms = [f for f in rows if f["login"] in members]
    best = set()
    for anchor in ms:
        core = {f["login"] for f in ms if close(anchor, f)}
        if len(core) > len(best):
            best = core
    return best if len(best) >= min_size else set()


def find_clusters(rows, min_size=3):
    groups = defaultdict(set)
    for f in rows:
        for k in fingerprints(f):
            groups[k].add(f["login"])
    clusters = []
    for (kind, val), members in groups.items():
        if len(members) < min_size:
            continue
        # a shared minute only counts when the counts agree too: unrelated
        # accounts can be touched by the same GitHub-side update
        if kind == "updated_minute":
            members = tight_core(rows, members, min_size)
            if not members:
                continue
        clusters.append({"kind": kind, "value": val, "members": sorted(members)})
    # near-identical counts, no shared timestamp needed: each account's
    # neighbours within 5%; keep groups of >= min_size, drop duplicates
    big = [f for f in rows if (f.get("following") or 0) >= 500 and f.get("public_repos") is not None]
    done = set()
    for a in big:
        core = frozenset(f["login"] for f in big if close(a, f, 0.05, 5))
        if len(core) >= min_size and core not in done:
            done.add(core)
    for core in sorted(done, key=len, reverse=True):
        if not any(core < o for o in done):
            clusters.append({"kind": "count_near", "value": "repos+-5, followers/following +-5%",
                             "members": sorted(core)})
    return clusters


def classify(f, cluster_members):
    if f.get("missing"):
        return "X_unreadable", "profile not returned (deleted, suspended or renamed)"
    fol, fing = f.get("followers"), f.get("following")
    text = unicodedata.normalize("NFKC", " ".join(str(f.get(k) or "") for k in ("bio", "name", "company", "blog", "location")))
    if cluster_members.get(f["login"], set()) - {"bio_shape"}:
        return "D_cluster", "shares fingerprints: " + ", ".join(sorted(cluster_members[f["login"]]))
    if SPAM_RE.search(text):
        return "C_declared_alt", "bio declares a spam/alt follow account"
    if fol is not None and fing is not None:
        if fing >= 20000 or (fing >= 3000 and fing >= 2 * max(fol, 1)):
            return "B_mass_follower", f"following {fing} vs followers {fol}"
        if fing >= 3000 and fing >= 0.8 * fol:
            return "B_f4f_ring", f"following {fing} ~ followers {fol}"
    no_profile = not any(f.get(k) for k in ("bio", "company", "blog", "location")) and f.get("name") in (None, "", f["login"])
    own_repos = (f.get("repos_seen") or 0) * (1 - (f.get("fork_share") or 0))
    if no_profile and own_repos < 1 and not f.get("events_seen") and (fol or 0) <= 5:
        return "E_dormant_empty", "no own repos, no public events, no profile, <=5 followers"
    return "A_organic", f"followers {fol}, following {fing}, {f.get('event_days')} active days"


def expand(clusters, known, max_seed=15, max_cand=150):
    """Walk the follow graph of cluster members; return new accounts that
    show up in >= 3 members' graphs, with features and a cluster check."""
    seeds = sorted({m for c in clusters for m in c["members"]})[:max_seed]
    seen = Counter()
    for i, s in enumerate(seeds, 1):
        print(f"  expanding from seed {i}/{len(seeds)}", flush=True)
        nb = {u["login"] for u in pages(f"/users/{s}/followers", 5)}
        nb |= {u["login"] for u in pages(f"/users/{s}/following", 5)}
        for n in nb - known - set(seeds):
            seen[n] += 1
    cand = [n for n, c in seen.most_common(max_cand) if c >= 3]
    print(f"  {len(cand)} candidates seen in >= 3 member graphs", flush=True)
    rows = [dict(features(n), seed_hits=seen[n]) for n in cand]
    return rows


def main():
    if len(sys.argv) < 2:
        raise SystemExit(__doc__)
    target, do_expand = sys.argv[1], "--expand" in sys.argv
    print(f"pulling followers of {target}", flush=True)
    logins = [u["login"] for u in pages(f"/users/{target}/followers")]
    print(f"  {len(logins)} followers", flush=True)
    rows = []
    for i, l in enumerate(logins, 1):
        rows.append(features(l))
        if i % 20 == 0:
            print(f"  profiled {i}/{len(logins)}", flush=True)
    save(CACHE_FN, cache)

    clusters = find_clusters([r for r in rows if not r.get("missing")])
    members = defaultdict(set)
    for c in clusters:
        for m in c["members"]:
            members[m].add(c["kind"])
    for r in rows:
        r["class"], r["reason"] = classify(r, members)

    exp = []
    if do_expand and clusters:
        print("expanding clusters", flush=True)
        exp = expand([c for c in clusters if c["kind"] != "bio_shape"] or clusters, set(logins) | {target})
        allrows = [r for r in rows if not r.get("missing")] + [r for r in exp if not r.get("missing")]
        clusters = find_clusters(allrows)
        members = defaultdict(set)
        for c in clusters:
            for m in c["members"]:
                members[m].add(c["kind"])
        for r in rows + exp:
            r["class"], r["reason"] = classify(r, members)
    save(CACHE_FN, cache)

    cols = ["login", "class", "reason", "id", "created_at", "updated_at", "age_days", "public_repos",
            "followers", "following", "repos_seen", "fork_share", "own_empty", "own_stars",
            "max_repos_one_day", "events_seen", "event_days", "follow_events", "watch_events",
            "push_events", "top_event", "active_hours", "last_event", "name", "company", "blog",
            "location", "bio"]
    for fn, data, extra in (("gh_followers.csv", rows, []), ("gh_expansion.csv", exp, ["seed_hits"])):
        with open(fn, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=cols + extra, extrasaction="ignore")
            w.writeheader()
            w.writerows(data)
        os.chmod(fn, 0o600)
    save("gh_clusters.json", clusters)

    n = len(rows)
    cnt = Counter(r["class"] for r in rows)
    lines = [f"## GitHub follower audit ({datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC)", "",
             f"Followers: {n}. API calls this run: {calls}. No logins in this summary.", "",
             "| Class | Followers | Share |", "| --- | --- | --- |"]
    for k in sorted(cnt):
        lines.append(f"| {k} | {cnt[k]} | {cnt[k] * 100 / n:.1f}% |")
    lines += ["", "| Cluster kind | Size | Of which follow target |", "| --- | --- | --- |"]
    fset = set(logins)
    for c in sorted(clusters, key=lambda c: -len(c["members"])):
        lines.append(f"| {c['kind']} | {len(c['members'])} | {len(set(c['members']) & fset)} |")
    if do_expand:
        lines += ["", f"Expansion: {len(exp)} non-follower accounts checked, "
                      f"{sum(1 for r in exp if r.get('class') == 'D_cluster')} matched a cluster."]
    lines += ["", "Classes describe follow behaviour. B accounts are usually real people running "
                  "follow scripts; only C and D indicate alt or coordinated accounts."]
    open("gh_summary.md", "w").write("\n".join(lines) + "\n")
    print("\n".join(lines))


if __name__ == "__main__":
    main()
