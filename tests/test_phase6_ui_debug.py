from __future__ import annotations

import zipfile
from pathlib import Path

import httpx

from app.core.config import Settings
from app.core.utils import new_id
from app.db.pool import DatabasePool
from app.main import create_app
from scripts.make_release import build_release_zip


async def test_ui_dashboard_and_static_assets_served(client: httpx.AsyncClient) -> None:
    root = await client.get("/")
    assert root.status_code == 200
    assert "+ New Chat" in root.text
    assert "/static/app.js" in root.text

    js = await client.get("/static/app.js")
    assert js.status_code == 200
    assert "startNewChat" in js.text

    css = await client.get("/static/styles.css")
    assert css.status_code == 200
    assert ".turn-card" in css.text


async def test_debug_trace_and_kb_article_detail_endpoints(client: httpx.AsyncClient) -> None:
    r = await client.post(
        "/v1/runs",
        json={
            "request_id": "dbg-req-1",
            "session_id": "sess_dbg",
            "question": "What is PostgreSQL?",
        },
    )
    assert r.status_code == 202
    run_id = r.json()["run_id"]

    dbg = await client.get(f"/v1/runs/{run_id}/debug")
    assert dbg.status_code == 200
    body = dbg.json()
    assert body["run"]["run_id"] == run_id
    assert body["run"]["session_id"] == "sess_dbg"
    assert any(e["event_type"] == "RUN_CREATED" for e in body["events"])

    # Seed an article, alias, and passage, then inspect via /v1/kb/articles/{article_id}.
    db: DatabasePool = client.app.state.db  # type: ignore[attr-defined]
    art_id = new_id("art")
    async with db.pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO articles (article_id, canonical_url, title, status, word_count)
            VALUES ($1, 'https://en.wikipedia.org/wiki/PostgreSQL', 'PostgreSQL', 'READY', 500);
            """,
            art_id,
        )
        await conn.execute(
            """
            INSERT INTO url_aliases (alias_url, article_id, alias_type)
            VALUES ('https://en.wikipedia.org/wiki/Postgres', $1, 'REDIRECT');
            """,
            art_id,
        )
        await conn.execute(
            """
            INSERT INTO passages (passage_id, article_id, chunk_index, section_title, content)
            VALUES ($1, $2, 0, 'Introduction', 'PostgreSQL is a free and open-source RDBMS.');
            """,
            new_id("pas"),
            art_id,
        )

    art_resp = await client.get(f"/v1/kb/articles/{art_id}")
    assert art_resp.status_code == 200
    art_data = art_resp.json()
    assert art_data["article"]["title"] == "PostgreSQL"
    assert len(art_data["aliases"]) == 1
    assert len(art_data["passages"]) == 1


async def test_demo_access_code_protects_run_creation(test_settings: Settings) -> None:
    gated = test_settings.model_copy(update={"DEMO_ACCESS_CODE": "secret-demo-42"})
    app = create_app(gated)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as ac:
            unauth = await ac.post(
                "/v1/runs",
                json={"request_id": "gate-1", "question": "Blocked without code"},
            )
            assert unauth.status_code == 401

            auth = await ac.post(
                "/v1/runs",
                headers={"X-Demo-Access-Code": "secret-demo-42"},
                json={"request_id": "gate-1", "question": "Allowed with code"},
            )
            assert auth.status_code == 202


def test_release_zip_excludes_secrets_and_venv(tmp_path: Path) -> None:
    zip_path = build_release_zip(tmp_path / "release.zip")
    assert zip_path.exists()
    with zipfile.ZipFile(zip_path, "r") as zf:
        names = zf.namelist()
    assert any(n.endswith("Dockerfile") for n in names)
    assert any(n.endswith("docker-compose.yml") for n in names)
    assert any(n.endswith("app/ui/index.html") for n in names)
    assert not any(n.endswith("/.env") or n == ".env" for n in names)
    assert not any(".venv" in n for n in names)
    assert not any(".git/" in n for n in names)
