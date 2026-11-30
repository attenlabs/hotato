"""Client for the hosted app's operator API (hotato.cloud.admin). HOSTED_APP_URL plus the
admin token (Secret Manager hosted-admin-token); never logged."""
import json
import urllib.parse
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
        """Create (or update) the tenant for a subscription; optional "plan"."""
        return self._call("POST", "/tenants", body)

    def set_status(self, external_id, body):
        """{"status", "period_start", "period_end", optional "plan"}."""
        return self._call("POST", f"/tenants/{_seg(external_id)}/status", body)

    def set_org_plan(self, org_id, body):
        """Upgrade an existing self-serve organisation in place:
        {"plan", "external_id", "customer_id"}."""
        return self._call("POST", f"/orgs/{_seg(org_id)}/plan", body)

    def tenants(self):
        return self._call("GET", "/tenants")["tenants"]


def _seg(value):
    """One URL path segment: an id never adds a path or a query."""
    return urllib.parse.quote(str(value), safe="")
