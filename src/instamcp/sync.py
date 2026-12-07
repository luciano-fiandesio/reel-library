"""Automatic import of new saved posts, read straight from Instagram with the login from Settings.

It reads the saved list the way instagram.com does when you open your Saved tab: newest first, one
page (~20 posts) at a time, and stops as soon as it reaches posts already in the library, so a typical
run is a single request. Posts the user deleted from the library are skipped.

Instagram gives each saved post's collections only as ids. A collection's name is learned by
matching: once saved_collections.json from the data export has been imported, a post known to be in
"Paris" and in Instagram collection 1789… means 1789… is "Paris". Until then a new collection shows up
as "Unnamed collection …" and can be renamed in the app; the sync remembers the name from then on.
"""

from __future__ import annotations

import http.cookiejar
import json
import logging
import random
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable

from . import db
from .config import cookies_path, data_dir, load_settings

log = logging.getLogger("instamcp.sync")

SAVED_URL = "https://www.instagram.com/api/v1/feed/saved/posts/"
HOME_URL = "https://www.instagram.com/"
WEB_APP_ID = "936619743392459"  # the id instagram.com itself sends
USER_AGENT = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/131.0 Safari/537.36")
MAX_PAGES = 10          # hard cap per run (~200 posts)
STOP_AFTER_KNOWN = 10   # this many already-known posts in a row means we've caught up
PLACEHOLDER = "Unnamed collection"

LOGIN_HELP = ("Instagram didn't accept the saved login (it may have expired or been logged out). "
              "Connect Instagram again in Settings → Instagram login.")


class LoginError(RuntimeError):
    """The login is missing, expired or Instagram asked for a security check: stop until it's fixed."""


class RateLimited(RuntimeError):
    """Instagram asked us to slow down: try again much later."""


# ------------------------------------------------------------------ Instagram client

class InstagramClient:
    """Reads saved posts with the cookies from Settings, sending what a logged-in browser would."""

    def __init__(self, cookies_file: str, save_back: bool = False):
        if not cookies_file:
            raise LoginError("Connect Instagram in Settings → Instagram login first.")
        self.cookies_file = cookies_file
        self.save_back = save_back
        self.jar = http.cookiejar.MozillaCookieJar(cookies_file)
        try:
            self.jar.load(ignore_discard=True, ignore_expires=True)
        except (OSError, http.cookiejar.LoadError) as e:
            raise LoginError(f"Couldn't read the saved Instagram login: {e}") from e
        if not self._cookie("sessionid"):
            raise LoginError("The saved Instagram login has no sessionid cookie. " + LOGIN_HELP)
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))
        self.opener.addheaders = [("User-Agent", USER_AGENT), ("Accept-Language", "en-US,en;q=0.9")]
        self._ready = False

    def _cookie(self, name: str) -> str | None:
        return next((c.value for c in self.jar if c.name == name and "instagram.com" in c.domain), None)

    def _set_cookie(self, name: str, value: str) -> None:
        self.jar.set_cookie(http.cookiejar.Cookie(
            0, name, value, None, False, ".instagram.com", True, True, "/", True, True,
            None, False, None, None, {}))

    def _prepare(self) -> None:
        """A pasted sessionid alone isn't enough for the API: pick up csrftoken & co. like a browser."""
        if self._ready:
            return
        if not self._cookie("csrftoken"):
            with self.opener.open(HOME_URL, timeout=30) as r:
                r.read()
        if not self._cookie("ds_user_id"):  # the account id is the first part of the sessionid
            user_id = urllib.parse.unquote(self._cookie("sessionid") or "").split(":")[0]
            if user_id.isdigit():
                self._set_cookie("ds_user_id", user_id)
        self._ready = True

    def saved_page(self, cursor: str | None = None) -> dict:
        self._prepare()
        url = SAVED_URL + (f"?max_id={urllib.parse.quote(cursor)}" if cursor else "")
        req = urllib.request.Request(url, headers={
            "Accept": "*/*",
            "X-IG-App-ID": WEB_APP_ID,
            "X-Requested-With": "XMLHttpRequest",
            "X-CSRFToken": self._cookie("csrftoken") or "",
            "Referer": HOME_URL,
            "Sec-Fetch-Site": "same-origin",
        })
        try:
            with self.opener.open(req, timeout=30) as r:
                ctype, body = r.headers.get("Content-Type", ""), r.read()
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                raise LoginError(LOGIN_HELP) from e
            if e.code == 429:
                raise RateLimited("Instagram asked to slow down (HTTP 429).") from e
            raise RuntimeError(f"Instagram returned HTTP {e.code}") from e
        if "json" not in ctype:  # the login page or web app instead of data
            raise LoginError(LOGIN_HELP)
        data = json.loads(body)
        if data.get("status") == "fail":
            msg = str(data.get("message") or "")
            if any(k in msg for k in ("login", "checkpoint", "challenge", "consent")):
                raise LoginError(f"{LOGIN_HELP} (Instagram said: {msg})")
            if "wait" in msg.lower():
                raise RateLimited(f"Instagram asked to slow down: {msg}")
            raise RuntimeError(f"Instagram error: {msg or 'unknown'}")
        return data

    def save(self) -> None:
        """Keep the extra cookies Instagram handed out, so the next run looks like the same browser."""
        if not self.save_back:
            return
        self.jar.save(ignore_discard=True, ignore_expires=True)
        cookies_path().chmod(0o600)


# ------------------------------------------------------------------ sync logic

def post_from_media(media: dict) -> dict | None:
    code = media.get("code")
    if not code:
        return None
    kind = {"clips": "reel", "igtv": "tv"}.get(media.get("product_type") or "", "p")
    return {
        "code": code,
        "url": f"https://www.instagram.com/{kind}/{code}/",
        "username": (media.get("user") or {}).get("username"),
        "caption": (media.get("caption") or {}).get("text"),
        "collections": [str(c) for c in media.get("saved_collection_ids") or []],
    }


def _collection_name(conn, ig_id: str) -> str:
    """The library collection for an Instagram collection id, creating a placeholder if unknown."""
    name = db.collection_by_ig_id(conn, ig_id)
    if name:
        return name
    name = f"{PLACEHOLDER} …{ig_id[-6:]}"
    if conn.execute("SELECT 1 FROM collections WHERE name = ?", (name,)).fetchone():
        name = f"{PLACEHOLDER} {ig_id}"
    db.set_collection_ig_id(conn, name, ig_id, created_at=int(time.time()))
    return name


def _unlinked_collections(conn, reel_id: str) -> set[str]:
    """Named collections of a post that aren't tied to an Instagram id yet (e.g. from the export)."""
    return {r[0] for r in conn.execute(
        """SELECT c.name FROM collections c JOIN reel_collections rc ON rc.collection_id = c.id
           WHERE rc.reel_id = ? AND c.ig_id IS NULL""", (reel_id,))}


def run_sync(conn, fetch_page: Callable[[str | None], dict], max_pages: int = MAX_PAGES,
             stop_after_known: int = STOP_AFTER_KNOWN, pause: Callable[[], None] = lambda: None) -> dict:
    """Add saved posts that aren't in the library yet. Returns {"new_ids", "pages", "seen", ...}."""
    now = int(time.time())
    new_ids: list[str] = []
    evidence: dict[str, set[str]] = {}  # instagram collection id -> names it could be
    pages = seen = streak = 0
    cursor: str | None = None
    while pages < max_pages:
        if pages:
            pause()
        data = fetch_page(cursor)
        pages += 1
        for item in data.get("items") or []:
            post = post_from_media(item.get("media") or {})
            if not post:
                continue
            seen += 1
            code = post["code"]
            known = conn.execute("SELECT 1 FROM reels WHERE id = ?", (code,)).fetchone() is not None
            if known:
                streak += 1
                candidates = _unlinked_collections(conn, code)
                for ig_id in post["collections"]:
                    if not db.collection_by_ig_id(conn, ig_id) or \
                            db.collection_by_ig_id(conn, ig_id).startswith(PLACEHOLDER):
                        evidence[ig_id] = evidence[ig_id] & candidates if ig_id in evidence else set(candidates)
                    db.add_to_collection(conn, code, _collection_name(conn, ig_id), added_at=now)
            elif db.is_deleted(conn, code):
                streak += 1
            else:
                streak = 0
                # Instagram doesn't say when a post was saved; keep the feed's newest-first order.
                if db.upsert_reel(conn, post["url"], username=post["username"],
                                  saved_at=now - len(new_ids), caption=post["caption"]):
                    new_ids.append(code)
                    for ig_id in post["collections"]:
                        db.add_to_collection(conn, code, _collection_name(conn, ig_id), added_at=now)
            if streak >= stop_after_known:
                break
        cursor = data.get("next_max_id")
        if streak >= stop_after_known or not data.get("more_available") or not cursor:
            break

    linked = {}
    for ig_id, names in evidence.items():
        if len(names) != 1:
            continue
        name = names.pop()
        if conn.execute("SELECT ig_id FROM collections WHERE name = ?", (name,)).fetchone()["ig_id"]:
            continue  # already claimed by another Instagram collection in this run
        current = db.collection_by_ig_id(conn, ig_id)
        if current:
            db.rename_collection(conn, current, name)  # merge the placeholder into the named one
        else:
            db.set_collection_ig_id(conn, name, ig_id)
        linked[ig_id] = name
    conn.commit()
    return {"new_ids": new_ids, "added": len(new_ids), "pages": pages, "seen": seen,
            "collections_named": sorted(linked.values())}


def sync_once(conn, settings=None) -> dict:
    """One sync with the login from Settings (used by the scheduler, the CLI and the MCP tool)."""
    settings = settings or load_settings()
    client = InstagramClient(settings.cookies_file,
                             save_back=settings.cookies_file == str(cookies_path()))
    try:
        return run_sync(conn, client.saved_page, pause=lambda: time.sleep(random.uniform(2, 5)))
    finally:
        try:
            client.save()
        except OSError:
            log.warning("couldn't save Instagram cookies", exc_info=True)


# ------------------------------------------------------------------ scheduler

DEFAULTS = {"enabled": False, "interval_hours": 48, "auto_analyze": True}
STARTUP_DELAY = 120          # seconds: don't sync the instant the server (re)starts
JITTER = 2 * 3600            # up to 2 h, so runs don't hit Instagram at the same time every time
RATE_LIMIT_BACKOFF = 24 * 3600


def _state_file():
    return data_dir() / "sync.json"


class SyncManager:
    """Runs sync_once every `interval_hours` in a background thread; state lives in <data>/sync.json."""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._thread: threading.Thread | None = None
        self.running = False
        self.state = dict(DEFAULTS, last_run=None, last_result=None, last_error=None,
                          next_run=None, halted=False)

    # -- persistence
    def _load(self) -> None:
        try:
            saved = json.loads(_state_file().read_text("utf-8"))
        except (OSError, ValueError):
            return
        if isinstance(saved, dict):
            self.state.update({k: v for k, v in saved.items() if k in self.state})

    def _save(self) -> None:
        tmp = _state_file().with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, indent=2), "utf-8")
        tmp.replace(_state_file())

    def _schedule_next(self, delay: float) -> None:
        self.state["next_run"] = int(time.time() + delay) if self.state["enabled"] else None

    # -- lifecycle
    def start(self) -> None:
        if self._thread:
            return
        with self._cond:
            self._load()
            if self.state["enabled"] and not self.state["halted"]:
                soonest = time.time() + STARTUP_DELAY
                if not self.state["next_run"] or self.state["next_run"] < soonest:
                    self.state["next_run"] = int(soonest)
            self._save()
        self._thread = threading.Thread(target=self._loop, name="instagram-sync", daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        while True:
            with self._cond:
                due = self.state["next_run"]
                ready = self.state["enabled"] and not self.state["halted"] and not self.running and due
                wait = (due - time.time()) if ready else 3600
                if wait > 0:
                    self._cond.wait(timeout=min(wait, 3600))
                    continue
            self._run("schedule")

    # -- actions
    def update(self, enabled: bool | None = None, interval_hours: int | None = None,
               auto_analyze: bool | None = None) -> dict:
        with self._cond:
            if interval_hours is not None:
                if not 6 <= interval_hours <= 24 * 14:
                    raise ValueError("Sync interval must be between 6 hours and 14 days")
                self.state["interval_hours"] = int(interval_hours)
                if self.state["last_run"] and self.state["next_run"]:
                    self.state["next_run"] = self.state["last_run"] + self.state["interval_hours"] * 3600
            if auto_analyze is not None:
                self.state["auto_analyze"] = bool(auto_analyze)
            if enabled is not None and enabled != self.state["enabled"]:
                self.state["enabled"] = bool(enabled)
                self._schedule_next(STARTUP_DELAY)  # first run shortly after switching on
            self._save()
            self._cond.notify()
        return self.status()

    def run_now(self) -> dict:
        with self._cond:
            if self.running:
                raise ValueError("A sync is already running.")
            self.running = True
        threading.Thread(target=self._run, args=("manual", True), name="instagram-sync-now", daemon=True).start()
        return self.status()

    def login_updated(self) -> None:
        """Called when a new Instagram login is saved: lift a halt caused by an expired login."""
        with self._cond:
            if self.state["halted"]:
                self.state["halted"] = False
                self.state["last_error"] = None
                self._schedule_next(STARTUP_DELAY)
                self._save()
                self._cond.notify()

    def _run(self, trigger: str, claimed: bool = False) -> None:
        with self._cond:
            if self.running and not claimed:
                return
            self.running = True
        from . import engines
        from .jobs import jobs

        result, error = None, None
        next_delay = self.state["interval_hours"] * 3600 + random.uniform(0, JITTER)
        halted = False
        conn = None
        try:
            settings = load_settings()
            conn = db.connect(settings.db_path)
            result = sync_once(conn, settings)
            result["queued"] = 0
            if result["new_ids"] and self.state["auto_analyze"] and engines.summary()["ai_ready"]:
                result["queued"] = jobs.enqueue(result["new_ids"])
            log.info("sync (%s): %d new posts, %d pages", trigger, result["added"], result["pages"])
        except LoginError as e:
            error, halted = str(e), True
        except RateLimited as e:
            error, next_delay = f"{e} Trying again in 24 hours.", RATE_LIMIT_BACKOFF
        except Exception as e:  # network errors etc.: try again at the next interval
            log.exception("sync failed")
            error = f"Sync failed: {e}"
        finally:
            if conn:
                conn.close()
        if error:
            log.warning("sync (%s): %s", trigger, error)
        with self._cond:
            self.running = False
            self.state["last_run"] = int(time.time())
            self.state["last_error"] = error
            self.state["halted"] = halted
            if result is not None:
                self.state["last_result"] = {k: v for k, v in result.items() if k != "new_ids"}
            if halted:
                self.state["next_run"] = None
            else:
                self._schedule_next(next_delay)
            self._save()
            self._cond.notify()

    def status(self) -> dict:
        with self._cond:
            return {**self.state, "running": self.running}


syncer = SyncManager()
