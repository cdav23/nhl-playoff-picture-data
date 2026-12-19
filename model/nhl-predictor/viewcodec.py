"""Pack a model view into JSON and back, and fetch the latest one the
bracket-watch-data repo published.

The GitHub feed build publishes each gender's full view (everything the web
pages render from) as feed/view_<g>.json.gz on the repo's feed branch, plus
status.json. The web app reads those instead of simulating on this PC.

JSON has no tuples, dates or non-string keys, so they are tagged:
  tuple -> {"$t": [...]}, date -> {"$d": "YYYY-MM-DD"}, datetime -> {"$dt": iso},
  dict with any non-string key -> {"$kv": [[key, value], ...]}.
Reading is plain JSON plus these tags: nothing in the file can run code.
"""
import gzip
import json
import re
import urllib.request
from datetime import date, datetime

REPO = "cdav23/bracket-watch-data"
UA = {"User-Agent": "hoops-predictor"}


def _enc(o):
    if isinstance(o, dict):
        if all(isinstance(k, str) for k in o):
            return {k: _enc(v) for k, v in o.items()}
        return {"$kv": [[_enc(k), _enc(v)] for k, v in o.items()]}
    if isinstance(o, tuple):
        return {"$t": [_enc(x) for x in o]}
    if isinstance(o, list):
        return [_enc(x) for x in o]
    if isinstance(o, (set, frozenset)):
        return {"$t": [_enc(x) for x in sorted(o, key=repr)]}
    if isinstance(o, datetime):
        return {"$dt": o.isoformat()}
    if isinstance(o, date):
        return {"$d": o.isoformat()}
    return o


def _key(k):
    return tuple(_key(x) for x in k) if isinstance(k, list) else k


def _dec(o):
    if isinstance(o, list):
        return [_dec(x) for x in o]
    if isinstance(o, dict):
        if len(o) == 1:
            (tag, val), = o.items()
            if tag == "$t":
                return tuple(_dec(x) for x in val)
            if tag == "$d":
                return date.fromisoformat(val)
            if tag == "$dt":
                return datetime.fromisoformat(val)
            if tag == "$kv":
                return {_dec_key(k): _dec(v) for k, v in val}
        return {k: _dec(v) for k, v in o.items()}
    return o


def _dec_key(k):
    k = _dec(k)
    return _key(k) if isinstance(k, list) else k


def dumps(view):
    return gzip.compress(json.dumps(_enc(view), separators=(",", ":")).encode("utf-8"), 6)


def loads(blob):
    return _dec(json.loads(gzip.decompress(blob).decode("utf-8")))


def _get(url, timeout=30):
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout) as r:
        return r.read()


def heads(timeout=20):
    """{branch: commit sha} straight from git (no API rate limit, no CDN lag)."""
    txt = _get(f"https://github.com/{REPO}.git/info/refs?service=git-upload-pack", timeout).decode("latin-1")
    return {m.group(2): m.group(1) for m in re.finditer(r"([0-9a-f]{40}) refs/heads/([\w.-]+)", txt)}


def at(sha, path, timeout=60):
    """A file at an exact commit: commit URLs never serve a stale cached copy."""
    return _get(f"https://raw.githubusercontent.com/{REPO}/{sha}/{path}", timeout)


def last_good_run(timeout=20):
    """When the feed workflow last finished successfully (UTC), or None."""
    url = f"https://api.github.com/repos/{REPO}/actions/workflows/build.yml/runs?status=success&per_page=1"
    runs = json.loads(_get(url, timeout)).get("workflow_runs") or []
    return datetime.fromisoformat(runs[0]["updated_at"].replace("Z", "+00:00")) if runs else None


def latest_view(g, sha=None):
    """(view, status) from the feed branch, or (None, None) if there isn't one yet."""
    sha = sha or heads().get("feed")
    if not sha:
        return None, None
    status = json.loads(at(sha, "status.json"))
    if g not in (status.get("views") or {}):
        return None, status
    return loads(at(sha, f"view_{g}.json.gz")), status
