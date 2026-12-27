"""Readable names for recorded requests, and redaction.

A summarizer takes the request (and the response, when there is one) and returns a ``Summary``: which service,
which operation, whether it changed anything, and a few parameters. Built in:

* ``aws``: ``X-Amz-Target`` (JSON protocols), ``Action=`` (query protocols) or, for S3, the method, bucket, key
  and sub-resource (``?acl``, ``?uploads``...). The service comes from the SigV4 credential scope.
* ``gcs``: the Cloud Storage JSON API (``/storage/v1``, ``/upload``, ``/download``) and path-style XML requests.
* ``google_rest``: Pub/Sub, Firestore and Datastore REST (``/v1/projects/...``), including custom verbs (``:publish``).
* ``spanner``: Spanner REST, with the SQL of ``executeSql`` (DML counts as a change).
* ``grpc``: a gRPC method path (``/google.pubsub.v1.Publisher/Publish``), for HTTP/2 connections.
* ``azure``: Blob, Queue and Table storage operations from the method, path, ``comp=`` and ``restype=``.
* ``cosmos``: Cosmos DB's REST API (``CreateItem``, ``QueryItems``...).
* ``backlot``: the SaaS APIs Backlot serves (Slack methods, GraphQL operations, REST paths, S3).
* ``generic``: ``METHOD /path``.

Standard library only.
"""

from __future__ import annotations

import ipaddress
import json
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Optional
from urllib.parse import parse_qsl, unquote

# -- redaction ---------------------------------------------------------------------------------------------------

REDACTED = "***"
# Parameter, field and header names whose values are never logged.
SENSITIVE = re.compile(r"pass(word|wd)?|secret|(?<!next)(?<!next_)(?<!page)(?<!page_)(?<!continuation)token|"
                       r"sig(nature)?$|^sig$|credential|authori[sz]ation|api[-_]?key|access[-_]?key|account[-_]?key|"
                       r"private[-_]?key|cookie", re.I)
# Query parameters that are secrets in some APIs (``?key=`` API keys, OAuth ``?code=``) but not as body fields.
QUERY_SENSITIVE = {"key", "code", "sig", "access_token", "id_token"}
_SECRET_VALUE = re.compile(r"(AWS4-HMAC-SHA256\s+Credential=\S+|Bearer\s+\S+|SharedKey\s+\S+|Basic\s+\S+)", re.I)
_JSON_SECRET = re.compile(r'("[^"]*(?:pass(?:word|wd)?|secret|token|signature|credential|api_?key|private_?key)'
                          r'[^"]*"\s*:\s*)"(?:[^"\\]|\\.)*"', re.I)
_FORM_SECRET = re.compile(r"((?:^|[&?\s])[^=&?\s\"']*(?:pass(?:word|wd)?|secret|token|signature|credential|api_?key)"
                          r"[^=&\s\"']*=)[^&\s\"'<]*", re.I)
_SQL_SECRET = re.compile(r"(\bpassword\s+)('(?:[^']|'')*'|\S+)", re.I)


def sensitive(name: str) -> bool:
    return bool(SENSITIVE.search(name))


def redact(value: Any, depth: int = 0) -> Any:
    """``value`` with every sensitive-looking key's value replaced by ``***`` (dicts, lists and strings, nested)."""
    if depth > 20:
        return REDACTED
    if isinstance(value, dict):
        return {k: (REDACTED if isinstance(k, str) and sensitive(k) and v not in (None, "")
                    else redact(v, depth + 1)) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact(v, depth + 1) for v in value]
    if isinstance(value, str):
        return redact_text(value)
    return value


def redact_text(text: str) -> str:
    """Secrets in free text: auth header values, JSON fields, form fields and SQL ``PASSWORD '...'``."""
    text = _SECRET_VALUE.sub(REDACTED, text)
    text = _JSON_SECRET.sub(lambda m: m.group(1) + '"' + REDACTED + '"', text)
    text = _FORM_SECRET.sub(lambda m: m.group(1) + REDACTED, text)
    return _SQL_SECRET.sub(lambda m: m.group(1) + "'" + REDACTED + "'", text)


def redact_query(pairs: list[tuple[str, str]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in pairs:
        v = REDACTED if sensitive(k) or k.lower() in QUERY_SENSITIVE else v
        if k in out:
            out[k] = (out[k] if isinstance(out[k], list) else [out[k]]) + [v]
        else:
            out[k] = v
    return out


PREVIEW = 300
_TEXTUAL = ("json", "xml", "text", "x-www-form-urlencoded", "javascript", "graphql")


def preview(body: bytes, total: int, content_type: str = "", limit: int = PREVIEW) -> str | None:
    """A short, redacted look at a body: text if it looks like text, else ``<N bytes>``; None when empty."""
    if not total:
        return None
    ctype = content_type.lower()
    text = None
    if not ctype or any(t in ctype for t in _TEXTUAL):
        try:
            text = body[: limit * 4].decode("utf-8")
        except UnicodeDecodeError:
            text = None
        if text is not None and not ctype and any(ord(c) < 9 for c in text[:200]):
            text = None
    if text is None:
        return f"<{total} bytes{', ' + ctype if ctype else ''}>"
    text = redact_text(" ".join(text.split()))
    return text if len(text) <= limit and total <= len(body) else text[: limit - 1] + "…"


# -- what summarizers see ------------------------------------------------------------------------------------------

@dataclass
class Request:
    """One request as the proxy saw it. ``body`` holds at most the first ``MAX_BODY`` bytes; ``body_size`` is the
    full size."""

    method: str
    target: str
    headers: list[tuple[str, str]] = field(default_factory=list)
    body: bytes = b""
    body_size: int = 0

    @property
    def path(self) -> str:
        return self.target.split("?", 1)[0]

    @property
    def query(self) -> list[tuple[str, str]]:
        return parse_qsl(self.target.split("?", 1)[1], keep_blank_values=True) if "?" in self.target else []

    def header(self, name: str, default: str = "") -> str:
        name = name.lower()
        return next((v for k, v in self.headers if k.lower() == name), default)


@dataclass
class Response:
    status: int
    headers: list[tuple[str, str]] = field(default_factory=list)
    body: bytes = b""
    body_size: int = 0

    def header(self, name: str, default: str = "") -> str:
        name = name.lower()
        return next((v for k, v in self.headers if k.lower() == name), default)


@dataclass
class Summary:
    service: str
    operation: str
    mutating: bool = False
    params: dict[str, Any] = field(default_factory=dict)


Summarizer = Callable[[Request, Optional[Response]], Optional[Summary]]
READ_METHODS = ("GET", "HEAD", "OPTIONS")


def _q(req: Request) -> dict[str, str]:
    return dict(req.query)


def generic(service: str) -> Summarizer:
    """``METHOD /path``; anything but GET, HEAD and OPTIONS counts as a change."""
    def summarize(req: Request, resp: Response | None) -> Summary:
        return Summary(service, f"{req.method} {req.path}", req.method not in READ_METHODS)

    return summarize


# -- AWS -----------------------------------------------------------------------------------------------------------

# Operations starting with these verbs only read (the same rule as the AWS adapter's tools).
AWS_READ_VERBS = ("Get", "List", "Describe", "Head", "Query", "Scan", "BatchGet", "Select", "Search", "Lookup",
                  "Simulate", "Validate", "Estimate", "Preview", "Check", "Count", "Filter", "Test", "Detect",
                  "Decrypt", "Encrypt", "Verify", "Receive", "GET ", "HEAD ", "OPTIONS ")
_CREDENTIAL = re.compile(r"Credential=([^/,\s]+)/(\d{8})/([^/]+)/([^/]+)/aws4_request")
_S3_SUB = {  # sub-resource -> the noun in Get/Put/Delete<noun>
    "acl": "BucketAcl", "policy": "BucketPolicy", "tagging": "BucketTagging", "versioning": "BucketVersioning",
    "cors": "BucketCors", "lifecycle": "BucketLifecycleConfiguration", "website": "BucketWebsite",
    "encryption": "BucketEncryption", "publicAccessBlock": "PublicAccessBlock", "location": "BucketLocation",
    "notification": "BucketNotificationConfiguration", "logging": "BucketLogging", "replication": "BucketReplication",
    "ownershipControls": "BucketOwnershipControls", "object-lock": "ObjectLockConfiguration",
    "accelerate": "BucketAccelerateConfiguration", "requestPayment": "BucketRequestPayment",
    "policyStatus": "BucketPolicyStatus",
}
_S3_OBJECT_SUB = {"acl": "ObjectAcl", "tagging": "ObjectTagging", "retention": "ObjectRetention",
                  "legal-hold": "ObjectLegalHold", "attributes": "ObjectAttributes"}


def aws_mutating(operation: str) -> bool:
    return not operation.startswith(AWS_READ_VERBS)


def _is_ip_or_localhost(host: str) -> bool:
    host = host.rsplit(":", 1)[0] if host.count(":") == 1 else host
    host = host.strip("[]")
    if host in ("localhost", "") or host.endswith(".internal"):
        return True
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def s3_operation(method: str, path: str, query: dict[str, str], headers: Callable[[str], str],
                 host: str = "") -> tuple[str, dict[str, Any]]:
    """S3's REST API: the operation name and bucket/key for a method and path (path or virtual-host style)."""
    parts = path.lstrip("/").split("/", 1)
    bucket, key = (unquote(parts[0]), unquote(parts[1]) if len(parts) > 1 else "")
    hostname = host.rsplit(":", 1)[0] if host.count(":") == 1 else host
    if hostname and not _is_ip_or_localhost(host) and "." in hostname and not hostname.startswith("s3."):
        bucket, key = hostname.split(".", 1)[0], unquote(path.lstrip("/"))  # virtual-host style: bucket.<host>
    params: dict[str, Any] = {k: v for k, v in (("Bucket", bucket), ("Key", key)) if v}
    verb = {"GET": "Get", "PUT": "Put", "DELETE": "Delete", "HEAD": "Head", "POST": "Post"}.get(method, method)
    if not bucket:
        return ("ListBuckets" if method == "GET" else f"{method} /"), params
    if not key:
        if "uploads" in query:
            return "ListMultipartUploads", params
        if "delete" in query and method == "POST":
            return "DeleteObjects", params
        if "versions" in query:
            return "ListObjectVersions", params
        for sub, noun in _S3_SUB.items():
            if sub in query and verb in ("Get", "Put", "Delete"):
                return verb + noun, params
        if method == "GET":
            return ("ListObjectsV2" if query.get("list-type") == "2" else "ListObjects"), params
        return {"PUT": "CreateBucket", "DELETE": "DeleteBucket", "HEAD": "HeadBucket"}.get(method, f"{method} /"), params
    if "uploadId" in query:
        name = {"PUT": "UploadPart", "POST": "CompleteMultipartUpload", "DELETE": "AbortMultipartUpload",
                "GET": "ListParts"}.get(method, f"{method} object")
        if name == "UploadPart" and headers("x-amz-copy-source"):
            name = "UploadPartCopy"
        return name, params
    if "uploads" in query and method == "POST":
        return "CreateMultipartUpload", params
    for sub, noun in _S3_OBJECT_SUB.items():
        if sub in query and verb in ("Get", "Put", "Delete"):
            return verb + noun, params
    if method == "PUT":
        return ("CopyObject" if headers("x-amz-copy-source") else "PutObject"), params
    return {"GET": "GetObject", "HEAD": "HeadObject", "DELETE": "DeleteObject",
            "POST": "PostObject"}.get(method, f"{method} object"), params


def aws(req: Request, resp: Response | None) -> Summary | None:
    """Service and operation of a request to an AWS-compatible endpoint (Moto, LocalStack, Backlot's S3)."""
    if req.path.startswith("/moto-api") or req.path.startswith("/_localstack"):
        return None
    query = _q(req)
    m = _CREDENTIAL.search(req.header("authorization")) or _CREDENTIAL.search(
        "Credential=" + unquote(query.get("X-Amz-Credential", "")))
    service = m.group(4) if m else ""
    target = req.header("x-amz-target")
    params: dict[str, Any] = {}
    if target:
        op = target.rsplit(".", 1)[-1]
        if not service:
            service = target.split("_", 1)[0].split(".", 1)[0].lower()
        try:
            body = json.loads(req.body or b"{}") if len(req.body) == req.body_size else {}
            params = body if isinstance(body, dict) else {}
        except ValueError:
            params = {}
    else:
        form: dict[str, str] = {}
        if "x-www-form-urlencoded" in req.header("content-type") and len(req.body) == req.body_size:
            form = dict(parse_qsl(req.body.decode("utf-8", "replace"), keep_blank_values=True))
        action = form.pop("Action", None) or query.get("Action")
        if action:
            op = action
            form.pop("Version", None)
            params = form
        elif service in ("s3", "") and not (service == "" and req.path.startswith("/2015-03-31")):
            op, params = s3_operation(req.method, req.path, query, req.header, req.header("host"))
            service = service or "s3"
            if req.body_size:
                params["bytes"] = req.body_size
        else:
            op = f"{req.method} {req.path}"
    return Summary(service or "aws", op, aws_mutating(op), _small(params))


def _small(params: dict[str, Any], limit: int = 200) -> dict[str, Any]:
    """Parameters trimmed for the log: long strings shortened, big collections summarised."""
    def trim(v: Any, depth: int = 0) -> Any:
        if isinstance(v, str):
            return v if len(v) <= limit else v[: limit - 1] + "…"
        if isinstance(v, dict):
            if depth > 4 or len(v) > 50:
                return f"<{len(v)} fields>"
            return {k: trim(x, depth + 1) for k, x in v.items()}
        if isinstance(v, list):
            if depth > 4 or len(v) > 50:
                return f"<{len(v)} items>"
            return [trim(x, depth + 1) for x in v]
        return v

    return trim(params)


# -- Google Cloud ----------------------------------------------------------------------------------------------------

# Google API verbs that only read (custom verbs like ``:runQuery`` and gRPC methods like ``GetDocument``).
# Spanner's session housekeeping changes no data, and neither does ``ExecuteSql`` on its own: a DML statement
# runs in a read-write transaction that only takes effect with ``Commit``, which is mutating.
GOOGLE_READ = ("get", "list", "batchGet", "run", "listen", "pull", "streamingPull", "partition", "test", "begin",
               "rollback", "search", "lookup", "query", "aggregate", "download", "read", "streamingRead",
               "sampleRowKeys", "pingAndWarm", "executeSql", "executeStreamingSql", "createSession",
               "batchCreateSessions", "deleteSession")
GOOGLE_WRITE = ("readModifyWriteRow",)  # starts with "read" but changes the row


def google_mutating(verb: str) -> bool:
    v = verb[:1].lower() + verb[1:]
    return v.startswith(GOOGLE_WRITE) or not v.startswith(GOOGLE_READ)


def _singular(word: str) -> str:
    return word[:-1] if word.endswith("s") else word


def google_rest(service: str) -> Summarizer:
    """Pub/Sub and Firestore REST: ``topics.publish``, ``subscriptions.pull``, ``documents.runQuery``..."""
    def summarize(req: Request, resp: Response | None) -> Summary:
        segs = [unquote(s) for s in req.path.strip("/").split("/") if s]
        verb = ""
        if segs and ":" in segs[-1]:
            segs[-1], verb = segs[-1].split(":", 1)
            if not segs[-1]:
                segs.pop()
        if not segs or not re.fullmatch(r"v\d+\w*", segs[0]):
            return Summary(service, f"{req.method} {req.path}", req.method not in READ_METHODS)
        names = segs[1:]
        params: dict[str, Any] = {}
        if "documents" in names:  # Firestore: everything after "documents" is a document or collection path
            i = names.index("documents")
            rest = names[i + 1:]
            for c, v in zip(names[:i:2], names[1:i:2], strict=False):
                if c != "projects":
                    params[_singular(c)] = v
            collection, has_id = "documents", bool(rest) and len(rest) % 2 == 0
            if rest:
                params["document" if has_id else "collection"] = "/".join(rest)
        else:
            pairs = [(names[i], names[i + 1] if i + 1 < len(names) else None) for i in range(0, len(names), 2)]
            for c, v in pairs:
                if v is not None and c != "projects":
                    params[_singular(c)] = v
            collection, has_id = pairs[-1][0] if pairs else "", bool(pairs) and pairs[-1][1] is not None
        if not verb:
            if req.method == "GET":
                verb = "get" if has_id else "list"
            elif req.method == "POST":
                verb = "createDocument" if collection == "documents" and not has_id else (
                    "post" if has_id else "create")
            else:
                verb = {"PUT": "create", "PATCH": "patch", "DELETE": "delete"}.get(req.method, req.method.lower())
        return Summary(service, f"{collection}.{verb}", google_mutating(verb) and req.method != "GET", params)

    return summarize


_DML = re.compile(r"^\s*(?:@\{[^}]*\}\s*)?(INSERT|UPDATE|DELETE)\b", re.I)


def spanner(req: Request, resp: Response | None) -> Summary:
    """Spanner REST: ``sessions.executeSql``, ``sessions.commit``, ``databases.create``... A SQL statement is
    kept in ``params``; ``executeSql`` counts as a change when the statement is DML."""
    s = google_rest("spanner")(req, resp)
    s.params.pop("session", None)  # session ids are noise
    if s.operation in ("sessions.executeSql", "sessions.executeStreamingSql"):
        sql = _json_field(req, "sql")
        if isinstance(sql, str):
            s.params["sql"] = sql if len(sql) <= 200 else sql[:199] + "…"
            s.mutating = bool(_DML.match(sql))
    return s


def gcs(req: Request, resp: Response | None) -> Summary:
    """Cloud Storage: ``buckets.insert``, ``objects.get``... from the JSON API, or path-style XML requests."""
    path, method, query = req.path, req.method, _q(req)
    mutating = method not in READ_METHODS
    m = re.match(r"^/(?:(upload|download)/)?storage/v1/b(?:/([^/]+)(?:/(o|acl|defaultObjectAcl|iam)(?:/(.+))?)?)?/?$",
                 path)
    if path.startswith("/batch/"):
        return Summary("gcs", "batch", True)
    if m is None:
        parts = path.lstrip("/").split("/", 1)
        params = {k: unquote(v) for k, v in zip(("bucket", "object"), parts, strict=False) if v}
        op = {"GET": "objects.get", "HEAD": "objects.get", "PUT": "objects.insert", "DELETE": "objects.delete",
              "POST": "objects.insert"}.get(method, method)
        return Summary("gcs", op if "object" in params else f"{method} {path}", mutating, params)
    kind, bucket, sub, rest = m.groups()
    params = {"bucket": unquote(bucket)} if bucket else {}
    if kind == "upload":
        if "name" in query:
            params["object"] = query["name"]
        return Summary("gcs", "objects.insert", True, {**params, "uploadType": query.get("uploadType", "")})
    if not bucket:
        return Summary("gcs", "buckets.list" if method == "GET" else "buckets.insert", mutating, params)
    if sub is None:
        op = {"GET": "buckets.get", "PATCH": "buckets.patch", "PUT": "buckets.update", "DELETE": "buckets.delete"}
        return Summary("gcs", op.get(method, f"buckets.{method.lower()}"), mutating, params)
    if sub in ("acl", "defaultObjectAcl", "iam"):
        noun = {"acl": "bucketAccessControls", "defaultObjectAcl": "defaultObjectAccessControls", "iam": "buckets"}[sub]
        verb = {"GET": "list" if not rest else "get", "POST": "insert", "PUT": "update", "PATCH": "patch",
                "DELETE": "delete"}.get(method, method.lower())
        if sub == "iam":
            verb = {"GET": "getIamPolicy", "PUT": "setIamPolicy"}.get(method, verb)
        return Summary("gcs", f"{noun}.{verb}", mutating, params)
    if not rest:
        return Summary("gcs", "objects.list" if method == "GET" else "objects.insert", mutating, params)
    obj, _, tail = rest.partition("/")
    params["object"] = unquote(obj)
    if kind == "download":
        return Summary("gcs", "objects.get", False, {**params, "alt": "media"})
    if tail.startswith(("copyTo/", "rewriteTo/")):
        return Summary("gcs", "objects." + tail.split("To/", 1)[0], True, params)
    if tail in ("compose", "acl") or tail.startswith("acl/"):
        op = "objects.compose" if tail == "compose" else "objectAccessControls." + (
            {"GET": "list" if tail == "acl" else "get", "POST": "insert", "PUT": "update", "PATCH": "patch",
             "DELETE": "delete"}.get(method, method.lower()))
        return Summary("gcs", op, mutating, params)
    op = {"GET": "objects.get", "HEAD": "objects.get", "PATCH": "objects.patch", "PUT": "objects.update",
          "DELETE": "objects.delete"}.get(method, f"objects.{method.lower()}")
    if query.get("alt") == "media":
        params["alt"] = "media"
    return Summary("gcs", op, mutating, params)


def grpc(service: str, path: str) -> Summary:
    """A gRPC call: ``/google.pubsub.v1.Publisher/Publish`` -> ``Publish`` (the full path is the entry's ``path``)."""
    method = path.rsplit("/", 1)[-1] or path
    return Summary(service, method, google_mutating(method))


# -- Azure Storage ---------------------------------------------------------------------------------------------------

_ENTITY = re.compile(r"^([^/(]+)\((.*)\)$")


def azure(service: str, account: str = "devstoreaccount1") -> Summarizer:
    """Blob, Queue or Table operations: ``PutBlob``, ``ListContainers``, ``PutMessage``, ``InsertEntity``..."""
    def summarize(req: Request, resp: Response | None) -> Summary:
        segs = [unquote(s) for s in req.path.lstrip("/").split("/")]
        if segs and segs[0] == account:  # path-style URLs (Azurite) carry the account first
            segs = segs[1:]
        segs = [s for s in segs if s] if service != "blob" else ([segs[0]] + ["/".join(segs[1:])] if len(segs) > 1
                                                                 else segs)
        segs = [s for s in segs if s]
        q = {k.lower(): v for k, v in req.query}
        comp, restype, m = q.get("comp", ""), q.get("restype", ""), req.method
        op, params = _azure_op(service, m, segs, comp, restype, q, req)
        mutating = m not in READ_METHODS
        if service == "queue" and op == "GetMessages":
            mutating = True  # receiving hides the messages from everyone else
        if op.startswith(("List", "Get", "Query", "Peek")) and op != "GetMessages":
            mutating = False
        return Summary(service, op, mutating, params)

    return summarize


def _azure_op(service: str, m: str, segs: list[str], comp: str, restype: str, q: dict[str, str],
              req: Request) -> tuple[str, dict[str, Any]]:
    cap = comp[:1].upper() + comp[1:]
    if service == "table":
        if not segs:
            return f"{m} /", {}
        if segs[0] == "$batch":
            return "Batch", {}
        hit = _ENTITY.match(segs[0])
        name, keys = (hit.group(1), hit.group(2)) if hit else (segs[0], None)
        if name == "Tables":
            table = (keys or "").strip("'") or _json_field(req, "TableName")
            op = {"GET": "QueryTables", "POST": "CreateTable", "DELETE": "DeleteTable"}.get(m, f"{m} Tables")
            return op, ({"table": table} if table else {})
        params: dict[str, Any] = {"table": name}
        for k, v in re.findall(r"(PartitionKey|RowKey)='((?:[^']|'')*)'", keys or ""):
            params[k] = v.replace("''", "'")
        if "$filter" in q:
            params["filter"] = q["$filter"]
        entity = "RowKey" in params
        op = {"GET": "GetEntity" if entity else "QueryEntities", "POST": "InsertEntity", "PUT": "UpdateEntity",
              "MERGE": "MergeEntity", "PATCH": "MergeEntity", "DELETE": "DeleteEntity"}.get(m, f"{m} entity")
        if comp == "acl":
            op = "GetTableAcl" if m == "GET" else "SetTableAcl"
        return op, params
    if not segs:
        if comp == "list":
            return ("ListContainers" if service == "blob" else "ListQueues"), {}
        if restype == "service" and comp in ("properties", "stats"):
            return ("Set" if m == "PUT" else "Get") + ("BlobService" if service == "blob" else "QueueService") + (
                cap if comp == "stats" else "Properties"), {}
        return f"{m} /", {}
    if service == "queue":
        params = {"queue": segs[0]}
        if len(segs) == 1:
            if comp == "metadata":
                return ("SetQueueMetadata" if m == "PUT" else "GetQueueMetadata"), params
            if comp == "acl":
                return ("SetQueueAcl" if m == "PUT" else "GetQueueAcl"), params
            return {"PUT": "CreateQueue", "DELETE": "DeleteQueue"}.get(m, f"{m} queue"), params
        if len(segs) == 2:
            if m == "GET":
                return ("PeekMessages" if q.get("peekonly") == "true" else "GetMessages"), params
            return {"POST": "PutMessage", "DELETE": "ClearMessages"}.get(m, f"{m} messages"), params
        return {"DELETE": "DeleteMessage", "PUT": "UpdateMessage"}.get(m, f"{m} message"), params
    params = {"container": segs[0]}
    if len(segs) == 1:
        if restype == "container" and comp == "list":
            return "ListBlobs", {**params, **({"prefix": q["prefix"]} if q.get("prefix") else {})}
        if comp in ("acl", "metadata"):
            return ("Set" if m == "PUT" else "Get") + "Container" + cap, params
        if comp == "lease":
            return "LeaseContainer", params
        return {"PUT": "CreateContainer", "DELETE": "DeleteContainer", "GET": "GetContainerProperties",
                "HEAD": "GetContainerProperties"}.get(m, f"{m} container"), params
    params["blob"] = segs[1]
    if comp in ("block", "blocklist", "page", "appendblock"):
        name = {"block": "PutBlock", "blocklist": "PutBlockList" if m == "PUT" else "GetBlockList",
                "page": "PutPage", "appendblock": "AppendBlock"}[comp]
        return name, params
    if comp in ("metadata", "properties", "tags", "tier", "lease", "snapshot", "copy"):
        if comp in ("lease", "snapshot"):
            return ("LeaseBlob" if comp == "lease" else "SnapshotBlob"), params
        if comp == "copy":
            return "AbortCopyBlob", params
        if comp == "tier":
            return "SetBlobTier", params
        return ("Set" if m == "PUT" else "Get") + "Blob" + cap, params
    if m == "PUT":
        return ("CopyBlob" if req.header("x-ms-copy-source") else "PutBlob"), {**params, "bytes": req.body_size}
    return {"GET": "GetBlob", "HEAD": "GetBlobProperties", "DELETE": "DeleteBlob"}.get(m, f"{m} blob"), params


def _json_field(req: Request, name: str) -> Any:
    try:
        data = json.loads(req.body) if req.body and len(req.body) == req.body_size else {}
    except ValueError:
        return None
    return data.get(name) if isinstance(data, dict) else None


# -- Azure Cosmos DB --------------------------------------------------------------------------------------------------

_COSMOS_TYPES = {"dbs": "Database", "colls": "Container", "docs": "Item", "pkranges": "PartitionKeyRange",
                 "sprocs": "StoredProcedure", "udfs": "UserDefinedFunction", "triggers": "Trigger", "users": "User",
                 "permissions": "Permission", "offers": "Offer", "attachments": "Attachment",
                 "clientencryptionkeys": "ClientEncryptionKey"}


def cosmos(req: Request, resp: Response | None) -> Summary:
    """Cosmos DB's REST API (NoSQL): ``CreateItem``, ``QueryItems``, ``ReadContainer``, ``CreateDatabase``..."""
    segs = [unquote(s) for s in req.path.strip("/").split("/") if s]
    m = req.method
    if not segs:
        return Summary("cosmos", "GetDatabaseAccount" if m in READ_METHODS else f"{m} /", m not in READ_METHODS)
    params: dict[str, Any] = {k: v for k, v in zip(("database", "container", "id"), segs[1::2], strict=False)}
    noun = _COSMOS_TYPES.get(segs[-1] if len(segs) % 2 else segs[-2], "Resource")
    pk = req.header("x-ms-documentdb-partitionkey")
    if pk:
        params["partition_key"] = pk
    if len(segs) % 2:  # a feed: list, query or create
        if m == "GET":
            return Summary("cosmos", f"List{noun}s", False, params)
        if req.header("x-ms-documentdb-isquery").lower() == "true" or "query+json" in req.header("content-type"):
            q = _json_field(req, "query")
            if isinstance(q, str):
                params["query"] = q if len(q) <= 200 else q[:199] + "…"
            return Summary("cosmos", f"Query{noun}s", False, params)
        upsert = req.header("x-ms-documentdb-is-upsert").lower() == "true"
        return Summary("cosmos", ("Upsert" if upsert else "Create") + noun, True, params)
    verb = {"GET": "Read", "HEAD": "Read", "PUT": "Replace", "PATCH": "Patch", "DELETE": "Delete",
            "POST": "Execute"}.get(m, m)
    return Summary("cosmos", verb + noun, m not in READ_METHODS, params)


# -- Backlot ---------------------------------------------------------------------------------------------------------

_SLACK_READ = re.compile(r"\.(list|history|info|replies|get\w*|members|search\w*|lookup\w*|test|identity|conversations)$")


def backlot(prefixes: dict[str, str]) -> Summarizer:
    """Backlot's APIs, by path prefix (``/slack/api`` -> slack): Slack methods, GraphQL operations, S3, REST."""
    ordered = sorted(prefixes.items(), key=lambda kv: -len(kv[1]))

    def summarize(req: Request, resp: Response | None) -> Summary:
        path = req.path
        service, rest = next(((s, path[len(p):]) for s, p in ordered if path == p or path.startswith(p + "/")),
                             ("backlot", path))
        if service == "s3":
            sub = Request(req.method, rest + (req.target[len(path):]), req.headers, req.body, req.body_size)
            s = aws(sub, resp)
            assert s is not None
            return Summary("s3", s.operation, s.mutating, s.params)
        if service == "slack":
            method = rest.strip("/") or "api"
            return Summary("slack", method, not _SLACK_READ.search(method) and method != "api")
        if service in ("linear", "fireflies") and req.method == "POST":
            name, kind = _graphql(req)
            return Summary(service, name, kind == "mutation")
        mutating = req.method not in READ_METHODS
        return Summary(service, f"{req.method} {rest or '/'}", mutating)

    return summarize


def _graphql(req: Request) -> tuple[str, str]:
    try:
        data = json.loads(req.body or b"{}")
    except ValueError:
        data = {}
    text = str(data.get("query", "")) if isinstance(data, dict) else ""
    m = re.match(r"\s*(query|mutation|subscription)\b\s*(\w*)", text)
    kind = m.group(1) if m else "query"
    name = (data.get("operationName") if isinstance(data, dict) else None) or (m.group(2) if m else "") or kind
    return str(name), kind


__all__ = ["Request", "Response", "Summary", "Summarizer", "aws", "azure", "backlot", "cosmos", "gcs", "generic",
           "google_rest", "grpc", "preview", "redact", "redact_query", "redact_text", "s3_operation", "spanner"]
