"""One transaction that removes an organization from Quay 3.15 or 3.16.

Both versions store blob links as manifestblob.blob_id and
uploadedblob.blob_id. Placement and signature rows use storage_id.
The statement checks those columns and aborts if a table has a different
shape, instead of deleting by a column that is not there.

Child tables are discovered from foreign keys, so tables that are empty
on one registry (mirror config, pull statistics, tag notifications) are
still cleared when they have rows.
"""

EMPTY_LAYER = "a3ed95caeb02ffe68cdd9fd84406680ae93d633cb16422d00e8a7c22955b46d4"

ORPHAN_WHERE = f"""
NOT EXISTS (SELECT 1 FROM manifestblob m WHERE m.blob_id = i.id)
AND NOT EXISTS (SELECT 1 FROM uploadedblob u WHERE u.blob_id = i.id)
AND NOT EXISTS (SELECT 1 FROM apprblob a WHERE a.digest = i.content_checksum)
AND COALESCE(i.content_checksum, '') <> 'sha256:{EMPTY_LAYER}'
AND NOT EXISTS (
    SELECT 1 FROM imagestorage i2
    WHERE i2.content_checksum = i.content_checksum
      AND i2.id <> i.id
      AND (
          EXISTS (SELECT 1 FROM manifestblob m WHERE m.blob_id = i2.id)
          OR EXISTS (SELECT 1 FROM uploadedblob u WHERE u.blob_id = i2.id)
      )
)
"""


def org_flush_sql(org_id):
    org_id = int(org_id)
    empty = "sha256:" + EMPTY_LAYER
    return f"""
BEGIN;

CREATE TEMP TABLE org_repos ON COMMIT DROP AS
SELECT id FROM repository WHERE namespace_user_id = {org_id};

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name = 'manifestblob'
          AND column_name = 'blob_id'
    ) OR NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name = 'uploadedblob'
          AND column_name = 'blob_id'
    ) THEN
        RAISE EXCEPTION
            'manifestblob.blob_id or uploadedblob.blob_id is missing; this flush supports Quay 3.15 and 3.16';
    END IF;
    IF EXISTS (
        SELECT 1 FROM information_schema.tables
        WHERE table_schema = 'public' AND table_name = 'imagestorageplacement'
    ) AND NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name = 'imagestorageplacement'
          AND column_name = 'storage_id'
    ) THEN
        RAISE EXCEPTION
            'imagestorageplacement.storage_id is missing; this flush supports Quay 3.15 and 3.16';
    END IF;
    IF EXISTS (
        SELECT 1 FROM information_schema.tables
        WHERE table_schema = 'public' AND table_name = 'imagestoragesignature'
    ) AND NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name = 'imagestoragesignature'
          AND column_name = 'storage_id'
    ) THEN
        RAISE EXCEPTION
            'imagestoragesignature.storage_id is missing; this flush supports Quay 3.15 and 3.16';
    END IF;

    IF EXISTS (
        SELECT 1 FROM information_schema.tables
        WHERE table_schema = 'public' AND table_name = 'tagnotificationsuccess'
    ) THEN
        DELETE FROM tagnotificationsuccess tns
        WHERE tns.tag_id IN (
                SELECT t.id FROM tag t JOIN org_repos o ON o.id = t.repository_id)
           OR tns.notification_id IN (
                SELECT n.id FROM repositorynotification n
                JOIN org_repos o ON o.id = n.repository_id);
    END IF;

    IF EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name = 'tag'
          AND column_name = 'linked_tag_id'
    ) THEN
        UPDATE tag SET linked_tag_id = NULL
        WHERE repository_id IN (SELECT id FROM org_repos)
           OR linked_tag_id IN (
                SELECT t.id FROM tag t JOIN org_repos o ON o.id = t.repository_id);
    END IF;

    IF EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name = 'apprtag'
          AND column_name = 'linked_tag_id'
    ) THEN
        UPDATE apprtag SET linked_tag_id = NULL
        WHERE repository_id IN (SELECT id FROM org_repos)
           OR linked_tag_id IN (
                SELECT a.id FROM apprtag a JOIN org_repos o ON o.id = a.repository_id);
    END IF;

    IF EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name = 'repomirrorrule'
          AND column_name = 'left_child_id'
    ) THEN
        UPDATE repomirrorrule
        SET left_child_id = NULL, right_child_id = NULL
        WHERE repository_id IN (SELECT id FROM org_repos);
    END IF;

    IF EXISTS (
        SELECT 1 FROM information_schema.tables
        WHERE table_schema = 'public' AND table_name = 'repomirrorconfig'
    ) THEN
        DELETE FROM repomirrorconfig
        WHERE repository_id IN (SELECT id FROM org_repos);
    END IF;
    IF EXISTS (
        SELECT 1 FROM information_schema.tables
        WHERE table_schema = 'public' AND table_name = 'repomirrorrule'
    ) THEN
        DELETE FROM repomirrorrule
        WHERE repository_id IN (SELECT id FROM org_repos);
    END IF;
    IF EXISTS (
        SELECT 1 FROM information_schema.tables
        WHERE table_schema = 'public' AND table_name = 'repositorybuild'
    ) THEN
        DELETE FROM repositorybuild
        WHERE repository_id IN (SELECT id FROM org_repos);
    END IF;
END $$;

DO $$
DECLARE
    rec record;
    skip text[] := ARRAY[
        'manifest', 'repomirrorconfig', 'repomirrorrule', 'repositorybuild'];
BEGIN
    FOR rec IN
        SELECT DISTINCT c.relname AS table_name
        FROM pg_constraint con
        JOIN pg_class c ON c.oid = con.conrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum = ANY (con.conkey)
        WHERE con.contype = 'f'
          AND con.confrelid = 'repository'::regclass
          AND n.nspname = 'public'
          AND a.attname = 'repository_id'
          AND c.relname <> ALL (skip)
    LOOP
        EXECUTE format(
            'DELETE FROM %I WHERE repository_id IN (SELECT id FROM org_repos)',
            rec.table_name);
    END LOOP;

    FOR rec IN
        SELECT c.relname AS table_name, a.attname AS col
        FROM pg_constraint con
        JOIN pg_class c ON c.oid = con.conrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum = con.conkey[1]
        WHERE con.contype = 'f'
          AND con.confrelid = 'manifest'::regclass
          AND n.nspname = 'public'
          AND array_length(con.conkey, 1) = 1
    LOOP
        EXECUTE format(
            'DELETE FROM %I WHERE %I IN ('
            'SELECT m.id FROM manifest m JOIN org_repos o ON o.id = m.repository_id)',
            rec.table_name, rec.col);
    END LOOP;
END $$;

DELETE FROM manifest WHERE repository_id IN (SELECT id FROM org_repos);
DELETE FROM repository WHERE id IN (SELECT id FROM org_repos);

DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name = 'imagestorageplacement'
          AND column_name = 'storage_id'
    ) THEN
        DELETE FROM imagestorageplacement p
        USING imagestorage i
        WHERE p.storage_id = i.id
          AND NOT EXISTS (SELECT 1 FROM manifestblob mb WHERE mb.blob_id = i.id)
          AND NOT EXISTS (SELECT 1 FROM uploadedblob u WHERE u.blob_id = i.id)
          AND NOT EXISTS (
              SELECT 1 FROM apprblob a WHERE a.digest = i.content_checksum)
          AND COALESCE(i.content_checksum, '') <> '{empty}';
    END IF;
    IF EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name = 'imagestoragesignature'
          AND column_name = 'storage_id'
    ) THEN
        DELETE FROM imagestoragesignature s
        USING imagestorage i
        WHERE s.storage_id = i.id
          AND NOT EXISTS (SELECT 1 FROM manifestblob mb WHERE mb.blob_id = i.id)
          AND NOT EXISTS (SELECT 1 FROM uploadedblob u WHERE u.blob_id = i.id)
          AND NOT EXISTS (
              SELECT 1 FROM apprblob a WHERE a.digest = i.content_checksum)
          AND COALESCE(i.content_checksum, '') <> '{empty}';
    END IF;
END $$;

DELETE FROM imagestorage i
WHERE NOT EXISTS (SELECT 1 FROM manifestblob mb WHERE mb.blob_id = i.id)
  AND NOT EXISTS (SELECT 1 FROM uploadedblob u WHERE u.blob_id = i.id)
  AND NOT EXISTS (SELECT 1 FROM apprblob a WHERE a.digest = i.content_checksum)
  AND COALESCE(i.content_checksum, '') <> '{empty}'
  AND NOT EXISTS (
      SELECT 1 FROM imagestorage i2
      WHERE i2.content_checksum = i.content_checksum
        AND i2.id <> i.id
        AND (
            EXISTS (SELECT 1 FROM manifestblob mb WHERE mb.blob_id = i2.id)
            OR EXISTS (SELECT 1 FROM uploadedblob u WHERE u.blob_id = i2.id)
        )
  );

UPDATE quotanamespacesize
SET size_bytes = 0,
    backfill_start_ms = NULL,
    backfill_complete = true
WHERE namespace_user_id = {org_id};

COMMIT;
"""


def keep_checksum_sql():
    """Digests that still belong to a remaining repository, plus the empty layer."""
    return f"""
SELECT DISTINCT replace(checksum, 'sha256:', '')
FROM (
    SELECT i.content_checksum AS checksum
    FROM imagestorage i
    WHERE i.id IN (
        SELECT blob_id FROM manifestblob
        UNION
        SELECT blob_id FROM uploadedblob
    )
    UNION
    SELECT digest FROM apprblob WHERE digest IS NOT NULL
    UNION
    SELECT 'sha256:{EMPTY_LAYER}'
) kept
WHERE checksum IS NOT NULL
"""
