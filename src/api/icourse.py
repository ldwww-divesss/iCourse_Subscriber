"""
iCourse API client for Fudan University's smart teaching platform.

Provides access to course details, lecture lists, video URLs,
and video downloads through WebVPN.
"""

import hashlib
import os
import re
import time
import uuid
from urllib.parse import urlparse

from requests.exceptions import RequestException

from src.runtime import config
from src.api.webvpn import WebVPNSession, get_vpn_url


_DATE_FROM_SUB_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})")


def _extract_date_from_sub(sub_title: str) -> str | None:
    """Extract YYYY-MM-DD from a sub_title like "2026-03-05第6-8节"."""
    if not sub_title:
        return None
    m = _DATE_FROM_SUB_RE.match(sub_title)
    return m.group(1) if m else None


def fetch_ppt_image(client: "ICourseClient", item: dict,
                    max_attempts: int = 2, timeout: int = 30) -> bytes | None:
    """Download a single PPT image. Returns bytes or None on persistent failure.

    Module-level (not a method on ICourseClient) so worker threads in the
    scheduler can call it without binding the function name at import time —
    that way tests can monkey-patch ``src.icourse.fetch_ppt_image`` and the
    scheduler will pick up the replacement on its next worker invocation.
    """
    url = item["pptimgurl"]
    for attempt in range(1, max_attempts + 1):
        try:
            if url.startswith(config.WEBVPN_BASE):
                resp = client.vpn.get_raw(url, timeout=timeout)
            else:
                resp = client.vpn.get(url, timeout=timeout)
            resp.raise_for_status()
            return resp.content
        except Exception as e:
            print(f"[PPTFetcher] download failed (attempt "
                  f"{attempt}/{max_attempts}): {type(e).__name__}: {e}")
            if attempt < max_attempts:
                time.sleep(1)
    return None


class ICourseClient:
    """Client for the iCourse API, operating through WebVPN."""

    def __init__(self, vpn_session: WebVPNSession):
        self.vpn = vpn_session
        self.base_url = config.ICOURSE_BASE
        self._userinfo = None
        self._sub_info_codes = {}
        self._video_failures = {}

    def get_userinfo(self) -> dict:
        """Get current user info (id, tenant_id, phone, account).

        Caches the result for the session.
        """
        if self._userinfo is not None:
            return self._userinfo

        url = f"{self.base_url}/userapi/v1/infosimple"
        resp = self.vpn.get(url)
        resp.raise_for_status()
        data = resp.json()

        if data.get("code") not in (0, 200):
            raise RuntimeError(f"Failed to get userinfo: {data.get('msg')}")

        self._userinfo = data.get("params") or data.get("data", {})
        return self._userinfo

    def check_alive(self) -> bool:
        """Quick session health check (non-cached)."""
        try:
            resp = self.vpn.get(
                f"{self.base_url}/userapi/v1/infosimple", timeout=10
            )
            return resp.status_code == 200 and resp.json().get("code") in (0, 200)
        except Exception:
            return False

    def sign_video_url(
        self, video_url: str, now: int | None = None
    ) -> str:
        """Sign a video URL with CDN authentication parameters.

        Adds clientUUID and t parameters required for video download.
        The t parameter format: {user_id}-{timestamp}-{md5_hash}
        where md5_hash = md5(pathname + user_id + tenant_id + reversed_phone + timestamp)
        """
        userinfo = self.get_userinfo()
        user_id = userinfo.get("id", "")
        tenant_id = userinfo.get("tenant_id", "")
        phone = str(userinfo.get("phone", ""))

        if now is None:
            now = int(time.time())

        reversed_phone = phone[::-1]
        pathname = urlparse(video_url).path

        hash_input = f"{pathname}{user_id}{tenant_id}{reversed_phone}{now}"
        md5_hash = hashlib.md5(hash_input.encode()).hexdigest()
        t_param = f"{user_id}-{now}-{md5_hash}"

        client_uuid = str(uuid.uuid4())
        sep = "&" if "?" in video_url else "?"
        return f"{video_url}{sep}clientUUID={client_uuid}&t={t_param}"

    def get_course_detail(self, course_id: str) -> dict:
        """Get course details including title, teacher, and lecture list.

        Returns dict with keys: title, teacher, lectures
        Each lecture has: sub_id, sub_title, lecturer_name, date, has_playback
        """
        url = f"{self.base_url}/courseapi/v3/multi-search/get-course-detail"
        resp = self.vpn.get(url, params={"course_id": course_id})
        resp.raise_for_status()
        data = resp.json()

        if data.get("code") != 0:
            raise RuntimeError(
                f"API error for course {course_id}: {data.get('msg')}"
            )

        course_data = data.get("data", {})
        title = course_data.get("title", "Unknown")
        teacher = course_data.get("realname", "Unknown")

        # Empty calendars can be []; populated responses may be a flat list
        # or the usual {year: {month: {day: [items]}}} calendar.
        lectures = []
        for item, date_keys in self._lecture_items(course_data.get("sub_list")):
            sub_title = item.get("sub_title", "")
            date = _extract_date_from_sub(sub_title)
            if not date and len(date_keys) == 3:
                try:
                    year, month, day = map(int, date_keys)
                    date = f"{year:04d}-{month:02d}-{day:02d}"
                except (ValueError, TypeError):
                    pass
            lectures.append({
                "sub_id": item["id"],
                "sub_title": sub_title,
                "lecturer_name": item.get("lecturer_name", ""),
                "date": date or "",
                "has_playback": str(item.get("playback_status")) == "1",
            })

        return {"title": title, "teacher": teacher, "lectures": lectures}

    @staticmethod
    def _lecture_items(node, date_keys=()):
        if isinstance(node, dict):
            if "id" in node:
                yield node, date_keys
            else:
                for key, value in node.items():
                    yield from ICourseClient._lecture_items(value, date_keys + (key,))
        elif isinstance(node, list):
            for value in node:
                yield from ICourseClient._lecture_items(value, date_keys)

    def get_ppt_list(self, course_id: str, sub_id: str,
                     per_page: int = 100) -> list[dict]:
        """Fetch PPT screenshot list for a lecture.

        Walks pagination until exhausted. Returns a flat list of items, each:
            {
              "id": int,                # row id
              "pptimgurl": str,         # full image URL (used for OCR)
              "pptthumb": str,          # thumbnail URL (kept for reference)
              "created_sec": int,       # offset within lecture, in seconds
              "created_ms": int,        # original epoch ms timestamp
              "taskid": str,
            }
        Sorted by created_sec ascending.
        """
        import json
        if per_page <= 0:
            raise ValueError("per_page must be positive")
        items = []
        page = 1
        seen_pages = set()
        deadline = time.monotonic() + config.PPT_FETCH_TIMEOUT_SECONDS
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or page > config.PPT_MAX_PAGES:
                raise TimeoutError(f"PPT pagination limit reached for {sub_id} (page {page})")
            url = f"{self.base_url}/pptnote/v1/schedule/search-ppt"
            resp = self.vpn.get(
                url,
                params={
                    "course_id": course_id, "sub_id": sub_id,
                    "page": page, "per_page": per_page,
                },
                timeout=min(60, remaining),
            )
            resp.raise_for_status()
            data = resp.json()
            if data.get("code") != 0:
                raise RuntimeError(f"search-ppt failed: {data.get('msg')}")
            page_items = data.get("list", [])
            if not page_items:
                break
            fingerprint = json.dumps(page_items, sort_keys=True, ensure_ascii=False)
            if fingerprint in seen_pages:
                raise RuntimeError(f"PPT API repeated a page for {sub_id} (page {page})")
            seen_pages.add(fingerprint)
            for raw in page_items:
                try:
                    content = json.loads(raw.get("content", "{}"))
                except (ValueError, TypeError):
                    continue
                img_url = content.get("pptimgurl")
                if not img_url:
                    continue
                items.append({
                    "id": raw.get("id"),
                    "pptimgurl": img_url,
                    "pptthumb": content.get("pptthumb", ""),
                    "created_sec": int(raw.get("created_sec", 0) or 0),
                    "created_ms": int(content.get("created", 0) or 0),
                    "taskid": content.get("taskid", ""),
                })
            if len(page_items) < per_page:
                break
            page += 1
        items.sort(key=lambda x: x["created_sec"])
        return items

    def get_course_list(
        self, term: str = "24", page: int = 1, per_page: int = 20
    ) -> dict:
        """Get a paginated list of courses for a given term.

        Returns dict with keys: total, courses (list of course dicts).
        Empty-string filter params are omitted so the API returns all
        courses rather than searching for "".
        """
        url = f"{self.base_url}/portal/courseapi/v3/multi-search/get-course-list"
        # Omitting empty-string params matters — some backends treat
        # ``title=""`` as "search for nothing" rather than "no filter".
        params: dict[str, str | int] = {
            "tenant": config.TENANT_CODE,
            "term": term,
            "page": page,
            "per_page": per_page,
        }
        for key in ("title", "kkxy_code", "course_type", "course_student_type"):
            val = getattr(config, key.upper(), "") if key.isupper() else ""
            if not val:
                continue
            params[key] = val
        resp = self.vpn.get(url, params=params)
        resp.raise_for_status()
        data = resp.json()

        if data.get("code") != 0:
            raise RuntimeError(f"API error: {data.get('msg')}")

        result = data.get("data", {})
        return {
            "total": int(result.get("total", 0)),
            "courses": result.get("list", []),
        }

    def discover_terms(self, code_min: int = 10,
                       code_max: int = 35) -> list[dict]:
        """Scan term codes to discover all available semesters.

        Returns ``[{code, name, count}]`` sorted by code descending
        (newest first).  Only codes returning >0 courses are included.
        """
        results: list[dict] = []
        for code in range(code_min, code_max + 1):
            try:
                resp = self.get_course_list(
                    term=str(code), page=1, per_page=1,
                )
                total = resp.get("total", 0)
                if not total:
                    continue
                courses = resp.get("courses", [])
                name = (courses[0].get("term_name") if courses else None) or str(code)
                results.append({"code": str(code), "name": name,
                                "count": total})
            except Exception:
                continue
        return sorted(results, key=lambda x: -int(x["code"]))

    def list_semester_courses(self, term: str,
                              per_page: int = 500) -> list[dict]:
        """Walk every page of get-course-list for ``term``.

        Uses ``total`` from the first response to compute the exact page
        count — no hard-coded max.  (Caller must ensure the API hasn't
        silently capped ``per_page`` below the requested value.)

        Returns a flat list of ``{course_id, title, teacher, dept}`` dicts,
        deduped by course_id.
        """
        import math

        out: list[dict] = []
        seen: set[str] = set()

        # Page 1 — discover total
        result = self.get_course_list(
            term=term, page=1, per_page=per_page,
        )
        total_expected = result.get("total") or 0
        if not total_expected:
            return out
        total_pages = max(1, math.ceil(total_expected / per_page))

        def _process(page_items):
            for raw in page_items:
                cid = raw.get("id") or raw.get("course_id")
                if not cid:
                    continue
                cid = str(cid)
                if cid in seen:
                    continue
                seen.add(cid)
                dept = (
                    raw.get("kkxy_name") or raw.get("school_name")
                    or raw.get("dept_name") or raw.get("kkxy") or None
                )
                out.append({
                    "course_id": cid,
                    "title": raw.get("title") or "",
                    "teacher": raw.get("realname") or raw.get("teacher") or "",
                    "dept": dept,
                })

        page_items = result.get("courses", [])
        if not page_items:
            return out
        _process(page_items)

        # Remaining pages 2 .. total_pages
        for page in range(2, total_pages + 1):
            result = self.get_course_list(
                term=term, page=page, per_page=per_page,
            )
            page_items = result.get("courses", [])
            if not page_items:
                break
            _process(page_items)

        return out

    def get_lecture_detail(self, course_id: str, sub_id: str) -> dict:
        """Get details for a specific lecture, including video URL info.

        The video URL is typically embedded in the course detail's sub_list
        items. This method retrieves the full course detail and finds the
        matching lecture by sub_id.
        """
        detail = self.get_course_detail(course_id)
        for lecture in detail["lectures"]:
            if str(lecture["sub_id"]) == str(sub_id):
                return lecture
        raise ValueError(
            f"Lecture {sub_id} not found in course {course_id}"
        )

    def get_transcript(self, sub_id: str) -> str | None:
        """Get the transcript text for a lecture (flat string).

        Returns the full transcript text, empty string if no transcript,
        or None on error.
        """
        segments = self.get_transcript_segments(sub_id)
        if segments is None:
            return None
        if not segments:
            return ""
        return " ".join(s["text"] for s in segments if s["text"])

    def get_transcript_segments(self, sub_id: str) -> list[dict] | None:
        """Get transcript as timed segments.  Returns None on API error,
        empty list if no transcript exists.

        Each segment: {"start_ms": int, "end_ms": int, "text": str}
        Sorted by start_ms ascending.
        """
        url = f"{self.base_url}/courseapi/v3/web-socket/search-trans-result"
        resp = self.vpn.get(
            url, params={"sub_id": sub_id, "format": "json"}
        )
        resp.raise_for_status()
        data = resp.json()

        if data.get("code") != 0:
            return None

        result_list = data.get("list", [])
        if not result_list:
            return []

        all_content = result_list[0].get("all_content", [])
        if not all_content:
            return []

        return sorted(
            (
                {
                    "start_ms": int(seg.get("BeginSec", 0)) * 1000,
                    "end_ms": int(seg.get("EndSec", seg.get("BeginSec", 0))) * 1000,
                    "text": seg.get("Text", ""),
                }
                for seg in all_content
                if seg.get("Text", "").strip()
            ),
            key=lambda s: s["start_ms"],
        )

    def get_sub_detail(self, course_id: str, sub_id: str) -> dict:
        """Get detailed info for a specific lecture (unsigned URL).

        Returns the full sub-detail data from the API.
        Note: The video URL returned here is NOT signed for CDN auth.
        Use get_sub_info() instead for a signed/downloadable URL.
        """
        url = f"{self.base_url}/courseapi/v3/multi-search/get-sub-detail"
        resp = self.vpn.get(url, params={
            "course_id": course_id, "sub_id": sub_id
        })
        resp.raise_for_status()
        data = resp.json()

        if data.get("code") != 0:
            raise RuntimeError(
                f"API error for sub {sub_id}: {data.get('msg')}"
            )

        return data.get("data", {})

    def get_sub_info(self, course_id: str, sub_id: str) -> dict:
        """Get lecture info including video URLs and timestamp.

        Returns the data payload from the API.

        Non-zero API codes that still ship a populated data payload
        (notably 7001 "视频未到开放时间", the school's 24h pre-release
        review gate) are returned as partial data so the caller can
        extract the video URL from nested content.playback.url — the
        gate scrubs top-level video_list/playurl but not the nested
        URL.  Only raises on HTTP failure or an entirely empty payload.
        """
        url = (
            f"{self.base_url}"
            f"/courseapi/v3/portal-home-setting/get-sub-info"
        )
        resp = self.vpn.get(url, params={
            "course_id": course_id, "sub_id": sub_id
        })
        resp.raise_for_status()
        data = resp.json()
        payload = data.get("data") or {}
        self._sub_info_codes[str(sub_id)] = data.get("code")

        if data.get("code") != 0 and not payload:
            raise RuntimeError(
                f"API error for sub-info {sub_id}: {data.get('msg')}"
            )
        if data.get("code") != 0:
            print(f"    sub-info {sub_id}: API code={data.get('code')} (partial metadata)")

        return payload

    @staticmethod
    def _video_candidates(info: dict) -> list[str]:
        """Accept map/list playback fields and MP4 URLs containing query strings."""
        candidates = []

        def collect(value):
            if isinstance(value, str):
                parsed = urlparse(value)
                if parsed.scheme in ("http", "https") and parsed.path.lower().endswith(".mp4"):
                    candidates.append(value)
            elif isinstance(value, list):
                for item in value:
                    collect(item)
            elif isinstance(value, dict):
                for item in value.values():
                    collect(item)

        if not isinstance(info, dict):
            return []
        for field in ("video_list", "playurl"):
            collect(info.get(field))
        content = info.get("content")
        if isinstance(content, dict):
            collect(content.get("playback"))
        return list(dict.fromkeys(candidates))

    def get_video_url(self, course_id: str, sub_id: str) -> str | None:
        """Get a signed MP4 video URL for a specific lecture.

        Cascades through URL sources, most- to least-preferred:
          1. info.video_list[*].preview_url     — healthy lecture
          2. info.playurl[*]                    — healthy alternate
          3. info.content.playback.url          — nested playback metadata
          4. get-sub-detail content.playback.url — last resort
          5. content.webp_path                   — video cover for watchable recordings

        Returns a signed URL, or None if no source yields one.
        """
        try:
            info = self.get_sub_info(course_id, sub_id)
        except (RequestException, RuntimeError) as e:
            print(f"    sub-info unavailable for {sub_id} "
                  f"({type(e).__name__}); falling back to sub-detail")
            info = {}

        # Get server timestamp for signing
        now = info.get("now")
        try:
            now = int(now) if now else None
        except (ValueError, TypeError):
            now = None

        # Extract base video URL from playurl dict or video_list
        candidates = self._video_candidates(info)
        base_url = candidates[0] if candidates else None

        # Use the API timestamp when supplied, otherwise sign with local time.
        if base_url and not now:
            content = info.get("content") or {}
            try:
                now = int(content.get("now")) if content.get("now") else None
            except (ValueError, TypeError, AttributeError):
                now = None

        # Look for a direct URL in get-sub-detail before deriving one.
        detail = {}
        if not base_url:
            try:
                detail = self.get_sub_detail(course_id, sub_id)
                candidates = self._video_candidates(detail)
                base_url = candidates[0] if candidates else None
            except Exception as e:
                print(f"    sub-detail unavailable for {sub_id} ({type(e).__name__})")

        status = self._sub_info_codes.get(str(sub_id))
        if not base_url and status == 0 and info.get("can_watch") is True:
            for source in (info, detail):
                content = source.get("content")
                if not isinstance(content, dict):
                    continue
                poster = content.get("webp_path")
                if not isinstance(poster, str):
                    continue
                parsed = urlparse(poster)
                if (parsed.scheme in ("http", "https") and parsed.netloc
                        and "/Pic/" in parsed.path and parsed.path.endswith("_500k.webp")):
                    path = parsed.path.replace("/Pic/", "/", 1).removesuffix(
                        "_500k.webp"
                    ) + "_1920_1080.mp4"
                    base_url = parsed._replace(path=path, query="", fragment="").geturl()
                    print(f"    Video source resolved from alternate metadata for {sub_id}")
                    break

        if not base_url:
            reason = "iCourse 接口未提供可播放录播地址"
            if status == 7001:
                reason = "视频未到开放时间（iCourse API 7001），当前未提供录播地址"
            elif info.get("can_watch") is False:
                reason = "iCourse 返回 can_watch=false，当前账号无法观看该录播，接口未提供地址"
            self._video_failures[str(sub_id)] = reason
            print(f"    No video URL found for {sub_id} (tried video_list, "
                  f"playurl, content.playback, sub_detail): {reason}")
            return None

        return self.sign_video_url(base_url, now=now)

    def video_unavailable_reason(self, sub_id: str) -> str:
        return self._video_failures.get(str(sub_id), "iCourse 接口未提供可播放录播地址")

    def get_stream_params(self, video_url: str) -> tuple[str, str]:
        """Get WebVPN URL and HTTP headers for direct streaming (e.g., ffmpeg).

        Returns:
            (vpn_url, http_headers) where http_headers is ffmpeg-compatible.
        """
        vpn_url = get_vpn_url(video_url)
        cookies = "; ".join(
            f"{c.name}={c.value}" for c in self.vpn.session.cookies
        )
        headers = f"Cookie: {cookies}\r\nUser-Agent: {config.USER_AGENT}\r\n"
        return vpn_url, headers

    def download_video(
        self,
        video_url: str,
        output_path: str,
        chunk_size: int = 8192,
    ) -> str:
        """Download a video file from the given URL.

        If video_url is a WebVPN URL, uses get_raw; otherwise uses get.
        Returns the output file path.
        """
        os.makedirs(os.path.dirname(output_path) or ".", exist_ok=True)

        tmp_path = output_path + ".tmp"
        t0 = time.time()

        if video_url.startswith(config.WEBVPN_BASE):
            resp = self.vpn.get_raw(video_url, stream=True, timeout=300)
        else:
            resp = self.vpn.get(video_url, stream=True, timeout=300)

        resp.raise_for_status()

        total = int(resp.headers.get("content-length", 0))
        downloaded = 0

        with open(tmp_path, "wb") as f:
            for chunk in resp.iter_content(chunk_size=chunk_size):
                f.write(chunk)
                downloaded += len(chunk)
                if total:
                    pct = downloaded * 100 // total
                    print(
                        f"\r    Downloading: {pct}% "
                        f"({downloaded // 1024 // 1024}MB/"
                        f"{total // 1024 // 1024}MB)",
                        end="",
                        flush=True,
                    )

        print()  # newline after progress

        if total and downloaded < total:
            os.remove(tmp_path)
            raise RuntimeError(
                f"Incomplete download: got {downloaded} of {total} bytes"
            )

        os.replace(tmp_path, output_path)
        elapsed = time.time() - t0
        size_mb = downloaded / (1024 * 1024)
        print(f"    Downloaded: {size_mb:.1f}MB in {elapsed:.0f}s")
        return output_path
