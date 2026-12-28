"""Inline audio is subject to the same export decisions as embedded media."""
import base64
import hashlib

import auditum
import pytest

from akousma import AkousmataStore, new_akousma
from akousma import auditum_bridge as bridge


# One silent 48 kHz Opus frame in a streaming WebM container.
_WEBM = base64.b64decode(
    "GkXfo59ChoEBQveBAULygQRC84EIQoKEd2VibUKHgQRChYECGFOAZwH/////////FUmpZpUq17GDD0"
    "JATYCETGF2ZldBhExhdmYWVK5r7a4BAAAAAAAAZNeBAXPFiAAAAAAAAAABnIEAIrWcg3VuZIiBAIaG"
    "QV9PUFVTVqqDYy6gVruEBMS0AIOBAiPjg4QBMS0A4ZGfgQG1iEDncAAAAAAAYmSBEGOik09wdXNIZW"
    "FkAQE4AYC7AAAAAAAfQ7Z1oeeBAKOHgQAAgPj//qCToYeBABUA+P/+m4EIdaKEALmmCw=="
)


def _copies():
    return {
        "webm_base64": base64.b64encode(_WEBM).decode(),
        "m4a_base64": base64.b64encode(b"\x00\x00\x00\x18ftypM4A " + bytes(12)).decode(),
        "aiff_base64": base64.b64encode(b"FORM\x00\x00\x00\x10AIFFCOMM" + bytes(8)).decode(),
        "caf_base64": base64.b64encode(b"caff\x00\x01\x00\x00desc" + bytes(12)).decode(),
        "ogg_base64": base64.b64encode(b"OggS\x00\x02" + bytes(20)).decode(),
        "attachment": base64.urlsafe_b64encode(_WEBM).decode().rstrip("="),
    }


def test_inline_audio_labels_and_detached_values():
    formats = (
        "wav wave flac mp3 ogg oga opus webm m4a m4b aac aiff aif aifc caf mp4 mka mkv alac "
        "pcm amr wma audio sound clip recording sample weba vorbis pcm_s16le"
    ).split()
    for name in formats:
        for token in "base64 b64 bytes data blob payload raw encoded inline content buf buffer".split():
            for field in (f"{name}_{token}", f"{token}-{name}", f"capture.{name.upper()}{token.title()}"):
                assert bridge.is_inline_audio_entry(field, "opaque"), field
    for target in ({"key": "weba_payload"}, {"namespace": "raw_audio"}, {"path": ["capture", "webmBytes"]}):
        assert bridge.has_inline_audio_payload([dict(target, value="opaque")])
    assert bridge.has_inline_audio_payload({"samples": [1, 2]})
    assert bridge.has_inline_audio_payload({"pcm": "opaque"})
    assert bridge.has_inline_audio_payload("data:application/octet-stream;base64," + _copies()["webm_base64"])
    for mime in ("audio/pcm", "audio/webm", "video/webm", "application/ogg"):
        assert bridge.has_inline_audio_payload({"extra": [f"note DATA:{mime};base64,AA=="]})


@pytest.mark.parametrize("header", [
    b"RIFF\x10\x00\x00\x00WAVE", b"fLaC", b"OggS", b"ID3", b"FORM1234AIFF", b"FORM1234AIFC", b"caff",
    b"\x1a\x45\xdf\xa3", b"#!AMR\n", bytes.fromhex("3026b2758e66cf11a6d900aa0062ce6c"),
    *(bytes([255, second]) for second in (0xfb, 0xf3, 0xf2, 0xf1, 0xf9)),
    *(b"\x00\x00\x00\x18ftyp" + brand for brand in (
        b"M4A ", b"M4B ", b"mp41", b"mp42", b"isom", b"iso2", b"qt  ", b"3gp4",
    )),
])
def test_arbitrary_keys_and_lists_use_decoded_media_headers(header):
    data = header + b"\xfb\xff" * 40
    for encode in (base64.b64encode, base64.urlsafe_b64encode):
        text = encode(data).decode()
        wrapped = " \r\n".join(text[i:i + 5] for i in range(0, len(text), 5))
        for candidate in (text, text.rstrip("="), wrapped, wrapped.rstrip("=")):
            assert bridge.is_inline_audio_entry("misc", candidate)
            assert bridge.has_inline_audio_payload({"unrelated": [candidate]})


def test_normal_metadata_and_invalid_encodings_are_not_audio():
    ordinary = {
        "recording_id": "akm_01JZ3W64PM3D8JKEVVFP7BQERZ",
        "sample_rate": 48000,
        "audio_metadata": {"container": "webm", "codec": "opus"},
        "clip_duration": 12,
        "sound": "Soft waves and a clip of a bell.",
        "sha256": hashlib.sha256(_WEBM).hexdigest(),
        "audio_content_hash": hashlib.sha256(_WEBM).hexdigest(),
        "recording_content_id": "sfl_clip_01",
        "image": "data:application/octet-stream;base64," + base64.b64encode(b"RIFF0123WEBP" + bytes(32)).decode(),
        "ids": ["SUQz", "UklGR", "GkXfo", "data:video/webmaster", "data:application/oggish"],
    }
    for raw in (b"RIFF0123WEBP" + bytes(32), b"FORM1234ILBM" + bytes(32), b"1234ftypavif" + bytes(32),
                b"OggS" + bytes(11), b"ID3", b"\xff\xf1", b"\x1a\x45\xdf\xa3" + bytes(10)):
        ordinary["ids"].append(base64.b64encode(raw).decode())
    valid = base64.b64encode(_WEBM).decode()
    ordinary["ids"].extend([valid[:64] + "!", valid[:64] + "a", valid[:64] + "=junk", valid + "==="])
    assert not bridge.has_inline_audio_payload(ordinary)
    assert bridge._split_inline_audio(ordinary) == (ordinary, [])


def test_store_excludes_inline_containers_before_and_after_withdrawal(tmp_path):
    digest = hashlib.sha256(_WEBM).hexdigest()
    copies = _copies()
    with AkousmataStore(tmp_path / "host") as store:
        record = new_akousma(
            audio={"asset_id": "take", "uri": store.put_audio(_WEBM, ext="webm"), "content_hash": digest},
            originating_app="oida",
        )
        record["created_at"] = "2020-01-01T00:00:00Z"
        record["provenance"]["consent_status"] = "owned"
        record["extensions"]["capture"] = {**copies, "sample_rate": 48000}
        record["miscellaneous"] = [{"insert": copies["attachment"]}]
        rid = store.put(record)
        overlay = store.append_overlay(rid, kind="annotation", payload={"arbitrary": [copies["attachment"]]})
        local = store.export_record_as_auditum(rid)
        assert bridge.auditum_to_akousma(local, verify_legacy_digest=True) == record
        assert bridge.auditum_extract_overlays(local) == [overlay]
        bundle = tmp_path / "grant"
        options = {"media_release_audience": "research", "media_release_authority": "owner"}
        store.export_record_as_auditum(rid, bundle, **options)
        grant = store.put_auditum(bundle)
        assert grant["media"][0]["sha256"] == digest
        store.approve_auditum_media(grant["archive_sha256"], audience="research", receipt_ids=grant["head_ids"])
        for revoked in (False, True):
            if revoked:
                auditum.append_layer(bundle, {
                    "kind": "governance", "subtype": "media_release", "authority": "owner",
                    "media_releases": [{
                        "genesis_id": grant["genesis_id"], "media_sha256": digest, "audience": "research",
                        "authorized_by": "owner", "basis": "withdrawn", "revoked": True,
                    }],
                }, created_at="2020-01-02T00:00:00Z")
                store.put_auditum(bundle)
                assert store.media_revoked(rid, digest, audience="research")
                with pytest.raises(ValueError, match="revoked"):
                    store.export_record_as_auditum(rid, **options)
            for projection in ("full", "redacted", "absent"):
                path = tmp_path / f"{projection}-{revoked}.auditum"
                store.export_record_as_auditum(rid, path, include_audio=False, target_projection=projection, **options)
                container = auditum.load_container(path)
                assert not any(m["status"] == "embedded" for m in container.manifest["media"])
                contents = b"".join(container.payloads.values())
                assert _WEBM not in contents and all(value.encode() not in contents for value in copies.values())
                layers, _ = bridge._extract_layers_and_disclosures(container)
                profile = layers[container.manifest["genesis_id"]]["ext"][bridge.AUDITUM_AKOUSMA_PROFILE_ID]
                assert profile["extensions"]["capture"] == {"sample_rate": 48000}
                assert not bridge.has_inline_audio_payload(layers)
        assert store.get(rid) == record
