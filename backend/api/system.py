"""System health and diagnostics API endpoint."""

import logging
from datetime import datetime, date
from fastapi import APIRouter, Query
from sqlalchemy import func, text

from backend.database import get_session_direct, Customer, Invoice, RecoveryCase, ActivityLog
from backend.config import config
from backend.engine.agents import agents_of
from backend.scheduler import get_scheduler_status
from backend.api.sync import _sync_status, _load_sync_state

logger = logging.getLogger(__name__)
router = APIRouter()


@router.get("")
def get_system_status():
    """
    Comprehensive system health and alignment diagnostics.

    Returns:
        - connectors: status of each external connector (configured, last error)
        - database: connection health, table counts
        - sync: last sync times, results, staleness
        - data_integrity: checks for orphaned invoices, missing matches, etc.
        - scheduler: cron status
        - alerts: list of issues requiring attention
    """
    # Load persisted sync state from DB (once)
    _load_sync_state()

    session = get_session_direct()
    alerts = []

    try:
        # --- 1. Database Health ---
        db_ok = False
        db_latency_ms = 0
        try:
            t0 = datetime.utcnow()
            session.execute(text("SELECT 1"))
            db_latency_ms = (datetime.utcnow() - t0).total_seconds() * 1000
            db_ok = True
        except Exception as e:
            alerts.append({
                "level": "critical",
                "component": "database",
                "message": f"Database connection failed: {e}"
            })

        # Table counts (esclusi i clienti fusi: sono nascosti dagli elenchi)
        total_customers = session.query(func.count(Customer.id)).filter(
            Customer.merged_into.is_(None)
        ).scalar() or 0
        total_invoices = session.query(func.count(Invoice.id)).scalar() or 0
        open_cases = session.query(func.count(RecoveryCase.id)).filter(
            RecoveryCase.status == "open"
        ).scalar() or 0

        # Assegni (Fase 3): un INSOLUTO è un reato → allerta critica; un
        # assegno oltre la data di incasso prevista → attenzione.
        try:
            from backend.engine.overdue import in_incasso_clause
            insoluti = session.query(func.count(Invoice.id)).filter(
                Invoice.bounced_at.isnot(None), Invoice.status != "paid"
            ).scalar() or 0
            if insoluti:
                alerts.append({
                    "level": "critical",
                    "component": "assegni",
                    "message": f"{insoluti} assegn{'o' if insoluti == 1 else 'i'} INSOLUT{'O' if insoluti == 1 else 'I'}: fattura tornata scaduta, verificare subito",
                })
            from backend.engine.overdue import suspect_bounce_clause
            sospetti = session.query(func.count(Invoice.id)).filter(suspect_bounce_clause()).scalar() or 0
            if sospetti:
                alerts.append({
                    "level": "critical",
                    "component": "assegni",
                    "message": f"{sospetti} fattur{'a' if sospetti == 1 else 'e'} pagat{'a' if sospetti == 1 else 'e'} (assegno o online) e poi RIAPERT{'A' if sospetti == 1 else 'E'} su FatturaPro: verificare l'incasso",
                })
            late = session.query(Invoice.payment_pending).filter(
                in_incasso_clause(), Invoice.status != "paid",
                Invoice.payment_pending_expected.isnot(None),
                Invoice.payment_pending_expected < datetime.utcnow().date(),
            ).all()
            # Gli incassi online non sono assegni: hanno il loro avviso.
            oltre = sum(1 for (kind,) in late if kind != "revolut")
            oltre_online = sum(1 for (kind,) in late if kind == "revolut")
            if oltre:
                alerts.append({
                    "level": "warning",
                    "component": "assegni",
                    "message": f"{oltre} assegn{'o' if oltre == 1 else 'i'} oltre la data di incasso prevista e non ancora pagat{'o' if oltre == 1 else 'i'} su FatturaPro",
                })
            try:
                if oltre_online:
                    alerts.append({
                        "level": "warning",
                        "component": "pagamenti online",
                        "message": f"{oltre_online} fattur{'a pagata' if oltre_online == 1 else 'e pagate'} online da oltre una settimana "
                                   "ma ancora da chiudere: controlla l'incasso su FatturaPro",
                    })
                from backend.engine.online_payments import NEEDS_KEY, account as revolut_account
                acc = revolut_account(session)
                if acc is not None and acc.api_key_enc and acc.status == NEEDS_KEY:
                    alerts.append({
                        "level": "critical",
                        "component": "pagamenti online",
                        "message": "Revolut rifiuta la chiave API: i link non mostrano più «Paga». Controlla la chiave nella sezione «Link di pagamento»",
                    })
                from backend.engine.online_payments import summary as online_summary
                online = online_summary(session)
                if online["to_register"]:
                    alerts.append({
                        "level": "warning",
                        "component": "pagamenti online",
                        "message": f"{online['to_register']} incass{'o' if online['to_register'] == 1 else 'i'} online da registrare su FatturaPro: "
                                   "vedi «Pagamenti online» nel cruscotto",
                    })
                if online["to_check"]:
                    alerts.append({
                        "level": "critical",
                        "component": "pagamenti online",
                        "message": f"{online['to_check']} incass{'o' if online['to_check'] == 1 else 'i'} online da verificare a mano: "
                                   "vedi «Pagamenti online» nel cruscotto",
                    })
            except Exception as e:
                logger.warning("Alert pagamenti online non disponibili: %s", type(e).__name__)
                session.rollback()
        except Exception as e:  # colonne non ancora migrate: degrado grazioso
            logger.warning(f"Alert assegni non disponibili: {e}")
            session.rollback()

        customers_shopify = session.query(func.count(Customer.id)).filter(
            Customer.source == "shopify",
            Customer.merged_into.is_(None),
        ).scalar() or 0
        customers_auto = total_customers - customers_shopify

        invoices_open = session.query(func.count(Invoice.id)).filter(
            Invoice.status.notin_(("paid", "void"))
        ).scalar() or 0
        invoices_paid = session.query(func.count(Invoice.id)).filter(
            Invoice.status == "paid"
        ).scalar() or 0
        invoices_matched = session.query(func.count(Invoice.id)).filter(
            Invoice.customer_id.isnot(None)
        ).scalar() or 0
        invoices_unmatched = session.query(func.count(Invoice.id)).filter(
            Invoice.customer_id.is_(None)
        ).scalar() or 0

        invoices_fp = session.query(func.count(Invoice.id)).filter(
            Invoice.source_platform == "fatturapro"
        ).scalar() or 0
        invoices_f24 = session.query(func.count(Invoice.id)).filter(
            Invoice.source_platform == "fatture24"
        ).scalar() or 0
        invoices_odoo = session.query(func.count(Invoice.id)).filter(
            Invoice.source_platform == "odoo"
        ).scalar() or 0

        total_crediti = session.query(func.sum(Invoice.amount_due)).filter(
            Invoice.status != "paid"
        ).scalar() or 0.0

        # --- 2. Connectors Status ---
        creds = config.validate()

        connectors = {
            "fatturapro": {
                "configured": bool(config.FATTURAPRO_USERNAME and config.FATTURAPRO_PASSWORD),
                "status": "unknown",
                "last_result": None,
            },
            "fattura24": {
                "configured": False,  # API dismessa (abbonamento scaduto): dati importati via CSV
                "status": "unknown",
                "last_result": None,
            },
            "shopify": {
                "configured": creds.get("shopify", False),
                "api_version": config.SHOPIFY_API_VERSION,
                "status": "unknown",
                "last_result": None,
            },
        }

        # Fattura24: API dismessa — se ci sono fatture in DB sono importate via CSV
        if invoices_f24 > 0:
            connectors["fattura24"]["status"] = "imported"
            connectors["fattura24"]["last_result"] = {
                "success": True,
                "imported_count": invoices_f24,
            }
        else:
            connectors["fattura24"]["status"] = "dismissed"

        # Enrich from last sync
        inv_result = _sync_status.get("invoices", {}).get("result")
        if inv_result:
            fp = inv_result.get("fatturapro", {})
            connectors["fatturapro"]["status"] = "ok" if fp.get("success") else "error"
            connectors["fatturapro"]["last_result"] = {
                "success": fp.get("success"),
                "created": fp.get("created", 0),
                "updated": fp.get("updated", 0),
                "paid_detected": fp.get("paid_detected", 0),
                "error": fp.get("error"),
                # Stato SDI (regola owner): nulla scartato in silenzio
                "skipped_draft": fp.get("skipped_draft", 0),
                "skipped_pending": fp.get("skipped_pending", 0),
                "skipped_scartata": fp.get("skipped_scartata", 0),
                "voided": fp.get("voided", 0),
                "reactivated": fp.get("reactivated", 0),
                "sdi_checked": fp.get("sdi_checked", 0),
                "draft_guard_triggered": fp.get("draft_guard_triggered", 0),
                "reassign_guard_triggered": fp.get("reassign_guard_triggered", 0),
                "reassigned_on_paid": fp.get("reassigned_on_paid", 0),
                "doc_id_adopted": fp.get("doc_id_adopted", 0),
                "dup_voided": fp.get("dup_voided", 0),
                "legacy_orphans": fp.get("legacy_orphans", 0),
                "number_conflicts": fp.get("number_conflicts", 0),
            }

        # Odoo: le fatture nuove dal 1/1/2027 (sola lettura).
        from backend.connectors.odoo import odoo_configured
        odoo_res = _sync_status.get("invoices_odoo", {}).get("result") or {}
        odoo_waiting = {
            "not_sent": int(odoo_res.get("skipped_not_sent") or 0),
            "pending": int(odoo_res.get("skipped_pending") or 0),
            "scartata": int(odoo_res.get("skipped_scartata") or 0),
        }
        connectors["odoo"] = {
            "configured": odoo_configured(),
            "status": "not_configured",
            "last_result": None,
        }
        if connectors["odoo"]["configured"]:
            connectors["odoo"]["status"] = "unknown"
            if odoo_res:
                connectors["odoo"]["status"] = (
                    "error" if not odoo_res.get("success") else "warning" if odoo_res.get("partial") else "ok"
                )
                connectors["odoo"]["last_result"] = {
                    "success": odoo_res.get("success"), "partial": odoo_res.get("partial"),
                    "error": odoo_res.get("error"),
                    "created": odoo_res.get("created", 0), "updated": odoo_res.get("updated", 0),
                    "paid_detected": odoo_res.get("paid_detected", 0), "voided": odoo_res.get("voided", 0),
                    "open_in_odoo": odoo_res.get("open_in_odoo", 0), "waiting_sdi": odoo_waiting,
                    "skipped_currency": odoo_res.get("skipped_currency", 0),
                    "skipped_unreadable": odoo_res.get("skipped_unreadable", 0),
                }
                if odoo_res.get("success"):
                    connectors["odoo"]["note"] = (
                        f"{odoo_res.get('open_in_odoo', 0)} fatture aperte in Odoo · "
                        f"{sum(odoo_waiting.values())} non entrate per lo stato SDI"
                    )

        cust_result = _sync_status.get("customers", {}).get("result")
        if not connectors["shopify"]["configured"]:
            # Senza credenziali il task clienti "riesce" senza far nulla
            # (success=True): il connettore NON deve risultare 'ok'.
            connectors["shopify"]["status"] = "unconfigured"
        elif cust_result:
            shopify_err = cust_result.get("shopify_error")
            if shopify_err:
                connectors["shopify"]["status"] = "error"
                connectors["shopify"]["error"] = shopify_err
            elif cust_result.get("success"):
                connectors["shopify"]["status"] = "ok"

        # --- 3. Sync Status ---
        sync_info = {}
        for key in ["invoices", "customers", "matching", "order_matching", "cases"]:
            s = _sync_status.get(key, {})
            last = s.get("last_sync")
            stale = False
            if last:
                try:
                    last_dt = datetime.fromisoformat(last)
                    hours_ago = (datetime.utcnow() - last_dt).total_seconds() / 3600
                    stale = hours_ago > 25  # More than 25 hours = stale
                except (ValueError, TypeError):
                    pass

            sync_info[key] = {
                "last_sync": last,
                "stale": stale,
                "result_summary": _summarize_sync_result(key, s.get("result")),
            }

        # --- 4. Data Integrity Checks ---
        integrity = {}

        # Check: invoices without customer match
        integrity["invoices_unmatched"] = {
            "count": invoices_unmatched,
            "status": "warning" if invoices_unmatched > 50 else "ok",
            "description": "Fatture senza cliente associato",
        }

        # Check: customers without invoices
        customers_no_invoices = session.query(func.count(Customer.id)).filter(
            Customer.merged_into.is_(None),
            ~Customer.id.in_(
                session.query(Invoice.customer_id).filter(
                    Invoice.customer_id.isnot(None)
                ).distinct()
            )
        ).scalar() or 0
        integrity["customers_no_invoices"] = {
            "count": customers_no_invoices,
            "status": "info",
            "description": "Clienti senza fatture associate",
        }

        # Check: invoices with days_overdue = 0 but actually overdue
        stale_overdue = session.query(func.count(Invoice.id)).filter(
            Invoice.status.notin_(("paid", "void")),
            Invoice.days_overdue == 0,
            Invoice.due_date.isnot(None),
            Invoice.due_date < date.today(),
        ).scalar() or 0
        integrity["stale_days_overdue"] = {
            "count": stale_overdue,
            "status": "warning" if stale_overdue > 0 else "ok",
            "description": "Fatture scadute con days_overdue=0 (calcolo non aggiornato)",
        }

        # Check: customers in active recovery with NO remaining overdue
        # (all overdue invoices paid → status should be updated)
        active_cust_ids = session.query(Customer.id).filter(
            Customer.excluded.is_(False),
            Customer.merged_into.is_(None),
            Customer.recovery_status.in_(
                ["first_contact", "second_contact", "lawyer"]
            ),
        ).all()
        fully_resolved_count = 0
        for (cid,) in active_cust_ids:
            remaining = session.query(func.count(Invoice.id)).filter(
                Invoice.customer_id == cid,
                Invoice.status != "paid",
                Invoice.days_overdue > 0,
            ).scalar() or 0
            if remaining == 0:
                fully_resolved_count += 1
        integrity["paid_in_active_recovery"] = {
            "count": fully_resolved_count,
            "status": (
                "warning" if fully_resolved_count > 0 else "ok"
            ),
            "description": (
                "Clienti in recupero attivo senza fatture scadute "
                "residue (stato da aggiornare)"
            ),
        }

        # --- 5. Scheduler ---
        scheduler = get_scheduler_status()

        # --- 6. Generate Alerts ---
        # Connector alerts
        if not connectors["fatturapro"]["configured"]:
            alerts.append({
                "level": "critical",
                "component": "fatturapro",
                "message": "FatturaPro non configurato — impostare FATTURAPRO_USERNAME e FATTURAPRO_PASSWORD su Render"
            })
        elif connectors["fatturapro"]["status"] == "error":
            alerts.append({
                "level": "error",
                "component": "fatturapro",
                "message": f"FatturaPro errore: {connectors['fatturapro']['last_result'].get('error', 'sconosciuto')}"
            })

        if not connectors["odoo"]["configured"]:
            alerts.append({
                "level": "warning",
                "component": "odoo",
                "message": "Odoo non collegato: le fatture emesse in Odoo (dal 1° gennaio 2027) non entrano in Recupero — "
                           "impostare ODOO_URL e ODOO_API_KEY su Render",
            })
        elif connectors["odoo"]["status"] == "error":
            alerts.append({
                "level": "error",
                "component": "odoo",
                "message": f"Odoo errore: {(connectors['odoo']['last_result'] or {}).get('error') or 'sconosciuto'} — "
                           "le fatture di Odoo restano com'erano e le email automatiche non le citano",
            })
        elif connectors["odoo"]["status"] == "warning":
            alerts.append({
                "level": "warning",
                "component": "odoo",
                "message": "Odoo letto solo in parte: nessuna fattura di Odoo viene chiusa in questo giro",
            })
        if odoo_waiting["not_sent"]:
            n = odoo_waiting["not_sent"]
            alerts.append({
                "level": "warning",
                "component": "odoo",
                "message": (
                    "1 fattura di Odoo non entra in Recupero: in Odoo non risulta trasmessa allo SDI" if n == 1 else
                    f"{n} fatture di Odoo non entrano in Recupero: in Odoo non risultano trasmesse allo SDI"
                ),
            })
        if int(odoo_res.get("gone_unconfirmed") or 0):
            alerts.append({
                "level": "error",
                "component": "odoo",
                "message": f"Odoo non restituisce più {odoo_res['gone_unconfirmed']} fattur{'a' if int(odoo_res['gone_unconfirmed']) == 1 else 'e'} "
                           "che Recupero conosce: resta «in verifica», aperta e fuori dalle email. Controllare permessi e database "
                           "della chiave Odoo. Se in Odoo è stata davvero cancellata, oggi non c'è un pulsante per chiuderla qui: "
                           "va chiesto a chi segue la piattaforma",
            })
        if int(odoo_res.get("before_cutoff") or 0):
            n = int(odoo_res["before_cutoff"])
            alerts.append({
                "level": "warning",
                "component": "odoo",
                "message": f"{n} fattur{'a aperta' if n == 1 else 'e aperte'} in Odoo con data precedente al "
                           f"{odoo_res.get('invoices_from')}: non entra{'' if n == 1 else 'no'} in Recupero "
                           "(le fatture di prima si seguono su FatturaPro)",
            })
        if odoo_waiting["scartata"]:
            n = odoo_waiting["scartata"]
            alerts.append({
                "level": "warning",
                "component": "odoo",
                "message": f"{n} fattur{'a' if n == 1 else 'e'} di Odoo scartat{'a' if n == 1 else 'e'} dallo SDI: da correggere in Odoo",
            })

        shopify_err = connectors["shopify"].get("error")
        if shopify_err:
            if "401" in str(shopify_err):
                alerts.append({
                    "level": "error",
                    "component": "shopify",
                    "message": "Shopify non raggiungibile — verificare "
                    "SHOPIFY_CLIENT_ID e SHOPIFY_CLIENT_SECRET su Render"
                })
            else:
                alerts.append({
                    "level": "error",
                    "component": "shopify",
                    "message": f"Shopify errore: {shopify_err}"
                })
        elif not connectors["shopify"]["configured"]:
            alerts.append({
                "level": "warning",
                "component": "shopify",
                "message": "Shopify non configurato"
            })

        # Sync staleness alerts
        for key, info in sync_info.items():
            if info["stale"]:
                alerts.append({
                    "level": "warning",
                    "component": f"sync_{key}",
                    "message": f"Sync {key} non eseguito da più di 24 ore"
                })

        # Data integrity alerts
        for check_name, check in integrity.items():
            if check["status"] == "warning":
                alerts.append({
                    "level": "warning",
                    "component": f"data_{check_name}",
                    "message": f"{check['description']}: {check['count']}"
                })

        # Last activity log
        last_activity = session.query(ActivityLog).order_by(
            ActivityLog.timestamp.desc()
        ).first()

        return {
            "status": "healthy" if db_ok and not any(
                a["level"] == "critical" for a in alerts
            ) else "degraded",
            "timestamp": datetime.utcnow().isoformat(),
            "database": {
                "connected": db_ok,
                "latency_ms": round(db_latency_ms, 1),
                "tables": {
                    "customers": {
                        "total": total_customers,
                        "shopify": customers_shopify,
                        "auto_created": customers_auto,
                    },
                    "invoices": {
                        "total": total_invoices,
                        "open": invoices_open,
                        "paid": invoices_paid,
                        "matched": invoices_matched,
                        "unmatched": invoices_unmatched,
                        "fatturapro": invoices_fp,
                        "fattura24": invoices_f24,
                        "odoo": invoices_odoo,
                    },
                    "cases": {"open": open_cases},
                },
                "totals": {
                    "crediti_aperti": round(total_crediti, 2),
                },
            },
            "connectors": connectors,
            "sync": sync_info,
            "integrity": integrity,
            "scheduler": scheduler,
            "alerts": alerts,
            "last_activity": {
                "timestamp": last_activity.timestamp.isoformat() if last_activity else None,
                "action": last_activity.action if last_activity else None,
            } if last_activity else None,
        }

    except Exception as e:
        logger.error(f"Error in system diagnostics: {e}", exc_info=True)
        return {
            "status": "error",
            "timestamp": datetime.utcnow().isoformat(),
            "error": str(e),
            "alerts": alerts,
        }
    finally:
        session.close()


def _summarize_sync_result(key: str, result: dict) -> str:
    """Return a human-readable summary of a sync result."""
    if not result:
        return "Mai eseguito"

    if key == "invoices":
        fp = result.get("fatturapro", {})
        if fp.get("success"):
            summary = (
                f"FP: {fp.get('updated', 0)} agg, {fp.get('created', 0)} nuove, "
                f"{fp.get('paid_detected', 0)} pagate"
            )
            if fp.get("due_date_enriched"):
                summary += f", {fp['due_date_enriched']} scadenze reali"
            sdi_bits = []
            if fp.get("skipped_draft"):
                sdi_bits.append(f"{fp['skipped_draft']} bozze escluse")
            if fp.get("skipped_pending"):
                sdi_bits.append(f"{fp['skipped_pending']} in elaborazione")
            if fp.get("skipped_scartata"):
                sdi_bits.append(f"{fp['skipped_scartata']} scartate")
            if fp.get("voided"):
                sdi_bits.append(f"{fp['voided']} annullate")
            if fp.get("reactivated"):
                sdi_bits.append(f"{fp['reactivated']} riattivate")
            if fp.get("renumbered"):
                sdi_bits.append(f"{fp['renumbered']} rinumerate")
            if fp.get("number_taken_over"):
                sdi_bits.append(f"{fp['number_taken_over']} numeri passati a documenti nuovi")
            if fp.get("reassign_skipped") or fp.get("draft_void_skipped") or fp.get("renumber_skipped"):
                sdi_bits.append("righe in attesa per guardia")
            if fp.get("doc_id_adopted"):
                sdi_bits.append(f"{fp['doc_id_adopted']} doc adottati")
            if fp.get("dup_voided"):
                sdi_bits.append(f"{fp['dup_voided']} doppioni annullati")
            if fp.get("legacy_orphans"):
                sdi_bits.append(f"{fp['legacy_orphans']} orfane")
            if fp.get("number_conflicts"):
                sdi_bits.append(f"{fp['number_conflicts']} CONFLITTI da verificare dalla scheda cliente")
            if fp.get("draft_guard_triggered") or fp.get("reassign_guard_triggered") or fp.get("renumber_guard_triggered"):
                sdi_bits.append("GUARDIA SDI SCATTATA")
            if sdi_bits:
                summary += " · SDI: " + ", ".join(sdi_bits)
            if fp.get("partial"):
                summary += " (PARZIALE)"
            return summary
        return "FP: errore"

    if key == "customers":
        if result.get("unconfigured"):
            return "Shopify non configurato"
        created = result.get("created", 0)
        shopify_err = result.get("shopify_error")
        parts = []
        if created > 0:
            parts.append(f"Shopify: {created} nuovi")
        linked = (result.get("adopted") or 0) + (result.get("adopted_by_email") or 0)
        if linked > 0:
            parts.append(
                f"{linked} schede agganciate a Shopify "
                f"({result.get('adopted') or 0} per P.IVA, {result.get('adopted_by_email') or 0} per email)"
            )
        if result.get("skipped_non_b2b"):
            parts.append(f"{result['skipped_non_b2b']} B2D/ingrosso senza scheda (non importati)")
        if result.get("email_ambiguous"):
            parts.append(f"{result['email_ambiguous']} email condivise (nessun aggancio)")
        if shopify_err:
            parts.append("Shopify: errore token")
        return " | ".join(parts) if parts else "Nessuna modifica"

    if key == "matching":
        total = result.get("total", 0)
        if total == 0:
            return "Tutte le fatture già associate"
        exact = result.get("matched_exact", 0) + result.get("matched_piva", 0)
        suggested = result.get("suggested", 0)
        unm = result.get("unmatched", 0)
        return f"{exact} sicure, {suggested} da confermare, {unm} non associate"

    if key == "order_matching":
        if result.get("error"):
            return f"Errore: {result['error']}"
        matched = result.get("matched", 0)
        errors = result.get("errors") or []
        near = result.get("near_misses") or []
        parts = [f"{matched} fatture agganciate a ordini Shopify"]
        if errors:
            parts.append(f"{len(errors)} clienti in errore")
        if near:
            parts.append(f"{len(near)} near-miss")
        return ", ".join(parts)

    if key == "cases":
        opened = result.get("opened", 0) + result.get("reopened", 0)
        closed = result.get("closed", 0)
        if opened == 0 and closed == 0:
            return "Nessuna variazione pratiche"
        return f"{opened} pratiche aperte, {closed} chiuse"

    return str(result)


# ── Audit abbinamenti fatture→clienti ────────────────────────────────

@router.get("/match-audit")
def match_audit(
    skip: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=500),
    only_problems: bool = Query(True, description="Solo esiti warn/bad"),
    include_paid: bool = Query(False, description="Audita anche le fatture pagate"),
    include_reviewed: bool = Query(
        False, description="Includi anche le fatture già segnate verificate"
    ),
):
    """Audit degli abbinamenti fattura→cliente, RAGGRUPPATO per cliente.

    Per ogni fattura abbinata confronta il destinatario della fattura con la
    ragione sociale del cliente e l'accordo P.IVA:
    - bad:  P.IVA in conflitto, nomi del tutto dissimili (score < 40), o
            P.IVA coincidente ma nomi dissimili (possibile P.IVA avvelenata
            sul cliente dal vecchio motore)
    - warn: nomi poco simili (score < 75), P.IVA fattura assente sul cliente,
            o nome fattura assente (verifica impossibile)
    - ok:   il resto

    Serve a trovare le fatture finite nel profilo sbagliato (i casi
    QOQA/Rooftop). Da lì: "Scollega", riassegnazione, "Assegna P.IVA al
    cliente" (quando la fattura ha una P.IVA valida e il cliente no) o
    "Segna verificato". Con include_paid=true copre anche le pagate (che
    inquinano i totali del profilo pur non contando nelle scadute).

    Le fatture già verificate a mano (audit_reviewed_at valorizzato) escono
    dai problemi, salvo include_reviewed=true.

    Risposta:
    - counts / total_audited / total_problems: conteggi per FATTURA (su tutte
      le fatture auditate, retrocompat);
    - reviewed_count: quante fatture problematiche sono già state verificate;
    - items: elenco PIATTO dei problemi (retrocompat);
    - groups: problemi RAGGRUPPATI per cliente (per l'indagine dall'operatore).
    """
    from backend.engine.verify import verify_invoice_customer
    from backend.engine.piva import validate_piva

    session = get_session_direct()
    try:
        query = session.query(Invoice).filter(
            Invoice.customer_id.isnot(None),
        )
        query = query.filter(Invoice.status != "void")
        if not include_paid:
            query = query.filter(Invoice.status != "paid")
        invoices = query.order_by(Invoice.id).all()

        cust_ids = {inv.customer_id for inv in invoices}
        customers = {}
        if cust_ids:
            for c in session.query(Customer).filter(Customer.id.in_(cust_ids)).all():
                customers[c.id] = c

        # Totale fatture per cliente (una sola query aggregata): serve a dire
        # se il problema è 1 su N o riguarda tutte le fatture. DEVE coprire lo
        # stesso universo dell'audit (rispetta include_paid), altrimenti il
        # numeratore (problem_count, che include le pagate con include_paid)
        # può superare il denominatore → "2 fatture su 0".
        counts_query = session.query(
            Invoice.customer_id, func.count(Invoice.id)
        ).filter(Invoice.customer_id.isnot(None), Invoice.status != "void")
        if not include_paid:
            counts_query = counts_query.filter(Invoice.status != "paid")
        counts_by_customer = dict(
            counts_query.group_by(Invoice.customer_id).all()
        )

        results = []          # elenco piatto (retrocompat)
        groups_map = {}       # customer_id -> gruppo (solo clienti con problemi)
        counts = {"ok": 0, "warn": 0, "bad": 0}
        reviewed_count = 0
        for inv in invoices:
            cust = customers.get(inv.customer_id)
            if not cust:
                continue

            # Fonte di verità unica: lo stesso controllo del semaforo sul
            # profilo cliente (backend/engine/verify.py).
            v = verify_invoice_customer(inv, cust)
            verdict = v["verdict"]
            counts[verdict] += 1

            is_problem = verdict in ("warn", "bad")
            is_reviewed = inv.audit_reviewed_at is not None

            # Le fatture già verificate a mano escono dai problemi.
            if is_problem and is_reviewed:
                reviewed_count += 1
                if not include_reviewed:
                    continue

            if only_problems and verdict == "ok":
                continue

            record = {
                "invoice_id": inv.id,
                "invoice_number": inv.invoice_number,
                "amount_due": float(inv.amount_due),
                "status": inv.status,
                "customer_id": cust.id,
                "customer_name": cust.ragione_sociale,
                "customer_name_raw": inv.customer_name_raw,
                "customer_piva": cust.partita_iva,
                "customer_piva_raw": inv.customer_piva_raw,
                "match_method": inv.match_method,
                "match_score": inv.match_score,
                "name_score": v["name_score"],
                "verdict": verdict,
                "reasons": [v["message"]],
                "verification": v,
                "reviewed": is_reviewed,
                # La fattura ha una P.IVA valida e il cliente no: si può
                # copiare la P.IVA della fattura sul cliente con un click.
                "can_assign_piva": (
                    validate_piva(inv.customer_piva_raw) is not None
                    and validate_piva(cust.partita_iva) is None
                ),
            }
            results.append(record)

            # I gruppi contengono SOLO i problemi (mai gli ok).
            if is_problem:
                g = groups_map.get(cust.id)
                if g is None:
                    g = {
                        "customer_id": cust.id,
                        "customer_name": cust.ragione_sociale,
                        "agents": agents_of(cust),
                        "customer_piva": cust.partita_iva,
                        "total_invoices": counts_by_customer.get(cust.id, 0),
                        "problem_count": 0,
                        "worst_verdict": "warn",
                        "problems_amount_due": 0.0,
                        "items": [],
                    }
                    groups_map[cust.id] = g
                g["items"].append(record)
                g["problem_count"] += 1
                g["problems_amount_due"] += float(inv.amount_due)
                if verdict == "bad":
                    g["worst_verdict"] = "bad"

        groups = list(groups_map.values())
        for g in groups:
            g["problems_amount_due"] = round(g["problems_amount_due"], 2)
        # Prima i clienti con almeno un critico, poi per numero di problemi.
        groups.sort(
            key=lambda g: (0 if g["worst_verdict"] == "bad" else 1, -g["problem_count"])
        )

        page = results[skip:skip + limit]
        return {
            "counts": counts,
            "total_audited": len(invoices),
            "total_problems": counts["warn"] + counts["bad"],
            "reviewed_count": reviewed_count,
            "skip": skip,
            "limit": limit,
            "items": page,
            "groups": groups,
        }
    finally:
        session.close()
