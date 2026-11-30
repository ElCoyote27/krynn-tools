#!/usr/bin/env python3
"""
Flush organization repositories from RHEL-based Quay (container deployment).

Connects via SSH and auto-detects PostgreSQL container, database, Quay
container, and S3 config.  Default is dry-run; pass --execute to delete.

This removes an organization and every blob that becomes unreferenced.
To reclaim S3 space while keeping live repositories, use rhel-quay-s3-gc.py.

Usage:
  python3 rhel-quay-flush.py cquay3                          # dry-run
  python3 rhel-quay-flush.py cquay3 --org ocp4 --execute     # delete repos
  python3 rhel-quay-s3-gc.py cquay3                          # reclaim unlinked blobs only

Requirements:
  - SSH access with passwordless sudo to the target host
  - For --s3-cleanup: aws CLI (locally or on remote host)
"""

import argparse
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


def ssh(host, cmd, check=True, timeout=300, input_text=None):
    """Run cmd on the remote host. cmd is one remote-shell string, not local-shell quoted."""
    r = subprocess.run(
        ["ssh", host, cmd],
        input=input_text, capture_output=True, text=True, timeout=timeout,
    )
    ssh.last_stderr = (r.stderr or "").strip()
    if check and r.returncode != 0:
        raise RuntimeError(
            f"ssh {host} failed ({r.returncode}): {cmd}\n{ssh.last_stderr}")
    return (r.stdout or "").strip()


ssh.last_stderr = ""


def ssh_psql(host, pg_ct, db_user, db_name, query, single=False, timeout=300):
    flags = "-t -A" if single else "-t"
    remote = (
        f"sudo podman exec -i {pg_ct} psql -U {db_user} -d {db_name} "
        f"{flags} -v ON_ERROR_STOP=1"
    )
    if not query.endswith("\n"):
        query += "\n"
    out = ssh(host, remote, check=True, timeout=timeout, input_text=query)
    return out.strip() if single else out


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


def read_quay_config(ssh_host):
    """Read config.yaml from the Quay container or host paths."""
    # Find quay container
    quay_ct = ssh(ssh_host,
        "sudo podman ps --format '{{.Names}}' "
        "| grep -iE '^quay$|quay-app|quay-registry' "
        "| grep -v postgres | grep -v redis | grep -v clair | head -1",
        check=False)
    if not quay_ct:
        quay_ct = ssh(ssh_host,
            "sudo podman ps --format '{{.Names}} {{.Image}}' "
            "| grep -iE 'quay/quay-rhel[89]' | awk '{print $1}' | head -1",
            check=False)

    config_text = ""
    if quay_ct:
        for cpath in ("/conf/stack/config.yaml",
                      "/quay-registry/conf/stack/config.yaml",
                      "/config/config.yaml"):
            config_text = ssh(ssh_host,
                f"sudo podman exec {quay_ct} cat {cpath}", check=False)
            if config_text:
                break

    if not config_text:
        for hpath in ("/data/config/config.yaml",
                      "/opt/quay/config/config.yaml",
                      "/etc/quay/config.yaml"):
            config_text = ssh(ssh_host, f"sudo cat {hpath}", check=False)
            if config_text:
                break

    return config_text


def main():
    parser = argparse.ArgumentParser(
        description="Flush organization repositories from RHEL-based Quay")
    parser.add_argument("host", help="SSH target (alias, hostname, user@host)")
    parser.add_argument("--org", default=os.environ.get("ORG_NAME", "ocp4"),
                        help="Organization to flush (default: ocp4)")
    parser.add_argument("--list-orgs", action="store_true",
                        help="List organizations and exit")
    parser.add_argument("--execute", action="store_true",
                        help="Execute flush (default: dry-run)")
    parser.add_argument("--s3-cleanup", action="store_true",
                        help="Also cleanup orphaned S3 blobs")
    args = parser.parse_args()

    ssh_host = args.host
    org_name = args.org

    print(f"=== Quay {org_name} Organization Flush (RHEL) ===")
    print()
    log_info(f"Host: {ssh_host}")
    print()

    # ─── Detect PostgreSQL container ────────────────────────────────
    log_info("Detecting PostgreSQL container...")
    pg_ct = ssh(ssh_host,
        "sudo podman ps --format '{{.Names}}' "
        "| grep -iE 'postgresql-quay|postgres.*quay' | head -1", check=False)
    if not pg_ct:
        pg_ct = ssh(ssh_host,
            "sudo podman ps --format '{{.Names}}' "
            "| grep -iE 'postgres|pgsql|postgresql' | grep -v clair | head -1",
            check=False)
    if not pg_ct:
        if ssh.last_stderr:
            log_error(ssh.last_stderr.splitlines()[-1])
        log_error(f"Could not find PostgreSQL container on {ssh_host}")
        sys.exit(1)
    log_info(f"PostgreSQL container: {pg_ct}")

    # Detect database
    db_name_out = ssh(ssh_host,
        f"sudo podman exec {pg_ct} psql -U postgres -t "
        f"-c 'SELECT datname FROM pg_database;'", check=False)
    db_name = ""
    for line in db_name_out.splitlines():
        if "quay" in line.lower():
            db_name = line.strip(); break
    if not db_name:
        db_name = "quay"

    db_user_out = ssh(ssh_host,
        f"sudo podman exec {pg_ct} psql -U postgres -t "
        f"-c 'SELECT usename FROM pg_user;'", check=False)
    db_user = ""
    for line in db_user_out.splitlines():
        if "quay" in line.lower():
            db_user = line.strip(); break
    if not db_user:
        db_user = "quayuser"
    log_info(f"Database: {db_name}, User: {db_user}")

    def sql(query, single=False, timeout=300):
        return ssh_psql(ssh_host, pg_ct, db_user, db_name, query,
                        single=single, timeout=timeout)

    # ─── List orgs ──────────────────────────────────────────────────
    if args.list_orgs:
        log_info(f"Organizations in {db_name}:")
        print(sql('SELECT username FROM "user" WHERE organization = true ORDER BY username;'))
        sys.exit(0)

    # Get org ID
    org_id = sql(f"SELECT id FROM \"user\" WHERE username = '{org_name}';", single=True)
    if not org_id:
        log_error(f"Organization '{org_name}' not found")
        log_info("Available organizations:")
        print(sql('SELECT username FROM "user" WHERE organization = true;'))
        sys.exit(1)

    log_info(f"Organization: {org_name} (ID: {org_id})")
    print()

    repo_count = int(sql(f"SELECT COUNT(*) FROM repository WHERE namespace_user_id = {org_id};",
                         single=True) or "0")
    quota_bytes = int(sql(
        f"SELECT COALESCE(size_bytes, 0) FROM quotanamespacesize "
        f"WHERE namespace_user_id = {org_id};", single=True) or "0")

    print(f"Repositories: {repo_count}")
    print(f"Quota: {quota_bytes // 1024**3} GB ({quota_bytes} bytes)")

    if not args.execute:
        print()
        print(f"[DRY-RUN] Use --execute to delete {repo_count} repositories in one transaction.")
        print("          Foreign keys are read from this database, including mirror")
        print("          config, pull statistics, and tag notifications.")
        print("          Blob rows use manifestblob.blob_id and uploadedblob.blob_id.")
        print("          Placement and signature rows use storage_id.")
        print("          Recorded namespace usage is set to 0. The quota limit is kept.")
        if args.s3_cleanup:
            print("          --s3-cleanup removes S3 objects no remaining repository uses.")
        sys.exit(0)

    print()
    print("=== DELETING REPOSITORIES ===")
    sql(org_flush_sql(org_id), timeout=7200)
    remaining = sql(f"SELECT COUNT(*) FROM repository WHERE namespace_user_id = {org_id};",
                    single=True)
    new_quota = sql(f"SELECT COALESCE(size_bytes, 0) FROM quotanamespacesize "
                    f"WHERE namespace_user_id = {org_id};", single=True)
    print(f"Remaining repositories: {remaining}")
    print(f"Recorded usage: {new_quota} bytes")

    # ─── S3 cleanup ─────────────────────────────────────────────────
    if args.s3_cleanup:
        print()
        print("=== S3 CLEANUP ===")

        config_text = read_quay_config(ssh_host)
        if not config_text:
            log_error(f"Could not read Quay config from {ssh_host}")
            sys.exit(1)

        s3 = extract_s3_config(config_text)
        if not s3 or not s3["bucket"] or not s3["endpoint"]:
            log_error("S3 config incomplete")
            sys.exit(1)

        log_info(f"S3 Bucket:   {s3['bucket']}")
        log_info(f"S3 Path:     {s3['path']}")
        log_info(f"S3 Endpoint: {s3['endpoint']}")

        # Find aws CLI
        aws_cmd = ""
        if subprocess.run("command -v aws", shell=True, capture_output=True).returncode == 0:
            aws_cmd = "aws"
            log_info("Using local aws CLI")
        elif subprocess.run(f"ssh {ssh_host} command -v aws",
                            shell=True, capture_output=True).returncode == 0:
            aws_cmd = f"ssh {ssh_host} aws"
            log_info(f"Using aws CLI on {ssh_host}")
        else:
            log_error("aws CLI not found locally or on remote host")
            sys.exit(1)

        env = {**os.environ,
               "AWS_ACCESS_KEY_ID": s3["access_key"],
               "AWS_SECRET_ACCESS_KEY": s3["secret_key"]}

        def aws(args, timeout=300, check=False):
            if aws_cmd == "aws":
                return run(f"aws {args}", check=check, timeout=timeout, env=env)
            script = (
                "export AWS_ACCESS_KEY_ID=" + shlex.quote(s3["access_key"]) + "\n"
                "export AWS_SECRET_ACCESS_KEY=" + shlex.quote(s3["secret_key"]) + "\n"
                "aws " + args + "\n"
            )
            return ssh(ssh_host, "bash -s", check=check, timeout=timeout, input_text=script)

        def delete_object_batch(keys):
            """Delete up to one S3 batch. Quiet mode returns only per-key errors."""
            payload = json.dumps(
                {"Objects": [{"Key": key} for key in keys], "Quiet": True})
            bucket = shlex.quote(s3["bucket"])
            endpoint = shlex.quote(s3["endpoint"])
            if aws_cmd == "aws":
                fd, name = tempfile.mkstemp(prefix="quay-s3-del-", suffix=".json")
                try:
                    with os.fdopen(fd, "w") as handle:
                        handle.write(payload)
                    return run(
                        f"aws s3api delete-objects --bucket {bucket} "
                        f"--delete file://{name} --endpoint-url {endpoint} "
                        f"--no-verify-ssl",
                        check=True, timeout=300, env=env)
                finally:
                    os.unlink(name)
            script = (
                "export AWS_ACCESS_KEY_ID=" + shlex.quote(s3["access_key"]) + "\n"
                "export AWS_SECRET_ACCESS_KEY=" + shlex.quote(s3["secret_key"]) + "\n"
                "tmp=$(mktemp)\n"
                "cat > \"$tmp\" <<'EOF'\n" + payload + "\nEOF\n"
                f"aws s3api delete-objects --bucket {bucket} "
                f"--delete file://\"$tmp\" --endpoint-url {endpoint} "
                f"--no-verify-ssl\n"
                "rc=$?\n"
                "rm -f \"$tmp\"\n"
                "exit $rc\n"
            )
            return ssh(ssh_host, "bash -s", check=True, timeout=300, input_text=script)

        print("Identifying blobs to keep...")
        keep_out = sql(keep_checksum_sql(), timeout=600)
        keep_hashes = set()
        for line in keep_out.splitlines():
            h = line.strip().replace("sha256:", "")
            if h:
                keep_hashes.add(h)
        print(f"Blobs to keep: {len(keep_hashes)}")

        print("Listing S3 objects...")
        s3_out = aws(
            f"s3 ls 's3://{s3['bucket']}/{s3['path']}/sha256/' --recursive "
            f"--endpoint-url '{s3['endpoint']}' --no-verify-ssl",
            timeout=3600, check=True)
        s3_paths = []
        s3_hashes = set()
        for line in s3_out.splitlines():
            parts = line.split()
            if len(parts) >= 4:
                path = parts[3]
                s3_paths.append(path)
                s3_hashes.add(path.rsplit("/", 1)[-1])
        print(f"Total S3 objects: {len(s3_paths)}")

        orphan_hashes = s3_hashes - keep_hashes
        print(f"Orphaned blobs: {len(orphan_hashes)}")

        if not orphan_hashes:
            print("No orphaned blobs to delete.")
        else:
            delete_paths = [p for p in s3_paths if p.rsplit("/", 1)[-1] in orphan_hashes]
            batch_size = 500
            print(f"Deleting {len(delete_paths)} orphaned objects "
                  f"in batches of {batch_size}...")
            deleted = 0
            failed = 0
            for start in range(0, len(delete_paths), batch_size):
                chunk = delete_paths[start:start + batch_size]
                out = delete_object_batch(chunk)
                errors = []
                if out:
                    try:
                        errors = json.loads(out).get("Errors") or []
                    except json.JSONDecodeError:
                        errors = []
                failed += len(errors)
                deleted += len(chunk) - len(errors)
                for err in errors[:5]:
                    log_warn(f"{err.get('Key', '')}: {err.get('Message', '')}")
                print(f"  Deleted {deleted} / {len(delete_paths)}", flush=True)
            print(f"  Deleted {deleted} objects, {failed} failed")
            if failed:
                log_warn("Some deletes failed. Re-run --s3-cleanup to retry.")

            aws(f"s3 rm 's3://{s3['bucket']}/{s3['path']}/uploads/' --recursive "
                f"--endpoint-url '{s3['endpoint']}' --no-verify-ssl",
                timeout=3600, check=True)
            log_info("Upload objects cleaned")
    else:
        print()
        print("=== DONE ===")
        print("NOTE: S3 blobs not deleted. Use --s3-cleanup to clean orphaned blobs.")


if __name__ == "__main__":
    main()
