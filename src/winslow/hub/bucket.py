"""The four bucket calls of the hub, signed with AWS Signature Version 4 over
the standard library. R2 and S3 take the same requests."""

import hashlib
import hmac
import os
import re
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from urllib.parse import quote, urlsplit

from winslow.exceptions import MisconfigurationError, WinslowError

PATH_VARIABLE = "WINSLOW_HUB_PATH"
KEY_ID_VARIABLE = "WINSLOW_HUB_KEY_ID"
SECRET_VARIABLE = "WINSLOW_HUB_SECRET"

REQUEST_TIMEOUT = 10
LOOPBACK = ("127.0.0.1", "localhost", "::1")

# A refusal that a later attempt can pass. A machine that wakes from a pause
# has a wrong clock for a moment, and its open upload has timed out.
TRANSIENT_CODES = (
    "RequestTimeTooSkewed",
    "RequestExpired",
    "RequestTimeout",
    "SlowDown",
)
TRANSIENT_STATUSES = (408, 429)


class BucketError(WinslowError):
    """A bucket call that did not succeed. A later attempt can pass."""


class BucketRefused(BucketError):
    """The bucket refuses the request, and every later one like it."""


class ObjectMissing(BucketError):
    """The bucket has no object under the key."""


@dataclass(frozen=True)
class StoredObject:
    key: str
    etag: str
    # The seconds since the last write, by the clock of the bucket.
    age: float


def _digest(key, message):
    return hmac.new(key, message.encode(), hashlib.sha256).digest()


def sign(method, url, body, key_id, secret, region, now):
    """The headers of one signed request. The query of the url is sorted and
    encoded already (see Bucket.list)."""
    parts = urlsplit(url)
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    payload = hashlib.sha256(body).hexdigest()
    headers = {
        "host": parts.netloc,
        "x-amz-content-sha256": payload,
        "x-amz-date": stamp,
    }
    names = ";".join(headers)
    lines = [f"{name}:{value}" for name, value in headers.items()]
    canonical = "\n".join([method, parts.path, parts.query, *lines, "", names, payload])
    scope = f"{stamp[:8]}/{region}/s3/aws4_request"
    hashed = hashlib.sha256(canonical.encode()).hexdigest()
    key = f"AWS4{secret}".encode()
    for part in scope.split("/"):
        key = _digest(key, part)
    signature = _digest(key, f"AWS4-HMAC-SHA256\n{stamp}\n{scope}\n{hashed}").hex()
    return {
        **headers,
        "authorization": (
            f"AWS4-HMAC-SHA256 Credential={key_id}/{scope}, "
            f"SignedHeaders={names}, Signature={signature}"
        ),
    }


def _region(host):
    """The signing region. The host of a store with regions names it, as in
    s3.eu-west-1.amazonaws.com. R2 has the one region auto."""
    named = re.match(r"s3[.-](?:dualstack\.)?([a-z]+(?:-[a-z]+)+-\d+)\.", host)
    if named:
        return named[1]
    return "us-east-1" if host.endswith("amazonaws.com") else "auto"


class Bucket:
    """One bucket, or one folder of it, by its URL: https://<host>/<bucket>."""

    def __init__(self, url, key_id, secret):
        parts = urlsplit(url)
        name, _, folder = parts.path.strip("/").partition("/")
        secure = parts.scheme == "https" or (
            parts.scheme == "http" and parts.hostname in LOOPBACK
        )
        if not (secure and parts.hostname and name):
            raise MisconfigurationError(
                f"{url!r} is not a hub path - give the https URL of the bucket, "
                f"e.g. https://<account>.r2.cloudflarestorage.com/<bucket>."
            )
        self.url = f"{parts.scheme}://{parts.netloc}/{quote(name)}"
        self._folder = f"{folder}/" if folder else ""
        self._region = _region(parts.hostname)
        self._key_id = key_id
        self._secret = secret

    def put(self, key, body):
        self._call("PUT", self._object_url(key), body)

    def get(self, key):
        return self._call("GET", self._object_url(key))[0]

    def delete(self, key):
        self._call("DELETE", self._object_url(key))

    def list(self, prefix):
        """Return a StoredObject per object under the prefix."""
        found, token = [], None
        while True:
            query = {
                **({"continuation-token": token} if token else {}),
                "list-type": "2",
                "prefix": self._folder + prefix,
            }
            encoded = "&".join(f"{k}={quote(v, safe='')}" for k, v in query.items())
            body, headers = self._call("GET", f"{self.url}?{encoded}")
            try:
                page, token = self._page(body, headers)
            except (ET.ParseError, AttributeError, TypeError, ValueError) as e:
                raise BucketError(
                    f"{self.url} did not answer with a bucket listing - check "
                    f"that the hub path names a bucket."
                ) from e
            found.extend(page)
            if not token:
                return tuple(found)

    def _page(self, body, headers):
        root = ET.fromstring(body)
        now = parsedate_to_datetime(headers["date"])
        page = [
            StoredObject(
                key=item.find("{*}Key").text.removeprefix(self._folder),
                etag=item.find("{*}ETag").text,
                age=(
                    now - datetime.fromisoformat(item.find("{*}LastModified").text)
                ).total_seconds(),
            )
            for item in root.findall("{*}Contents")
        ]
        return page, root.findtext("{*}NextContinuationToken")

    def _object_url(self, key):
        return f"{self.url}/{quote(self._folder + key)}"

    def _call(self, method, url, body=b""):
        now = datetime.now(timezone.utc)
        signed = sign(method, url, body, self._key_id, self._secret, self._region, now)
        # urllib labels a body as form data by default, and a store can parse it.
        headers = {**signed, "content-type": "application/json"}
        request = urllib.request.Request(
            url, data=body or None, method=method, headers=headers
        )
        try:
            with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT) as answer:
                return answer.read(), answer.headers
        except urllib.error.HTTPError as e:
            raise self._refusal(method, e) from e
        except (OSError, HTTPException) as e:
            raise BucketError(f"cannot reach {self.url}: {e}") from e

    def _refusal(self, method, error):
        try:
            code = ET.fromstring(error.read()).findtext("{*}Code") or ""
        except (ET.ParseError, OSError, HTTPException):
            code = ""
        if code == "NoSuchKey":
            return ObjectMissing(f"{self.url} has no such object.")
        transient = (
            error.code >= 500
            or error.code in TRANSIENT_STATUSES
            or code in TRANSIENT_CODES
        )
        kind = BucketError if transient else BucketRefused
        return kind(
            f"{self.url} refused a {method} with {error.code} {code}".rstrip()
            + f" - check the bucket name and the permission of the key in "
            f"{KEY_ID_VARIABLE}."
        )


def open_bucket(path=None, forget=False):
    """The Bucket of the path, or of the environment, or None when neither
    names one. forget removes the hub variables from the environment, so the
    tasks of a serve process inherit neither the key nor a path without one."""
    names = (PATH_VARIABLE, KEY_ID_VARIABLE, SECRET_VARIABLE)
    values = {name: os.environ.get(name) for name in names}
    if forget:
        for name in names:
            os.environ.pop(name, None)
    url = path or values[PATH_VARIABLE]
    if not url:
        return None
    key = (KEY_ID_VARIABLE, SECRET_VARIABLE)
    missing = [name for name in key if not values[name]]
    if missing:
        raise MisconfigurationError(
            f"The hub path {url} needs a key - set {' and '.join(missing)} in "
            f"the environment, or unset {PATH_VARIABLE} to work without the hub."
        )
    return Bucket(url, *(values[name] for name in key))
