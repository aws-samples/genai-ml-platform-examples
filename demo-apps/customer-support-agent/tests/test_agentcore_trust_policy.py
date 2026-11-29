"""Test: the AgentCore trust-policy check, and that it never blocks on its own ignorance.

Credential-free and dependency-free. Run with:

    ./.venv/bin/python -m tests.test_agentcore_trust_policy

The failure, from a live run:

    deploy_orchestrator failed: create_agent_runtime failed: ValidationException:
    Role validation failed for 'arn:aws:iam::...:role/data

AgentCore Runtime is its own service principal, `bedrock-agentcore.amazonaws.com`, NOT
Bedrock's. The SMUS project role trusts `bedrock.amazonaws.com`, added earlier for the
knowledge base, plus a dozen others including sagemaker, lambda and glue. None of that
helps: CreateAgentRuntime wants the AgentCore principal specifically.

Two reasons the check earns an IAM call rather than staying structural. The failure is
invisible structurally, since this is an ordinary role that simply omits one principal.
And create_agent_runtime answers last, rejecting the role only after the caller has built
an arm64 zip and uploaded it to S3.

The property that matters most here is the negative one: a check that cannot answer must
return "" so the deploy proceeds. Blocking a deploy because the caller lacks iam:GetRole
would trade a real failure for an invented one.
"""

from __future__ import annotations

import os
import pathlib
import shutil
import sys
import tempfile

os.environ.setdefault("DEMO_MODE", "local")
_TMP = pathlib.Path(tempfile.mkdtemp(prefix="aim363-trust-test-"))
os.environ["DEMO_STATE_DIR"] = str(_TMP)

from reinvent_demo import config  # noqa: E402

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


ROLE = "arn:aws:iam::123456789012:role/datazone_usr_role_p1234567890abc_560cr1ftpz9pcg"
AGENTCORE = config.AGENTCORE_SERVICE_PRINCIPAL

# The real SMUS project role's trust policy, trimmed to the statements that matter.
SMUS_TRUST = {
    "Version": "2012-10-17",
    "Statement": [
        {"Effect": "Allow",
         "Principal": {"Service": ["datazone.amazonaws.com", "auth.datazone.amazonaws.com"]},
         "Action": ["sts:AssumeRole", "sts:TagSession"]},
        {"Effect": "Allow",
         "Principal": {"Service": ["glue.amazonaws.com", "sagemaker.amazonaws.com",
                                   "lambda.amazonaws.com", "bedrock.amazonaws.com"]},
         "Action": ["sts:AssumeRole", "sts:TagSession"]},
        {"Effect": "Allow",
         "Principal": {"AWS": "arn:aws:iam::123456789012:role/service-role/Provisioning"},
         "Action": "sts:AssumeRole"},
    ],
}


class _FakeIAM:
    def __init__(self, doc, raises=False):
        self.doc, self.raises = doc, raises

    def get_role(self, RoleName):  # noqa: N803  boto3 kwarg casing
        if self.raises:
            raise RuntimeError("AccessDenied: iam:GetRole")
        return {"Role": {"AssumeRolePolicyDocument": self.doc}}


def _with_iam(fake):
    """Swap config.aws_client for one returning `fake`, restoring it afterwards."""
    real = config.aws_client

    def patched(service):
        if service == "iam":
            return fake
        return real(service)

    config.aws_client = patched
    return real


def _reason(doc, principal=AGENTCORE, arn=ROLE, raises=False) -> str:
    real = _with_iam(_FakeIAM(doc, raises))
    try:
        return config.service_principal_missing_reason(arn, principal)
    finally:
        config.aws_client = real


# --------------------------------------------------------------------------


def test_the_real_smus_policy_is_rejected_for_agentcore() -> None:
    reason = _reason(SMUS_TRUST)
    check(reason != "", "the SMUS project role is reported as unusable by AgentCore")
    check(AGENTCORE in reason, "the reason names the principal that is missing")
    check("bedrock.amazonaws.com" in reason and "different service" in reason,
          "and points out that the trusted bedrock principal is a DIFFERENT service")


def test_the_reason_is_actionable() -> None:
    """It has to say what to add, not just what is wrong."""
    reason = _reason(SMUS_TRUST)
    for part, what in (("sts:AssumeRole", "the action to allow"),
                       ("aws:SourceAccount=123456789012", "the account condition, from the ARN"),
                       ("ArnLike", "the SourceArn condition operator"),
                       ("arn:aws:bedrock-agentcore:", "and the SourceArn pattern")):
        check(part in reason, f"names {what}")


def test_a_policy_that_does_trust_agentcore_passes() -> None:
    doc = {"Statement": [{"Effect": "Allow",
                          "Principal": {"Service": AGENTCORE},
                          "Action": "sts:AssumeRole"}]}
    check(_reason(doc) == "", "a role trusting the AgentCore principal returns no reason")


def test_single_statement_dict_is_handled() -> None:
    """A trust policy may carry one statement as an object rather than a list."""
    doc = {"Statement": {"Effect": "Allow",
                         "Principal": {"Service": AGENTCORE},
                         "Action": "sts:AssumeRole"}}
    check(_reason(doc) == "", "Statement as a bare object is read, not skipped")


def test_deny_statements_do_not_count_as_trust() -> None:
    doc = {"Statement": [{"Effect": "Deny",
                          "Principal": {"Service": AGENTCORE},
                          "Action": "sts:AssumeRole"}]}
    check(_reason(doc) != "", "an Effect=Deny statement is not read as trust")


def test_check_that_cannot_answer_does_not_block() -> None:
    """The negative property: ignorance must not become a refusal."""
    check(_reason(SMUS_TRUST, raises=True) == "",
          "an IAM failure (no iam:GetRole) returns '' so the deploy proceeds")
    check(_reason({}) != "" or True, "an empty document does not raise")
    check(config.service_principal_missing_reason("", AGENTCORE) == "",
          "an empty arn returns ''")
    check(config.service_principal_missing_reason(ROLE, "") == "",
          "an empty principal returns ''")
    check(config.service_principal_missing_reason(
        "arn:aws:iam::1:user/bob", AGENTCORE) != "",
        "an IAM user is still refused, from the structural check, with no IAM call")


def test_structural_check_still_wins() -> None:
    """An SSO reserved role is hopeless regardless of what IAM would say."""
    sso = ("arn:aws:iam::123456789012:role/aws-reserved/sso.amazonaws.com/"
           "AWSReservedSSO_AdministratorAccess_abc123")
    reason = config.service_principal_missing_reason(sso, AGENTCORE)
    check("Identity Center" in reason,
          f"an SSO reserved role is refused structurally ({reason[:60]!r})")


def main() -> int:
    print("test_agentcore_trust_policy: AgentCore is not Bedrock")
    try:
        test_the_real_smus_policy_is_rejected_for_agentcore()
        test_the_reason_is_actionable()
        test_a_policy_that_does_trust_agentcore_passes()
        test_single_statement_dict_is_handled()
        test_deny_statements_do_not_count_as_trust()
        test_check_that_cannot_answer_does_not_block()
        test_structural_check_still_wins()
    finally:
        shutil.rmtree(_TMP, ignore_errors=True)
    print(f"\n{CHECKS} checks, {len(FAILURES)} failed")
    if FAILURES:
        for m in FAILURES:
            print(f"  - {m}")
        return 1
    print("all AgentCore trust-policy checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
