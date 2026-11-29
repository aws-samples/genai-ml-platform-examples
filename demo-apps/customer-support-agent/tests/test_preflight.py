#!/usr/bin/env python3
"""Property/scenario test: apps.preflight() is a READ-ONLY, never-raising go/no-go.

Credential-free and dependency-free, matching local_checks.py / test_kb_guard_planonly.py.
Run with:

    ./.venv/bin/python -m tests.test_preflight

preflight() previews whether the notebook-05 real backends (managed knowledge base,
JumpStart triage endpoint) can deploy in THIS environment, before the user flips the cost
guards on. It must never mutate anything and never raise: a broken check degrades to
blocked/warn/skipped with a reason, and the other checks still run.

Every AWS and SDK seam is faked, so NO real AWS and no real sagemaker are needed:
  * config.aws_session      (STS get_caller_identity)
  * config.aws_client       (bedrock-agent list + hasattr, service-quotas)
  * config.resolve_execution_role
  * a read_governed_product injected into preflight()
  * a fake `sagemaker` package installed into sys.modules for the SDK-import + JumpStart
    metadata checks (and removed to simulate the SDK being absent).

Scenarios:
  (a) all-good fakes            -> overall "ok"; each expected check ok.
  (b) STS raises                -> identity blocked, overall blocked, preflight STILL
                                   returns (no raise), and the other checks still ran.
  (c) sagemaker import missing  -> sagemaker_sdk blocked, jumpstart_instance skipped, but
                                   bedrock_agent_kb and governed_read still evaluated.
  (d) instance not supported    -> jumpstart_instance warn, overall at least warn.
  (e) local mode                -> checks skipped, NO AWS touched (aws_session raises if
                                   called, and the test asserts it was not).

Validates: Requirements (notebook-05 real-apps preflight; read-only, non-aborting)
"""

from __future__ import annotations

import os
import sys
import types

os.environ.setdefault("DEMO_MODE", "local")

from reinvent_demo import apps, config  # noqa: E402

FAILURES: list[str] = []
CHECKS = 0


def check(cond: bool, msg: str) -> None:
    global CHECKS
    CHECKS += 1
    if cond:
        print(f"  ok    {msg}")
    else:
        FAILURES.append(msg)
        print(f"  FAIL  {msg}")


def _by_name(report: dict) -> dict:
    return {c["name"]: c for c in report["checks"]}


# --------------------------------------------------------------------------
# Fakes
# --------------------------------------------------------------------------

_GOOD_ARN = "arn:aws:sts::123456789012:assumed-role/AmazonSageMaker-ExecutionRole/sess"


class _FakeSTSSession:
    """A boto3 Session stand-in whose sts client returns a caller identity, or raises."""

    def __init__(self, *, raise_sts: bool = False, arn: str = _GOOD_ARN):
        self._raise = raise_sts
        self._arn = arn

    def client(self, service):
        outer = self

        class _STS:
            def get_caller_identity(self_inner):
                if outer._raise:
                    raise RuntimeError("ExpiredToken: the security token has expired")
                return {"Account": "123456789012", "Arn": outer._arn}

        return _STS()


class _FakeBedrockAgent:
    """A bedrock-agent client stand-in exposing the managed-KB API + a list call.

    Presence of the managed-KB methods (_KB_API_METHODS) is what _pf_bedrock_agent checks
    with hasattr (no calls). list_knowledge_bases is the optional read-only confirmation;
    it returns the configured names so reuse detection can be exercised.
    """

    def __init__(self, kb_names=()):
        self._names = list(kb_names)

    def create_knowledge_base(self, *a, **k):  # present for hasattr; never called here
        raise AssertionError("preflight must not call create_knowledge_base")

    def create_data_source(self, *a, **k):
        raise AssertionError("preflight must not call create_data_source")

    def start_ingestion_job(self, *a, **k):
        raise AssertionError("preflight must not call start_ingestion_job")

    def get_knowledge_base(self, *a, **k):
        raise AssertionError("preflight must not call get_knowledge_base")

    def get_data_source(self, *a, **k):
        raise AssertionError("preflight must not call get_data_source")

    def get_paginator(self, name):
        pages = [{"knowledgeBaseSummaries": [{"name": n, "knowledgeBaseId": f"id-{n}"}
                                             for n in self._names]}]

        class _Pag:
            def paginate(self_inner):
                return pages

        return _Pag()


class _FakeQuotaClient:
    """service-quotas stand-in. preflight only creates it (hasattr-free best-effort)."""


_KB_ROLE_ARN = "arn:aws:iam::123456789012:role/AIM363-KnowledgeBaseRole"


class _FakeIamClient:
    """iam stand-in for the kb_role trust-policy read.

    `trusts` is the service-principal list the fake trust policy names. The default
    includes bedrock.amazonaws.com, which is what the kb_role check requires, so the
    all-good scenario stays all-good.
    """

    def __init__(self, trusts=("bedrock.amazonaws.com",), raise_get_role=False):
        self._trusts = list(trusts)
        self._raise = raise_get_role

    def get_role(self, RoleName=None, **kwargs):
        if self._raise:
            raise RuntimeError("AccessDenied: not authorized to perform iam:GetRole")
        return {"Role": {"AssumeRolePolicyDocument": {
            "Version": "2012-10-17",
            "Statement": [{"Effect": "Allow",
                           "Principal": {"Service": self._trusts},
                           "Action": "sts:AssumeRole"}],
        }}}


def _make_aws_client(kb_names=(), iam=None):
    def aws_client(service):
        if service == "bedrock-agent":
            return _FakeBedrockAgent(kb_names)
        if service == "service-quotas":
            return _FakeQuotaClient()
        if service == "iam":
            return iam if iam is not None else _FakeIamClient()
        raise AssertionError(f"preflight requested an unexpected client: {service}")

    return aws_client


class _FakeSpecs:
    def __init__(self, instances):
        self.supported_inference_instance_types = list(instances)


def _install_fake_sagemaker(supported_instances):
    """Install a minimal fake `sagemaker` package tree into sys.modules.

    Provides the exact import targets _pf_sagemaker_import uses
    (sagemaker.jumpstart.model.JumpStartModel) and the v2 JumpStart metadata accessor
    (sagemaker.jumpstart.accessors.JumpStartModelsAccessor.get_model_specs) that
     _pf_jumpstart_instance's first lookup attempt reads for supported instance types.

    Returns the list of module names installed so the caller can remove them.
    """
    installed = []

    def mod(name):
        m = types.ModuleType(name)
        sys.modules[name] = m
        installed.append(name)
        return m

    sm = mod("sagemaker")
    serve = mod("sagemaker.serve")
    builder = mod("sagemaker.serve.builder")
    model_builder = mod("sagemaker.serve.builder.model_builder")
    jumpstart_builder = mod("sagemaker.serve.builder.jumpstart_builder")
    jumpstart = mod("sagemaker.jumpstart")
    accessors = mod("sagemaker.jumpstart.accessors")
    js_model = mod("sagemaker.jumpstart.model")

    class ModelBuilder:  # noqa: D401 - placeholder
        pass

    class JumpStartConfig:
        pass

    class Compute:
        pass

    class JumpStartModelsAccessor:
        @staticmethod
        def get_model_specs(region=None, model_id=None, version=None):
            return _FakeSpecs(supported_instances)

    class JumpStartModel:  # the v2 deploy class _pf_sagemaker_import now imports
        pass

    sm.serve = serve
    serve.builder = builder
    serve.Compute = Compute
    builder.model_builder = model_builder
    builder.jumpstart_builder = jumpstart_builder
    model_builder.ModelBuilder = ModelBuilder
    jumpstart_builder.JumpStartConfig = JumpStartConfig
    sm.jumpstart = jumpstart
    jumpstart.accessors = accessors
    jumpstart.model = js_model
    accessors.JumpStartModelsAccessor = JumpStartModelsAccessor
    js_model.JumpStartModel = JumpStartModel
    return installed


def _remove_modules(names):
    for n in names:
        sys.modules.pop(n, None)


def _block_sagemaker_import():
    """Force any `import sagemaker...` to raise ImportError.

    Removes any real/fake sagemaker modules, then installs an import-hook meta path finder
    that refuses the `sagemaker` top-level package. Returns a restore() callable.
    """
    removed = {n: sys.modules.pop(n) for n in list(sys.modules)
               if n == "sagemaker" or n.startswith("sagemaker.")}

    class _Blocker:
        def find_spec(self, name, path=None, target=None):
            if name == "sagemaker" or name.startswith("sagemaker."):
                raise ImportError(f"no module named {name} (blocked by test)")
            return None

    blocker = _Blocker()
    sys.meta_path.insert(0, blocker)

    def restore():
        try:
            sys.meta_path.remove(blocker)
        except ValueError:
            pass
        sys.modules.update(removed)

    return restore


def _good_governed_read(gp=None):
    return {"source": "subscription", "products": {"P-1": {}, "P-2": {}, "P-3": {}}}


def _local_governed_read(gp=None):
    return {"source": "local", "products": {"P-1": {}}, "reason": "not a project member"}


# --------------------------------------------------------------------------
# A small context manager to force IS_AWS true/false and patch config seams
# --------------------------------------------------------------------------


class _Patched:
    """Patch config.IS_AWS + the AWS seams for the duration of a scenario, then restore."""

    def __init__(self, *, is_aws=True, session=None, aws_client=None,
                 resolve_role=None, resolve_kb_role=None, instance=None):
        self.is_aws = is_aws
        self.session = session
        self.aws_client = aws_client
        self.resolve_role = resolve_role
        # The KB role resolver is ALWAYS patched in aws mode: the kb_role check runs in
        # every aws-mode scenario, and letting it fall through to the real resolver would
        # make these credential-free tests depend on a DataZone call. Default to a role
        # the fake IAM client reports as bedrock-trusted.
        self.resolve_kb_role = resolve_kb_role or (lambda refresh=False: _KB_ROLE_ARN)
        self.instance = instance

    def __enter__(self):
        self._saved = {
            "IS_AWS": config.IS_AWS,
            "IS_LOCAL": config.IS_LOCAL,
            "session": config.aws_session,
            "aws_client": config.aws_client,
            "resolve": config.resolve_execution_role,
            "resolve_kb": config.resolve_kb_role,
            "instance": config.AWS.qwen_instance,
        }
        config.IS_AWS = self.is_aws  # type: ignore[assignment]
        config.IS_LOCAL = not self.is_aws  # type: ignore[assignment]
        if self.session is not None:
            config.aws_session = self.session  # type: ignore[assignment]
        if self.aws_client is not None:
            config.aws_client = self.aws_client  # type: ignore[assignment]
        if self.resolve_role is not None:
            config.resolve_execution_role = self.resolve_role  # type: ignore[assignment]
        config.resolve_kb_role = self.resolve_kb_role  # type: ignore[assignment]
        if self.instance is not None:
            config.AWS.qwen_instance = self.instance
        return self

    def __exit__(self, *exc):
        config.IS_AWS = self._saved["IS_AWS"]  # type: ignore[assignment]
        config.IS_LOCAL = self._saved["IS_LOCAL"]  # type: ignore[assignment]
        config.aws_session = self._saved["session"]  # type: ignore[assignment]
        config.aws_client = self._saved["aws_client"]  # type: ignore[assignment]
        config.resolve_execution_role = self._saved["resolve"]  # type: ignore[assignment]
        config.resolve_kb_role = self._saved["resolve_kb"]  # type: ignore[assignment]
        config.AWS.qwen_instance = self._saved["instance"]
        return False


# The full check roster, in registration order. Local mode must report exactly these as
# skipped, so the local and aws branches cannot drift apart unnoticed.
_EXPECTED_CHECK_NAMES = [
    "mode", "identity", "region", "kb_role", "sagemaker_sdk", "execution_role",
    "bedrock_agent_kb", "jumpstart_instance", "endpoint_quota", "governed_read", "guards",
]


# --------------------------------------------------------------------------
# Scenarios
# --------------------------------------------------------------------------


def test_a_all_good() -> None:
    """(a) all-good fakes -> every deploy prerequisite ok, overall no worse than warn.

    The endpoint_quota check is a deliberate best-effort reminder that resolves to warn
    even when everything else is green (SageMaker G-instance endpoint quota is often 0 and
    cannot be read reliably), so the all-good overall is "warn", not "ok". Every OTHER
    expected check is ok, and nothing is blocked."""
    installed = _install_fake_sagemaker([config.AWS.qwen_instance, "ml.m5.large"])
    try:
        with _Patched(is_aws=True,
                      session=lambda refresh=False: _FakeSTSSession(),
                      aws_client=_make_aws_client(kb_names=()),
                      resolve_role=lambda refresh=False: _GOOD_ARN):
            report = apps.preflight(read_governed_product=_good_governed_read)
    finally:
        _remove_modules(installed)

    by = _by_name(report)
    check(report["overall"] in ("ok", "warn"),
          f"(a) overall is not blocked with all-good fakes (was {report['overall']})")
    no_blocked = [c["name"] for c in report["checks"] if c["status"] == "blocked"]
    check(no_blocked == [], f"(a) no check is blocked with all-good fakes (blocked: {no_blocked})")
    for name in ("mode", "identity", "region", "kb_role", "sagemaker_sdk", "execution_role",
                 "bedrock_agent_kb", "jumpstart_instance", "governed_read", "guards"):
        c = by.get(name, {})
        check(c.get("status") == "ok", f"(a) {name} is ok (was {c.get('status')})")
    # The quota reminder is warn by design in the all-good path.
    check(by.get("endpoint_quota", {}).get("status") == "warn",
          "(a) endpoint_quota is a best-effort warn reminder")


def test_b_sts_raises_is_blocked_but_others_run() -> None:
    """(b) STS raises -> identity blocked + overall blocked, preflight returns (no raise),
    and the other checks still ran."""
    installed = _install_fake_sagemaker([config.AWS.qwen_instance])
    raised = False
    report = None
    try:
        with _Patched(is_aws=True,
                      session=lambda refresh=False: _FakeSTSSession(raise_sts=True),
                      aws_client=_make_aws_client(),
                      resolve_role=lambda refresh=False: _GOOD_ARN):
            try:
                report = apps.preflight(read_governed_product=_good_governed_read)
            except Exception as exc:  # noqa: BLE001  the whole point: it must not raise
                raised = True
                print(f"  FAIL  (b) preflight raised {type(exc).__name__}: {exc}")
    finally:
        _remove_modules(installed)

    check(not raised, "(b) preflight never raises even when STS fails")
    check(report is not None, "(b) preflight returns a report despite the failing check")
    by = _by_name(report or {"checks": []})
    check(by.get("identity", {}).get("status") == "blocked",
          "(b) identity check is blocked when STS raises")
    check(report and report["overall"] == "blocked",
          "(b) overall is blocked when a check is blocked")
    # Other checks still ran and produced their own (ok) results.
    check(by.get("sagemaker_sdk", {}).get("status") == "ok",
          "(b) sagemaker_sdk still evaluated after the blocked identity check")
    check(by.get("governed_read", {}).get("status") == "ok",
          "(b) governed_read still evaluated after the blocked identity check")


def test_c_sagemaker_missing() -> None:
    """(c) sagemaker import missing -> sagemaker_sdk blocked, jumpstart_instance skipped,
    but bedrock_agent_kb and governed_read still evaluated."""
    restore = _block_sagemaker_import()
    try:
        with _Patched(is_aws=True,
                      session=lambda refresh=False: _FakeSTSSession(),
                      aws_client=_make_aws_client(),
                      resolve_role=lambda refresh=False: _GOOD_ARN):
            report = apps.preflight(read_governed_product=_good_governed_read)
    finally:
        restore()

    by = _by_name(report)
    check(by.get("sagemaker_sdk", {}).get("status") == "blocked",
          "(c) sagemaker_sdk is blocked when the SDK import fails")
    check(by.get("jumpstart_instance", {}).get("status") == "skipped",
          "(c) jumpstart_instance is skipped when sagemaker is unimportable")
    check(by.get("bedrock_agent_kb", {}).get("status") == "ok",
          "(c) bedrock_agent_kb still evaluated without sagemaker")
    check(by.get("governed_read", {}).get("status") == "ok",
          "(c) governed_read still evaluated without sagemaker")


def test_c2_kb_role_without_bedrock_trust_is_blocked() -> None:
    """(c2) the KB role's trust policy omits bedrock.amazonaws.com -> kb_role blocked.

    This is the condition behind the live failure "The knowledge base role ... could not be
    assumed". The SMUS project role ships trusting sagemaker.amazonaws.com only, so this is
    the default state of the role the demo resolves, and preflight has to say so BEFORE a
    run creates a knowledge base and a doomed data source.
    """
    iam = _FakeIamClient(trusts=("sagemaker.amazonaws.com", "datazone.amazonaws.com"))
    installed = _install_fake_sagemaker([config.AWS.qwen_instance])
    try:
        with _Patched(is_aws=True,
                      session=lambda refresh=False: _FakeSTSSession(),
                      aws_client=_make_aws_client(iam=iam),
                      resolve_role=lambda refresh=False: _GOOD_ARN):
            report = apps.preflight(read_governed_product=_good_governed_read)
    finally:
        _remove_modules(installed)

    by = _by_name(report)
    kb = by.get("kb_role", {})
    check(kb.get("status") == "blocked",
          "(c2) kb_role is blocked when the trust policy omits bedrock.amazonaws.com")
    check("bedrock.amazonaws.com" in kb.get("message", ""),
          "(c2) the message names the required service principal")
    check("sagemaker.amazonaws.com" in kb.get("message", ""),
          "(c2) the message reports what the role DOES trust, so the gap is obvious")
    blocked = [c["name"] for c in report["checks"] if c["status"] == "blocked"]
    check(blocked == ["kb_role"],
          f"(c2) kb_role is the ONLY blocked check, so the verdict is attributable "
          f"(blocked: {blocked})")
    check(by.get("governed_read", {}).get("status") == "ok",
          "(c2) governed_read still evaluated after the blocked kb_role check")


def test_c3_sso_reserved_kb_role_is_blocked_without_iam_call() -> None:
    """(c3) an SSO reserved role is blocked structurally, with no iam:GetRole attempted.

    IAM Identity Center owns that trust policy, so it can never name a service principal.
    The check must refuse it outright rather than ask IAM about it.
    """
    sso_arn = ("arn:aws:iam::111122223333:role/aws-reserved/sso.amazonaws.com/"
               "us-west-2/AWSReservedSSO_AdministratorAccess_b054ae010fb3edad")

    def no_iam(service):
        if service == "iam":
            raise AssertionError("an SSO reserved role must be rejected without calling IAM")
        return _make_aws_client()(service)

    with _Patched(is_aws=True,
                  session=lambda refresh=False: _FakeSTSSession(),
                  aws_client=no_iam,
                  resolve_role=lambda refresh=False: _GOOD_ARN,
                  resolve_kb_role=lambda refresh=False: sso_arn):
        report = apps.preflight(read_governed_product=_good_governed_read)

    kb = _by_name(report).get("kb_role", {})
    check(kb.get("status") == "blocked", "(c3) kb_role is blocked for an SSO reserved role")
    check("Identity Center" in kb.get("message", ""),
          "(c3) the message explains the role is SSO-managed, not merely misconfigured")


def test_c4_unreadable_kb_role_trust_is_warn_not_blocked() -> None:
    """(c4) iam:GetRole denied -> kb_role warn. Unreadable is not the same as wrong."""
    iam = _FakeIamClient(raise_get_role=True)
    installed = _install_fake_sagemaker([config.AWS.qwen_instance])
    try:
        with _Patched(is_aws=True,
                      session=lambda refresh=False: _FakeSTSSession(),
                      aws_client=_make_aws_client(iam=iam),
                      resolve_role=lambda refresh=False: _GOOD_ARN):
            report = apps.preflight(read_governed_product=_good_governed_read)
    finally:
        _remove_modules(installed)

    kb = _by_name(report).get("kb_role", {})
    check(kb.get("status") == "warn",
          "(c4) kb_role warns when the trust policy cannot be read")
    blocked = [c["name"] for c in report["checks"] if c["status"] == "blocked"]
    check(blocked == [],
          f"(c4) an unreadable trust policy blocks nothing (blocked: {blocked})")


def test_d_instance_not_supported_is_warn() -> None:
    """(d) instance not in the supported list -> jumpstart_instance warn, overall >= warn."""
    installed = _install_fake_sagemaker(["ml.m5.large", "ml.c5.2xlarge"])  # no g5
    try:
        with _Patched(is_aws=True,
                      session=lambda refresh=False: _FakeSTSSession(),
                      aws_client=_make_aws_client(),
                      resolve_role=lambda refresh=False: _GOOD_ARN,
                      instance="ml.g5.2xlarge"):
            report = apps.preflight(read_governed_product=_good_governed_read)
    finally:
        _remove_modules(installed)

    by = _by_name(report)
    check(by.get("jumpstart_instance", {}).get("status") == "warn",
          "(d) jumpstart_instance warns when the instance is not supported")
    check(report["overall"] in ("warn", "blocked"),
          "(d) overall is at least warn when a check warns")


def test_e_local_mode_touches_no_aws() -> None:
    """(e) local mode -> checks skipped and NO AWS touched.

    aws_session is patched to RAISE if called; the test asserts the report came back with
    everything skipped and the session was never invoked."""
    called = {"n": 0}

    def exploding_session(refresh=False):
        called["n"] += 1
        raise AssertionError("local-mode preflight must not open an AWS session")

    def exploding_client(service):
        called["n"] += 1
        raise AssertionError("local-mode preflight must not create an AWS client")

    def exploding_read(gp=None):
        called["n"] += 1
        raise AssertionError("local-mode preflight must not read the governed product")

    with _Patched(is_aws=False,
                  session=exploding_session,
                  aws_client=exploding_client,
                  resolve_role=lambda refresh=False: (_ for _ in ()).throw(
                      AssertionError("local-mode preflight must not resolve a role")),
                  resolve_kb_role=lambda refresh=False: (_ for _ in ()).throw(
                      AssertionError("local-mode preflight must not resolve a KB role"))):
        report = apps.preflight(read_governed_product=exploding_read)

    by = _by_name(report)
    check(called["n"] == 0, "(e) no AWS seam was touched in local mode")
    check(report["overall"] == "ok", "(e) overall is ok-shaped when everything skips")
    non_skipped = [c["name"] for c in report["checks"] if c["status"] != "skipped"]
    check(non_skipped == [],
          f"(e) every check is skipped in local mode (non-skipped: {non_skipped})")
    check(len(report["checks"]) == 11, "(e) all eleven check rows are present")
    check([c["name"] for c in report["checks"]] == _EXPECTED_CHECK_NAMES,
          "(e) the skipped rows are the same checks, in the same order, as aws mode")


def main() -> int:
    print("test_preflight: apps.preflight() is read-only, never-raising go/no-go")
    test_a_all_good()
    test_b_sts_raises_is_blocked_but_others_run()
    test_c_sagemaker_missing()
    test_c2_kb_role_without_bedrock_trust_is_blocked()
    test_c3_sso_reserved_kb_role_is_blocked_without_iam_call()
    test_c4_unreadable_kb_role_trust_is_warn_not_blocked()
    test_d_instance_not_supported_is_warn()
    test_e_local_mode_touches_no_aws()
    print(f"\n{CHECKS} checks, {len(FAILURES)} failed")
    if FAILURES:
        for m in FAILURES:
            print(f"  - {m}")
        return 1
    print("all preflight checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
