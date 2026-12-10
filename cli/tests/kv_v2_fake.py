"""In-memory stand-in for the KV v2 HTTP seam.

`vault_cache._vault_request` is the seam every Vault operation goes through,
so replacing it exercises the real path building, status handling and metadata
semantics without a live OpenBao. The fake mirrors the two behaviours the
forget verb depends on:

- a data-path DELETE is a *soft* delete: the next read is 404, but the version
  and its metadata survive (recoverable through `undelete`);
- a metadata DELETE destroys every version and the metadata itself.

Listings follow KV v2: folders come back with a trailing slash, leaves without
one, and an empty folder is a 404 rather than an empty key list.
"""


class KVv2Fake:
    def __init__(self):
        self.data: dict[str, dict] = {}
        self.meta: dict[str, dict] = {}
        self.versions: dict[str, int] = {}
        self.soft_deleted: set[str] = set()
        self.calls: list[tuple[str, str]] = []

    # -- seam ---------------------------------------------------------------
    def request(self, method: str, path: str, body=None, _allow_retry: bool = True):
        self.calls.append((method, path))
        query = ""
        if "?" in path:
            path, _, query = path.partition("?")
        is_list = "list=true" in query
        parts = path.split("/", 2)
        if len(parts) < 3 or parts[0] != "secret":
            return 404, {"errors": ["unknown path"]}
        _, kind, rest = parts
        if kind == "data":
            return self._data(method, rest, body)
        if kind == "metadata":
            return self._metadata(method, rest, is_list)
        return 404, {"errors": ["unknown mount"]}

    # -- helpers ------------------------------------------------------------
    def _data(self, method: str, rest: str, body):
        if method == "POST":
            payload = (body or {}).get("data", {})
            self.data[rest] = dict(payload)
            self.versions[rest] = self.versions.get(rest, 0) + 1
            self.meta.setdefault(rest, {})
            self.soft_deleted.discard(rest)
            return 200, {"data": {"version": self.versions[rest]}}
        if method == "GET":
            if rest not in self.data or rest in self.soft_deleted:
                return 404, {"errors": ["not found"]}
            return 200, {
                "data": {
                    "data": self.data[rest],
                    "metadata": {"version": self.versions[rest]},
                }
            }
        if method == "DELETE":
            self.soft_deleted.add(rest)
            return 204, {}
        return 405, {"errors": [f"method {method} not allowed"]}

    def _metadata(self, method: str, rest: str, is_list: bool):
        if method == "DELETE":
            self.meta.pop(rest, None)
            self.data.pop(rest, None)
            self.versions.pop(rest, None)
            self.soft_deleted.discard(rest)
            return 204, {}
        if method != "GET":
            return 405, {"errors": [f"method {method} not allowed"]}
        if is_list:
            prefix = f"{rest}/" if rest else ""
            keys: set[str] = set()
            for known in self.meta:
                if not known.startswith(prefix):
                    continue
                remainder = known[len(prefix) :]
                if not remainder:
                    continue
                head, sep, _tail = remainder.partition("/")
                keys.add(f"{head}/" if sep else head)
            if not keys:
                return 404, {"errors": ["no keys"]}
            return 200, {"data": {"keys": sorted(keys)}}
        if rest not in self.meta:
            return 404, {"errors": ["not found"]}
        versions = {
            str(n): {"deletion_time": ""} for n in range(1, self.versions.get(rest, 0) + 1)
        }
        return 200, {"data": {"versions": versions}}
