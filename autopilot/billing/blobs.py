"""Object storage for sprint orders: GCS (SPRINT_BUCKET) on Google Cloud, a directory in
tests and dry runs. Signed URLs are V4, signed through the IAM signBlob API with the
runtime service account (no key file), virtual-hosted style so a page's CSP can name
the bucket's own host instead of all of storage.googleapis.com."""
import datetime as dt
import os
import shutil

MAX_FILE_BYTES = 500 * 1024 * 1024


class LocalBlobs:
    def __init__(self, root):
        self.root = root

    def _p(self, key):
        p = os.path.realpath(os.path.join(self.root, key))
        if not p.startswith(os.path.realpath(self.root) + os.sep):
            raise ValueError("key escapes the root")
        return p

    def list(self, prefix):
        out = []
        base = self._p(prefix.rstrip("/") + "/x")[:-2]
        if os.path.isdir(base):
            for r, _, files in os.walk(base):
                for f in files:
                    p = os.path.join(r, f)
                    st = os.stat(p)
                    out.append({"key": os.path.relpath(p, self.root).replace(os.sep, "/"),
                                "size": st.st_size, "updated": st.st_mtime})
        return sorted(out, key=lambda b: b["key"])

    def download(self, key, dest):
        shutil.copyfile(self._p(key), dest)

    def upload(self, src, key, content_type=None):
        p = self._p(key)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        shutil.copyfile(src, p)

    def exists(self, key):
        return os.path.exists(self._p(key))

    def signed_resumable(self, key, content_type, max_bytes=MAX_FILE_BYTES, ttl_s=3600):
        return {"method": "POST", "url": f"local://{key}",
                "headers": resumable_headers(content_type, max_bytes)}

    def signed_get(self, key, ttl_s=600, filename=None):
        return f"local://{key}"


def resumable_headers(content_type, max_bytes):
    """Headers the browser sends with the POST that opens a resumable upload; they are
    signed into the URL, so the size cap and type cannot be changed by the client."""
    return {"x-goog-resumable": "start", "content-type": content_type,
            "x-goog-content-length-range": f"0,{max_bytes}"}


class GcsBlobs:
    def __init__(self, bucket=None):
        self.bucket_name = bucket or os.environ["SPRINT_BUCKET"]
        self._bucket = None
        self._creds = None

    def _b(self):
        if self._bucket is None:
            from google.cloud import storage
            self._bucket = storage.Client().bucket(self.bucket_name)
        return self._bucket

    def _signing(self):
        import google.auth
        import google.auth.transport.requests
        if self._creds is None:
            self._creds, _ = google.auth.default(
                scopes=["https://www.googleapis.com/auth/cloud-platform"])
        if not self._creds.valid:
            self._creds.refresh(google.auth.transport.requests.Request())
        return {"service_account_email": self._creds.service_account_email,
                "access_token": self._creds.token}

    def list(self, prefix):
        return [{"key": b.name, "size": b.size, "updated": b.updated.timestamp()}
                for b in self._b().list_blobs(prefix=prefix)]

    def download(self, key, dest):
        self._b().blob(key).download_to_filename(dest)

    def upload(self, src, key, content_type=None):
        self._b().blob(key).upload_from_filename(src, content_type=content_type)

    def exists(self, key):
        return self._b().blob(key).exists()

    def signed_resumable(self, key, content_type, max_bytes=MAX_FILE_BYTES, ttl_s=3600):
        headers = resumable_headers(content_type, max_bytes)
        url = self._b().blob(key).generate_signed_url(
            version="v4", method="POST", expiration=dt.timedelta(seconds=ttl_s),
            content_type=content_type, virtual_hosted_style=True,
            headers={k: v for k, v in headers.items() if k != "content-type"},
            **self._signing())
        return {"method": "POST", "url": url, "headers": headers}

    def signed_get(self, key, ttl_s=600, filename=None):
        disp = f'attachment; filename="{filename}"' if filename else None
        return self._b().blob(key).generate_signed_url(
            version="v4", method="GET", expiration=dt.timedelta(seconds=ttl_s),
            response_disposition=disp, virtual_hosted_style=True, **self._signing())


def from_env():
    if os.environ.get("SPRINT_DIR"):
        return LocalBlobs(os.environ["SPRINT_DIR"])
    return GcsBlobs()
