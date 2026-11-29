"""Test: the managed S3 connector is scoped to the governed prefix, not the whole bucket.

Credential-free and dependency-free. Run with:

    ./.venv/bin/python -m tests.test_kb_connector_prefix

`DEMO_BUCKET` is normally the SMUS platform domain-resources bucket, SHARED across every
project in the domain. An earlier revision sent `bucketName` only, with the governed prefix
carried in an invented `_governed_prefix` key that the service ignores, because the
prefix-scoping field name had not been confirmed. Two consequences:

  1. Bedrock tried to read the bucket ROOT and the project role was denied, so the data
     source landed FAILED ("was denied access to s3://<bucket>/").
  2. Had it been allowed, it would have indexed every other project's data in the domain.
     A demo about governance must not quietly index the whole domain bucket.

The field is `filterConfiguration.inclusionPrefixes`, a SIBLING of `connectionConfiguration`
inside `connectorParameters` (Bedrock User Guide, "Amazon S3" managed connector,
"Connector parameters"). This test pins that shape, since it is a free-form Document that
botocore does not validate -- a typo here fails only against live AWS.

Validates: Requirements 1.1, 4.1
"""

from __future__ import annotations

import os
import sys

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


def _params() -> dict:
    cfg = config.AWS
    doc = apps._managed_s3_data_source_config(cfg, "123456789012")
    return doc["managedKnowledgeBaseConnectorConfiguration"]["connectorParameters"]


def test_connector_is_prefix_scoped() -> None:
    """inclusionPrefixes names the governed v2 prefix, with a trailing slash."""
    params = _params()
    expected = config.AWS.governed_prefix(config.DATA_VERSION_AFTER).strip("/") + "/"

    filt = params.get("filterConfiguration") or {}
    prefixes = filt.get("inclusionPrefixes")
    check(isinstance(prefixes, list) and prefixes == [expected],
          f"filterConfiguration.inclusionPrefixes == [{expected!r}] (got {prefixes!r})")
    check("filterConfiguration" in params,
          "filterConfiguration is a SIBLING of connectionConfiguration, not inside it")
    check("inclusionPrefixes" not in (params.get("connectionConfiguration") or {}),
          "inclusionPrefixes is NOT placed inside connectionConfiguration")
    check(prefixes is not None and prefixes[0].endswith("/"),
          "the prefix ends with / so source/v2 cannot also match source/v20")
    check("v2" in (prefixes[0] if prefixes else ""),
          "the scoped prefix is the GOVERNED v2 version, the one notebook 04 published")


def test_no_invented_keys_and_bucket_still_set() -> None:
    """The connector carries only documented keys, and still identifies the bucket."""
    params = _params()
    conn = params.get("connectionConfiguration") or {}

    check("_governed_prefix" not in params,
          "the invented _governed_prefix placeholder is gone")
    check(conn.get("bucketName") == config.AWS.bucket,
          "connectionConfiguration.bucketName is the demo bucket")
    check(conn.get("bucketOwnerAccountId") == "123456789012",
          "connectionConfiguration.bucketOwnerAccountId is set (required by the connector)")
    documented = {"type", "version", "connectionConfiguration", "filterConfiguration",
                  "metadataFilesPrefix", "aclEnabled", "aclConfiguration"}
    undocumented = sorted(set(params) - documented)
    check(undocumented == [],
          f"connectorParameters carries only documented keys (extra: {undocumented})")
    check(params.get("type") == "S3" and params.get("version") == "1",
          "the connector is declared as S3 version 1")


def main() -> int:
    print("test_kb_connector_prefix: managed S3 connector scoped to the governed prefix")
    test_connector_is_prefix_scoped()
    test_no_invented_keys_and_bucket_still_set()
    print(f"\n{CHECKS} checks, {len(FAILURES)} failed")
    if FAILURES:
        for m in FAILURES:
            print(f"  - {m}")
        return 1
    print("all connector-prefix checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
