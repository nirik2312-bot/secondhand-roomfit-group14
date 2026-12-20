from __future__ import annotations

import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from html import escape as html_escape
from typing import Any

from app.config import get_settings


def send_html_email(to_email: str, subject: str, html_body: str) -> dict[str, Any]:
    """Deterministic SMTP email sender. Gracefully skips if SMTP is not configured."""
    settings = get_settings()
    smtp_user = settings["SMTP_USER"]
    smtp_pass = settings["SMTP_PASSWORD"]
    clean_to = str(to_email or "").replace("\r", "").replace("\n", "").strip()
    clean_subject = str(subject or "").replace("\r", " ").replace("\n", " ").strip()
    if not clean_to or not smtp_user or not smtp_pass:
        return {"sent": False, "reason": "SMTP_NOT_CONFIGURED"}

    msg = MIMEMultipart("alternative")
    msg["Subject"] = clean_subject
    msg["From"] = smtp_user
    msg["To"] = clean_to
    msg.attach(MIMEText(html_body, "html", "utf-8"))

    try:
        with smtplib.SMTP(settings["SMTP_HOST"], settings["SMTP_PORT"], timeout=15) as server:
            server.starttls()
            server.login(smtp_user, smtp_pass)
            server.sendmail(smtp_user, [clean_to], msg.as_string())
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
          <td style="padding:8px;border:1px solid #e5ded5;">{html_escape(str(item.get('title', '')))}</td>
          <td style="padding:8px;border:1px solid #e5ded5;">{html_escape(str(item.get('source_site', '')))}</td>
          <td style="padding:8px;border:1px solid #e5ded5;">{html_escape(str(item.get('city', '')))} ({html_escape(str(item.get('distance_km', '')))} ק"מ)</td>
          <td style="padding:8px;border:1px solid #e5ded5;font-weight:bold;">{html_escape(str(item.get('fit_score', '')))}/100</td>
        </tr>
        """
        for item in new_items[:6]
    )
    html = f"""
    <div dir="rtl" style="font-family:Arial,sans-serif;color:#231e1a;">
      <h2 style="color:#a15236;">מצאנו {len(new_items)} רהיטים חדשים – {html_escape(furniture_type)} באזור {html_escape(city)}</h2>
      <p>אלו המודעות החדשות שעלו היום ומתאימות לחיפוש שלך ב-RoomFit:</p>
      <table style="border-collapse:collapse;width:100%;font-size:14px;">
        <thead>
          <tr style="background:#231e1a;color:#fbf8f3;">
            <th style="padding:8px;text-align:right;">כותרת</th>
            <th style="padding:8px;text-align:right;">אתר</th>
            <th style="padding:8px;text-align:right;">מיקום ומרחק</th>
            <th style="padding:8px;text-align:right;">התאמה להשראה</th>
          </tr>
        </thead>
        <tbody>{rows_html}</tbody>
      </table>
      <p style="margin-top:16px;">
        <a href="{app_url}" style="background:#a15236;color:#fff;padding:10px 18px;text-decoration:none;border-radius:999px;">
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


def notify_quota_warning(
    *,
    used: int,
    remaining: int,
    limit: int,
    year_month: str,
    neurons_remaining: int = 0,
) -> dict[str, Any]:
    settings = get_settings()
    target = settings["ALERT_EMAIL"] or settings["SMTP_USER"]
    html = f"""
    <div dir="rtl" style="font-family:Arial,sans-serif;color:#1f2937;">
      <h2 style="color:#b45309;">התראת מכסת הדמיות יומית – SecondHand RoomFit ({year_month})</h2>
      <p>נותרו כ-<strong>{remaining}</strong> הדמיות חדשות להיום מתוך כ-<strong>{limit}</strong> (נוצלו היום: {used}, נותרו כ-{neurons_remaining} Neurons ב-Cloudflare Free).</p>
      <p>המכסה מתאפסת אוטומטית כל לילה ב-00:00 UTC (02:00 שעון ישראל בחורף).</p>
      <p>לתזכורת: הדמיות שכבר נוצרו שמורות ב-Cache ואינן צורכות Neurons בלחיצה חוזרת.</p>
    </div>
    """
    return send_html_email(
        to_email=target,
        subject=f"התראת מכסת הדמיות יומית: נותרו כ-{remaining} הדמיות להיום ({year_month})",
        html_body=html,
    )
