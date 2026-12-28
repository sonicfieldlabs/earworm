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
    b"\x1a\x45\xdf\xa3", b"#!AMR\n", b".snd", b"wvpk", b"MAC ",
    bytes.fromhex("3026b2758e66cf11a6d900aa0062ce6c"),
    bytes.fromhex("726966662e91cf11a5d628db04c10000"),
    # All ISO MPEG Audio (MPEG 1/2/2.5, Layers I/II/III, CRC & non-CRC) and ADTS AAC headers.
    *(bytes([255, second]) for second in (
        0xe2, 0xe3, 0xe4, 0xe5, 0xe6, 0xe7,
        0xf0, 0xf1, 0xf2, 0xf3, 0xf4, 0xf5, 0xf6, 0xf7,
        0xf8, 0xf9, 0xfa, 0xfb, 0xfc, 0xfd, 0xfe,
    )),
    b"\xff\xff\x90\x00",
    *(b"\x00\x00\x00\x18ftyp" + brand for brand in (
        b"M4A ", b"M4B ", b"M4P ", b"mp41", b"mp42", b"isom", b"iso2", b"qt  ", b"3gp4", b"3g2a",
    )),
])
def test_arbitrary_keys_and_lists_use_decoded_media_headers(header):
    data = header + b"\x90\x00" + b"\xab\xcd" * 40
    for encode in (base64.b64encode, base64.urlsafe_b64encode):
        text = encode(data).decode()
        unpadded = text.rstrip("=")
        wrapped = " \r\n".join(text[i:i + 5] for i in range(0, len(text), 5))
        wrapped_unpadded = " \r\n".join(unpadded[i:i + 5] for i in range(0, len(unpadded), 5))
        for candidate in (text, unpadded, wrapped, wrapped_unpadded):
            assert bridge.is_inline_audio_entry("misc", candidate)
            assert bridge.has_inline_audio_payload({"unrelated": [candidate]})


def test_mp3_mpeg25_and_crc_variants_excluded_from_metadata_exports(tmp_path):
    # Untagged MPEG-2.5 Layer III (FF E3, 8 kHz) and MPEG-1 Layer III CRC (FF FA).
    mp3_mpeg25 = b"\xff\xe3\x18\xc4" + b"\x00" * 68
    mp3_crc = b"\xff\xfa\x90\x00" + b"\x00" * 68
    for name, raw in (("mpeg25", mp3_mpeg25), ("mpeg1_crc", mp3_crc)):
        digest = hashlib.sha256(raw).hexdigest()
        b64_url = base64.urlsafe_b64encode(raw).decode().rstrip("=")
        b64_std = base64.b64encode(raw).decode()
        with AkousmataStore(tmp_path / name) as store:
            record = new_akousma(
                audio={"asset_id": name, "uri": store.put_audio(raw, ext="mp3"), "content_hash": digest},
                originating_app="oida",
            )
            record["created_at"] = "2020-01-01T00:00:00Z"
            record["provenance"]["consent_status"] = "owned"
            record["extensions"]["capture"] = {"blob_url": b64_url, "blob_std": b64_std, "rate": 8000}
            rid = store.put(record)
            bundle = tmp_path / f"{name}-grant"
            options = {"media_release_audience": "research", "media_release_authority": "owner"}
            store.export_record_as_auditum(rid, bundle, **options)
            grant = store.put_auditum(bundle)
            store.approve_auditum_media(grant["archive_sha256"], audience="research", receipt_ids=grant["head_ids"])
            auditum.append_layer(bundle, {
                "kind": "governance", "subtype": "media_release", "authority": "owner",
                "media_releases": [{
                    "genesis_id": grant["genesis_id"], "media_sha256": digest, "audience": "research",
                    "authorized_by": "owner", "basis": "withdrawn", "revoked": True,
                }],
            }, created_at="2020-01-02T00:00:00Z")
            store.put_auditum(bundle)
            for projection in ("full", "redacted", "absent"):
                out = tmp_path / f"{name}-{projection}.auditum"
                store.export_record_as_auditum(rid, out, include_audio=False, target_projection=projection, **options)
                container = auditum.load_container(out)
                contents = b"".join(container.payloads.values())
                assert b64_url.encode() not in contents and b64_std.encode() not in contents
                layers, _ = bridge._extract_layers_and_disclosures(container)
                profile = layers[container.manifest["genesis_id"]]["ext"][bridge.AUDITUM_AKOUSMA_PROFILE_ID]
                assert profile["extensions"]["capture"] == {"rate": 8000}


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
                b"OggS" + bytes(11), b"ID3", b"\xff\xf1", b"\x1a\x45\xdf\xa3" + bytes(10),
                b"\xff" * 32, b"\xff\xe9\x90\x00" + bytes(32), b"\xff\xe0\x90\x00" + bytes(32),
                b"\xff\xfb\x9c\x00" + bytes(32), b"\xff\xfa\xf0\x00" + bytes(32),
                b"\xff\xe3\x1c\x00" + bytes(32), b"\xff\xf1\x3c\x00" + bytes(32)):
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
