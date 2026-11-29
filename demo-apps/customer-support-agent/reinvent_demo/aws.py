"""The governed data product in SMUS -- aws-mode plumbing.

Builds ONE governed data product in the SMUS domain that bundles the shared AnyCompany
support data, then lets the three consumers read it. The DataZone / Glue / Lake
Formation / S3 patterns here are ported from the interop demo's catalog.py, which was
validated against a SageMaker Unified Studio domain of the same shape. The hard-won bits
are kept:

  * fully-qualified managed asset type ids (amazon.datazone.GlueTableAssetType)
  * each managed type's REQUIRED form (TYPE_FORMS), injected automatically
  * the S3 Object Collection connection link that makes subscription fulfilment grant
    S3 access (connectionDetail.connectionId)
  * publish waits for the listing to go ACTIVE -- a data-product publish can be
    accepted and then silently never materialise
  * the project's own glue_db_<id> is resolved at runtime (a table anywhere else shows
    as unmanaged)

RUN IT AS THE SMUS PROJECT ROLE, from inside SMUS JupyterLab in the project. Admin
credentials validate code shape but are not members of the project, so CreateAsset /
subscription can fail for membership reasons that have nothing to do with the demo.

AIM363's assets (all in one product):

    product_descriptions   S3 Object Collection  <- the asset marketing rewrites (v1->v2)
    support_tickets         S3 Object Collection
    return_policies         S3 Object Collection
    triage_labels           Glue table            (structured supervision)
    customer_profiles       Glue table            (structured features)
"""

from __future__ import annotations

import json
import re
import time
from typing import Any

from . import config, source

GLOSSARY_NAME = "AnyCompany Support (AIM363)"
GOVERNANCE_FORM = "Aim363GovernanceForm"

# Managed asset types and their required forms (fully qualified -- a bare name gives
# ResourceNotFoundException).
GLUE_TABLE_TYPE = "amazon.datazone.GlueTableAssetType"
S3_COLLECTION_TYPE = "amazon.datazone.S3ObjectCollectionAssetType"
TYPE_FORMS = {
    GLUE_TABLE_TYPE: ("GlueTableForm", "amazon.datazone.GlueTableFormType"),
    S3_COLLECTION_TYPE: ("S3ObjectCollectionForm", "amazon.datazone.S3ObjectCollectionFormType"),
}

# The structured tables and their column types. Keys are catalog names, built from
# config.ASSET_PREFIX so DEMO_NAMESPACE moves them; the bare dataset name they strip
# back to is what the S3 layout is keyed by.
TABLES = {
    config.asset_name("triage_labels"): [
        ("ticket_id", "string"), ("product_id", "string"), ("return_class", "string"),
        ("queue", "string"), ("priority", "string"), ("policy_citation", "string"),
        ("refund_eligible", "boolean"),
    ],
    config.asset_name("customer_profiles"): [
        ("customer_id", "string"), ("tier", "string"),
        # The parquet is written from pandas, where Python ints land as int64. In Glue/
        # Hive terms int64 is "bigint", not "int" (32-bit). Declaring these as "int"
        # disagrees with the physical parquet schema, and that schema mismatch makes the
        # imported managed asset fail catalog reconciliation -> it renders as UNMANAGED in
        # SMUS. "bigint" matches the data and keeps the table managed.
        ("lifetime_orders", "bigint"), ("prior_refunds_90d", "bigint"),
    ],
}

# The unstructured collections and the sub-path each lives under. The sub-path is the
# bare dataset name and never carries the namespace -- it is S3 layout, already
# isolated by config.AWS.prefix.
COLLECTIONS = {
    config.asset_name("product_descriptions"): "product_descriptions",
    config.asset_name("support_tickets"): "support_tickets",
    config.asset_name("return_policies"): "policies",
}


def table_relpath(table: str) -> str:
    """Path of a Glue table's parquet, relative to a version root.

    Delegates to source.table_relpath() so the writer and the catalog agree by
    construction. The catalog prefix (config.ASSET_PREFIX) is a naming concern only
    and is stripped here.
    """
    return source.table_relpath(config.bare_name(table))


def table_location(bucket: str, version_prefix: str, table: str) -> str:
    """Glue LOCATION for a table: the S3 prefix holding ONLY that table's parquet.

    Module-level and pure, so local_checks.py can verify it against the on-disk layout
    with no AWS session. That check exists because this exact path once disagreed with
    where source.write() put the file -- the parquet was written flat at the version
    root while LOCATION pointed at tables/<name>/, so both Glue tables were registered
    over a prefix containing zero objects. Every AWS call succeeded, which is why it
    went unnoticed.
    """
    return f"s3://{bucket}/{version_prefix}/{source.table_dir(config.bare_name(table))}/"


class GovernedProductAWS:
    """One SMUS data product bundling the five AnyCompany assets."""

    def __init__(self):
        self.cfg = config.AWS
        s = config.aws_session()
        self.dz = s.client("datazone")
        self.glue = s.client("glue")
        self.lf = s.client("lakeformation")
        self.s3 = s.client("s3")
        self.domain = self.cfg.domain_id
        self.project = self.cfg.project_id
        self._form_types: dict[str, dict] = {}
        self._account_id: str | None = None
        self.database: str | None = None
        # Discovery failures that are non-fatal but change what gets built. These used
        # to be swallowed with `except Exception: pass`, which is how "the subscription
        # granted nothing" became a mystery instead of a printed line.
        self.warnings: list[dict] = []
        # subpath -> whether an S3 connectionId was resolved for it
        self._collection_connection: dict[str, bool] = {}
        if not (self.domain and self.project):
            raise ValueError("DEMO_DOMAIN_ID and DEMO_PROJECT_ID are required in aws mode")

    def _note(self, where: str, exc: BaseException, consequence: str = "") -> None:
        """Record why a discovery step failed, without changing control flow.

        Returning None from these lookups is legitimate -- a non-member caller cannot
        resolve a project role or an S3 connection, and that must stay non-fatal. What
        was wrong before was discarding the reason.
        """
        w = {"where": where, "error": f"{type(exc).__name__}: {exc}"[:500]}
        if consequence:
            w["consequence"] = consequence
        self.warnings.append(w)

    # -- identity ---------------------------------------------------------
    def _account(self) -> str:
        if not self._account_id:
            self._account_id = config.aws_client("sts").get_caller_identity()["Account"]
        return self._account_id

    def resolve_project_database(self) -> dict:
        """Find the project's own glue_db_<id> (LocationUri contains the project id)."""
        out: dict[str, Any] = {"resolved": None, "candidates": []}
        try:
            for page in self.glue.get_paginator("get_databases").paginate():
                for d in page.get("DatabaseList", []):
                    if self.project in (d.get("LocationUri") or ""):
                        out["candidates"].append({"name": d["Name"], "location": d["LocationUri"]})
        except Exception as exc:  # noqa: BLE001
            out["error"] = f"{type(exc).__name__}: {exc}"
            return out
        preferred = [c for c in out["candidates"] if c["name"].startswith("glue_db_")]
        chosen = (preferred or out["candidates"] or [None])[0]
        if chosen:
            out["resolved"] = chosen["name"]
            out["location"] = chosen["location"]
            self.database = chosen["name"]
        return out

    # -- S3 upload --------------------------------------------------------
    def upload_version(self, version: str, data_dir) -> dict:
        """Upload a materialised source version to S3 under prefix/source/<version>/.

        `data_dir` is the local directory source.write() produced for that version.
        """
        return self.upload_dir(data_dir, self.cfg.governed_prefix(version))

    def upload_dir(self, data_dir, root: str) -> dict:
        """Upload a local directory tree to s3://<bucket>/<root>/ verbatim."""
        import pathlib

        base = pathlib.Path(data_dir)
        uploaded, nbytes = [], 0
        for path in sorted(base.rglob("*")):
            if not path.is_file():
                continue
            key = f"{root}/{path.relative_to(base).as_posix()}"
            self.s3.upload_file(str(path), self.cfg.bucket, key)
            uploaded.append(key)
            nbytes += path.stat().st_size
        return {"bucket": self.cfg.bucket, "root": f"s3://{self.cfg.bucket}/{root}/",
                "objects": len(uploaded), "bytes": nbytes}

    def _table_location(self, version: str, table: str) -> str:
        return table_location(self.cfg.bucket, self.cfg.governed_prefix(version), table)

    # -- Glue tables ------------------------------------------------------
    def ensure_glue_table(self, table: str, columns: list[tuple[str, str]], version: str) -> dict:
        """Create/replace an external Glue table over the uploaded parquet, then grant
        the project role SELECT+DESCRIBE (with grant option -> shows as managed)."""
        if not self.database and not self.resolve_project_database().get("resolved"):
            return {"error": "could not resolve the project Glue database"}
        location = self._table_location(version, table)
        ti = {
            "Name": table,
            "TableType": "EXTERNAL_TABLE",
            "Parameters": {"classification": "parquet", "EXTERNAL": "TRUE"},
            "StorageDescriptor": {
                "Columns": [{"Name": n, "Type": t} for n, t in columns],
                "Location": location,
                "InputFormat": "org.apache.hadoop.hive.ql.io.parquet.MapredParquetInputFormat",
                "OutputFormat": "org.apache.hadoop.hive.ql.io.parquet.MapredParquetOutputFormat",
                "SerdeInfo": {"SerializationLibrary":
                              "org.apache.hadoop.hive.ql.io.parquet.serde.ParquetHiveSerDe"},
            },
        }
        try:
            self.glue.create_table(DatabaseName=self.database, TableInput=ti)
            note = "created"
        except self.glue.exceptions.AlreadyExistsException:
            self.glue.update_table(DatabaseName=self.database, TableInput=ti)
            note = "updated"
        grant = self._grant_table(table)
        return {"database": self.database, "table": table, "location": location,
                "note": note, "grant": grant}

    def _grant_table(self, table: str) -> dict:
        role = self._project_role()
        if not role:
            return {"granted": False, "reason": "project role unresolved"}
        try:
            self.lf.grant_permissions(
                Principal={"DataLakePrincipalIdentifier": role},
                Resource={"Table": {"DatabaseName": self.database, "Name": table}},
                Permissions=["SELECT", "DESCRIBE"],
                PermissionsWithGrantOption=["SELECT", "DESCRIBE"],
            )
            return {"granted": True, "principal": role}
        except Exception as exc:  # noqa: BLE001
            return {"granted": False, "reason": f"{type(exc).__name__}: {exc}"[:200]}

    def register_data_location(self) -> dict:
        """Ensure the demo's S3 prefix is a Lake Formation data-lake location.

        A Glue table shows as MANAGED only when its S3 location is LF-registered. Under
        the default prefix the data lives beneath the project's own S3 connection
        location (s3://<bucket>/<domain>/<project>/dev/...), which is ALREADY registered
        with LF / S3 Access Grants -- so an explicit nested registration is unnecessary
        and would overlap an existing one. This method therefore:

          1. reuses an exact existing registration if present;
          2. skips registration when a PARENT location already covers the prefix
             (the common case now that the data sits under the project location);
          3. otherwise registers the prefix itself (e.g. a custom DEMO_PREFIX outside
             the project location).

        Idempotent and non-fatal.
        """
        arn = f"arn:aws:s3:::{self.cfg.bucket}/{self.cfg.prefix}"
        # Exact registration already exists?
        try:
            self.lf.describe_resource(ResourceArn=arn)
            return {"registered": True, "reused": True, "arn": arn}
        except Exception:  # noqa: BLE001  EntityNotFoundException -> not registered exactly
            pass
        # A parent location already covering this prefix makes explicit registration
        # unnecessary (and registering a nested location would conflict).
        prefix_path = f"{self.cfg.bucket}/{self.cfg.prefix}"
        try:
            for ri in self.lf.list_resources().get("ResourceInfoList", []):
                ra = ri.get("ResourceArn", "")
                parent = ra.split(":::", 1)[-1].rstrip("*").rstrip("/")
                if parent and (prefix_path == parent or prefix_path.startswith(parent + "/")):
                    return {"registered": True, "reused": True, "arn": arn,
                            "covered_by": ra}
        except Exception as exc:  # noqa: BLE001
            self._note("register_data_location/list", exc)
        role = self._project_role()
        if not role:
            return {"registered": False, "reason": "project role unresolved", "arn": arn}
        try:
            self.lf.register_resource(ResourceArn=arn, RoleArn=role, UseServiceLinkedRole=False)
            return {"registered": True, "reused": False, "arn": arn, "role": role}
        except self.lf.exceptions.AlreadyExistsException:
            return {"registered": True, "reused": True, "arn": arn}
        except Exception as exc:  # noqa: BLE001
            self._note("register_data_location", exc,
                       "Glue tables will show as UNMANAGED because their S3 location is "
                       "not a Lake Formation data-lake location")
            return {"registered": False, "reason": f"{type(exc).__name__}: {exc}"[:200], "arn": arn}

    def _project_role(self) -> str | None:
        try:
            envs = self.dz.list_environments(domainIdentifier=self.domain, projectIdentifier=self.project)
            for e in envs.get("items", []):
                ge = self.dz.get_environment(domainIdentifier=self.domain, identifier=e["id"])
                for pr in ge.get("provisionedResources") or []:
                    if pr.get("name") == "userRoleArn" and pr.get("value"):
                        return pr["value"]
        except Exception as exc:  # noqa: BLE001
            self._note("_project_role", exc,
                       "Lake Formation grants are skipped; the Glue tables may show as "
                       "unmanaged to the project role")
        return None

    def _find_glue_data_source(self) -> str | None:
        """The project's GLUE data source that ingests our project database.

        Running this data source is what turns the Glue tables into MANAGED assets:
        it imports each table as a GlueTableAssetType asset whose externalIdentifier is
        the Glue table ARN, which is the signal SMUS uses to render an asset as managed
        (and to auto-fulfil subscriptions via Lake Formation). Hand-built assets created
        with create_asset never carry that externalIdentifier and stay unmanaged.
        """
        try:
            for d in self.dz.list_data_sources(
                    domainIdentifier=self.domain, projectIdentifier=self.project).get("items", []):
                if d.get("type") == "GLUE":
                    ds = self.dz.get_data_source(domainIdentifier=self.domain,
                                                 identifier=d["dataSourceId"])
                    cfg = (ds.get("configuration") or {}).get("glueRunConfiguration") or {}
                    for f in cfg.get("relationalFilterConfigurations") or []:
                        if f.get("databaseName") == self.database:
                            return d["dataSourceId"]
        except Exception as exc:  # noqa: BLE001
            self._note("_find_glue_data_source", exc,
                       "cannot import managed Glue table assets; tables will be unmanaged")
        return None

    def import_managed_tables(self, tables: list[str], tries: int = 24, delay: float = 5.0) -> dict:
        """Run the Glue data source and resolve the MANAGED asset id for each table.

        Returns {"data_source": id, "run": status, "assets": {table: {id, externalId}}}.
        Falls back gracefully (empty assets) if no matching data source exists or the
        caller is not a project member.
        """
        out: dict[str, Any] = {"data_source": None, "run": None, "assets": {}}
        ds = self._find_glue_data_source()
        out["data_source"] = ds
        if not ds:
            self._note("import_managed_tables", RuntimeError("no GLUE data source for database"),
                       "Glue tables fall back to hand-built (unmanaged) assets")
            return out
        try:
            run = self.dz.start_data_source_run(domainIdentifier=self.domain, dataSourceIdentifier=ds)
            rid = run["id"]
            for _ in range(tries):
                r = self.dz.get_data_source_run(domainIdentifier=self.domain, identifier=rid)
                out["run"] = r.get("status")
                if out["run"] in ("SUCCESS", "PARTIALLY_SUCCEEDED", "FAILED"):
                    break
                time.sleep(delay)
        except Exception as exc:  # noqa: BLE001
            self._note("import_managed_tables/run", exc,
                       "Glue tables fall back to hand-built (unmanaged) assets")
            return out
        # Poll for the imported assets instead of looking once.
        #
        # The data source run reaching a terminal status does not mean the assets it
        # created are in the DataZone SEARCH index yet; that index is eventually
        # consistent. Looking once is a race, and it loses per table rather than
        # wholesale: a run that imported both triage_labels and customer_profiles was
        # observed resolving only the first, so the caller hand-built an UNMANAGED
        # duplicate of the second. Two assets then carried that name, and the unmanaged
        # one is what got published -- a subscriber to it receives no Lake Formation
        # grant, while the slide says every asset is managed.
        #
        # Stops as soon as every requested table resolves, so the common case costs one
        # search. Returns whatever it has when it runs out of tries, which is what the
        # caller's unmanaged fallback is for.
        found: dict[str, dict] = {}
        for attempt in range(tries):
            found = self._resolve_managed_table_assets(tables)
            if len(found) >= len(tables):
                break
            if attempt + 1 < tries:
                time.sleep(delay)
        out["assets"] = found
        if len(found) < len(tables):
            self._note("import_managed_tables/resolve",
                       RuntimeError(f"{sorted(set(tables) - set(found))} not in the asset "
                                    f"search after {tries} tries over "
                                    f"{tries * delay:.0f}s"),
                       "those tables fall back to hand-built (unmanaged) assets")
        return out

    def _resolve_managed_table_assets(self, tables: list[str]) -> dict:
        """Find the managed (externalIdentifier-bearing) Glue asset for each table name."""
        found: dict[str, dict] = {}
        try:
            resp = self.dz.search(domainIdentifier=self.domain, owningProjectIdentifier=self.project,
                                  searchScope="ASSET", searchText=config.ASSET_PREFIX.rstrip("_"),
                                  maxResults=50)
        except Exception as exc:  # noqa: BLE001
            self._note("_resolve_managed_table_assets", exc)
            return found
        for it in resp.get("items", []):
            a = it.get("assetItem") or {}
            aid, nm = a.get("identifier"), a.get("name")
            if not aid or nm not in tables or "GlueTable" not in (a.get("typeIdentifier") or ""):
                continue
            full = self.dz.get_asset(domainIdentifier=self.domain, identifier=aid)
            ext = full.get("externalIdentifier")
            if ext and (nm not in found):  # managed only; first match wins
                found[nm] = {"id": aid, "externalId": ext, "revision": full.get("revision"),
                             "managed": True}
        return found

    # -- form type + governance metadata ----------------------------------
    def ensure_form_type(self, name: str, content: dict[str, Any]) -> dict:
        if name in self._form_types:
            return self._form_types[name]
        try:
            got = self.dz.get_form_type(domainIdentifier=self.domain, formTypeIdentifier=name)
            res = {"name": got.get("name", name), "revision": got.get("revision"), "reused": True}
            self._form_types[name] = res
            return res
        except Exception:  # noqa: BLE001
            pass
        members = ",\n".join(f"  {k}: smithy.api#String" for k in content)
        namespaces = [self.domain, re.sub(r"[^A-Za-z0-9_]", "_", self.domain)]
        res: dict[str, Any] = {"name": None, "revision": None, "errors": []}
        for ns in dict.fromkeys(namespaces):
            smithy = f"namespace {ns}\n\nstructure {name} {{\n{members}\n}}"
            try:
                r = self.dz.create_form_type(domainIdentifier=self.domain, name=name,
                                             model={"smithy": smithy},
                                             owningProjectIdentifier=self.project, status="ENABLED")
                res.update(name=r.get("name", name), revision=r.get("revision"), namespace=ns)
                break
            except Exception as exc:  # noqa: BLE001
                if type(exc).__name__ == "ConflictException":
                    res["name"] = name
                    break
                res["errors"].append(f"{ns}: {type(exc).__name__}: {exc}"[:160])
        self._form_types[name] = res
        return res

    def _governance_content(self, asset_version: str, freshness_h: int = 24) -> dict:
        return {
            "owner": "Dana (data product owner)",
            "pii_classification": "none (synthetic)",
            "freshness_sla_hours": str(freshness_h),
            "quality_threshold": "queue_accuracy>=0.95",
            "asset_version": asset_version,
        }

    # -- S3 object collection form ----------------------------------------
    def find_s3_connection(self, s3_uri: str | None = None) -> dict | None:
        target = s3_uri or f"s3://{self.cfg.bucket}/{self.cfg.prefix}/"
        try:
            resp = self.dz.list_connections(domainIdentifier=self.domain,
                                            projectIdentifier=self.project, maxResults=50)
        except Exception as exc:  # noqa: BLE001
            self._note("find_s3_connection/list_connections", exc,
                       "collection assets get no connectionId, so a subscription will "
                       "grant NO S3 access")
            return None
        best = None
        for c in resp.get("items", []):
            if str(c.get("type", "")).upper() != "S3":
                continue
            try:
                full = self.dz.get_connection(domainIdentifier=self.domain, identifier=c["connectionId"])
            except Exception as exc:  # noqa: BLE001
                self._note(f"find_s3_connection/get_connection[{c['connectionId']}]", exc,
                           "this connection was skipped as a candidate")
                continue
            props = ((full.get("props") or {}).get("s3Properties")) or {}
            uri = props.get("s3Uri") or ""
            if uri and target.startswith(uri):
                cand = {"connectionId": c["connectionId"], "name": c.get("name"),
                        "s3Uri": uri, "accessGrantLocationId": props.get("s3AccessGrantLocationId")}
                if best is None or len(uri) > len(best["s3Uri"]):
                    best = cand
        return best

    def _collection_form(self, version: str, subpath: str) -> dict:
        prefix = f"{self.cfg.governed_prefix(version)}/{subpath}"
        form = {"bucketArn": f"arn:aws:s3:::{self.cfg.bucket}/{prefix}",
                "bucketName": self.cfg.bucket, "region": self.cfg.region, "format": "jsonl,txt"}
        conn = self.find_s3_connection(f"s3://{self.cfg.bucket}/{prefix}")
        if conn:
            form["connectionDetail"] = {"connectionId": conn["connectionId"]}
        # Remembered per subpath so the caller can report which collections will actually
        # grant S3 access on subscription. Without connectionDetail.connectionId the
        # asset publishes fine and the subscription grants nothing -- the single most
        # confusing failure in this flow, so it must not be silent.
        self._collection_connection[subpath] = bool(conn)
        return form

    def _glue_form(self, table: str) -> dict:
        return {"tableName": table,
                "tableArn": f"arn:aws:glue:{self.cfg.region}:{self._account()}:table/{self.database}/{table}",
                "region": self.cfg.region, "catalogId": self._account(),
                "columns": [{"columnName": n, "dataType": t} for n, t in TABLES[table]]}

    # -- create assets ----------------------------------------------------
    def create_asset(self, name: str, asset_type: str, description: str,
                     type_form_content: dict, gov_version: str) -> dict:
        gov = self._governance_content(gov_version)
        ft = self.ensure_form_type(GOVERNANCE_FORM, gov)
        forms_input = []
        fname, ftype = TYPE_FORMS[asset_type]
        forms_input.append({"formName": fname, "typeIdentifier": ftype,
                            "content": json.dumps(type_form_content)})
        if ft.get("name"):
            forms_input.append({"formName": GOVERNANCE_FORM, "typeIdentifier": ft["name"],
                                "content": json.dumps({k: str(v) for k, v in gov.items()}),
                                **({"typeRevision": str(ft["revision"])} if ft.get("revision") else {})})
        kw = {"domainIdentifier": self.domain, "owningProjectIdentifier": self.project,
              "name": name, "typeIdentifier": asset_type, "description": description,
              "formsInput": forms_input}
        r = self.dz.create_asset(**kw)
        return {"id": r["id"], "name": r["name"], "revision": r.get("revision"), "type": asset_type}

    # -- data product + publish ------------------------------------------
    def create_data_product(self, name: str, description: str, asset_ids: list[str]) -> dict:
        items = [{"itemType": "ASSET", "identifier": a} for a in asset_ids if a]
        existing = self._find_data_product(name)
        kw = {"domainIdentifier": self.domain, "name": name,
              "description": description, "items": items}
        if existing:
            kw["identifier"] = existing
            r = self.dz.create_data_product_revision(**kw)
            reused = True
        else:
            kw["owningProjectIdentifier"] = self.project
            r = self.dz.create_data_product(**kw)
            reused = False
        return {"id": r["id"], "name": r.get("name"), "revision": r.get("revision"),
                "items": [i.get("identifier") for i in (r.get("items") or [])], "reused": reused}

    def _find_data_product(self, name: str) -> str | None:
        try:
            resp = self.dz.search(domainIdentifier=self.domain, searchScope="DATA_PRODUCT",
                                  searchText=name, owningProjectIdentifier=self.project, maxResults=50)
        except Exception as exc:  # noqa: BLE001
            self._note("_find_data_product/search", exc,
                       "an existing data product cannot be found, so this run creates a "
                       "duplicate instead of a new revision")
            return None
        for it in resp.get("items", []):
            p = it.get("dataProductItem") or {}
            if p.get("name") == name:
                return p.get("id") or p.get("identifier")
        return None

    def publish(self, entity_id: str, entity_type: str = "ASSET",
                tries: int = 8, delay: float = 8.0) -> dict:
        r = self.dz.create_listing_change_set(domainIdentifier=self.domain,
                                              entityIdentifier=entity_id,
                                              entityType=entity_type, action="PUBLISH")
        out = {"id": r.get("listingId"), "status": r.get("status"), "active": False}
        if not out["id"]:
            return out
        for i in range(tries):
            time.sleep(delay)
            try:
                gl = self.dz.get_listing(domainIdentifier=self.domain, identifier=out["id"])
            except Exception as exc:  # noqa: BLE001
                out["last_error"] = type(exc).__name__
                continue
            out["status"] = gl.get("status")
            if out["status"] == "ACTIVE":
                out["active"] = True
                break
        return out

    def dedupe_listings(self, keep: dict[str, str]) -> dict:
        """Collapse each asset name to a single listing, removing stale duplicates.

        Re-runs of build_and_publish (and any hand-built fallback path) create a fresh
        asset each time and publish it, so catalog search accumulates several listings
        per name -- including stale UNMANAGED ones next to the current MANAGED asset.
        This keeps only the asset id in `keep` for each name and unpublishes + deletes
        every other asset that currently carries that name.

        `keep` maps asset name -> asset id to preserve (the ones just published).
        Idempotent and non-fatal: individual failures are recorded, not raised.
        """
        result: dict[str, Any] = {"removed": {}, "errors": []}
        for name, keep_id in keep.items():
            removed: list[str] = []
            try:
                resp = self.dz.search_listings(domainIdentifier=self.domain,
                                               searchText=name, maxResults=50)
            except Exception as exc:  # noqa: BLE001
                result["errors"].append(f"search_listings({name}): {type(exc).__name__}")
                continue
            for it in resp.get("items", []):
                al = it.get("assetListing") or {}
                if al.get("name") != name:
                    continue  # searchText is fuzzy; only act on exact-name matches
                eid = al.get("entityId")
                if not eid or eid == keep_id:
                    continue
                try:
                    self.dz.create_listing_change_set(domainIdentifier=self.domain,
                                                     entityIdentifier=eid, entityType="ASSET",
                                                     action="UNPUBLISH")
                except Exception:  # noqa: BLE001  already unpublished or transient
                    pass
                try:
                    self.dz.delete_asset(domainIdentifier=self.domain, identifier=eid)
                    removed.append(eid)
                except Exception as exc:  # noqa: BLE001
                    result["errors"].append(f"delete_asset({eid}): {type(exc).__name__}")
            if removed:
                result["removed"][name] = removed
        return result

    # -- subscription (self, so the project can read its own product) -----
    def subscribe_self(self, listing_id: str, reason: str = "AIM363 consumers") -> dict:
        try:
            req = self.dz.create_subscription_request(
                domainIdentifier=self.domain, requestReason=reason,
                subscribedListings=[{"identifier": listing_id}],
                subscribedPrincipals=[{"project": {"identifier": self.project}}])
        except self.dz.exceptions.ValidationException as exc:
            # Idempotent: the project may already hold an active subscription to this
            # listing from a prior run. That is success, not an error.
            if "already has an active subscription" in str(exc):
                return {"request_id": None, "status": "ACTIVE",
                        "note": "existing active subscription reused"}
            raise
        rid = req["id"]
        try:
            acc = self.dz.accept_subscription_request(domainIdentifier=self.domain,
                                                      identifier=rid, decisionComment="auto-approved (owner=consumer)")
            return {"request_id": rid, "status": acc.get("status")}
        except Exception as exc:  # noqa: BLE001
            return {"request_id": rid, "status": req.get("status"),
                    "note": f"approval deferred: {type(exc).__name__}"}

    # -- read the governed data back (consumers) --------------------------
    def resolve_subscription(self, product_name: str) -> dict:
        """Find the project's ACTIVE subscription to a data product by name.

        Returns {"subscription_id", "listing_id", "product_asset_id",
                 "asset_listing_ids": [...]} or {"subscription_id": None, "reason": ...}.
        This is the catalog entry point: a consumer discovers what it is entitled to via
        its subscription, not by knowing an S3 path.
        """
        out: dict[str, Any] = {"subscription_id": None}
        try:
            for status in ("APPROVED",):
                subs = self.dz.list_subscriptions(domainIdentifier=self.domain,
                                                  owningProjectId=self.project,
                                                  status=status).get("items", [])
                for sub in subs:
                    sl = sub.get("subscribedListing") or {}
                    if sl.get("name") != product_name:
                        continue
                    pl = (sl.get("item") or {}).get("productListing") or {}
                    return {"subscription_id": sub.get("id"), "status": sub.get("status"),
                            "listing_id": sl.get("id"), "product_asset_id": pl.get("entityId"),
                            "asset_listing_ids": [al.get("entityId")
                                                  for al in pl.get("assetListings", [])]}
            out["reason"] = f"no APPROVED subscription to {product_name!r}"
        except Exception as exc:  # noqa: BLE001
            out["reason"] = f"{type(exc).__name__}: {exc}"[:200]
        return out

    def subscribed_collection_locations(self, product_name: str) -> dict:
        """Resolve, from the active subscription, each subscribed S3-collection asset's
        real S3 location (read from its S3ObjectCollectionForm, NOT a hardcoded prefix).

        Returns {"subscription_id": id|None, "collections": {asset_name: {"s3_uri",
                 "connection_id", "asset_id", "listing_id"}}, "reason": str|None}.
        """
        sub = self.resolve_subscription(product_name)
        result: dict[str, Any] = {"subscription_id": sub.get("subscription_id"),
                                  "collections": {}, "reason": sub.get("reason")}
        for lid in sub.get("asset_listing_ids", []) or []:
            try:
                gl = self.dz.get_listing(domainIdentifier=self.domain, identifier=lid)
                di = (gl.get("item") or {}).get("assetListing") or {}
                name = di.get("name")
                forms = di.get("forms")
                if not forms:
                    continue
                fj = json.loads(forms)
                col = fj.get("S3ObjectCollectionForm")
                if not col:
                    continue  # Glue tables etc. -- not an S3 collection
                bucket_arn = col.get("bucketArn") or ""
                # bucketArn is arn:aws:s3:::<bucket>/<key-prefix>
                s3_uri = "s3://" + bucket_arn.split(":::", 1)[-1] if bucket_arn else None
                # Key by the location stem (e.g. "product_descriptions"), which is stable
                # regardless of the asset's display name (which get_listing may omit).
                stem = (bucket_arn.rstrip("/").split("/")[-1] or (name or "")) if bucket_arn else (name or "")
                result["collections"][stem] = {
                    "name": name,
                    "s3_uri": s3_uri,
                    "connection_id": (col.get("connectionDetail") or {}).get("connectionId"),
                    "asset_id": di.get("assetId") or di.get("entityId"),
                    "listing_id": lid,
                }
            except Exception as exc:  # noqa: BLE001
                self._note(f"subscribed_collection_locations/{lid}", exc)
        return result

    def read_subscribed_jsonl(self, s3_uri: str) -> bytes:
        """Read the JSONL object for a subscribed collection whose location is a prefix.

        The collection's location is a logical prefix (e.g. .../product_descriptions);
        the object is that stem + '.jsonl'. Reads with the caller's credentials (which,
        run as the SMUS project role, are exactly what the subscription's S3 access grant
        authorises)."""
        assert s3_uri.startswith("s3://")
        _, _, rest = s3_uri.partition("s3://")
        bucket, _, key = rest.partition("/")
        key = key.rstrip("/")
        if not key.endswith(".jsonl"):
            key = key + ".jsonl"
        return self.s3.get_object(Bucket=bucket, Key=key)["Body"].read()

    def download_version(self, version: str, dest) -> dict:
        """Copy a governed version's objects down so consumers read the governed bytes."""
        return self.download_prefix(self.cfg.governed_prefix(version), dest)

    def download_prefix(self, root: str, dest) -> dict:
        """Copy every object under s3://<bucket>/<root>/ down to `dest`, preserving tree."""
        import pathlib

        base = pathlib.Path(dest)
        n = nbytes = 0
        token = None
        while True:
            kw = {"Bucket": self.cfg.bucket, "Prefix": root + "/"}
            if token:
                kw["ContinuationToken"] = token
            resp = self.s3.list_objects_v2(**kw)
            for obj in resp.get("Contents", []):
                rel = obj["Key"][len(root) + 1:]
                if not rel:
                    continue
                target = base / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                body = self.s3.get_object(Bucket=self.cfg.bucket, Key=obj["Key"])["Body"].read()
                target.write_bytes(body)
                n += 1
                nbytes += len(body)
            token = resp.get("NextContinuationToken")
            if not token:
                break
        return {"objects": n, "bytes": nbytes, "dest": str(base),
                "root": f"s3://{self.cfg.bucket}/{root}/"}


# --------------------------------------------------------------------------
# One-call orchestration used by the setup notebook
# --------------------------------------------------------------------------


def cleanup(gp: "GovernedProductAWS", steps: dict, dry_run: bool = True) -> dict:
    """Delete what build_and_publish created, in dependency order.

    Starts in dry_run: it lists what WOULD be deleted and changes nothing. Order:
    cancel subscription -> delete data product -> unpublish listings -> delete assets.
    Glue tables and S3 objects are left in place (cheap, reused across runs).
    """
    dz = gp.dz
    dom = gp.domain
    actions: list[dict] = []

    def do(kind: str, ident: str, fn):
        if dry_run:
            actions.append({"would_delete": kind, "id": ident})
            return
        try:
            fn()
            actions.append({"deleted": kind, "id": ident})
        except Exception as exc:  # noqa: BLE001
            actions.append({"error": kind, "id": ident, "reason": f"{type(exc).__name__}: {exc}"[:160]})

    # subscription
    sub = (steps.get("subscription") or {})
    # (subscription cancellation is optional; owner==consumer, so deleting the product is enough)

    dp = steps.get("data_product") or {}
    dp_listing = (dp.get("listing") or {}).get("id")
    if dp_listing:
        do("data_product_listing", dp_listing,
           lambda: dz.delete_listing(domainIdentifier=dom, identifier=dp_listing))
    if dp.get("id"):
        do("data_product", dp["id"],
           lambda: dz.delete_data_product(domainIdentifier=dom, identifier=dp["id"]))

    for group in ("collections", "tables"):
        for name, item in (steps.get(group) or {}).items():
            asset = item.get("asset", item)  # tables nest under 'asset'
            listing = (item.get("listing") or {}).get("id")
            if listing:
                do(f"{group[:-1]}_listing", listing,
                   lambda lid=listing: dz.delete_listing(domainIdentifier=dom, identifier=lid))
            aid = asset.get("id")
            if aid:
                do(f"{group[:-1]}_asset", aid,
                   lambda a=aid: dz.delete_asset(domainIdentifier=dom, identifier=a))

    return {"dry_run": dry_run, "actions": actions}


def build_and_publish(gp: "GovernedProductAWS", version: str, data_dir) -> dict:
    """Upload a version, create the five assets + one data product, and publish it."""
    steps: dict[str, Any] = {"version": version}
    steps["database"] = gp.resolve_project_database()
    steps["upload"] = gp.upload_version(version, data_dir)
    # Register the S3 location with Lake Formation BEFORE creating the Glue tables, so
    # the tables land on an LF-managed data-lake location and show as MANAGED in the
    # SMUS catalog (otherwise the assets publish fine but render as unmanaged).
    steps["lf_location"] = gp.register_data_location()

    asset_ids = []
    steps["tables"] = {}
    # Create/refresh the Glue tables, then import them via the project's Glue data source
    # so they become MANAGED assets (externalIdentifier = Glue table ARN). Managed assets
    # are what SMUS renders as managed and auto-fulfils via Lake Formation.
    for table, cols in TABLES.items():
        steps["tables"][table] = gp.ensure_glue_table(table, cols, version)
    steps["managed_import"] = gp.import_managed_tables(list(TABLES.keys()))
    managed = steps["managed_import"].get("assets", {})
    for table in TABLES:
        m = managed.get(table)
        if m:
            # Managed asset created by the data source run -- use it directly.
            a = {"id": m["id"], "name": table, "revision": m.get("revision"),
                 "type": GLUE_TABLE_TYPE, "managed": True, "externalId": m["externalId"]}
        else:
            # Fallback: hand-built asset (renders as UNMANAGED). Recorded so it is visible.
            a = gp.create_asset(table, GLUE_TABLE_TYPE, f"AnyCompany {table}",
                                gp._glue_form(table), version)
            a["managed"] = False
        asset_ids.append(a["id"])
        steps["tables"][table]["asset"] = a

    steps["collections"] = {}
    for name, subpath in COLLECTIONS.items():
        form = gp._collection_form(version, subpath)
        a = gp.create_asset(name, S3_COLLECTION_TYPE, f"AnyCompany {name}", form, version)
        asset_ids.append(a["id"])
        steps["collections"][name] = a
        # Whether a subscription to this collection will actually grant S3 access.
        steps["collections"][name]["s3_connection"] = "connectionDetail" in form
        steps["collections"][name]["listing"] = gp.publish(a["id"], "ASSET")

    for table in TABLES:
        aid = steps["tables"][table]["asset"]["id"]
        steps["tables"][table]["listing"] = gp.publish(aid, "ASSET")

    dp = gp.create_data_product(config.DATA_PRODUCT_NAME,
                                "One governed source for chat, triage and refund", asset_ids)
    steps["data_product"] = dp
    steps["data_product"]["listing"] = gp.publish(dp["id"], "DATA_PRODUCT")
    if steps["data_product"]["listing"].get("active"):
        steps["subscription"] = gp.subscribe_self(steps["data_product"]["listing"]["id"])

    # Collapse each asset name to a single listing, removing stale duplicates left by
    # earlier runs (and any hand-built fallback), so catalog search shows one entry per
    # asset -- the current one -- instead of a pile of superseded UNMANAGED duplicates.
    # Run this AFTER the data product revision is published: the new revision points at
    # the current asset ids, so the stale assets are no longer data-product members and
    # can be deleted (otherwise delete_asset fails with ConflictException).
    keep = {t: steps["tables"][t]["asset"]["id"] for t in TABLES}
    keep.update({n: steps["collections"][n]["id"] for n in COLLECTIONS})
    steps["dedupe"] = gp.dedupe_listings(keep)

    # Non-fatal discovery failures, carried out so the notebook can print them and they
    # survive into aws_publish.json rather than dying with the kernel.
    steps["warnings"] = gp.warnings
    return steps
