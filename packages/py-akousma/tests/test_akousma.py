import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

import akousma


def proceed_decision(listening_id: str = "lst_1") -> dict:
    return akousma.route_decision(
        f"decision-{listening_id}",
        gate="inference",
        outcome="proceed",
        subject="accountable listening pass",
        reason="The user requested an observe-only pass.",
        actor="test-listener",
        listening_id=listening_id,
        producer_contract="akouo/v0.9",
    )


def attributable_listening(
    listener_type: str = "human",
    listening_id: str = "lst_human_1",
) -> dict:
    return {
        "listening_id": listening_id,
        "listener_id": f"{listener_type}-listener-1",
        "listener_type": listener_type,
        "created_at": "2026-08-11T15:00:00Z",
        "report_namespace": f"{listener_type}.note",
        "contract": "akouo/v0.9",
    }


def listening_only_auditum(
    *,
    listener_type: str = "human",
    listening_id: str = "lst_human_1",
    revision: dict | None = None,
) -> dict:
    return akousma.auditum(
        listenings=[attributable_listening(listener_type, listening_id)],
        honest_absences=[{
            "id": f"absence-{listening_id}",
            "kind": "not_retained",
            "subject": "raw audio",
            "attributed_to": "local retention boundary",
            "listening_id": listening_id,
        }],
        route_decisions=[proceed_decision(listening_id)],
        revision=revision,
    )


class TestAkousmaRecord(unittest.TestCase):
    def test_schema_loads(self):
        schema = akousma.load_schema()
        self.assertEqual(schema["title"], "Akousma")

    def test_new_akousma_is_valid(self):
        rec = akousma.new_akousma(
            audio={"asset_id": "a1", "duration_seconds": 3.2},
            originating_app="oida",
            source_type="recorded",
            origin="live-input",
            listening={"oida.signal": {"class": "music-like"}},
        )
        self.assertEqual(akousma.validation_errors(rec), [])
        self.assertTrue(rec["akousma_id"].startswith("akm_"))
        self.assertEqual(rec["schema_version"], akousma.SCHEMA_VERSION)

    def test_listening_only_record_is_valid_without_fabricated_audio(self):
        rec = akousma.new_akousma(
            originating_app="akousmata",
            source_type="unknown",
            origin="live-input",
            subject="night insects heard from an open window",
            listening={"human.note": {"payload": {"notes": "a sparse foreground pulse"}}},
            auditum=listening_only_auditum(),
        )
        self.assertEqual(rec["schema_version"], "1.6.0")
        self.assertNotIn("audio", rec)
        self.assertEqual(akousma.validation_errors(rec), [])
        self.assertEqual(akousma.listener_types(rec), ("human",))
        self.assertEqual(akousma.record_class(rec), "human")

    def test_listening_only_record_requires_raw_audio_absence(self):
        block = listening_only_auditum()
        block["honest_absences"] = []
        with self.assertRaisesRegex(ValueError, "raw-audio absence"):
            akousma.new_akousma(
                originating_app="akousmata",
                subject="unrecorded listening",
                auditum=block,
            )

        block["route_decisions"] = [akousma.route_decision(
            "decision-capture-with-listening",
            gate="capture",
            outcome="refuse",
            subject="later capture request",
            reason="A stop decision does not turn an attributable listening into decision-only memory.",
            actor="human-listener-1",
            listening_id="lst_human_1",
        )]
        with self.assertRaisesRegex(ValueError, "raw-audio absence"):
            akousma.new_akousma(
                originating_app="akousmata",
                subject="ambiguous stopped listening",
                auditum=block,
            )

        with_audio = akousma.new_akousma(
            audio={"asset_id": "a1"},
            originating_app="akousmata",
            auditum=block,
        )
        with_audio.pop("audio")
        with_audio["subject"] = "unrecorded listening"
        self.assertTrue(akousma.validation_errors(with_audio))

    def test_shared_listening_only_fixture_has_python_parity(self):
        fixture = json.loads(
            (Path(__file__).parents[3] / "tests/fixtures/human-listening-only.akousma.json").read_text()
        )
        self.assertEqual(akousma.validation_errors(fixture), [])
        self.assertEqual(akousma.listener_types(fixture), ("human",))
        self.assertEqual(akousma.record_class(fixture), "human")

    def test_record_class_preserves_non_equivalent_listener_types(self):
        def record_for(*types: str) -> dict:
            listenings = [
                attributable_listening(listener_type, f"lst_{index}")
                for index, listener_type in enumerate(types)
            ]
            return {
                "auditum": {
                    "listenings": listenings,
                    "route_decisions": [proceed_decision(listenings[0]["listening_id"])] if listenings else [],
                }
            }

        self.assertEqual(akousma.record_class(record_for("human")), "human")
        self.assertEqual(akousma.record_class(record_for("agent")), "agent")
        self.assertEqual(akousma.record_class(record_for("human", "agent")), "hybrid")
        self.assertEqual(akousma.record_class(record_for("hybrid")), "hybrid")
        ecological = record_for("sensor", "habitat")
        self.assertEqual(akousma.listener_types(ecological), ("sensor", "habitat"))
        self.assertEqual(akousma.record_class(ecological), "plural_other")
        self.assertEqual(akousma.record_class({}), "legacy")

    def test_invalid_is_detected(self):
        bad = {"akousma_id": "x", "schema_version": "1.0.0", "created_at": "now"}  # missing audio/provenance/lineage
        self.assertTrue(akousma.validation_errors(bad))

    def test_bad_enum_is_detected(self):
        rec = akousma.new_akousma(audio={"asset_id": "a1"}, originating_app="oida", source_type="bogus")
        self.assertTrue(akousma.validation_errors(rec))

    def test_ids_are_sortable_and_unique(self):
        ids = [akousma.new_id() for _ in range(50)]
        self.assertEqual(len(set(ids)), 50)

    def test_location_and_capture_are_valid(self):
        rec = akousma.new_akousma(
            audio={"asset_id": "a1"},
            originating_app="oida",
            origin="live-input",
            location=akousma.location(6.2442, -75.5812, label="río Medellín", source="gps"),
            capture=akousma.capture("past", seconds=30, trigger="remote-ear"),
        )
        self.assertEqual(akousma.validation_errors(rec), [])
        self.assertEqual(rec["location"]["lat"], 6.2442)
        self.assertEqual(rec["capture"]["direction"], "past")
        self.assertIn("captured_at", rec["location"])
        self.assertIn("triggered_at", rec["capture"])

    def test_location_builder_validates(self):
        with self.assertRaises(ValueError):
            akousma.location(91.0, 0.0)
        with self.assertRaises(ValueError):
            akousma.location(0.0, 181.0)
        with self.assertRaises(ValueError):
            akousma.location(0.0, 0.0, source="astral")

    def test_capture_builder_validates(self):
        with self.assertRaises(ValueError):
            akousma.capture("sideways")
        with self.assertRaises(ValueError):
            akousma.capture("past", seconds=-1)

    def test_out_of_range_location_fails_schema(self):
        rec = akousma.new_akousma(audio={"asset_id": "a1"}, originating_app="oida")
        rec["location"] = {"lat": 123.0, "lon": 0.0}
        self.assertTrue(akousma.validation_errors(rec))

    def test_unknown_top_level_field_is_tolerated(self):
        rec = akousma.new_akousma(audio={"asset_id": "a1"}, originating_app="oida")
        rec["weather"] = "light rain"
        self.assertEqual(akousma.validation_errors(rec), [])

    def test_covenant_block_is_valid(self):
        rec = akousma.new_akousma(
            audio={"asset_id": "a1"},
            originating_app="oida",
            origin="live-input",
            covenant=akousma.covenant(
                "river-covenant/2",
                name="river covenant",
                contract="akouo/v0.7",
                extends=["algophonya/v7"],
                withheld=[{"rule": "do_not_reveal", "subject": "transcript", "count": 1}],
                commitments=1,
            ),
        )
        self.assertEqual(akousma.validation_errors(rec), [])
        self.assertEqual(rec["covenant"]["id"], "river-covenant/2")
        self.assertEqual(rec["covenant"]["withheld"][0]["subject"], "transcript")

    def test_covenant_builder_validates(self):
        with self.assertRaises(ValueError):
            akousma.covenant("")
        with self.assertRaises(ValueError):
            akousma.covenant("x", commitments=-1)
        for fields in ({"rules_applied": "ignore:speech"}, {"withheld": ["speech"]},
                       {"withheld": [{"count": -1}]}, {"commitments": True}):
            with self.assertRaises(ValueError):
                akousma.covenant("river/2", **fields)

    def test_shared_covenant_cases(self):
        cases = Path(__file__).resolve().parents[3] / "tests/contracts/covenant-cases.json"
        options = dict(audio={"asset_id": "cov"}, originating_app="oida")
        base = akousma.new_akousma(**options)
        for case in json.loads(cases.read_text()):
            block = case["covenant"]
            with self.subTest(builder=case["name"]):
                if case["valid"]:
                    self.assertEqual(akousma.new_akousma(**options, covenant=block)["covenant"], block)
                else:
                    with self.assertRaisesRegex(ValueError, "covenant"):
                        akousma.new_akousma(**options, covenant=block)
            for minor in range(3, 10):
                version = f"1.{minor}.0"
                with self.subTest(case=case["name"], version=version):
                    record = dict(base, schema_version=version, covenant=block)
                    self.assertEqual(akousma.is_valid(record), case["valid"])

    def test_covenant_without_id_fails_schema(self):
        rec = akousma.new_akousma(audio={"asset_id": "a1"}, originating_app="oida")
        rec["covenant"] = {"name": "anonymous rules"}
        self.assertTrue(akousma.validation_errors(rec))

    def test_accountable_auditum_is_valid_and_plural(self):
        listenings = [
            {
                "listening_id": "lst_signal",
                "listener_id": "oida-signal",
                "listener_type": "agent",
                "created_at": "2026-07-22T12:00:00Z",
                "report_namespace": "oida.signal",
                "contract": "akouo/v0.9",
                "claim_set_ref": "#/listening/oida.signal/payload/listening_claims",
                "route": ["signal-inspection-listening"],
            },
            {
                "listening_id": "lst_context",
                "listener_id": "oida-context",
                "listener_type": "agent",
                "created_at": "2026-07-22T12:00:01Z",
                "report_namespace": "akouo.ecological-posthuman-listening",
                "contract": "akouo/v0.9",
                "route": ["ecological-posthuman-listening"],
            },
        ]
        block = akousma.auditum(
            listenings=listenings,
            disagreements=[{
                "id": "dis_1",
                "subject": "source identity",
                "listening_ids": ["lst_signal", "lst_context"],
                "positions": [
                    {"listening_id": "lst_signal", "statement": "Source remains undetermined", "claim_category": "undetermined"},
                    {"listening_id": "lst_context", "statement": "Water is a contextual possibility", "claim_category": "interpreted"},
                ],
                "status": "preserved",
            }],
            honest_absences=[{
                "id": "abs_1",
                "kind": "not_retained",
                "subject": "raw audio",
                "attributed_to": "local retention boundary",
                "count": 1,
            }],
            actions=[{
                "action_id": "act_1",
                "proposal": "Recommend a calibrated re-listening",
                "status": "proposed",
                "authority": {
                    "mode": "recommend",
                    "scopes": ["recommend_next_listening"],
                    "requires_confirmation": True,
                    "reversible": True,
                },
            }],
            route_decisions=[proceed_decision("lst_signal")],
        )
        rec = akousma.new_akousma(
            audio={"asset_id": "a1"}, originating_app="oida", auditum=block
        )
        self.assertEqual(akousma.validation_errors(rec), [])
        self.assertEqual(rec["schema_version"], "1.6.0")
        self.assertEqual(rec["auditum"]["contract"], "earworm/auditum/v2")
        self.assertEqual(len(rec["auditum"]["listenings"]), 2)
        self.assertEqual(rec["auditum"]["disagreements"][0]["status"], "preserved")

    def test_ear_swarm_requires_attributable_influence(self):
        listenings = [
            {
                "listening_id": f"lst_{index}",
                "listener_id": f"listener_{index}",
                "listener_type": "agent",
                "created_at": f"2026-07-22T12:00:0{index}Z",
                "report_namespace": f"akouo.pass-{index}",
                "contract": "akouo/v0.9",
            }
            for index in (1, 2)
        ]
        with self.assertRaises(ValueError):
            akousma.auditum(
                listenings=listenings,
                route_decisions=[proceed_decision("lst_1")],
                ensemble={
                    "id": "ensemble-1",
                    "kind": "ear_swarm",
                    "listening_ids": ["lst_1", "lst_2"],
                    "influence_edges": [],
                    "permissions_preserved": True,
                    "disagreements_preserved": True,
                    "dissolution_rule": "End after two passes.",
                },
            )
        block = akousma.auditum(
            listenings=listenings,
            route_decisions=[proceed_decision("lst_1")],
            ensemble={
                "id": "ensemble-1",
                "kind": "ear_swarm",
                "listening_ids": ["lst_1", "lst_2"],
                "influence_edges": [{
                    "from_listening_id": "lst_1",
                    "to_listening_id": "lst_2",
                    "effect": "The first pass redirected the second toward an unresolved source claim.",
                }],
                "permissions_preserved": True,
                "disagreements_preserved": True,
                "dissolution_rule": "End after the second attributable pass.",
            },
        )
        self.assertEqual(block["ensemble"]["kind"], "ear_swarm")

    def test_auditum_builder_rejects_false_plurality(self):
        listening = {
            "listening_id": "lst_1",
            "listener_id": "listener_1",
            "listener_type": "agent",
            "created_at": "2026-07-22T12:00:00Z",
            "report_namespace": "oida.signal",
            "contract": "akouo/v0.9",
        }
        with self.assertRaises(ValueError):
            akousma.auditum(listenings=[listening, listening], route_decisions=[proceed_decision()])
        with self.assertRaises(ValueError):
            akousma.auditum(
                listenings=[listening],
                disagreements=[{
                    "id": "dis_1",
                    "subject": "identity",
                    "listening_ids": ["lst_1", "lst_missing"],
                    "positions": [
                        {"listening_id": "lst_1", "statement": "unknown"},
                        {"listening_id": "lst_missing", "statement": "known"},
                    ],
                    "status": "preserved",
                }],
                route_decisions=[proceed_decision()],
            )

    def test_resolved_disagreement_requires_resolution_note(self):
        listenings = [
            {
                "listening_id": f"lst_{index}",
                "listener_id": f"listener_{index}",
                "listener_type": "human",
                "created_at": f"2026-07-22T12:00:0{index}Z",
                "report_namespace": f"human.pass-{index}",
                "contract": "akouo/v0.9",
            }
            for index in (1, 2)
        ]
        disagreement = {
            "id": "dis_1",
            "subject": "source identity",
            "listening_ids": ["lst_1", "lst_2"],
            "positions": [
                {"listening_id": "lst_1", "statement": "source remains unknown"},
                {"listening_id": "lst_2", "statement": "source was later documented"},
            ],
            "status": "resolved",
        }
        with self.assertRaisesRegex(ValueError, "resolution_note"):
            akousma.auditum(
                listenings=listenings,
                disagreements=[disagreement],
                route_decisions=[proceed_decision("lst_1")],
            )
        disagreement["resolution_note"] = "Resolved by an attributable source log supplied after both passes."
        block = akousma.auditum(
            listenings=listenings,
            disagreements=[disagreement],
            route_decisions=[proceed_decision("lst_1")],
        )
        self.assertEqual(block["disagreements"][0]["status"], "resolved")

    def test_decision_only_capture_refusal_is_valid(self):
        decision = akousma.route_decision(
            "decision-capture-1",
            gate="capture",
            outcome="refuse",
            subject="audio capture",
            reason="Quiet hours close the ear before capture.",
            actor="covenant-gate",
            covenant_ref="quiet-hours/1",
            requires_confirmation=False,
        )
        rec = akousma.new_akousma(
            originating_app="oida",
            source_type="unknown",
            origin="live-input",
            subject="quiet-hours capture request",
            auditum=akousma.auditum(
                listenings=[],
                route_decisions=[decision],
                honest_absences=[{
                    "id": "absence-capture-1",
                    "kind": "refused",
                    "subject": "audio capture",
                    "attributed_to": "quiet-hours/1",
                    "count": 1,
                }],
            ),
        )
        self.assertNotIn("audio", rec)
        self.assertEqual(akousma.validation_errors(rec), [])
        self.assertEqual(akousma._fallback_validation_errors(rec), [])

    def test_fallback_rejects_non_stopping_decision_without_audio(self):
        rec = akousma.new_akousma(audio={"asset_id": "a1"}, originating_app="oida")
        rec.pop("audio")
        rec["subject"] = "uncaptured request"
        rec["auditum"] = {
            "contract": akousma.AUDITUM_CONTRACT,
            "route_decisions": [akousma.route_decision(
                "decision-output-fallback-1",
                gate="output",
                outcome="proceed",
                subject="output",
                reason="This is not a pre-capture stop.",
                actor="test",
            )],
        }
        self.assertTrue(akousma._fallback_validation_errors(rec))

    def test_decision_only_record_requires_precapture_stop(self):
        with self.assertRaises(ValueError):
            akousma.new_akousma(
                originating_app="oida",
                subject="no audio",
                auditum=akousma.auditum(route_decisions=[akousma.route_decision(
                    "decision-output-1",
                    gate="output",
                    outcome="proceed",
                    subject="output",
                    reason="Not a pre-capture stop.",
                    actor="test",
                )]),
            )

    def test_v1_1_records_still_valid(self):
        rec = akousma.new_akousma(
            audio={"asset_id": "a1"},
            originating_app="oida",
            location=akousma.location(6.0, -75.0),
            capture=akousma.capture("future", seconds=10),
        )
        rec["schema_version"] = "1.1.0"
        rec.pop("location", None)
        rec.pop("capture", None)
        self.assertEqual(akousma.validation_errors(rec), [])


class TestAkousmataStore(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = akousma.AkousmataStore(self.tmp.name)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_content_addressed_audio(self):
        uri = self.store.put_audio(b"RIFFfake-wav-bytes", ext="wav")
        self.assertTrue(uri.startswith("akousmata://objects/"))
        path = self.store.resolve_uri(uri)
        self.assertTrue(path.exists())
        # same bytes -> same uri (dedup)
        self.assertEqual(uri, self.store.put_audio(b"RIFFfake-wav-bytes", ext="wav"))

    def test_roundtrip_query_and_lineage(self):
        parent = akousma.new_akousma(
            audio={"asset_id": "a1"}, originating_app="oida", source_type="recorded", origin="file"
        )
        self.store.put(parent)
        child = akousma.new_akousma(
            audio={"asset_id": "a2"}, originating_app="germ", source_type="generated", origin="generated",
            parent_akousma_ids=[parent["akousma_id"]], operation="transform", prompt="metallic",
        )
        self.store.put(child)

        self.assertEqual(self.store.get(parent["akousma_id"])["akousma_id"], parent["akousma_id"])
        self.assertEqual(self.store.parents(child["akousma_id"]), [parent["akousma_id"]])
        self.assertEqual(self.store.children(parent["akousma_id"]), [child["akousma_id"]])
        self.assertEqual(self.store.ancestors(child["akousma_id"]), [parent["akousma_id"]])
        self.assertEqual([r["akousma_id"] for r in self.store.query(originating_app="oida")], [parent["akousma_id"]])
        self.assertEqual([r["akousma_id"] for r in self.store.query(originating_app="germ")], [child["akousma_id"]])

    def test_put_rejects_invalid(self):
        with self.assertRaises(ValueError):
            self.store.put({"akousma_id": "x"})

    def test_put_preserves_listening_account_and_allows_curatorial_metadata(self):
        record = akousma.new_akousma(
            audio={"asset_id": "a1"},
            originating_app="oida",
            listening={"oida.signal": {"summary": "first account"}},
        )
        self.store.put(record)
        edited = self.store.get(record["akousma_id"])
        edited["summary"] = "Curator summary"
        edited["tags"] = ["reviewed"]
        edited["provenance"]["consent_status"] = "owned"
        self.store.put(edited)
        self.assertEqual(self.store.get(record["akousma_id"])["summary"], "Curator summary")

        overwritten = self.store.get(record["akousma_id"])
        overwritten["listening"]["oida.signal"]["summary"] = "rewritten account"
        with self.assertRaisesRegex(ValueError, "auditum.revision"):
            self.store.put(overwritten)

        overwritten = self.store.get(record["akousma_id"])
        overwritten["provenance"]["provider"] = "different-provider"
        with self.assertRaisesRegex(ValueError, "auditum.revision"):
            self.store.put(overwritten)

    def test_revision_requires_fresh_id_and_existing_target(self):
        parent = akousma.new_akousma(
            audio={"asset_id": "a1"}, originating_app="oida"
        )
        self.store.put(parent)

        def revision_block(target: str) -> dict:
            return akousma.auditum(
                route_decisions=[akousma.route_decision(
                    "decision-revision",
                    gate="capture",
                    outcome="refuse",
                    subject="re-listening capture",
                    reason="The test records an accountable stop.",
                    actor="test-listener",
                )],
                revision={
                    "revision_id": akousma.new_id("rev"),
                    "revises_akousma_id": target,
                    "reason": "fresh accountable pass",
                    "changes": ["new route decision"],
                    "created_at": "2026-07-22T12:00:00Z",
                },
            )

        missing = akousma.new_akousma(
            audio={"asset_id": "a2"},
            originating_app="oida",
            auditum=revision_block("akm_missing"),
        )
        with self.assertRaisesRegex(ValueError, "not present"):
            self.store.put(missing)

        self_revision = dict(parent)
        self_revision["auditum"] = revision_block(parent["akousma_id"])
        with self.assertRaisesRegex(ValueError, "fresh akousma_id"):
            self.store.put(self_revision)

        child = akousma.new_akousma(
            audio={"asset_id": "a1"},
            originating_app="oida",
            auditum=revision_block(parent["akousma_id"]),
        )
        self.store.put(child)
        self.assertEqual(
            self.store.get(child["akousma_id"])["auditum"]["revision"]["revises_akousma_id"],
            parent["akousma_id"],
        )

    def test_listener_indexes_and_revision_heads(self):
        root = akousma.new_akousma(
            originating_app="akousmata",
            subject="unrecorded dawn listening",
            auditum=listening_only_auditum(listening_id="lst_root"),
        )
        root["created_at"] = "2026-08-11T15:00:00Z"
        self.store.put(root)

        revision = {
            "revision_id": "rev_human_1",
            "revises_akousma_id": root["akousma_id"],
            "reason": "listener correction",
            "changes": ["corrected foreground pulse count"],
            "created_at": "2026-08-11T15:10:00Z",
        }
        child = akousma.new_akousma(
            originating_app="akousmata",
            subject="unrecorded dawn listening",
            auditum=listening_only_auditum(
                listening_id="lst_corrected",
                revision=revision,
            ),
        )
        child["created_at"] = "2026-08-11T15:10:00Z"
        self.store.put(child)

        self.assertEqual(
            [record["akousma_id"] for record in self.store.query(listener_type="human")],
            [child["akousma_id"], root["akousma_id"]],
        )
        self.assertEqual(
            [record["akousma_id"] for record in self.store.query(record_class="human")],
            [child["akousma_id"], root["akousma_id"]],
        )
        self.assertEqual(
            [record["akousma_id"] for record in self.store.query(revision_of=root["akousma_id"])],
            [child["akousma_id"]],
        )
        self.assertEqual(
            [record["akousma_id"] for record in self.store.revision_chain(root["akousma_id"])],
            [root["akousma_id"], child["akousma_id"]],
        )
        self.assertEqual(
            [record["akousma_id"] for record in self.store.revision_heads(root["akousma_id"])],
            [child["akousma_id"]],
        )
        self.assertEqual(self.store.current_head(root["akousma_id"])["akousma_id"], child["akousma_id"])
        with self.assertRaises(ValueError):
            self.store.query(listener_type="machine")
        with self.assertRaises(ValueError):
            self.store.query(record_class="machine")

    def test_divergent_revision_heads_are_not_collapsed(self):
        root = akousma.new_akousma(
            audio={"asset_id": "revision-root"},
            originating_app="oida",
        )
        self.store.put(root)
        for index in (1, 2):
            block = akousma.auditum(
                route_decisions=[akousma.route_decision(
                    f"decision-branch-{index}",
                    gate="capture",
                    outcome="refuse",
                    subject="re-listening capture",
                    reason="The branch records an accountable stop.",
                    actor="test-listener",
                )],
                revision={
                    "revision_id": f"rev_branch_{index}",
                    "revises_akousma_id": root["akousma_id"],
                    "reason": f"branch {index}",
                    "changes": ["route decision"],
                    "created_at": f"2026-08-11T15:0{index}:00Z",
                },
            )
            branch = akousma.new_akousma(
                audio={"asset_id": f"revision-branch-{index}"},
                originating_app="oida",
                auditum=block,
            )
            branch["created_at"] = f"2026-08-11T15:0{index}:00Z"
            self.store.put(branch)
        self.assertEqual(len(self.store.revision_heads(root["akousma_id"])), 2)
        with self.assertRaisesRegex(ValueError, "current heads"):
            self.store.current_head(root["akousma_id"])

    def test_human_listening_account_is_not_mutable_in_place(self):
        record = akousma.new_akousma(
            originating_app="akousmata",
            subject="unrecorded human listening",
            listening={"human.note": {"payload": {"notes": "first account"}}},
            auditum=listening_only_auditum(),
        )
        self.store.put(record)
        overwritten = self.store.get(record["akousma_id"])
        overwritten["listening"]["human.note"]["payload"]["notes"] = "silently rewritten"
        with self.assertRaisesRegex(ValueError, "auditum.revision"):
            self.store.put(overwritten)

    def test_relations_roundtrip(self):
        first = akousma.new_akousma(
            audio={"asset_id": "a1"}, originating_app="oida", summary="harbor, first take"
        )
        self.store.put(first)
        second = akousma.new_akousma(
            audio={"asset_id": "a2"},
            originating_app="oida",
            summary="harbor, second take",
            relations=[akousma.relation("series_with", first["akousma_id"], note="same position, one year later")],
        )
        self.assertEqual(akousma.validation_errors(second), [])
        self.store.put(second)

        self.assertEqual(
            self.store.relations(second["akousma_id"]),
            [{"type": "series_with", "target_akousma_id": first["akousma_id"]}],
        )
        incoming = self.store.related(first["akousma_id"])
        self.assertEqual(incoming, [{"type": "series_with", "akousma_id": second["akousma_id"], "direction": "incoming"}])
        self.assertEqual(self.store.related(first["akousma_id"], rel_type="variant_of"), [])
        # relations are kinship, not parenthood
        self.assertEqual(self.store.parents(second["akousma_id"]), [])

    def test_relation_helper_rejects_unknown_type(self):
        with self.assertRaises(ValueError):
            akousma.relation("cousin_of", "akm_x")

    def test_add_listening_envelope(self):
        rec = akousma.new_akousma(audio={"asset_id": "a1"}, originating_app="oida")
        akousma.add_listening(
            rec, "akouo.memory-lineage-listening", {"main_reading": "recurrence"},
            contract="akouo/v0.6", summary="third in series",
        )
        entry = rec["listening"]["akouo.memory-lineage-listening"]
        self.assertEqual(entry["contract"], "akouo/v0.6")
        self.assertEqual(entry["payload"], {"main_reading": "recurrence"})
        self.assertEqual(akousma.validation_errors(rec), [])

    def test_query_filters(self):
        a = akousma.new_akousma(
            audio={"asset_id": "a1", "content_hash": "sha256:aaa"},
            originating_app="oida", tags=["harbor"], summary="water and machinery",
        )
        b = akousma.new_akousma(
            audio={"asset_id": "a2", "content_hash": "sha256:bbb"},
            originating_app="germ", tags=["voice"],
        )
        self.store.put(a)
        self.store.put(b)
        self.assertEqual([r["akousma_id"] for r in self.store.query(tag="harbor")], [a["akousma_id"]])
        self.assertEqual([r["akousma_id"] for r in self.store.find_by_hash("sha256:bbb")], [b["akousma_id"]])
        self.assertEqual([r["akousma_id"] for r in self.store.query(text="machinery")], [a["akousma_id"]])
        self.assertEqual(len(self.store.query(since="2020-01-01T00:00:00Z")), 2)
        self.assertEqual(self.store.query(until="2020-01-01T00:00:00Z"), [])

    def test_query_tag_is_exact_membership(self):
        tagged = akousma.new_akousma(
            audio={"asset_id": "a1"}, originating_app="oida", tags=["harbor"],
        )
        lookalike = akousma.new_akousma(
            audio={"asset_id": "a2"}, originating_app="oida",
            tags=["harbor-night"],
            summary='mentions "harbor" in prose only',
        )
        lookalike["annotations"] = {"note": 'she said "harbor" twice'}
        self.store.put(tagged)
        self.store.put(lookalike)
        self.assertEqual(
            [r["akousma_id"] for r in self.store.query(tag="harbor")],
            [tagged["akousma_id"]],
        )
        self.assertEqual(self.store.query(tag="harb"), [])

    def test_descendants_walk(self):
        a = akousma.new_akousma(audio={"asset_id": "a"}, originating_app="oida")
        self.store.put(a)
        b = akousma.new_akousma(
            audio={"asset_id": "b"}, originating_app="germ", parent_akousma_ids=[a["akousma_id"]]
        )
        self.store.put(b)
        c = akousma.new_akousma(
            audio={"asset_id": "c"}, originating_app="germ", parent_akousma_ids=[b["akousma_id"]]
        )
        self.store.put(c)
        self.assertEqual(set(self.store.descendants(a["akousma_id"])), {b["akousma_id"], c["akousma_id"]})

    def test_verify_reports_absences(self):
        rec = akousma.new_akousma(
            audio={"asset_id": "a1", "uri": "akousmata://objects/deadbeef.wav"},
            originating_app="oida",
            parent_akousma_ids=["akm_MISSINGPARENT"],
            relations=[akousma.relation("recurrence_of", "akm_MISSINGTARGET")],
        )
        self.store.put(rec)
        report = self.store.verify()
        self.assertTrue(report["dangling_parents"])
        self.assertTrue(report["dangling_relations"])
        self.assertTrue(report["missing_audio"])
        self.assertEqual(report["invalid_records"], [])

    def test_reindex_rebuilds_edges(self):
        a = akousma.new_akousma(audio={"asset_id": "a"}, originating_app="oida")
        self.store.put(a)
        b = akousma.new_akousma(
            audio={"asset_id": "b"}, originating_app="germ",
            parent_akousma_ids=[a["akousma_id"]],
            relations=[akousma.relation("variant_of", a["akousma_id"])],
        )
        self.store.put(b)
        self.store.conn.execute("DELETE FROM lineage_edges")
        self.store.conn.execute("DELETE FROM relation_edges")
        self.store.conn.commit()
        count = self.store.reindex()
        self.assertEqual(count, 2)
        self.assertEqual(self.store.parents(b["akousma_id"]), [a["akousma_id"]])
        self.assertEqual(self.store.relations(b["akousma_id"]), [{"type": "variant_of", "target_akousma_id": a["akousma_id"]}])

    def test_existing_store_migrates_listener_indexes_without_rewriting_json(self):
        with tempfile.TemporaryDirectory() as legacy_root:
            record = akousma.new_akousma(
                audio={"asset_id": "legacy-human-audio"},
                originating_app="akousmata",
                auditum=listening_only_auditum(),
            )
            record["schema_version"] = "1.5.0"
            raw_record = json.dumps(record, separators=(",", ":"), ensure_ascii=False)
            db_path = Path(legacy_root) / "index.sqlite"
            connection = sqlite3.connect(db_path)
            connection.execute(
                """CREATE TABLE akousmata (
                   akousma_id TEXT PRIMARY KEY, created_at TEXT NOT NULL,
                   originating_app TEXT, source_type TEXT, origin TEXT,
                   content_hash TEXT, session_id TEXT, lat REAL, lon REAL,
                   covenant_id TEXT, auditum_contract TEXT,
                   listening_count INTEGER NOT NULL DEFAULT 0,
                   disagreement_count INTEGER NOT NULL DEFAULT 0,
                   honest_absence_count INTEGER NOT NULL DEFAULT 0,
                   route_decision_count INTEGER NOT NULL DEFAULT 0,
                   stop_decision_count INTEGER NOT NULL DEFAULT 0,
                   record TEXT NOT NULL
                )"""
            )
            connection.execute(
                "INSERT INTO akousmata (akousma_id, created_at, record) VALUES (?,?,?)",
                (record["akousma_id"], record["created_at"], raw_record),
            )
            connection.commit()
            connection.close()

            with akousma.AkousmataStore(legacy_root) as migrated:
                stored_raw = migrated.conn.execute(
                    "SELECT record FROM akousmata WHERE akousma_id=?", (record["akousma_id"],)
                ).fetchone()["record"]
                self.assertEqual(stored_raw, raw_record)
                self.assertEqual(
                    [item["akousma_id"] for item in migrated.query(listener_type="human")],
                    [record["akousma_id"]],
                )
                self.assertEqual(
                    [item["akousma_id"] for item in migrated.query(record_class="human")],
                    [record["akousma_id"]],
                )

    def test_tags_counts(self):
        for tags in (["harbor", "field"], ["harbor"], []):
            self.store.put(akousma.new_akousma(audio={"asset_id": f"a{len(tags)}"}, originating_app="oida", tags=tags))
        self.assertEqual(
            self.store.tags(),
            [{"tag": "harbor", "count": 2}, {"tag": "field", "count": 1}],
        )

    def test_changed_since(self):
        rec = akousma.new_akousma(audio={"asset_id": "a1"}, originating_app="oida")
        self.store.put(rec)
        self.assertEqual(self.store.changed_since("2000-01-01T00:00:00Z")[0]["akousma_id"], rec["akousma_id"])
        self.assertEqual(self.store.changed_since(rec["created_at"]), [])

    def test_changed_since_tie_safe_cursor(self):
        records = []
        for index in range(3):
            record = akousma.new_akousma(audio={"asset_id": f"tie-{index}"}, originating_app="oida")
            record["created_at"] = "2026-07-10T12:00:00Z"
            self.store.put(record)
            records.append(record)
        ordered_ids = sorted(record["akousma_id"] for record in records)
        found = self.store.changed_since("2026-07-10T12:00:00Z", after_id=ordered_ids[0])
        self.assertEqual([record["akousma_id"] for record in found], ordered_ids[1:])

    def test_forget(self):
        data = b"RIFF-forget-me"
        uri = self.store.put_audio(data, ext="wav")
        rec = akousma.new_akousma(
            audio={"asset_id": "a1", "uri": uri, "content_hash": "sha256:" + __import__("hashlib").sha256(data).hexdigest()},
            originating_app="oida",
        )
        self.store.put(rec)
        path = self.store.resolve_uri(uri)
        self.assertTrue(path.exists())
        self.assertTrue(self.store.forget(rec["akousma_id"], delete_audio=True))
        self.assertIsNone(self.store.get(rec["akousma_id"]))
        self.assertFalse(path.exists())
        receipt = self.store.forgotten(rec["akousma_id"])
        self.assertEqual(receipt["contract"], "earworm/forgetting-receipt/v1")
        self.assertTrue(receipt["audio_deleted"])
        self.assertNotIn("audio", receipt)
        self.assertNotIn("summary", receipt)
        self.assertFalse(self.store.forget("akm_missing"))
        self.assertEqual(len(self.store.forgetting_receipts(rec["akousma_id"])), 1)
        with self.assertRaises(ValueError):
            self.store.put(rec)

    def test_forget_keeps_shared_audio(self):
        data = b"RIFF-shared"
        uri = self.store.put_audio(data, ext="wav")
        digest = "sha256:" + __import__("hashlib").sha256(data).hexdigest()
        first = akousma.new_akousma(audio={"asset_id": "a1", "uri": uri, "content_hash": digest}, originating_app="oida")
        second = akousma.new_akousma(audio={"asset_id": "a2", "uri": uri, "content_hash": digest}, originating_app="germ")
        self.store.put(first)
        self.store.put(second)
        self.assertTrue(self.store.forget(first["akousma_id"], delete_audio=True))
        self.assertTrue(self.store.resolve_uri(uri).exists())
        receipt = self.store.forgotten(first["akousma_id"])
        self.assertTrue(receipt["shared_audio_preserved"])
        self.assertFalse(receipt["audio_deleted"])

    def test_v1_records_still_valid(self):
        rec = akousma.new_akousma(audio={"asset_id": "a1"}, originating_app="oida")
        rec["schema_version"] = "1.0.0"
        rec["lineage"].pop("relations", None)
        rec.pop("summary", None)
        self.assertEqual(akousma.validation_errors(rec), [])

    def test_location_roundtrip_and_queries(self):
        here = akousma.new_akousma(
            audio={"asset_id": "a1"},
            originating_app="oida",
            location=akousma.location(6.2442, -75.5812, label="río Medellín", source="gps"),
            capture=akousma.capture("past", seconds=30),
        )
        far = akousma.new_akousma(
            audio={"asset_id": "a2"},
            originating_app="oida",
            location=akousma.location(52.52, 13.405, label="Berlin"),
        )
        unlocated = akousma.new_akousma(audio={"asset_id": "a3"}, originating_app="germ")
        for rec in (here, far, unlocated):
            self.store.put(rec)

        located_ids = {r["akousma_id"] for r in self.store.locations()}
        self.assertEqual(located_ids, {here["akousma_id"], far["akousma_id"]})
        self.assertEqual(
            [r["akousma_id"] for r in self.store.query(has_location=False)],
            [unlocated["akousma_id"]],
        )
        nearby = self.store.near(6.2450, -75.5800, radius_km=2.0)
        self.assertEqual([r["akousma_id"] for r in nearby], [here["akousma_id"]])
        self.assertEqual(self.store.near(0.0, 0.0, radius_km=5.0), [])
        fetched = self.store.get(here["akousma_id"])
        self.assertEqual(fetched["capture"]["direction"], "past")
        self.assertEqual(fetched["location"]["label"], "río Medellín")

    def test_unknown_fields_roundtrip_through_store(self):
        rec = akousma.new_akousma(audio={"asset_id": "a1"}, originating_app="oida")
        rec["weather"] = {"condition": "light rain"}
        self.store.put(rec)
        self.assertEqual(self.store.get(rec["akousma_id"])["weather"], {"condition": "light rain"})

    def test_covenant_query_and_reindex(self):
        under = akousma.new_akousma(
            audio={"asset_id": "a1"},
            originating_app="oida",
            covenant=akousma.covenant("river-covenant/2"),
        )
        free = akousma.new_akousma(audio={"asset_id": "a2"}, originating_app="oida")
        self.store.put(under)
        self.store.put(free)
        self.assertEqual(
            [r["akousma_id"] for r in self.store.query(covenant_id="river-covenant/2")],
            [under["akousma_id"]],
        )
        self.assertEqual(self.store.query(covenant_id="other-covenant"), [])
        self.store.conn.execute("UPDATE akousmata SET covenant_id=NULL")
        self.store.conn.commit()
        self.assertEqual(self.store.query(covenant_id="river-covenant/2"), [])
        self.store.reindex()
        self.assertEqual(
            [r["akousma_id"] for r in self.store.query(covenant_id="river-covenant/2")],
            [under["akousma_id"]],
        )

    def test_auditum_query_and_reindex(self):
        listenings = [
            {
                "listening_id": "lst_1",
                "listener_id": "oida",
                "listener_type": "agent",
                "created_at": "2026-07-22T12:00:00Z",
                "report_namespace": "oida.signal",
                "contract": "akouo/v0.9",
            },
            {
                "listening_id": "lst_2",
                "listener_id": "akouo",
                "listener_type": "agent",
                "created_at": "2026-07-22T12:00:01Z",
                "report_namespace": "akouo.acoulogical-object-listening",
                "contract": "akouo/v0.9",
            },
        ]
        accountable = akousma.new_akousma(
            audio={"asset_id": "a1"},
            originating_app="oida",
            auditum=akousma.auditum(
                listenings=listenings,
                disagreements=[{
                    "id": "dis_1",
                    "subject": "source",
                    "listening_ids": ["lst_1", "lst_2"],
                    "positions": [
                        {"listening_id": "lst_1", "statement": "undetermined"},
                        {"listening_id": "lst_2", "statement": "ambiguous object"},
                    ],
                    "status": "preserved",
                }],
                route_decisions=[proceed_decision("lst_1")],
            ),
        )
        legacy = akousma.new_akousma(audio={"asset_id": "a2"}, originating_app="oida")
        self.store.put(accountable)
        self.store.put(legacy)
        self.assertEqual(
            [record["akousma_id"] for record in self.store.query(has_auditum=True)],
            [accountable["akousma_id"]],
        )
        self.assertEqual(
            [record["akousma_id"] for record in self.store.query(has_disagreement=True)],
            [accountable["akousma_id"]],
        )
        self.assertEqual(
            [record["akousma_id"] for record in self.store.query(has_route_decision=True)],
            [accountable["akousma_id"]],
        )
        self.assertEqual(self.store.query(has_stop_decision=True), [])
        self.store.conn.execute(
            "UPDATE akousmata SET auditum_contract=NULL, listening_count=0, disagreement_count=0, honest_absence_count=0, route_decision_count=0, stop_decision_count=0"
        )
        self.store.conn.commit()
        self.assertEqual(self.store.query(has_auditum=True), [])
        self.store.reindex()
        self.assertEqual(
            [record["akousma_id"] for record in self.store.query(has_disagreement=True)],
            [accountable["akousma_id"]],
        )

    def test_decision_only_record_is_stored_and_queryable(self):
        record = akousma.new_akousma(
            originating_app="oida",
            source_type="unknown",
            origin="live-input",
            subject="quiet-hours capture request",
            auditum=akousma.auditum(route_decisions=[akousma.route_decision(
                "decision-capture-store-1",
                gate="capture",
                outcome="refuse",
                subject="audio capture",
                reason="Quiet hours close the ear.",
                actor="covenant-gate",
            )]),
        )
        self.store.put(record)
        self.assertEqual(self.store.get(record["akousma_id"])["subject"], "quiet-hours capture request")
        self.assertEqual(
            [item["akousma_id"] for item in self.store.query(has_stop_decision=True)],
            [record["akousma_id"]],
        )

    def test_reindex_rehoists_location(self):
        rec = akousma.new_akousma(
            audio={"asset_id": "a1"},
            originating_app="oida",
            location=akousma.location(6.2442, -75.5812),
        )
        self.store.put(rec)
        self.store.conn.execute("UPDATE akousmata SET lat=NULL, lon=NULL")
        self.store.conn.commit()
        self.assertEqual(self.store.locations(), [])
        self.store.reindex()
        self.assertEqual(
            [r["akousma_id"] for r in self.store.locations()], [rec["akousma_id"]]
        )


if __name__ == "__main__":
    unittest.main()
