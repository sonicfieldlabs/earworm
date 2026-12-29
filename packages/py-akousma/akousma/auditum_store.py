"""Durable host policy and transactional import of verified Auditum snapshots."""
from __future__ import annotations

import json
import sqlite3
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

import auditum
from auditum.graph import active, instant

from . import auditum_bridge as bridge


class StoreConnection(sqlite3.Connection):
    """Check object reachability after the outer SQLite transaction finishes."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.pending = set()
        self._callbacks = {}
        # The marker participates in SQLite savepoints, unlike a Python list.
        super().execute("CREATE TEMP TABLE after_commit (token INTEGER PRIMARY KEY)")

    def defer_after_commit(self, callback):
        """Run a reachability-checked cleanup only after its transaction commits."""
        if not self.in_transaction:
            raise RuntimeError("Cleanup requires a transaction")
        token = len(self._callbacks) + 1
        super().execute("INSERT INTO temp.after_commit VALUES (?)", (token,))
        self._callbacks[token] = callback

    def defer_cleanup(self, path, kind):
        self.pending.add((path, kind))

    def _finish(self):
        if self.in_transaction or not (self.pending or self._callbacks):
            return
        # Serialize the final reachability check with other store writers.
        super().execute("BEGIN IMMEDIATE")
        try:
            for path, kind in self.pending:
                if path.is_symlink() or not path.is_file() or path.resolve() != path:
                    continue
                if kind == "archive":
                    used = super().execute(
                        "SELECT 1 FROM auditum_records WHERE archive_sha256=? OR archive_path=?",
                        (path.stem, "/".join(path.parts[-3:])),
                    ).fetchone()
                else:
                    used = super().execute(
                        """SELECT 1 FROM akousmata WHERE json_extract(record,'$.audio.uri')=?
                           OR content_hash IN (?,?)""",
                        ("akousmata://objects/" + path.name, path.stem, "sha256:" + path.stem),
                    ).fetchone()
                if not used:
                    path.unlink(missing_ok=True)
            self.pending.clear()
            for (token,) in super().execute("SELECT token FROM temp.after_commit").fetchall():
                self._callbacks[token]()
            if self._callbacks:
                super().execute("DELETE FROM temp.after_commit")
                self._callbacks.clear()
            super().commit()
        except BaseException:
            super().rollback()
            raise

    def commit(self):
        super().commit()
        self._finish()

    def rollback(self):
        super().rollback()
        self._finish()

    def execute(self, *args, **kwargs):
        result = super().execute(*args, **kwargs)
        if (self.pending or self._callbacks) and not self.in_transaction:
            self._finish()
        return result

    def __exit__(self, *args):
        try:
            return super().__exit__(*args)
        finally:
            self._finish()

    def close(self):
        if self.pending or self._callbacks:
            self.rollback()
        super().close()


class ArchiveStore:
    _visible_archive = """NOT EXISTS (
        SELECT 1 FROM forgetting_receipts AS f
        WHERE f.akousma_id IN (auditum_records.genesis_id, auditum_records.akousma_id)
           OR EXISTS (SELECT 1 FROM json_each(auditum_records.logical_ids_json) AS j
                      WHERE j.value='urn:sfl:akousma:' || f.akousma_id))"""

    def _has_materialization_keys(self):
        return {row["name"] for row in self.conn.execute("PRAGMA table_info(auditum_materialized)")
                if row["pk"]} == {"akousma_id", "genesis_id"}

    def _init_archive_tables(self):
        sql = self.conn.execute
        sql("""CREATE TABLE IF NOT EXISTS auditum_cuts (
            genesis_id TEXT, layer_id TEXT, scope TEXT, targets TEXT NOT NULL,
            PRIMARY KEY(genesis_id,layer_id,scope))""")
        sql("""CREATE TABLE IF NOT EXISTS auditum_revocations (
            genesis_id TEXT, layer_id TEXT, digest TEXT, audience TEXT, created_at TEXT,
            PRIMARY KEY(genesis_id,layer_id,digest,audience))""")
        sql("""CREATE TABLE IF NOT EXISTS auditum_approvals (
            archive_sha256 TEXT, audience TEXT, receipts TEXT NOT NULL, local_snapshot INTEGER NOT NULL,
            PRIMARY KEY(archive_sha256,audience))""")
        sql("""CREATE TABLE IF NOT EXISTS auditum_identities (
            genesis_id TEXT NOT NULL, akousma_id TEXT NOT NULL,
            PRIMARY KEY(genesis_id, akousma_id))""")
        sql("CREATE INDEX IF NOT EXISTS auditum_identity_lookup ON auditum_identities(akousma_id)")
        sql("""INSERT OR IGNORE INTO auditum_identities
               SELECT genesis_id, akousma_id FROM auditum_records WHERE akousma_id IS NOT NULL
               UNION SELECT genesis_id, substr(j.value, length('urn:sfl:akousma:')+1)
               FROM auditum_records, json_each(logical_ids_json) j
               WHERE j.value GLOB 'urn:sfl:akousma:*'""")
        # Clear unverified URN-derived akousma_id links on external Tier 0 archives once
        # auditum_identities has retained them for forgetting and revocation checks.
        for row in sql(
            "SELECT genesis_id, summary_json FROM auditum_records WHERE is_sfl_akousma=0 AND akousma_id IS NOT NULL"
        ).fetchall():
            try:
                summary = json.loads(row[1])
                if isinstance(summary, dict) and summary.get("akousma_id") is not None:
                    summary["akousma_id"] = None
                    sql(
                        "UPDATE auditum_records SET akousma_id=NULL, summary_json=? WHERE genesis_id=?",
                        (json.dumps(summary), row[0]),
                    )
                else:
                    sql("UPDATE auditum_records SET akousma_id=NULL WHERE genesis_id=?", (row[0],))
            except (ValueError, TypeError):
                sql("UPDATE auditum_records SET akousma_id=NULL WHERE genesis_id=?", (row[0],))
        sql("""CREATE TABLE IF NOT EXISTS overlay_target_history (
            akousma_id TEXT, target_sha256 TEXT, fields_json TEXT NOT NULL,
            PRIMARY KEY(akousma_id, target_sha256))""")
        sql("CREATE INDEX IF NOT EXISTS revocation_lookup ON auditum_revocations(digest, genesis_id)")
        seed = not sql("SELECT 1 FROM sqlite_master WHERE type='table' AND name='store_changes'").fetchone()
        sql("""CREATE TABLE IF NOT EXISTS store_changes (
            sequence INTEGER PRIMARY KEY AUTOINCREMENT, event TEXT NOT NULL, akousma_id TEXT, genesis_id TEXT)""")
        if seed:
            sql("""INSERT INTO store_changes(event,akousma_id)
                   SELECT 'record',akousma_id FROM akousmata ORDER BY created_at,akousma_id""")
        for event, table, op, rid, gid in [
            ("record", "akousmata", "INSERT", "new.akousma_id", "NULL"),
            ("overlay", "record_overlays", "INSERT", "new.target_akousma_id", "NULL"),
            ("archive", "auditum_records", "INSERT", "new.akousma_id", "new.genesis_id"),
            ("forget", "akousmata", "DELETE", "old.akousma_id", "NULL"),
            ("forget_archive", "auditum_records", "DELETE", "old.akousma_id", "old.genesis_id"),
        ]:
            sql(f"""CREATE TRIGGER IF NOT EXISTS change_{event} AFTER {op} ON {table}
                    BEGIN INSERT INTO store_changes(event,akousma_id,genesis_id)
                    VALUES ('{event}',{rid},{gid}); END""")

        if not self._has_materialization_keys():
            self._migrate_materialized_media()
        self._backfill_overlay_targets()

    def _migrate_materialized_media(self):
        """Rebuild the derived index under the schema migration's writer lock.

        Older hosts did not identify the origin of a restored object. If
        several SFL encounters match both the record and its local object,
        require their scopes together. Preserve any explicit source already
        recorded by a later host instead of inferring a new one.
        """
        sql = self.conn.execute
        sql("""CREATE TABLE auditum_materialized_next (
            akousma_id TEXT NOT NULL, genesis_id TEXT NOT NULL, digest TEXT NOT NULL,
            PRIMARY KEY(akousma_id, genesis_id))""")
        if sql("PRAGMA table_info(auditum_materialized)").fetchone():
            sql("""INSERT INTO auditum_materialized_next
                   SELECT akousma_id,genesis_id,digest FROM auditum_materialized""")
            sql("DROP TABLE auditum_materialized")
        sql("""INSERT OR IGNORE INTO auditum_materialized_next
               SELECT a.akousma_id,r.genesis_id,json_extract(m.value,'$.sha256')
               FROM auditum_records r JOIN akousmata a ON a.akousma_id=r.akousma_id
               JOIN json_each(r.summary_json,'$.media') m
               WHERE r.is_sfl_akousma=1 AND json_extract(m.value,'$.status')='embedded'
                 AND json_extract(a.record,'$.audio.uri') GLOB
                     'akousmata://objects/' || json_extract(m.value,'$.sha256') || '.*'
                 AND NOT EXISTS (SELECT 1 FROM auditum_materialized_next s WHERE s.akousma_id=a.akousma_id)""")
        sql("ALTER TABLE auditum_materialized_next RENAME TO auditum_materialized")

    def _backfill_overlay_targets(self):
        for row in self.conn.execute("""SELECT a.record, json_group_array(DISTINCT o.target_record_sha256)
                                      FROM record_overlays o JOIN akousmata a ON o.target_akousma_id=a.akousma_id
                                      WHERE NOT EXISTS (SELECT 1 FROM overlay_target_history h
                                         WHERE h.akousma_id=a.akousma_id AND h.target_sha256=o.target_record_sha256)
                                      GROUP BY a.akousma_id"""):
            record = json.loads(row[0])
            missing = set(json.loads(row[1])) - {
                bridge.canonical_legacy_sha256(record), bridge._historical_sha256(record),
            }
            if missing:
                self._recover_overlay_targets(record, missing)

    def change_sequence(self):
        return self.conn.execute("SELECT coalesce(max(sequence),0) FROM store_changes").fetchone()[0]

    def changes_since(self, sequence=0, *, limit=100):
        return [dict(r) for r in self.conn.execute(
            "SELECT * FROM store_changes WHERE sequence>? ORDER BY sequence LIMIT ?", (sequence, limit)
        )]

    @contextmanager
    def write_transaction(self):
        """Join a caller transaction via savepoint or own an immediate transaction."""
        nested = self.conn.in_transaction
        self.conn.execute("SAVEPOINT archive_import" if nested else "BEGIN IMMEDIATE")
        try:
            yield
            if nested:
                self.conn.execute("RELEASE archive_import")
            else:
                self.conn.commit()
        except BaseException:
            if self.conn.in_transaction:
                if nested:
                    self.conn.execute("ROLLBACK TO archive_import")
                    self.conn.execute("RELEASE archive_import")
                else:
                    self.conn.rollback()
            raise

    def _linked_archives(self, rid):
        return self.conn.execute(
            """SELECT genesis_id,archive_sha256 FROM auditum_records
               WHERE genesis_id=? OR akousma_id=? OR EXISTS (SELECT 1 FROM json_each(logical_ids_json) WHERE value=?)""",
            (rid, rid, "urn:sfl:akousma:" + rid),
        ).fetchall()

    def _remove_linked_archives(self, rows):
        for gid, digest in rows:
            self.conn.execute("DELETE FROM auditum_records WHERE genesis_id=?", (gid,))
            self.conn.defer_cleanup(self._archive_path(digest), "archive")

    def _archive_path(self, digest):
        if not bridge._SHA256_HEX_RE.fullmatch(digest):
            raise ValueError("Invalid archive digest")
        return self.auditum_dir / digest[:2] / (digest + ".auditum")

    def _auditum_tombstone_registry(self):
        registry = {}
        for gid, raw in self.conn.execute("SELECT genesis_id,targets FROM auditum_cuts"):
            bag = registry.setdefault(gid, {})
            for key, values in json.loads(raw).items():
                if values:
                    existing = bag.setdefault(key, [])
                    for item in values:
                        if item not in existing:
                            existing.append(item)
        return registry

    def _approved_cuts(self):
        return {tuple(row) for row in self.conn.execute("SELECT genesis_id,layer_id,scope FROM auditum_cuts")}

    def _record_history(self, summary, layers, approved):
        gid = summary["genesis_id"]
        ids = {summary["akousma_id"], *(v.removeprefix("urn:sfl:akousma:") for v in summary["logical_ids"]
                                        if v.startswith("urn:sfl:akousma:"))}
        self.conn.executemany("INSERT OR IGNORE INTO auditum_identities VALUES (?,?)",
                              [(gid, rid) for rid in ids if rid])
        new_policy = False
        for lid, layer in layers.items():
            scope = layer.get("scope", "encounter")
            if layer["kind"] == "forgetting" and (gid, lid, scope) in approved:
                targets = {
                    key: list(layer.get(key) or ())
                    for key in (
                        "pruned_layer_ids",
                        "pruned_media_sha256",
                        "pruned_disclosure_ids",
                        "pruned_feature_sha256",
                    )
                }
                existing_row = self.conn.execute(
                    "SELECT targets FROM auditum_cuts WHERE genesis_id=? AND layer_id=? AND scope=?",
                    (gid, lid, scope),
                ).fetchone()
                if existing_row is None:
                    self.conn.execute(
                        "INSERT INTO auditum_cuts VALUES (?,?,?,?)",
                        (gid, lid, scope, json.dumps(targets)),
                    )
                    new_policy = True
                else:
                    prev_targets = json.loads(existing_row[0])
                    merged = dict(prev_targets)
                    changed = False
                    for key, vals in targets.items():
                        cur_list = list(merged.get(key) or ())
                        additions = [v for v in vals if v not in cur_list]
                        if additions:
                            merged[key] = cur_list + additions
                            changed = True
                        elif key not in merged and key == "pruned_feature_sha256" and vals:
                            merged[key] = list(vals)
                            changed = True
                    if changed:
                        self.conn.execute(
                            "UPDATE auditum_cuts SET targets=? WHERE genesis_id=? AND layer_id=? AND scope=?",
                            (json.dumps(merged), gid, lid, scope),
                        )
                        new_policy = True
            if layer["kind"] == "governance" and layer["subtype"] == "media_release":
                for receipt in layer["media_releases"]:
                    if receipt.get("revoked") and receipt["genesis_id"] == gid:
                        inserted = self.conn.execute(
                            "INSERT OR IGNORE INTO auditum_revocations VALUES (?,?,?,?,?)",
                            (gid, lid, receipt["media_sha256"], receipt["audience"], layer["created_at"]))
                        new_policy |= inserted.rowcount > 0
        known = self.conn.execute("""SELECT layer_id FROM auditum_cuts WHERE genesis_id=?
                                    UNION SELECT layer_id FROM auditum_revocations WHERE genesis_id=?""", (gid, gid))
        if any(row[0] not in layers for row in known):
            raise ValueError("Stale Auditum snapshot loses authorized pruning or revocation history")

        return new_policy

    def _revocations(self, rid, digest, gid, now):
        rows = self.conn.execute("""
            SELECT r.genesis_id,r.layer_id,r.audience,r.created_at FROM auditum_revocations r
            WHERE r.digest=? AND (r.genesis_id=? OR r.genesis_id IN
                (SELECT genesis_id FROM auditum_identities WHERE akousma_id=?))
        """, (digest, gid, rid))
        return [(source, lid, dest) for source, lid, dest, at in rows if instant(at) <= instant(now)]

    def media_revoked(self, akousma_id, digest, *, genesis_id=None, audience=None, for_export=False):
        """Check all retained encounter bindings, including previous snapshots.

        Reauthoring a fresh DAG cannot carry an earlier revocation or a causal
        re-grant. Only the actual approved successor can supersede a revocation.
        """
        now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        affected = {(gid, dest) for gid, _, dest in self._revocations(
            akousma_id, digest.removeprefix("sha256:"), genesis_id, now)
                    if audience is None or dest == audience}
        for gid, dest in affected:
            if for_export or audience is None:
                return True
            try:
                summary, _, _, layers, _ = self.verified_auditum(gid)
            except (KeyError, ValueError):
                return True
            if dest not in self.media_authorization(summary, layers, digest.removeprefix("sha256:"), audience=dest)[0]:
                return True
        return False

    def canonical_media_allowed(self, akousma_id, digest, *, audience=None):
        """Keep imported media subject to the active grant on its source archive."""
        digest = digest.removeprefix("sha256:")
        if self.forgotten(akousma_id) or self.media_revoked(akousma_id, digest, audience=audience):
            return False
        bindings = self.conn.execute(
            "SELECT genesis_id,digest FROM auditum_materialized WHERE akousma_id=?", (akousma_id,)
        ).fetchall()
        for gid, bound_digest in bindings:
            if bound_digest != digest:
                return False
            try:
                summary, _, container, layers, _ = self.verified_auditum(gid)
            except (KeyError, ValueError, OSError):
                return False
            profile = layers[gid].get("ext", {}).get(bridge.AUDITUM_AKOUSMA_PROFILE_ID) or {}
            if not isinstance(profile, dict) or profile.get("akousma_id") != akousma_id:
                return False
            meta = profile.get("audio_meta")
            if not isinstance(meta, dict) or not any(
                m["id"] == meta.get("media_ref_id") and m.get("sha256") == digest and m["status"] == "embedded"
                for m in container.manifest["media"]
            ):
                return False
            if not self.media_authorization(summary, layers, digest, audience=audience)[0]:
                return False
        return True

    def approve_auditum_media(self, archive_sha256, *, audience, receipt_ids=(), local_snapshot=False):
        """Host-only approval of exact bytes. Never derive approvals from imported declarations."""
        if not audience or not bridge._SHA256_HEX_RE.fullmatch(archive_sha256):
            raise ValueError("Explicit audience and archive digest required")
        if local_snapshot and audience != "owner_local":
            raise ValueError("Local snapshot approval requires owner_local")
        with self.write_transaction():
            self.conn.execute("INSERT OR REPLACE INTO auditum_approvals VALUES (?,?,?,?)",
                              (archive_sha256, audience, json.dumps(sorted(set(receipt_ids))), int(local_snapshot)))

    def media_authorization(self, summary, layers, digest, *, audience=None, evaluation_time=None):
        """Return host-approved active audiences and revocations for the current encounter."""
        gid = summary["genesis_id"]
        linked = [v.removeprefix("urn:sfl:akousma:") for v in summary["logical_ids"]
                  if v.startswith("urn:sfl:akousma:")]
        if summary["pruning"] != "intact" or any(
            self.forgotten(key) for key in (gid, summary["akousma_id"], *linked) if key
        ):
            return [], []
        now = (evaluation_time or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        revocations = self._revocations(summary["akousma_id"], digest, gid, now)
        revoked = {dest for _, _, dest in revocations}
        allowed = []
        for dest, approved, local in self.conn.execute(
            "SELECT audience,receipts,local_snapshot FROM auditum_approvals WHERE archive_sha256=? ORDER BY audience",
            (summary["archive_sha256"],),
        ):
            if dest != audience and not (audience is None and local and dest == "owner_local"):
                continue
            if local:
                if summary["projection"] == "full" and not revoked:
                    allowed.append(dest)
                continue
            # A stale layer set must never satisfy an approval for an older
            # snapshot. The upstream DAG evaluator checks causal supersession.
            if any(source != gid or lid not in layers for source, lid, scope in revocations if scope == dest):
                continue
            if active(layers, gid, digest, {
                "evaluation_time": now, "destination_audience": dest, "approved_receipts": json.loads(approved),
            }):
                allowed.append(dest)
        return allowed, sorted(revoked - set(allowed))

    def verified_auditum(self, genesis_id, *, policies=None):
        """Resolve an indexed snapshot and its verified entries under the current host ledger."""
        summary = self.get_auditum(genesis_id)
        if summary is None:
            raise KeyError("Auditum archive not found")
        path = self._archive_path(summary["archive_sha256"])
        if path.resolve() != path or not path.is_file():
            raise KeyError("Archive object missing or unsafe")
        report, container, digest = bridge._open_container_any(
            path,
            registry=self._auditum_tombstone_registry(),
            approved_pruning=self._approved_cuts(),
            policies=policies,
        )
        if digest != summary["archive_sha256"] or container.manifest["genesis_id"] != genesis_id:
            raise ValueError("Stored archive failed integrity verification")
        layers, disclosures = bridge._extract_layers_and_disclosures(container)
        if self.get_auditum(genesis_id) != summary:
            raise KeyError("Archive changed while being read")
        # Policy conformance belongs to this verification, independent of the index.
        return {**summary, **bridge._policy_summary(report)}, path, container, layers, disclosures

    def _remember_overlay_base(self, record):
        rid = record["akousma_id"]
        targets = self.conn.execute(
            "SELECT DISTINCT target_record_sha256 FROM record_overlays WHERE target_akousma_id=?", (rid,)
        ).fetchall()
        if not targets:
            return
        pins = {bridge.canonical_legacy_sha256(record), bridge._historical_sha256(record)}
        for (digest,) in targets:
            if digest in pins:
                self._remember_target(rid, digest, bridge._target_fields(record))

    def _remember_target(self, rid, digest, fields):
        self.conn.execute("INSERT OR IGNORE INTO overlay_target_history VALUES (?,?,?)",
                          (rid, digest, json.dumps(fields, sort_keys=True)))

    def overlay_target_history(self, record, targets):
        """Bind an old overlay to a record using only approved field transitions."""
        current = {bridge.canonical_legacy_sha256(record), bridge._historical_sha256(record)}
        history = {}
        for digest, encoded in self.conn.execute(
            "SELECT target_sha256,fields_json FROM overlay_target_history WHERE akousma_id=?",
            (record["akousma_id"],),
        ):
            if digest in targets and digest not in current:
                fields = json.loads(encoded)
                bridge._verify_target(record, digest, fields)
                history[digest] = fields
        missing = targets - current - history.keys()
        if missing:
            history.update(self._recover_overlay_targets(record, missing))
        return history

    @staticmethod
    def _overlay_binding(base_digest, target_digest, overlay_id):
        # Bind the exact attested overlay (including actor, timestamp, parents
        # and payload), not every edit pointing at the same earlier record.
        return bridge.sha256_jcs_hex({
            "base_sha256": base_digest, "target_sha256": target_digest, "overlay_id": overlay_id,
        })

    def overlay_target_bindings(self, record, overlays, history):
        """Commit only proven transitions or identical previously admitted commitments."""
        base = bridge.canonical_legacy_sha256(record)
        pins = {base, bridge._historical_sha256(record)}
        bindings = set()
        prior = None
        for ov in overlays:
            target = ov["target_record_sha256"]
            if target in pins:
                continue
            oid = ov["overlay_id"]
            if (ov["target_akousma_id"] != record["akousma_id"]
                    or auditum.sha256_jcs({k: v for k, v in ov.items() if k != "overlay_id"}) != oid):
                raise ValueError("Invalid overlay identity or target")
            link = self._overlay_binding(base, target, oid)
            if target not in history:
                if prior is None:
                    prior = self._indexed_overlay_bindings(record["akousma_id"], base)
                if link not in prior:
                    raise ValueError("Unavailable overlay target proof")
            bindings.add(link)
        return sorted(bindings)

    def _indexed_overlay_bindings(self, rid, base):
        bindings = set()
        for (gid,) in self.conn.execute(
            "SELECT genesis_id FROM auditum_records WHERE akousma_id=? AND is_sfl_akousma=1", (rid,)
        ).fetchall():
            try:
                _, _, _, layers, _ = self.verified_auditum(gid)
                profile = layers[gid]["ext"][bridge.AUDITUM_AKOUSMA_PROFILE_ID]
            except (KeyError, ValueError, OSError):
                continue
            if profile.get("akousma_id") == rid and profile.get("legacy_source_sha256") == base:
                bindings.update(profile.get("overlay_target_bindings", ()))
        return bindings

    @staticmethod
    def _verified_target_history(rec, genesis, profile, disclosures):
        target_history = {}
        for binding in profile.get("disclosure_bindings", []):
            if binding["target_field"] != "overlay.target_history":
                continue
            did = binding["disclosure_id"]
            disc = disclosures.get(did)
            if disc is None:
                continue
            if did not in genesis.get("disclosures", []) or disc["audience"] != "owner_local":
                raise ValueError("Invalid overlay target disclosure")
            targets = disc["payload"].get("overlay_targets")
            if not isinstance(targets, dict):
                raise ValueError("Invalid overlay target history")
            for digest, fields in targets.items():
                bridge._verify_target(rec, digest, fields)
                target_history[digest] = fields
        return target_history

    def _recover_overlay_targets(self, record, missing):
        """Recover only proofs that reconstruct the exact pinned base.

        Source locators are inert fields in an owner disclosure. Neither a
        bare legacy digest nor an archive sharing just the ID is sufficient.
        """
        rid = record["akousma_id"]
        recovered = {}
        for (gid,) in self.conn.execute(
            "SELECT genesis_id FROM auditum_records WHERE akousma_id=? AND is_sfl_akousma=1", (rid,)
        ).fetchall():
            try:
                _, _, container, layers, disclosures = self.verified_auditum(gid)
                source = bridge._decode_akousma(container, verify_legacy_digest=True)
                if source["akousma_id"] != rid:
                    continue
                profile = layers[gid]["ext"][bridge.AUDITUM_AKOUSMA_PROFILE_ID]
                candidates = self._verified_target_history(source, layers[gid], profile, disclosures)
                for pin in (bridge.canonical_legacy_sha256(source), bridge._historical_sha256(source)):
                    candidates[pin] = bridge._target_fields(source)
            except (KeyError, ValueError, TypeError, OSError):
                # A missing or redacted snapshot cannot attest the old base.
                continue
            for pin in missing & candidates.keys():
                try:
                    bridge._verify_target(record, pin, candidates[pin])
                except ValueError:
                    continue
                recovered[pin] = candidates[pin]
            if missing <= recovered.keys():
                break
        if recovered:
            with self.write_transaction():
                if self.get(rid) != record:
                    raise ValueError("Overlay base changed during recovery")
                for pin, fields in recovered.items():
                    self._remember_target(rid, pin, fields)
        return recovered

    def _admit_base(self, summary, container, layers, disclosures, raw, media_policy, audience):
        from . import OVERLAY_KINDS
        gid = summary["genesis_id"]
        profile = layers[gid].get("ext", {}).get(bridge.AUDITUM_AKOUSMA_PROFILE_ID)
        if not profile:
            raise ValueError("SFL canonical import requires a genesis profile")
        rec = bridge._decode_akousma(container, verify_legacy_digest=True)
        rid = rec["akousma_id"]
        if rid != summary["akousma_id"]:
            raise ValueError("Conflicting archive identity")
        if rec["schema_version"] in {"1.8.0", "1.9.0"}:
            raise ValueError("Canonical import requires a spectral or representation-aware store adapter")
        original_sha = bridge.canonical_legacy_sha256(rec)
        pins = {original_sha, bridge._historical_sha256(rec)}
        bindings = set()
        if any(d["digest"] == original_sha and d["canonicalization"] == "rfc8785-jcs"
               for d in layers[gid].get("legacy_digests", [])):
            if profile.get("legacy_source_sha256") == original_sha:
                bindings.update(profile.get("overlay_target_bindings", ()))
            pins.update(d["digest"] for d in layers[gid]["legacy_digests"]
                        if d["canonicalization"] == bridge.HISTORICAL_CANONICALIZATION)
        source_fields = bridge._target_fields(rec)
        target_history = self._verified_target_history(rec, layers[gid], profile, disclosures)
        audio = rec.get("audio")
        pending = None
        if isinstance(audio, dict):
            # Source locators remain inert in the original archive only.
            audio.pop("uri", None)
            ref = profile["audio_meta"]["media_ref_id"]
            media = next((m for m in summary["media"] if m["id"] == ref), None)
            if media is None:
                raise ValueError("Missing designated media")
            if media["status"] == "embedded":
                digest = media["sha256"]
                if "content_hash" in audio and bridge._clean_sha256(audio["content_hash"]) != digest:
                    raise ValueError("Designated media digest mismatch")
                if not self.media_authorization(summary, layers, digest, audience=audience)[0]:
                    raise PermissionError("No host-approved release for embedded media")
                if "oida.spectral" in rec.get("extensions", {}) and media_policy is None:
                    raise PermissionError("Spectral recognition requires a local retention grant")
                if media_policy:
                    media_policy(rec)
                ext = media["path"].rsplit(".", 1)[-1]
                offset = container.zip_entries[media["path"]].data_offset
                audio["uri"] = f"akousmata://objects/{digest}.{ext}"
                pending = (audio["uri"], raw[offset:offset + media["bytes"]], ext)
        existing = self.get(rid)
        if existing is None:
            self.put(rec, commit=False)
        elif bridge.canonical_legacy_sha256(existing) not in (original_sha, bridge.canonical_legacy_sha256(rec)):
            raise ValueError("Canonical akousma identity conflict")
        for ov in bridge._extract_overlays_from_layers(layers, disclosures):
            oid = ov.pop("overlay_id")
            target = ov["target_record_sha256"]
            private_proof = target in pins or target in target_history
            public_proof = self._overlay_binding(original_sha, target, oid) in bindings
            if (ov["target_akousma_id"] != rid or not (private_proof or public_proof)
                    or ov["kind"] not in OVERLAY_KINDS or auditum.sha256_jcs(ov) != oid):
                raise ValueError("Invalid overlay identity or target")
            if private_proof and target != bridge.canonical_legacy_sha256(rec):
                self._remember_target(rid, target, target_history.get(target, source_fields))
            self.conn.execute("""INSERT OR IGNORE INTO record_overlays
                (overlay_id,target_akousma_id,target_record_sha256,parent_overlay_ids,kind,created_at,
                 actor,reason,payload_json) VALUES (?,?,?,?,?,?,?,?,?)""",
                (oid, rid, ov["target_record_sha256"], json.dumps(ov["parent_overlay_ids"]), ov["kind"],
                 ov["created_at"], ov["actor"], ov.get("reason"), json.dumps(ov["payload"], sort_keys=True)))
        if pending and existing is None:
            uri, data, ext = pending
            path = self.resolve_uri(uri)
            if path is None:
                raise ValueError("Invalid local object")
            if not path.exists():
                self.conn.defer_cleanup(path, "audio")
            if self.put_audio(data, ext=ext) != uri:
                raise ValueError("Embedded audio digest mismatch")
            self.conn.execute("INSERT INTO auditum_materialized VALUES (?,?,?)", (rid, gid, digest))

    def put_auditum(self, path_or_bytes, *, verify_signatures=False, import_akousma=False,
                    approved_pruning=(), media_policy=None, audience=None, policies=None):
        """Verify and admit one snapshot under a writer lock, preserving historical policy."""
        with self.write_transaction():
            if not isinstance(path_or_bytes, bytes) and Path(path_or_bytes).is_dir():
                with tempfile.TemporaryDirectory() as tmp:
                    path = Path(tmp) / "input.auditum"
                    auditum.pack(path_or_bytes, path, verify_signatures=verify_signatures, limits=bridge.ARCHIVE_LIMITS)
                    raw, digest = bridge.read_archive_bytes(path)
            else:
                raw, digest = bridge.read_archive_bytes(path_or_bytes)
            approved = self._approved_cuts() | set(approved_pruning)
            report, container, digest = bridge._open_container_any(
                raw, verify_signatures=verify_signatures, registry=self._auditum_tombstone_registry(),
                approved_pruning=approved, packed=(raw, digest), policies=policies,
            )
            summary = bridge._summary(report, container, digest)
            gid = summary["genesis_id"]
            if self.forgotten(gid):
                raise ValueError("Auditum has a forgetting receipt and cannot be resurrected")
            ids = {summary["akousma_id"], *(v.removeprefix("urn:sfl:akousma:") for v in summary["logical_ids"]
                                            if v.startswith("urn:sfl:akousma:"))}
            ids.update(row[0] for row in self.conn.execute(
                "SELECT akousma_id FROM auditum_identities WHERE genesis_id=?", (gid,)))
            if any(self.forgotten(i) for i in ids if i):
                raise ValueError("Archive references a forgotten akousma")
            old = self.get_auditum(gid)
            if not old and self.conn.execute("SELECT 1 FROM auditum_records WHERE genesis_id=?", (gid,)).fetchone():
                raise ValueError("Archive references a forgotten akousma")
            layers, disclosures = bridge._extract_layers_and_disclosures(container)
            if old and old["archive_sha256"] != digest:
                # Existing indexes can predate the durable ledger. Import their
                # revocations under the same lock before considering replacement.
                prior = self.read_auditum_bytes(gid)
                if prior is None:
                    raise ValueError("Prior archive unavailable for policy comparison")
                _, old_container, _ = bridge._open_container_any(prior)
                old_layers, _ = bridge._extract_layers_and_disclosures(old_container)
                self._record_history(old, old_layers, approved)
            new_policy = self._record_history(summary, layers, approved)
            if old and old["archive_sha256"] != digest:
                removed = self._auditum_tombstone_registry().get(gid, {}).get("pruned_layer_ids", [])
                # Concurrent policy branches may introduce new revocations.
                # They can replace release-only heads, never other evidence.
                missing = set(old_layers) - set(layers) - set(removed)
                policy_only = all(old_layers[lid].get("subtype") in ("media_release", "projection_receipt")
                                  for lid in missing)
                if ((missing and not (policy_only and new_policy))
                        or set(old["logical_ids"]) - set(summary["logical_ids"])):
                    raise ValueError("Stale Auditum snapshot loses previous history")
                self.conn.defer_cleanup(self._archive_path(old["archive_sha256"]), "archive")
            # A host may approve a grant when authoring it, without indexing
            # the archive. The verified withdrawal itself can be the first
            # snapshot we see. Admit policy without replaying the base record
            # or attaching media. A later approved successor may restore it.
            revocation_update = any(
                r.get("revoked") and r["genesis_id"] == gid
                and (new_policy or not self.media_authorization(
                    summary, layers, r["media_sha256"], audience=audience,
                )[0])
                for layer in layers.values() if layer.get("subtype") == "media_release"
                for r in layer["media_releases"]
            )
            if import_akousma and summary["is_sfl_akousma"]:
                if revocation_update:
                    summary["canonical_admission"] = "revocation_only"
                else:
                    self._admit_base(summary, container, layers, disclosures, raw, media_policy, audience)
            dest = self._archive_path(digest)
            if not dest.exists():
                self.conn.defer_cleanup(dest, "archive")
            self._store_auditum_bytes(raw, digest)
            summary["archive_path"] = dest.relative_to(self.root).as_posix()
            if old and old["archive_sha256"] == digest:
                if old["signatures_verified"]:
                    summary["signatures_verified"] = True
                self.conn.execute(
                    "UPDATE auditum_records SET akousma_id=?, is_sfl_akousma=?, summary_json=?, pruning=? WHERE genesis_id=?",
                    (summary["akousma_id"], summary["is_sfl_akousma"], json.dumps(summary), summary["pruning"], gid),
                )
                return summary
            self.conn.execute("""INSERT OR REPLACE INTO auditum_records
                (genesis_id,head_ids_json,profiles_json,projection,created_at,subject,logical_ids_json,
                 akousma_id,is_sfl_akousma,pruning,has_disputes,has_absences,archive_sha256,archive_path,summary_json)
                 VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (gid, json.dumps(summary["head_ids"]), json.dumps(summary["profiles"]), summary["projection"],
                 summary["created_at"], summary["subject"], json.dumps(summary["logical_ids"]), summary["akousma_id"],
                 summary["is_sfl_akousma"], summary["pruning"], summary["has_disputes"], summary["has_absences"],
                 digest, summary["archive_path"], json.dumps(summary)))
            return summary

    def canonical_auditum_for(self, akousma_id: str):
        """Return the newest verified SFL Auditum archive genuinely bound to canonical akousma_id.

        Verifies that the candidate carries a valid genesis ``org.sonicfieldlabs.akousma/1``
        profile matching both ``akousma_id`` and the canonical record's digest (or an approved
        target-history transition), preventing unverified external Tier 0 URN collisions from
        hijacking canonical bindings and ensuring older entries never overwrite newer ones.
        """
        if not isinstance(akousma_id, str) or not akousma_id:
            return None
        record = self.get(akousma_id)
        if record is None or self.forgotten(akousma_id):
            return None
        current_pins = {
            bridge.canonical_legacy_sha256(record),
            bridge._historical_sha256(record),
        }
        history_pins: dict[str, dict] = {}
        for digest, fields_json in self.conn.execute(
            "SELECT target_sha256, fields_json FROM overlay_target_history WHERE akousma_id=?",
            (akousma_id,),
        ):
            try:
                fields = json.loads(fields_json)
                bridge._verify_target(record, digest, fields)
                history_pins[digest] = fields
            except (ValueError, TypeError, json.JSONDecodeError):
                continue
        expected_pins = current_pins | history_pins.keys()

        best = None
        offset = 0
        batch_size = 200
        while True:
            rows = self.list_auditums(
                akousma_id=akousma_id,
                is_sfl_akousma=True,
                limit=batch_size,
                offset=offset,
            )
            if not rows:
                break
            for entry in rows:
                gid = entry.get("genesis_id")
                if not gid or not entry.get("is_sfl_akousma"):
                    continue
                try:
                    summary, _, container, layers, disclosures = self.verified_auditum(gid)
                except (KeyError, ValueError, OSError):
                    continue
                genesis_layer = layers.get(gid)
                if not isinstance(genesis_layer, dict):
                    continue
                profile = (genesis_layer.get("ext") or {}).get(bridge.AUDITUM_AKOUSMA_PROFILE_ID)
                if (
                    not isinstance(profile, dict)
                    or profile.get("akousma_id") != akousma_id
                    or bridge.validate_auditum_akousma_profile(profile)
                ):
                    continue
                # Verify cryptographic legacy digest reconstruction against the archive bytes
                # so tampered snapshots claiming the same source digest are rejected fail-closed.
                try:
                    reconstructed = bridge._decode_akousma(container, verify_legacy_digest=True)
                except (ValueError, TypeError, KeyError, auditum.AuditumError):
                    continue
                if reconstructed.get("akousma_id") != akousma_id:
                    continue
                reconstructed_pins = {
                    bridge.canonical_legacy_sha256(reconstructed),
                    bridge._historical_sha256(reconstructed),
                }
                if not (reconstructed_pins & expected_pins):
                    continue
                # Reject forged SFL overlays carrying invalid overlay_id or foreign target.
                try:
                    extracted_overlays = bridge._extract_overlays_from_layers(layers, disclosures)
                    invalid_overlay = any(
                        ov.get("target_akousma_id") != akousma_id
                        or auditum.sha256_jcs({k: v for k, v in ov.items() if k != "overlay_id"}) != ov.get("overlay_id")
                        for ov in extracted_overlays
                    )
                except (ValueError, TypeError, KeyError, auditum.AuditumError):
                    continue
                if invalid_overlay:
                    continue
                epoch = datetime.min.replace(tzinfo=timezone.utc)
                try:
                    created_ts = instant(summary["created_at"])
                except Exception:
                    created_ts = epoch
                latest_layer_ts = created_ts
                for layer in layers.values():
                    ts = layer.get("created_at")
                    if isinstance(ts, str):
                        try:
                            parsed = instant(ts)
                            if parsed > latest_layer_ts:
                                latest_layer_ts = parsed
                        except Exception:
                            pass
                sort_key = (bool(reconstructed_pins & current_pins), latest_layer_ts, created_ts, gid)
                if best is None or sort_key > best[0]:
                    best = (sort_key, summary)
            if len(rows) < batch_size:
                break
            offset += len(rows)
        return best[1] if best is not None else None
