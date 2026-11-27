"""Client for the hosted app's operator API (hotato.cloud.admin). HOSTED_APP_URL plus the
admin token (Secret Manager hosted-admin-token); never logged."""
import json
import urllib.request


class HostedAdmin:
    def __init__(self, base_url, token, opener=None):
        self.base = base_url.rstrip("/")
        self.token = token
        self.open = opener or urllib.request.urlopen

    def _call(self, method, path, body=None):
        req = urllib.request.Request(
            self.base + "/api/admin/v1" + path, method=method,
            data=None if body is None else json.dumps(body).encode(),
            headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json",
                     "User-Agent": "hotato-billing"})
        with self.open(req, timeout=20) as r:
            return json.loads(r.read())

    def provision(self, body):
        return self._call("POST", "/tenants", body)

    def set_status(self, external_id, body):
        return self._call("POST", f"/tenants/{external_id}/status", body)

    def tenants(self):
        return self._call("GET", "/tenants")["tenants"]
