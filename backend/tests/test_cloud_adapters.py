"""2단계 클라우드 이관(Neon Postgres · Vercel Blob · Redis Pub/Sub · Cron · 외부 STT/LLM · TURN)
어댑터 단위·통합 검증.

실제 외부 계정(Vercel/Neon/Upstash/Groq/coturn) 없이도 HTTP 모킹(`httpx.MockTransport`)과
인메모리 Pub/Sub 버스(`MemoryPubSubBus`)로 모든 경계 조건·보안·호환성을 결정적으로 검증한다.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import io
import json
import wave
from datetime import UTC, datetime
from pathlib import Path

import httpx
import numpy as np
import pytest
from fastapi.testclient import TestClient

from teamflow.api.main import app as fastapi_app
from teamflow.audio.chunk_store import ChunkStore
from teamflow.call.rooms import CallRooms
from teamflow.call.signaling import Peer
from teamflow.chat.attachments import AttachmentStore
from teamflow.chat.hub import ChatHub
from teamflow.config import Settings, get_settings, normalize_database_url, safe_dump
from teamflow.jobs import retention
from teamflow.meeting.llm import OpenAICompatibleLLMClient
from teamflow.pipeline.runtime import build_transcriber
from teamflow.pipeline.stt_api import OpenAICompatibleTranscriber, pcm_float32_to_wav_bytes
from teamflow.storage.blob import BlobStorageError, VercelBlobStorage, validate_relative_blob_key
from teamflow.storage.pubsub import MemoryPubSubBus


def test_normalize_database_url_for_neon_and_sqlite():
    assert (
        normalize_database_url("postgres://u:p@ep-cool.neon.tech/neondb?sslmode=require")
        == "postgresql+psycopg://u:p@ep-cool.neon.tech/neondb?sslmode=require"
    )
    assert (
        normalize_database_url("postgresql://u:p@host:5432/db")
        == "postgresql+psycopg://u:p@host:5432/db"
    )
    assert (
        normalize_database_url("postgresql+psycopg://u:p@host:5432/db")
        == "postgresql+psycopg://u:p@host:5432/db"
    )
    assert normalize_database_url("sqlite:///./demo.db") == "sqlite:///./demo.db"


def test_uses_null_pool_from_flag_or_vercel_env(monkeypatch):
    monkeypatch.delenv("VERCEL", raising=False)
    assert Settings(db_use_null_pool=False).uses_null_pool() is False
    assert Settings(db_use_null_pool=True).uses_null_pool() is True

    # Fluid Compute(VERCEL=1)에서는 명시적 플래그 없이는 소규모 커넥션 풀을 유지해
    # 매 요청마다 TLS+SCRAM 재핸드셰이크 지연을 피한다.
    monkeypatch.setenv("VERCEL", "1")
    assert Settings(db_use_null_pool=False).uses_null_pool() is False
    assert Settings(db_use_null_pool=True).uses_null_pool() is True


def test_parse_ice_servers_static_turn_and_coturn_hmac():
    static_settings = Settings(
        turn_urls="turn:turn.example.com:3478, turns:turn.example.com:5349",
        turn_username="teamuser",
        turn_credential="secret-pass",
    )
    servers = static_settings.parse_ice_servers(user_id=7)
    assert len(servers) == 2
    assert servers[1]["urls"] == [
        "turn:turn.example.com:3478",
        "turns:turn.example.com:5349",
    ]
    assert servers[1]["username"] == "teamuser"
    assert servers[1]["credential"] == "secret-pass"

    hmac_settings = Settings(
        turn_urls="turns:coturn.example.com:5349",
        turn_shared_secret="coturn-hmac-key",
        turn_credential_ttl_sec=600,
    )
    hmac_servers = hmac_settings.parse_ice_servers(user_id=42, now=1_700_000_000.0)
    turn_entry = hmac_servers[1]
    assert turn_entry["urls"] == "turns:coturn.example.com:5349"
    assert turn_entry["username"] == "1700000600:42"
    expected = base64.b64encode(
        hmac.new(b"coturn-hmac-key", b"1700000600:42", hashlib.sha1).digest()
    ).decode("ascii")
    assert turn_entry["credential"] == expected

    # 시크릿은 safe_dump 에 절대 노출되면 안 된다
    dumped = safe_dump(hmac_settings)
    assert "turn_shared_secret" not in dumped
    assert "turn_credential" not in dumped
    assert "storage_backend" in dumped


def _make_fake_blob_storage() -> tuple[VercelBlobStorage, dict[str, bytes], list[httpx.Request]]:
    """인메모리 Vercel Blob v2 서버를 httpx.MockTransport 로 시뮬레이션한다."""
    store: dict[str, bytes] = {}
    requests_seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests_seen.append(request)
        if request.headers.get("authorization") != "Bearer vercel_blob_rw_fakestore_secret":
            return httpx.Response(401, text="unauthorized")

        if request.method == "PUT" and request.url.host == "vercel.com":
            assert request.url.path in ("/api/blob/", "/api/blob")
            pathname = request.url.params.get("pathname", "")
            assert pathname
            assert request.headers.get("x-vercel-blob-access") == "private"
            assert request.headers.get("x-vercel-blob-store-id") == "fakestore"
            assert request.headers.get("x-api-version") == "13"
            assert request.headers.get("x-add-random-suffix") == "0"
            assert request.headers.get("x-allow-overwrite") == "1"
            store[pathname] = bytes(request.content)
            blob_url = f"https://fakestore.private.blob.vercel-storage.com/{pathname}"
            return httpx.Response(
                200,
                json={
                    "pathname": pathname,
                    "url": blob_url,
                    "downloadUrl": f"{blob_url}?download=1",
                },
            )

        if (
            request.method == "GET"
            and request.url.host == "vercel.com"
            and request.url.path == "/api/blob"
        ):
            prefix = request.url.params.get("prefix", "")
            blobs = [
                {
                    "pathname": k,
                    "url": f"https://fakestore.private.blob.vercel-storage.com/{k}",
                    "downloadUrl": f"https://fakestore.private.blob.vercel-storage.com/{k}?download=1",
                    "size": len(v),
                }
                for k, v in sorted(store.items())
                if k.startswith(prefix)
            ]
            return httpx.Response(200, json={"blobs": blobs, "hasMore": False})

        if (
            request.method == "GET"
            and request.url.host == "fakestore.private.blob.vercel-storage.com"
        ):
            path = request.url.path.lstrip("/")
            if path not in store:
                return httpx.Response(404, text="not found")
            return httpx.Response(200, content=store[path])

        if request.method == "POST" and request.url.path == "/api/blob/delete":
            body = json.loads(request.content.decode("utf-8"))
            for url in body.get("urls", []):
                key = str(url).split("fakestore.private.blob.vercel-storage.com/", 1)[-1]
                store.pop(key, None)
            return httpx.Response(200, json={"ok": True})

        return httpx.Response(404, text="unknown")

    storage = VercelBlobStorage(
        token="vercel_blob_rw_fakestore_secret",
        transport=httpx.MockTransport(handler),
    )
    return storage, store, requests_seen


def test_vercel_blob_storage_and_traversal_guard():
    with pytest.raises(BlobStorageError):
        validate_relative_blob_key("../secret.txt")
    with pytest.raises(BlobStorageError):
        validate_relative_blob_key("/etc/passwd")
    with pytest.raises(BlobStorageError):
        VercelBlobStorage(token="")

    blob, store, _ = _make_fake_blob_storage()
    uploaded = blob.put_bytes("meetings/1/tracks/2/000000.chunk", b"abc123")
    assert uploaded.pathname == "meetings/1/tracks/2/000000.chunk"
    assert blob.get_bytes("meetings/1/tracks/2/000000.chunk") == b"abc123"

    deleted_count, freed = blob.delete_prefix("meetings/1/tracks/2")
    assert deleted_count == 1
    assert freed == 6
    assert store == {}


def test_chunk_store_attachment_store_and_retention_delegate_to_vercel_blob(
    tmp_path: Path, monkeypatch
):
    blob, store, _ = _make_fake_blob_storage()

    # 1) ChunkStore + AES-GCM 암호화 왕복
    monkeypatch.setenv("AUDIO_ENCRYPTION_SECRET", "cloud-chunk-secret-key")
    get_settings.cache_clear()
    try:
        chunks = ChunkStore(root=tmp_path / "audio", blob=blob)
        chunks.write(10, 3, 0, b"first-chunk")
        chunks.write(10, 3, 1, b"second-chunk")

        raw_stored = store["meetings/10/tracks/3/000000.chunk"]
        assert raw_stored.startswith((b"TFGCM1:", b"TFGCM2:"))
        assert chunks.stored_seqs(10, 3) == [0, 1]
        assert chunks.read(10, 3, 0) == b"first-chunk"
        assert chunks.total_bytes(10, 3) > len(b"first-chunk") + len(b"second-chunk")

        out_file = tmp_path / "joined.bin"
        assert chunks.concatenate(10, 3, out_file) == 2
        assert out_file.read_bytes() == b"first-chunksecond-chunk"
    finally:
        monkeypatch.delenv("AUDIO_ENCRYPTION_SECRET", raising=False)
        get_settings.cache_clear()

    # 2) AttachmentStore
    attachments = AttachmentStore(root=tmp_path / "att", blob=blob)
    att_key = attachments.write(1, 2, 99, b"hello-attachment")
    assert attachments.read(att_key) == b"hello-attachment"
    removed, freed, err = attachments.remove(att_key)
    assert removed is True and freed == len(b"hello-attachment") and err is None

    # 3) retention._safe_remove 가 Vercel Blob prefix 를 삭제
    monkeypatch.setattr(retention, "get_vercel_blob_storage", lambda: blob)
    ok_rm, freed_audio, rm_err = retention._safe_remove(tmp_path / "audio", "meetings/10/tracks/3")
    assert ok_rm is True and freed_audio > 0 and rm_err is None
    assert "meetings/10/tracks/3/000000.chunk" not in store


def test_chat_hub_and_call_rooms_multi_instance_pubsub_relay():
    async def scenario():
        bus = MemoryPubSubBus()

        # 채팅 허브 2개 인스턴스
        hub_a = ChatHub()
        hub_b = ChatHub()
        await hub_a.attach_bus(bus)
        await hub_b.attach_bus(bus)

        recv_a: list[dict] = []
        recv_b: list[dict] = []

        async def send_a(msg: dict) -> None:
            recv_a.append(msg)

        async def send_b(msg: dict) -> None:
            recv_b.append(msg)

        await hub_a.join(5, "conn-a", send_a)
        await hub_b.join(5, "conn-b", send_b)
        await hub_a.publish(5, {"kind": "message", "text": "멀티 인스턴스 전달"})

        # A 에는 1회(로컬), B 에도 1회(버스 중계) — 중복 수신 없음
        assert recv_a == [{"kind": "message", "text": "멀티 인스턴스 전달"}]
        assert recv_b == [{"kind": "message", "text": "멀티 인스턴스 전달"}]

        # 통화 룸 2개 인스턴스 (B 는 A 입장 **이후에** 콜드스타트로 버스에 붙는 실전 시나리오)
        rooms_a = CallRooms()
        rooms_b = CallRooms()
        await rooms_a.attach_bus(bus)

        call_a: list[dict] = []
        call_b: list[dict] = []

        async def call_send_a(msg: dict) -> None:
            call_a.append(msg)

        async def call_send_b(msg: dict) -> None:
            call_b.append(msg)

        now = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
        peer_a = Peer(user_id=1, name="김민수", connection_id="c-a", joined_at=now)
        peer_b = Peer(user_id=2, name="이하늘", connection_id="c-b", joined_at=now)

        assert (await rooms_a.try_join(peer_a, 77, call_send_a)).allowed is True
        # 인스턴스 B 가 뒤늦게 콜드스타트하여 참가하더라도 peer_sync 로 A 를 즉시 인지한다
        await rooms_b.attach_bus(bus)
        assert (await rooms_b.try_join(peer_b, 77, call_send_b)).allowed is True

        # 양 인스턴스 모두 2명 로스터를 인지하고 offer/meta 가 양방향 원격 중계된다
        assert {p.user_id for p in rooms_a.state(77).peers} == {1, 2}
        assert {p.user_id for p in rooms_b.state(77).peers} == {1, 2}

        relay_res = await rooms_a.relay(
            77, peer_a, {"kind": "offer", "to": 2, "payload": "v=0\r\ns=video\r\n"}
        )
        assert relay_res.allowed is True
        answer_res = await rooms_b.relay(
            77, peer_b, {"kind": "meta", "to": 1, "payload": '{"micMuted":true}'}
        )
        assert answer_res.allowed is True
        offers = [m for m in call_b if m.get("kind") == "offer"]
        assert len(offers) == 1
        assert offers[0]["from"] == 1
        assert offers[0]["payload"] == "v=0\r\ns=video\r\n"

        await rooms_b.part(77, "c-b")
        assert [p.user_id for p in rooms_a.state(77).peers] == [1]

        await bus.close()

    asyncio.run(scenario())


def test_cron_maintenance_endpoint_auth_and_execution(monkeypatch):
    api_client = TestClient(fastapi_app)
    # 익명 요청은 시크릿 설정 여부와 무관하게 401 (설정 여부 정보 노출 차단)
    monkeypatch.delenv("CRON_SECRET", raising=False)
    get_settings.cache_clear()
    try:
        assert api_client.get("/api/internal/cron/maintenance").status_code == 401
        res_unconfigured = api_client.get(
            "/api/internal/cron/maintenance",
            headers={"Authorization": "Bearer any-token"},
        )
        assert res_unconfigured.status_code == 503
    finally:
        get_settings.cache_clear()

    # 설정 후 토큰 없음·오답은 401, 정답 Bearer 는 GET/POST 모두 200
    monkeypatch.setenv("CRON_SECRET", "super-secret-cron-token")
    get_settings.cache_clear()
    called = 0

    def fake_run_once() -> str:
        nonlocal called
        called += 1
        return "오디오 0건 삭제"

    monkeypatch.setattr("teamflow.jobs.local_maintenance.run_once", fake_run_once)
    try:
        assert api_client.get("/api/internal/cron/maintenance").status_code == 401
        assert (
            api_client.get(
                "/api/internal/cron/maintenance",
                headers={"Authorization": "Bearer wrong-token"},
            ).status_code
            == 401
        )
        ok_get = api_client.get(
            "/api/internal/cron/maintenance",
            headers={"Authorization": "Bearer super-secret-cron-token"},
        )
        assert ok_get.status_code == 200
        assert ok_get.json() == {"ok": True, "summary": "오디오 0건 삭제"}

        ok_post = api_client.post(
            "/api/internal/cron/maintenance",
            headers={"Authorization": "Bearer super-secret-cron-token"},
        )
        assert ok_post.status_code == 200
        assert called == 2
    finally:
        monkeypatch.delenv("CRON_SECRET", raising=False)
        get_settings.cache_clear()


def test_openai_compatible_transcriber_wav_encoding_and_groq_verbose_json():
    samples = np.linspace(-0.5, 0.5, 1600, dtype=np.float32)
    wav_bytes = pcm_float32_to_wav_bytes(samples, 16000)
    with wave.open(io.BytesIO(wav_bytes), "rb") as reader:
        assert reader.getnchannels() == 1
        assert reader.getsampwidth() == 2
        assert reader.getframerate() == 16000
        assert reader.getnframes() == 1600

    seen_auth: list[str] = []
    seen_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_auth.append(request.headers.get("authorization", ""))
        seen_urls.append(str(request.url))
        return httpx.Response(
            200,
            json={
                "text": "내일까지 API 문서를 정리하겠습니다.",
                "segments": [
                    {
                        "start": 0.25,
                        "end": 2.4,
                        "text": " 내일까지 API 문서를 정리하겠습니다. ",
                        "avg_logprob": -0.15,
                    }
                ],
            },
        )

    transcriber = OpenAICompatibleTranscriber(
        base_url="https://api.groq.com/openai/v1",
        api_key="groq-test-key",
        model="whisper-large-v3-turbo",
        transport=httpx.MockTransport(handler),
    )
    assert transcriber.transcribe(np.array([], dtype=np.float32), 16000) == []

    segs = transcriber.transcribe(samples, 16000, language="ko")
    assert len(segs) == 1
    start_ms, end_ms, text, conf = segs[0]
    assert (start_ms, end_ms, text) == (250, 2400, "내일까지 API 문서를 정리하겠습니다.")
    assert 0.8 <= conf <= 0.99
    assert seen_auth == ["Bearer groq-test-key"]
    assert seen_urls == ["https://api.groq.com/openai/v1/audio/transcriptions"]

    groq_settings = Settings(
        asr_backend="groq",
        asr_api_key="groq-test-key",
        asr_model="whisper-large-v3-turbo",
    )
    built = build_transcriber(groq_settings)
    assert isinstance(built, OpenAICompatibleTranscriber)
    assert built.base_url == "https://api.groq.com/openai/v1"


def test_openai_compatible_llm_client_vercel_gateway_and_markdown_fallback():
    captured: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("authorization") == "Bearer gw-test-key"
        body = json.loads(request.content.decode("utf-8"))
        captured.append(body)
        content = (
            "```json\n"
            + json.dumps(
                {
                    "summary": "배포 아키텍처를 Neon 과 Vercel Blob 으로 확정했습니다.",
                    "decisions": [
                        {
                            "content": "데이터베이스를 Neon Postgres 로 전환한다.",
                            "supersedes_hint": None,
                            "evidence_utterance_ids": [1],
                        }
                    ],
                    "tasks": [],
                    "unresolved_issues": [],
                    "next_agenda": [],
                },
                ensure_ascii=False,
            )
            + "\n```"
        )
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": content}}]},
        )

    client = OpenAICompatibleLLMClient(
        base_url="https://ai-gateway.vercel.sh/v1",
        model="openai/gpt-4o-mini",
        api_key="gw-test-key",
        transport=httpx.MockTransport(handler),
    )
    analysis = client.analyze_meeting("[1] 김민수: Neon Postgres 로 전환합시다.")
    assert analysis.summary.startswith("배포 아키텍처")
    assert len(analysis.decisions) == 1
    assert captured[0]["response_format"]["type"] == "json_schema"


def test_openai_compatible_llm_client_falls_back_to_json_object_for_groq():
    modes: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        fmt = body["response_format"]["type"]
        modes.append(fmt)
        if fmt == "json_schema":
            return httpx.Response(400, json={"error": {"message": "json_schema unsupported"}})
        content = json.dumps(
            {
                "summary": "Groq llama-3.3 폴백 응답입니다.",
                "decisions": [],
                "tasks": [],
                "unresolved_issues": [],
                "next_agenda": [],
            },
            ensure_ascii=False,
        )
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    client = OpenAICompatibleLLMClient(
        base_url="https://api.groq.com/openai/v1",
        model="llama-3.3-70b-versatile",
        api_key="groq-llm-key",
        transport=httpx.MockTransport(handler),
    )
    analysis = client.analyze_meeting("[1] 김민수: 내일까지 정리합시다.")
    assert modes == ["json_schema", "json_object"]
    assert "Groq" in analysis.summary

