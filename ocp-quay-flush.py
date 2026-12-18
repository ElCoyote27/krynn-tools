#!/usr/bin/env python3
"""
Flush organization repositories from OCP-based Quay (operator deployment).

Kubeconfig, namespace, database pod, user, and S3 config are all
auto-detected.  Default is dry-run; pass --execute to actually delete.

Usage:
  export KUBECONFIG=/path/to/kubeconfig
  python3 ocp-flush-quay.py                          # dry-run
  python3 ocp-flush-quay.py --org ocp4 --execute     # delete repos
  python3 ocp-flush-quay.py --org ocp4 --execute --s3-cleanup

Requirements:
  - oc CLI in PATH
  - For --s3-cleanup: aws CLI (locally or via a NooBaa pod)
"""

import argparse
import base64
import json
import os
import shlex
import subprocess
import sys
import tempfile

from quay_flush_sql import keep_checksum_sql, org_flush_sql

RED    = "\033[0;31m"
GREEN  = "\033[0;32m"
YELLOW = "\033[1;33m"
NC     = "\033[0m"

def log_info(msg):  print(f"{GREEN}[INFO]{NC} {msg}", flush=True)
def log_warn(msg):  print(f"{YELLOW}[WARN]{NC} {msg}", flush=True)
def log_error(msg): print(f"{RED}[ERROR]{NC} {msg}", flush=True)


def run(cmd, check=True, timeout=300, env=None):
    r = subprocess.run(cmd, shell=True, capture_output=True, text=True,
                       timeout=timeout, env=env)
    if check and r.returncode != 0:
        raise RuntimeError(f"Command failed ({r.returncode}): {cmd}\n{r.stderr}")
    return r.stdout.strip()


def oc(args, check=True):
    return run(f"oc {args}", check=check)


def oc_exec(ns, pod, cmd, check=True, timeout=600):
    # argv/list form: `cmd` is passed verbatim to the in-pod `bash -c`. The old
    # `bash -c {repr(cmd)}` combined with run(shell=True) shattered any command
    # containing a single quote (e.g. the `psql ... != 'postgres'` probes), so
    # DB detection silently failed and orgs looked "not found".
    r = subprocess.run(
        ["oc", "exec", "-n", ns, pod, "--", "bash", "-c", cmd],
        capture_output=True, text=True, timeout=timeout)
    if check and r.returncode != 0:
        raise RuntimeError(f"oc exec failed ({r.returncode}): {cmd}\n{r.stderr}")
    return r.stdout.strip()


def extract_s3_config(config_yaml):
    """Parse Quay config.yaml and return S3 storage parameters."""
    try:
        import yaml
        cfg = yaml.safe_load(config_yaml)
    except ImportError:
        return _extract_s3_regex(config_yaml)

    dist = cfg.get("DISTRIBUTED_STORAGE_CONFIG", {})
    if not dist:
        return None
    name = list(dist.keys())[0]
    entry = dist[name]
    params = entry[1] if isinstance(entry, list) and len(entry) > 1 else entry
    if not isinstance(params, dict):
        return None

    ak = params.get("access_key", params.get("s3_access_key", ""))
    sk = params.get("secret_key", params.get("s3_secret_key", ""))
    bucket = params.get("bucket_name", params.get("s3_bucket", ""))
    sp = params.get("storage_path", "/datastorage/registry").lstrip("/")
    host = params.get("hostname", params.get("host", ""))
    port = str(params.get("port", ""))
    secure = str(params.get("is_secure", "true")).lower() in ("true", "yes", "1")
    endpoint = f"{'https' if secure else 'http'}://{host}"
    if port and port not in ("443", "80"):
        endpoint += f":{port}"
    return {"access_key": ak, "secret_key": sk, "bucket": bucket,
            "path": sp, "endpoint": endpoint}


def _extract_s3_regex(config_yaml):
    import re
    params = {}
    in_storage = in_s3 = False
    for line in config_yaml.splitlines():
        s = line.strip().lstrip("- ")
        if s.startswith("DISTRIBUTED_STORAGE_CONFIG"):
            in_storage = True; continue
        if in_storage and line and not line[0].isspace() and ":" in s:
            in_storage = in_s3 = False; continue
        if in_storage and any(t in s for t in ("S3Storage", "RadosGWStorage", "RHOCSStorage")):
            in_s3 = True; continue
        if in_s3:
            m = re.match(
                r"\s*-?\s*(access_key|s3_access_key|secret_key|s3_secret_key|"
                r"s3_bucket|bucket_name|storage_path|host|hostname|port|is_secure)"
                r":\s*(.*)", line)
            if m:
                params[m.group(1)] = m.group(2).strip().strip("\"' ")
    host = params.get("host", params.get("hostname", ""))
    port = params.get("port", "")
    secure = params.get("is_secure", "true").lower() in ("true", "yes", "1")
    endpoint = f"{'https' if secure else 'http'}://{host}"
    if port and port not in ("443", "80"):
        endpoint += f":{port}"
    return {
        "access_key": params.get("access_key", params.get("s3_access_key", "")),
        "secret_key": params.get("secret_key", params.get("s3_secret_key", "")),
        "bucket": params.get("s3_bucket", params.get("bucket_name", "")),
        "path": params.get("storage_path", "/datastorage/registry").lstrip("/"),
        "endpoint": endpoint,
    }


def main():
    parser = argparse.ArgumentParser(
        description="Flush organization repositories from OCP-based Quay")
    parser.add_argument("--org", default=os.environ.get("ORG_NAME", "ocp4"),
                        help="Organization to flush (default: ocp4)")
    parser.add_argument("--namespace", default=os.environ.get("QUAY_NAMESPACE", ""),
                        help="Quay namespace (auto-detected)")
    parser.add_argument("--list-orgs", action="store_true",
                        help="List organizations and exit")
    parser.add_argument("--execute", action="store_true",
                        help="Execute flush (default: dry-run)")
    parser.add_argument("--s3-cleanup", action="store_true",
                        help="Also cleanup orphaned S3/ODF blobs")
    args = parser.parse_args()

    org_name = args.org
    quay_ns = args.namespace

    print(f"=== Quay {org_name} Organization Flush (OCP) ===")
    print()

    # ─── Cluster access ─────────────────────────────────────────────
    try:
        oc("cluster-info")
    except Exception:
        log_error("Cannot connect to cluster. Check $KUBECONFIG.")
        sys.exit(1)
    log_info("Cluster access: OK")

    # ─── Auto-detect namespace ──────────────────────────────────────
    if not quay_ns:
        log_info("Auto-detecting Quay namespace...")
        quay_ns = oc("get quayregistry -A -o jsonpath='{.items[0].metadata.namespace}'",
                     check=False)
        if not quay_ns:
            quay_ns = oc("get pods -A -l quay-component=quay-app "
                         "-o jsonpath='{.items[0].metadata.namespace}'", check=False)
        if not quay_ns:
            log_error("Could not auto-detect Quay namespace")
            sys.exit(1)
    log_info(f"Namespace: {quay_ns}")

    # ─── Detect PostgreSQL pod ──────────────────────────────────────
    log_info("Detecting PostgreSQL pod...")
    pg_pod = oc(f"get pods -n {quay_ns} -l quay-component=postgres "
                f"-o jsonpath='{{.items[0].metadata.name}}'", check=False)
    if not pg_pod:
        out = oc(f"get pods -n {quay_ns} -o name", check=False)
        for line in out.splitlines():
            if ("database" in line.lower() or "postgres" in line.lower()) \
                    and "clair" not in line.lower():
                pg_pod = line.replace("pod/", "").strip(); break
    if not pg_pod:
        log_error(f"Could not find PostgreSQL pod in {quay_ns}")
        sys.exit(1)
    log_info(f"PostgreSQL pod: {pg_pod}")

    # ─── Detect DB user/name ────────────────────────────────────────
    db_user_out = oc_exec(quay_ns, pg_pod,
        "psql -U postgres -t -c \"SELECT usename FROM pg_user WHERE usename != 'postgres';\"",
        check=False)
    db_user = ""
    for line in db_user_out.splitlines():
        if "quay" in line.lower():
            db_user = line.strip(); break
    if not db_user:
        db_user = "postgres"

    db_name_out = oc_exec(quay_ns, pg_pod,
        f"psql -U {db_user} -t -c \"SELECT datname FROM pg_database "
        f"WHERE datname NOT IN ('postgres','template0','template1');\"",
        check=False)
    db_name = ""
    for line in db_name_out.splitlines():
        if "quay" in line.lower():
            db_name = line.strip(); break
    if not db_name:
        db_name = "quay"
    log_info(f"Database: {db_name} (user: {db_user})")
    print()

    def sql(query, single=False, check=False):
        flags = "-t -A" if single else "-t"
        escaped = query.replace("'", "'\\''")
        out = oc_exec(quay_ns, pg_pod,
            f"psql -U {db_user} -d {db_name} {flags} -c '{escaped}'", check=check)
        return out.strip() if single else out

    def psql_script(query, timeout=7200):
        if not query.endswith("\n"):
            query += "\n"
        remote = f"psql -U {db_user} -d {db_name} -v ON_ERROR_STOP=1"
        r = subprocess.run(
            ["oc", "exec", "-i", "-n", quay_ns, pg_pod, "--", "bash", "-c", remote],
            input=query, capture_output=True, text=True, timeout=timeout,
        )
        if r.returncode != 0:
            raise RuntimeError(f"psql failed ({r.returncode}):\n{r.stderr}\n{r.stdout}")
        return (r.stdout or "").strip()

    # ─── List orgs ──────────────────────────────────────────────────
    if args.list_orgs:
        log_info(f"Organizations in {db_name}:")
        print(sql("SELECT username FROM public.user WHERE organization = true ORDER BY username;"))
        sys.exit(0)

    # Get org ID
    org_id = sql(f"SELECT id FROM public.user WHERE username = '{org_name}';", single=True)
    if not org_id:
        log_error(f"Organization '{org_name}' not found")
        log_info("Available organizations:")
        print(sql("SELECT username FROM public.user WHERE organization = true;"))
        sys.exit(1)
    log_info(f"Organization: {org_name} (ID: {org_id})")
    print()

    def _count(query):
        v = sql(query, single=True)
        return int(v) if v and v.isdigit() else 0

    _ROBOT_PREFIX = ("split_part(replace(u.username, 'robot$', ''), '+', 1) = '"
                     + org_name + "'")
    repo_count = _count(f"SELECT count(*) FROM repository WHERE namespace_user_id = {org_id};")
    tag_count = _count(
        f"SELECT count(*) FROM tag t JOIN repository r ON r.id = t.repository_id "
        f"WHERE r.namespace_user_id = {org_id};")
    mirror_count = _count(
        f"SELECT count(*) FROM repomirrorconfig WHERE repository_id IN "
        f"(SELECT id FROM repository WHERE namespace_user_id = {org_id});")
    org_blobs = _count(
        f"SELECT count(DISTINCT i.id) FROM imagestorage i "
        f"JOIN manifestblob mb ON mb.blob_id = i.id "
        f"JOIN manifest m ON m.id = mb.manifest_id "
        f"JOIN repository r ON r.id = m.repository_id "
        f"WHERE r.namespace_user_id = {org_id};")
    robots_total = _count("SELECT count(DISTINCT robot_account_id) FROM robotaccountmetadata;")
    robots_org = _count(
        "SELECT count(DISTINCT ram.robot_account_id) FROM robotaccountmetadata ram "
        f"JOIN \"user\" u ON u.id = ram.robot_account_id WHERE {_ROBOT_PREFIX};")
    all_blobs = _count("SELECT count(*) FROM imagestorage;")
    quota_bytes = int(sql(
        f"SELECT COALESCE(size_bytes, 0) FROM quotanamespacesize "
        f"WHERE namespace_user_id = {org_id};", single=True) or "0")
    quota_gb = quota_bytes // (1024**3)

    print(f"Repositories: {repo_count}")
    print(f"Tags: {tag_count}")
    print(f"Mirror configs: {mirror_count}")
    print(f"Quota: {quota_gb} GB ({quota_bytes} bytes)")
    print(f"Blobs (in '{org_name}'): {org_blobs}   Blobs (all orgs): {all_blobs}")
    print(f"Robot accounts kept: {robots_org} in '{org_name}' "
          f"({robots_total} total across all orgs)")

    if not args.execute:
        print()
        print(f"[DRY-RUN] Use --execute to delete {repo_count} repositories in one transaction.")
        print("          Foreign keys are read from this database, including mirror")
        print("          config, pull statistics, and tag notifications.")
        print("          Blob rows use manifestblob.blob_id and uploadedblob.blob_id.")
        print("          Placement and signature rows use storage_id.")
        print("          Recorded namespace usage is set to 0. The quota limit is kept.")
        print("          Robot accounts and blobs shared with other orgs are never deleted.")
        rlist = sql(
            "SELECT ram.robot_account_id || '  ' || u.username "
            "FROM robotaccountmetadata ram JOIN \"user\" u ON u.id = ram.robot_account_id "
            f"WHERE {_ROBOT_PREFIX} ORDER BY 1;")
        if rlist:
            print("          Robot accounts that will be preserved:")
            for line in rlist.splitlines():
                print(f"            {line}")
        if args.s3_cleanup:
            print("          --s3-cleanup removes S3 objects no remaining repository uses.")
        sys.exit(0)

    print()
    print("=== DELETING REPOSITORIES ===")
    psql_script(org_flush_sql(org_id))
    remaining = sql(f"SELECT COUNT(*) FROM repository WHERE namespace_user_id = {org_id};",
                    single=True)
    new_quota = sql(f"SELECT COALESCE(size_bytes, 0) FROM quotanamespacesize "
                    f"WHERE namespace_user_id = {org_id};", single=True)
    print(f"Remaining repositories: {remaining}")
    print(f"Recorded usage: {new_quota} bytes")

    after_robots = _count("SELECT count(DISTINCT robot_account_id) FROM robotaccountmetadata;")
    after_all_blobs = _count("SELECT count(*) FROM imagestorage;")
    if after_robots == robots_total:
        log_info(f"Robot accounts intact: {after_robots} total (unchanged)")
    else:
        log_warn(f"ROBOT COUNT CHANGED {robots_total} -> {after_robots}; "
                 "investigate before re-mirror")
    print(f"Blobs remaining (all orgs): {after_all_blobs} (shared blobs preserved)")

    # ─── S3 cleanup ─────────────────────────────────────────────────
    if args.s3_cleanup:
        print()
        print("=== ODF/S3 STORAGE CLEANUP ===")

        s3_bucket = s3_endpoint = s3_path = ""
        aws_ak = aws_sk = ""

        # Try OBC first
        log_info("Checking for ObjectBucketClaim (ODF-managed storage)...")
        obc_name = oc(f"get obc -n {quay_ns} -o jsonpath='{{.items[0].metadata.name}}'",
                      check=False)
        if obc_name:
            log_info(f"Found ObjectBucketClaim: {obc_name}")
            s3_bucket = oc(f"get cm {obc_name} -n {quay_ns} "
                           f"-o jsonpath='{{.data.BUCKET_NAME}}'", check=False)
            bucket_host = oc(f"get cm {obc_name} -n {quay_ns} "
                             f"-o jsonpath='{{.data.BUCKET_HOST}}'", check=False)
            aws_ak_b64 = oc(f"get secret {obc_name} -n {quay_ns} "
                            f"-o jsonpath='{{.data.AWS_ACCESS_KEY_ID}}'", check=False)
            aws_sk_b64 = oc(f"get secret {obc_name} -n {quay_ns} "
                            f"-o jsonpath='{{.data.AWS_SECRET_ACCESS_KEY}}'", check=False)
            if aws_ak_b64:
                aws_ak = base64.b64decode(aws_ak_b64).decode()
            if aws_sk_b64:
                aws_sk = base64.b64decode(aws_sk_b64).decode()

            s3_route = oc("get route s3 -n openshift-storage "
                          "-o jsonpath='{.spec.host}'", check=False)
            if s3_route:
                s3_endpoint = f"https://{s3_route}"
            elif bucket_host:
                s3_endpoint = f"https://{bucket_host}"
            s3_path = "datastorage/registry"

        # Fallback: Quay config secret
        if not s3_bucket or not s3_endpoint:
            log_info("Extracting S3 config from Quay config secret...")
            config_secret = ""
            secrets_out = oc(f"get secrets -n {quay_ns} -o name", check=False)
            for line in secrets_out.splitlines():
                name = line.replace("secret/", "").strip()
                if "quay" in name.lower() and "config" in name.lower() \
                        and "clair" not in name.lower() and "postgres" not in name.lower():
                    config_secret = name; break
            if not config_secret:
                config_secret = oc(f"get quayregistry -n {quay_ns} "
                                   f"-o jsonpath='{{.items[0].spec.configBundleSecret}}'",
                                   check=False)
            if config_secret:
                config_b64 = oc(f"get secret {config_secret} -n {quay_ns} "
                                f"-o jsonpath='{{.data.config\\.yaml}}'", check=False)
                if config_b64:
                    config_yaml = base64.b64decode(config_b64).decode()
                    s3_cfg = extract_s3_config(config_yaml)
                    if s3_cfg:
                        s3_bucket = s3_bucket or s3_cfg["bucket"]
                        s3_path = s3_path or s3_cfg["path"]
                        s3_endpoint = s3_endpoint or s3_cfg["endpoint"]
                        aws_ak = aws_ak or s3_cfg["access_key"]
                        aws_sk = aws_sk or s3_cfg["secret_key"]

        if not s3_bucket or not s3_endpoint:
            log_error("Could not detect S3/ODF storage configuration")
            sys.exit(1)

        log_info(f"S3 Bucket:   {s3_bucket}")
        log_info(f"S3 Path:     {s3_path}")
        log_info(f"S3 Endpoint: {s3_endpoint}")

        print("Identifying blobs to keep...")
        # blob_id is the manifest and upload link. storage_id belongs only
        # on placement and signature. A failed keep query must abort:
        # an empty keep list would delete every object.
        keep_out = psql_script(keep_checksum_sql(), timeout=600)
        keep_hashes = set()
        for line in keep_out.splitlines():
            h = line.strip().replace("sha256:", "")
            if h:
                keep_hashes.add(h)
        if not keep_hashes:
            log_error("keep-list is empty; refusing to delete (would wipe all blobs)")
            sys.exit(1)
        print(f"Blobs to keep: {len(keep_hashes)}")

        # Executor: prefer boto3 inside the Quay pod (no external deps; same
        # pod/endpoint/creds the integrity-check already uses). NooBaa/ceph pods
        # ship no aws CLI, so boto3-in-pod is the portable default; local aws
        # remains a fallback.
        GC_SCRIPT = r"""
import boto3, botocore, json, sys, urllib3, threading
from concurrent.futures import ThreadPoolExecutor
urllib3.disable_warnings()
cfg = json.load(open('/tmp/_s3gc_creds.json'))
keep = set()
for line in open('/tmp/_s3gc_keep.txt'):
    h = line.strip().replace('sha256:', '')
    if h:
        keep.add(h)
BUCKET, PREFIX = cfg['bucket'], cfg['path']
_local = threading.local()
def _client():
    c = getattr(_local, 'c', None)
    if c is None:
        c = _local.c = boto3.client('s3', endpoint_url=cfg['endpoint'],
            aws_access_key_id=cfg['access_key'],
            aws_secret_access_key=cfg['secret_key'], verify=False)
    return c

def purge(prefix, keep_set=None):
    deleted = [0]
    batch = []
    def flush():
        if not batch:
            return
        objs = [{'Key': k} for k in batch]
        try:
            _client().delete_objects(Bucket=BUCKET, Delete={'Objects': objs, 'Quiet': True})
            deleted[0] += len(batch)
        except Exception as e:
            print('DEL_ERR %s' % e, file=sys.stderr, flush=True)
        del batch[:]
    paginator = _client().get_paginator('list_objects_v2')
    for page in paginator.paginate(Bucket=BUCKET, Prefix=prefix):
        for o in page.get('Contents', []):
            key = o['Key']
            if keep_set is not None and key.rsplit('/', 1)[-1] in keep_set:
                continue
            batch.append(key)
            if len(batch) >= 1000:
                flush()
                if deleted[0] and deleted[0] % 5000 == 0:
                    print('Deleted %d ...' % deleted[0], flush=True)
    flush()
    return deleted[0]

sha_prefix = PREFIX.rstrip('/') + '/sha256/'
print('Listing objects under %s (this may take a while)...' % sha_prefix, flush=True)
total = 0
paginator = _client().get_paginator('list_objects_v2')
for page in paginator.paginate(Bucket=BUCKET, Prefix=sha_prefix):
    total += len(page.get('Contents', []))
print('Total S3 objects: %d' % total, flush=True)
deleted = purge(sha_prefix, keep)
print('Orphaned blobs deleted: %d' % deleted, flush=True)
up = purge(PREFIX.rstrip('/') + '/uploads/', None)
if up:
    print('Upload objects cleaned: %d' % up, flush=True)
print('GC_DONE %d' % deleted, flush=True)
"""

        import tempfile
        quay_app_pod = ""
        names = oc(f"get pods -n {quay_ns} -l quay-component=quay-app -o name", check=False)
        for n in names.splitlines():
            pod = n.split("/")[-1].strip()
            if not pod:
                continue
            phase = oc(f"get pod {pod} -n {quay_ns} -o jsonpath='{{.status.phase}}'",
                       check=False)
            if phase.strip() == "Running":
                quay_app_pod = pod
                break

        creds = {"bucket": s3_bucket, "path": s3_path, "endpoint": s3_endpoint,
                 "access_key": aws_ak, "secret_key": aws_sk}

        if quay_app_pod:
            log_info(f"Using boto3 inside Quay pod: {quay_app_pod}")
            cf = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
            json.dump(creds, cf); cf.close()
            kf = tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False)
            kf.write("\n".join(keep_hashes)); kf.close()
            sf = tempfile.NamedTemporaryFile("w", suffix=".py", delete=False)
            sf.write(GC_SCRIPT); sf.close()
            try:
                run(f"oc cp {cf.name} {quay_ns}/{quay_app_pod}:/tmp/_s3gc_creds.json")
                run(f"oc cp {kf.name} {quay_ns}/{quay_app_pod}:/tmp/_s3gc_keep.txt")
                run(f"oc cp {sf.name} {quay_ns}/{quay_app_pod}:/tmp/_s3gc_script.py")
                rc = subprocess.run(
                    ["oc", "exec", "-i", "-n", quay_ns, quay_app_pod, "--",
                     "python3", "/tmp/_s3gc_script.py"], timeout=7200).returncode
                if rc != 0:
                    log_error(f"in-pod GC exited rc={rc}")
                    sys.exit(1)
            finally:
                for _f in (cf.name, kf.name, sf.name):
                    try:
                        os.unlink(_f)
                    except OSError:
                        pass
        elif subprocess.run("command -v aws", shell=True, capture_output=True).returncode == 0:
            log_info("Quay pod boto3 path unavailable; using local aws CLI")
            env = {**os.environ, "AWS_ACCESS_KEY_ID": aws_ak,
                   "AWS_SECRET_ACCESS_KEY": aws_sk}
            print("Listing S3 objects (this may take a while)...")
            s3_out = run(f"aws s3 ls 's3://{s3_bucket}/{s3_path}/sha256/' --recursive "
                         f"--endpoint-url '{s3_endpoint}' --no-verify-ssl",
                         check=True, timeout=3600, env=env)
            s3_paths = [p.split()[3] for p in s3_out.splitlines() if len(p.split()) >= 4]
            orphans = [p for p in s3_paths if p.rsplit("/", 1)[-1] not in keep_hashes]
            print(f"Orphaned blobs: {len(orphans)}")
            deleted = 0
            for path in orphans:
                run(f"aws s3 rm 's3://{s3_bucket}/{path}' "
                    f"--endpoint-url '{s3_endpoint}' --no-verify-ssl",
                    check=False, timeout=300, env=env)
                deleted += 1
                if deleted % 500 == 0:
                    print(f"  Deleted {deleted} / {len(orphans)}", flush=True)
            run(f"aws s3 rm 's3://{s3_bucket}/{s3_path}/uploads/' --recursive "
                f"--endpoint-url '{s3_endpoint}' --no-verify-ssl",
                check=False, timeout=3600, env=env)
            print(f"  Deleted {deleted} objects total")
        else:
            log_error("No boto3 in Quay pod and no local aws CLI; cannot clean S3")
            sys.exit(1)
    else:
        print()
        print("=== DONE ===")
        print("NOTE: ODF/S3 blobs not cleaned. Use --s3-cleanup to remove orphaned blobs.")


if __name__ == "__main__":
    main()
