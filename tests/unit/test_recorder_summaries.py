"""Readable names, previews and redaction for recorded requests (agentfixture.recorder.summaries)."""

from agentfixture.recorder import agent_url, summaries
from agentfixture.recorder.httpproxy import error_detail
from agentfixture.recorder.summaries import Request, Response

AUTH = ("Authorization", "AWS4-HMAC-SHA256 Credential=ae_fake_k/20260105/us-east-1/{svc}/aws4_request, "
        "SignedHeaders=host, Signature=abc123")


def req(method, target, *headers, body=b"", size=None):
    return Request(method, target, list(headers), body, len(body) if size is None else size)


def signed(svc, method, target, *headers, body=b"", size=None):
    return req(method, target, (AUTH[0], AUTH[1].format(svc=svc)), *headers, body=body, size=size)


def op(s):
    return (s.service, s.operation, s.mutating)


def test_aws_json_and_query_protocols():
    s = summaries.aws(signed("dynamodb", "POST", "/", ("X-Amz-Target", "DynamoDB_20120810.PutItem"),
                             body=b'{"TableName": "orders", "Item": {"id": {"S": "1"}}}'), None)
    assert op(s) == ("dynamodb", "PutItem", True) and s.params["TableName"] == "orders"
    s = summaries.aws(req("POST", "/", ("X-Amz-Target", "DynamoDB_20120810.GetItem"), body=b"{not json"), None)
    assert op(s) == ("dynamodb", "GetItem", False) and s.params == {}  # service from the target when unsigned
    s = summaries.aws(signed("dynamodb", "POST", "/", ("X-Amz-Target", "DynamoDB_20120810.Query"),
                             body=b'{"TableName": "or', size=10_000_000), None)
    assert s.params == {}  # a truncated body isn't parsed
    s = summaries.aws(signed("sqs", "POST", "/", ("Content-Type", "application/x-www-form-urlencoded; charset=utf-8"),
                             body=b"Action=CreateQueue&QueueName=jobs&Version=2012-11-05"), None)
    assert op(s) == ("sqs", "CreateQueue", True) and s.params == {"QueueName": "jobs"}
    s = summaries.aws(signed("ec2", "GET", "/?Action=DescribeVpcs&Version=2016-11-15"), None)
    assert op(s) == ("ec2", "DescribeVpcs", False)
    s = summaries.aws(signed("lambda", "GET", "/2015-03-31/functions/"), None)
    assert op(s) == ("lambda", "GET /2015-03-31/functions/", False)
    assert summaries.aws(req("POST", "/moto-api/reset"), None) is None
    assert summaries.aws(req("GET", "/_localstack/health"), None) is None
    long = summaries.aws(signed("sqs", "POST", "/", ("Content-Type", "application/x-www-form-urlencoded"),
                                body=b"Action=SendMessage&MessageBody=" + b"x" * 500), None)
    assert long.params["MessageBody"].endswith("…") and len(long.params["MessageBody"]) == 200
    many = summaries.aws(signed("dynamodb", "POST", "/", ("X-Amz-Target", "DynamoDB_20120810.BatchWriteItem"),
                                body=b'{"a": [' + b",".join(b"1" for _ in range(60)) + b'], "b": {"c": {"d": {"e": {"f": {}}}}}}'),
                         None)
    assert many.params["a"] == "<60 items>" and many.params["b"]["c"]["d"]["e"]["f"] == "<0 fields>"


def test_s3_rest_operations():
    def s3(method, target, *headers, host="127.0.0.1:4566"):
        s = summaries.aws(signed("s3", method, target, ("Host", host), *headers), None)
        return s.operation, s.params

    assert s3("GET", "/") == ("ListBuckets", {})
    assert s3("POST", "/")[0] == "POST /"
    assert s3("PUT", "/invoices") == ("CreateBucket", {"Bucket": "invoices"})
    assert s3("DELETE", "/invoices")[0] == "DeleteBucket"
    assert s3("HEAD", "/invoices")[0] == "HeadBucket"
    assert s3("PATCH", "/invoices")[0] == "PATCH /"
    assert s3("GET", "/invoices?list-type=2&prefix=a")[0] == "ListObjectsV2"
    assert s3("GET", "/invoices")[0] == "ListObjects"
    assert s3("GET", "/invoices?uploads")[0] == "ListMultipartUploads"
    assert s3("POST", "/invoices?delete")[0] == "DeleteObjects"
    assert s3("GET", "/invoices?versions")[0] == "ListObjectVersions"
    assert s3("PUT", "/invoices?acl")[0] == "PutBucketAcl"
    assert s3("GET", "/invoices?policy")[0] == "GetBucketPolicy"
    assert s3("DELETE", "/invoices?publicAccessBlock")[0] == "DeletePublicAccessBlock"
    assert s3("PUT", "/invoices/a/b%20c.txt") == ("PutObject", {"Bucket": "invoices", "Key": "a/b c.txt"})
    assert s3("PUT", "/invoices/k", ("x-amz-copy-source", "/other/k"))[0] == "CopyObject"
    assert s3("GET", "/invoices/k")[0] == "GetObject"
    assert s3("HEAD", "/invoices/k")[0] == "HeadObject"
    assert s3("DELETE", "/invoices/k")[0] == "DeleteObject"
    assert s3("POST", "/invoices/k")[0] == "PostObject"
    assert s3("OPTIONS", "/invoices/k")[0] == "OPTIONS object"
    assert s3("POST", "/invoices/k?uploads")[0] == "CreateMultipartUpload"
    assert s3("PUT", "/invoices/k?partNumber=1&uploadId=u")[0] == "UploadPart"
    assert s3("PUT", "/invoices/k?partNumber=1&uploadId=u", ("x-amz-copy-source", "/o/k"))[0] == "UploadPartCopy"
    assert s3("POST", "/invoices/k?uploadId=u")[0] == "CompleteMultipartUpload"
    assert s3("DELETE", "/invoices/k?uploadId=u")[0] == "AbortMultipartUpload"
    assert s3("GET", "/invoices/k?uploadId=u")[0] == "ListParts"
    assert s3("HEAD", "/invoices/k?uploadId=u")[0] == "HEAD object"
    assert s3("PUT", "/invoices/k?tagging")[0] == "PutObjectTagging"
    # virtual-host style: the bucket is the first label of the host
    assert s3("PUT", "/2026/01.txt", host="invoices.s3.localhost.localstack.cloud:4566") == (
        "PutObject", {"Bucket": "invoices", "Key": "2026/01.txt"})
    assert s3("GET", "/", host="localhost:4566") == ("ListBuckets", {})
    assert s3("GET", "/", host="[::1]")[0] == "ListBuckets"
    assert s3("GET", "/", host="s3.amazonaws.com")[0] == "ListBuckets"
    # presigned URLs carry the credential scope in the query; uploads report their size
    pre = summaries.aws(req("GET", "/invoices/k?X-Amz-Credential=ae_fake%2F20260105%2Fus-east-1%2Fs3%2Faws4_request"
                                   "&X-Amz-Signature=abc"), None)
    assert op(pre) == ("s3", "GetObject", False)
    put = summaries.aws(signed("s3", "PUT", "/b/k", body=b"12345"), None)
    assert put.params["bytes"] == 5 and put.mutating


def test_google_rest_pubsub_and_firestore():
    ps = summaries.google_rest("pubsub")
    assert op(ps(req("PUT", "/v1/projects/p/topics/orders"), None)) == ("pubsub", "topics.create", True)
    assert ps(req("PUT", "/v1/projects/p/topics/orders"), None).params == {"topic": "orders"}
    assert op(ps(req("GET", "/v1/projects/p/topics"), None)) == ("pubsub", "topics.list", False)
    assert op(ps(req("GET", "/v1/projects/p/topics/orders"), None)) == ("pubsub", "topics.get", False)
    assert op(ps(req("POST", "/v1/projects/p/topics/orders:publish"), None)) == ("pubsub", "topics.publish", True)
    assert op(ps(req("POST", "/v1/projects/p/subscriptions/s:pull"), None)) == ("pubsub", "subscriptions.pull", False)
    assert op(ps(req("POST", "/v1/projects/p/subscriptions/s:acknowledge"), None))[1] == "subscriptions.acknowledge"
    assert op(ps(req("DELETE", "/v1/projects/p/subscriptions/s"), None)) == ("pubsub", "subscriptions.delete", True)
    assert op(ps(req("PATCH", "/v1/projects/p/subscriptions/s"), None))[1] == "subscriptions.patch"
    assert op(ps(req("POST", "/v1/projects/p/snapshots"), None))[1] == "snapshots.create"
    assert op(ps(req("POST", "/v1/projects/p/snapshots/x"), None))[1] == "snapshots.post"
    assert op(ps(req("COPY", "/v1/projects/p/snapshots/x"), None))[1] == "snapshots.copy"
    assert op(ps(req("GET", "/v1/projects/p/topics/t/subscriptions"), None))[1] == "subscriptions.list"
    assert op(ps(req("GET", "/healthz"), None)) == ("pubsub", "GET /healthz", False)
    assert op(ps(req("POST", "/v1:batch"), None)) == ("pubsub", ".batch", True)
    fs = summaries.google_rest("firestore")
    docs = "/v1/projects/p/databases/(default)/documents"
    s = fs(req("PATCH", f"{docs}/customers/c1?updateMask.fieldPaths=tier"), None)
    assert op(s) == ("firestore", "documents.patch", True)
    assert s.params == {"database": "(default)", "document": "customers/c1"}
    assert fs(req("GET", f"{docs}/customers"), None).params["collection"] == "customers"
    assert op(fs(req("GET", f"{docs}/customers"), None))[1] == "documents.list"
    assert op(fs(req("GET", f"{docs}/customers/c1"), None))[1] == "documents.get"
    assert op(fs(req("POST", f"{docs}/customers"), None)) == ("firestore", "documents.createDocument", True)
    assert op(fs(req("POST", f"{docs}:runQuery"), None)) == ("firestore", "documents.runQuery", False)
    assert op(fs(req("POST", f"{docs}:commit"), None)) == ("firestore", "documents.commit", True)
    assert op(fs(req("POST", f"{docs}/customers/c1:listCollectionIds"), None))[2] is False
    assert op(fs(req("DELETE", f"{docs}/customers/c1"), None))[1] == "documents.delete"
    assert summaries.grpc("pubsub", "/google.pubsub.v1.Publisher/Publish").operation == "Publish"
    assert summaries.grpc("firestore", "/google.firestore.v1.Firestore/Listen").mutating is False


def test_gcs_json_and_xml_api():
    def g(method, target):
        s = summaries.gcs(req(method, target), None)
        return s.operation, s.params, s.mutating

    assert g("GET", "/storage/v1/b?project=p") == ("buckets.list", {}, False)
    assert g("POST", "/storage/v1/b?project=p")[0] == "buckets.insert"
    assert g("GET", "/storage/v1/b/bk") == ("buckets.get", {"bucket": "bk"}, False)
    assert g("PATCH", "/storage/v1/b/bk")[0] == "buckets.patch"
    assert g("COPY", "/storage/v1/b/bk")[0] == "buckets.copy"
    assert g("GET", "/storage/v1/b/bk/iam")[0] == "buckets.getIamPolicy"
    assert g("PUT", "/storage/v1/b/bk/iam")[0] == "buckets.setIamPolicy"
    assert g("POST", "/storage/v1/b/bk/acl")[0] == "bucketAccessControls.insert"
    assert g("GET", "/storage/v1/b/bk/acl")[0] == "bucketAccessControls.list"
    assert g("DELETE", "/storage/v1/b/bk/acl/allUsers")[0] == "bucketAccessControls.delete"
    assert g("GET", "/storage/v1/b/bk/defaultObjectAcl/allUsers")[0] == "defaultObjectAccessControls.get"
    assert g("GET", "/storage/v1/b/bk/o?prefix=a")[0] == "objects.list"
    assert g("POST", "/storage/v1/b/bk/o")[0] == "objects.insert"
    assert g("GET", "/storage/v1/b/bk/o/a%2Fb.txt?alt=media") == (
        "objects.get", {"bucket": "bk", "object": "a/b.txt", "alt": "media"}, False)
    assert g("DELETE", "/storage/v1/b/bk/o/x")[:1] == ("objects.delete",)
    assert g("PUT", "/storage/v1/b/bk/o/x")[0] == "objects.update"
    assert g("COPY", "/storage/v1/b/bk/o/x")[0] == "objects.copy"
    assert g("POST", "/storage/v1/b/bk/o/x/compose")[0] == "objects.compose"
    assert g("POST", "/storage/v1/b/bk/o/x/copyTo/b/other/o/y")[0] == "objects.copy"
    assert g("POST", "/storage/v1/b/bk/o/x/rewriteTo/b/other/o/y")[0] == "objects.rewrite"
    assert g("GET", "/storage/v1/b/bk/o/x/acl")[0] == "objectAccessControls.list"
    assert g("PATCH", "/storage/v1/b/bk/o/x/acl/allUsers")[0] == "objectAccessControls.patch"
    assert g("POST", "/upload/storage/v1/b/bk/o?uploadType=media&name=n.txt") == (
        "objects.insert", {"bucket": "bk", "object": "n.txt", "uploadType": "media"}, True)
    assert g("GET", "/download/storage/v1/b/bk/o/x?alt=media")[0] == "objects.get"
    assert g("POST", "/batch/storage/v1")[0] == "batch"
    assert g("GET", "/bk/path/to/x") == ("objects.get", {"bucket": "bk", "object": "path/to/x"}, False)
    assert g("PUT", "/bk/x")[0] == "objects.insert"
    assert g("GET", "/bk")[0] == "GET /bk"
    assert g("OPTIONS", "/bk/x")[0] == "OPTIONS"


def test_azure_blob_queue_and_table():
    blob, queue, table = (summaries.azure(s) for s in ("blob", "queue", "table"))
    acct = "/devstoreaccount1"

    def b(method, target, *headers, fn=blob, body=b""):
        s = fn(req(method, acct + target, *headers, body=body), None)
        return s.operation, s.params, s.mutating

    assert b("GET", "/?comp=list") == ("ListContainers", {}, False)
    assert b("GET", "/?restype=service&comp=properties")[0] == "GetBlobServiceProperties"
    assert b("PUT", "/?restype=service&comp=properties")[0] == "SetBlobServiceProperties"
    assert b("GET", "/?restype=service&comp=stats")[0] == "GetBlobServiceStats"
    assert b("POST", "/")[0] == "POST /"
    assert b("PUT", "/c?restype=container") == ("CreateContainer", {"container": "c"}, True)
    assert b("DELETE", "/c?restype=container")[0] == "DeleteContainer"
    assert b("HEAD", "/c?restype=container")[0] == "GetContainerProperties"
    assert b("GET", "/c?restype=container&comp=list&prefix=2026") == (
        "ListBlobs", {"container": "c", "prefix": "2026"}, False)
    assert b("PUT", "/c?restype=container&comp=acl")[0] == "SetContainerAcl"
    assert b("GET", "/c?restype=container&comp=metadata")[0] == "GetContainerMetadata"
    assert b("PUT", "/c?comp=lease&restype=container")[0] == "LeaseContainer"
    assert b("POST", "/c")[0] == "POST container"
    assert b("PUT", "/c/a/b.txt", body=b"hi") == ("PutBlob", {"container": "c", "blob": "a/b.txt", "bytes": 2}, True)
    assert b("PUT", "/c/x", ("x-ms-copy-source", "http://..."))[0] == "CopyBlob"
    assert b("PUT", "/c/x?comp=block&blockid=AA")[0] == "PutBlock"
    assert b("PUT", "/c/x?comp=blocklist")[0] == "PutBlockList"
    assert b("GET", "/c/x?comp=blocklist")[0] == "GetBlockList"
    assert b("PUT", "/c/x?comp=page")[0] == "PutPage"
    assert b("PUT", "/c/x?comp=appendblock")[0] == "AppendBlock"
    assert b("PUT", "/c/x?comp=metadata")[0] == "SetBlobMetadata"
    assert b("GET", "/c/x?comp=tags")[0] == "GetBlobTags"
    assert b("PUT", "/c/x?comp=tier")[0] == "SetBlobTier"
    assert b("PUT", "/c/x?comp=lease")[0] == "LeaseBlob"
    assert b("PUT", "/c/x?comp=snapshot")[0] == "SnapshotBlob"
    assert b("PUT", "/c/x?comp=copy&copyid=1")[0] == "AbortCopyBlob"
    assert b("GET", "/c/x") == ("GetBlob", {"container": "c", "blob": "x"}, False)
    assert b("HEAD", "/c/x")[0] == "GetBlobProperties"
    assert b("DELETE", "/c/x")[0] == "DeleteBlob"
    assert b("POST", "/c/x")[0] == "POST blob"
    # queues
    assert b("GET", "/?comp=list", fn=queue)[0] == "ListQueues"
    assert b("GET", "/?restype=service&comp=properties", fn=queue)[0] == "GetQueueServiceProperties"
    assert b("PUT", "/jobs", fn=queue) == ("CreateQueue", {"queue": "jobs"}, True)
    assert b("DELETE", "/jobs", fn=queue)[0] == "DeleteQueue"
    assert b("GET", "/jobs?comp=metadata", fn=queue)[0] == "GetQueueMetadata"
    assert b("PUT", "/jobs?comp=metadata", fn=queue)[0] == "SetQueueMetadata"
    assert b("GET", "/jobs?comp=acl", fn=queue)[0] == "GetQueueAcl"
    assert b("POST", "/jobs", fn=queue)[0] == "POST queue"
    assert b("POST", "/jobs/messages", fn=queue) == ("PutMessage", {"queue": "jobs"}, True)
    assert b("GET", "/jobs/messages?numofmessages=5", fn=queue) == ("GetMessages", {"queue": "jobs"}, True)
    assert b("GET", "/jobs/messages?peekonly=true", fn=queue) == ("PeekMessages", {"queue": "jobs"}, False)
    assert b("DELETE", "/jobs/messages", fn=queue)[0] == "ClearMessages"
    assert b("HEAD", "/jobs/messages", fn=queue)[0] == "HEAD messages"
    assert b("DELETE", "/jobs/messages/m1?popreceipt=x", fn=queue)[0] == "DeleteMessage"
    assert b("PUT", "/jobs/messages/m1?popreceipt=x", fn=queue)[0] == "UpdateMessage"
    assert b("GET", "/jobs/messages/m1", fn=queue)[0] == "GET message"
    # tables
    assert b("GET", "/Tables", fn=table) == ("QueryTables", {}, False)
    assert b("POST", "/Tables", fn=table, body=b'{"TableName": "people"}') == ("CreateTable", {"table": "people"}, True)
    assert b("DELETE", "/Tables('people')", fn=table) == ("DeleteTable", {"table": "people"}, True)
    assert b("PUT", "/Tables", fn=table)[0] == "PUT Tables"
    assert b("POST", "/people", fn=table) == ("InsertEntity", {"table": "people"}, True)
    assert b("GET", "/people()?$filter=PartitionKey%20eq%20'eu'", fn=table) == (
        "QueryEntities", {"table": "people", "filter": "PartitionKey eq 'eu'"}, False)
    assert b("GET", "/people(PartitionKey='eu',RowKey='it''s')", fn=table) == (
        "GetEntity", {"table": "people", "PartitionKey": "eu", "RowKey": "it's"}, False)
    assert b("MERGE", "/people(PartitionKey='eu',RowKey='1')", fn=table)[0] == "MergeEntity"
    assert b("PUT", "/people(PartitionKey='eu',RowKey='1')", fn=table)[0] == "UpdateEntity"
    assert b("DELETE", "/people(PartitionKey='eu',RowKey='1')", fn=table)[0] == "DeleteEntity"
    assert b("OPTIONS", "/people", fn=table)[0] == "OPTIONS entity"
    assert b("GET", "/people?comp=acl", fn=table)[0] == "GetTableAcl"
    assert b("PUT", "/people?comp=acl", fn=table)[0] == "SetTableAcl"
    assert b("POST", "/$batch", fn=table)[0] == "Batch"
    assert b("GET", "", fn=table)[0] == "GET /"
    # host-style URLs (no account in the path) work too
    assert blob(req("PUT", "/c/x"), None).operation == "PutBlob"


def test_backlot_and_generic():
    from agentfixture.adapters.backlot import SERVICES

    bl = summaries.backlot(SERVICES)
    assert op(bl(req("POST", "/slack/api/chat.postMessage"), None)) == ("slack", "chat.postMessage", True)
    assert op(bl(req("POST", "/slack/api/conversations.history"), None)) == ("slack", "conversations.history", False)
    assert op(bl(req("GET", "/slack/api"), None)) == ("slack", "api", False)
    assert op(bl(req("POST", "/github/repos/acme/api/issues"), None)) == ("github", "POST /repos/acme/api/issues", True)
    assert op(bl(req("GET", "/atlassian/wiki/rest/api/content"), None))[0] == "confluence"
    assert op(bl(req("POST", "/linear/graphql", body=b'{"query": "mutation CreateIssue { x }"}'), None)) == (
        "linear", "CreateIssue", True)
    assert op(bl(req("POST", "/linear/graphql", body=b'{"query": "{ issues { id } }", "operationName": "Q"}'), None)) \
        == ("linear", "Q", False)
    assert op(bl(req("POST", "/fireflies/graphql", body=b"nope"), None)) == ("fireflies", "query", False)
    assert op(bl(req("GET", "/health"), None)) == ("backlot", "GET /health", False)
    s3 = bl(signed("s3", "PUT", "/s3/bucket/key?x=1", body=b"abc"), None)
    assert op(s3) == ("s3", "PutObject", True) and s3.params["Key"] == "key"
    gen = summaries.generic("mailpit")
    assert op(gen(req("DELETE", "/api/v1/messages"), None)) == ("mailpit", "DELETE /api/v1/messages", True)
    assert op(gen(req("GET", "/api/v1/messages?limit=1"), None)) == ("mailpit", "GET /api/v1/messages", False)


def test_redaction_and_previews():
    r = summaries.redact({"password": "p", "Key": "k", "NextToken": "n", "SessionToken": "s", "empty_secret": "",
                          "nested": [{"api_key": "x"}, "Authorization: Bearer abc.def"], 3: "three",
                          "sql": "ALTER ROLE a PASSWORD 'se''cret'", "deep": {"a": 1}})
    assert r["password"] == r["SessionToken"] == r["nested"][0]["api_key"] == "***"
    assert r["Key"] == "k" and r["NextToken"] == "n" and r["empty_secret"] == "" and r[3] == "three"
    assert r["nested"][1] == "Authorization: ***" and r["sql"] == "ALTER ROLE a PASSWORD '***'"
    nest: dict = {}
    cur = nest
    for _ in range(30):
        cur["x"] = {}
        cur = cur["x"]
    assert "***" in str(summaries.redact(nest))  # absurdly deep structures are cut off
    text = summaries.redact_text('{"client_secret": "abc", "name": "x"} user=a&password=b&ok=1')
    assert '"client_secret": "***"' in text and "password=***" in text and "ok=1" in text and '"name": "x"' in text
    q = summaries.redact_query([("prefix", "a"), ("sig", "s"), ("X-Amz-Signature", "s"), ("key", "AIza"),
                                ("tag", "1"), ("tag", "2"), ("tag", "3")])
    assert q == {"prefix": "a", "sig": "***", "X-Amz-Signature": "***", "key": "***", "tag": ["1", "2", "3"]}
    assert summaries.preview(b"", 0) is None
    assert summaries.preview(b"\x00\x01\x02binary", 9) == "<9 bytes>"
    assert summaries.preview(b"\xff\xfe", 2, "application/json") == "<2 bytes, application/json>"
    assert summaries.preview(b"PNG", 3, "image/png") == "<3 bytes, image/png>"
    assert summaries.preview(b'{"a":   1}', 10, "application/json") == '{"a": 1}'
    assert summaries.preview(b"x" * 400, 400, "text/plain").endswith("…")
    assert summaries.preview(b"short", 10_000, "text/plain") == "short…"  # only the start of a big body was kept
    assert summaries.preview(b'{"password": "p"}', 17, "application/json") == '{"password": "***"}'
    r = Request("GET", "/x?a=1", [("Host", "h")])
    assert r.path == "/x" and r.query == [("a", "1")] and r.header("host") == "h" and r.header("nope", "d") == "d"
    assert Request("GET", "/x").query == []
    assert Response(200, [("Content-Type", "x")]).header("content-type") == "x"


def test_error_details_and_agent_url():
    assert error_detail(b"<Error><Code>NoSuchBucket</Code><Message>gone</Message></Error>") == "NoSuchBucket: gone"
    assert error_detail(b'{"__type": "ResourceNotFoundException", "message": "no table"}') == (
        "ResourceNotFoundException: no table")
    assert error_detail(b'{"error": {"code": 404, "message": "Topic not found", "status": "NOT_FOUND"}}') == (
        "404: Topic not found")
    assert error_detail(b'{"odata.error": {"message": {"value": "x"}}}') == ""
    assert error_detail(b'{"error": {"message": {"value": "bad entity"}}}') == "bad entity"
    assert error_detail(b'{"error": "nope"}') == "nope"
    assert error_detail(b"[1, 2]") == ""
    assert error_detail(b"plain text\nmore") == "plain text"
    assert error_detail(b"") == ""

    class P:
        url = "http://127.0.0.1:9"

    assert agent_url("http://127.0.0.1:1/devstoreaccount1", P()) == "http://127.0.0.1:9/devstoreaccount1"  # type: ignore[arg-type]
    assert agent_url("http://127.0.0.1:1", P()) == "http://127.0.0.1:9"  # type: ignore[arg-type]
    assert agent_url("http://127.0.0.1:1", None) == "http://127.0.0.1:1"
