"""BukSukjai Delayed & Return-Risk Parcel Alert Engine via พุดดิ้ง🍮 (@346zyzej).

Strictly isolated to `ข้าวบุกสุขใจ` (`ShopId == 20759963`) ONLY:
- Sends ONCE per day at 07:00 AM Bangkok time (`07:00–07:59` BKK) into `กลุ่ม ข้าวบุกคุณพลอยรวม` (`C5b961d8bd8703af909d4ed769d63a18a`).
- 100% SILENT on days with 0 delayed/return-risk parcels (never sends "no issues today" filler messages).
- 100% SILENT on group join / group chat messages.
- Old 01:00 AM 3-Page Admin Report is permanently disabled (`report_1am_enabled = False`).
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import logging
from pathlib import Path
import re
import time
from typing import Any

import httpx

from . import admin_monitor_report, database, jst_erp, parcel_tracker
from .config_loader import get_page_by_brand_id

logger = logging.getLogger(__name__)

BKK_TZ = timezone(timedelta(hours=7))
BUKSUKJAI_SHOP_ID = 20759963
ALERT_STATE_FILE = Path(__file__).resolve().parent.parent / "shipping_alert_state.json"
SHIPPING_ALERT_VAULT_FILE = "shipping_alert_vault.json"
DB_STATE_PSID = "coachbot:shipping_alert:state_v1"

COURIER_CALL_CENTERS = {
    "J&T": "1470 (J&T Call Center)",
    "FLASH": "1436 (Flash Call Center)",
    "SPX": "02-017-8399 (SPX Express)",
    "KERRY": "1217 (KEX Express)",
    "THAILAND POST": "1545 (ไปรษณีย์ไทย)",
}

PHONE_10_RE = re.compile(r"(?<!\d)(0[2689]\d{7,8})(?!\d)")
JT_BRANCH_STAFF_RE = re.compile(r"พนักงานนำจ่ายของ【([^】]+)】\s*【([^】]+)】")
JT_BRANCH_PROBLEM_RE = re.compile(r"【([^】]+)】ได้ทำการสแกน【([^】]+)】")


def load_shipping_alert_state() -> dict[str, Any]:
    default_st: dict[str, Any] = {
        "enabled": True,
        "brand_scope": "buksukjai_only",
        "min_send_date": "2026-11-22",
        "delay_hours_threshold": 72.0,
        "repeat_delivery_attempts_threshold": 2,
        "send_hour_bkk": 7,
        "last_scan_date": "",
        "last_scan_at": "",
        "alerted_tracking_numbers": [],
        "alerted_orders": {},
    }
    file_st: dict[str, Any] = {}
    if ALERT_STATE_FILE.exists():
        try:
            raw = json.loads(ALERT_STATE_FILE.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                file_st = raw
        except Exception as exc:
            logger.warning("Failed to read shipping_alert_state.json: %s", exc)

    db_st: dict[str, Any] = {}
    try:
        sess = database.get_or_create_session(
            psid=DB_STATE_PSID,
            brand_id="coachbot",
            platform="internal_state",
            external_user_id="shipping_alert_state",
            customer_name="Pudding Shipping Alert State",
        )
        if sess and sess.notes and sess.notes.strip().startswith("{"):
            parsed_db = json.loads(sess.notes)
            if isinstance(parsed_db, dict):
                db_st = parsed_db
    except Exception:
        pass

    merged = dict(default_st)
    merged.update(file_st)
    if str(db_st.get("last_scan_date") or "") > str(merged.get("last_scan_date") or ""):
        merged["last_scan_date"] = db_st["last_scan_date"]
        merged["last_scan_at"] = db_st.get("last_scan_at") or merged.get("last_scan_at", "")

    merged_orders = dict(file_st.get("alerted_orders") or {})
    for oid, rec in (db_st.get("alerted_orders") or {}).items():
        if not isinstance(rec, dict):
            continue
        cur = merged_orders.get(oid)
        if not isinstance(cur, dict) or str(rec.get("last_alerted_at") or "") >= str(cur.get("last_alerted_at") or ""):
            merged_orders[oid] = rec
    merged["alerted_orders"] = merged_orders

    tno_set: set[str] = set()
    for t in (file_st.get("alerted_tracking_numbers") or []):
        if str(t).strip():
            tno_set.add(str(t).strip())
    for t in (db_st.get("alerted_tracking_numbers") or []):
        if str(t).strip():
            tno_set.add(str(t).strip())
    for rec in merged_orders.values():
        if isinstance(rec, dict) and str(rec.get("tracking_no") or "").strip():
            tno_set.add(str(rec["tracking_no"]).strip())
    merged["alerted_tracking_numbers"] = sorted(tno_set)
    return merged


def save_shipping_alert_state(state: dict[str, Any]) -> None:
    try:
        ALERT_STATE_FILE.write_text(
            json.dumps(state, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except Exception as exc:
        logger.warning("Failed to save shipping_alert_state.json: %s", exc)

    try:
        compact = {
            "last_scan_date": state.get("last_scan_date", ""),
            "last_scan_at": state.get("last_scan_at", ""),
            "alerted_tracking_numbers": state.get("alerted_tracking_numbers", []),
            "alerted_orders": state.get("alerted_orders", {}),
        }
        database.get_or_create_session(
            psid=DB_STATE_PSID,
            brand_id="coachbot",
            platform="internal_state",
            external_user_id="shipping_alert_state",
            customer_name="Pudding Shipping Alert State",
        )
        database.update_session_meta(psid=DB_STATE_PSID, notes=json.dumps(compact, ensure_ascii=False))
    except Exception as exc:
        logger.debug("Could not mirror shipping_alert_state into DB: %s", exc)


def _sign_shipping_alert_vault(updated_at: str, encrypted_blob: str) -> str:
    master = jst_erp._get_vault_secret_bytes()
    if not master or not updated_at or not encrypted_blob:
        return ""
    msg = f"shipping-alert-vault-v1:{updated_at}:{encrypted_blob}".encode("utf-8")
    return hmac.new(master, msg, hashlib.sha256).hexdigest()


def export_encrypted_shipping_alert_vault() -> dict[str, str]:
    st = load_shipping_alert_state()
    updated_at = str(st.get("last_scan_at") or "").strip() or datetime.now(BKK_TZ).isoformat()
    compact = {
        "last_scan_date": st.get("last_scan_date", ""),
        "last_scan_at": updated_at,
        "alerted_tracking_numbers": st.get("alerted_tracking_numbers", []),
        "alerted_orders": st.get("alerted_orders", {}),
    }
    plaintext = json.dumps(compact, ensure_ascii=False, separators=(",", ":"))
    enc = jst_erp.encrypt_cookie_blob(plaintext)
    sig = _sign_shipping_alert_vault(updated_at, enc)
    return {
        "version": "1",
        "state_updated_at": updated_at,
        "persisted_state_enc": enc,
        "vault_sig": sig,
    }


def import_encrypted_shipping_alert_vault(envelope: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(envelope, dict):
        return {"status": "invalid_envelope"}
    rem_ts = str(envelope.get("state_updated_at") or "").strip()
    enc = str(envelope.get("persisted_state_enc") or "").strip()
    sig = str(envelope.get("vault_sig") or "").strip()
    if not rem_ts or not enc or not sig:
        return {"status": "missing_fields"}
    expected = _sign_shipping_alert_vault(rem_ts, enc)
    if not expected or not hmac.compare_digest(sig, expected):
        return {"status": "invalid_signature"}
    dec = jst_erp.decrypt_cookie_blob(enc)
    if not dec:
        return {"status": "decryption_failed"}
    try:
        rem_data = json.loads(dec)
    except Exception:
        return {"status": "invalid_json"}

    cur = load_shipping_alert_state()
    merged_orders = dict(cur.get("alerted_orders") or {})
    for oid, rec in (rem_data.get("alerted_orders") or {}).items():
        if isinstance(rec, dict):
            prev = merged_orders.get(oid)
            if not isinstance(prev, dict) or str(rec.get("last_alerted_at") or "") >= str(prev.get("last_alerted_at") or ""):
                merged_orders[oid] = rec
    tno_set = set(str(x).strip() for x in (cur.get("alerted_tracking_numbers") or []) if str(x).strip())
    for x in (rem_data.get("alerted_tracking_numbers") or []):
        if str(x).strip():
            tno_set.add(str(x).strip())
    for rec in merged_orders.values():
        if isinstance(rec, dict) and str(rec.get("tracking_no") or "").strip():
            tno_set.add(str(rec["tracking_no"]).strip())

    cur["alerted_orders"] = merged_orders
    cur["alerted_tracking_numbers"] = sorted(tno_set)
    if str(rem_data.get("last_scan_date") or "") > str(cur.get("last_scan_date") or ""):
        cur["last_scan_date"] = rem_data["last_scan_date"]
        cur["last_scan_at"] = rem_data.get("last_scan_at") or rem_ts
    save_shipping_alert_state(cur)
    return {"status": "adopted", "alerted_count": len(merged_orders)}


def restore_shipping_alert_vault_from_cloud() -> dict[str, Any]:
    ts_now = int(time.time())
    repo = getattr(jst_erp, "JST_VAULT_REPO", "torithaimkt-tech/buksukjai-omnichannel")
    branch = getattr(jst_erp, "JST_VAULT_BRANCH", "jst-vault")
    urls = [
        (
            f"https://api.github.com/repos/{repo}/contents/{SHIPPING_ALERT_VAULT_FILE}?ref={branch}&t={ts_now}",
            {"Accept": "application/vnd.github.raw", "User-Agent": "buksukjai-shipping-alert-vault/1.0"},
        ),
        (
            f"https://raw.githubusercontent.com/{repo}/{branch}/{SHIPPING_ALERT_VAULT_FILE}?t={ts_now}",
            {"Cache-Control": "no-cache", "User-Agent": "buksukjai-shipping-alert-vault/1.0"},
        ),
    ]
    for u, hdrs in urls:
        try:
            r = httpx.get(u, headers=hdrs, timeout=8.0, follow_redirects=True)
            if r.status_code == 200 and r.text.strip().startswith("{"):
                res = import_encrypted_shipping_alert_vault(json.loads(r.text))
                if res.get("status") == "adopted":
                    logger.info("Shipping alert cloud vault restored: %s alerted orders", res.get("alerted_count"))
                    return res
        except Exception as exc:
            logger.debug("Shipping alert vault fetch warning (%s): %s", u, exc)
    return {"status": "vault_not_found_or_unreachable"}


def _extract_destination_courier_contact(
    courier_name: str,
    tracking_no: str,
    customer_phone: str,
    events: list[dict[str, Any]],
) -> dict[str, str]:
    """Extract destination courier phone (if present in scan), branch code, delivery staff name, and 1-click lookup link."""
    driver_phone = ""
    dest_branch = ""
    dest_staff = ""
    track_link = ""

    # Scan newest -> oldest for delivery hub / driver info (skip pickup hub `03Bang Yai057`)
    for idx, ev in enumerate(events):
        st_txt = str(ev.get("LogisticsStatus") or "").strip()
        desc = str(ev.get("Description") or "").strip()
        qlink = str(ev.get("LogisticsQueryLink") or "").strip()
        if qlink and not track_link:
            track_link = qlink

        is_pickup_event = (
            "รับพัสดุ" in st_txt
            or "on the way to pick up" in desc.lower()
            or "failed pickup" in desc.lower()
            or "03Bang Yai057" in desc
        )
        if not is_pickup_event and not driver_phone:
            m_ph = PHONE_10_RE.search(desc.replace("-", "").replace(" ", ""))
            if m_ph and m_ph.group(1) != customer_phone:
                driver_phone = m_ph.group(1)

        if not dest_branch:
            m_staff = JT_BRANCH_STAFF_RE.search(desc)
            if m_staff and "03Bang Yai057" not in m_staff.group(1) and "03Bang Yai10" not in m_staff.group(1):
                dest_branch = m_staff.group(1).strip()
                dest_staff = m_staff.group(2).replace(",", " ").strip()

        if not dest_branch:
            m_prob = JT_BRANCH_PROBLEM_RE.search(desc)
            if m_prob and "03Bang Yai057" not in m_prob.group(1):
                dest_branch = m_prob.group(1).strip()

    c_upper = courier_name.upper()
    call_center = "1470 (J&T Call Center)"
    for key, val in COURIER_CALL_CENTERS.items():
        if key in c_upper:
            call_center = val
            break

    if not track_link and ("J&T" in c_upper or tracking_no.startswith("86")):
        track_link = f"https://jtexpress.co.th/service/track?waybillNo={tracking_no}"

    last4 = customer_phone[-4:] if len(customer_phone) >= 4 and customer_phone[-4:].isdigit() else ""

    if driver_phone:
        contact_line = driver_phone
        if dest_staff or dest_branch:
            extra = " · ".join(x for x in (dest_staff, f"สาขา {dest_branch}" if dest_branch else "") if x)
            contact_line = f"{driver_phone} ({extra})"
    else:
        parts = []
        if dest_branch:
            parts.append(f"สาขา {dest_branch}")
        if dest_staff:
            parts.append(f"พนง. {dest_staff}")
        parts.append(f"โทร {call_center}")
        contact_line = " | ".join(parts)

    return {
        "driver_phone": driver_phone,
        "dest_branch": dest_branch,
        "dest_staff": dest_staff,
        "call_center": call_center,
        "track_link": track_link,
        "customer_last4": last4,
        "contact_display": contact_line,
    }


def classify_parcel_issue(
    order_row: dict[str, Any],
    events: list[dict[str, Any]],
    now_bkk: datetime | None = None,
    delay_hours_threshold: float = 72.0,
    repeat_attempts_threshold: int = 2,
) -> dict[str, Any] | None:
    """Inspect trajectory events and return issue classification if delayed, stuck, problem-scanned, or returning.

    Tier severity (higher = more urgent; re-alerts if an order escalates to a higher tier):
    - Tier 3 (`return_initiated`): `ตีกลับพัสดุ` / `being returned to the seller` (แต่ยังไม่เซ็นรับตีกลับเข้าโกดังเรา)
    - Tier 2 (`problem_scan`): `พัสดุมีปัญหา` / `พัสดุตกค้าง` / `attempt to deliver ... failed` / `could not be contacted`
    - Tier 1 (`delayed_or_repeated`): `นำจ่ายพัสดุ` ซ้ำ >= 2 วันยังไม่เซ็นรับ หรือ ส่งออกเกิน 72 ชม. ยังไม่ถึงลูกค้า
    """
    cur_now = now_bkk or datetime.now(BKK_TZ)
    if not events:
        return None

    latest = events[0]
    latest_st = str(latest.get("LogisticsStatus") or "").strip()
    latest_desc = str(latest.get("Description") or "").strip()
    latest_time = str(latest.get("OperationTime") or "").strip()

    label_codes_low = {c.lower() for c in parcel_tracker._extract_order_label_codes(order_row)}
    has_return_received_label = "returnreceived" in label_codes_low
    has_return_label = any(("return" in c or "ตีกลับ" in c) for c in label_codes_low)

    # Skip orders already returned back & signed at seller warehouse
    if (
        has_return_received_label
        or "เซ็นรับพัสดุตีกลับ" in latest_st
        or "ถูกตีกลับและเซ็นรับแล้ว" in latest_desc
        or "has been returned to the seller" in latest_desc.lower()
    ):
        return None

    # Skip orders genuinely delivered to customer (zero return labels and zero return text)
    if (
        not has_return_label
        and not parcel_tracker._is_return_text(latest_st, latest_desc)
        and (
            latest_st in ("เซ็นรับพัสดุ", "จัดส่งสำเร็จ")
            or "พัสดุได้เซ็นรับแล้ว" in latest_desc
            or "จัดส่งสำเร็จ" in latest_desc
            or "has been delivered" in latest_desc.lower()
            or ("signed" in label_codes_low and str(order_row.get("LogisticsStatus") or "").strip() in ("Delivered", "Signed"))
        )
    ):
        return None

    # Check all events for active return or problem scans AND compute the EARLIEST timestamp
    # at which this order first became alertable (`first_alert_dt`) for stateless 1-shot safety.
    has_return_initiated = False
    return_ev = None
    earliest_return_dt: datetime | None = None
    has_problem_scan = False
    problem_ev = None
    earliest_problem_dt: datetime | None = None
    delivery_attempt_by_day: dict[str, datetime] = {}
    delivery_attempt_count = 0
    pickup_dt: datetime | None = None

    for ev in events:
        st_txt = str(ev.get("LogisticsStatus") or "").strip()
        desc_txt = str(ev.get("Description") or "").strip()
        op_time = str(ev.get("OperationTime") or "").strip()
        ev_dt = parcel_tracker._parse_bkk_dt(op_time)
        low_desc = desc_txt.lower()

        if "รับพัสดุ" == st_txt or "รับพัสดุแล้ว" in desc_txt or "collected by our carrier" in low_desc:
            if ev_dt and (pickup_dt is None or ev_dt < pickup_dt):
                pickup_dt = ev_dt

        if "ตีกลับพัสดุ" in st_txt or "ขอตีกลับพัสดุ" in desc_txt or "being returned to the seller" in low_desc or "will be returned to the seller" in low_desc:
            if not has_return_initiated:
                has_return_initiated = True
                return_ev = ev
            if ev_dt and (earliest_return_dt is None or ev_dt < earliest_return_dt):
                earliest_return_dt = ev_dt

        # Note: J&T mistranslates Chinese `拆袋` (unbagging mail sack at morning arrival) as `สแกน【พัสดุตกค้าง】`,
        # which is NOT an exception! Real J&T exception scans always carry `พัสดุมีปัญหา`.
        if (
            "พัสดุมีปัญหา" in st_txt
            or "พัสดุมีปัญหา" in desc_txt
            or ("พัสดุตกค้าง" in st_txt and st_txt != "拆袋")
            or "attempt to deliver your package failed" in low_desc
            or "could not be contacted" in low_desc
        ):
            if not has_problem_scan:
                has_problem_scan = True
                problem_ev = ev
            if ev_dt and (earliest_problem_dt is None or ev_dt < earliest_problem_dt):
                earliest_problem_dt = ev_dt

        if (
            ("นำจ่ายพัสดุ" in st_txt or "กำลังนำจ่ายพัสดุ" in desc_txt or "out for delivery" in low_desc)
            and "03Bang Yai057" not in desc_txt
            and "03Bang Yai10" not in desc_txt
            and "return package" not in low_desc
        ):
            delivery_attempt_count += 1
            if len(op_time) >= 10 and ev_dt:
                day_k = op_time[:10]
                if day_k not in delivery_attempt_by_day or ev_dt < delivery_attempt_by_day[day_k]:
                    delivery_attempt_by_day[day_k] = ev_dt

    if not has_return_initiated and has_return_label and events:
        has_return_initiated = True
        return_ev = events[0]
        ev0_dt = parcel_tracker._parse_bkk_dt(str(events[0].get("OperationTime") or ""))
        if ev0_dt:
            earliest_return_dt = ev0_dt

    if pickup_dt is None:
        pickup_dt = parcel_tracker._parse_bkk_dt(str(order_row.get("SendTime") or ""))

    age_hours = (cur_now - pickup_dt).total_seconds() / 3600.0 if pickup_dt else 0.0
    age_days = round(age_hours / 24.0, 1)

    trigger_dts: list[datetime] = []
    if earliest_return_dt:
        trigger_dts.append(earliest_return_dt)
    if earliest_problem_dt:
        trigger_dts.append(earliest_problem_dt)
    sorted_attempt_days = sorted(delivery_attempt_by_day.keys())
    if len(sorted_attempt_days) >= repeat_attempts_threshold and age_hours >= 40.0:
        nth_day_dt = delivery_attempt_by_day[sorted_attempt_days[repeat_attempts_threshold - 1]]
        if pickup_dt:
            trigger_dts.append(max(nth_day_dt, pickup_dt + timedelta(hours=40.0)))
        else:
            trigger_dts.append(nth_day_dt)
    if pickup_dt and age_hours >= delay_hours_threshold:
        trigger_dts.append(pickup_dt + timedelta(hours=delay_hours_threshold))

    first_alert_dt = min(trigger_dts) if trigger_dts else None
    first_alert_iso = first_alert_dt.isoformat() if first_alert_dt else ""
    delivery_attempt_days = set(sorted_attempt_days)

    if has_return_initiated and return_ev:
        return {
            "tier": 3,
            "tier_key": "return_initiated",
            "badge": "🔴 ขนส่งทำเรื่องตีกลับพัสดุ (ด่วนที่สุด!)",
            "reason": f"{return_ev.get('LogisticsStatus') or 'ตีกลับพัสดุ'} ({str(return_ev.get('OperationTime') or '')[:16]})",
            "age_days": age_days,
            "latest_status": latest_st or latest_desc[:60],
            "latest_time": latest_time[:16],
            "first_alert_iso": first_alert_iso,
        }

    if has_problem_scan and problem_ev:
        return {
            "tier": 2,
            "tier_key": "problem_scan",
            "badge": "🟠 ขนส่งสแกนพัสดุมีปัญหา / ตกค้าง (เสี่ยงตีกลับ!)",
            "reason": f"{problem_ev.get('Description') or problem_ev.get('LogisticsStatus')} ({str(problem_ev.get('OperationTime') or '')[:16]})",
            "age_days": age_days,
            "latest_status": latest_st or latest_desc[:60],
            "latest_time": latest_time[:16],
            "first_alert_iso": first_alert_iso,
        }

    if len(delivery_attempt_days) >= repeat_attempts_threshold and age_hours >= 40.0:
        return {
            "tier": 1,
            "tier_key": "delayed_or_repeated",
            "badge": f"🟡 นำจ่ายซ้ำ {delivery_attempt_count} รอบ ({len(delivery_attempt_days)} วัน) ยังไม่สำเร็จ",
            "reason": f"ค้าง {age_days} วัน · ล่าสุด: {latest_st or latest_desc[:50]} ({latest_time[:16]})",
            "age_days": age_days,
            "latest_status": latest_st or latest_desc[:60],
            "latest_time": latest_time[:16],
            "first_alert_iso": first_alert_iso,
        }

    if age_hours >= delay_hours_threshold:
        return {
            "tier": 1,
            "tier_key": "delayed_or_repeated",
            "badge": f"🟡 ขนส่งล่าช้าเกินกำหนด ({age_days} วัน ยังไม่ถึงลูกค้า)",
            "reason": f"ล่าสุด: {latest_st or latest_desc[:55]} ({latest_time[:16]})",
            "age_days": age_days,
            "latest_status": latest_st or latest_desc[:60],
            "latest_time": latest_time[:16],
            "first_alert_iso": first_alert_iso,
        }

    return None


def scan_buksukjai_delayed_orders(only_unalerted: bool = False) -> list[dict[str, Any]]:
    """Scan recent ข้าวบุกสุขใจ chat/manual orders in JST ERP and return active delayed/problem/return-risk items."""
    state = load_shipping_alert_state()
    min_send_date = str(state.get("min_send_date") or "2026-11-22")
    delay_h = float(state.get("delay_hours_threshold") or 72.0)
    rep_thresh = int(state.get("repeat_delivery_attempts_threshold") or 2)
    alerted_map = state.get("alerted_orders") or {}
    alerted_tno_set = set(str(x).strip() for x in (state.get("alerted_tracking_numbers") or []) if str(x).strip())
    for rec in alerted_map.values():
        if isinstance(rec, dict) and str(rec.get("tracking_no") or "").strip():
            alerted_tno_set.add(str(rec["tracking_no"]).strip())

    jst_erp.restore_cookie_from_cloud_vault()
    h = jst_erp._headers(json_body=True)

    candidates: list[dict[str, Any]] = []
    for page_idx in (1, 2):
        resp = httpx.post(
            "https://asia.jsterp.com/OMS/MiniShopOrder/NewQueryOrders",
            headers=h,
            json={
                "RequestModel": {"SendFrom": "NewQueryOrders"},
                "DataPage": {"pageSize": 200, "pageIndex": page_idx, "total": 0, "sizes": [50, 100, 200]},
            },
            timeout=25.0,
        )
        jst_erp.update_cookie_from_response(resp)
        resp.raise_for_status()
        rows_obj = (resp.json() or {}).get("Rows") or {}
        cols = rows_obj.get("cols") or []
        raw_rows = rows_obj.get("rows") or []
        for raw in raw_rows:
            row = dict(zip(cols, raw))
            # Strictly ข้าวบุกสุขใจ ONLY (`ShopId == 20759963`)
            if int(row.get("ShopId") or 0) != BUKSUKJAI_SHOP_ID and str(row.get("ShopName") or "").strip() != "ข้าวบุกสุขใจ":
                continue
            skus = row.get("Skus") or []
            if any("MRBUK" in str(sk).upper() for sk in skus):
                continue
            tno = str(row.get("LogisticsTrackingNumber") or "").strip()
            send_time = str(row.get("SendTime") or "").strip()
            lst = str(row.get("LogisticsStatus") or "").strip()
            if not tno or not send_time or send_time[:10] < min_send_date:
                continue
            if lst in ("Delivered", "Signed"):
                continue
            # Exclude marketplace masked orders where customer name & phone are hidden by TikTok/Shopee
            order_from = str(row.get("OrderFrom") or "").strip().upper()
            cust_phone = str(row.get("ReceiverMobileEn") or "").strip()
            if order_from in ("TIKTOK_SHOP", "SHOPEE", "LAZADA") and "*" in cust_phone:
                continue
            candidates.append(row)

    results: list[dict[str, Any]] = []
    now_bkk = datetime.now(BKK_TZ)

    if candidates:
        parcel_tracker._batch_refresh_trajectories(
            [str(r.get("OrderId") or "").strip() for r in candidates],
            wait_seconds=2.2,
        )

    def _fetch_one(r: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        return r, parcel_tracker._fetch_trajectory_for_order(
            str(r.get("OrderId") or "").strip(),
            skip_update=True,
        )

    with ThreadPoolExecutor(max_workers=8) as pool:
        fetched_pairs = list(pool.map(_fetch_one, candidates))

    for row, events in fetched_pairs:
        oid = str(row.get("OrderId") or "").strip()
        tno = str(row.get("LogisticsTrackingNumber") or "").strip()
        courier = str(row.get("LogisticsCompanyName") or "J&T Express").strip()
        cust_name = str(row.get("ReceiverName") or "-").strip()
        cust_phone = str(row.get("ReceiverMobileEn") or "-").strip()

        issue = classify_parcel_issue(
            order_row=row,
            events=events,
            now_bkk=now_bkk,
            delay_hours_threshold=delay_h,
            repeat_attempts_threshold=rep_thresh,
        )
        if not issue:
            continue

        if only_unalerted:
            # IRONCLAD RULE: 1 Tracking Number / 1 Order ID = Alerted ONCE FOREVER!
            # Never resend any tracking number or order ID that was already sent on any previous day,
            # even if its status later changes (e.g. repeated attempt -> problem -> return), so admins never double-chase.
            if oid in alerted_map or tno in alerted_tno_set:
                continue

            # Stateless container-restart guard: ignore ancient historical issues (> 96 hours old)
            # while ensuring delayed courier syncs (> 26h) are NEVER silently dropped before 1st alert.
            first_iso = str(issue.get("first_alert_iso") or "")
            if first_iso:
                first_dt = parcel_tracker._parse_bkk_dt(first_iso)
                if first_dt and (now_bkk - first_dt).total_seconds() > 96.0 * 3600.0:
                    continue

        contact = _extract_destination_courier_contact(
            courier_name=courier,
            tracking_no=tno,
            customer_phone=cust_phone,
            events=events,
        )

        results.append({
            "order_id": oid,
            "customer_name": cust_name,
            "customer_phone": cust_phone,
            "tracking_no": tno,
            "courier_name": courier,
            "send_time": str(row.get("SendTime") or "")[:16],
            "issue": issue,
            "courier_contact": contact,
        })

    results.sort(key=lambda x: (-x["issue"]["tier"], -x["issue"]["age_days"]))
    return results


def format_ploy_group_shipping_alert(items: list[dict[str, Any]]) -> str:
    """Format concise, actionable LINE alert message for กลุ่มคุณพลอย (`ข้าวบุกสุขใจ` only)."""
    if not items:
        return ""

    lines = [
        f"🚨 แจ้งเตือนพัสดุล่าช้า / เสี่ยงตีกลับ · ข้าวบุกสุขใจ ({len(items)} ออเดอร์)",
        "รบกวนคุณพลอยช่วยประสานงานขนส่งปลายทางและลูกค้าค่ะ 🙏",
        "━━━━━━━━━━━━━━",
    ]

    for idx, it in enumerate(items, start=1):
        iss = it["issue"]
        cc = it["courier_contact"]
        lines.append(f"{idx}) {iss['badge']}")
        lines.append(f"• ชื่อลูกค้า: {it['customer_name']}")
        lines.append(f"• เบอร์โทรลูกค้า: {it['customer_phone']}")
        lines.append(f"• เลขพัสดุ: {it['tracking_no']} ({it['courier_name']})")
        lines.append(f"• ขนส่งปลายทาง: {cc['contact_display']}")
        if not cc["driver_phone"] and cc["track_link"]:
            hint = f" (กรอกเลขท้าย {cc['customer_last4']})" if cc["customer_last4"] else ""
            lines.append(f"• เช็กเบอร์คนขับตรง{hint}: {cc['track_link']}")
        lines.append(f"• รายละเอียด: {iss['reason']}")
        if idx < len(items):
            lines.append("──────────────")

    return "\n".join(lines)


def send_shipping_alert_via_pudding(
    items: list[dict[str, Any]],
    group_id: str | None = None,
    mark_alerted: bool = True,
) -> dict[str, Any]:
    """Push the formatted shipping delay alert into กลุ่มคุณพลอย via พุดดิ้ง🍮 (@346zyzej)."""
    if not items:
        return {"status": "no_items", "count": 0}

    target_gid = (group_id or "").strip() or admin_monitor_report.get_active_pudding_admin_group_id()
    if not target_gid:
        return {"status": "error", "error": "No target LINE group configured"}

    page = get_page_by_brand_id("coachbot") or {}
    token = (page.get("channels") or {}).get("line_channel_access_token", "").strip()
    if not token:
        return {"status": "error", "error": "Missing coachbot (@346zyzej) LINE access token"}

    text = format_ploy_group_shipping_alert(items)
    resp = httpx.post(
        "https://api.line.me/v2/bot/message/push",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
        json={
            "to": target_gid,
            "messages": [{"type": "text", "text": text[:4950]}],
        },
        timeout=15.0,
    )
    if resp.status_code != 200:
        return {"status": "error", "http_status": resp.status_code, "body": resp.text}

    if mark_alerted:
        state = load_shipping_alert_state()
        alerted = state.get("alerted_orders") or {}
        tno_set = set(str(x).strip() for x in (state.get("alerted_tracking_numbers") or []) if str(x).strip())
        now_bkk = datetime.now(BKK_TZ)
        now_iso = now_bkk.isoformat()
        today_str = now_bkk.strftime("%Y-%m-%d")
        for it in items:
            oid = it["order_id"]
            tno = str(it["tracking_no"] or "").strip()
            if tno:
                tno_set.add(tno)
            alerted[oid] = {
                "tracking_no": tno,
                "customer_name": it["customer_name"],
                "max_tier": int(it["issue"]["tier"]),
                "tier_key": it["issue"]["tier_key"],
                "tier_send_count": 1,
                "last_sent_date": today_str,
                "last_alerted_at": now_iso,
            }
        state["alerted_tracking_numbers"] = sorted(tno_set)
        state["alerted_orders"] = alerted
        state["last_scan_date"] = today_str
        state["last_scan_at"] = now_iso
        save_shipping_alert_state(state)

    return {"status": "ok", "group_id": target_gid, "count": len(items), "message": text}


def run_scheduled_pudding_shipping_check() -> dict[str, Any]:
    """Scheduled runner called from main.py loop ONCE daily at 07:00 AM BKK (`07:00–07:59`).
    100% SILENT on days when `due_items` is empty (`สำหรับวันไหนถ้าไม่มีก็เงียบไปเลยนะไม่ต้องพูดอะไร`).
    """
    state = load_shipping_alert_state()
    if not state.get("enabled", True):
        return {"status": "disabled"}

    now_bkk = datetime.now(BKK_TZ)
    send_hour = int(state.get("send_hour_bkk", 7))
    if now_bkk.hour != send_hour:
        return {"status": "outside_hour"}

    today_str = now_bkk.strftime("%Y-%m-%d")
    if state.get("last_scan_date") == today_str:
        return {"status": "already_scanned_today", "date": today_str}

    due_items = scan_buksukjai_delayed_orders(only_unalerted=True)
    state = load_shipping_alert_state()
    state["last_scan_date"] = today_str
    state["last_scan_at"] = now_bkk.isoformat()
    save_shipping_alert_state(state)

    if not due_items:
        # 100% SILENT when there are no delayed or return-risk parcels today!
        logger.info("🍮 07:00 AM BukSukjai shipping check (%s): 0 delayed/return-risk items -> staying 100%% silent.", today_str)
        return {"status": "clean_silent", "date": today_str, "count": 0}

    return send_shipping_alert_via_pudding(due_items, mark_alerted=True)


def register_shipping_alert_routes(app: Any) -> None:
    """Mount `/api/shipping-alert/preview` and `/api/shipping-alert/send`."""

    @app.get("/api/shipping-alert/preview")
    async def preview_shipping_alert(unalerted_only: int = 0):
        import asyncio

        items = await asyncio.to_thread(scan_buksukjai_delayed_orders, bool(unalerted_only))
        return {
            "status": "ok",
            "brand_scope": "buksukjai_only",
            "report_1am_enabled": False,
            "count": len(items),
            "items": items,
            "line_preview": format_ploy_group_shipping_alert(items),
        }

    @app.get("/api/shipping-alert/status")
    async def get_shipping_alert_status():
        st = load_shipping_alert_state()
        return {
            "status": "ok",
            "brand_scope": st.get("brand_scope", "buksukjai_only"),
            "enabled": bool(st.get("enabled", True)),
            "send_hour_bkk": st.get("send_hour_bkk", 7),
            "last_scan_date": st.get("last_scan_date", ""),
            "last_scan_at": st.get("last_scan_at", ""),
            "alerted_orders_count": len(st.get("alerted_orders") or {}),
            "alerted_tracking_numbers": st.get("alerted_tracking_numbers") or [],
            "alerted_orders": st.get("alerted_orders") or {},
        }

    @app.get("/api/jst/shipping-alert-vault")
    async def api_get_shipping_alert_vault():
        return {"status": "ok", **export_encrypted_shipping_alert_vault()}

    @app.post("/api/shipping-alert/send")
    async def trigger_shipping_alert(group_id: str | None = None, unalerted_only: int = 1):
        import asyncio

        items = await asyncio.to_thread(scan_buksukjai_delayed_orders, bool(unalerted_only))
        return await asyncio.to_thread(send_shipping_alert_via_pudding, items, group_id, True)

