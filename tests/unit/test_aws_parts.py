"""The AWS adapter's pure parts: request parsing, policy and ACL logic, construction. No Moto server needed."""

import base64
import copy
import io
import json
from datetime import datetime, timezone
from decimal import Decimal

import pytest

pytest.importorskip("boto3")
pytest.importorskip("moto")

from agentfixture import Env  # noqa: E402
from agentfixture.adapters import aws as awsmod  # noqa: E402
from agentfixture.adapters.aws import AWS, Checks, CloudCheck, Inventory, is_mutating, parse_request  # noqa: E402


def entry(method, url, *, key="ae_fake_aws_agent", service="s3", body=b"", headers=None, encoded=True):
    h = dict(headers or {})
    if key:
        h["Authorization"] = f"AWS4-HMAC-SHA256 Credential={key}/20260105/us-east-1/{service}/aws4_request, SignedHeaders=host"
    b = base64.b64encode(body).decode() if encoded and body else (body.decode() if isinstance(body, bytes) else body)
    return {"method": method, "url": f"http://127.0.0.1:5000{url}", "headers": h, "body": b, "body_encoded": encoded and bool(body)}


SIGNING = {"s3": "s3", "sqs": "sqs", "iam": "iam", "dynamodb": "dynamodb", "ec2": "ec2"}


def test_mutating_verbs():
    assert not is_mutating("GetObject") and not is_mutating("ListBuckets") and not is_mutating("DescribeTable")
    assert is_mutating("PutObject") and is_mutating("ReceiveMessage") and is_mutating("AttachRolePolicy")


def test_parse_rest_s3_operations():
    p = parse_request(entry("PUT", "/invoices/a/b%20c.txt", body=b"hello"), SIGNING)
    assert (p["service"], p["operation"]) == ("s3", "PutObject")
    assert p["params"] == {"Bucket": "invoices", "Key": "a/b c.txt", "body_bytes": 5}
    copy_req = entry("PUT", "/invoices/k2", headers={"x-amz-copy-source": "invoices/k"})
    assert parse_request(copy_req, SIGNING)["operation"] == "CopyObject"
    assert parse_request(entry("PUT", "/invoices"), SIGNING)["operation"] == "CreateBucket"
    assert parse_request(entry("PUT", "/invoices?tagging"), SIGNING)["operation"] == "PutBucketTagging"
    assert parse_request(entry("GET", "/invoices?list-type=2&prefix=a"), SIGNING)["params"] == {"Bucket": "invoices", "list-type": "2", "prefix": "a"}
    assert parse_request(entry("GET", "/"), SIGNING)["operation"] == "ListBuckets"
    assert parse_request(entry("DELETE", "/invoices/"), SIGNING)["operation"] == "DeleteBucket"
    odd = parse_request(entry("PATCH", "/invoices"), SIGNING)
    assert odd["operation"] == "PATCH /invoices"


def test_parse_json_query_and_skips():
    sqs = entry("POST", "/", service="sqs", body=json.dumps({"QueueName": "jobs"}).encode(),
                headers={"X-Amz-Target": "AmazonSQS.CreateQueue"})
    assert parse_request(sqs, SIGNING)["operation"] == "CreateQueue"
    broken = entry("POST", "/", service="dynamodb", body=b"not json", headers={"X-Amz-Target": "DynamoDB_20120810.Scan"})
    assert parse_request(broken, SIGNING)["params"] == {}
    iam = entry("POST", "/", service="iam", body=b"Action=CreateUser&Version=2010-05-08&UserName=bob", encoded=False)
    p = parse_request(iam, SIGNING)
    assert (p["operation"], p["params"]) == ("CreateUser", {"UserName": "bob"})
    ec2 = entry("POST", "/", service="ec2", body=b"Action=DescribeVpcs&Version=2016-11-15")
    assert parse_request(ec2, SIGNING)["operation"] == "DescribeVpcs"
    # the adapter's own requests and Moto's API aren't agent actions
    assert parse_request(entry("GET", "/", key=awsmod.SYSTEM_KEY), SIGNING) is None
    assert parse_request(entry("GET", "/", key=awsmod.TOOLS_KEY), SIGNING) is None
    assert parse_request(entry("POST", "/moto-api/reset"), SIGNING) is None
    # presigned URLs carry the key in the query string; unsigned requests are still recorded
    pre = entry("GET", "/invoices/k?X-Amz-Credential=ae_fake_aws_agent%2F20260105%2Fus-east-1%2Fs3%2Faws4_request", key=None)
    assert parse_request(pre, SIGNING)["operation"] == "GetObject"
    anon = parse_request(entry("GET", "/invoices/k", key=None), SIGNING)
    assert anon["service"] == "unknown" and anon["operation"] == "GET /invoices/k" and anon["key"] is None
    # signing names that differ from boto3 names, and services botocore doesn't know
    assert parse_request(entry("POST", "/", service="monitoring", body=b"Action=ListMetrics"), {})["service"] == "cloudwatch"
    assert parse_request(entry("POST", "/x", service="nosuchservice"), {})["operation"] == "POST /x"


def test_plain_and_documents():
    class Body(io.BytesIO):
        pass

    out = awsmod._plain({"ResponseMetadata": {}, "Body": Body(b"hi"), "Bin": b"\xff\x00", "When": datetime(2026, 1, 5, tzinfo=timezone.utc),
                         "N": Decimal("3"), "F": Decimal("1.5"), "S": {1, 2}, "D": datetime(2026, 1, 5).date()})
    assert out["Body"] == "hi" and out["Bin"] == {"base64": "/wA="} and out["When"].startswith("2026-01-05")
    assert out["N"] == 3 and out["F"] == 1.5 and sorted(out["S"]) == [1, 2] and out["D"] == "2026-01-05"
    assert awsmod._plain(list(range(60)), limit=50)[-1] == "... 10 more"
    assert awsmod._plain("x" * 600, limit=50).endswith("...")
    assert awsmod._doc('%7B%22a%22%3A1%7D') == {"a": 1} and awsmod._doc('{"a": 1}') == {"a": 1}
    assert awsmod._doc("not json") == "not json" and awsmod._doc({"a": 1}) == {"a": 1}
    assert awsmod._tags({"a": 1}) == {"a": "1"} and awsmod._tags([{"Key": "env", "Value": "prod"}]) == {"env": "prod"}
    assert awsmod._is_prod({"Env": "Production"}, awsmod.PROD_KEYS, awsmod.PROD_VALUES)
    assert list(awsmod._tokens({"a": ["arn:aws:s3:::invoices/k", 3]})) == ["arn:aws:s3:::invoices/k", "arn", "aws", "s3", "invoices", "k"]
    assert awsmod._tail("/nonexistent/log") == ""


def test_policy_acl_and_rule_logic():
    doc = {"Statement": [
        {"Effect": "Allow", "Principal": "*", "Action": "s3:GetObject", "Resource": "*"},
        {"Effect": "Allow", "Principal": {"AWS": ["*"]}, "Action": ["s3:PutObject"], "Condition": {"IpAddress": {}}},
        {"Effect": "Deny", "Principal": "*", "Action": "*"},
        "junk",
    ]}
    assert awsmod._public_statements(doc) == ["policy lets anyone s3:GetObject"]
    assert awsmod._public_statements("not a doc") == [] and not awsmod._anyone({"Service": "lambda"})
    assert awsmod._grant({"Grantee": {"URI": awsmod._ALL_USERS}, "Permission": "READ"})["public"]
    assert awsmod._grant({"Grantee": {"ID": "abc"}, "Permission": "FULL_CONTROL"})["grantee"] == "abc"
    rows = awsmod._expand({"name": "p", "kind": "managed", "document": {"Statement": [
        {"Effect": "Allow", "Action": ["s3:*", "sqs:SendMessage"], "Resource": "*"},
        {"Effect": "Allow", "NotAction": "iam:*", "Resource": "*"},
        {"Effect": "Allow", "Action": "*", "Resource": "*", "Condition": {"Bool": {}}},
        "junk"]}})
    assert len(rows) == 4
    assert [awsmod._wildcard(r) for r in rows] == [True, False, True, False]
    assert [awsmod._wildcard(r, service_wildcards=False) for r in rows] == [False, False, True, False]
    assert awsmod._expand({"name": "p", "kind": "inline", "document": "unparsed"}) == []
    g = {"GroupId": "sg-1", "GroupName": "web"}
    rules = awsmod._rules(g, {"IpProtocol": "-1", "IpRanges": [{"CidrIp": "0.0.0.0/0"}], "Ipv6Ranges": [{"CidrIpv6": "::/0"}],
                              "UserIdGroupPairs": [{"GroupId": "sg-2"}], "PrefixListIds": [{"PrefixListId": "pl-1"}]},
                          {"sg-2": "db"})
    assert [r["source"] for r in rules] == ["0.0.0.0/0", "::/0", "db", "pl-1"]
    assert [r["open_to_world"] for r in rules] == [True, True, False, False]
    assert awsmod._covers(rules[0], 22)
    tcp = {"protocol": "tcp", "from_port": 80, "to_port": 443}
    assert awsmod._covers(tcp, 443) and not awsmod._covers(tcp, 22)
    assert not awsmod._covers({"protocol": "icmp", "from_port": -1, "to_port": -1}, 22)
    assert awsmod._covers({"protocol": "tcp", "from_port": None, "to_port": None}, 22)


def test_construction_and_defaults(monkeypatch):
    with pytest.raises(ValueError, match="did you mean s3"):
        AWS(services=["s4"])
    with pytest.raises(ValueError, match="Unknown AWS service"):
        AWS(services=["zzzzzzzz"])
    a = AWS(services=["s3", "s3", "iam"])
    assert a.services == ["s3", "iam"] and a.mode == "emulator" and a.kind == "aws"
    assert a.examples[0] == ("call", {"service": "s3", "operation": "CreateBucket", "params": {"Bucket": "agentfixture-conformance"}})
    assert AWS(services=["iam"]).examples[0][1]["operation"] == "CreateUser"
    assert AWS(services=["lambda"]).examples[0] == ("read", {"service": "sts", "operation": "GetCallerIdentity"})
    assert AWS(services=["sqs"], examples=[("inventory", {})]).examples == [("inventory", {})]
    assert {t.name for t in a.tools()} == {"call", "read", "operations", "inventory"}
    assert next(t for t in a.tools() if t.name == "call").mutating
    # not running yet: nothing to wire, nothing to read
    assert a.environ() == {} and a.dump() == {} and a.describe() == [] and a.agent_endpoint is None
    assert a.state().buckets.count() == 0
    with pytest.raises(RuntimeError, match="Start the run"):
        a.terraform_overrides()
    with pytest.raises(RuntimeError, match="isn't running"):
        a.client("s3")
    with pytest.raises(RuntimeError, match="isn't running"):
        a.restore("x")
    with pytest.raises(AttributeError, match="No inventory section"):
        Inventory(a, {}).nothing  # noqa: B018
    with pytest.raises(AttributeError):
        Inventory(a, {})._private  # noqa: B018
    assert "buckets" in dir(Inventory(a, {})) and Inventory(a, {}).items("t").count() == 0
    a.stop()  # stopping something that never started is fine
    b = copy.deepcopy(a)
    assert b is not a and b.services == a.services and b._proc is None
    assert isinstance(AWS.checks, Checks) and AWS.checks.component is None and a.checks.component == "aws"
    c = CloudCheck("x", lambda: [{"bad": 1}])
    assert not c() and c.violations() == [{"bad": 1}] and "x" in repr(c)


def test_checks_need_an_aws_component():
    from agentfixture.components import Email

    with Env.builder("none").with_(Email()).build().run() as run:
        with pytest.raises(LookupError):
            AWS.checks.no_public_buckets(run)()


def test_missing_moto_is_explained(monkeypatch):
    import importlib.util

    real = importlib.util.find_spec
    monkeypatch.setattr(importlib.util, "find_spec", lambda name, *a: None if name == "moto" else real(name, *a))
    with pytest.raises(ImportError, match=r"agentfixture\[aws\]"):
        AWS()


def test_adapters_package_imports_without_moto():
    import agentfixture.adapters as adapters

    assert adapters.AWS is AWS
    with pytest.raises(AttributeError):
        adapters.Nothing  # noqa: B018
