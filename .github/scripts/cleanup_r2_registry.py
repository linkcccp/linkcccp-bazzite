#!/usr/bin/env python3
"""Keep only the latest tag and its referenced blobs in the R2 OCI registry.

The script:
1. Verifies the latest tag exists (and matches EXPECTED_LATEST_DIGEST if set).
2. Deletes every tag other than R2_KEEP_TAG.
3. Runs untagged garbage collection to remove old manifests and unreferenced blobs.
4. Aborts every incomplete multipart upload in the R2 bucket and verifies none remain.

Only Python's standard library is required.
"""

import base64
import datetime
import hashlib
import hmac
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET


def require_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise SystemExit(f"missing required environment variable: {name}")
    return value


def optional_env(name: str) -> str:
    return os.environ.get(name, "").strip()


class RegistryClient:
    def __init__(self, registry: str, repository: str, username: str, password: str) -> None:
        self.base = f"https://{registry}/v2/{repository}"
        credentials = base64.b64encode(f"{username}:{password}".encode()).decode()
        self.authorization = f"Basic {credentials}"

    def _request(
        self, method: str, url_or_path: str, body: bytes | None = None
    ) -> tuple[int, dict[str, str], bytes]:
        url = url_or_path if url_or_path.startswith("http") else self.base + url_or_path
        # Use the system curl binary with regctl's User-Agent: Cloudflare's bot
        # management challenges Python and default curl requests from GitHub
        # runners, while the regctl client used for pushes passes through.
        with tempfile.TemporaryDirectory() as temporary_directory:
            body_path = os.path.join(temporary_directory, "body")
            headers_path = os.path.join(temporary_directory, "headers")
            command = [
                "curl",
                "-sS",
                "--max-time",
                "120",
                "--request",
                method,
                "--dump-header",
                headers_path,
                "--output",
                body_path,
                "--write-out",
                "%{http_code}",
                "--user-agent",
                "regctl/0.12.0",
                "--header",
                f"Authorization: {self.authorization}",
                "--header",
                "Accept: application/json",
            ]
            if body is not None:
                command.extend(["--data-binary", "@-"])
            command.append(url)
            try:
                process = subprocess.run(command, input=body, capture_output=True, timeout=150, check=False)
            except FileNotFoundError as error:
                raise RuntimeError("curl is required for registry requests") from error
            except subprocess.TimeoutExpired as error:
                raise RuntimeError(f"{method} {url} timed out") from error
            if process.returncode != 0:
                stderr = process.stderr.decode(errors="replace").strip()
                raise RuntimeError(f"{method} {url} failed: {stderr or f'curl exit {process.returncode}'}")

            status_text = process.stdout.decode(errors="replace").strip()
            try:
                status = int(status_text.splitlines()[-1])
            except (IndexError, ValueError) as error:
                raise RuntimeError(f"{method} {url} returned invalid HTTP status {status_text!r}") from error

            headers: dict[str, str] = {}
            with open(headers_path, "rb") as header_file:
                for raw_line in header_file:
                    line = raw_line.decode("latin-1").strip()
                    if line.lower().startswith("http/"):
                        headers = {}
                    elif ":" in line:
                        name, value = line.split(":", 1)
                        headers[name.strip().lower()] = value.strip()

            with open(body_path, "rb") as body_file:
                response_body = body_file.read()

        if status >= 400:
            detail = response_body[:500].decode(errors="replace")
            raise RuntimeError(f"{method} {url} failed with HTTP {status}: {detail}")
        return status, headers, response_body

    def list_tags(self) -> list[str]:
        url = f"{self.base}/tags/list?n=1000"
        tags: list[str] = []
        seen_urls: set[str] = set()
        while True:
            if url in seen_urls:
                raise RuntimeError(f"tags/list pagination loop detected at {url}")
            seen_urls.add(url)
            _, headers, body = self._request("GET", url)
            payload = json.loads(body)
            tags.extend(payload.get("tags") or [])
            link = headers.get("link")
            if not link:
                break
            match = re.search(r'<([^>]+)>\s*;\s*rel="?next"?', str(link))
            if not match:
                break
            url = urllib.parse.urljoin(url, match.group(1))
        return tags

    def manifest_digest(self, reference: str) -> str:
        quoted = urllib.parse.quote(reference, safe=":")
        _, headers, _ = self._request("GET", f"/manifests/{quoted}")
        digest = headers.get("docker-content-digest")
        if not digest:
            raise RuntimeError(f"GET /manifests/{reference} did not return Docker-Content-Digest")
        return str(digest)

    def delete_tag(self, tag: str) -> None:
        quoted = urllib.parse.quote(tag, safe="")
        status, _, _ = self._request("DELETE", f"/manifests/{quoted}")
        if status not in (200, 202):
            raise RuntimeError(f"DELETE /manifests/{tag} returned unexpected HTTP {status}")

    def garbage_collect_untagged(self) -> None:
        last_error: Exception | None = None
        for attempt in range(1, 4):
            try:
                status, _, body = self._request("POST", "/gc?mode=untagged", body=b"")
                payload = json.loads(body)
                if status == 200 and payload.get("success") is True:
                    return
                raise RuntimeError(f"GC returned HTTP {status}: {body[:500].decode(errors='replace')}")
            except (RuntimeError, ValueError) as error:
                last_error = error
                if attempt < 3:
                    print(f"GC attempt {attempt} failed, retrying: {error}", file=sys.stderr)
                    time.sleep(2)
        assert last_error is not None
        raise last_error


def xml_local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def xml_child_text(parent: ET.Element, name: str) -> str:
    for child in parent:
        if xml_local_name(child.tag) == name:
            return child.text or ""
    return ""


class R2S3Client:
    def __init__(self, account_id: str, access_key_id: str, secret_access_key: str, bucket: str) -> None:
        self.host = f"{account_id}.r2.cloudflarestorage.com"
        self.access_key_id = access_key_id
        self.secret_access_key = secret_access_key
        self.bucket = bucket

    @staticmethod
    def _hmac(key: bytes, message: str) -> bytes:
        return hmac.new(key, message.encode(), hashlib.sha256).digest()

    def _signed_request(
        self, method: str, path: str, query: dict[str, str], body: bytes = b""
    ) -> tuple[int, bytes]:
        payload_hash = hashlib.sha256(body).hexdigest()
        now = datetime.datetime.now(datetime.timezone.utc)
        amz_date = now.strftime("%Y%m%dT%H%M%SZ")
        date_stamp = now.strftime("%Y%m%d")

        canonical_uri = urllib.parse.quote(path, safe="/-_.~")
        query_items = sorted(
            (
                urllib.parse.quote(key, safe="-_.~"),
                urllib.parse.quote(value, safe="-_.~"),
            )
            for key, value in query.items()
        )
        canonical_query = "&".join(f"{key}={value}" for key, value in query_items)
        signed_headers = "host;x-amz-content-sha256;x-amz-date"
        canonical_headers = (
            f"host:{self.host}\n"
            f"x-amz-content-sha256:{payload_hash}\n"
            f"x-amz-date:{amz_date}\n"
        )
        canonical_request = "\n".join(
            [
                method,
                canonical_uri,
                canonical_query,
                canonical_headers,
                signed_headers,
                payload_hash,
            ]
        )
        credential_scope = f"{date_stamp}/auto/s3/aws4_request"
        string_to_sign = "\n".join(
            [
                "AWS4-HMAC-SHA256",
                amz_date,
                credential_scope,
                hashlib.sha256(canonical_request.encode()).hexdigest(),
            ]
        )
        k_date = self._hmac(("AWS4" + self.secret_access_key).encode(), date_stamp)
        k_region = self._hmac(k_date, "auto")
        k_service = self._hmac(k_region, "s3")
        k_signing = self._hmac(k_service, "aws4_request")
        signature = hmac.new(k_signing, string_to_sign.encode(), hashlib.sha256).hexdigest()
        authorization = (
            f"AWS4-HMAC-SHA256 Credential={self.access_key_id}/{credential_scope}, "
            f"SignedHeaders={signed_headers}, Signature={signature}"
        )

        url = f"https://{self.host}{canonical_uri}"
        if canonical_query:
            url += "?" + canonical_query
        headers = {
            "Host": self.host,
            "x-amz-content-sha256": payload_hash,
            "x-amz-date": amz_date,
            "Authorization": authorization,
        }
        request = urllib.request.Request(url, data=body or None, method=method, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=120) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as error:
            return error.code, error.read()
        except urllib.error.URLError as error:
            raise RuntimeError(f"{method} {url} failed: {error.reason}") from error

    @staticmethod
    def _s3_error(body: bytes) -> tuple[str, str]:
        try:
            root = ET.fromstring(body)
        except ET.ParseError:
            return "", body[:500].decode(errors="replace")
        values: dict[str, str] = {}
        for element in root.iter():
            if xml_local_name(element.tag) in ("Code", "Message"):
                values[xml_local_name(element.tag)] = element.text or ""
        return values.get("Code", ""), values.get("Message", body[:500].decode(errors="replace"))

    def list_multipart_uploads(self) -> list[tuple[str, str]]:
        uploads: list[tuple[str, str]] = []
        markers: dict[str, str] = {}
        for _ in range(1000):
            query = {"uploads": ""}
            query.update(markers)
            status, body = self._signed_request("GET", f"/{self.bucket}", query)
            if status != 200:
                code, message = self._s3_error(body)
                raise RuntimeError(f"ListMultipartUploads failed with HTTP {status} {code}: {message}")
            root = ET.fromstring(body)

            for element in root:
                if xml_local_name(element.tag) != "Upload":
                    continue
                key = xml_child_text(element, "Key")
                upload_id = xml_child_text(element, "UploadId")
                if key and upload_id:
                    uploads.append((key, upload_id))
            if xml_child_text(root, "IsTruncated").lower() != "true":
                return uploads
            next_key_marker = xml_child_text(root, "NextKeyMarker")
            next_upload_id_marker = xml_child_text(root, "NextUploadIdMarker")
            if not next_key_marker or not next_upload_id_marker:
                raise RuntimeError("ListMultipartUploads was truncated without pagination markers")
            markers = {
                "key-marker": next_key_marker,
                "upload-id-marker": next_upload_id_marker,
            }
        raise RuntimeError("ListMultipartUploads pagination loop detected")

    def list_objects_summary(self) -> tuple[int, int]:
        count = 0
        total_size = 0
        continuation_token: str | None = None
        for _ in range(100000):
            query = {"list-type": "2"}
            if continuation_token:
                query["continuation-token"] = continuation_token
            status, body = self._signed_request("GET", f"/{self.bucket}", query)
            if status != 200:
                code, message = self._s3_error(body)
                raise RuntimeError(f"ListObjectsV2 failed with HTTP {status} {code}: {message}")
            root = ET.fromstring(body)
            for element in root:
                if xml_local_name(element.tag) != "Contents":
                    continue
                count += 1
                total_size += int(xml_child_text(element, "Size") or "0")
            if xml_child_text(root, "IsTruncated").lower() != "true":
                return count, total_size
            continuation_token = xml_child_text(root, "NextContinuationToken")
            if not continuation_token:
                raise RuntimeError("ListObjectsV2 was truncated without NextContinuationToken")
        raise RuntimeError("ListObjectsV2 pagination loop detected")

    def abort_multipart_upload(self, key: str, upload_id: str) -> None:
        quoted_path = "/" + urllib.parse.quote(f"{self.bucket}/{key}", safe="/-_.~")
        status, body = self._signed_request("DELETE", quoted_path, {"uploadId": upload_id})
        if 200 <= status < 300:
            return
        code, message = self._s3_error(body)
        if status == 404 or code == "NoSuchUpload":
            return
        raise RuntimeError(f"AbortMultipartUpload failed with HTTP {status} {code}: {message}")


def main() -> None:
    registry = require_env("R2_REGISTRY")
    repository = require_env("R2_REPOSITORY")
    keep_tag = optional_env("R2_KEEP_TAG") or "latest"
    bucket = require_env("R2_BUCKET")
    account_id = require_env("R2_ACCOUNT_ID")
    access_key_id = require_env("R2_ACCESS_KEY_ID")
    secret_access_key = require_env("R2_SECRET_ACCESS_KEY")
    username = require_env("R2_REGISTRY_USERNAME")
    password = require_env("R2_REGISTRY_PASSWORD")
    expected_digest = optional_env("EXPECTED_LATEST_DIGEST")

    print(f"Registry: https://{registry}/v2/{repository}")
    print(f"Keep tag: {keep_tag}")
    client = RegistryClient(registry, repository, username, password)

    tags = client.list_tags()
    print(f"Tags before cleanup ({len(tags)}): {', '.join(tags) if tags else '(none)'}")
    if keep_tag not in tags:
        raise SystemExit(f"refusing to clean up: tag {keep_tag!r} does not exist")

    latest_digest_before = client.manifest_digest(keep_tag)
    print(f"{keep_tag} manifest digest: {latest_digest_before}")
    if expected_digest and expected_digest != latest_digest_before:
        raise SystemExit(
            f"refusing to clean up: {keep_tag} digest {latest_digest_before} does not match expected {expected_digest}"
        )

    for tag in tags:
        if tag == keep_tag:
            continue
        print(f"Deleting tag: {tag}")
        client.delete_tag(tag)

    print("Running untagged garbage collection...")
    client.garbage_collect_untagged()

    remaining_tags = client.list_tags()
    if remaining_tags != [keep_tag]:
        raise SystemExit(f"unexpected tags after cleanup: {remaining_tags!r}")
    latest_digest_after = client.manifest_digest(keep_tag)
    if latest_digest_after != latest_digest_before:
        raise SystemExit(
            f"latest manifest digest changed during cleanup: {latest_digest_before} -> {latest_digest_after}"
        )
    print(f"Tags after cleanup: {keep_tag}")

    s3 = R2S3Client(account_id, access_key_id, secret_access_key, bucket)
    uploads = s3.list_multipart_uploads()
    if uploads:
        print(f"Aborting {len(uploads)} incomplete multipart upload(s)...")
        for key, upload_id in uploads:
            print(f"  abort key={key} uploadId={upload_id[:16]}...")
            s3.abort_multipart_upload(key, upload_id)
    for attempt in range(1, 6):
        remaining = s3.list_multipart_uploads()
        if not remaining:
            break
        if attempt == 5:
            raise SystemExit(f"{len(remaining)} incomplete multipart upload(s) still remain after aborting")
        print(f"Retrying abort for {len(remaining)} remaining multipart upload(s)...")
        for key, upload_id in remaining:
            print(f"  abort key={key} uploadId={upload_id[:16]}...")
            s3.abort_multipart_upload(key, upload_id)
        time.sleep(1)
    print("Incomplete multipart uploads after cleanup: 0")
    object_count, object_bytes = s3.list_objects_summary()
    print(
        f"R2 objects after cleanup: {object_count}, total size: {object_bytes} bytes "
        f"({object_bytes / (1024 ** 3):.3f} GiB)"
    )
    print("Registry cleanup complete.")


if __name__ == "__main__":
    main()
