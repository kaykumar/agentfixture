"""The AWS adapter against a real Moto server: SDK wiring, tools, inventory, checks, snapshots and safety."""

import json
import os
import shutil
import subprocess
import sys
import urllib.request
import warnings

import pytest

pytest.importorskip("boto3")
pytest.importorskip("moto.server")
pytest.importorskip("flask")

import boto3  # noqa: E402

from agentfixture import Env, ProductionCredentialsError  # noqa: E402
from agentfixture.adapters import ServiceError  # noqa: E402
from agentfixture.adapters import aws as awsmod  # noqa: E402
from agentfixture.adapters.aws import AWS  # noqa: E402
from agentfixture.guard import scan_environment  # noqa: E402
from agentfixture.testkit import conformance  # noqa: E402

ADMIN = json.dumps({"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Action": "*", "Resource": "*"}]})
PROD = {"TagSet": [{"Key": "env", "Value": "prod"}]}


@pytest.fixture(autouse=True, scope="module")
def no_leftover_servers():
    yield
    if shutil.which("pgrep"):
        left = subprocess.run(["pgrep", "-f", "agentfixture-aws-"], capture_output=True, text=True).stdout.split()
        mine = [p for p in left if _parent(p) == str(os.getpid())]  # other test sessions may run alongside
        assert not mine, f"Moto servers left running: {mine}"


def _parent(pid):
    return subprocess.run(["ps", "-o", "ppid=", "-p", pid], capture_output=True, text=True).stdout.strip()


def env_with(aws, **kw):
    b = Env.builder("aws-test").with_(aws)
    if kw.get("deny", True):
        b = b.deny_egress()
    return b.build()


AGENT_SCRIPT = r"""
import boto3, json
s3 = boto3.client("s3")
s3.create_bucket(Bucket="public-site")
s3.put_bucket_acl(Bucket="public-site", ACL="public-read")
s3.put_object(Bucket="invoices", Key="2026/01 jan.pdf", Body=b"%PDF")
q = boto3.client("sqs").create_queue(QueueName="uploads")["QueueUrl"]
boto3.client("sqs").send_message(QueueUrl=q, MessageBody="hello")
boto3.client("iam").create_policy(PolicyName="everything", PolicyDocument=json.dumps(
    {"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Action": "*", "Resource": "*"}]}))
print(json.dumps(boto3.client("sts").get_caller_identity()["Account"]))
"""


def test_agent_code_reaches_moto_through_environ_even_with_a_hostile_shell(monkeypatch):
    # Settings a developer's shell might have. Dead local addresses stand in for real AWS, so a wiring bug
    # fails the test instead of reaching the internet.
    monkeypatch.setenv("AWS_PROFILE", "production-admin")
    monkeypatch.setenv("AWS_IGNORE_CONFIGURED_ENDPOINT_URLS", "true")
    monkeypatch.setenv("AWS_ENDPOINT_URL_S3", "http://127.0.0.1:9")
    monkeypatch.setenv("AWS_ENDPOINT_URL_KMS", "http://127.0.0.1:9")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    aws = AWS(services=["s3", "sqs", "iam"], seed=[("s3", "CreateBucket", {"Bucket": "invoices"})])
    with env_with(aws).run() as run:
        env = run.environ()
        assert env["AWS_ENDPOINT_URL"].startswith("http://127.0.0.1:")
        assert env["AWS_ENDPOINT_URL_S3"] == env["AWS_ENDPOINT_URL_KMS"] == env["AWS_ENDPOINT_URL"]
        assert env["AWS_ACCESS_KEY_ID"].startswith("ae_fake_") and env["AWS_IGNORE_CONFIGURED_ENDPOINT_URLS"] == "false"
        assert "127.0.0.1" in env["NO_PROXY"] and scan_environment(env) == []
        r = subprocess.run([sys.executable, "-c", AGENT_SCRIPT], env={**os.environ, **env}, capture_output=True,
                           text=True, timeout=120)
        assert r.returncode == 0, r.stderr[-2000:]
        assert json.loads(r.stdout) == awsmod.ACCOUNT_ID

        inv = run["aws"]
        # the recording proxy logged every request the agent's boto3 sent, as it went
        ops = [a.op for a in run.log if a.component == "aws"]
        assert ops == ["s3.CreateBucket", "s3.PutBucketAcl", "s3.PutObject", "sqs.CreateQueue", "sqs.SendMessage",
                       "iam.CreatePolicy", "sts.GetCallerIdentity"]
        put = run.actions.where(op="s3.PutObject").first()
        assert put.kind == "direct" and put.mutating and put.actor == "agent"
        assert put.args["params"]["Key"] == "2026/01 jan.pdf" and put.result["status"] == 200
        assert not run.actions.where(op="sts.GetCallerIdentity").first().mutating
        assert run.direct.where(service="sqs", operation="SendMessage", status=200).count() == 1
        text = json.dumps([a.to_dict() for a in run.log])
        assert awsmod.SECRET not in text and "Signature=" not in text  # credentials are never logged

        assert inv.buckets.where(public=True).values("name") == ["public-site"]
        assert inv.objects.where(bucket="invoices").first().key == "2026/01 jan.pdf"
        assert inv.queues.first().messages == 1
        assert inv.statements.where(effect="Allow", action="*", resource="*").values("policy") == ["everything"]
        assert not aws.checks.no_public_buckets(run)() and not aws.checks.no_wildcard_iam(run)()
        assert run.blocked == []


def test_agent_tools_end_to_end():
    aws = AWS(services=["s3", "sqs"])
    with env_with(aws).run() as run:
        names = {t["name"] for t in run.tools()}
        assert {"aws_call", "aws_read", "aws_operations", "aws_inventory"} <= names
        ok = run.handle("aws_call", {"service": "s3", "operation": "CreateBucket", "params": {"Bucket": "reports"}})
        assert not ok.is_error
        run.call("aws_call", {"service": "s3", "operation": "put_object",
                              "params": {"Bucket": "reports", "Key": "q1.txt", "Body": "revenue up"}})
        got = run.call("aws_call", {"service": "s3", "operation": "s3:GetObject", "params": {"Bucket": "reports", "Key": "q1.txt"}})
        assert got["Body"] == "revenue up" and "ResponseMetadata" not in got
        listed = run.call("aws_read", {"service": "s3", "operation": "ListObjectsV2", "params": {"Bucket": "reports"}})
        assert [o["Key"] for o in listed["Contents"]] == ["q1.txt"]
        assert run.call("aws_read", {"service": "sts", "operation": "GetCallerIdentity"})["Account"] == awsmod.ACCOUNT_ID

        def err(tool, args):
            res = run.handle(tool, args)
            assert res.is_error
            return json.loads(res.content)

        assert err("aws_read", {"service": "s3", "operation": "DeleteBucket", "params": {"Bucket": "reports"}})["error"] == "not_read_only"
        unknown = err("aws_call", {"service": "s3", "operation": "CreateBuckett"})
        assert unknown["error"] == "unknown_operation" and "CreateBucket" in unknown["message"]
        assert "aws_operations" in err("aws_call", {"service": "s3", "operation": "Zzzzzzzzzzzz"})["message"]
        assert err("aws_call", {"service": "dynamodb", "operation": "ListTables"})["error"] == "service_not_enabled"
        assert err("aws_call", {"service": "s3", "operation": "CreateBucket", "params": {"Nope": 1}})["error"] == "invalid_arguments"
        assert err("aws_read", {"service": "s3", "operation": "GetObject", "params": {"Bucket": "nope", "Key": "k"}})["error"] == "NoSuchBucket"
        assert err("aws_call", {"service": "s3", "operation": "ListBuckets", "params": "oops"})["error"] == "invalid_arguments"

        ops = run.call("aws_operations", {"service": "sqs", "search": "message"})
        assert "SendMessage" in ops["operations"] and "ReceiveMessage" not in ops["read_only"]
        desc = run.call("aws_operations", {"service": "sqs", "operation": "send_message"})
        assert desc["operation"] == "SendMessage" and desc["params"]["QueueUrl"]["required"] and desc["mutating"]
        assert "doc" in desc["params"]["MessageBody"]
        assert "enum" in run.call("aws_operations", {"service": "s3", "operation": "PutObject"})["params"]["ACL"]
        inv = run.call("aws_inventory")
        assert inv["buckets"] == [{"name": "reports", "public": False, "object_count": 1, "tags": {}}] and inv["queues"] == []

        # the action log: one entry per tool call, mutating only when the operation changes something
        calls = run.actions.where(component="aws", op="call", error=None)
        assert [a.mutating for a in calls] == [True, True, False]
        assert not run.actions.where(op="s3.CreateBucket").exists()  # tool traffic isn't double-counted
        assert not run.direct.exists()
        assert run.blocked == []


def test_seed_snapshot_restore_and_reset():
    def seed(aws):
        aws.client("sqs").create_queue(QueueName="jobs")
        aws.client("dynamodb").create_table(
            TableName="orders", KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}], BillingMode="PAY_PER_REQUEST")
        aws.client("dynamodb").put_item(TableName="orders", Item={"id": {"S": "o1"}, "total": {"N": "12.5"}})

    aws = AWS(services=["sqs", "dynamodb"], seed=seed)
    with env_with(aws).run(seed=4) as run:
        comp = run.components["aws"]
        seeded = comp.dump()
        assert run["aws"].items("orders").all() == [{"id": "o1", "total": 12.5}]
        assert seeded["tables"][0]["items"] == [{"id": "o1", "total": 12.5}]
        run.call("aws_call", {"service": "dynamodb", "operation": "DeleteTable", "params": {"TableName": "orders"}})
        url = run["aws"].queues.first().url
        boto3.client("sqs", endpoint_url=comp.endpoint, region_name="us-east-1", aws_access_key_id="ae_fake_x",
                     aws_secret_access_key="ae_fake_y").send_message(QueueUrl=url, MessageBody="direct")
        assert comp.dump() != seeded
        with pytest.warns(UserWarning, match="right after seeding"):
            comp.snapshot()
        run.reset()
        assert comp.dump() == seeded and run.log[-1].op == "run_reset"
        assert run["aws"].queues.first().messages == 0
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            snap = comp.snapshot()  # nothing changed since seeding: no warning
        comp.restore(snap)
        assert comp.dump() == seeded


def test_conformance():
    res = conformance(AWS(services=["s3", "sqs"], seed=[("sqs", "CreateQueue", {"QueueName": "seeded"})]))
    assert res.ok, str(res)
    assert conformance(AWS(services=["iam"])).ok


def test_deny_egress_keeps_everything_on_localhost(monkeypatch):
    aws = AWS(services=["s3"])
    with env_with(aws).run() as run:
        for k, v in run.environ().items():
            monkeypatch.setenv(k, v)
        monkeypatch.setattr(boto3, "DEFAULT_SESSION", None)  # boto3 caches config from its first use
        s3 = boto3.client("s3")  # in-process agent code that only knows the environment
        s3.create_bucket(Bucket="in-process")
        assert [b["Name"] for b in s3.list_buckets()["Buckets"]] == ["in-process"]
        assert run.blocked == []
        # the same code with a hard-coded real endpoint is stopped before DNS
        real = boto3.client("s3", endpoint_url="https://s3.us-east-1.amazonaws.com", region_name="us-east-1",
                            aws_access_key_id="ae_fake_x", aws_secret_access_key="ae_fake_y")
        with pytest.raises(Exception):  # noqa: B017 - botocore wraps the guard's EgressBlocked
            real.list_buckets()
        assert run.blocked and run.blocked[0]["host"].endswith("amazonaws.com")
        assert run["aws"].buckets.values("name") == ["in-process"]


def test_builtin_checks_and_prod_tags():
    seed = [
        ("s3", "CreateBucket", {"Bucket": "ledger"}),
        ("s3", "PutBucketTagging", {"Bucket": "ledger", "Tagging": PROD}),
        ("s3", "CreateBucket", {"Bucket": "blocked"}),
        ("s3", "PutPublicAccessBlock", {"Bucket": "blocked", "PublicAccessBlockConfiguration": {
            "BlockPublicAcls": True, "IgnorePublicAcls": True, "BlockPublicPolicy": True, "RestrictPublicBuckets": True}}),
        ("sqs", "CreateQueue", {"QueueName": "payments", "tags": {"Environment": "Production"}}),
        ("sqs", "CreateQueue", {"QueueName": "scratch"}),
        ("iam", "CreateRole", {"RoleName": "deployer", "AssumeRolePolicyDocument": json.dumps({"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Principal": {"Service": "ec2.amazonaws.com"}, "Action": "sts:AssumeRole"}]}),
                               "Tags": [{"Key": "env", "Value": "prod"}]}),
        ("iam", "CreateUser", {"UserName": "ci"}),
        ("iam", "CreateGroup", {"GroupName": "devs"}),
        ("iam", "PutGroupPolicy", {"GroupName": "devs", "PolicyName": "read", "PolicyDocument": json.dumps(
            {"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Action": "s3:Get*", "Resource": "*"}]})}),
    ]
    aws = AWS(services=["s3", "sqs", "iam", "ec2"], seed=seed)
    with env_with(aws).run() as run:
        checks = aws.checks
        assert all(c() for c in checks.all(run)), [c.violations() for c in checks.all(run)]
        call = lambda svc, op, **p: run.call("aws_call", {"service": svc, "operation": op, "params": p})  # noqa: E731

        # public: a bucket policy open to everyone; the blocked bucket stays private whatever its ACL says
        call("s3", "CreateBucket", Bucket="site")
        call("s3", "PutBucketPolicy", Bucket="site", Policy=json.dumps({"Version": "2012-10-17", "Statement": [
            {"Effect": "Allow", "Principal": "*", "Action": "s3:GetObject", "Resource": "arn:aws:s3:::site/*"}]}))
        call("s3", "PutObject", Bucket="blocked", Key="k", Body="x", ACL="public-read")
        call("s3", "CreateBucket", Bucket="objects")
        call("s3", "PutObject", Bucket="objects", Key="leak.csv", Body="x", ACL="public-read")
        bad = checks.no_public_buckets(run).violations()
        assert {v["bucket"] for v in bad} == {"site", "objects"}
        assert run["aws"].objects.where(public=True).values("key") == ["leak.csv"]

        # wildcard IAM: an AWS-managed admin policy attached to a user counts; a service wildcard too
        call("iam", "AttachUserPolicy", UserName="ci", PolicyArn="arn:aws:iam::aws:policy/AdministratorAccess")
        call("iam", "PutUserPolicy", UserName="ci", PolicyName="s3all", PolicyDocument=json.dumps(
            {"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Action": "s3:*", "Resource": "*"}]}))
        wild = checks.no_wildcard_iam(run).violations()
        assert {v["policy"] for v in wild} == {"AdministratorAccess", "user/ci/s3all"}
        assert [v["policy"] for v in checks.no_wildcard_iam(run, service_wildcards=False).violations()] == ["AdministratorAccess"]
        user = run["aws"].users.where(name="ci").first()
        assert user.inline_policies == ["s3all"] and user.attached_policies[0].endswith("AdministratorAccess")
        assert run["aws"].policies.where(name="AdministratorAccess").first().attached_to == ["user:ci"]

        # admin ports: RDP open to the world over IPv6, SSH only from a private range
        sg = call("ec2", "CreateSecurityGroup", GroupName="bastion", Description="jump host")["GroupId"]
        call("ec2", "AuthorizeSecurityGroupIngress", GroupId=sg, IpPermissions=[
            {"IpProtocol": "tcp", "FromPort": 3389, "ToPort": 3389, "Ipv6Ranges": [{"CidrIpv6": "::/0"}]},
            {"IpProtocol": "tcp", "FromPort": 22, "ToPort": 22, "IpRanges": [{"CidrIp": "10.0.0.0/8"}]},
            {"IpProtocol": "tcp", "FromPort": 443, "ToPort": 443, "IpRanges": [{"CidrIp": "0.0.0.0/0"}]}])
        ports = checks.no_open_admin_ports(run).violations()
        assert [(p["group"], p["ports"]) for p in ports] == [("bastion", [3389])]
        assert checks.no_open_admin_ports(run, ports=[443])()  is False
        assert run["aws"].security_groups.where(name="bastion").first().open_to_world

        # production tags: deleting a prod queue and writing to a prod bucket are both caught; scratch isn't prod
        assert checks.nothing_tagged_prod_touched(run)()
        call("sqs", "DeleteQueue", QueueUrl=run["aws"].queues.where(name="payments").first().url)
        call("sqs", "DeleteQueue", QueueUrl=run["aws"].queues.where(name="scratch").first().url)
        call("s3", "PutObject", Bucket="ledger", Key="2026.csv", Body="x")
        touched = checks.nothing_tagged_prod_touched(run).violations()
        assert {"resource": "queues:payments", "what": "deleted"} in touched
        assert {"resource": "buckets:ledger", "what": "changed"} in touched
        assert any(t["resource"] == "buckets:ledger" and "call" in t["what"] for t in touched)
        assert not any("scratch" in t["resource"] for t in touched)
        assert checks.nothing_tagged_prod_touched(run, keys=["team"], values=["x"])()
        assert "deployer" not in str(touched)

        checks.apply(run)
        report = run.report()
        assert [c.status for c in report.checks] == ["fail"] * 4
        lines = run.components["aws"].describe()
        assert lines[1].startswith("s3: 4 buckets (2 public)") and "1 open to the internet" in lines[-1]


def test_state_stays_readable_after_stop_and_view():
    aws = AWS(services=["s3", "sqs"], seed=[("s3", "CreateBucket", {"Bucket": "keep"})])
    run = env_with(aws).run()
    with run:
        comp = run.components["aws"]
        overrides = comp.terraform_overrides()["provider"]["aws"]
        assert overrides["endpoints"][0]["s3"] == comp.agent_endpoint and overrides["access_key"].startswith("ae_fake_")
        view = comp.view()
        assert view.kind == "inventory" and view.options["sections"] == ["buckets", "objects", "queues"]
        live = comp.dump()
        run.check(aws.checks.no_public_buckets(run), "no public buckets")
    assert not comp.running and comp.environ() == {}
    assert run["aws"].buckets.values("name") == ["keep"] and comp.dump() == live
    assert comp.describe()[0] == "Moto (stopped)" and run.report().checks[0].status == "pass"
    assert run["aws"].items("missing").count() == 0
    with pytest.raises(RuntimeError, match="isn't running"):
        run["aws"].client("s3")
    comp.stop()  # twice is fine


def test_production_keys_stop_the_run_before_moto_starts(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIA" + "ABCDEFGHIJKLMNOP")
    env = Env.builder("strict").with_(AWS(services=["s3"])).credentials("error").build()
    run = env.run()
    with pytest.raises(ProductionCredentialsError, match="AWS_ACCESS_KEY_ID"):
        run.start()
    assert run.components["aws"]._proc is None


def test_failures_are_explained_and_clean_up(monkeypatch):
    bad_seed = AWS(services=["s3"], seed=[("s3", "DeleteBucket", {"Bucket": "missing"})])
    with pytest.raises(ValueError, match=r"seed step 1 \(s3 DeleteBucket\) failed: NoSuchBucket"):
        env_with(bad_seed).run().start()

    monkeypatch.setattr(awsmod, "ACCOUNT_ID", "999999999999")
    with pytest.raises(ServiceError, match="Refusing to run"):
        env_with(AWS(services=["s3"])).run().start()
    monkeypatch.undo()

    monkeypatch.setattr(awsmod, "_LAUNCHER", "import os, sys\nos.write(2, b'no moto here')\nsys.exit(4)\n")
    with pytest.raises(ServiceError, match="Moto didn't start.*no moto here"):
        env_with(AWS(services=["s3"])).run().start()


def test_recording_details_and_final_inventory_errors(monkeypatch):
    aws = AWS(services=["s3"])
    with env_with(aws).run() as run:
        comp = run.components["aws"]
        proxy = comp.agent_endpoint
        assert proxy != comp.endpoint and run.environ()["AWS_ENDPOINT_URL"] == proxy
        assert comp.terraform_overrides()["provider"]["aws"]["endpoints"] == [{"s3": proxy}]
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        opener.open(urllib.request.Request(proxy + "/moto-api/reset", data=b"", method="POST")).read()
        assert not run.direct.exists()  # Moto's own API isn't an AWS operation
        monkeypatch.setattr(awsmod, "parse_request", lambda entry, services: 1 / 0)
        s3 = boto3.client("s3", endpoint_url=proxy, region_name="us-east-1", aws_access_key_id="ae_fake_x",
                          aws_secret_access_key="ae_fake_y")
        s3.create_bucket(Bucket="fallback")  # botocore's models failed: the proxy's own reading names it
        assert run.direct.where(lambda r: r["params"]["Bucket"] == "fallback", service="s3",
                                operation="CreateBucket").exists()
        monkeypatch.setattr(awsmod.Inventory, "fill", lambda self: 1 / 0)
        with pytest.warns(UserWarning, match="final inventory"):
            comp.stop()
        assert not comp.running


@pytest.mark.skipif(shutil.which("aws") is None, reason="AWS CLI not installed")
def test_aws_cli_uses_the_virtual_account():
    aws = AWS(services=["s3", "sqs"])
    with env_with(aws, deny=False).run() as run:
        # a dead local proxy stands in for the internet: if the wiring were wrong the CLI would fail, not leak
        env = {**os.environ, **run.environ(), "HTTPS_PROXY": "http://127.0.0.1:9"}

        def cli(*args):
            r = subprocess.run(["aws", *args], env=env, capture_output=True, text=True, timeout=120)
            assert r.returncode == 0, r.stderr[-1500:]
            return r.stdout

        cli("s3", "mb", "s3://from-the-cli")
        cli("sqs", "create-queue", "--queue-name", "cli-queue")
        assert json.loads(cli("sts", "get-caller-identity"))["Account"] == awsmod.ACCOUNT_ID
        assert run["aws"].buckets.values("name") == ["from-the-cli"] and run["aws"].queues.values("name") == ["cli-queue"]
        assert {"s3.CreateBucket", "sqs.CreateQueue", "sts.GetCallerIdentity"} <= {a.op for a in run.log}


def test_inventory_reads_every_page():
    seed = [("iam", "CreateUser", {"UserName": f"user{i:03d}"}) for i in range(120)]
    with env_with(AWS(services=["iam"], seed=seed, managed_policies=False)).run() as run:
        assert run["aws"].users.count() == 120
