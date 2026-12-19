from __future__ import annotations

import io
import os
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

from app import config, db, main, process2_enricher, process3_stager


def _make_sample_image(color_a=(40, 120, 200), color_b=(230, 180, 60), size=(400, 300)) -> bytes:
    """Creates a realistic high-variance PNG (>25 KB) that passes the Pillow deterministic gate."""
    import random

    rng = random.Random(42)
    img = Image.new("RGB", size, color_a)
    px = img.load()
    for x in range(size[0]):
        for y in range(size[1]):
            base = color_b if ((x // 20) + (y // 20)) % 2 == 0 else color_a
            px[x, y] = (
                (base[0] + rng.randint(0, 40)) % 256,
                (base[1] + rng.randint(0, 40)) % 256,
                (base[2] + rng.randint(0, 40)) % 256,
            )
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_blank_image(size=(400, 300)) -> bytes:
    """Solid white image — MUST be rejected by Pillow post-model gate (stdev < 5.0)."""
    img = Image.new("RGB", size, (255, 255, 255))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture()
def isolated_env(tmp_path: Path, monkeypatch):
    test_db = tmp_path / "test_hub.db"
    test_uploads = tmp_path / "uploads"
    test_staged = tmp_path / "staged"
    test_uploads.mkdir()
    test_staged.mkdir()

    monkeypatch.setattr(config, "DB_PATH", test_db)
    monkeypatch.setattr(db, "DB_PATH", test_db)
    monkeypatch.setattr(config, "UPLOADS_DIR", test_uploads)
    monkeypatch.setattr(main, "UPLOADS_DIR", test_uploads)
    monkeypatch.setattr(process3_stager, "UPLOADS_DIR", test_uploads)
    monkeypatch.setattr(config, "STAGED_DIR", test_staged)
    monkeypatch.setattr(main, "STAGED_DIR", test_staged)
    monkeypatch.setattr(process3_stager, "STAGED_DIR", test_staged)

    monkeypatch.setenv("GEMINI_API_KEY", "test-fake-key")
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", "test-cf-account")
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "test-cf-token")
    monkeypatch.setenv("CLOUDFLARE_IMAGE_MODEL", "@cf/black-forest-labs/flux-2-klein-4b")
    monkeypatch.setenv("CLOUDFLARE_FALLBACK_MODEL", "@cf/black-forest-labs/flux-2-klein-9b")
    monkeypatch.setenv("ENABLE_GEMINI_IMAGE", "false")
    monkeypatch.setenv("MAKE_WEBHOOK_URL", "")
    monkeypatch.setenv("MONTHLY_IMAGE_LIMIT", "290")
    monkeypatch.setenv("IMAGE_ALERT_THRESHOLD_REMAINING", "100")

    db.init_db(test_db)
    return {"db": test_db, "uploads": test_uploads, "staged": test_staged}


def _seed_search(test_uploads: Path, test_db: Path) -> int:
    room_bytes = _make_sample_image((180, 170, 160), (80, 90, 110))
    room_file = test_uploads / "room_test123.png"
    room_file.write_bytes(room_bytes)
    insp_file = test_uploads / "insp_test123.png"
    insp_file.write_bytes(_make_sample_image((20, 60, 120), (200, 210, 220)))

    with db.get_conn(test_db) as conn:
        cur = conn.execute(
            """
            INSERT INTO search_requests (
                furniture_type, city, max_cost_ils, user_email,
                inspiration_image_path, room_image_path, room_image_hash,
                status, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'Active', ?)
            """,
            (
                "ספה",
                "באר שבע",
                500,
                "student@post.bgu.ac.il",
                "/media/uploads/insp_test123.png",
                "/media/uploads/room_test123.png",
                "roomhash1234",
                db.utc_now_iso(),
            ),
        )
        return int(cur.lastrowid)


def test_process2_gates_scoring_and_quarantine(isolated_env):
    sid = _seed_search(isolated_env["uploads"], isolated_env["db"])
    # Save a valid local product image so test works offline cleanly
    prod_img = isolated_env["uploads"] / "prod_sofa.png"
    prod_img.write_bytes(_make_sample_image())

    payload = process2_enricher.RawMatchesWebhookPayload(
        search_id=sid,
        trigger_source="make_webhook",
        matches=[
            # 1. Valid Agora listing in Beer Sheva (0 km)
            process2_enricher.RawMatchInput(
                source_site="אגורה",
                title="ספה תלת מושבית אפורה כמו חדשה",
                raw_city="באר שבע",
                style_match_level="גבוהה",
                listing_url="https://www.agora.co.il/toGet.asp?dealId=11111",
                image_url="/media/uploads/prod_sofa.png",
                description="ספה שמורה מאוד, קומה 2 ללא מעלית בשכונה ב",
            ),
            # 2. Valid Lamesira listing in Tel Aviv (~92 km away)
            process2_enricher.RawMatchInput(
                source_site="למסירה",
                title="ספה זוגית במצב טוב",
                raw_city="תל אביב",
                style_match_level="בינונית",
                listing_url="https://www.lamesira.co.il/item/22222",
                image_url="/media/uploads/prod_sofa.png",
                description="ספה נוחה במצב טוב עם מעלית",
            ),
            # 3. Foreign domain (MUST be quarantined - Part A bug prevention!)
            process2_enricher.RawMatchInput(
                source_site="אגורה",
                title="כיסא מאתר זר",
                raw_city="באר שבע",
                style_match_level="גבוהה",
                listing_url="https://www.giventake.net/bad-ad-999",
                image_url="/media/uploads/prod_sofa.png",
                description="אמור להיחסם בדומיין",
            ),
            # 4. Duplicate of #1 (MUST be quarantined by SHA-256!)
            process2_enricher.RawMatchInput(
                source_site="אגורה",
                title="ספה תלת מושבית אפורה כמו חדשה",
                raw_city="באר שבע",
                style_match_level="גבוהה",
                listing_url="https://www.agora.co.il/toGet.asp?dealId=11111",
                image_url="/media/uploads/prod_sofa.png",
                description="כפילות",
            ),
            # 5. Missing image URL (MUST be quarantined!)
            process2_enricher.RawMatchInput(
                source_site="אגורה",
                title="ספה ללא תמונה",
                raw_city="באר שבע",
                style_match_level="גבוהה",
                listing_url="https://www.agora.co.il/toGet.asp?dealId=33333",
                image_url="",
                description="אין תמונה",
            ),
        ],
    )

    with patch.object(
        process2_enricher,
        "extract_attributes_with_gemini",
        side_effect=[
            (
                {
                    "item_condition": "כמו חדש",
                    "size_class": "גדול",
                    "floor_no_elevator": True,
                    "neighborhood": "שכונה ב",
                    "short_summary_he": "ספה אפורה כמו חדשה בבאר שבע",
                },
                "gemini_text",
            ),
            (
                {
                    "item_condition": "טוב",
                    "size_class": "גדול",
                    "floor_no_elevator": False,
                    "neighborhood": "",
                    "short_summary_he": "ספה זוגית בתל אביב",
                },
                "gemini_text",
            ),
        ],
    ):
        res = process2_enricher.run_process2_enrich(
            payload,
            db_path=isolated_env["db"],
            skip_network_fetch=True,
        )

    assert res["items_in"] == 5
    assert res["items_approved"] == 2
    assert res["items_quarantined"] == 3

    # Beer Sheva item: high visual match (35+35+25) + verified image (5) = 100 (pure visual, zero distance penalty!)
    bs_item = res["approved_items"][0]
    assert bs_item["city"] == "באר שבע"
    assert bs_item["distance_km"] == 0.0
    assert bs_item["estimated_delivery_ils"] == 320  # 250 large + 0 dist + 70 no elevator
    assert bs_item["fit_score"] == 100

    # Tel Aviv item: >80 km away -> higher delivery cost, medium visual match (20+20+14+5 = 59)
    tlv_item = res["approved_items"][1]
    assert tlv_item["city"] == "תל אביב-יפו"
    assert tlv_item["distance_km"] > 80.0
    assert tlv_item["estimated_delivery_ils"] == 530  # 250 large + 280 (>70km)
    assert tlv_item["fit_score"] == 59


def test_process2_rejects_bad_ai_schema_in_pydantic_gate(isolated_env):
    sid = _seed_search(isolated_env["uploads"], isolated_env["db"])
    prod_img = isolated_env["uploads"] / "prod2.png"
    prod_img.write_bytes(_make_sample_image())

    payload = process2_enricher.RawMatchesWebhookPayload(
        search_id=sid,
        matches=[
            process2_enricher.RawMatchInput(
                source_site="אגורה",
                title="שולחן",
                raw_city="באר שבע",
                listing_url="https://www.agora.co.il/toGet.asp?dealId=44444",
                image_url="/media/uploads/prod2.png",
                description="שולחן עץ",
            )
        ],
    )
    # AI hallucinates an invalid enum value -> Pydantic post-model gate MUST quarantine it!
    with patch.object(
        process2_enricher,
        "extract_attributes_with_gemini",
        return_value=({"item_condition": "מדהיםםם", "size_class": "ענקי", "floor_no_elevator": False}, "gemini_text"),
    ):
        res = process2_enricher.run_process2_enrich(payload, db_path=isolated_env["db"], skip_network_fetch=True)

    assert res["items_approved"] == 0
    assert res["items_quarantined"] == 1


def test_process3_retries_then_succeeds_and_caches_second_click(isolated_env):
    sid = _seed_search(isolated_env["uploads"], isolated_env["db"])
    prod_img = isolated_env["uploads"] / "prod_stage.png"
    prod_img.write_bytes(_make_sample_image())

    # Insert one catalog item
    with db.get_conn(isolated_env["db"]) as conn:
        cur = conn.execute(
            """
            INSERT INTO catalog_items (
                search_id, source_site, title, city, listing_url, url_hash,
                image_url, description, item_condition, size_class,
                distance_km, estimated_delivery_ils, total_cost_ils, fit_score, created_at
            ) VALUES (?, 'אגורה', 'ספה מודרנית', 'באר שבע',
                      'https://www.agora.co.il/toGet.asp?dealId=777', 'hash777',
                      '/media/uploads/prod_stage.png', 'ספה שמורה', 'טוב', 'גדול',
                      0.0, 250, 250, 92, ?)
            """,
            (sid, db.utc_now_iso()),
        )
        item_id = int(cur.lastrowid)

    good_png = _make_sample_image((100, 150, 200), (240, 120, 40), size=(512, 384))
    sleeps: list[int] = []

    # Simulate 2 transient failures (503, 429) then success on attempt 3!
    with patch.object(
        process3_stager,
        "_call_cloudflare_flux_once",
        side_effect=[
            (None, 503, "CF_HTTP_503"),
            (None, 429, "CF_HTTP_429"),
            (good_png, 200, "OK"),
        ],
    ) as mock_cf:
        first = process3_stager.run_process3_stage_item(
            item_id,
            db_path=isolated_env["db"],
            staged_dir=isolated_env["staged"],
            sleep_fn=lambda s: sleeps.append(s),
        )

    assert first["ok"] is True
    assert first["cache_hit"] is False
    assert first["provider_used"] == "cloudflare_flux2"
    assert first["retries_used"] == 2
    assert sleeps == [2, 5]
    assert mock_cf.call_count == 3

    # SECOND CLICK on same item -> MUST hit deterministic Cache (0 API calls, exact same URL!)
    with patch.object(process3_stager, "_call_cloudflare_flux_once") as mock_cf_2:
        second = process3_stager.run_process3_stage_item(
            item_id,
            db_path=isolated_env["db"],
            staged_dir=isolated_env["staged"],
        )

    assert second["ok"] is True
    assert second["cache_hit"] is True
    assert second["provider_used"] == "cache"
    assert second["staged_image_url"] == first["staged_image_url"]
    assert mock_cf_2.call_count == 0
    assert second["quota"]["images_used"] == 1
    assert second["quota"]["neurons_used"] == 89
    assert second["quota"]["cache_hits_saved"] == 1


def test_process3_fallback_after_3_gemini_failures_and_pillow_blank_gate(isolated_env):
    sid = _seed_search(isolated_env["uploads"], isolated_env["db"])
    prod_img = isolated_env["uploads"] / "prod_fb.png"
    prod_img.write_bytes(_make_sample_image())

    with db.get_conn(isolated_env["db"]) as conn:
        cur = conn.execute(
            """
            INSERT INTO catalog_items (
                search_id, source_site, title, city, listing_url, url_hash,
                image_url, description, item_condition, size_class,
                distance_km, estimated_delivery_ils, total_cost_ils, fit_score, created_at
            ) VALUES (?, 'למסירה', 'כורסה וינטג', 'באר שבע',
                      'https://www.lamesira.co.il/item/888', 'hash888',
                      '/media/uploads/prod_fb.png', 'כורסה', 'טוב', 'בינוני',
                      2.0, 120, 120, 90, ?)
            """,
            (sid, db.utc_now_iso()),
        )
        item_id = int(cur.lastrowid)

    # First test: Primary (4b) fails 3 times -> Fallback (9b) returns blank -> Pillow gate MUST reject!
    with patch.object(
        process3_stager,
        "_call_cloudflare_flux_once",
        side_effect=[
            (None, 503, "CF_HTTP_503"),
            (None, 503, "CF_HTTP_503"),
            (None, 503, "CF_HTTP_503"),
            (_make_blank_image(), 200, "OK"),
        ],
    ):
        bad = process3_stager.run_process3_stage_item(
            item_id,
            db_path=isolated_env["db"],
            staged_dir=isolated_env["staged"],
            sleep_fn=lambda _: None,
        )
    assert bad["ok"] is False
    assert "BLANK_OR_SOLID_IMAGE" in bad["error_code"] or "FILE_TOO_SMALL" in bad["error_code"]

    # Second test: Primary (4b) fails 3 times -> Fallback (9b) returns valid image -> succeeds!
    valid_fb = _make_sample_image((10, 90, 100), (200, 150, 90), size=(512, 512))
    with patch.object(
        process3_stager,
        "_call_cloudflare_flux_once",
        side_effect=[
            (None, 503, "CF_HTTP_503"),
            (None, 503, "CF_HTTP_503"),
            (None, 503, "CF_HTTP_503"),
            (valid_fb, 200, "OK"),
        ],
    ) as m_cf:
        ok_res = process3_stager.run_process3_stage_item(
            item_id,
            db_path=isolated_env["db"],
            staged_dir=isolated_env["staged"],
            sleep_fn=lambda _: None,
        )
    assert m_cf.call_count == 4
    assert ok_res["ok"] is True
    assert ok_res["provider_used"] == "cloudflare_flux2_fallback"


def test_quota_alert_triggers_at_5_remaining_once_per_utc_day(isolated_env, monkeypatch):
    # 10 primary images of 89 Neurons = 890 Neurons budget; threshold=5 -> 5th image leaves 5 -> ALERT!
    monkeypatch.setenv("DAILY_NEURONS_LIMIT", "890")
    monkeypatch.setenv("NEURONS_PER_PRIMARY_IMAGE", "89")
    monkeypatch.setenv("DAILY_IMAGE_ALERT_THRESHOLD_REMAINING", "5")

    sid = _seed_search(isolated_env["uploads"], isolated_env["db"])
    prod_img = isolated_env["uploads"] / "prod_q.png"
    prod_img.write_bytes(_make_sample_image())

    # Seed 4 previous successful staging images today (remaining = 6 -> no alert yet)
    for i in range(4):
        db.log_audit(
            run_id=f"SEED-{i}",
            search_id=sid,
            process_name="Process3_RoomStaging",
            trigger_source="ui_button_click",
            status="SUCCESS",
            provider_used="cloudflare_flux2",
            cache_hit=False,
            db_path=isolated_env["db"],
        )

    before = process3_stager.get_quota_status(db_path=isolated_env["db"])
    assert before["remaining"] == 6
    assert before["alert_active"] is False

    # Create 2 items and stage them: 5th image hits remaining=5 (fires alert ONCE), 6th hits 4 (no duplicate!)
    item_ids = []
    for k in (1, 2):
        with db.get_conn(isolated_env["db"]) as conn:
            cur = conn.execute(
                """
                INSERT INTO catalog_items (
                    search_id, source_site, title, city, listing_url, url_hash,
                    image_url, description, item_condition, size_class,
                    distance_km, estimated_delivery_ils, total_cost_ils, fit_score, created_at
                ) VALUES (?, 'אגורה', ?, 'באר שבע', ?, ?,
                          '/media/uploads/prod_q.png', 'תיאור', 'טוב', 'קטן',
                          1.0, 10, 10, 95, ?)
                """,
                (sid, f"רהיט {k}", f"https://www.agora.co.il/toGet.asp?dealId=900{k}", f"hq{k}", db.utc_now_iso()),
            )
            item_ids.append(int(cur.lastrowid))

    valid_img = _make_sample_image((50, 80, 180), (220, 200, 100), size=(512, 384))
    with (
        patch.object(process3_stager, "_call_cloudflare_flux_once", return_value=(valid_img, 200, "OK")),
        patch.object(process3_stager, "notify_quota_warning", return_value={"sent": True, "reason": "OK"}) as mock_mail,
    ):
        r5 = process3_stager.run_process3_stage_item(
            item_ids[0], db_path=isolated_env["db"], staged_dir=isolated_env["staged"]
        )
        r6 = process3_stager.run_process3_stage_item(
            item_ids[1], db_path=isolated_env["db"], staged_dir=isolated_env["staged"]
        )

    assert r5["quota"]["remaining"] == 5
    assert r5["quota"]["alert_active"] is True
    assert "נותרו כ-5 הדמיות" in r5["quota"]["alert_message"]
    assert r6["quota"]["remaining"] == 4
    assert mock_mail.call_count == 1  # Fired exactly ONCE per UTC day!


def test_full_api_end_to_end_flow(isolated_env):
    client = TestClient(main.app)

    # 1. Homepage & meta
    assert client.get("/").status_code == 200
    meta = client.get("/api/meta").json()
    assert "ספה" in meta["furniture_types"]
    assert "באר שבע" in meta["cities"]

    # 2. Submit new search inside Web App (replaces Google Forms)
    img_bytes = _make_sample_image()
    with patch.object(main, "run_local_live_scan_with_diagnostics", return_value=([], "agora=OK(0) | lemesira=OK(0)")):
        resp = client.post(
            "/api/searches",
            data={
                "furniture_type": "ספה",
                "city": "באר שבע",
                "max_cost_ils": "400",
                "user_email": "nir@bgu.ac.il",
            },
            files={
                "inspiration_image": ("insp.png", img_bytes, "image/png"),
                "room_image": ("room.png", img_bytes, "image/png"),
            },
        )
    assert resp.status_code == 200
    sid = resp.json()["search_id"]

    # 3. Verify active-requests endpoint (for Daniel's Make 20:00 scheduler)
    active = client.get("/api/active-requests").json()
    assert any(a["id"] == sid for a in active)

    # 4. Inbound Make Webhook triggers Process 2 automatically
    prod_file = isolated_env["uploads"] / "api_sofa.png"
    prod_file.write_bytes(img_bytes)
    with patch.object(
        process2_enricher,
        "extract_attributes_with_gemini",
        return_value=(
            {
                "item_condition": "כמו חדש",
                "size_class": "בינוני",
                "floor_no_elevator": False,
                "neighborhood": "שכונה ג",
                "short_summary_he": "ספה מעולה ליד האוניברסיטה",
            },
            "gemini_text",
        ),
    ):
        wh = client.post(
            "/api/webhook/raw-matches",
            json={
                "search_id": sid,
                "trigger_source": "make_webhook",
                "matches": [
                    {
                        "source_site": "אגורה",
                        "title": "ספה דו מושבית מעולה",
                        "raw_city": "באר שבע",
                        "style_match_level": "גבוהה",
                        "listing_url": "https://www.agora.co.il/toGet.asp?dealId=55555",
                        "image_url": "/media/uploads/api_sofa.png",
                        "description": "ספה שמורה בשכונה ג",
                    }
                ],
            },
        )
    assert wh.status_code == 200
    assert wh.json()["items_approved"] == 1

    # 5. Catalog query, CSV export, and close search watch
    cat = client.get(f"/api/catalog?search_id={sid}&sort_by=fit_score").json()
    assert len(cat) == 1
    assert cat[0]["fit_score"] == 100

    csv_resp = client.get(f"/api/export/catalog.csv?search_id={sid}")
    assert csv_resp.status_code == 200
    assert "ספה דו מושבית מעולה" in csv_resp.text

    close_resp = client.post(f"/api/searches/{sid}/close")
    assert close_resp.status_code == 200
    assert close_resp.json()["status"] == "Closed"


def test_edge_cases_corrupt_uploads_bad_inputs_and_health(isolated_env):
    client = TestClient(main.app)

    # Health endpoint
    h = client.get("/api/health")
    assert h.status_code == 200
    assert h.json()["status"] == "ok"

    valid_img = _make_sample_image()

    # 1. Corrupt/non-image file disguised as .jpg -> MUST return clean 400 (no 500 crash!)
    r_bad_img = client.post(
        "/api/searches",
        data={"furniture_type": "ספה", "city": "באר שבע", "max_cost_ils": "300", "user_email": ""},
        files={
            "inspiration_image": ("fake.jpg", b"NOT AN IMAGE AT ALL <script>", "image/jpeg"),
            "room_image": ("room.png", valid_img, "image/png"),
        },
    )
    assert r_bad_img.status_code == 400
    assert "אינו תמונה תקינה" in r_bad_img.json()["detail"]

    # 2. Invalid email -> clean 400
    r_bad_email = client.post(
        "/api/searches",
        data={"furniture_type": "ספה", "city": "באר שבע", "max_cost_ils": "300", "user_email": "not-an-email"},
        files={
            "inspiration_image": ("insp.png", valid_img, "image/png"),
            "room_image": ("room.png", valid_img, "image/png"),
        },
    )
    assert r_bad_email.status_code == 400

    # 3. Negative budget -> clean 400
    r_neg = client.post(
        "/api/searches",
        data={"furniture_type": "ספה", "city": "באר שבע", "max_cost_ils": "-50", "user_email": ""},
        files={
            "inspiration_image": ("insp.png", valid_img, "image/png"),
            "room_image": ("room.png", valid_img, "image/png"),
        },
    )
    assert r_neg.status_code == 400

    # 4. Unknown city -> clean 400
    r_city = client.post(
        "/api/searches",
        data={"furniture_type": "ספה", "city": "אטלנטיס", "max_cost_ils": "200", "user_email": ""},
        files={
            "inspiration_image": ("insp.png", valid_img, "image/png"),
            "room_image": ("room.png", valid_img, "image/png"),
        },
    )
    assert r_city.status_code == 400

    # 5. Non-existent IDs & wrong webhook secret -> clean 404 / 401
    assert client.post("/api/stage-item", json={"item_id": 99999}).status_code == 404
    assert client.post("/api/searches/99999/close").status_code == 404
    assert client.post("/api/searches/99999/run-daily").status_code == 404
    assert (
        client.post(
            "/api/webhook/raw-matches",
            json={"search_id": 1, "matches": []},
            headers={"X-Webhook-Secret": "wrong-secret"},
        ).status_code
        == 401
    )


def test_messy_make_webhook_batch_partial_quarantine_and_closed_daily(isolated_env):
    client = TestClient(main.app)
    sid = _seed_search(isolated_env["uploads"], isolated_env["db"])
    prod_file = isolated_env["uploads"] / "messy_sofa.png"
    prod_file.write_bytes(_make_sample_image())

    # Batch mixes: 1 malformed empty object, 1 string price "חינם" + valid item, 1 null raw_city!
    with patch.object(
        process2_enricher,
        "extract_attributes_with_gemini",
        return_value=(
            {
                "item_condition": "טוב",
                "size_class": "בינוני",
                "floor_no_elevator": False,
                "neighborhood": "",
                "short_summary_he": "ספה תקינה למרות שדות מבולגנים",
            },
            "gemini_text",
        ),
    ):
        resp = client.post(
            "/api/webhook/raw-matches",
            json={
                "search_id": sid,
                "trigger_source": "make_webhook",
                "matches": [
                    {"title": "", "listing_url": ""},  # malformed -> Quarantine, MUST NOT crash batch!
                    {
                        "source_site": "אגורה",
                        "title": "ספה <b>XSS-safe</b>",
                        "raw_city": "באר שבע",
                        "style_match_level": "גבוהה",
                        "listing_url": "https://www.agora.co.il/toGet.asp?dealId=66666",
                        "price_ils": "חינם",
                        "image_url": "/media/uploads/messy_sofa.png",
                        "description": "ספה מעולה",
                    },
                    {
                        "source_site": "אגורה",
                        "title": "מודעה ללא עיר",
                        "raw_city": None,
                        "listing_url": "https://www.agora.co.il/toGet.asp?dealId=66667",
                        "price_ils": None,
                        "image_url": "/media/uploads/messy_sofa.png",
                        "description": "ללא אזכור מיקום",
                    },
                ],
            },
        )
    assert resp.status_code == 200
    body = resp.json()
    assert body["items_in"] == 3
    assert body["items_approved"] == 1
    assert body["items_quarantined"] == 2

    # Close search watch -> daily scan MUST gracefully decline!
    assert client.post(f"/api/searches/{sid}/close").status_code == 200
    daily = client.post(f"/api/searches/{sid}/run-daily").json()
    assert daily["ok"] is False


def test_corrupted_cache_file_auto_regenerates(isolated_env):
    sid = _seed_search(isolated_env["uploads"], isolated_env["db"])
    prod_img = isolated_env["uploads"] / "prod_corrupt_cache.png"
    prod_img.write_bytes(_make_sample_image())

    with db.get_conn(isolated_env["db"]) as conn:
        cur = conn.execute(
            """
            INSERT INTO catalog_items (
                search_id, source_site, title, city, listing_url, url_hash,
                image_url, description, item_condition, size_class,
                distance_km, estimated_delivery_ils, total_cost_ils, fit_score, created_at
            ) VALUES (?, 'אגורה', 'שידה', 'באר שבע',
                      'https://www.agora.co.il/toGet.asp?dealId=9191', 'hash9191',
                      '/media/uploads/prod_corrupt_cache.png', 'שידה מעץ', 'טוב', 'בינוני',
                      1.0, 120, 120, 90, ?)
            """,
            (sid, db.utc_now_iso()),
        )
        item_id = int(cur.lastrowid)

    # Plant a tiny corrupted 10-byte file at the cache path -> Process 3 MUST NOT serve it!
    bad_cache = isolated_env["staged"] / f"staged_{item_id}_roomhash1234.png"
    bad_cache.write_bytes(b"corrupted!")

    good_png = _make_sample_image((30, 100, 170), (220, 190, 100), size=(512, 384))
    with patch.object(process3_stager, "_call_cloudflare_flux_once", return_value=(good_png, 200, "OK")):
        res = process3_stager.run_process3_stage_item(
            item_id, db_path=isolated_env["db"], staged_dir=isolated_env["staged"]
        )
    assert res["ok"] is True
    assert res["cache_hit"] is False
    assert bad_cache.stat().st_size >= 4_000


def test_israel_timezone_agora_cdn_passthrough_and_cloud_sync(isolated_env, monkeypatch):
    # 1. Timestamps MUST use Israel offset (+02:00 or +03:00), never UTC +00:00
    ts = db.utc_now_iso()
    assert ts.endswith("+02:00") or ts.endswith("+03:00"), f"Expected Israel TZ, got {ts}"

    # 2. Agora CDN cloud geo-block passthrough
    class _Resp403:
        status_code = 403
        content = b""

    with patch("app.process2_enricher.requests.get", return_value=_Resp403()):
        ok, reason, resolved = process2_enricher.verify_image_url_reachable(
            "https://cdn.agora.co.il/deals_images/2026-12/3246981.jpg?v=1"
        )
    assert ok is True
    assert reason == "AGORA_CDN_PASSTHROUGH"
    assert "cdn.agora.co.il/deals_images/" in resolved

    # 3. Supabase backup/restore mock check
    from app import cloud_persistence

    monkeypatch.setenv("SUPABASE_URL", "https://demo.supabase.co")
    monkeypatch.setenv("SUPABASE_KEY", "fake-service-key")
    uploaded: dict[str, bytes] = {}

    def _fake_up(remote_path, data, content_type="application/octet-stream"):
        uploaded[remote_path] = data
        return f"https://demo.supabase.co/storage/v1/object/public/furniture-media/{remote_path}"

    with patch.object(cloud_persistence, "upload_bytes_to_supabase", side_effect=_fake_up):
        assert cloud_persistence.backup_db_to_cloud(isolated_env["db"]) is True
    assert "state/furniture_hub.db" in uploaded
    assert uploaded["state/furniture_hub.db"].startswith(b"SQLite format 3")

    # Restore onto a brand-new path (simulating Render cold container boot!)
    cold_db = isolated_env["db"].parent / "cold_restored.db"
    with patch.object(
        cloud_persistence,
        "download_bytes_from_supabase",
        return_value=uploaded["state/furniture_hub.db"],
    ):
        assert cloud_persistence.restore_db_from_cloud(cold_db) is True
    assert cold_db.exists() and cold_db.stat().st_size > 0


def test_category_exclusion_and_vision_style_gate(isolated_env):
    from app.agora_lamesira_scanner import _title_matches_category
    from app.cities import calculate_fit_score, normalize_city

    # 1. Deterministic scanner exclusion gate: bookshelf-desk, Wanted ads & accessories MUST be blocked!
    assert _title_matches_category("ספרייה עם שולחן כתיבה / ספרייה עם ארונית", "שולחן סלון") is False
    assert _title_matches_category("שולחן אוכל נפתח 6 כיסאות", "שולחן סלון") is False
    assert _title_matches_category("מחפש שולחן סלון לבן", "שולחן סלון") is False
    assert _title_matches_category("כיסוי לספה תלת מושבית", "ספה") is False
    assert _title_matches_category("שולחן סלון עגול לבן", "שולחן סלון") is True

    # 2. Longest-city-first normalization: "בגן יבנה" MUST match "גן יבנה", NOT "יבנה"!
    assert normalize_city("למסירה בגן יבנה") == "גן יבנה"
    assert normalize_city("למסירה ביבנה") == "יבנה"

    # 3. Distance MUST NOT change visual fit score!
    score_near = calculate_fit_score(style_match_level="גבוהה", distance_km=1.0, has_valid_image=True)
    score_far = calculate_fit_score(style_match_level="גבוהה", distance_km=180.0, has_valid_image=True)
    assert score_near == score_far == 100

    sid = _seed_search(isolated_env["uploads"], isolated_env["db"])
    prod_img = isolated_env["uploads"] / "prod_cat.png"
    prod_img.write_bytes(_make_sample_image())

    payload = process2_enricher.RawMatchesWebhookPayload(
        search_id=sid,
        matches=[
            # Item 1: Already given away ("הפריט נמסר") -> MUST go to Quarantine before AI!
            process2_enricher.RawMatchInput(
                source_site="למסירה",
                title="ספה מודרנית",
                raw_city="גן יבנה",
                style_match_level="גבוהה",
                listing_url="https://lemesira.co.il/listings/sold-sofa-0",
                image_url="/media/uploads/prod_cat.png",
                description="הפריט נמסר בהצלחה, תודה לפונים",
            ),
            # Item 2: Gemini Vision flags category_match=False -> MUST go to Quarantine
            process2_enricher.RawMatchInput(
                source_site="למסירה",
                title="ספרייה עם שולחן כתיבה",
                raw_city="גן יבנה",
                style_match_level="גבוהה",
                listing_url="https://lemesira.co.il/listings/bookshelf-desk-1",
                image_url="/media/uploads/prod_cat.png",
                description="ספריית עץ עם שולחן כתיבה",
            ),
            # Item 3: Real matching category, low visual match -> pure visual score 5+5+3+5 = 18!
            process2_enricher.RawMatchInput(
                source_site="למסירה",
                title="ספה חומה ישנה",
                raw_city="גן יבנה",
                style_match_level="גבוהה",
                listing_url="https://lemesira.co.il/listings/sofa-brown-2",
                image_url="/media/uploads/prod_cat.png",
                description="ספה במצב טוב",
            ),
        ],
    )
    with patch.object(
        process2_enricher,
        "extract_attributes_with_gemini",
        side_effect=[
            (
                {
                    "item_condition": "טוב",
                    "size_class": "גדול",
                    "floor_no_elevator": False,
                    "neighborhood": "",
                    "short_summary_he": "ספריית עץ",
                    "category_match": False,
                    "visual_style_match": "נמוכה",
                    "color_match": "נמוכה",
                    "shape_match": "נמוכה",
                    "material_style_match": "נמוכה",
                },
                "gemini_vision",
            ),
            (
                {
                    "item_condition": "טוב",
                    "size_class": "גדול",
                    "floor_no_elevator": False,
                    "neighborhood": "",
                    "short_summary_he": "ספה חומה במצב טוב",
                    "category_match": True,
                    "visual_style_match": "נמוכה",
                    "color_match": "נמוכה",
                    "shape_match": "נמוכה",
                    "material_style_match": "נמוכה",
                },
                "gemini_vision",
            ),
        ],
    ):
        res = process2_enricher.run_process2_enrich(payload, db_path=isolated_env["db"], skip_network_fetch=True)

    assert res["items_quarantined"] == 2
    assert res["items_approved"] == 1
    assert res["approved_items"][0]["city"] == "גן יבנה"
    # Pure visual score: color(5) + shape(5) + material(3) + verified_image(5) = 18!
    assert res["approved_items"][0]["fit_score"] == 18


def test_user_session_privacy_isolation(isolated_env):
    client = TestClient(main.app)
    img_bytes = _make_sample_image()

    with patch.object(main, "run_local_live_scan_with_diagnostics", return_value=([], "agora=OK(0) | lemesira=OK(0)")):
        r_a = client.post(
            "/api/searches",
            headers={"X-Client-Id": "user-alice"},
            data={"furniture_type": "ספה", "city": "באר שבע", "max_cost_ils": "400", "user_email": ""},
            files={
                "inspiration_image": ("insp.png", img_bytes, "image/png"),
                "room_image": ("room.png", img_bytes, "image/png"),
            },
        )
        r_b = client.post(
            "/api/searches",
            headers={"X-Client-Id": "user-bob"},
            data={"furniture_type": "שולחן סלון", "city": "תל אביב-יפו", "max_cost_ils": "500", "user_email": ""},
            files={
                "inspiration_image": ("insp.png", img_bytes, "image/png"),
                "room_image": ("room.png", img_bytes, "image/png"),
            },
        )
    assert r_a.status_code == 200 and r_b.status_code == 200
    sid_a = r_a.json()["search_id"]
    sid_b = r_b.json()["search_id"]

    # Alice sees ONLY her own search, Bob sees ONLY his own search, brand-new Charlie sees 0!
    list_a = client.get("/api/searches", headers={"X-Client-Id": "user-alice"}).json()
    list_b = client.get("/api/searches", headers={"X-Client-Id": "user-bob"}).json()
    list_c = client.get("/api/searches", headers={"X-Client-Id": "user-charlie"}).json()
    assert [s["id"] for s in list_a] == [sid_a]
    assert [s["id"] for s in list_b] == [sid_b]
    assert list_c == []

    # Bob CANNOT close Alice's search (404)!
    assert client.post(f"/api/searches/{sid_a}/close", headers={"X-Client-Id": "user-bob"}).status_code == 404
    # Alice CAN close her own search (200)!
    assert client.post(f"/api/searches/{sid_a}/close", headers={"X-Client-Id": "user-alice"}).status_code == 200
