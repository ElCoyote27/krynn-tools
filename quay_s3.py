"""Shared S3/ODF storage helpers for Quay tooling.

Centralises the DISTRIBUTED_STORAGE_CONFIG parser that was copy-pasted
across 6 scripts. YAML path is preferred; regex fallback keeps the
dependency on PyYAML optional.

No secrets are logged. Endpoint/bucket/path only.
"""

import re

try:
    import yaml  # type: ignore
    HAS_YAML = True
except ImportError:
    yaml = None
    HAS_YAML = False


def extract_s3_config(config_yaml: str):
    """Parse Quay config.yaml and return S3 storage parameters.

    Returns dict with keys access_key, secret_key, bucket, path, endpoint
    or None if DISTRIBUTED_STORAGE_CONFIG is absent.
    """
    if HAS_YAML:
        try:
            cfg = yaml.safe_load(config_yaml)  # type: ignore
        except Exception:
            return _extract_s3_regex(config_yaml)
        dist = cfg.get("DISTRIBUTED_STORAGE_CONFIG", {}) if isinstance(cfg, dict) else {}
        if not dist:
            return None
        name = list(dist.keys())[0]
        entry = dist[name]
        params = entry[1] if isinstance(entry, list) and len(entry) > 1 else entry
        if not isinstance(params, dict):
            return None
        return _params_to_cfg(params)

    return _extract_s3_regex(config_yaml)


def _params_to_cfg(params: dict) -> dict:
    ak = params.get("access_key", params.get("s3_access_key", ""))
    sk = params.get("secret_key", params.get("s3_secret_key", ""))
    bucket = params.get("bucket_name", params.get("s3_bucket", ""))
    sp = params.get("storage_path", "/datastorage/registry").lstrip("/")
    host = params.get("hostname", params.get("host", ""))
    port = str(params.get("port", ""))
    secure = str(params.get("is_secure", "true")).lower() in ("true", "yes", "1")
    endpoint = f"{'https' if secure else 'http'}://{host}"
    if port and port not in ("443", "80", ""):
        endpoint += f":{port}"
    return {
        "access_key": ak,
        "secret_key": sk,
        "bucket": bucket,
        "path": sp,
        "endpoint": endpoint,
    }


def _extract_s3_regex(config_yaml: str):
    import re
    params = {}
    in_storage = in_s3 = False
    for line in config_yaml.splitlines():
        s = line.strip().lstrip("- ")
        if s.startswith("DISTRIBUTED_STORAGE_CONFIG"):
            in_storage = True
            continue
        if in_storage and line and not line[0].isspace() and ":" in s:
            in_storage = in_s3 = False
            continue
        if in_storage and any(t in s for t in ("S3Storage", "RadosGWStorage", "RHOCSStorage")):
            in_s3 = True
            continue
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
    if port and port not in ("443", "80", ""):
        endpoint += f":{port}"
    return {
        "access_key": params.get("access_key", params.get("s3_access_key", "")),
        "secret_key": params.get("secret_key", params.get("s3_secret_key", "")),
        "bucket": params.get("s3_bucket", params.get("bucket_name", "")),
        "path": params.get("storage_path", "/datastorage/registry").lstrip("/"),
        "endpoint": endpoint,
    }
