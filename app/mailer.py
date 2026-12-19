from __future__ import annotations

import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import Any

from app.config import get_settings


def send_html_email(to_email: str, subject: str, html_body: str) -> dict[str, Any]:
    """Deterministic SMTP email sender. Gracefully skips if SMTP is not configured."""
    settings = get_settings()
    smtp_user = settings["SMTP_USER"]
    smtp_pass = settings["SMTP_PASSWORD"]
    if not to_email or not smtp_user or not smtp_pass:
        return {"sent": False, "reason": "SMTP_NOT_CONFIGURED"}

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = smtp_user
    msg["To"] = to_email
    msg.attach(MIMEText(html_body, "html", "utf-8"))

    try:
        with smtplib.SMTP(settings["SMTP_HOST"], settings["SMTP_PORT"], timeout=15) as server:
            server.starttls()
            server.login(smtp_user, smtp_pass)
            server.sendmail(smtp_user, [to_email], msg.as_string())
        return {"sent": True, "reason": "OK"}
    except Exception as exc:
        return {"sent": False, "reason": f"SMTP_ERROR: {exc}"}


def notify_new_matches(
    *,
    to_email: str,
    furniture_type: str,
    city: str,
    new_items: list[dict[str, Any]],
    search_id: int,
) -> dict[str, Any]:
    settings = get_settings()
    app_url = f"{settings['PUBLIC_BASE_URL']}/?search_id={search_id}"
    rows_html = "".join(
        f"""
        <tr>
          <td style="padding:8px;border:1px solid #ddd;">{item['title']}</td>
          <td style="padding:8px;border:1px solid #ddd;">{item['source_site']}</td>
          <td style="padding:8px;border:1px solid #ddd;">{item['city']} ({item['distance_km']} ק"מ)</td>
          <td style="padding:8px;border:1px solid #ddd;">{item['estimated_delivery_ils']} ש"ח</td>
          <td style="padding:8px;border:1px solid #ddd;font-weight:bold;">{item['fit_score']}/100</td>
        </tr>
        """
        for item in new_items[:6]
    )
    html = f"""
    <div dir="rtl" style="font-family:Arial,sans-serif;color:#1f2937;">
      <h2 style="color:#1e3a5f;">נמצאו {len(new_items)} רהיטים חדשים – {furniture_type} באזור {city}</h2>
      <p>הצינור האוטומטי של SecondHand RoomFit איתר מודעות חדשות שעברו את שער האימות הדטרמיניסטי:</p>
      <table style="border-collapse:collapse;width:100%;font-size:14px;">
        <thead>
          <tr style="background:#1e3a5f;color:#fff;">
            <th style="padding:8px;text-align:right;">כותרת</th>
            <th style="padding:8px;text-align:right;">אתר</th>
            <th style="padding:8px;text-align:right;">מיקום ומרחק</th>
            <th style="padding:8px;text-align:right;">הובלה משוערת</th>
            <th style="padding:8px;text-align:right;">ציון התאמה</th>
          </tr>
        </thead>
        <tbody>{rows_html}</tbody>
      </table>
      <p style="margin-top:16px;">
        <a href="{app_url}" style="background:#2563eb;color:#fff;padding:10px 18px;text-decoration:none;border-radius:6px;">
          פתח באתר וצפה בהדמיות בחדר שלך
        </a>
      </p>
    </div>
    """
    return send_html_email(
        to_email=to_email,
        subject=f"SecondHand RoomFit: נמצאו {len(new_items)} התאמות חדשות ל-{furniture_type}",
        html_body=html,
    )


def notify_quota_warning(*, used: int, remaining: int, limit: int, year_month: str) -> dict[str, Any]:
    settings = get_settings()
    target = settings["ALERT_EMAIL"] or settings["SMTP_USER"]
    html = f"""
    <div dir="rtl" style="font-family:Arial,sans-serif;color:#1f2937;">
      <h2 style="color:#b45309;">התראת מכסת הדמיות תמונה – SecondHand RoomFit ({year_month})</h2>
      <p>נותרו <strong>{remaining}</strong> הדמיות תמונה בלבד מתוך המכסה החודשית של <strong>{limit}</strong> (נוצלו עד כה: {used}).</p>
      <p>הסף שהוגדר להתראה הוא 100 תמונות לפני המגבלה, כדי לאפשר היערכות מראש ולא להיתקע ללא הדמיות.</p>
      <p>לתזכורת: הדמיות שכבר נוצרו שמורות ב-Cache ואינן צורכות מכסה בלחיצה חוזרת.</p>
    </div>
    """
    return send_html_email(
        to_email=target,
        subject=f"התראת מכסת תמונות: נותרו {remaining} הדמיות מתוך {limit} ({year_month})",
        html_body=html,
    )
