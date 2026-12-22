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


def test_security_ssrf_redirect_path_traversal_and_domain_allowlist(isolated_env):
    import threading
    from unittest.mock import MagicMock

    client = TestClient(main.app)

    # 1. Domain allowlist blocks spoofed subdomains, userinfo @ tricks, backslashes & non-HTTP schemes
    assert process2_enricher.is_allowed_listing_url("https://www.agora.co.il/toGet.asp?dealId=1") is True
    assert process2_enricher.is_allowed_listing_url("https://lemesira.co.il/listings/sofa-1") is True
    assert process2_enricher.is_allowed_listing_url("https://agora.co.il.evil.com/x") is False
    assert process2_enricher.is_allowed_listing_url("https://evil.agora.co.il/x") is False
    assert process2_enricher.is_allowed_listing_url("https://user:pass@agora.co.il/x") is False
    assert process2_enricher.is_allowed_listing_url("https://evil.com\\@agora.co.il/x") is False
    assert process2_enricher.is_allowed_listing_url("ftp://agora.co.il/x") is False

    # 2. Canonical URL strips tracking query params & fragments while keeping real IDs
    c1 = process2_enricher.canonicalize_listing_url(
        "http://WWW.AGORA.CO.IL/toGet.asp?dealId=12345&utm_source=fb&fbclid=abc#top"
    )
    c2 = process2_enricher.canonicalize_listing_url("https://www.agora.co.il/toGet.asp?dealId=12345")
    assert c1 == c2, (c1, c2)

    # 3. Path traversal & private/metadata IP SSRF blocked in Process 2 & Process 3 media loaders
    with pytest.raises(ValueError):
        process3_stager._read_image_source("/media/uploads/../../.env")
    with pytest.raises(ValueError):
        process3_stager._read_image_source(str(isolated_env["db"]))
    with pytest.raises(ValueError):
        process3_stager._read_image_source("http://169.254.169.254/latest/meta-data/")
    with pytest.raises(ValueError):
        process3_stager._read_image_source("http://10.0.0.1/secret.jpg")
    assert process2_enricher._load_small_jpeg_b64("/media/uploads/../../.env") is None
    assert process2_enricher._load_small_jpeg_b64(str(isolated_env["db"])) is None
    assert process2_enricher._load_small_jpeg_b64("http://169.254.169.254/latest/meta-data/") is None
    ok_priv, reason_priv, _ = process2_enricher.verify_image_url_reachable("http://169.254.169.254/latest/meta-data/")
    assert ok_priv is False and reason_priv == "INTERNAL_IMAGE_HOST_BLOCKED"

    # 4. Hop-by-hop SSRF redirect guard blocks 302 -> metadata IP BEFORE connecting to internal IP!
    urls_called: list[str] = []

    def fake_get(url, **kwargs):
        urls_called.append(url)
        assert kwargs.get("allow_redirects") is False
        r = MagicMock(status_code=302, headers={"Location": "http://169.254.169.254/latest/meta-data/"})
        return r

    with (
        patch.object(main.socket, "getaddrinfo", return_value=[(2, 1, 6, "", ("93.184.216.34", 443))]),
        patch.object(main.requests, "get", side_effect=fake_get),
    ):
        resp = client.post("/api/fetch-image-url", json={"url": "https://public.example/redirect-img"})
    assert resp.status_code == 400
    assert len(urls_called) == 1  # Never connected to 169.254.169.254!


def test_process3_single_flight_concurrency_and_quota_exhaustion_guard(isolated_env, monkeypatch):
    import threading
    import time

    sid = _seed_search(isolated_env["uploads"], isolated_env["db"])
    prod_img = isolated_env["uploads"] / "prod_conc.png"
    prod_img.write_bytes(_make_sample_image())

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
                          '/media/uploads/prod_conc.png', 'ספה', 'טוב', 'גדול',
                          0.0, 250, 250, 90, ?)
                """,
                (sid, f"ספה {k}", f"https://www.agora.co.il/toGet.asp?dealId=810{k}", f"hc{k}", db.utc_now_iso()),
            )
            item_ids.append(int(cur.lastrowid))

    # 1. Single-flight concurrency test: 2 simultaneous threads -> ONLY 1 FLUX.2 call, 2nd gets 0-cost Cache Hit!
    good_png = _make_sample_image((40, 140, 200), (230, 170, 50), size=(512, 384))
    cf_calls = 0

    def slow_flux(**kw):
        nonlocal cf_calls
        cf_calls += 1
        time.sleep(0.15)
        return good_png, 200, "OK"

    results: list[dict] = []

    def worker():
        res = process3_stager.run_process3_stage_item(
            item_ids[0],
            db_path=isolated_env["db"],
            staged_dir=isolated_env["staged"],
        )
        results.append(res)

    with patch.object(process3_stager, "_call_cloudflare_flux_once", side_effect=slow_flux):
        t1 = threading.Thread(target=worker)
        t2 = threading.Thread(target=worker)
        t1.start()
        t2.start()
        t1.join()
        t2.join()

    assert cf_calls == 1, f"Expected single-flight 1 call, got {cf_calls}"
    assert len(results) == 2 and all(r["ok"] for r in results)
    assert sorted([r["cache_hit"] for r in results]) == [False, True]

    # 2. Daily quota exhaustion guard: when neurons_remaining < primary_cost, uncached item is blocked (0 API calls)
    #    while already-cached item_ids[0] STILL serves at 0 cost!
    monkeypatch.setenv("DAILY_NEURONS_LIMIT", "89")  # 1 primary image already used above -> 0 Neurons left!
    monkeypatch.setenv("NEURONS_PER_PRIMARY_IMAGE", "89")

    with (
        patch.object(process3_stager, "_call_cloudflare_flux_once") as m_cf,
        patch.object(process3_stager, "notify_quota_warning", return_value={"sent": False, "reason": "SKIP"}),
    ):
        cached_ok = process3_stager.run_process3_stage_item(
            item_ids[0], db_path=isolated_env["db"], staged_dir=isolated_env["staged"]
        )
        blocked_uncached = process3_stager.run_process3_stage_item(
            item_ids[1], db_path=isolated_env["db"], staged_dir=isolated_env["staged"]
        )

    assert m_cf.call_count == 0
    assert cached_ok["ok"] is True and cached_ok["cache_hit"] is True
    assert blocked_uncached["ok"] is False and blocked_uncached["error_code"] == "DAILY_QUOTA_EXHAUSTED"

    # 3. Fallback 9b budget protection: 400 Neurons left covers 89-Neuron 4b attempts, MUST skip 1550-Neuron 9b!
    monkeypatch.setenv("DAILY_NEURONS_LIMIT", "489")  # 89 used -> 400 remaining (< 1550)
    monkeypatch.setenv("NEURONS_PER_FALLBACK_IMAGE", "1550")
    models_called: list[str] = []

    def fail_4b(**kw):
        models_called.append(kw["model"])
        return None, 503, "CF_HTTP_503"

    with patch.object(process3_stager, "_call_cloudflare_flux_once", side_effect=fail_4b):
        fb_skip = process3_stager.run_process3_stage_item(
            item_ids[1], db_path=isolated_env["db"], staged_dir=isolated_env["staged"], sleep_fn=lambda _: None
        )
    assert fb_skip["ok"] is False
    assert all("9b" not in m for m in models_called), f"9b fallback should have been skipped: {models_called}"


def test_city_normalization_admin_guards_redaction_and_dims(isolated_env, monkeypatch):
    from app.cities import normalize_city
    from app.process2_enricher import has_verified_dimensions, sanitize_estimated_dimensions

    # 1. City normalization: blocks ambiguous prefixes, accepts real cities & abbreviations
    assert normalize_city("קריית") is None
    assert normalize_city("יהודה") is None
    assert normalize_city("אלעד") == "אלעד"
    assert normalize_city('ת"א') == "תל אביב-יפו"
    assert normalize_city('ראשל"צ') == "ראשון לציון"
    assert normalize_city('ב"ש') == "באר שבע"

    # 2. Visual dimension sanitizer & verified separation
    est = sanitize_estimated_dimensions("1.8x0.85x0.8 מ'", "ספה")
    assert est == '~180×85×80 ס"מ (הערכה חזותית)'
    assert has_verified_dimensions(est) is False
    assert has_verified_dimensions('רוחב 143 · עומק 41 ס"מ') is True
    assert sanitize_estimated_dimensions("רוחב 950 · גובה 200", "ספה") == ""

    # 3. Secret redaction in audit log
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaSySuperSecretKey12345")
    db.log_audit(
        run_id="SEC-1",
        process_name="ServerGuard",
        trigger_source="test",
        status="ERROR",
        details="Failed URL https://api.example/?key=AIzaSySuperSecretKey12345",
        db_path=isolated_env["db"],
    )
    with db.get_conn(isolated_env["db"]) as conn:
        row = conn.execute("SELECT details FROM pipeline_audit_log WHERE run_id = 'SEC-1'").fetchone()
    assert "AIzaSySuperSecretKey12345" not in row["details"]
    assert "[REDACTED]" in row["details"]

    # 4. /api/logs limit validation (blocks negative SQLite LIMIT -1) & optional ADMIN_TOKEN auth
    client = TestClient(main.app)
    assert client.get("/api/logs?limit=-1").status_code == 422
    assert client.get("/api/quarantine?limit=0").status_code == 422

    monkeypatch.setenv("ADMIN_TOKEN", "top-secret-admin")
    assert client.get("/api/logs").status_code == 401
    assert client.get("/api/logs", headers={"X-Admin-Token": "wrong"}).status_code == 401
    assert client.get("/api/logs", headers={"X-Admin-Token": "top-secret-admin"}).status_code == 200


def test_head_health_custom_placement_hint_and_parallel_prefetch(isolated_env):
    client = TestClient(main.app)

    # 1. HEAD /api/health returns 200 (required for UptimeRobot / cron-job keep-alive pings!)
    assert client.head("/api/health").status_code == 200
    assert client.get("/api/health").status_code == 200

    # 2. Custom placement_hint injects preference into prompt, gets distinct deterministic cache key,
    #    and hits 0-cost Cache on repeat without overwriting default cache!
    sid = _seed_search(isolated_env["uploads"], isolated_env["db"])
    prod_img = isolated_env["uploads"] / "prod_hint.png"
    prod_img.write_bytes(_make_sample_image())

    with db.get_conn(isolated_env["db"]) as conn:
        cur = conn.execute(
            """
            INSERT INTO catalog_items (
                search_id, source_site, title, city, listing_url, url_hash,
                image_url, description, item_condition, size_class,
                distance_km, estimated_delivery_ils, total_cost_ils, fit_score, created_at
            ) VALUES (?, 'למסירה', 'כורסת עץ', 'באר שבע',
                      'https://lemesira.co.il/listings/chair-hint-1', 'hhint1',
                      '/media/uploads/prod_hint.png', 'כורסה יפה', 'כמו חדש', 'בינוני',
                      0.0, 120, 120, 95, ?)
            """,
            (sid, db.utc_now_iso()),
        )
        item_id = int(cur.lastrowid)

    good_png = _make_sample_image((30, 120, 180), (220, 160, 70), size=(512, 384))
    prompts_seen: list[str] = []

    def cap_flux(**kw):
        prompts_seen.append(kw["prompt"])
        return good_png, 200, "OK"

    with patch.object(process3_stager, "_call_cloudflare_flux_once", side_effect=cap_flux):
        r_def = process3_stager.run_process3_stage_item(
            item_id, db_path=isolated_env["db"], staged_dir=isolated_env["staged"]
        )
        r_hint1 = process3_stager.run_process3_stage_item(
            item_id,
            placement_hint="ליד החלון השמאלי",
            db_path=isolated_env["db"],
            staged_dir=isolated_env["staged"],
        )
        r_hint2 = process3_stager.run_process3_stage_item(
            item_id,
            placement_hint="ליד החלון השמאלי",
            db_path=isolated_env["db"],
            staged_dir=isolated_env["staged"],
        )

    assert r_def["ok"] is True and r_def["cache_hit"] is False
    assert r_hint1["ok"] is True and r_hint1["cache_hit"] is False
    assert r_hint2["ok"] is True and r_hint2["cache_hit"] is True
    assert r_hint1["staged_image_url"] != r_def["staged_image_url"]
    assert r_hint2["staged_image_url"] == r_hint1["staged_image_url"]
    assert len(prompts_seen) == 2
    # Viewing without a new hint after custom hint MUST still hit Cache (never overwrite custom staging!)
    with patch.object(process3_stager, "_call_cloudflare_flux_once") as m_no_overwrite:
        r_view = process3_stager.run_process3_stage_item(
            item_id, db_path=isolated_env["db"], staged_dir=isolated_env["staged"]
        )
    assert m_no_overwrite.call_count == 0
    assert r_view["ok"] is True and r_view["cache_hit"] is True
    assert "USER PLACEMENT PREFERENCE" not in prompts_seen[0]
    assert "ליד החלון השמאלי" in prompts_seen[1]

    # 3. Parallel prefetch in Process 2: mocked network fetch runs cleanly across 2 items with 0 crashes!
    prefetch_calls: list[str] = []

    def fake_page(u, timeout=8):
        prefetch_calls.append(u)
        return {"ok": True, "image_url": "/media/uploads/prod_hint.png", "extra_image_urls": [], "description": "תיאור מלא", "page_city": "באר שבע"}

    with (
        patch.object(process2_enricher, "fetch_listing_page_details", side_effect=fake_page),
        patch.object(
            process2_enricher,
            "extract_attributes_with_gemini",
            return_value=({"item_condition": "כמו חדש", "size_class": "בינוני", "floor_no_elevator": False}, "gemini_text"),
        ),
    ):
        pf_res = process2_enricher.run_process2_enrich(
            process2_enricher.RawMatchesWebhookPayload(
                search_id=sid,
                matches=[
                    process2_enricher.RawMatchInput(source_site="למסירה", title="כורסה 1", raw_city="באר שבע", listing_url="https://lemesira.co.il/listings/pf-1"),
                    process2_enricher.RawMatchInput(source_site="למסירה", title="כורסה 2", raw_city="באר שבע", listing_url="https://lemesira.co.il/listings/pf-2"),
                ],
            ),
            db_path=isolated_env["db"],
            skip_network_fetch=False,
        )
    assert pf_res["items_approved"] == 2
    assert len(prefetch_calls) == 2  # Each URL fetched ONCE (via parallel prefetch), never duplicated!


def test_process3_gemini_fidelity_gate_triggers_erase_then_insert_retry(isolated_env):
    sid = _seed_search(isolated_env["uploads"], isolated_env["db"])
    prod_img = isolated_env["uploads"] / "prod_fid.png"
    prod_img.write_bytes(_make_sample_image())

    with db.get_conn(isolated_env["db"]) as conn:
        cur = conn.execute(
            """
            INSERT INTO catalog_items (
                search_id, source_site, title, city, listing_url, url_hash,
                image_url, description, visual_spec_en, dimensions_text, item_condition, size_class,
                distance_km, estimated_delivery_ils, total_cost_ils, fit_score, created_at
            ) VALUES (?, 'למסירה', 'מזנון רחב', 'באר שבע',
                      'https://lemesira.co.il/listings/fid-1', 'hfid1',
                      '/media/uploads/prod_fid.png', 'מזנון 3 טורים',
                      'Long 3-column white-and-black TV console with 2 stacked black drawers on each side',
                      'רוחב ~240 · עומק ~45 · גובה ~50 ס"מ (הערכה חזותית)',
                      'כמו חדש', 'גדול', 0.0, 250, 250, 90, ?)
            """,
            (sid, db.utc_now_iso()),
        )
        item_id = int(cur.lastrowid)

    first_bad_png = _make_sample_image((10, 20, 30), (200, 200, 200), size=(512, 384))
    erased_room_png = _make_sample_image((180, 170, 160), (210, 200, 190), size=(512, 384))
    corrected_png = _make_sample_image((50, 150, 220), (240, 190, 90), size=(512, 384))
    prompts_seen: list[str] = []

    def fake_two_img(**kw):
        prompts_seen.append(kw["prompt"])
        return (first_bad_png if len(prompts_seen) == 1 else corrected_png), 200, "OK"

    with (
        patch.object(process3_stager, "_call_cloudflare_flux_once", side_effect=fake_two_img) as m_two,
        patch.object(
            process3_stager,
            "_verify_staging_fidelity_with_gemini",
            side_effect=[
                (False, "product_drift", "Draw all 3 wide columns with 2 stacked black drawers on both sides", None),
                (True, "", "", None),
            ],
        ) as m_ver,
        patch.object(
            process3_stager,
            "_call_cloudflare_flux_single_input",
            return_value=(erased_room_png, 200, "OK"),
        ) as m_erase,
    ):
        res = process3_stager.run_process3_stage_item(
            item_id, db_path=isolated_env["db"], staged_dir=isolated_env["staged"]
        )

    assert res["ok"] is True
    assert m_ver.call_count == 2
    assert m_erase.call_count == 1
    assert m_two.call_count == 2
    assert "CRITICAL FIDELITY CORRECTION" in prompts_seen[1]
    assert "3 wide columns" in prompts_seen[1]
    assert res["quota"]["primary_used"] == 3  # Accurately counts initial + erase + corrected pass!


def test_process3_room_swapped_triggers_crop_retry(isolated_env, monkeypatch):
    """When Gemini detects seller-room leakage (room_swapped), auto-crops target item and retries in user's room (2x Neurons)."""
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", "acc-test")
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "tok-test")
    sid = _seed_search(isolated_env["uploads"], isolated_env["db"])
    prod_file = isolated_env["uploads"] / "prod_swap.png"
    prod_file.write_bytes(_make_sample_image((80, 110, 150), (140, 90, 60), size=(800, 600)))
    with db.get_conn(isolated_env["db"]) as conn:
        cur = conn.execute(
            """
            INSERT INTO catalog_items (
                search_id, source_site, title, city, listing_url, url_hash,
                image_url, description, visual_spec_en, dimensions_text, item_condition, size_class,
                distance_km, estimated_delivery_ils, total_cost_ils, fit_score, created_at
            ) VALUES (?, 'למסירה', 'שולחן עץ לסלון', 'באר שבע',
                      'https://lemesira.co.il/listings/swap-1', 'hswap1',
                      '/media/uploads/prod_swap.png', 'שולחן עץ',
                      'Rectangular rustic solid wood coffee table in dark brown',
                      'רוחב 145 · עומק 70 ס"מ',
                      'טוב', 'בינוני', 0.0, 150, 150, 88, ?)
            """,
            (sid, db.utc_now_iso()),
        )
        item_id = int(cur.lastrowid)

    swapped_png = _make_sample_image((120, 120, 120), (40, 40, 40), size=(512, 384))
    preserved_png = _make_sample_image((210, 195, 175), (90, 60, 40), size=(512, 384))
    item_sizes_sent: list[tuple[int, int]] = []
    prompts_seen: list[str] = []

    def fake_two_img(**kw):
        from PIL import Image
        import io as _io
        prompts_seen.append(kw["prompt"])
        with Image.open(_io.BytesIO(kw["item_jpeg"])) as im:
            item_sizes_sent.append(im.size)
        return (swapped_png if len(prompts_seen) == 1 else preserved_png), 200, "OK"

    with (
        patch.object(process3_stager, "_call_cloudflare_flux_once", side_effect=fake_two_img) as m_two,
        patch.object(
            process3_stager,
            "_verify_staging_fidelity_with_gemini",
            return_value=(False, "room_swapped", "Keep user room unchanged and insert only the coffee table", [400, 250, 750, 750]),
        ),
        patch.object(process3_stager, "_call_cloudflare_flux_single_input") as m_single,
    ):
        res = process3_stager.run_process3_stage_item(
            item_id, db_path=isolated_env["db"], staged_dir=isolated_env["staged"]
        )

    assert res["ok"] is True
    assert m_single.call_count == 0
    assert m_two.call_count == 2
    assert item_sizes_sent[1][0] < item_sizes_sent[0][0]  # Tightly cropped!
    assert item_sizes_sent[1][1] < item_sizes_sent[0][1]
    assert "CRITICAL ROOM-PRESERVATION CORRECTION" in prompts_seen[1]
    assert res["quota"]["primary_used"] == 2


def test_crop_item_by_box_bounds_and_padding():
    raw = _make_sample_image((100, 120, 140), (200, 180, 160), size=(800, 600))
    # Valid sub-region crop (coffee table in middle of wide room photo) -> shrinks dimensions cleanly
    cropped = process3_stager._crop_item_by_box(raw, [500, 250, 750, 750])
    assert cropped != raw
    from PIL import Image
    import io as _io
    with Image.open(_io.BytesIO(cropped)) as im:
        assert 200 <= im.size[0] < 600
        assert 100 <= im.size[1] < 350
    # Full-frame box (>80% area) or invalid box -> returns original untouched
    assert process3_stager._crop_item_by_box(raw, [10, 10, 990, 990]) == raw
    assert process3_stager._crop_item_by_box(raw, [900, 900, 100, 100]) == raw


def test_category_aware_placement_erase_and_hebrew_dimensions():
    # 1. TV erase rule MUST keep TV console/stand intact
    _, _, tv_geo, tv_erase = process3_stager._build_category_placement_and_erase_rules(
        furniture_type_he="טלוויזיה",
        base_ftype_en="television / TV screen",
        title="טלוויזיה 55 אינץ",
        description="",
        dims_txt="",
        size_cls_en="medium",
    )
    assert "TV console/stand" in tv_geo and "leaving the TV console/stand underneath" in tv_erase

    # 2. Area rug lies flat under furniture; erase rule keeps sofas/tables intact
    _, _, rug_geo, rug_erase = process3_stager._build_category_placement_and_erase_rules(
        furniture_type_he="שטיח",
        base_ftype_en="area rug",
        title="שטיח סלון",
        description="",
        dims_txt='200×300 ס"מ',
        size_cls_en="large",
    )
    assert "UNDERNEATH" in rug_geo and "keeping ALL sofas, tables, chairs" in rug_erase

    # 3. Wall art hangs on wall; never removes sofas/beds below
    _, _, art_geo, art_erase = process3_stager._build_category_placement_and_erase_rules(
        furniture_type_he="תמונה / ציור לקיר",
        base_ftype_en="framed wall art / painting",
        title="ציור שמן ממוסגר",
        description="",
        dims_txt='רוחב 80 · גובה 60 ס"מ',
        size_cls_en="small",
    )
    assert "WALL-MOUNTED" in art_geo and "keeping ALL floor furniture" in art_erase

    # 4. Compact 2-seat sofa & round coffee table & narrow single bed subtype overrides
    sofa_t, sofa_sz, sofa_geo, _ = process3_stager._build_category_placement_and_erase_rules(
        furniture_type_he="ספה",
        base_ftype_en="sofa / couch",
        title="ספה דו מושבית שמורה",
        description="",
        dims_txt='רוחב 150 ס"מ',
        size_cls_en="large",
    )
    assert "2-seater" in sofa_t and "large" not in sofa_sz and "compact 2-seater" in sofa_geo

    tbl_t, _, tbl_geo, _ = process3_stager._build_category_placement_and_erase_rules(
        furniture_type_he="שולחן סלון",
        base_ftype_en="coffee table",
        title="שולחן סלון עגול",
        description="",
        dims_txt='קוטר 80 ס"מ',
        size_cls_en="medium",
    )
    assert "round" in tbl_t and "ROUND" in tbl_geo

    # 5. Hebrew "על" & decimal meter dimension extraction + English translation
    d1, _ = process2_enricher.extract_structured_specs("מיטת נוער", "מידות 200 על 100 במצב טוב")
    assert d1 == '200×100 ס"מ'
    d2, _ = process2_enricher.extract_structured_specs("שולחן אוכל", "גודל 1.80x0.90 עץ מלא")
    assert d2 == '180×90 ס"מ'
    en_dims = process3_stager._dims_to_english('אורך 180 ס"מ (נפתח ב-100 ס"מ נוספים)')
    assert "extendable" in en_dims and "נפתח" not in en_dims


def test_process3_9b_escalation_and_neuron_accounting(isolated_env, monkeypatch):
    """When 2nd QA check still fails after 4b erase-retry and reserve >= 2500 Neurons, escalates once to 9b and accounts exact Neurons."""
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", "acc-test")
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "tok-test")
    sid = _seed_search(isolated_env["uploads"], isolated_env["db"])
    prod_file = isolated_env["uploads"] / "prod_9b.png"
    prod_file.write_bytes(_make_sample_image((20, 40, 80), (220, 220, 220), size=(640, 480)))
    with db.get_conn(isolated_env["db"]) as conn:
        cur = conn.execute(
            """
            INSERT INTO catalog_items (
                search_id, source_site, title, city, listing_url, url_hash,
                image_url, description, visual_spec_en, dimensions_text, item_condition, size_class,
                distance_km, estimated_delivery_ils, total_cost_ils, fit_score, created_at
            ) VALUES (?, 'למסירה', 'מיטת נוער', 'באר שבע',
                      'https://lemesira.co.il/listings/bed-9b', 'hbed9b',
                      '/media/uploads/prod_9b.png', 'מיטת יחיד 100 על 200',
                      'Narrow white 3-slat single bed with flat navy mattress',
                      'אורך 200 · רוחב 100 ס"מ', 'טוב', 'גדול', 0.0, 250, 250, 88, ?)
            """,
            (sid, db.utc_now_iso()),
        )
        item_id = int(cur.lastrowid)

    img_4b = _make_sample_image((10, 20, 30), (200, 200, 200), size=(512, 512))
    img_er = _make_sample_image((90, 90, 90), (140, 140, 140), size=(512, 512))
    img_9b = _make_sample_image((40, 120, 210), (245, 245, 245), size=(512, 512))
    models_called: list[str] = []

    def fake_flux(**kw):
        models_called.append(kw["model"])
        return (img_9b if "9b" in kw["model"] else img_4b), 200, "OK"

    with (
        patch.object(process3_stager, "_call_cloudflare_flux_once", side_effect=fake_flux),
        patch.object(process3_stager, "_call_cloudflare_flux_single_input", return_value=(img_er, 200, "OK")),
        patch.object(
            process3_stager,
            "_verify_staging_fidelity_with_gemini",
            side_effect=[
                (False, "product_drift", "Too wide, render narrow 100 cm single bed", None),
                (False, "product_drift", "Still too wide, leave clear gaps beside nightstands", None),
            ],
        ),
    ):
        res = process3_stager.run_process3_stage_item(
            item_id, db_path=isolated_env["db"], staged_dir=isolated_env["staged"]
        )

    assert res["ok"] is True
    assert res["provider_used"] == "cloudflare_flux2_9b_escalated"
    assert any("9b" in m for m in models_called)
    assert res["quota"]["primary_used"] == 3
    assert res["quota"]["fallback_used"] == 1


def test_process3_proactive_tv_safe_erase_and_missing_tv_restore(isolated_env, monkeypatch):
    """Proactively erases existing TV stand (with TV-protection prompt) in 2 calls, and restores from original room if TV vanishes."""
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", "acc-test")
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "tok-test")
    sid = _seed_search(isolated_env["uploads"], isolated_env["db"])
    prod_file = isolated_env["uploads"] / "prod_tvs.png"
    prod_file.write_bytes(_make_sample_image((25, 25, 25), (240, 240, 240), size=(640, 480)))
    with db.get_conn(isolated_env["db"]) as conn:
        cur = conn.execute(
            """
            INSERT INTO catalog_items (
                search_id, source_site, title, city, listing_url, url_hash,
                image_url, description, visual_spec_en, dimensions_text, item_condition, size_class,
                distance_km, estimated_delivery_ils, total_cost_ils, fit_score, created_at
            ) VALUES (?, 'למסירה', 'שידה גדולה מתחת לטלויזיה', 'באר שבע',
                      'https://lemesira.co.il/listings/tvs-1', 'htvs1',
                      '/media/uploads/prod_tvs.png', 'שידה רחבה',
                      '3-column white-and-black TV console with 2 stacked black drawers on each side',
                      'רוחב ~240 · עומק ~45 · גובה ~50 ס"מ (הערכה חזותית)', 'כמו חדש', 'גדול', 0.0, 250, 250, 90, ?)
            """,
            (sid, db.utc_now_iso()),
        )
        item_id = int(cur.lastrowid)

    erased_png = _make_sample_image((190, 180, 170), (210, 200, 190), size=(512, 384))
    bad_no_tv_png = _make_sample_image((50, 50, 50), (150, 150, 150), size=(512, 384))
    restored_tv_png = _make_sample_image((80, 140, 200), (230, 210, 180), size=(512, 384))
    erase_prompts: list[str] = []
    two_img_rooms: list[bytes] = []

    def fake_erase(**kw):
        erase_prompts.append(kw["prompt"])
        return erased_png, 200, "OK"

    def fake_two(**kw):
        two_img_rooms.append(kw["room_jpeg"])
        return (bad_no_tv_png if len(two_img_rooms) == 1 else restored_tv_png), 200, "OK"

    with (
        patch.object(
            process3_stager,
            "_analyze_scene_before_staging",
            return_value={
                "existing_same_type": True,
                "tv_on_old_furniture": True,
                "preserve_items_en": "large black flat-screen TV, black piano keyboard",
                "needs_crop": False,
                "target_box_1000": None,
            },
        ),
        patch.object(process3_stager, "_call_cloudflare_flux_single_input", side_effect=fake_erase),
        patch.object(process3_stager, "_call_cloudflare_flux_once", side_effect=fake_two),
        patch.object(
            process3_stager,
            "_verify_staging_fidelity_with_gemini",
            return_value=(False, "missing_user_object", "Restore missing large black TV and piano keyboard", None),
        ),
    ):
        res = process3_stager.run_process3_stage_item(
            item_id, db_path=isolated_env["db"], staged_dir=isolated_env["staged"]
        )

    assert res["ok"] is True
    assert len(erase_prompts) == 1
    assert "KEEP the user's large black flat-screen television" in erase_prompts[0]
    assert two_img_rooms[0] == erased_png  # Proactive pass used erased room
    assert two_img_rooms[1] != erased_png  # Restoration pass reverted to ORIGINAL room where TV exists!
    assert res["quota"]["primary_used"] == 2
    assert res["quota"]["fallback_used"] == 1


def test_gemini_vision_automatic_model_failover_and_cooldown(monkeypatch):
    """When primary Gemini model returns 503, failover immediately switches to next healthy model & cools down failing model."""
    from app import config as app_config

    app_config.clear_gemini_model_cooldowns()
    monkeypatch.setenv("GEMINI_API_KEY", "live-mock-key")
    monkeypatch.setenv("GEMINI_TEXT_MODEL", "gemini-primary-test")

    called_urls: list[str] = []

    class _FakeResp:
        def __init__(self, code: int, body: dict):
            self.status_code = code
            self._body = body

        def json(self):
            return self._body

    def fake_post(url, json=None, timeout=None):
        called_urls.append(url)
        if "gemini-primary-test" in url:
            return _FakeResp(503, {"error": {"code": 503, "message": "high demand"}})
        return _FakeResp(
            200,
            {"candidates": [{"content": {"parts": [{"text": '{"existing_same_type": true, "ok": 1}'}]}}]},
        )

    try:
        with patch.object(process3_stager.requests, "post", side_effect=fake_post):
            parsed, used_model = process3_stager._call_gemini_json_with_model(
                parts=[{"text": "hi"}], timeout=10, max_models=4
            )
            assert parsed == {"existing_same_type": True, "ok": 1}
            assert used_model == "gemini-3.5-flash-lite"
            assert len(called_urls) == 2

            # Second call MUST skip cooled-down gemini-3.1-flash-lite and hit gemini-3.5-flash-lite directly!
            parsed2, used_model2 = process3_stager._call_gemini_json_with_model(
                parts=[{"text": "hi again"}], timeout=10, max_models=4
            )
            assert parsed2 == {"existing_same_type": True, "ok": 1}
            assert used_model2 == "gemini-3.5-flash-lite"
            assert len(called_urls) == 3
            assert "gemini-3.5-flash-lite" in called_urls[2]

        # Also verify nested [[y0,x0,y1,x1]] box unwrapping
        assert process3_stager._normalize_box_1000([[100, 50, 700, 900]]) == [100, 50, 700, 900]
        assert process3_stager._normalize_box_1000([100, 50, 700, 900]) == [100, 50, 700, 900]
        assert process3_stager._normalize_box_1000([900, 50, 100, 900]) is None
    finally:
        app_config.clear_gemini_model_cooldowns()


def test_rescued_israeli_towns_and_flux_prompt_length_guard():
    """Verifies newly added Israeli towns normalize cleanly with Haversine km AND FLUX.2 prompt stays <= 2900 chars."""
    from app import cities

    for raw_loc, expected in [
        ("במבשרת ציון", "מבשרת ציון"),
        ("בהר גילה", "הר גילה"),
        ("במעין צבי", "מעיין צבי"),
        ("בבני דרור", "בני דרור"),
        ("באלונים", "אלונים"),
        ("נצרת עילית", "נוף הגליל"),
    ]:
        norm = cities.normalize_city(raw_loc)
        assert norm == expected, f"{raw_loc} -> {norm}"
        km = cities.haversine_km("באר שבע", norm)
        assert km is not None and 20.0 < km < 250.0

    # Verify Cloudflare FLUX.2 prompt safety cap prevents HTTP 400 on long prompts
    captured_data: dict[str, str] = {}

    class _FakeCFResp:
        status_code = 200
        headers = {"Content-Type": "image/png"}
        content = _make_sample_image()

    def fake_cf_post(url, headers=None, files=None, data=None, timeout=None):
        captured_data.update(data or {})
        return _FakeCFResp()

    huge_prompt = "Edit room " + ("extra detail " * 400)
    with patch.object(process3_stager.requests, "post", side_effect=fake_cf_post):
        out, code, _ = process3_stager._call_cloudflare_flux_once(
            account_id="acc",
            api_token="tok",
            model="@cf/black-forest-labs/flux-2-klein-4b",
            prompt=huge_prompt,
            room_jpeg=_make_sample_image(),
            item_jpeg=_make_sample_image(),
        )
    assert code == 200 and out is not None
    assert len(captured_data["prompt"]) <= 2900


def test_cloudflare_real_429_daily_quota_syncs_immediately_and_preserves_cache(isolated_env, monkeypatch):
    """Real Cloudflare 429 daily-allocation error fails fast (0 retries, 0 fallback, 0 quarantine), syncs quota to 0, and keeps cached items working."""
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", "acc-test")
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "tok-test")
    sid = _seed_search(isolated_env["uploads"], isolated_env["db"])
    prod_file = isolated_env["uploads"] / "prod_qsync.png"
    prod_file.write_bytes(_make_sample_image((30, 50, 70), (210, 200, 190), size=(512, 384)))

    with db.get_conn(isolated_env["db"]) as conn:
        id_cached = int(
            conn.execute(
                """
                INSERT INTO catalog_items (
                    search_id, source_site, title, city, listing_url, url_hash,
                    image_url, description, item_condition, size_class,
                    distance_km, estimated_delivery_ils, total_cost_ils, fit_score, created_at
                ) VALUES (?, 'למסירה', 'שידה שמורה', 'באר שבע',
                          'https://lemesira.co.il/listings/qsync-1', 'hqsync1',
                          '/media/uploads/prod_qsync.png', 'שידה', 'טוב', 'בינוני', 0.0, 120, 120, 90, ?)
                """,
                (sid, db.utc_now_iso()),
            ).lastrowid
        )
        id_new = int(
            conn.execute(
                """
                INSERT INTO catalog_items (
                    search_id, source_site, title, city, listing_url, url_hash,
                    image_url, description, item_condition, size_class,
                    distance_km, estimated_delivery_ils, total_cost_ils, fit_score, created_at
                ) VALUES (?, 'למסירה', 'שידה חדשה', 'באר שבע',
                          'https://lemesira.co.il/listings/qsync-2', 'hqsync2',
                          '/media/uploads/prod_qsync.png', 'שידה', 'טוב', 'בינוני', 0.0, 120, 120, 90, ?)
                """,
                (sid, db.utc_now_iso()),
            ).lastrowid
        )

    # First stage item 1 cleanly so it is cached
    good_png = _make_sample_image((40, 120, 180), (220, 190, 110), size=(512, 384))
    with patch.object(process3_stager, "_call_cloudflare_flux_once", return_value=(good_png, 200, "OK")):
        r1 = process3_stager.run_process3_stage_item(
            id_cached, db_path=isolated_env["db"], staged_dir=isolated_env["staged"]
        )
    assert r1["ok"] is True and r1["cache_hit"] is False

    # Now simulate real Cloudflare 429 daily 10,000-Neuron exhaustion on item 2
    cf_calls = []
    quota_err = 'CF_HTTP_429:{"errors":[{"message":"AiError: you have used up your daily free allocation of 10,000 neurons"}]}'

    def fake_429(**kw):
        cf_calls.append(kw["model"])
        return None, 429, quota_err

    with patch.object(process3_stager, "_call_cloudflare_flux_once", side_effect=fake_429):
        r2 = process3_stager.run_process3_stage_item(
            id_new, db_path=isolated_env["db"], staged_dir=isolated_env["staged"]
        )
    assert r2["ok"] is False
    assert r2["error_code"] == "DAILY_QUOTA_EXHAUSTED"
    assert len(cf_calls) == 1  # Failed fast on Attempt 1: ZERO retries & ZERO 9b fallback!
    assert r2["quota"]["neurons_remaining"] == 0
    assert r2["quota"]["remaining"] == 0
    assert r2["quota"]["alert_active"] is True

    # Must NOT have polluted Quarantine with valid furniture items
    with db.get_conn(isolated_env["db"]) as conn:
        q_cnt = conn.execute("SELECT COUNT(*) FROM quarantine").fetchone()[0]
    assert q_cnt == 0

    # Subsequent uncached call MUST be blocked locally with ZERO Cloudflare HTTP calls!
    with patch.object(process3_stager, "_call_cloudflare_flux_once", side_effect=AssertionError("Must not call CF!")):
        r3 = process3_stager.run_process3_stage_item(
            id_new, db_path=isolated_env["db"], staged_dir=isolated_env["staged"]
        )
        assert r3["ok"] is False and r3["error_code"] == "DAILY_QUOTA_EXHAUSTED"

        # AND cached item 1 MUST STILL SERVE INSTANTLY AT 0 COST!
        r_cache = process3_stager.run_process3_stage_item(
            id_cached, db_path=isolated_env["db"], staged_dir=isolated_env["staged"]
        )
        assert r_cache["ok"] is True and r_cache["cache_hit"] is True and r_cache["provider_used"] == "cache"


def test_make_webhook_flexible_payload_and_safety_fallback(isolated_env, monkeypatch):
    """Verifies Make webhook accepts JSON-string/single-dict matches, logs 400 errors to /admin, and falls back if Make doesn't call back."""
    import json as _json

    client = TestClient(main.app)
    sid = _seed_search(isolated_env["uploads"], isolated_env["db"])
    prod_file = isolated_env["uploads"] / "make_flex.png"
    prod_file.write_bytes(_make_sample_image())

    single_match = {
        "source_site": "למסירה",
        "title": "שידה מ-Make",
        "raw_city": "באר שבע",
        "style_match_level": "גבוהה",
        "listing_url": "https://lemesira.co.il/listings/make-flex-1",
        "image_url": "/media/uploads/make_flex.png",
        "description": "שידה במצב טוב",
    }

    with patch.object(
        process2_enricher,
        "extract_attributes_with_gemini",
        return_value=(
            {
                "item_condition": "טוב",
                "size_class": "בינוני",
                "floor_no_elevator": False,
                "neighborhood": "",
                "short_summary_he": "שידה מ-Make",
            },
            "gemini_text",
        ),
    ):
        # 1. JSON-encoded string matches array (common Make HTTP Raw JSON output)
        r_str = client.post(
            "/api/webhook/raw-matches",
            json={
                "search_id": sid,
                "trigger_source": "make_webhook",
                "matches": _json.dumps([single_match]),
            },
            headers={"X-Webhook-Secret": "group14-partb-secret"},
        )
        assert r_str.status_code == 200
        assert r_str.json()["items_approved"] == 1

        # 2. Single dict (unwrapped) -> cleanly accepted (deduped against #1 via SHA-256)
        r_dict = client.post(
            "/api/webhook/raw-matches",
            json={"search_id": sid, "trigger_source": "make_webhook", "matches": single_match},
            headers={"X-Webhook-Secret": "group14-partb-secret"},
        )
        assert r_dict.status_code == 200
        assert r_dict.json()["items_quarantined"] == 1

    # 3. Malformed payload logs diagnostic row to pipeline_audit_log for /admin visibility
    r_bad = client.post(
        "/api/webhook/raw-matches",
        json={"search_id": sid, "matches": 12345},
        headers={"X-Webhook-Secret": "group14-partb-secret"},
    )
    assert r_bad.status_code == 400
    logs = client.get("/api/logs?limit=10").json()
    assert any(l["process_name"] == "Process2_WebhookGate" and l["status"] == "FAILED" for l in logs)

    # 4. Make-First + Safety Fallback when Make webhook accepts but never calls back
    monkeypatch.setenv("MAKE_WEBHOOK_URL", "https://hook.eu1.make.com/fake-test-hook")
    fallback_ran = []

    class _FakeMake200:
        status_code = 200
        text = "Accepted"

    with (
        patch.object(main.requests, "post", return_value=_FakeMake200()),
        patch.object(main, "_execute_local_search_job", side_effect=lambda *a, **kw: fallback_ran.append(a[0])),
        patch.object(main, "_execute_make_with_safety_fallback", wraps=main._execute_make_with_safety_fallback),
    ):
        main._execute_make_with_safety_fallback(sid + 999, "ספה", "באר שבע", "P1-test", True, wait_seconds=0.05)
    assert fallback_ran == [sid + 999]


def test_agora_deterministic_cdn_image_derivation_and_empty_make_matches(isolated_env):
    """When Make sends Agora /CACHE/YYYY-MM/id_O.ASP with empty image_url & Render gets 403, derives cdn.agora.co.il photo cleanly; also accepts empty matches:[]."""
    client = TestClient(main.app)
    sid = _seed_search(isolated_env["uploads"], isolated_env["db"])

    class _Resp403:
        status_code = 403
        url = "https://cdn.agora.co.il/deals_images/2026-12/3246995.jpg"
        content = b""

    with (
        patch.object(process2_enricher, "fetch_listing_page_details", return_value={"ok": False, "error": "HTTP_403"}),
        patch.object(process2_enricher, "_pooled_get", return_value=_Resp403()),
        patch.object(
            process2_enricher,
            "extract_attributes_with_gemini",
            return_value=(
                {
                    "item_condition": "טוב",
                    "size_class": "בינוני",
                    "floor_no_elevator": False,
                    "neighborhood": "",
                    "short_summary_he": "שידה מעץ מלא מאגורה",
                    "category_match": True,
                },
                "gemini_text",
            ),
        ),
    ):
        r_agora = client.post(
            "/api/webhook/raw-matches",
            json={
                "search_id": sid,
                "trigger_source": "daily_schedule",
                "matches": [
                    {
                        "source_site": "אגורה",
                        "title": "שידה / קומודה עם מראה מעץ מלא",
                        "raw_city": "נחושה",
                        "style_match_level": "גבוהה",
                        "listing_url": "https://www.agora.co.il/CACHE/2026-12/3246995_O.ASP",
                        "image_url": "",
                        "description": None,
                    }
                ],
            },
            headers={"X-Webhook-Secret": "group14-partb-secret"},
        )
        assert r_agora.status_code == 200
        assert r_agora.json()["items_approved"] == 1

        # Verify derived CDN image URL was saved cleanly
        items = client.get(f"/api/catalog?search_id={sid}").json()
        assert len(items) == 1
        assert items[0]["image_url"] == "https://cdn.agora.co.il/deals_images/2026-12/3246995.jpg"
        assert items[0]["city"] == "נחושה"

    # Empty matches: [] MUST return HTTP 200 cleanly (never 400!)
    r_empty = client.post(
        "/api/webhook/raw-matches",
        json={"search_id": sid, "trigger_source": "make_webhook", "matches": []},
        headers={"X-Webhook-Secret": "group14-partb-secret"},
    )
    assert r_empty.status_code == 200
    assert r_empty.json()["items_in"] == 0
    assert r_empty.json()["items_approved"] == 0


def test_agora_html_200_missing_photo_rejected_and_process3_guard(isolated_env):
    """Agora CDN returns HTTP 200 text/html for missing photos (e.g. 3229893.jpg) -> MUST be rejected (never AGORA_CDN_PASSTHROUGH)!"""

    class _Html200Resp:
        status_code = 200
        url = "https://cdn.agora.co.il/deals_images/2026-12/3229893.jpg"
        headers = {"Content-Type": "text/html; Charset=UTF-8"}
        content = b"<!DOCTYPE html><html><head><title>Agora</title></head><body>Not found</body></html>"

        def raise_for_status(self):
            return None

    with patch.object(process2_enricher, "_pooled_get", return_value=_Html200Resp()):
        ok, reason, _ = process2_enricher.verify_image_url_reachable(
            "https://cdn.agora.co.il/deals_images/2026-12/3229893.jpg"
        )
    assert ok is False
    assert reason == "IMAGE_NOT_IMAGE_HTML"

    # Even if Content-Type lies and claims image/jpeg, HTML magic bytes (>2KB) MUST be rejected!
    class _SneakyHtml200Resp:
        status_code = 200
        url = "https://cdn.agora.co.il/deals_images/2026-12/3246751.jpg"
        headers = {"Content-Type": "image/jpeg"}
        content = b"   <html><body>Error 404 " + (b"x" * 3000) + b"</body></html>"

    with patch.object(process2_enricher, "_pooled_get", return_value=_SneakyHtml200Resp()):
        ok2, reason2, _ = process2_enricher.verify_image_url_reachable(
            "https://cdn.agora.co.il/deals_images/2026-12/3246751.jpg"
        )
    assert ok2 is False
    assert reason2 == "IMAGE_NOT_IMAGE_HTML"

    # Process 3 _read_image_source MUST also refuse HTML 200 responses cleanly
    with patch.object(process3_stager.requests, "get", return_value=_Html200Resp()):
        with pytest.raises(ValueError, match="REMOTE_IMAGE_NOT_IMAGE"):
            process3_stager._read_image_source("https://cdn.agora.co.il/deals_images/2026-12/3229893.jpg")


def test_canonical_url_dedup_agora_case_and_lemesira_percent_encoding():
    """Case-variant Agora /CACHE/..._O.ASP vs /cache/..._o.asp and encoded/raw Hebrew Lemesira URLs MUST share one SHA-256 hash."""
    h_agora_upper = db.sha256_text(
        process2_enricher.canonicalize_listing_url("https://www.agora.co.il/CACHE/2026-12/3246995_O.ASP")
    )
    h_agora_lower = db.sha256_text(
        process2_enricher.canonicalize_listing_url("https://agora.co.il/cache/2026-12/3246995_o.asp/")
    )
    assert h_agora_upper == h_agora_lower

    clean_display = process2_enricher.normalize_display_listing_url(
        "https://www.agora.co.il/CACHE/2026-12/3246995_O.ASP"
    )
    assert clean_display == "https://www.agora.co.il/cache/2026-12/3246995_o.asp"

    h_lem_raw = db.sha256_text(
        process2_enricher.canonicalize_listing_url("https://lemesira.co.il/listings/שידה-יפה")
    )
    h_lem_enc = db.sha256_text(
        process2_enricher.canonicalize_listing_url(
            "https://www.lemesira.co.il/listings/%D7%A9%D7%99%D7%93%D7%94-%D7%99%D7%A4%D7%94/"
        )
    )
    assert h_lem_raw == h_lem_enc


def test_gate2c_wanted_filter_and_arabic_bleed_sanitizer(isolated_env):
    """Gate 2C blocks Wanted ads & baby gear at 0 AI cost; sanitizer removes Gemini Arabic bleed & trims visual_spec cleanly."""
    sid = _seed_search(isolated_env["uploads"], isolated_env["db"])
    prod_img = isolated_env["uploads"] / "prod_agora_clean.png"
    prod_img.write_bytes(_make_sample_image())

    long_spec = (
        "Dark oak wooden dresser with four horizontal drawers and slim matte black metal legs standing cleanly "
        "on a light parquet floor with minimalist brass round knobs and smooth beveled edges throughout the entire cabinet frame"
    )
    assert len(long_spec) > 210

    payload = process2_enricher.RawMatchesWebhookPayload(
        search_id=sid,
        trigger_source="make_webhook",
        matches=[
            # 1. Wanted ad -> blocked by Gate 2C before Gemini!
            process2_enricher.RawMatchInput(
                source_site="אגורה",
                title="מחפש ספה תלת מושבית לבית",
                raw_city="באר שבע",
                listing_url="https://www.agora.co.il/CACHE/2026-12/9990001_O.ASP",
                image_url="/media/uploads/prod_agora_clean.png",
                description="",
            ),
            # 2. Baby gear -> blocked by Gate 2C before Gemini!
            process2_enricher.RawMatchInput(
                source_site="אגורה",
                title="כיסא תינוק לאוכל כמו חדש",
                raw_city="באר שבע",
                listing_url="https://www.agora.co.il/CACHE/2026-12/9990002_O.ASP",
                image_url="/media/uploads/prod_agora_clean.png",
                description="",
            ),
            # 3. Valid Agora item whose Gemini output has Arabic-script bleed + overlong visual_spec_en
            process2_enricher.RawMatchInput(
                source_site="אגורה",
                title="ספה מעץ מלא",
                raw_city="באר שבע",
                listing_url="https://www.agora.co.il/CACHE/2026-12/9990003_O.ASP",
                image_url="/media/uploads/prod_agora_clean.png",
                description="",
            ),
        ],
    )

    with patch.object(
        process2_enricher,
        "extract_attributes_with_gemini",
        return_value=(
            {
                "item_condition": "טוב",
                "size_class": "בינוני",
                "floor_no_elevator": False,
                "neighborhood": "",
                "short_summary_he": "ספה עם 4 מגيرات ומסגרת עץ מלאה",
                "visual_spec_en": long_spec,
                "category_match": True,
            },
            "gemini_vision",
        ),
    ) as mock_gem:
        res = process2_enricher.run_process2_enrich(payload, db_path=isolated_env["db"], skip_network_fetch=True)

    assert mock_gem.call_count == 1  # Wanted & baby gear blocked at 0 AI cost!
    assert res["items_approved"] == 1
    assert res["items_quarantined"] == 2
    with db.get_conn(isolated_env["db"]) as conn:
        row = dict(conn.execute("SELECT * FROM catalog_items WHERE id = ?", (res["approved_items"][0]["id"],)).fetchone())
    assert "מגירות" in row["short_summary_he"]
    assert not any("\u0600" <= ch <= "\u06FF" for ch in row["short_summary_he"])
    assert row["listing_url"] == "https://www.agora.co.il/cache/2026-12/9990003_o.asp"
    assert not row["visual_spec_en"].endswith(" ")
    assert len(row["visual_spec_en"]) <= 255


def test_refcounted_dual_worker_running_state_and_run_daily_make_trigger(isolated_env, monkeypatch):
    """Refcounted running state prevents premature scan_state=done between Local+Make, and run-daily also dispatches Make."""
    test_sid = 777123
    main._mark_search_started(test_sid)  # Local worker
    main._mark_search_started(test_sid)  # Make orchestrator
    assert main._is_search_running(test_sid) is True
    main._mark_search_finished(test_sid)  # Local finishes first
    assert main._is_search_running(test_sid) is True  # Still running while Make is active!
    main._mark_search_finished(test_sid)  # Make finishes
    assert main._is_search_running(test_sid) is False
    main._mark_search_finished(test_sid)  # Idempotent floor at 0
    assert main._is_search_running(test_sid) is False

    # Verify POST /api/searches/{sid}/run-daily dispatches Make webhook when MAKE_WEBHOOK_URL is configured
    client = TestClient(main.app)
    sid = _seed_search(isolated_env["uploads"], isolated_env["db"])
    monkeypatch.setenv("MAKE_WEBHOOK_URL", "https://hook.eu1.make.com/fake-daily-hook")

    dispatched_payloads: list[dict] = []

    class _Fake200:
        status_code = 200
        text = "Accepted"

    def _capture_post(url, json=None, headers=None, timeout=None):
        dispatched_payloads.append({"url": url, "json": json, "headers": headers})
        return _Fake200()

    with (
        patch.object(main, "run_local_live_scan", return_value=[]),
        patch.object(main.requests, "post", side_effect=_capture_post),
    ):
        resp = client.post(f"/api/searches/{sid}/run-daily")
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["make_dispatched"] is True
    assert len(dispatched_payloads) == 1
    assert dispatched_payloads[0]["json"]["search_id"] == sid
    assert dispatched_payloads[0]["json"]["trigger_source"] == "manual_recheck"


def test_cloudflare_quota_sync_self_heals_after_cooldown_window(isolated_env):
    """A real Cloudflare 429 sync locks locally for 15 minutes, then auto-recovers once the cooldown window elapses."""
    from datetime import datetime, timedelta, timezone

    # Insert an aged cloudflare_quota_sync event from 20 minutes ago (same UTC day if possible, else fresh test)
    now_utc = datetime.now(timezone.utc)
    if now_utc.hour == 0 and now_utc.minute < 25:
        pytest.skip("Near UTC midnight boundary")
    aged_iso = (now_utc - timedelta(minutes=20)).isoformat(timespec="seconds")
    with db.get_conn(isolated_env["db"]) as conn:
        conn.execute(
            """
            INSERT INTO pipeline_audit_log (
                run_id, search_id, process_name, trigger_source, status,
                provider_used, cache_hit, retries_used, items_in, items_approved,
                items_quarantined, duration_ms, details, created_at
            ) VALUES ('CF-AGED', 1, 'Process3_RoomStaging', 'ui_button_click', 'QUOTA_EXHAUSTED',
                      'cloudflare_quota_sync', 0, 0, 0, 0, 0, 100, 'old 429', ?)
            """,
            (aged_iso,),
        )
    usage = db.get_daily_image_usage(db_path=isolated_env["db"])
    assert usage["cloudflare_exhausted"] is False

    # Recent sync (1 minute ago) MUST still lock locally
    recent_iso = (now_utc - timedelta(minutes=1)).isoformat(timespec="seconds")
    with db.get_conn(isolated_env["db"]) as conn:
        conn.execute(
            """
            INSERT INTO pipeline_audit_log (
                run_id, search_id, process_name, trigger_source, status,
                provider_used, cache_hit, retries_used, items_in, items_approved,
                items_quarantined, duration_ms, details, created_at
            ) VALUES ('CF-NEW', 1, 'Process3_RoomStaging', 'ui_button_click', 'QUOTA_EXHAUSTED',
                      'cloudflare_quota_sync', 0, 0, 0, 0, 0, 100, 'fresh 429', ?)
            """,
            (recent_iso,),
        )
    usage2 = db.get_daily_image_usage(db_path=isolated_env["db"])
    assert usage2["cloudflare_exhausted"] is True


def test_process3_unrelated_furniture_altered_triggers_original_room_lock_retry(isolated_env, monkeypatch):
    """
    When Process 3 accidentally alters an unrelated user furniture piece (e.g. turns a white TV stand dark brown
    while placing a coffee table), Gemini QA returns `unrelated_furniture_altered` and Process 3 retries from the
    ORIGINAL untouched room_jpeg with an explicit unrelated-furniture lock and cropped item reference.
    """
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", "test-acc")
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "test-tok")
    monkeypatch.setenv("GEMINI_API_KEY", "live-mock-key")

    sid = _seed_search(isolated_env["uploads"], isolated_env["db"])
    with db.get_conn(isolated_env["db"]) as conn:
        conn.execute("UPDATE search_requests SET furniture_type = 'שולחן סלון' WHERE id = ?", (sid,))
        room_rel = conn.execute("SELECT room_image_path FROM search_requests WHERE id = ?", (sid,)).fetchone()["room_image_path"]
        room_bytes = (isolated_env["uploads"] / room_rel.split("/media/uploads/", 1)[1]).read_bytes()
        item_path = isolated_env["uploads"] / "item_unrel.png"
        item_path.write_bytes(_make_sample_image((90, 55, 30), (140, 95, 60), size=(640, 480)))
        cur = conn.execute(
            """
            INSERT INTO catalog_items (
                search_id, source_site, title, city, listing_url, url_hash,
                image_url, description, visual_spec_en, dimensions_text, item_condition, size_class,
                distance_km, estimated_delivery_ils, total_cost_ils, fit_score, created_at
            ) VALUES (?, 'למסירה', 'שולחן סלון עץ כהה', 'נתניה',
                      'https://www.lemesira.co.il/items/999001', 'hash-unrel-001',
                      '/media/uploads/item_unrel.png', 'שולחן סלון מעץ מלא',
                      'dark brown rectangular wooden coffee table',
                      '120x60x45 ס"מ', 'כמו חדש', 'בינוני', 119.0, 200, 200, 85, ?)
            """,
            (sid, db.utc_now_iso()),
        )
        item_id = int(cur.lastrowid)

    erased_bytes = _make_sample_image((180, 175, 165), (210, 205, 195), size=(640, 480))
    bad_bytes = _make_sample_image((60, 40, 30), (110, 80, 60), size=(640, 480))
    fixed_bytes = _make_sample_image((220, 220, 215), (90, 60, 40), size=(640, 480))

    flux_calls = []

    def fake_flux_once(*, account_id, api_token, model, prompt, room_jpeg, item_jpeg):
        flux_calls.append({"model": model, "prompt": prompt, "room_jpeg": room_jpeg})
        return (bad_bytes if len(flux_calls) == 1 else fixed_bytes), 200, "OK"

    def fake_qa_json(*, parts, timeout=14, max_models=4):
        return (
            {
                "image1_room_objects": ["white TV stand under TV", "black TV screen", "gray sofa"],
                "missing_major_user_objects": [],
                "altered_unrelated_user_furniture": ["white TV stand under TV turned into dark brown wood cabinet"],
                "image2_left_to_right_layout": "dark brown rectangular coffee table",
                "image3_left_to_right_layout": "dark brown rectangular coffee table",
                "structure_exact_match": True,
                "seller_room_leaked": False,
                "scale_accurate": True,
                "target_box_1000": [300, 200, 800, 800],
                "fix_instruction": "Keep the white TV stand under the TV 100% white and unchanged.",
            },
            "gemini-3.5-flash-lite",
        )

    with (
        patch.object(
            process3_stager,
            "_analyze_scene_before_staging",
            return_value={
                "existing_same_type": True,
                "tv_on_old_furniture": False,
                "preserve_items_en": "white low TV stand under TV, black flat-screen TV, gray fabric sofa",
                "item_visual_spec_en": "dark brown rectangular wooden coffee table",
                "seller_clutter_to_omit": "",
                "needs_crop": False,
                "target_box_1000": None,
                "gemini_model": "gemini-3.5-flash-lite",
            },
        ),
        patch.object(process3_stager, "_call_cloudflare_flux_single_input", return_value=(erased_bytes, 200, "OK")),
        patch.object(process3_stager, "_call_cloudflare_flux_once", side_effect=fake_flux_once),
        patch.object(process3_stager, "_call_gemini_json_with_model", side_effect=fake_qa_json),
    ):
        res = process3_stager.run_process3_stage_item(
            item_id,
            db_path=isolated_env["db"],
            staged_dir=isolated_env["staged"],
            sleep_fn=lambda _: None,
        )

    assert res["ok"] is True
    assert len(flux_calls) == 2
    # Pass 1 used erased_bytes, while Retry MUST revert to ORIGINAL room_jpeg (NOT erased_bytes) with lock prompt!
    assert flux_calls[0]["room_jpeg"] == erased_bytes
    assert flux_calls[1]["room_jpeg"] != erased_bytes
    assert flux_calls[1]["room_jpeg"].startswith(b"\xff\xd8")
    assert "CRITICAL UNRELATED-FURNITURE LOCK" in flux_calls[1]["prompt"]
    assert "white TV stand" in flux_calls[1]["prompt"]


def test_clear_gallery_is_client_scoped_and_preserves_audit_and_other_users(isolated_env):
    """POST /api/catalog/clear wipes only the caller's X-Client-Id gallery items, preserving other users and audit logs."""
    client = TestClient(main.app)

    sid_a = _seed_search(isolated_env["uploads"], isolated_env["db"])
    sid_b = _seed_search(isolated_env["uploads"], isolated_env["db"])
    with db.get_conn(isolated_env["db"]) as conn:
        conn.execute("UPDATE search_requests SET client_id = 'user-A' WHERE id = ?", (sid_a,))
        conn.execute("UPDATE search_requests SET client_id = 'user-B' WHERE id = ?", (sid_b,))
        for sid, url_tok in ((sid_a, "clr-a-1"), (sid_a, "clr-a-2"), (sid_b, "clr-b-1")):
            conn.execute(
                """
                INSERT INTO catalog_items (
                    search_id, source_site, title, city, listing_url, url_hash,
                    image_url, description, visual_spec_en, dimensions_text, item_condition, size_class,
                    distance_km, estimated_delivery_ils, total_cost_ils, fit_score, created_at
                ) VALUES (?, 'למסירה', 'שידה לבדיקה', 'באר שבע',
                          ?, ?, '/media/uploads/x.png', 'תיאור', 'wood dresser',
                          '120x45x80 ס"מ', 'כמו חדש', 'בינוני', 5.0, 100, 100, 88, ?)
                """,
                (sid, f"https://www.lemesira.co.il/items/{url_tok}", f"h-{url_tok}", db.utc_now_iso()),
            )

    # Missing X-Client-Id must be rejected
    r_no_cid = client.post("/api/catalog/clear")
    assert r_no_cid.status_code == 400

    # User A clears their gallery -> removes only User A's 2 items
    r_clr = client.post("/api/catalog/clear", headers={"X-Client-Id": "user-A"})
    assert r_clr.status_code == 200
    assert r_clr.json()["deleted_count"] == 2

    assert len(client.get("/api/catalog", headers={"X-Client-Id": "user-A"}).json()) == 0
    assert len(client.get("/api/catalog", headers={"X-Client-Id": "user-B"}).json()) == 1

    # Audit log must remain intact and record the clear event
    logs = client.get("/api/logs").json()
    assert any(l.get("process_name") == "GalleryManager" and l.get("status") == "CLEARED" for l in logs)
















