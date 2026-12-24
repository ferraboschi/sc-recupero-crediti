import React, { useState, useEffect, useCallback, useRef } from 'react'
import { useParams, useNavigate } from 'react-router-dom'
import client from '../api/client'
import AgentBadges from '../components/AgentBadges'
import CustomerMoney from '../components/CustomerMoney'
import OnlinePayments from '../components/OnlinePayments'
import { ReminderEmailHistory } from '../components/ReminderEmailPanel'
import StageBadge, { CHANNEL_LABELS } from '../components/StageBadge'

const ACTION_LABELS = {
  first_contact: 'I Contatto',
  second_contact: 'II Contatto',
  lawyer: 'Avvocato',
  archive: 'Archivia',
  wait: 'Attendi',
  reminder: 'Promemoria pre-scadenza',
  note: 'Nota',
}

// Data locale YYYY-MM-DD (toISOString è UTC: alle 00:30 italiane darebbe ieri).
const toISODateLocal = (d) => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`

// Stato SDI (FatturaPro): si importano solo consegnata / mancata_consegna.
// Etichette di ripiego: il backend manda già sdi_label / state_label (fonte unica, engine/sdi.py).
const SDI_LABELS = { draft: 'Non trasmessa (bozza)', sent: 'Trasmessa, in elaborazione', consegnata: 'Consegnata', mancata_consegna: 'Mancata consegna', scartata: 'Scartata dallo SDI' }
const FP_FIX_LABELS = { renumber: 'Aggiorna il numero (stesso documento)', import: 'Importa', replace: 'Annulla la vecchia e importa il documento nuovo', void: 'Annulla in piattaforma (esce da scaduto, dovuto e recuperato)', mark_paid: 'Segna pagata', reopen: 'Riapri', reactivate: 'Riattiva', update_amount: 'Aggiorna importo' }

// Fattura su cui si può registrare un sollecito (stessa regola del backend,
// is_overdue_unpaid): scaduta, non pagata, non contestata, non in incasso.
const isSollecitabile = (i) => i.status !== 'paid' && i.status !== 'disputed' && (i.days_overdue || 0) > 0 && !i.in_incasso

const STATUS_LABELS = {
  idle: 'Da Gestire',
  first_contact: 'I Contatto',
  second_contact: 'II Contatto',
  lawyer: 'Avvocato',
  archived: 'Archiviato',
  waiting: 'In Attesa',
}

const STATUS_COLORS = {
  idle: 'bg-[rgba(148,163,184,0.15)] text-txt-muted',
  first_contact: 'badge-open',
  second_contact: 'badge-contacted',
  lawyer: 'badge-disputed',
  archived: 'bg-[rgba(148,163,184,0.15)] text-txt-muted',
  waiting: 'badge-promised',
}

const INVOICE_STATUS_COLORS = {
  open: 'badge-open',
  contacted: 'badge-contacted',
  promised: 'badge-promised',
  paid: 'badge-paid',
  disputed: 'badge-disputed',
  escalated: 'badge-escalated',
}

const OUTCOME_LABELS = {
  contacted: 'Contattato',
  promised: 'Promessa Pagamento',
  partial_payment: 'Pagamento Parziale',
  paid: 'Pagato',
  unreachable: 'Irraggiungibile',
  disputed: 'Contestazione',
  no_answer: 'Non Risponde',
}

const OUTCOME_COLORS = {
  contacted: 'bg-accent-blue/15 text-accent-blue',
  promised: 'bg-accent-amber/15 text-accent-amber',
  partial_payment: 'bg-accent-teal/15 text-accent-teal',
  paid: 'bg-accent-green/15 text-accent-green',
  unreachable: 'bg-[rgba(148,163,184,0.15)] text-txt-muted',
  disputed: 'bg-accent-red/15 text-accent-red',
  no_answer: 'bg-accent-amber/15 text-accent-amber',
}

// Semaforo di verifica P.IVA + ragione sociale (dati dall'API, campo
// `verification`). Il verde compare SOLO quando la corrispondenza è
// davvero garantita (P.IVA uguale + ragione sociale coincidente).
const VERIFY_STYLE = {
  verified: { badge: 'bg-accent-green/15 text-accent-green', dot: '✔︎', label: 'Verificato', ring: 'border-accent-green/30 bg-accent-green/5' },
  warning: { badge: 'bg-accent-amber/15 text-accent-amber', dot: '⚠', label: 'Da controllare', ring: 'border-accent-amber/30 bg-accent-amber/5' },
  critical: { badge: 'bg-accent-red/15 text-accent-red', dot: '⛔', label: 'Discordante', ring: 'border-accent-red/30 bg-accent-red/5' },
}

// Stato "verificata a mano": la stessa convenzione muta dell'audit
// (grigio = tolto dalla lavorazione, MAI verde: il verde resta una garanzia).
const REVIEWED_STYLE = { badge: 'bg-[rgba(148,163,184,0.15)] text-txt-muted', dot: '✔︎', label: 'Verificata a mano' }

// Badge cliccabile: apre/chiude il pannello di dettaglio della verifica.
function VerifyBadge({ v, open, onToggle, reviewed }) {
  const base = reviewed ? REVIEWED_STYLE : (VERIFY_STYLE[v?.level] || VERIFY_STYLE.warning)
  // Verde da conferma UMANA (intestazione accettata): resta verde ma con
  // etichetta onesta e distinta dal verde-garanzia da checksum.
  const s = (!reviewed && v?.manual_confirmed)
    ? { ...base, label: 'Confermato a mano' }
    : base
  return (
    <button
      type="button"
      onClick={(e) => { e.stopPropagation(); onToggle() }}
      className={`sc-badge ${s.badge} cursor-pointer hover:brightness-110 whitespace-nowrap`}
      title="Controllo P.IVA e ragione sociale — clicca per il dettaglio"
    >
      {s.dot} {s.label} {open ? '▴' : '▾'}
    </button>
  )
}

// Riga di confronto (valore fattura vs valore cliente) con evidenza.
function VerifyRow({ label, left, right, ok }) {
  const mark = ok === true ? '✔︎' : ok === false ? '✗' : ''
  const color = ok === true ? 'text-accent-green' : ok === false ? 'text-accent-red' : 'text-txt-muted'
  // Mobile (<sm): label sopra, poi fattura|cliente in 2 colonne. sm+: la riga
  // torna a 3 colonne (label | fattura | cliente) grazie a sm:contents sul
  // wrapper interno. Nessuna colonna fissa che sfori il layout stretto.
  return (
    <div className="py-1 text-sm sm:grid sm:grid-cols-[130px_minmax(0,1fr)_minmax(0,1fr)] sm:gap-2 sm:items-start">
      <span className="block mb-0.5 sm:mb-0 sm:pt-0.5 text-xs font-semibold text-txt-label uppercase tracking-wider">{label}</span>
      <div className="grid grid-cols-2 gap-2 sm:contents">
        <span className="min-w-0 text-txt-primary break-words">{left || <span className="text-txt-muted">—</span>}</span>
        <span className="min-w-0 text-txt-primary break-words">
          <span className={`mr-1 ${color}`}>{mark}</span>
          {right || <span className="text-txt-muted">—</span>}
        </span>
      </div>
    </div>
  )
}

// Pannello di dettaglio: messaggio di garanzia/avviso + valori affiancati.
function VerifyDetail({ v }) {
  if (!v) return null
  const s = VERIFY_STYLE[v.level] || VERIFY_STYLE.warning
  return (
    <div className={`rounded-lg border ${s.ring} p-3`}>
      <p className={`text-sm font-medium break-words ${v.level === 'verified' ? 'text-accent-green' : v.level === 'critical' ? 'text-accent-red' : 'text-accent-amber'}`}>
        {v.message}
      </p>
      <div className="mt-2 pt-2 border-t border-dark-border">
        <div className="pb-1 sm:grid sm:grid-cols-[130px_minmax(0,1fr)_minmax(0,1fr)] sm:gap-2">
          <span className="hidden sm:block"></span>
          <div className="grid grid-cols-2 gap-2 sm:contents">
            <span className="text-xs font-semibold text-txt-label uppercase tracking-wider">Sulla fattura</span>
            <span className="text-xs font-semibold text-txt-label uppercase tracking-wider">Sul cliente</span>
          </div>
        </div>
        <VerifyRow
          label="P.IVA"
          left={v.invoice_piva}
          right={v.customer_piva}
          ok={v.piva_match ? true : v.piva_conflict ? false : null}
        />
        <VerifyRow
          label="Ragione soc."
          left={v.invoice_name}
          right={v.customer_name}
          ok={v.name_equivalent ? true : (v.name_score != null && v.name_score < 40) ? false : null}
        />
        {v.name_score != null && (
          <p className="text-xs text-txt-muted mt-1">Somiglianza nomi: {v.name_score}%</p>
        )}
      </div>
    </div>
  )
}

// Nota SULLA FATTURA, modificabile in riga (registro per fattura).
function InvoiceNoteCell({ inv, onSave }) {
  const [editing, setEditing] = useState(false)
  const [value, setValue] = useState(inv.recovery_note || '')
  const [busy, setBusy] = useState(false)
  if (editing) {
    return (
      <div className="flex flex-col gap-1 w-48">
        <textarea value={value} onChange={e => setValue(e.target.value)} rows={3} autoFocus maxLength={2000}
          className="w-full text-xs px-2 py-1 rounded bg-dark-bg border border-dark-border text-txt-primary"
          placeholder="Nota su questa fattura…" />
        <div className="flex gap-1">
          <button disabled={busy} onClick={async () => { setBusy(true); try { await onSave(inv.id, value); setEditing(false) } catch { /* errore già mostrato: l'editor resta aperto col testo */ } finally { setBusy(false) } }} className="sc-btn-primary text-[11px] px-2 py-1">Salva</button>
          <button onClick={() => { setEditing(false); setValue(inv.recovery_note || '') }} className="sc-btn-secondary text-[11px] px-2 py-1">Annulla</button>
        </div>
      </div>
    )
  }
  return (
    <p className={`text-xs cursor-pointer hover:underline w-48 whitespace-pre-wrap ${inv.recovery_note ? 'text-txt-secondary' : 'text-txt-muted italic'}`}
       onClick={() => setEditing(true)} title="Clicca per scrivere o modificare la nota di questa fattura">
      {inv.recovery_note || 'aggiungi nota…'}
    </p>
  )
}

export default function ClientDetail() {
  const { customerId } = useParams()
  const navigate = useNavigate()
  const [data, setData] = useState(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState(null)
  const [actionLoading, setActionLoading] = useState(false)
  const [actionNotes, setActionNotes] = useState('')
  const [showNoteInput, setShowNoteInput] = useState(false)
  const [pdfLoading, setPdfLoading] = useState(false)
  const [selectedInvoices, setSelectedInvoices] = useState(new Set())
  const [phoneEdit, setPhoneEdit] = useState(null)
  const [showAllInvoices, setShowAllInvoices] = useState(false)
  const [openVerify, setOpenVerify] = useState(() => new Set())
  // Registro per fattura: storia apribile per riga; canale appena copiato; form assegno nella barra
  const [openHistory, setOpenHistory] = useState(() => new Set())
  const [copiedChannel, setCopiedChannel] = useState(null)
  const [assegnoBar, setAssegnoBar] = useState(null)
  // Fatture NON scadute: selezione propria, form del promemoria pre-scadenza
  const [selectedUpcoming, setSelectedUpcoming] = useState(new Set())
  const [reminderForm, setReminderForm] = useState(null)
  const [copiedUpcoming, setCopiedUpcoming] = useState(false)
  const [reminderSaving, setReminderSaving] = useState(false)
  // Verifica allineamento con FatturaPro (per questo cliente)
  const [fpVerify, setFpVerify] = useState(null)
  const [fpVerifyLoading, setFpVerifyLoading] = useState(false)
  const [fpFixSel, setFpFixSel] = useState(() => new Set())
  const [fpApplying, setFpApplying] = useState(false)
  const [fpApplied, setFpApplied] = useState(null)
  const [invoiceSortBy, setInvoiceSortBy] = useState('due_date')
  const [invoiceSortOrder, setInvoiceSortOrder] = useState('asc')
  const [neighbors, setNeighbors] = useState({ prev_id: null, next_id: null, position: null, total: null })
  const [completingAction, setCompletingAction] = useState(null)
  const [editingDateActionId, setEditingDateActionId] = useState(null)
  const [editingDateValue, setEditingDateValue] = useState('')
  const [promemoria, setPromemoria] = useState(false)
  const [showDatePicker, setShowDatePicker] = useState(false)
  const [pendingActionType, setPendingActionType] = useState(null)
  const [scheduledDate, setScheduledDate] = useState('')
  // Registrazione automatica del sollecito dopo Copia/WhatsApp
  const [sollecitoToast, setSollecitoToast] = useState(null)
  const [sollecitoError, setSollecitoError] = useState(null)

  // LINK DI PAGAMENTO (Revolut): uno per ogni sollecito. Si prepara da solo
  // quando si scelgono le fatture, così al click su Email / WhatsApp è già
  // pronto; dopo la registrazione il prossimo è nuovo. Se non arriva entro
  // 9 secondi il testo parte comunque, con il solo IBAN.
  const [payLinkState, setPayLinkState] = useState(null)
  const [linkRound, setLinkRound] = useState(0)
  const linkKey = (data?.invoices?.items || [])
    .filter(i => selectedInvoices.has(i.id) && isSollecitabile(i))
    .map(i => i.id).sort((a, b) => a - b).join(',')
  const wantsLink = !!data?.payment_links && !data?.excluded && linkKey !== ''
  useEffect(() => {
    if (!wantsLink) return undefined
    let stale = false            // la risposta di una selezione precedente non conta
    const arrive = (l) => !stale && setPayLinkState(old => (old?.key === linkKey && old.round === linkRound && old.url ? old : { ...l, key: linkKey, round: linkRound }))
    const ask = setTimeout(() => {
      client.post('/payments/links', { customer_id: Number(customerId), invoice_ids: linkKey.split(',').map(Number), channel: 'whatsapp' }, { timeout: 15000 })
        .then(r => arrive({ url: r.data.url, code: r.data.code }), () => arrive({}))
    }, 350)
    const giveUp = setTimeout(() => arrive({}), 9000)
    return () => { stale = true; clearTimeout(ask); clearTimeout(giveUp) }
  }, [wantsLink, linkKey, customerId, linkRound])
  const payLink = wantsLink && payLinkState?.key === linkKey && payLinkState.round === linkRound ? payLinkState : null
  const linkPending = wantsLink && !payLink
  // Fatture in quarantena suggerite a questo cliente ("In attesa di conferma")
  const [suggestionActingId, setSuggestionActingId] = useState(null)
  const [suggestionError, setSuggestionError] = useState(null)
  // Audit abbinamenti del cliente aperto (azionabile): esito verify per-fattura
  const [auditData, setAuditData] = useState(null)
  const [auditLoading, setAuditLoading] = useState(true)
  const [auditError, setAuditError] = useState(null)
  const [auditActingId, setAuditActingId] = useState(null)
  const [includeReviewedAudit, setIncludeReviewedAudit] = useState(false)
  // Verifiche manuali sul semaforo per-riga (audit_reviewed_at via
  // mark-reviewed). Seminato da /customers/{id} (campo `reviewed` per
  // fattura), così lo stato sopravvive all'hard-reload.
  const [reviewedRows, setReviewedRows] = useState(() => new Set())
  const [rowReviewActingId, setRowReviewActingId] = useState(null)
  // Menu guidato "Risolvi" sulle righe discordanti dell'audit: 3 vie.
  // ① picker riassegnazione (ricerca fuzzy /customers/suggest)
  const [resolveReassignId, setResolveReassignId] = useState(null)
  const [resolveQuery, setResolveQuery] = useState('')
  const [resolveResults, setResolveResults] = useState([])
  const [resolveSearching, setResolveSearching] = useState(false)
  // ② anteprima d'impatto del rinomino (assign-name-to-customer senza confirm)
  const [renamePreview, setRenamePreview] = useState(null)
  const [renameLoadingId, setRenameLoadingId] = useState(null)

  // Spinner SOLO al primo caricamento della scheda: rifare fetch dopo
  // un'azione in riga (nota, sollecito) non deve smontare la pagina e
  // riportare in cima (layout shift vietato).
  const hasDataRef = useRef(false)
  useEffect(() => { hasDataRef.current = false; setFpVerify(null); setFpFixSel(new Set()); setFpApplied(null) }, [customerId])
  const fetchData = useCallback(async () => {
    try {
      if (!hasDataRef.current) setLoading(true)
      const response = await client.get(`/customers/${customerId}`)
      // Scheda fusa in un'altra (duplicato deduplicato): reindirizza alla
      // sopravvissuta invece di mostrare un profilo vuoto (link/bookmark vecchi).
      if (response.data.merged_into) {
        navigate(`/customers/${response.data.merged_into}`, { replace: true })
        return
      }
      setData(response.data)
      hasDataRef.current = true
      setSelectedUpcoming(new Set())
      setReminderForm(null)
      const items = response.data.invoices?.items || []
      const overdueIds = items
        .filter(inv => inv.days_overdue > 0 && inv.status !== 'paid' && inv.status !== 'disputed' && !inv.in_incasso && !inv.suspect_bounce)
        .map(inv => inv.id)
      setSelectedInvoices(new Set(overdueIds))
      // Semina le "verificate a mano" dal backend: senza, un hard-reload
      // farebbe ricomparire il ⚠ su fatture già controllate dall'operatore.
      setReviewedRows(new Set(items.filter(inv => inv.reviewed).map(inv => inv.id)))
    } catch (err) {
      setError('Errore nel caricamento del cliente')
      console.error(err)
    } finally {
      setLoading(false)
    }
  }, [customerId, navigate])

  const fetchNeighbors = useCallback(async () => {
    try {
      const response = await client.get(`/customers/${customerId}/neighbors`)
      setNeighbors(response.data)
    } catch (err) {
      console.error('Error fetching neighbors:', err)
    }
  }, [customerId])

  // Audit abbinamenti del cliente aperto: scoped alle SUE fatture (nessuna
  // scansione globale). Il client axios ritenta da solo i cold-start 502/503.
  const fetchAudit = useCallback(async () => {
    try {
      setAuditLoading(true)
      setAuditError(null)
      const res = await client.get(`/customers/${customerId}/audit`, {
        params: { include_reviewed: includeReviewedAudit },
      })
      setAuditData(res.data)
      // Semina lo stato "verificata a mano" del semaforo per-riga con ciò
      // che l'audit sa (le già verificate compaiono con include_reviewed).
      const seededIds = (res.data.items || []).filter(i => i.reviewed).map(i => i.invoice_id)
      if (seededIds.length > 0) {
        setReviewedRows(prev => {
          const next = new Set(prev)
          seededIds.forEach(id => next.add(id))
          return next
        })
      }
    } catch (err) {
      console.error('Error fetching audit:', err)
      setAuditError('Impossibile eseguire l\'audit degli abbinamenti')
    } finally {
      setAuditLoading(false)
    }
  }, [customerId, includeReviewedAudit])

  useEffect(() => {
    fetchData()
    fetchNeighbors()
  }, [fetchData, fetchNeighbors])

  // Cambiando cliente lo stato locale delle verifiche manuali riparte pulito.
  useEffect(() => {
    setReviewedRows(new Set())
    setResolveReassignId(null)
    setResolveQuery('')
    setResolveResults([])
    setRenamePreview(null)
  }, [customerId])

  // Picker "È di un altro cliente": ricerca approssimata debounced sugli
  // stessi suggerimenti fuzzy della lista Clienti (/customers/suggest).
  useEffect(() => {
    if (resolveReassignId == null) return undefined
    const q = resolveQuery.trim()
    if (q.length < 2) {
      setResolveResults([])
      return undefined
    }
    let cancelled = false
    setResolveSearching(true)
    const t = setTimeout(async () => {
      try {
        const res = await client.get('/customers/suggest', { params: { q, limit: 6 } })
        if (!cancelled) setResolveResults(res.data.items || [])
      } catch {
        if (!cancelled) setResolveResults([])
      } finally {
        if (!cancelled) setResolveSearching(false)
      }
    }, 300)
    return () => { cancelled = true; clearTimeout(t) }
  }, [resolveQuery, resolveReassignId])

  useEffect(() => {
    fetchAudit()
  }, [fetchAudit])

  // Azioni dell'audit: gli endpoint sono quelli ESISTENTI di positions.py.
  // Dopo ogni azione si ricaricano scheda + audit (unlink cambia totali).
  const runAuditAction = async (invoiceId, request) => {
    try {
      setAuditActingId(invoiceId)
      setAuditError(null)
      await request()
      await Promise.all([fetchData(), fetchAudit()])
    } catch (err) {
      console.error('Audit action error:', err)
      setAuditError(err.response?.data?.detail || 'Errore durante l\'operazione')
    } finally {
      setAuditActingId(null)
    }
  }

  const handleAuditUnlink = (item) => {
    if (!window.confirm(
      `Scollegare la fattura ${item.invoice_number} da "${data?.ragione_sociale}"?\n\n`
      + 'La fattura tornerà senza cliente e non sarà più riabbinata in automatico.'
    )) return
    runAuditAction(item.invoice_id, () => client.post(`/positions/${item.invoice_id}/unlink`))
  }

  const handleAuditAssignPiva = (item) => {
    const piva = item.verification?.invoice_piva
    if (!window.confirm(
      `Assegnare la P.IVA ${piva} (dalla fattura ${item.invoice_number}) al cliente "${data?.ragione_sociale}"?\n\n`
      + 'Serve quando la fattura ha una P.IVA valida ma il cliente non ne ha una: '
      + 'i prossimi abbinamenti diventeranno garantiti per P.IVA.'
    )) return
    runAuditAction(item.invoice_id, () => client.post(`/positions/${item.invoice_id}/assign-piva-to-customer`))
  }

  const handleAuditToggleReviewed = (item) => {
    const path = item.reviewed ? 'unmark-reviewed' : 'mark-reviewed'
    runAuditAction(item.invoice_id, async () => {
      await client.post(`/positions/${item.invoice_id}/${path}`)
      // Tiene allineato anche il semaforo per-riga della tabella fatture.
      setReviewedRows(prev => {
        const next = new Set(prev)
        if (item.reviewed) next.delete(item.invoice_id)
        else next.add(item.invoice_id)
        return next
      })
    })
  }

  // ── BONIFICA DUREVOLE dell'anagrafica ──────────────────────────────

  // TIER 1 — "Completa anagrafica" a livello CLIENTE: la bonifica PIÙ FORTE
  // (verde vero, checksum). Copia la P.IVA valida — condivisa da tutte le
  // fatture problematiche — sul cliente che ne è privo. Un click e tutte le
  // fatture con quella P.IVA, presenti e future, diventano verificate.
  const handleBonificaPiva = () => {
    const b = auditData?.bonifica_piva
    if (!b) return
    if (!window.confirm(
      `Completa anagrafica di "${data?.ragione_sociale}": assegnare la P.IVA ${b.piva}?\n\n`
      + `È presente su ${b.invoice_count} fattur${b.invoice_count === 1 ? 'a' : 'e'} ma manca sul cliente. `
      + 'Assegni l\'identità al cliente: da ora QUALSIASI fattura, anche FUTURA, con quella '
      + 'P.IVA si aggancia da sola a questo cliente e risulta verificata.\n\n'
      + 'La certezza è la somiglianza del NOME, non una verifica della P.IVA: se la P.IVA '
      + 'fosse un refuso, il verde comparirebbe comunque. Reversibile con "Rimuovi P.IVA".'
    )) return
    runAuditAction(b.invoice_id, () => client.post(`/positions/${b.invoice_id}/assign-piva-to-customer`))
  }

  // TIER 2 — "Conferma identità": intestazione accettata (durevole). Per i
  // casi senza P.IVA da assegnare (fattura intestata alla persona, grafie
  // diverse senza P.IVA). Registra la grafia della fattura come tratto
  // d'identità del cliente: vale per TUTTE le fatture con quella intestazione,
  // anche future — a differenza di "Segna verificato" (una tantum, per-riga).
  const handleConfirmIdentity = (item) => {
    const raw = item.verification?.invoice_name || item.invoice_number
    if (!window.confirm(
      `Confermare che l'intestazione "${raw}" appartiene a "${data?.ragione_sociale}"?\n\n`
      + 'Vale per tutte le fatture con questa intestazione — presenti e future — che diventeranno verificate. '
      + 'È una conferma manuale, reversibile dalla sezione "Intestazioni accettate".'
    )) return
    runAuditAction(item.invoice_id, () =>
      client.post(`/customers/${customerId}/accepted-names`, { invoice_id: item.invoice_id })
    )
  }

  // Rimozione di un'intestazione accettata (reversibilità): le fatture con
  // quella grafia tornano al loro esito naturale.
  const handleRemoveAcceptedName = async (entry) => {
    if (!window.confirm(
      `Rimuovere l'intestazione accettata "${entry.note || entry.name_normalized}"?\n\n`
      + 'Le fatture con questa intestazione torneranno "da controllare".'
    )) return
    try {
      await client.delete(`/customers/${customerId}/accepted-names/${entry.id}`)
      await Promise.all([fetchData(), fetchAudit()])
    } catch (err) {
      console.error('Errore rimozione intestazione accettata:', err)
      alert(err.response?.data?.detail || 'Errore durante la rimozione dell\'intestazione')
    }
  }

  // ── Menu guidato "Risolvi" (riga discordante) ──────────────────────

  // ① "È di un altro cliente": apre il picker inline, pre-compilato col
  // destinatario della fattura — nel caso tipico (BASARA su COLONIALE) la
  // prima ricerca è già quella giusta.
  const handleResolveOpenReassign = (item) => {
    setRenamePreview(null)
    if (resolveReassignId === item.invoice_id) {
      setResolveReassignId(null)
      setResolveQuery('')
      setResolveResults([])
      return
    }
    setResolveReassignId(item.invoice_id)
    setResolveQuery(item.verification?.invoice_name || '')
    setResolveResults([])
  }

  const handleResolveReassign = (item, target) => {
    if (!window.confirm(
      `Riassegnare la fattura ${item.invoice_number} da "${data?.ragione_sociale}" `
      + `a "${target.ragione_sociale}"?\n\n`
      + 'La fattura passa al nuovo cliente con abbinamento manuale.'
    )) return
    runAuditAction(item.invoice_id, async () => {
      await client.put(`/positions/${item.invoice_id}/reassign`, null, {
        params: { new_customer_id: target.id },
      })
      setResolveReassignId(null)
      setResolveQuery('')
      setResolveResults([])
    })
  }

  // ② "Il profilo ha il nome vecchio": prima chiamata SENZA confirm =
  // anteprima d'impatto (quante altre fatture diventerebbero discordanti),
  // il pannello con Conferma/Annulla è la conferma esplicita.
  const handleResolveRenamePreview = async (item) => {
    setResolveReassignId(null)
    setResolveQuery('')
    setResolveResults([])
    if (renamePreview?.invoiceId === item.invoice_id) {
      setRenamePreview(null)
      return
    }
    try {
      setRenameLoadingId(item.invoice_id)
      setAuditError(null)
      const res = await client.post(`/positions/${item.invoice_id}/assign-name-to-customer`)
      if (res.data.already_aligned) {
        setAuditError('Il nome del cliente è già identico a quello sulla fattura: niente da rinominare.')
        return
      }
      setRenamePreview({ invoiceId: item.invoice_id, ...res.data })
    } catch (err) {
      console.error('Rename preview error:', err)
      setAuditError(err.response?.data?.detail || 'Errore durante l\'anteprima del rinomino')
    } finally {
      setRenameLoadingId(null)
    }
  }

  const handleResolveRenameConfirm = (item) => {
    runAuditAction(item.invoice_id, async () => {
      await client.post(`/positions/${item.invoice_id}/assign-name-to-customer`, null, {
        // expected_customer_id = il cliente VISTO in anteprima: se un
        // reassign concorrente ha spostato la fattura, il backend fa 409
        // invece di rinominare (e lockare) la vittima sbagliata.
        params: { confirm: true, expected_customer_id: renamePreview?.customer_id },
      })
      setRenamePreview(null)
    })
  }

  // Sblocco amministrativo del nome (via di ritorno da un rinomino
  // sbagliato): rimosso il lock, il sync Shopify torna a governare la
  // ragione sociale dal giro successivo.
  const handleUnlockName = async () => {
    if (!window.confirm(
      `Sbloccare il nome "${data?.ragione_sociale}"?\n\n`
      + 'Il sync Shopify tornerà a governare la ragione sociale dal prossimo '
      + 'giro: serve per rimediare a un rinomino sbagliato.'
    )) return
    try {
      await client.post(`/customers/${customerId}/unlock-name`)
      await fetchData()
    } catch (err) {
      console.error('Errore sblocco nome:', err)
      alert(err.response?.data?.detail || 'Errore durante lo sblocco del nome')
    }
  }

  // "Segna verificato" dal pannello del semaforo per-riga: stesso endpoint
  // dell'audit (mark-reviewed). Dopo l'azione si ricarica l'audit, così i
  // conteggi ("N da sistemare", "già verificate") restano coerenti.
  const handleRowToggleReviewed = async (inv) => {
    const isReviewed = reviewedRows.has(inv.id)
    const path = isReviewed ? 'unmark-reviewed' : 'mark-reviewed'
    try {
      setRowReviewActingId(inv.id)
      await client.post(`/positions/${inv.id}/${path}`)
      setReviewedRows(prev => {
        const next = new Set(prev)
        if (isReviewed) next.delete(inv.id)
        else next.add(inv.id)
        return next
      })
      await fetchAudit()
    } catch (err) {
      console.error('Errore verifica manuale:', err)
      alert(err.response?.data?.detail || 'Errore durante la registrazione della verifica manuale')
    } finally {
      setRowReviewActingId(null)
    }
  }

  const formatCurrency = (value) =>
    new Intl.NumberFormat('it-IT', { style: 'currency', currency: 'EUR' }).format(value)

  const formatDate = (dateStr) => {
    if (!dateStr) return '-'
    const d = dateStr.length === 10 ? new Date(dateStr + 'T00:00:00') : new Date(dateStr)
    return d.toLocaleDateString('it-IT')
  }

  const handleAction = async (actionType) => {
    // For contact/lawyer actions, show date picker first
    if (['first_contact', 'second_contact', 'lawyer'].includes(actionType) && !showDatePicker) {
      setPendingActionType(actionType)
      // Default date based on action type
      const defaults = { first_contact: 7, second_contact: 14, lawyer: 30 }
      const d = new Date()
      d.setDate(d.getDate() + (defaults[actionType] || 7))
      setScheduledDate(toISODateLocal(d))
      setShowDatePicker(true)
      return
    }

    setActionLoading(true)
    try {
      await client.post(`/recovery/customers/${customerId}/actions`, {
        action_type: actionType,
        scheduled_date: scheduledDate || null,
        notes: actionNotes || null,
      })
      setActionNotes('')
      setShowNoteInput(false)
      setShowDatePicker(false)
      setPendingActionType(null)
      setScheduledDate('')
      await fetchData()
    } catch (err) {
      console.error('Error creating action:', err)
      // Il backend spiega il perché (es. contatto già pianificato,
      // sollecito già registrato oggi): mostrarlo, non un errore generico.
      alert(err.response?.data?.detail || 'Errore nella creazione dell\'azione')
    } finally {
      setActionLoading(false)
    }
  }

  const handleCompleteAction = async (actionId, outcome) => {
    try {
      await client.put(`/recovery/customers/${customerId}/actions/${actionId}/complete`, null, {
        params: { outcome: outcome || undefined },
      })
      setCompletingAction(null)
      await fetchData()
    } catch (err) {
      console.error('Error completing action:', err)
      alert('Errore nel completamento dell\'azione')
    }
  }

  const handleRescheduleAction = async (actionId, newDate) => {
    try {
      await client.patch(`/recovery/customers/${customerId}/actions/${actionId}/reschedule`, null, {
        params: { new_date: newDate },
      })
      setEditingDateActionId(null)
      setEditingDateValue('')
      await fetchData()
    } catch (err) {
      console.error('Error rescheduling action:', err)
      alert('Errore nell\'aggiornamento della data')
    }
  }

  const handleDownloadInvoicesZip = async () => {
    if (selectedInvoices.size === 0) return
    setPdfLoading(true)
    try {
      const ids = Array.from(selectedInvoices).join(',')
      const response = await client.get(`/recovery/customers/${customerId}/invoices-zip`, {
        responseType: 'blob',
        params: { invoice_ids: ids },
      })
      const url = window.URL.createObjectURL(new Blob([response.data]))
      const link = document.createElement('a')
      link.href = url
      link.setAttribute('download', `fatture_${data?.ragione_sociale?.replace(/\s/g, '_')}.zip`)
      document.body.appendChild(link)
      link.click()
      link.remove()
      window.URL.revokeObjectURL(url)
    } catch (err) {
      console.error('Error downloading invoices ZIP:', err)
      alert('Errore nello scaricamento delle fatture')
    } finally {
      setPdfLoading(false)
    }
  }

  const handleDownloadPromemoria = async () => {
    if (selectedInvoices.size === 0) return
    setPromemoria(true)
    try {
      const ids = Array.from(selectedInvoices).join(',')
      const response = await client.get(`/recovery/customers/${customerId}/pdf-selected`, {
        responseType: 'blob',
        params: { invoice_ids: ids },
      })
      const url = window.URL.createObjectURL(new Blob([response.data]))
      const link = document.createElement('a')
      link.href = url
      link.setAttribute('download', `promemoria_${data?.ragione_sociale?.replace(/\s/g, '_')}.pdf`)
      document.body.appendChild(link)
      link.click()
      link.remove()
      window.URL.revokeObjectURL(url)
    } catch (err) {
      console.error('Error downloading promemoria:', err)
      alert('Errore nella generazione del promemoria')
    } finally {
      setPromemoria(false)
    }
  }


  const handlePhoneUpdate = async () => {
    if (!phoneEdit && phoneEdit !== '') return
    try {
      await client.put(`/customers/${customerId}/phone`, null, {
        params: { phone: phoneEdit },
      })
      await fetchData()
      setPhoneEdit(null)
    } catch (err) {
      console.error('Error updating phone:', err)
    }
  }

  const toggleInvoiceSelection = (id) => {
    setSelectedInvoices(prev => {
      const next = new Set(prev)
      if (next.has(id)) next.delete(id)
      else next.add(id)
      return next
    })
  }

  const toggleVerify = (id) => {
    setOpenVerify(prev => {
      const next = new Set(prev)
      if (next.has(id)) next.delete(id)
      else next.add(id)
      return next
    })
  }

  const selectAllOverdue = () => {
    if (!data?.invoices?.items) return
    const overdueIds = data.invoices.items
      .filter(inv => inv.days_overdue > 0 && inv.status !== 'paid' && inv.status !== 'disputed' && !inv.in_incasso && !inv.suspect_bounce)
      .map(inv => inv.id)
    setSelectedInvoices(new Set(overdueIds))
  }

  // Il SOGGETTO è la FATTURA. Nessun messaggio confezionato: Email / WhatsApp
  // copiano SOLO i dati tecnici delle fatture selezionate (numero, emissione,
  // scadenza, importo, totale, coordinate) — il testo lo scrive l'operatore.
  // Il click registra il CANALE sulle fatture (memoria di come si è sollecitato).
  const buildInvoiceData = (invs, payUrl = null) => {
    const selected = invs || []
    if (!data || selected.length === 0) return ''
    const eur = (v) => new Intl.NumberFormat('it-IT', { style: 'currency', currency: 'EUR' }).format(v || 0)
    const dd = (v) => v ? new Date(v + 'T00:00:00').toLocaleDateString('it-IT') : '—'
    const lines = selected.map(inv => {
      const orderRef = inv.shopify_order_number ? ` [Ordine ${inv.shopify_order_number}]` : ''
      // La scadenza si cita SOLO se reale: una stimata scritta al cliente
      // come vera è già stata fonte di contestazioni (regola di sempre).
      const scad = inv.due_date_source === 'real' && inv.due_date ? ` — scadenza ${dd(inv.due_date)}` : ''
      return `Fattura ${inv.invoice_number}${orderRef} — emessa il ${dd(inv.issue_date)}${scad} — importo ${eur(inv.amount_due)}`
    })
    const total = selected.reduce((sum, inv) => sum + (inv.amount_due || 0), 0)
    // Senza link il testo resta ESATTAMENTE quello di sempre.
    if (!payUrl) return `${lines.join('\n')}\nTotale: ${eur(total)}\nIBAN: IT44N0200801671000105175151 — Intestatario: Sake Company srl`
    return `${lines.join('\n')}\nTotale: ${eur(total)}\n\nPotete pagare online, con la vostra banca o con carta, qui:\n${payUrl}\n\nOppure con bonifico: IBAN IT44N0200801671000105175151, intestato a Sake Company srl`
  }
  const updateInvoiceNote = async (invoiceId, note) => {
    try {
      await client.put(`/positions/${invoiceId}/note`, { note })
      await fetchData()
    } catch (err) {
      alert(err.response?.data?.detail || 'Errore nel salvataggio della nota')
      throw err
    }
  }
  const toggleHistory = (id) => setOpenHistory(prev => { const n = new Set(prev); if (n.has(id)) n.delete(id); else n.add(id); return n })

  // VERIFICA CON FATTURAPRO: confronta numeri, importi, saldi e stato SDI delle
  // fatture di QUESTO cliente con i documenti che FatturaPro gli intesta.
  // Solo lettura; le correzioni le sceglie l'operatore e si applicano a parte.
  // La chiamata fa login + ricerca su FatturaPro (scraping): timeout lungo e
  // NESSUN retry automatico (ogni retry rifarebbe il login).
  const runFpVerify = async ({ keepApplied = false } = {}) => {
    setFpVerifyLoading(true)
    if (!keepApplied) setFpApplied(null)
    try {
      const res = await client.post(`/customers/${customerId}/verify-fatturapro`, null, { timeout: 180000, noRetry: true })
      setFpVerify(res.data)
      // Pre-selezionate SOLO le correzioni non distruttive (importa, aggiorna
      // importo); annulla / segna pagata / riapri / riattiva le spunta l'operatore.
      setFpFixSel(new Set((res.data.rows || []).filter(r => r.fix && r.fix_safe).map(r => r.key)))
    } catch (err) {
      alert(err.response?.data?.detail || 'Verifica con FatturaPro non riuscita')
    } finally {
      setFpVerifyLoading(false)
    }
  }
  const applyFpFixes = async () => {
    if (!fpVerify || fpApplying) return
    const fixes = (fpVerify.rows || []).filter(r => r.fix && fpFixSel.has(r.key)).map(r => ({ invoice_number: r.invoice_number, fix: r.fix, key: r.key }))
    if (fixes.length === 0) return
    if (!window.confirm(`Applicare ${fixes.length} correzion${fixes.length === 1 ? 'e' : 'i'} alle fatture di questo cliente?\n\nOgni correzione viene ricontrollata su FatturaPro al momento; le fatture annullate restano nell'archivio ma escono da scaduto e dovuto.`)) return
    setFpApplying(true)
    try {
      const res = await client.post(`/customers/${customerId}/verify-fatturapro/apply`, { fixes }, { timeout: 180000, noRetry: true })
      setFpApplied(res.data)
      await fetchData()
      await runFpVerify({ keepApplied: true })
    } catch (err) {
      alert(err.response?.data?.detail || 'Errore nell\'applicare le correzioni')
    } finally {
      setFpApplying(false)
    }
  }

  // PROMEMORIA PRE-SCADENZA (fatture non ancora scadute): un todo che scatta
  // prima del termine, fuori dalla pratica. Le fatture citate viaggiano con
  // l'azione (invoice_ids) così la riga mostra il suo promemoria.
  const toggleUpcoming = (id) => setSelectedUpcoming(prev => { const n = new Set(prev); if (n.has(id)) n.delete(id); else n.add(id); return n })
  const openReminderForm = (invs) => {
    const firstDue = invs.map(i => i.due_date).filter(Boolean).sort()[0]
    const d = firstDue ? new Date(firstDue + 'T00:00:00') : new Date()
    d.setDate(d.getDate() - 3)
    const today = new Date(); today.setHours(0, 0, 0, 0)
    const def = d < today ? today : d
    setReminderForm({ date: toISODateLocal(def), note: '' })
  }
  const setReminder = async (invs) => {
    if (reminderSaving) return
    setReminderSaving(true)
    try {
      await client.post(`/recovery/customers/${customerId}/actions`, {
        action_type: 'reminder',
        scheduled_date: reminderForm.date || null,
        notes: reminderForm.note || null,
        invoice_ids: invs.map(i => i.id),
      })
      await fetchData()
    } catch (err) {
      alert(err.response?.data?.detail || 'Errore nella creazione del promemoria')
    } finally {
      setReminderSaving(false)
    }
  }
  const copyUpcomingData = async (invs) => {
    const ok = await copyText(buildInvoiceData(invs))
    if (!ok) { alert('Copia negli appunti non riuscita. Riprova.'); return }
    setCopiedUpcoming(true)
    setTimeout(() => setCopiedUpcoming(false), 2000)
  }

  // La sessione JWT dura 24h: se è scaduta, la registrazione del sollecito
  // fallirebbe DOPO l'invio del messaggio. Meglio bloccarsi prima di copiare.
  const isTokenExpired = () => {
    const exp = localStorage.getItem('sc_token_expires')
    if (!exp) return false
    return new Date(exp) <= new Date()
  }

  const registerSollecito = async (channel, explicitIds = null, linkCode = null) => {
    // Cliente escluso: il copy resta possibile ma non è un sollecito — detto.
    if (data?.excluded) {
      setSollecitoToast({ registered: false, channel, message: 'Cliente escluso dal recupero crediti: nessun sollecito registrato.' })
      return
    }
    // Si registra il sollecito SOLO per il gruppo del messaggio copiato
    // (al retry si usano le fatture del messaggio USCITO, non la selezione attuale)
    const invoiceIds = explicitIds || []
    try {
      const res = await client.post(`/recovery/customers/${customerId}/solleciti`, {
        invoice_ids: invoiceIds,
        channel,
        // Il codice del link uscito nel testo: da qui in poi «mandato». Un
        // server che non conosce ancora i link ignora il campo.
        ...(linkCode ? { payment_link: linkCode } : {}),
      })
      setLinkRound(x => x + 1)
      setSollecitoError(null)
      setSollecitoToast({ ...res.data, channel })
      if (res.data.registered) {
        await fetchData()
      }
      setTimeout(() => setSollecitoToast(current => (current === res.data ? null : current)), 15000)
    } catch (err) {
      console.error('Errore registrazione sollecito:', err)
      // Il messaggio è GIÀ partito: l'errore di registrazione non può
      // essere silenzioso, altrimenti numerazione e tono si corrompono.
      setSollecitoError({ channel, invoiceIds, linkCode, detail: err.response?.data?.detail })
    }
  }

  // ── Assegno in mano (decisioni owner): stato PER-FATTURA scritto solo qui.
  const registerAssegno = async (ids, expected, note) => {
    try {
      for (const id of ids) {
        await client.post(`/positions/${id}/assegno`, { expected_date: expected || null, note: note || null })
      }
    } catch (err) {
      alert(err.response?.data?.detail || 'Errore nella registrazione dell\'assegno')
    } finally {
      await fetchData()  // anche a metà: lo stato reale, non quello immaginato
    }
  }
  // Insoluto / annulla su PIÙ fatture: una conferma sola, refresh garantito
  const markInsolutoMany = async (invs) => {
    const list = invs
    if (!list.length) return
    if (!window.confirm(
      `ASSEGNO INSOLUTO su ${list.length} fattur${list.length === 1 ? 'a' : 'e'} (${list.map(i => i.invoice_number).join(', ')})?\n\n`
      + 'Le fatture tornano SUBITO scadute e lavorabili, la pratica si riapre con lo storico dei solleciti '
      + '(salvo pratica archiviata: resta archiviata, con l\'allarme) e il recuperato viene stornato.'
    )) return
    try {
      for (const i of list) await client.post(`/positions/${i.id}/assegno/insoluto`, {})
    } catch (err) {
      alert(err.response?.data?.detail || 'Errore nella registrazione dell\'insoluto')
    } finally {
      await fetchData()
    }
  }
  const cancelAssegnoMany = async (invs) => {
    const list = invs
    if (!list.length) return
    const suspect = list.every(i => i.suspect_bounce)
    if (!window.confirm(suspect
      ? `Confermi che la riapertura su FatturaPro di ${list.map(i => i.invoice_number).join(', ')} NON è un assegno insoluto?\n\nIl sospetto viene rimosso; le fatture restano semplicemente scadute.`
      : `Annullare la registrazione dell'assegno su ${list.map(i => i.invoice_number).join(', ')}?\n\nSolo se registrata per errore: le fatture tornano scadute senza allarme.`)) return
    try {
      for (const i of list) await client.delete(`/positions/${i.id}/assegno`)
    } catch (err) {
      alert(err.response?.data?.detail || 'Errore nell\'annullamento')
    } finally {
      await fetchData()
    }
  }
  const handoverGroup = async (ids, invs = []) => {
    const immature = invs.filter(i => (i.sollecito_count || 0) < 2).map(i => i.invoice_number)
    if (!window.confirm(`Consegnare ${ids.length} fattur${ids.length === 1 ? 'a' : 'e'} all'avvocato?\n\n`
      + (immature.length ? `ATTENZIONE: ${immature.join(', ')} ${immature.length === 1 ? 'ha' : 'hanno'} meno di 2 solleciti.\n` : '')
      + 'Le altre restano in sollecito. Assicurati di aver scaricato il dossier dalla sezione Avvocato.')) return
    try {
      await client.post(`/avvocato/customers/${customerId}/handover`, { invoice_ids: ids })
      await fetchData()
    } catch (err) {
      alert(err.response?.data?.detail || 'Errore nella consegna all\'avvocato')
    }
  }
  const handleUndoSollecito = async (actionId) => {
    try {
      await client.delete(`/recovery/customers/${customerId}/solleciti/${actionId}`)
      setSollecitoToast(null)
      await fetchData()
    } catch (err) {
      console.error('Errore annullamento sollecito:', err)
      alert(err.response?.data?.detail || 'Errore nell\'annullamento del sollecito')
    }
  }

  const copyText = async (text) => {
    try {
      await navigator.clipboard.writeText(text)
      return true
    } catch {
      const textarea = document.createElement('textarea')
      textarea.value = text
      textarea.setAttribute('readonly', '')
      textarea.style.position = 'fixed'
      textarea.style.opacity = '0'
      document.body.appendChild(textarea)
      textarea.select()
      let ok = false
      try { ok = document.execCommand('copy') } catch { ok = false }
      document.body.removeChild(textarea)
      return ok
    }
  }
  // Email / WhatsApp: copia i dati e registra il canale. Telefono: registra
  // soltanto. Stesso giorno, stesse fatture → un solo sollecito, vince
  // l'ultimo click (canale aggiornato dal backend).
  const registerChannel = async (channel) => {
    // Stesso ordine della tabella (come la vede l'operatore) e SOLO le
    // fatture sollecitabili: il backend rifiuta le altre, e a quel punto i
    // dati sarebbero già copiati.
    const invs = visibleInvoices.filter(i => selectedInvoices.has(i.id) && isSollecitabile(i))
    if (invs.length === 0) {
      alert('Nessuna fattura sollecitabile nella selezione: servono fatture scadute, non pagate, non contestate e non in incasso.')
      return
    }
    if (isTokenExpired()) {
      alert('Sessione scaduta: effettua di nuovo il login prima di continuare (il sollecito non verrebbe registrato).')
      window.location.reload()
      return
    }
    let linkCode = null
    if (channel !== 'phone') {
      if (linkPending) return          // il link sta arrivando: i pulsanti aspettano (al massimo 9 secondi)
      // Il link vale solo per le fatture per cui è stato chiesto.
      const sameInvoices = invs.map(i => i.id).sort((a, b) => a - b).join(',') === linkKey
      const payUrl = sameInvoices && payLink?.url ? payLink.url : null
      linkCode = payUrl ? payLink.code : null
      const ok = await copyText(buildInvoiceData(invs, payUrl))
      if (!ok) {
        alert('Copia negli appunti non riuscita: sollecito NON registrato. Riprova.')
        return
      }
      setCopiedChannel(channel)
      setTimeout(() => setCopiedChannel(null), 2000)
    }
    await registerSollecito(channel, invs.map(i => i.id), linkCode)
  }

  // Stessa regola del backend (/positions/suggestions): fuzzy sotto 85,
  // oppure score bassissimo qualunque sia il metodo.
  const isLowConfidence = (sug) =>
    ((sug.suggested_score || 0) < 85 && sug.suggested_method === 'fuzzy')
    || (sug.suggested_score || 0) < 40

  const formatScore = (score) => {
    if (score === null || score === undefined) return ''
    return Math.round(score <= 1 ? score * 100 : score)
  }

  const handleConfirmSuggestion = async (sug) => {
    if (isLowConfidence(sug) && !window.confirm(
      `Suggerimento a BASSA CONFIDENZA (${sug.suggested_method} ${formatScore(sug.suggested_score)}): `
      + `abbinare davvero la fattura ${sug.invoice_number} a "${data?.ragione_sociale}"?`
    )) return
    try {
      setSuggestionActingId(sug.id)
      setSuggestionError(null)
      await client.post(`/positions/${sug.id}/confirm-suggestion`)
      await Promise.all([fetchData(), fetchAudit()])
    } catch (err) {
      setSuggestionError(err.response?.data?.detail || 'Errore durante la conferma del suggerimento')
      console.error(err)
    } finally {
      setSuggestionActingId(null)
    }
  }

  const handleRejectSuggestion = async (sug) => {
    if (!window.confirm('La fattura resterà senza cliente e non verrà più proposta automaticamente. Continuare?')) return
    try {
      setSuggestionActingId(sug.id)
      setSuggestionError(null)
      await client.post(`/positions/${sug.id}/reject-suggestion`)
      await Promise.all([fetchData(), fetchAudit()])
    } catch (err) {
      setSuggestionError(err.response?.data?.detail || 'Errore durante il rifiuto del suggerimento')
      console.error(err)
    } finally {
      setSuggestionActingId(null)
    }
  }

  const contactActionCount = data?.contact_action_count || 0
  const shouldSuggestLawyer = contactActionCount >= 3

  const handleInvoiceSort = (field) => {
    if (invoiceSortBy === field) {
      setInvoiceSortOrder(invoiceSortOrder === 'asc' ? 'desc' : 'asc')
    } else {
      setInvoiceSortBy(field)
      setInvoiceSortOrder(field === 'due_date' ? 'asc' : 'desc')
    }
  }

  const invoiceSortArrow = (field) => {
    if (invoiceSortBy !== field) return ''
    return invoiceSortOrder === 'asc' ? ' ↑' : ' ↓'
  }

  if (loading) {
    return (
      <div className="flex items-center justify-center h-96">
        <svg className="animate-spin w-8 h-8 text-accent-teal" fill="none" stroke="currentColor" viewBox="0 0 24 24">
          <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M4 4v5h.582m15.356 2A8.001 8.001 0 004.582 9m0 0H9m11 11v-5h-.581m0 0a8.003 8.003 0 01-15.357-2m15.357 2H15" />
        </svg>
      </div>
    )
  }

  if (error) return <div className="p-6 text-accent-red">{error}</div>
  if (!data) return null

  const pendingSuggestions = data.pending_suggestions || []
  const overdueInvoices = data.invoices?.items?.filter(inv => inv.days_overdue > 0 && inv.status !== 'paid') || []
  const totalOverdue = overdueInvoices.reduce((sum, inv) => sum + inv.amount_due, 0)
  const allUnpaid = data.invoices?.items?.filter(inv => inv.status !== 'paid') || []
  const paidInvoices = data.invoices?.items?.filter(inv => inv.status === 'paid') || []
  const totalPaid = paidInvoices.reduce((sum, inv) => sum + inv.amount, 0)
  // Fatture NON scadute: da pagare ma ancora in termine (né pagate, né
  // contestate, né in incasso). Non entrano nei solleciti: si può solo
  // impostare un promemoria pre-scadenza o copiarne i dati.
  const todayISO = toISODateLocal(new Date())
  const upcomingInvoices = (data.invoices?.items || [])
    .filter(inv => inv.status !== 'paid' && inv.status !== 'disputed' && !inv.in_incasso
      && (inv.days_overdue || 0) <= 0 && (!inv.due_date || inv.due_date >= todayISO))
    .sort((a, b) => (a.due_date || '9999-12-31').localeCompare(b.due_date || '9999-12-31'))
  const daysToDue = (inv) => inv.due_date ? Math.round((new Date(inv.due_date + 'T00:00:00') - new Date(new Date().toDateString())) / 86400000) : null
  // Promemoria possibile solo se c'è una scadenza e c'è ancora almeno un giorno prima.
  const canRemind = (inv) => !!inv.due_date && daysToDue(inv) >= 1
  const remindable = upcomingInvoices.filter(canRemind)
  const upcomingSelected = upcomingInvoices.filter(i => selectedUpcoming.has(i.id))
  const firstDueSel = upcomingSelected.map(i => i.due_date).filter(Boolean).sort()[0]
  const maxReminderDate = firstDueSel ? toISODateLocal(new Date(new Date(firstDueSel + 'T00:00:00').getTime() - 86400000)) : undefined
  const reminderOf = (invId) => (data.pending_actions || []).find(p => p.action_type === 'reminder' && (p.invoice_ids || []).includes(invId))

  // Righe GIALLE del semaforo che l'audit NON conta come problemi (verdict
  // ok ma livello warning: garanzia impossibile, non errore di abbinamento).
  // L'header le dichiara, così "in ordine" e le ⚠ in tabella non si
  // contraddicono; escluse le già verificate a mano.
  const manualCheckCount = (data.invoices?.items || []).filter(inv =>
    inv.status !== 'paid'
    && inv.verification?.verdict === 'ok'
    && inv.verification?.level === 'warning'
    && !reviewedRows.has(inv.id)
  ).length

  let visibleInvoices = showAllInvoices
    ? (data.invoices?.items || [])
    : overdueInvoices

  visibleInvoices = [...visibleInvoices].sort((a, b) => {
    let valA, valB
    if (invoiceSortBy === 'due_date') {
      valA = a.due_date || '9999-12-31'
      valB = b.due_date || '9999-12-31'
    } else if (invoiceSortBy === 'amount_due') {
      valA = a.amount_due
      valB = b.amount_due
    } else if (invoiceSortBy === 'days_overdue') {
      valA = a.days_overdue || 0
      valB = b.days_overdue || 0
    } else {
      valA = a.invoice_number
      valB = b.invoice_number
    }
    if (valA < valB) return invoiceSortOrder === 'asc' ? -1 : 1
    if (valA > valB) return invoiceSortOrder === 'asc' ? 1 : -1
    return 0
  })
  // Fatture selezionate nell'ordine della tabella: contesto di ogni pulsante della barra.
  const selectedList = visibleInvoices.filter(i => selectedInvoices.has(i.id))
  const canSollecitare = selectedList.some(isSollecitabile)

  const selectedTotal = (data.invoices?.items || [])
    .filter(inv => selectedInvoices.has(inv.id))
    .reduce((sum, inv) => sum + inv.amount_due, 0)

  return (
    <div className="space-y-6">
      {/* Banner errore registrazione sollecito: il messaggio è GIÀ partito,
          la registrazione va ritentata o fatta a mano — mai persa in silenzio */}
      {sollecitoError && (
        <div className="fixed bottom-6 right-6 z-50 max-w-md bg-dark-card border-2 border-accent-red rounded-lg p-4 shadow-xl">
          <p className="text-sm font-bold text-accent-red">Sollecito NON registrato</p>
          <p className="text-xs text-txt-secondary mt-1">
            Il messaggio è stato copiato/inviato ma la registrazione è fallita
            {sollecitoError.detail ? `: ${sollecitoError.detail}` : ''}.
            Senza registrazione, numerazione e tono del prossimo sollecito saranno sbagliati.
          </p>
          <div className="flex gap-2 mt-3">
            <button
              onClick={() => registerSollecito(sollecitoError.channel, sollecitoError.invoiceIds, sollecitoError.linkCode)}
              className="px-3 py-1.5 bg-accent-red text-dark-bg rounded text-xs font-bold hover:brightness-110"
            >
              Riprova registrazione
            </button>
            <button
              onClick={() => setSollecitoError(null)}
              className="px-3 py-1.5 text-xs text-txt-muted hover:text-txt-primary"
            >
              Registro a mano
            </button>
          </div>
        </div>
      )}

      {/* Toast conferma sollecito registrato (con Annulla) */}
      {sollecitoToast && !sollecitoError && (
        <div className="fixed bottom-6 right-6 z-50 max-w-md bg-dark-card border border-dark-border rounded-lg p-4 shadow-xl">
          {sollecitoToast.registered ? (
            <>
              <p className="text-sm font-bold text-accent-green">
                Sollecito n. {sollecitoToast.sollecito_n} registrato
                {sollecitoToast.already_registered_today ? ' (già registrato oggi — fatture aggiornate)' : ''}
              </p>
              {sollecitoToast.next_action?.scheduled_date && (
                <p className="text-xs text-txt-secondary mt-1">
                  Prossima azione: {ACTION_LABELS[sollecitoToast.next_action.action_type] || sollecitoToast.next_action.action_type}{' '}
                  il {formatDate(sollecitoToast.next_action.scheduled_date)}
                  <span className="text-txt-muted"> (modificabile dalla timeline)</span>
                </p>
              )}
              <div className="flex gap-2 mt-2">
                {!sollecitoToast.already_registered_today && (
                  <button
                    onClick={() => handleUndoSollecito(sollecitoToast.action_id)}
                    className="px-3 py-1 text-xs text-accent-amber hover:brightness-110 border border-accent-amber/40 rounded"
                  >
                    Annulla registrazione
                  </button>
                )}
                <button
                  onClick={() => setSollecitoToast(null)}
                  className="px-3 py-1 text-xs text-txt-muted hover:text-txt-primary"
                >
                  Chiudi
                </button>
              </div>
            </>
          ) : (
            <>
              <p className="text-sm font-medium text-txt-primary">{sollecitoToast.channel === 'phone' ? 'Chiamata non registrata' : 'Dati copiati'}</p>
              <p className="text-xs text-txt-muted mt-1">
                {sollecitoToast.message || 'Nessuna fattura scaduta: promemoria di cortesia, sollecito non registrato.'}
              </p>
            </>
          )}
        </div>
      )}

      {/* Navigation bar */}
      <div className="flex items-center justify-between">
        <button
          onClick={() => navigate('/customers')}
          className="flex items-center gap-2 text-sm text-txt-secondary hover:text-accent-teal transition-colors"
        >
          &larr; Torna ai Clienti
        </button>
        <div className="flex items-center gap-3">
          {neighbors.position && (
            <span className="text-xs text-txt-muted">{neighbors.position} di {neighbors.total}</span>
          )}
          <button
            onClick={() => neighbors.prev_id && navigate(`/customers/${neighbors.prev_id}`)}
            disabled={!neighbors.prev_id}
            className={`sc-btn-secondary ${!neighbors.prev_id ? 'opacity-30 cursor-not-allowed' : ''}`}
          >
            &larr; Precedente
          </button>
          <button
            onClick={() => neighbors.next_id && navigate(`/customers/${neighbors.next_id}`)}
            disabled={!neighbors.next_id}
            className={`sc-btn-secondary ${!neighbors.next_id ? 'opacity-30 cursor-not-allowed' : ''}`}
          >
            Successivo &rarr;
          </button>
        </div>
      </div>

      {/* Customer Header */}
      <div className="sc-card p-6">
        <div className="flex items-start justify-between">
          <div>
            <h1 className="text-2xl font-bold text-txt-primary flex items-center gap-3 flex-wrap">
              <span>{data.ragione_sociale}</span>
              <AgentBadges agents={data.agents} />
            </h1>
            <div className="mt-2 space-y-1 text-sm text-txt-secondary">
              {data.partita_iva && <p>P.IVA: <span className="font-mono text-txt-primary">{data.partita_iva}</span></p>}
              {data.codice_fiscale && <p>C.F.: <span className="font-mono text-txt-primary">{data.codice_fiscale}</span></p>}
              {data.email && <p>Email: <span className="text-txt-primary">{data.email}</span></p>}
              {/* Phone numbers */}
              <div>
                <div className="flex items-center gap-2 mb-1">
                  <span>Telefono:</span>
                  <button
                    onClick={() => setPhoneEdit(data.phone || '')}
                    className="text-accent-teal text-xs underline"
                  >
                    {data.phone ? 'Modifica' : 'Aggiungi'}
                  </button>
                </div>
                {phoneEdit !== null ? (
                  <div className="flex items-center gap-2 ml-2">
                    <input
                      type="text"
                      value={phoneEdit}
                      onChange={(e) => setPhoneEdit(e.target.value)}
                      className="sc-input w-48 text-sm"
                      placeholder="+39..."
                    />
                    <button onClick={handlePhoneUpdate} className="text-accent-green text-sm font-medium">Salva</button>
                    <button onClick={() => setPhoneEdit(null)} className="text-txt-muted text-sm">Annulla</button>
                  </div>
                ) : (
                  <div className="ml-2 space-y-0.5">
                    {(data.phones && data.phones.length > 0) ? (
                      data.phones.map((p, idx) => (
                        <div key={idx} className="flex items-center gap-2">
                          <span className="font-mono text-txt-primary">{p.number}</span>
                          <span className="text-xs px-1.5 py-0.5 rounded bg-dark-surface text-txt-muted">{p.label}</span>
                        </div>
                      ))
                    ) : (
                      <span className="font-mono text-txt-muted">{data.phone || 'Non disponibile'}</span>
                    )}
                  </div>
                )}
              </div>
              {data.source && <p>Fonte: <span className="capitalize text-txt-primary">{data.source}</span></p>}
              {/* Nome bonificato a mano: il sync non lo sovrascrive. Lo
                  sblocco è la via di ritorno da un rinomino sbagliato. */}
              {data.ragione_sociale_locked && (
                <p className="flex items-center gap-2 flex-wrap">
                  <span
                    className="sc-badge text-xs bg-[rgba(148,163,184,0.15)] text-txt-muted"
                    title="Ragione sociale corretta a mano dalla bonifica: il sync Shopify non la sovrascrive"
                  >
                    Nome bloccato (bonifica manuale)
                  </span>
                  <button
                    onClick={handleUnlockName}
                    className="text-xs text-accent-teal hover:text-accent-cyan font-medium transition-colors"
                    title="Rimuovi il blocco: il sync Shopify tornerà a governare il nome dal prossimo giro"
                  >
                    Sblocca nome
                  </button>
                </p>
              )}
            </div>
          </div>
          <div className="flex flex-col items-end gap-3">
            <span className={`${STATUS_COLORS[data.recovery_status] || STATUS_COLORS.idle} sc-badge text-sm`}>
              {STATUS_LABELS[data.recovery_status] || 'Da Gestire'}
            </span>
            {data.case?.reopened_after_archive && (
              <span
                className="sc-badge text-xs bg-accent-red/15 text-accent-red"
                title={`Pratica precedente archiviata/passata al legale: eredita ${data.case.inherited_contacts} contatti, il tono resta perentorio`}
              >
                Riaperta dopo archiviazione
              </span>
            )}
            {data.next_action_date && (
              <p className="text-sm text-txt-muted">
                Prossima azione: <span className="font-medium text-txt-secondary">{formatDate(data.next_action_date)}</span>
              </p>
            )}
          </div>
        </div>

        {/* Da pagare + ultimi incassi (come sulla piattaforma Wagyu) */}
        <CustomerMoney
          overdue={overdueInvoices}
          notDue={allUnpaid.filter(inv => !(inv.days_overdue > 0))}
          receipts={data.receipts}
        />
      </div>

      {/* PAGAMENTI ONLINE (link Revolut): compare solo se c'è qualcosa da dire */}
      <OnlinePayments customerId={customerId} refresh={data} onChange={fetchData} />

      {/* VERIFICA ABBINAMENTI: audit del cliente aperto, AZIONABILE. Chiama
          /customers/{id}/audit (scoped alle sue fatture) e mette a portata di
          click Scollega / Assegna P.IVA / Segna verificato: si sanifica il
          cliente senza passare dalla pagina Sistema. */}
      <div className="sc-card overflow-hidden">
        <div className="sc-card-header flex-wrap gap-2">
          <div className="flex items-center gap-3 flex-wrap">
            <h2 className="text-base font-bold text-txt-primary">Verifica abbinamenti</h2>
            {!auditLoading && auditData && (
              auditData.problem_count > 0 ? (
                <span className={`sc-badge ${
                  auditData.worst_verdict === 'bad'
                    ? 'bg-accent-red/15 text-accent-red'
                    : 'bg-accent-amber/15 text-accent-amber'
                }`}>
                  {auditData.problem_count} da sistemare
                </span>
              ) : (
                <span className="sc-badge bg-accent-green/15 text-accent-green">Abbinamenti in ordine ✓</span>
              )
            )}
            {/* Le ⚠ del semaforo non sono problemi di abbinamento: qui si
                dichiarano, in tono muto, per non contraddire la tabella. */}
            {!auditLoading && auditData && manualCheckCount > 0 && (
              <span
                className="text-xs text-txt-muted"
                title="Righe col semaforo giallo nella tabella fatture: non sono errori di abbinamento, chiedono solo un controllo manuale. Apri la ⚠ sulla riga e usa Segna verificato."
              >
                · {manualCheckCount} da verificare a mano
              </span>
            )}
          </div>
          <button
            onClick={fetchAudit}
            disabled={auditLoading}
            className="text-sm text-accent-teal hover:text-accent-cyan font-medium transition-colors disabled:opacity-50"
          >
            {auditLoading ? 'Analisi…' : 'Ri-analizza'}
          </button>
        </div>

        {auditError && (
          <div className="px-5 py-3 text-sm text-accent-red border-b border-dark-border flex items-center justify-between gap-3">
            <span>{auditError}</span>
            <button onClick={fetchAudit} className="sc-btn-secondary text-xs shrink-0">Riprova</button>
          </div>
        )}

        {auditLoading && !auditData ? (
          <div className="p-6 flex items-center gap-3 text-txt-muted text-sm">
            <svg className="animate-spin w-5 h-5 text-accent-teal shrink-0" fill="none" stroke="currentColor" viewBox="0 0 24 24">
              <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M4 4v5h.582m15.356 2A8.001 8.001 0 004.582 9m0 0H9m11 11v-5h-.581m0 0a8.003 8.003 0 01-15.357-2m15.357 2H15" />
            </svg>
            <span>Analisi degli abbinamenti in corso… (al primo avvio il server può metterci qualche secondo).</span>
          </div>
        ) : auditData ? (
          <div className="p-5 space-y-4">
            {/* Conteggi per fattura */}
            <div className="grid grid-cols-3 gap-3 text-center">
              <div>
                <p className="text-2xl font-bold text-accent-green">{auditData.counts?.ok ?? 0}</p>
                <p className="text-xs text-txt-muted mt-0.5">OK</p>
              </div>
              <div>
                <p className="text-2xl font-bold text-accent-amber">{auditData.counts?.warn ?? 0}</p>
                <p className="text-xs text-txt-muted mt-0.5">Da controllare</p>
              </div>
              <div>
                <p className="text-2xl font-bold text-accent-red">{auditData.counts?.bad ?? 0}</p>
                <p className="text-xs text-txt-muted mt-0.5">Discordanti</p>
              </div>
            </div>
            <p className="text-xs text-txt-muted text-center">
              Analizzate {auditData.total_invoices} fattur{auditData.total_invoices === 1 ? 'a' : 'e'}
              {' · '}{auditData.reviewed_count ?? 0} già verificate
              {auditData.pending_count > 0 && ` · ${auditData.pending_count} in attesa di conferma`}
            </p>

            {/* TIER 1 — "Completa anagrafica" a livello cliente: la bonifica
                PIÙ FORTE (verde vero, checksum). In testa al pannello, PREFERITA
                quando disponibile: un click sana tutte le fatture, presenti e
                future, per costruzione. */}
            {auditData.bonifica_piva && (
              <div className="rounded-xl border border-accent-teal/40 bg-accent-teal/5 p-4 space-y-2">
                <p className="text-sm font-bold text-accent-teal">Completa anagrafica del cliente</p>
                <p className="text-sm text-txt-secondary">
                  Assegna la P.IVA <span className="font-mono text-txt-primary">{auditData.bonifica_piva.piva}</span>{' '}
                  — presente su {auditData.bonifica_piva.invoice_count} fattur{auditData.bonifica_piva.invoice_count === 1 ? 'a' : 'e'},
                  assente sul cliente → tutte, presenti e future, diventano verificate.
                </p>
                <p className="text-xs text-txt-muted">
                  Assegna l&apos;identità al cliente: anche una fattura FUTURA con questa P.IVA
                  si aggancerà da sola. La certezza è la somiglianza del nome, non una verifica
                  della P.IVA. Reversibile con &laquo;Rimuovi P.IVA&raquo;.
                </p>
                <button
                  onClick={handleBonificaPiva}
                  disabled={auditActingId != null}
                  className="sc-btn-primary text-sm font-bold disabled:opacity-50"
                >
                  {auditActingId != null ? '…' : `Assegna P.IVA ${auditData.bonifica_piva.piva} al cliente`}
                </button>
              </div>
            )}

            {/* Guardrail P.IVA-diverse: fatture con P.IVA differenti = forse
                due clienti finiti sullo stesso profilo. Nessuna offerta. */}
            {auditData.bonifica_piva_conflict?.length > 0 && (
              <div className="rounded-xl border border-accent-red/40 bg-accent-red/5 p-4 space-y-1">
                <p className="text-sm font-bold text-accent-red">Qui ci sono P.IVA diverse: forse due clienti</p>
                <p className="text-sm text-txt-secondary">
                  Le fatture di questo profilo portano P.IVA differenti
                  {' '}(<span className="font-mono">{auditData.bonifica_piva_conflict.join(', ')}</span>):
                  potrebbero essere due clienti diversi sotto lo stesso profilo.
                  Controlla e riassegna le fatture prima di completare l&apos;anagrafica.
                </p>
              </div>
            )}

            {auditData.problem_count === 0 ? (
              <div className="bg-accent-green/10 border border-accent-green/20 rounded-xl p-4 text-center">
                <p className="text-accent-green font-medium">
                  {includeReviewedAudit
                    ? 'Nessun abbinamento da controllare ✓'
                    : 'Gli abbinamenti di questo cliente risultano in ordine ✓'}
                </p>
                {manualCheckCount > 0 && (
                  <p className="text-xs text-txt-muted mt-1">
                    Nella tabella fatture {manualCheckCount === 1
                      ? 'resta 1 riga gialla (⚠)'
                      : `restano ${manualCheckCount} righe gialle (⚠)`}: non {manualCheckCount === 1 ? 'è un errore' : 'sono errori'} di abbinamento,
                    {manualCheckCount === 1 ? ' chiede' : ' chiedono'} solo una verifica manuale — apri la ⚠ e usa &ldquo;Segna verificato&rdquo;.
                  </p>
                )}
                {auditData.pending_count > 0 && (
                  <p className="text-xs text-txt-muted mt-1">
                    Restano {auditData.pending_count} fattur{auditData.pending_count === 1 ? 'a' : 'e'} in attesa di conferma (sezione qui sotto).
                  </p>
                )}
              </div>
            ) : (
              <div className="space-y-3">
                {auditData.items.map(item => {
                  const busy = auditActingId === item.invoice_id
                  const isBad = item.verdict === 'bad'
                  return (
                    <div key={item.invoice_id} className={`rounded-lg border p-4 space-y-3 ${
                      isBad ? 'border-accent-red/30 bg-accent-red/5' : 'border-accent-amber/30 bg-accent-amber/5'
                    }`}>
                      <div className="flex items-center justify-between gap-3 flex-wrap">
                        <div className="flex items-center gap-2 flex-wrap">
                          <span className="text-sm font-mono font-medium text-txt-primary">{item.invoice_number}</span>
                          <span className={`sc-badge ${
                            isBad ? 'bg-accent-red/15 text-accent-red' : 'bg-accent-amber/15 text-accent-amber'
                          }`}>
                            {isBad ? '⛔ Discordante' : '⚠ Da controllare'}
                          </span>
                          {item.reviewed && (
                            <span className="sc-badge bg-[rgba(148,163,184,0.15)] text-txt-muted">già verificata</span>
                          )}
                        </div>
                        <span className="text-sm font-mono text-txt-secondary whitespace-nowrap">{formatCurrency(item.amount_due)}</span>
                      </div>

                      {/* Il perché + confronto P.IVA/ragione sociale affiancato */}
                      <VerifyDetail v={item.verification} />

                      {/* Riga DISCORDANTE non ancora verificata: menu guidato
                          "Risolvi" a 3 vie — la verità è una di queste.
                          ① in testa: nel caso tipico (fattura BASARA sul
                          cliente COLONIALE) l'errore è l'abbinamento. */}
                      {isBad && !item.reviewed ? (
                        <div className="space-y-2">
                          <p className="text-xs font-semibold text-txt-label uppercase tracking-wider">
                            Risolvi — qual è la verità?
                          </p>

                          {/* ① È di un altro cliente → riassegna */}
                          <button
                            onClick={() => handleResolveOpenReassign(item)}
                            disabled={busy}
                            className={`w-full text-left px-3 py-2 rounded-lg border transition-colors ${
                              resolveReassignId === item.invoice_id
                                ? 'border-accent-teal/60 bg-accent-teal/10'
                                : 'border-dark-border bg-dark-surface hover:border-accent-teal/40'
                            } ${busy ? 'opacity-50 cursor-not-allowed' : ''}`}
                          >
                            <span className="text-sm font-semibold text-txt-primary">① È di un altro cliente</span>
                            <span className="block text-xs text-txt-muted mt-0.5">
                              La fattura è attaccata al cliente sbagliato: cerca quello giusto e riassegnala.
                            </span>
                          </button>
                          {resolveReassignId === item.invoice_id && (
                            <div className="ml-4 space-y-2">
                              <input
                                type="text"
                                autoFocus
                                value={resolveQuery}
                                onChange={(e) => setResolveQuery(e.target.value)}
                                placeholder="Cerca il cliente giusto (nome anche approssimato)…"
                                className="sc-input w-full"
                              />
                              {resolveSearching && (
                                <p className="text-xs text-txt-muted">Ricerca…</p>
                              )}
                              {!resolveSearching && resolveQuery.trim().length >= 2 && resolveResults.length === 0 && (
                                <p className="text-xs text-txt-muted">
                                  Nessun cliente somigliante. Prova con meno parole.
                                </p>
                              )}
                              {resolveResults.length > 0 && (
                                <div className="flex flex-wrap gap-2">
                                  {resolveResults
                                    .filter(c => c.id !== Number(customerId))
                                    .map(c => (
                                      <button
                                        key={c.id}
                                        onClick={() => handleResolveReassign(item, c)}
                                        disabled={busy}
                                        className={`px-3 py-1.5 rounded-lg text-xs font-medium bg-accent-teal/10 text-accent-teal border border-accent-teal/30 hover:bg-accent-teal/20 transition-colors ${busy ? 'opacity-50 cursor-not-allowed' : ''}`}
                                        title="Clicca per riassegnare la fattura a questo cliente (con conferma)"
                                      >
                                        {c.ragione_sociale}
                                        <AgentBadges agents={c.agents} className="ml-1" />
                                        {c.partita_iva && (
                                          <span className="text-txt-muted"> · {c.partita_iva}</span>
                                        )}
                                        {c.excluded && (
                                          <span className="text-txt-muted"> (escluso)</span>
                                        )}
                                      </button>
                                    ))}
                                </div>
                              )}
                            </div>
                          )}

                          {/* ② Stessa azienda, profilo col nome vecchio →
                              aggiorna il nome dal documento (preview→confirm) */}
                          <button
                            onClick={() => handleResolveRenamePreview(item)}
                            disabled={busy || renameLoadingId === item.invoice_id}
                            className={`w-full text-left px-3 py-2 rounded-lg border transition-colors ${
                              renamePreview?.invoiceId === item.invoice_id
                                ? 'border-accent-amber/60 bg-accent-amber/10'
                                : 'border-dark-border bg-dark-surface hover:border-accent-amber/40'
                            } ${(busy || renameLoadingId === item.invoice_id) ? 'opacity-50 cursor-not-allowed' : ''}`}
                          >
                            <span className="text-sm font-semibold text-txt-primary">
                              ② Stessa azienda, il profilo ha il nome vecchio
                              {renameLoadingId === item.invoice_id && ' …'}
                            </span>
                            <span className="block text-xs text-txt-muted mt-0.5">
                              Aggiorna il nome del cliente dal documento (prima ti mostro l&apos;impatto).
                            </span>
                          </button>
                          {renamePreview?.invoiceId === item.invoice_id && (
                            <div className="ml-4 p-3 rounded-lg border border-accent-amber/30 bg-accent-amber/5 space-y-2">
                              {/* Omonimo: il vero destinatario esiste già in
                                  anagrafica — il confirm farebbe comunque 409,
                                  quindi niente bottone Conferma: si indirizza
                                  alla via ① Riassegna. */}
                              {renamePreview.homonym ? (
                                <>
                                  <p className="text-sm font-medium text-accent-red">
                                    Esiste già il cliente &ldquo;<span className="font-semibold">{renamePreview.homonym.ragione_sociale}</span>&rdquo;<AgentBadges agents={renamePreview.homonym.agents} className="ml-1" />
                                    {renamePreview.homonym.partita_iva && ` (P.IVA ${renamePreview.homonym.partita_iva})`}:
                                    questa fattura è probabilmente sua.
                                  </p>
                                  <p className="text-xs text-txt-muted">
                                    Rinominare questo profilo creerebbe due clienti con lo stesso nome (prossime fatture in quarantena).
                                    Usa <span className="font-semibold text-txt-secondary">① &ldquo;È di un altro cliente&rdquo;</span> per riassegnarla.
                                  </p>
                                  <button
                                    onClick={() => setRenamePreview(null)}
                                    className="px-3 py-1.5 rounded-lg text-xs font-semibold bg-dark-surface text-txt-muted hover:text-txt-secondary transition-colors"
                                  >
                                    Chiudi
                                  </button>
                                </>
                              ) : (
                                <>
                                  <p className="text-sm text-txt-primary">
                                    Rinominare &ldquo;<span className="font-semibold">{renamePreview.old_name}</span>&rdquo; in
                                    {' '}&ldquo;<span className="font-semibold">{renamePreview.new_name}</span>&rdquo;
                                    {renamePreview.impact?.would_become_discordant > 0 ? (
                                      <>
                                        {' '}renderà discordant{renamePreview.impact.would_become_discordant === 1 ? 'e' : 'i'}{' '}
                                        <span className="font-semibold text-accent-amber">
                                          {renamePreview.impact.would_become_discordant === 1
                                            ? '1 altra fattura'
                                            : `${renamePreview.impact.would_become_discordant} altre fatture`}
                                        </span>{' '}di questo cliente — confermi?
                                      </>
                                    ) : (
                                      <> non renderà discordante nessun&apos;altra fattura aperta di questo cliente — confermi?</>
                                    )}
                                  </p>
                                  {renamePreview.impact?.invoices?.length > 0 && (
                                    <p className="text-xs text-txt-muted font-mono">
                                      {renamePreview.impact.invoices.map(i => i.invoice_number).join(' · ')}
                                    </p>
                                  )}
                                  {renamePreview.impact?.would_become_warning > 0 && (
                                    <p className="text-xs text-accent-amber">
                                      {renamePreview.impact.would_become_warning === 1
                                        ? '1 altra fattura passerà a "Da controllare"'
                                        : `${renamePreview.impact.would_become_warning} altre fatture passeranno a "Da controllare"`}
                                      {renamePreview.impact.warning_invoices?.length > 0 && (
                                        <span className="font-mono"> ({renamePreview.impact.warning_invoices.map(i => i.invoice_number).join(' · ')})</span>
                                      )}
                                    </p>
                                  )}
                                  {/* Le PAGATE non compaiono nell'audit di default:
                                      senza questa voce il caso più pericoloso
                                      (1 aperta + N pagate col vecchio nome)
                                      sembrava innocuo. */}
                                  {renamePreview.impact?.paid_would_become_discordant > 0 && (
                                    <p className="text-xs text-accent-amber">
                                      {renamePreview.impact.paid_would_become_discordant === 1
                                        ? '1 fattura PAGATA resterà intestata al vecchio nome su questo profilo'
                                        : `${renamePreview.impact.paid_would_become_discordant} fatture PAGATE resteranno intestate al vecchio nome su questo profilo`}
                                      {renamePreview.impact.paid_invoices?.length > 0 && (
                                        <span className="font-mono"> ({renamePreview.impact.paid_invoices.map(i => i.invoice_number).join(' · ')})</span>
                                      )}
                                    </p>
                                  )}
                                  {renamePreview.similarity != null && (
                                    <p className={`text-xs ${renamePreview.similarity < 40 ? 'text-accent-red' : 'text-txt-muted'}`}>
                                      Somiglianza tra i due nomi: {renamePreview.similarity}%
                                      {renamePreview.similarity < 40 && (
                                        <> — nomi molto diversi: se non sei certo che sia la stessa azienda, meglio ① Riassegna.</>
                                      )}
                                    </p>
                                  )}
                                  <div className="flex items-center gap-2">
                                    <button
                                      onClick={() => handleResolveRenameConfirm(item)}
                                      disabled={busy}
                                      className={`px-3 py-1.5 rounded-lg text-xs font-semibold bg-accent-amber/15 text-accent-amber hover:bg-accent-amber/25 transition-colors ${busy ? 'opacity-50 cursor-not-allowed' : ''}`}
                                    >
                                      {busy ? '…' : 'Conferma rinomina'}
                                    </button>
                                    <button
                                      onClick={() => setRenamePreview(null)}
                                      disabled={busy}
                                      className="px-3 py-1.5 rounded-lg text-xs font-semibold bg-dark-surface text-txt-muted hover:text-txt-secondary transition-colors"
                                    >
                                      Annulla
                                    </button>
                                  </div>
                                  <p className="text-xs text-txt-muted">
                                    Il nome resterà bloccato: il sync Shopify non potrà più sovrascriverlo (Sblocca nome in testa alla scheda per tornare indietro). La fattura non viene toccata.
                                  </p>
                                </>
                              )}
                            </div>
                          )}

                          {/* ③ Stessa azienda, solo grafia diversa. L'azione
                              PRINCIPALE è la conferma d'identità DUREVOLE
                              (intestazione accettata: vale anche per le
                              future); il "segna solo questa" resta l'opzione
                              quieta una tantum. Quando c'è una P.IVA da
                              assegnare (Tier 1) quella è più forte, quindi la
                              conferma d'identità qui si mostra solo senza. */}
                          {!auditData.bonifica_piva ? (
                            <div className="w-full rounded-lg border border-dark-border bg-dark-surface p-1">
                              <button
                                onClick={() => handleConfirmIdentity(item)}
                                disabled={busy}
                                className={`w-full text-left px-3 py-2 rounded-lg hover:bg-accent-green/10 transition-colors ${busy ? 'opacity-50 cursor-not-allowed' : ''}`}
                              >
                                <span className="text-sm font-semibold text-txt-primary">③ Stessa azienda, solo grafia diversa</span>
                                <span className="block text-xs text-txt-muted mt-0.5">
                                  Conferma che questa intestazione è del cliente: durevole, vale per tutte le fatture — anche future.
                                </span>
                              </button>
                              <button
                                onClick={() => handleAuditToggleReviewed(item)}
                                disabled={busy}
                                className={`px-3 py-1 text-xs text-txt-muted hover:text-txt-secondary transition-colors ${busy ? 'opacity-50 cursor-not-allowed' : ''}`}
                                title="Verifica una tantum: silenzia solo questa fattura, non vale per le future"
                              >
                                oppure segna solo questa fattura (una volta)
                              </button>
                            </div>
                          ) : (
                            <button
                              onClick={() => handleAuditToggleReviewed(item)}
                              disabled={busy}
                              className={`w-full text-left px-3 py-2 rounded-lg border border-dark-border bg-dark-surface hover:border-accent-green/40 transition-colors ${busy ? 'opacity-50 cursor-not-allowed' : ''}`}
                            >
                              <span className="text-sm font-semibold text-txt-primary">③ Stessa azienda, solo grafia diversa</span>
                              <span className="block text-xs text-txt-muted mt-0.5">
                                L&apos;abbinamento è giusto: segna verificato e silenzia l&apos;avviso.
                              </span>
                            </button>
                          )}

                          {/* Via d'uscita fuori menu: non sai di chi è. */}
                          <div className="flex items-center gap-2 pt-1">
                            <span className="text-xs text-txt-muted">Nessuna delle tre?</span>
                            <button
                              onClick={() => handleAuditUnlink(item)}
                              disabled={busy}
                              className={`px-3 py-1.5 rounded-lg text-xs font-semibold bg-accent-red/15 text-accent-red hover:bg-accent-red/25 transition-colors ${busy ? 'opacity-50 cursor-not-allowed' : ''}`}
                            >
                              {busy ? '…' : 'Scollega senza riabbinare'}
                            </button>
                          </div>
                        </div>
                      ) : (
                        /* Righe warn (o bad già verificate): azioni piatte.
                           La CONFERMA D'IDENTITÀ (durevole) è l'azione
                           PRINCIPALE quando non c'è una P.IVA a livello cliente
                           da assegnare (Tier 1 batte Tier 2); il "Segna
                           verificato" (una tantum) resta l'opzione quieta. */
                        <div className="flex flex-wrap items-center gap-2">
                          {!auditData.bonifica_piva && !item.reviewed && (
                            <button
                              onClick={() => handleConfirmIdentity(item)}
                              disabled={busy}
                              className={`px-3 py-1.5 rounded-lg text-xs font-bold bg-accent-green/20 text-accent-green hover:bg-accent-green/30 transition-colors ${busy ? 'opacity-50 cursor-not-allowed' : ''}`}
                              title="Conferma durevole: questa intestazione è di questo cliente, vale anche per le fatture future"
                            >
                              {busy ? '…' : 'Conferma identità (vale anche per le future)'}
                            </button>
                          )}
                          <button
                            onClick={() => handleAuditUnlink(item)}
                            disabled={busy}
                            className={`px-3 py-1.5 rounded-lg text-xs font-semibold bg-accent-red/15 text-accent-red hover:bg-accent-red/25 transition-colors ${busy ? 'opacity-50 cursor-not-allowed' : ''}`}
                          >
                            {busy ? '…' : 'Scollega'}
                          </button>
                          {item.can_assign_piva && (
                            <button
                              onClick={() => handleAuditAssignPiva(item)}
                              disabled={busy}
                              className={`px-3 py-1.5 rounded-lg text-xs font-semibold bg-accent-teal/15 text-accent-teal hover:bg-accent-teal/25 transition-colors ${busy ? 'opacity-50 cursor-not-allowed' : ''}`}
                            >
                              Assegna P.IVA al cliente
                            </button>
                          )}
                          <button
                            onClick={() => handleAuditToggleReviewed(item)}
                            disabled={busy}
                            className={`px-3 py-1.5 rounded-lg text-xs font-medium transition-colors ${busy ? 'opacity-50 cursor-not-allowed' : ''} ${
                              item.reviewed
                                ? 'bg-dark-surface text-txt-muted hover:text-txt-secondary'
                                : 'bg-dark-surface text-txt-muted hover:text-txt-secondary'
                            }`}
                            title="Verifica una tantum, solo questa fattura (non vale per le future)"
                          >
                            {item.reviewed ? 'Annulla verifica' : 'Segna solo questa (una volta)'}
                          </button>
                        </div>
                      )}
                    </div>
                  )
                })}
              </div>
            )}

            <label className="flex items-center justify-center gap-2 text-xs text-txt-secondary cursor-pointer">
              <input
                type="checkbox"
                checked={includeReviewedAudit}
                onChange={(e) => setIncludeReviewedAudit(e.target.checked)}
                className="accent-accent-teal"
              />
              Mostra anche le fatture già verificate a mano
            </label>
          </div>
        ) : null}
      </div>

      {/* INTESTAZIONI ACCETTATE (bonifica durevole, Tier 2): il tratto
          d'identità del cliente. Le fatture con queste grafie sono verificate
          per costruzione, anche le future. Reversibile per riga. */}
      {data.accepted_names?.length > 0 && (
        <div className="sc-card overflow-hidden">
          <div className="sc-card-header">
            <h2 className="text-base font-bold text-txt-primary">
              Intestazioni accettate ({data.accepted_names.length})
            </h2>
          </div>
          <div className="p-5 space-y-3">
            <p className="text-xs text-txt-muted">
              Grafie che hai confermato appartenere a questo cliente: le fatture con queste
              intestazioni sono verificate — anche le future — senza dover ripetere il controllo.
            </p>
            <div className="space-y-2">
              {data.accepted_names.map(an => (
                <div
                  key={an.id}
                  className="flex items-center justify-between gap-3 rounded-lg border border-dark-border bg-dark-surface px-3 py-2"
                >
                  <div className="min-w-0">
                    <p className="text-sm text-txt-primary break-words">{an.note || an.name_normalized}</p>
                    <p className="text-xs text-txt-muted font-mono break-words">chiave: {an.name_normalized}</p>
                  </div>
                  <button
                    onClick={() => handleRemoveAcceptedName(an)}
                    className="px-3 py-1.5 rounded-lg text-xs font-semibold bg-accent-red/10 text-accent-red hover:bg-accent-red/20 transition-colors shrink-0"
                    title="Rimuovi: le fatture con questa intestazione torneranno «da controllare»"
                  >
                    Rimuovi
                  </button>
                </div>
              ))}
            </div>
          </div>
        </div>
      )}

      {/* FATTURE IN QUARANTENA SUGGERITE A QUESTO CLIENTE: senza questa
          sezione una fattura in attesa di conferma non compariva MAI sul
          profilo (caso Belfiore 655/2026) e l'operatore concludeva che il
          sistema non la conosceva. */}
      {pendingSuggestions.length > 0 && (
        <div className="sc-card overflow-hidden border-2 border-accent-amber/30">
          <div className="sc-card-header bg-accent-amber/5">
            <div>
              <h2 className="text-base font-bold text-accent-amber">
                In attesa di conferma ({pendingSuggestions.length})
              </h2>
              <p className="text-xs text-txt-muted mt-0.5">
                Fatture abbinate a questo cliente in via provvisoria: NON contano nei totali finché non le confermi.
              </p>
            </div>
          </div>

          {suggestionError && (
            <div className="mx-5 mt-4 p-3 rounded-lg text-sm bg-accent-red/10 text-accent-red border border-accent-red/20">
              {suggestionError}
            </div>
          )}

          <div className="divide-y divide-dark-border">
            {pendingSuggestions.map(sug => (
              <div key={sug.id} className="p-4 flex flex-wrap items-center gap-4">
                <div className="w-44 shrink-0">
                  <p className="text-sm font-medium text-txt-primary">{sug.invoice_number}</p>
                  <p className="text-sm text-txt-secondary">{formatCurrency(sug.amount_due)}</p>
                  <div className="flex items-center gap-1.5 mt-0.5">
                    <span className="text-xs text-txt-muted">
                      {sug.due_date ? `scad. ${formatDate(sug.due_date)}` : formatDate(sug.issue_date)}
                    </span>
                    <span className={`sc-badge ${
                      sug.source_platform === 'fatturapro' ? 'bg-accent-purple/15 text-accent-purple' : 'bg-accent-teal/15 text-accent-teal'
                    }`}>
                      {sug.source_platform === 'fatturapro' ? 'FPro' : 'F24'}
                    </span>
                  </div>
                </div>

                <div className="flex-1 min-w-[180px]">
                  <p className="text-xs font-semibold text-txt-label uppercase tracking-wider mb-1">Destinatario fattura</p>
                  <p className="text-sm text-txt-primary">{sug.customer_name_raw || '-'}</p>
                  <div className="flex items-center gap-2 mt-1 flex-wrap">
                    <span className="sc-badge bg-[rgba(148,163,184,0.15)] text-txt-secondary">
                      {sug.suggested_method} {formatScore(sug.suggested_score)}
                    </span>
                    {sug.verification && (
                      <VerifyBadge
                        v={sug.verification}
                        open={openVerify.has(`sug-${sug.id}`)}
                        onToggle={() => toggleVerify(`sug-${sug.id}`)}
                      />
                    )}
                    {isLowConfidence(sug) && (
                      <span className="sc-badge bg-[rgba(251,191,36,0.15)] text-accent-amber">bassa confidenza</span>
                    )}
                    {sug.status === 'paid' && (
                      <span className="badge-paid sc-badge">Pagata</span>
                    )}
                    {sug.status !== 'paid' && (sug.days_overdue || 0) > 0 && (
                      <span className="text-xs font-medium text-accent-red">+{sug.days_overdue}gg</span>
                    )}
                  </div>
                  {sug.verification && openVerify.has(`sug-${sug.id}`) && (
                    <div className="mt-2">
                      <VerifyDetail v={sug.verification} />
                    </div>
                  )}
                </div>

                <div className="flex gap-2 shrink-0">
                  <button
                    onClick={() => handleConfirmSuggestion(sug)}
                    disabled={suggestionActingId === sug.id}
                    className="px-4 py-2 rounded-lg text-sm font-medium bg-accent-green/15 hover:bg-accent-green/25 text-accent-green border border-accent-green/30 transition-colors disabled:opacity-50 disabled:cursor-not-allowed"
                  >
                    Conferma
                  </button>
                  <button
                    onClick={() => handleRejectSuggestion(sug)}
                    disabled={suggestionActingId === sug.id}
                    className="px-4 py-2 rounded-lg text-sm font-medium bg-transparent hover:bg-accent-red/10 text-accent-red border border-accent-red/40 transition-colors disabled:opacity-50 disabled:cursor-not-allowed"
                  >
                    Rifiuta
                  </button>
                </div>
              </div>
            ))}
          </div>
        </div>
      )}

      {/* SEZIONE 1: FATTURE */}
      <div className="sc-card overflow-hidden">
        <div className="sc-card-header">
          <div className="flex items-center gap-4">
            <h2 className="text-base font-bold text-txt-primary">
              {showAllInvoices ? `Tutte le Fatture (${data.invoices?.count || 0})` : `Fatture Scadute (${overdueInvoices.length})`}
            </h2>
            <button
              onClick={() => setShowAllInvoices(!showAllInvoices)}
              className="text-sm text-accent-teal hover:text-accent-cyan font-medium transition-colors"
            >
              {showAllInvoices ? 'Solo Scadute' : 'Mostra Tutte'}
            </button>
          </div>
          <button
            onClick={selectAllOverdue}
            className="text-sm text-accent-teal hover:text-accent-cyan font-medium transition-colors"
          >
            Seleziona Scadute
          </button>
        </div>

        <div className="overflow-x-auto">
          <table className="w-full">
            <thead className="bg-dark-surface border-b border-dark-border">
              <tr>
                <th className="px-3 py-3 text-center text-xs font-semibold text-txt-label uppercase tracking-wider w-10">
                  <input
                    type="checkbox"
                    checked={selectedInvoices.size === allUnpaid.length && allUnpaid.length > 0}
                    onChange={() => {
                      if (selectedInvoices.size === allUnpaid.length) {
                        setSelectedInvoices(new Set())
                      } else {
                        setSelectedInvoices(new Set(allUnpaid.map(i => i.id)))
                      }
                    }}
                    className="rounded border-dark-border bg-dark-bg"
                  />
                </th>
                <th className="px-3 py-3 text-left text-xs font-semibold text-txt-label uppercase tracking-wider cursor-pointer hover:text-txt-primary" onClick={() => handleInvoiceSort('invoice_number')}>
                  Fattura{invoiceSortArrow('invoice_number')}
                </th>
                <th className="px-3 py-3 text-left text-xs font-semibold text-txt-label uppercase tracking-wider">Verifica</th>
                <th className="px-3 py-3 text-left text-xs font-semibold text-txt-label uppercase tracking-wider">Ordine</th>
                <th className="px-3 py-3 text-left text-xs font-semibold text-txt-label uppercase tracking-wider">Fonte</th>
                <th className="px-3 py-3 text-right text-xs font-semibold text-txt-label uppercase tracking-wider cursor-pointer hover:text-txt-primary" onClick={() => handleInvoiceSort('amount_due')}>
                  Dovuto{invoiceSortArrow('amount_due')}
                </th>
                <th className="px-3 py-3 text-left text-xs font-semibold text-txt-label uppercase tracking-wider cursor-pointer hover:text-txt-primary" onClick={() => handleInvoiceSort('due_date')}>
                  Scadenza{invoiceSortArrow('due_date')}
                </th>
                <th className="px-3 py-3 text-right text-xs font-semibold text-txt-label uppercase tracking-wider cursor-pointer hover:text-txt-primary" onClick={() => handleInvoiceSort('days_overdue')}>
                  GG{invoiceSortArrow('days_overdue')}
                </th>
                <th className="px-3 py-3 text-center text-xs font-semibold text-txt-label uppercase tracking-wider" title="Stato di avanzamento del recupero di QUESTA fattura (il soggetto è la fattura, non il cliente)">Avanzamento</th>
                <th className="px-3 py-3 text-left text-xs font-semibold text-txt-label uppercase tracking-wider" title="Ultimo sollecito o consegna al legale registrati su questa fattura: data e canale (le note non contano)">Ultima azione</th>
                <th className="px-3 py-3 text-left text-xs font-semibold text-txt-label uppercase tracking-wider" title="Nota dell'operatore su questa fattura (modificabile)">Nota</th>
                <th className="px-3 py-3 text-center text-xs font-semibold text-txt-label uppercase tracking-wider">Stato</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-dark-border">
              {visibleInvoices.map(inv => (
                <React.Fragment key={inv.id}>
                <tr
                  className={`
                    ${inv.status === 'paid' ? 'bg-accent-green/5 opacity-60' : ''}
                    ${inv.days_overdue > 0 && inv.status !== 'paid' ? 'bg-accent-red/5' : ''}
                    ${inv.bounced_at && inv.status !== 'paid' ? 'bg-accent-red/15 ring-2 ring-inset ring-accent-red/60' : ''}
                    ${inv.in_incasso ? 'bg-accent-teal/5' : ''}
                    ${selectedInvoices.has(inv.id) ? 'ring-2 ring-inset ring-accent-teal/30' : ''}
                    hover:bg-dark-cardHover transition-colors
                  `}
                >
                  <td className="px-3 py-3 text-center">
                    <input
                      type="checkbox"
                      checked={selectedInvoices.has(inv.id)}
                      onChange={() => toggleInvoiceSelection(inv.id)}
                      className="rounded border-dark-border bg-dark-bg"
                      disabled={inv.status === 'paid'}
                    />
                  </td>
                  <td className="px-3 py-3 text-sm font-medium text-txt-primary">
                    {inv.invoice_number}
                    {inv.sdi_state && !['consegnata', 'mancata_consegna'].includes(inv.sdi_state) && (
                      <span className="ml-1 sc-badge text-[10px] bg-accent-amber/15 text-accent-amber" title="Stato SDI su FatturaPro: il documento non è definitivo">{inv.sdi_label || SDI_LABELS[inv.sdi_state] || inv.sdi_state}</span>
                    )}
                  </td>
                  <td className="px-3 py-3 text-sm">
                    {inv.verification ? (
                      <VerifyBadge
                        v={inv.verification}
                        open={openVerify.has(inv.id)}
                        onToggle={() => toggleVerify(inv.id)}
                        reviewed={reviewedRows.has(inv.id)}
                      />
                    ) : (
                      <span className="text-txt-muted">—</span>
                    )}
                  </td>
                  <td className="px-3 py-3 text-sm">
                    {inv.shopify_order_number ? (
                      <span className="badge-paid sc-badge">
                        {inv.shopify_order_number}
                      </span>
                    ) : (
                      <span className="text-txt-muted">—</span>
                    )}
                  </td>
                  <td className="px-3 py-3 text-sm">
                    <span className={`sc-badge ${
                      inv.source_platform === 'fatturapro' ? 'bg-accent-purple/15 text-accent-purple' : 'bg-accent-teal/15 text-accent-teal'
                    }`}>
                      {inv.source_platform === 'fatturapro' ? 'FPro' : 'F24'}
                    </span>
                  </td>
                  <td className="px-3 py-3 text-sm text-right font-medium text-txt-primary">{formatCurrency(inv.amount_due)}</td>
                  <td className="px-3 py-3 text-sm text-txt-secondary">
                    {formatDate(inv.due_date)}
                    {inv.due_date && inv.due_date_source !== 'real' && (
                      <span
                        className="ml-1.5 text-[10px] px-1.5 py-0.5 rounded bg-dark-surface text-txt-muted align-middle"
                        title="Scadenza stimata (emissione + 30gg): non presente nel gestionale"
                      >
                        stimata
                      </span>
                    )}
                  </td>
                  <td className="px-3 py-3 text-sm text-right">
                    {inv.status === 'paid' ? (
                      <span className="text-accent-green font-medium">Pagato</span>
                    ) : (inv.days_overdue || 0) > 0 ? (
                      <span className={inv.days_overdue > 30 ? 'text-accent-red font-medium' : 'text-accent-amber'}>
                        +{inv.days_overdue}gg
                      </span>
                    ) : (inv.days_overdue || 0) < 0 ? (
                      <span className="text-accent-teal text-xs" title={`Scadenza: ${formatDate(inv.due_date)}`}>
                        Scade tra {Math.abs(inv.days_overdue)}gg
                      </span>
                    ) : (
                      <span className="text-accent-amber font-medium">Oggi</span>
                    )}
                  </td>
                  <td className="px-3 py-3 text-sm text-center">
                    {/* REGISTRO per fattura: stadio (definizione unica nel
                        server) + storia apribile (solleciti con ordinale, canale,
                        consegna, note). Le azioni stanno nella barra della selezione. */}
                    {inv.status === 'paid' ? (
                      <span className="text-txt-muted">—</span>
                    ) : (
                      <div className="flex flex-col items-center gap-1">
                        <StageBadge stage={inv.stage} label={inv.stage_label} />
                        {(inv.history || []).length > 0 && (
                          <button onClick={() => toggleHistory(inv.id)} className="text-[10px] text-txt-muted hover:text-txt-primary" title="Mostra la storia di questa fattura">
                            {openHistory.has(inv.id) ? 'nascondi storia ▴' : 'storia ▾'}
                          </button>
                        )}
                      </div>
                    )}
                  </td>
                  <td className="px-3 py-3 text-sm">
                    {inv.last_action_at ? (
                      <div className="flex flex-col">
                        <span className="text-txt-secondary">{formatDate(inv.last_action_at)}</span>
                        {inv.last_channel && (
                          <span className="text-[10px] text-txt-muted">{CHANNEL_LABELS[inv.last_channel] || inv.last_channel}{inv.sollecito_today ? ' · oggi' : ''}</span>
                        )}
                      </div>
                    ) : (
                      <span className="text-txt-muted">—</span>
                    )}
                  </td>
                  <td className="px-3 py-3 text-sm w-56">
                    <InvoiceNoteCell key={`${inv.id}:${inv.recovery_note || ''}`} inv={inv} onSave={updateInvoiceNote} />
                  </td>
                  <td className="px-3 py-3 text-sm text-center">
                    <span className={`${INVOICE_STATUS_COLORS[inv.status] || 'bg-[rgba(148,163,184,0.15)] text-txt-muted'} sc-badge`}>
                      {inv.status === 'open' ? 'Aperto' : inv.status === 'paid' ? 'Pagato' : inv.status}
                    </span>
                    {/* Trasparenza incasso (sola lettura): chiude il dubbio
                        "è registrata?". Verde SOLO per la pagata (confermata);
                        muto per "da incassare" e per la conferma in corso. */}
                    {inv.status === 'paid' ? (
                      <div className="mt-1 text-[11px] text-accent-green/80">
                        Pagata{inv.paid_at ? ` · ${formatDate(inv.paid_at)}` : ''}
                      </div>
                    ) : inv.bounced_at ? (
                      <div className="mt-1">
                        <span
                          className="inline-block text-[10px] font-bold px-1.5 py-0.5 rounded bg-accent-red text-dark-bg"
                          title={`Assegno tornato insoluto il ${formatDate(inv.bounced_at)}${inv.bounced_note ? ' · ' + inv.bounced_note : ''}. La fattura è tornata scaduta e la pratica riaperta.`}
                        >
                          ⚠ ASSEGNO INSOLUTO · {formatDate(inv.bounced_at)}
                        </span>
                      </div>
                    ) : inv.suspect_bounce ? (
                      <div className="mt-1">
                        <span
                          className="inline-block text-[10px] font-bold px-1.5 py-0.5 rounded bg-accent-amber/25 text-accent-amber"
                          title={inv.bounced_note || 'Pagata con assegno, poi riaperta su FatturaPro: verificare se l\'assegno è tornato insoluto'}
                        >
                          {inv.paid_online ? '⚠ RIAPERTA DOPO PAGAMENTO ONLINE · verificare su FatturaPro' : '⚠ RIAPERTA DOPO ASSEGNO · verificare insoluto'}
                        </span>
                      </div>
                    ) : inv.in_incasso ? (
                      <div className="mt-1">
                        <span
                          className={`inline-block text-[10px] px-1.5 py-0.5 rounded ${inv.pending_overdue ? 'bg-accent-amber/20 text-accent-amber' : 'bg-accent-teal/15 text-accent-teal'}`}
                          title={inv.paid_online
                            ? `Pagata online il ${formatDate(inv.payment_pending_at)}. Fuori dai solleciti: l'incasso va registrato su FatturaPro.`
                            : `Assegno registrato il ${formatDate(inv.payment_pending_at)}${inv.payment_pending_note ? ' · ' + inv.payment_pending_note : ''}. Fuori dai solleciti finché non è incassato (FatturaPro la vede ancora aperta).`}
                        >
                          In incasso · {inv.paid_online ? 'pagata online' : 'assegno'}{inv.payment_pending_expected && !inv.paid_online ? ` · atteso ${formatDate(inv.payment_pending_expected)}` : ''}{inv.pending_overdue ? (inv.paid_online ? ' · DA REGISTRARE SU FATTURAPRO' : ' · OLTRE LA DATA') : ''}
                        </span>
                      </div>
                    ) : (inv.missing_streak || 0) >= 1 ? (
                      <div className="mt-1">
                        <span
                          className="inline-block text-[10px] px-1.5 py-0.5 rounded bg-[rgba(148,163,184,0.15)] text-txt-muted"
                          title="Sparita dalla lista «Da incassare» di FatturaPro: sta per essere marcata pagata. Usa «Aggiorna incassi adesso» per confermarla subito."
                        >
                          Conferma incasso in corso ({inv.missing_streak}/2)
                        </span>
                      </div>
                    ) : (
                      <div className="mt-1 text-[11px] text-txt-muted">
                        Da incassare{inv.updated_at ? ` · aggiornato ${formatDate(inv.updated_at)}` : ''}
                      </div>
                    )}
                  </td>
                </tr>
                {openHistory.has(inv.id) && (
                  <tr key={`${inv.id}-history`} className="bg-dark-surface/40">
                    <td colSpan={12} className="px-3 pb-3 pt-1">
                      <div className="text-[11px] text-txt-muted mb-1">Storia della fattura {inv.invoice_number}</div>
                      <div className="border-l-2 border-dark-border pl-3 space-y-1">
                        {(inv.history || []).map(h => (
                          <div key={h.action_id} className="text-xs text-txt-secondary flex items-center gap-2 flex-wrap">
                            <span className="text-txt-muted w-20">{formatDate(h.date)}</span>
                            <span className="font-medium text-txt-primary">
                              {h.action_type === 'note' ? 'Nota' : h.action_type === 'lawyer' ? "Consegnata all'avvocato" : h.action_type === 'reminder' ? 'Promemoria pre-scadenza' : `Sollecito n. ${h.n}`}
                            </span>
                            {h.channel && <span className="px-1.5 py-0.5 rounded bg-accent-green/15 text-accent-green text-[10px]">{CHANNEL_LABELS[h.channel] || h.channel}</span>}
                            {h.legacy && <span className="text-[10px] text-txt-muted" title="Azione dello storico registrata sull'intero cliente, attribuita alle fatture già scadute a quella data">(storico)</span>}
                            {h.action_type === 'note' && h.notes && <span className="text-txt-secondary">{h.notes}</span>}
                          </div>
                        ))}
                      </div>
                    </td>
                  </tr>
                )}
                {openVerify.has(inv.id) && inv.verification && (
                  <tr key={`${inv.id}-verify`} className="bg-dark-surface/40">
                    <td colSpan={12} className="px-3 pb-3">
                      <VerifyDetail v={inv.verification} />
                      {/* Via d'uscita dal giallo: l'operatore che ha
                          controllato a mano lo registra qui (stesso
                          endpoint mark-reviewed dell'audit). */}
                      {inv.verification.level !== 'verified' && (
                        <div className="mt-2 flex flex-wrap items-center gap-2">
                          <button
                            onClick={() => handleRowToggleReviewed(inv)}
                            disabled={rowReviewActingId === inv.id}
                            className={`px-3 py-1.5 rounded-lg text-xs font-semibold transition-colors ${
                              rowReviewActingId === inv.id ? 'opacity-50 cursor-not-allowed' : ''
                            } ${
                              reviewedRows.has(inv.id)
                                ? 'bg-dark-surface text-txt-muted hover:text-txt-secondary'
                                : 'bg-accent-green/15 text-accent-green hover:bg-accent-green/25'
                            }`}
                          >
                            {rowReviewActingId === inv.id
                              ? '…'
                              : reviewedRows.has(inv.id) ? 'Annulla verifica' : 'Segna verificato'}
                          </button>
                          <span className="text-xs text-txt-muted">
                            {reviewedRows.has(inv.id)
                              ? 'Verificata a mano: l\'avviso è silenziato.'
                              : 'Hai controllato a mano che la fattura è del cliente giusto? Segnala verificata.'}
                          </span>
                        </div>
                      )}
                    </td>
                  </tr>
                )}
                </React.Fragment>
              ))}
            </tbody>
          </table>
        </div>

        {/* Action bar for selected invoices */}
        {selectedInvoices.size > 0 && (
          <div className="px-6 py-4 bg-accent-green/5 border-t border-accent-green/20">
            <div className="flex items-center justify-between">
              <div>
                <p className="text-sm font-medium text-accent-green">
                  {selectedInvoices.size} fattur{selectedInvoices.size === 1 ? 'a' : 'e'} selezionat{selectedInvoices.size === 1 ? 'a' : 'e'} — {formatCurrency(selectedTotal)}
                </p>
              </div>
              <div className="flex items-center gap-2 flex-wrap justify-end">
                {/* Canale del sollecito: Email/WhatsApp copiano i DATI delle fatture
                    selezionate e registrano il canale; Telefono registra soltanto. */}
                <button onClick={() => registerChannel('email_copy')} disabled={!canSollecitare || linkPending} className={`sc-btn-secondary text-sm font-bold min-w-[6.5rem] disabled:opacity-50 ${copiedChannel === 'email_copy' ? 'border-accent-green text-accent-green' : ''}`} title={linkPending ? 'Un attimo: preparo il link di pagamento' : canSollecitare ? 'Copia i dati delle fatture selezionate (solo quelle sollecitabili) e registra il sollecito via Email' : 'Nessuna fattura sollecitabile nella selezione'}>
                  {copiedChannel === 'email_copy' ? 'Copiato!' : 'Email'}
                </button>
                <button onClick={() => registerChannel('whatsapp_copy')} disabled={!canSollecitare || linkPending} className={`px-4 py-2 rounded-lg text-sm font-bold min-w-[7rem] disabled:opacity-50 ${copiedChannel === 'whatsapp_copy' ? 'bg-accent-green/30 text-accent-green' : 'bg-accent-green text-dark-bg hover:brightness-110'}`} title={linkPending ? 'Un attimo: preparo il link di pagamento' : canSollecitare ? 'Copia i dati delle fatture selezionate (solo quelle sollecitabili) e registra il sollecito via WhatsApp' : 'Nessuna fattura sollecitabile nella selezione'}>
                  {copiedChannel === 'whatsapp_copy' ? 'Copiato!' : 'WhatsApp'}
                </button>
                <button onClick={() => registerChannel('phone')} disabled={!canSollecitare} className="sc-btn-secondary text-sm font-bold disabled:opacity-50" title={canSollecitare ? 'Registra un sollecito telefonico sulle fatture selezionate sollecitabili (non copia nulla)' : 'Nessuna fattura sollecitabile nella selezione'}>
                  Telefono
                </button>
                <span className="w-px h-6 bg-dark-border mx-1" />
                <button
                  onClick={handleDownloadInvoicesZip}
                  disabled={pdfLoading}
                  className="sc-btn-primary text-sm font-bold disabled:opacity-50"
                >
                  {pdfLoading ? '...' : `Scarica ${selectedInvoices.size} Fattur${selectedInvoices.size === 1 ? 'a' : 'e'}`}
                </button>
                <button
                  onClick={handleDownloadPromemoria}
                  disabled={promemoria}
                  className="px-4 py-2 bg-accent-amber text-dark-bg rounded-lg text-sm font-bold hover:brightness-110 disabled:opacity-50"
                >
                  {promemoria ? '...' : 'Scarica Promemoria'}
                </button>
                <span className="w-px h-6 bg-dark-border mx-1" />
                {selectedList.some(i => !i.in_incasso && !i.suspect_bounce) && (
                  <button onClick={() => setAssegnoBar(assegnoBar ? null : { expected: '', note: '' })} className="px-3 py-2 bg-accent-teal/15 text-accent-teal rounded-lg text-sm font-medium hover:bg-accent-teal/25" title="Pagate con assegno da incassare (fatture selezionate)">
                    {selectedList.some(i => i.bounced_at) ? 'Nuovo assegno' : 'Assegno'}
                  </button>
                )}
                {selectedList.some(i => (i.in_incasso || i.suspect_bounce) && !i.paid_online) && (
                  <button onClick={() => markInsolutoMany(selectedList.filter(i => (i.in_incasso || i.suspect_bounce) && !i.paid_online))} className="px-3 py-2 bg-accent-red/15 text-accent-red rounded-lg text-sm font-bold hover:bg-accent-red/25" title="L'assegno è tornato indietro: le fatture tornano scadute SUBITO">
                    Insoluto
                  </button>
                )}
                {selectedList.some(i => i.in_incasso && !i.paid_online) && (
                  <button onClick={() => cancelAssegnoMany(selectedList.filter(i => i.in_incasso && !i.paid_online))} className="px-3 py-2 bg-dark-surface text-txt-muted rounded-lg text-sm hover:text-txt-primary" title="Annulla la registrazione dell'assegno (solo se fatta per errore)">
                    Annulla assegno
                  </button>
                )}
                {selectedList.some(i => i.suspect_bounce) && (
                  <button onClick={() => cancelAssegnoMany(selectedList.filter(i => i.suspect_bounce))} className="px-3 py-2 bg-dark-surface text-txt-muted rounded-lg text-sm hover:text-txt-primary" title="La riapertura su FatturaPro non è un insoluto (es. nota di credito)">
                    Non è insoluto
                  </button>
                )}
                <button onClick={() => handoverGroup(selectedList.map(i => i.id), selectedList)} className="px-3 py-2 bg-accent-red text-dark-bg rounded-lg text-sm font-bold hover:brightness-110" title="Consegna le fatture selezionate all'avvocato">
                  Consegna all'avvocato
                </button>
              </div>
            </div>
            {wantsLink && (
              <p className="mt-2 text-xs text-right min-h-[1rem]" data-testid="pay-link-status">
                {linkPending ? <span className="text-txt-muted">Preparo il link di pagamento…</span>
                  : payLink?.url ? <span className="text-accent-green">Link di pagamento pronto: entra nel testo di Email e WhatsApp.</span>
                    : <span className="text-accent-amber">Il link di pagamento non è arrivato: nel testo c&rsquo;è solo l&rsquo;IBAN. <button type="button" onClick={() => setLinkRound(x => x + 1)} className="underline underline-offset-2">Riprova</button></span>}
              </p>
            )}
            {assegnoBar && (
              <div className="mt-3 flex items-end gap-3 flex-wrap p-3 rounded-lg bg-dark-bg/60 border border-dark-border">
                <div className="text-xs text-txt-secondary">
                  Pagate con <strong className="text-txt-primary">assegno</strong> da incassare — {selectedList.filter(i => !i.in_incasso && !i.suspect_bounce).length === 1 ? '1 fattura selezionata' : `${selectedList.filter(i => !i.in_incasso && !i.suspect_bounce).length} fatture selezionate`}
                </div>
                <label className="text-xs text-txt-muted">Incasso previsto
                  <input type="date" value={assegnoBar.expected} onChange={e => setAssegnoBar({ ...assegnoBar, expected: e.target.value })}
                    className="ml-2 px-2 py-1 rounded bg-dark-bg border border-dark-border text-sm text-txt-primary" />
                </label>
                <label className="text-xs text-txt-muted flex-1 min-w-[16rem]">Nota
                  <input type="text" value={assegnoBar.note} placeholder="es. assegno n. 123, verrà incassato il …"
                    onChange={e => setAssegnoBar({ ...assegnoBar, note: e.target.value })}
                    className="ml-2 w-full max-w-md px-2 py-1 rounded bg-dark-bg border border-dark-border text-sm text-txt-primary" />
                </label>
                <button onClick={async () => { await registerAssegno(selectedList.filter(i => !i.in_incasso && !i.suspect_bounce).map(i => i.id), assegnoBar.expected || null, assegnoBar.note || null); setAssegnoBar(null) }} className="sc-btn-primary text-xs">Registra assegno</button>
                <button onClick={() => setAssegnoBar(null)} className="sc-btn-secondary text-xs">Chiudi</button>
                <p className="w-full text-[11px] text-txt-muted">La fattura esce dai solleciti e va in «In incasso»; l'importo dovuto NON viene azzerato e FatturaPro non viene toccato.</p>
              </div>
            )}
          </div>
        )}
      </div>

      {/* SEZIONE FATTURE NON SCADUTE: da pagare, ancora in termine. Qui non
          si sollecita: si imposta un PROMEMORIA che scatta prima della
          scadenza (o si copiano i dati per un avviso di cortesia). */}
      <div className="sc-card overflow-hidden">
        <div className="sc-card-header">
          <h2 className="text-base font-bold text-accent-blue">
            Fatture non scadute ({upcomingInvoices.length})
          </h2>
          <span className="text-xs text-txt-muted">Da pagare, ancora in termine: seleziona → Promemoria per farti avvisare prima della scadenza</span>
        </div>
        {upcomingInvoices.length === 0 ? (
          <p className="px-6 py-4 text-sm text-txt-muted">Nessuna fattura in scadenza.</p>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full">
              <thead className="bg-dark-surface border-b border-dark-border">
                <tr>
                  <th className="px-3 py-3 w-8">
                    <input type="checkbox" checked={remindable.length > 0 && upcomingSelected.length === remindable.length}
                      disabled={remindable.length === 0}
                      onChange={() => setSelectedUpcoming(upcomingSelected.length === remindable.length ? new Set() : new Set(remindable.map(i => i.id)))}
                      className="rounded border-dark-border bg-dark-bg" />
                  </th>
                  <th className="px-3 py-3 text-left text-xs font-semibold text-txt-label uppercase tracking-wider">Fattura</th>
                  <th className="px-3 py-3 text-left text-xs font-semibold text-txt-label uppercase tracking-wider">Fonte</th>
                  <th className="px-3 py-3 text-right text-xs font-semibold text-txt-label uppercase tracking-wider">Dovuto</th>
                  <th className="px-3 py-3 text-left text-xs font-semibold text-txt-label uppercase tracking-wider">Scadenza</th>
                  <th className="px-3 py-3 text-left text-xs font-semibold text-txt-label uppercase tracking-wider">Tra</th>
                  <th className="px-3 py-3 text-left text-xs font-semibold text-txt-label uppercase tracking-wider" title="Promemoria pre-scadenza impostato su questa fattura (si completa o si sposta dalla Pratica)">Promemoria</th>
                  <th className="px-3 py-3 text-center text-xs font-semibold text-txt-label uppercase tracking-wider">Stato</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-dark-border">
                {upcomingInvoices.map(inv => {
                  const rem = reminderOf(inv.id)
                  const days = daysToDue(inv)
                  return (
                    <tr key={inv.id} className={`hover:bg-dark-surface/50 ${selectedUpcoming.has(inv.id) ? 'bg-accent-blue/5' : ''}`}>
                      <td className="px-3 py-3">
                        <input type="checkbox" checked={selectedUpcoming.has(inv.id)} disabled={!canRemind(inv)} onChange={() => toggleUpcoming(inv.id)} className="rounded border-dark-border bg-dark-bg disabled:opacity-40"
                          title={!inv.due_date ? 'Senza scadenza: nessun promemoria possibile' : !canRemind(inv) ? 'Scade oggi: nessun promemoria possibile' : ''} />
                      </td>
                      <td className="px-3 py-3 text-sm font-medium text-txt-primary">{inv.invoice_number}</td>
                      <td className="px-3 py-3 text-sm"><span className="sc-badge text-xs bg-accent-blue/15 text-accent-blue">{inv.source_platform === 'fatturapro' ? 'FPro' : inv.source_platform}</span></td>
                      <td className="px-3 py-3 text-sm text-right font-medium text-txt-primary">{formatCurrency(inv.amount_due)}</td>
                      <td className="px-3 py-3 text-sm text-txt-secondary">
                        {formatDate(inv.due_date)}
                        {inv.due_date_source && inv.due_date_source !== 'real' && <span className="ml-1 text-[10px] text-txt-muted">stimata</span>}
                      </td>
                      <td className="px-3 py-3 text-sm">
                        {days === null ? <span className="text-txt-muted">—</span> : <span className={days <= 3 ? 'text-accent-amber font-medium' : 'text-txt-secondary'}>{days === 0 ? 'oggi' : `${days} gg`}</span>}
                      </td>
                      <td className="px-3 py-3 text-sm">
                        {rem ? (
                          <span className="sc-badge text-xs bg-accent-blue/15 text-accent-blue" title={rem.notes || ''}>Promemoria il {formatDate(rem.scheduled_date)}</span>
                        ) : (
                          <span className="text-txt-muted">—</span>
                        )}
                      </td>
                      <td className="px-3 py-3 text-sm text-center">
                        <span className={`${INVOICE_STATUS_COLORS[inv.status] || 'bg-[rgba(148,163,184,0.15)] text-txt-muted'} sc-badge text-xs`}>{inv.status === 'open' ? 'Da pagare' : inv.status}</span>
                      </td>
                    </tr>
                  )
                })}
              </tbody>
            </table>
          </div>
        )}
        {upcomingSelected.length > 0 && (
          <div className="p-4 border-t border-dark-border bg-dark-surface/50">
            <div className="flex items-center justify-between gap-4 flex-wrap">
              <div className="text-sm text-txt-secondary">
                {upcomingSelected.length === 1 ? '1 fattura selezionata' : `${upcomingSelected.length} fatture selezionate`} — {formatCurrency(upcomingSelected.reduce((sum, inv) => sum + (inv.amount_due || 0), 0))}
              </div>
              <div className="flex items-center gap-2 flex-wrap justify-end">
                <button onClick={() => reminderForm ? setReminderForm(null) : openReminderForm(upcomingSelected)} className="px-4 py-2 bg-accent-blue text-dark-bg rounded-lg text-sm font-bold hover:brightness-110" title="Imposta un promemoria che scatta PRIMA della scadenza delle fatture selezionate">
                  Promemoria
                </button>
                <button onClick={() => copyUpcomingData(upcomingSelected)} className={`sc-btn-secondary text-sm font-bold min-w-[7rem] ${copiedUpcoming ? 'border-accent-green text-accent-green' : ''}`} title="Copia i dati delle fatture selezionate (avviso di cortesia: NON è un sollecito e non viene registrato)">
                  {copiedUpcoming ? 'Copiato!' : 'Copia dati'}
                </button>
              </div>
            </div>
            {reminderForm && (
              <div className="mt-3 flex items-end gap-3 flex-wrap p-3 rounded-lg bg-dark-bg/60 border border-dark-border">
                <div className="text-xs text-txt-secondary">
                  Promemoria pre-scadenza — {upcomingSelected.length === 1 ? '1 fattura' : `${upcomingSelected.length} fatture`}{firstDueSel ? `, prima scadenza ${formatDate(firstDueSel)}: l'avviso deve precederla` : ''}
                </div>
                <label className="text-xs text-txt-muted">Avvisami il
                  <input type="date" value={reminderForm.date} min={todayISO} max={maxReminderDate}
                    onChange={e => setReminderForm({ ...reminderForm, date: e.target.value })}
                    className="ml-2 px-2 py-1 rounded bg-dark-bg border border-dark-border text-sm text-txt-primary" />
                </label>
                <label className="text-xs text-txt-muted flex-1 min-w-[16rem]">Nota
                  <input type="text" value={reminderForm.note} placeholder="es. chiamare per conferma del bonifico"
                    onChange={e => setReminderForm({ ...reminderForm, note: e.target.value })}
                    className="ml-2 w-full max-w-md px-2 py-1 rounded bg-dark-bg border border-dark-border text-sm text-txt-primary" />
                </label>
                <button onClick={() => setReminder(upcomingSelected)} disabled={!reminderForm.date || reminderSaving || (maxReminderDate && reminderForm.date > maxReminderDate)} className="sc-btn-primary text-xs disabled:opacity-50">{reminderSaving ? '...' : 'Imposta promemoria'}</button>
                <button onClick={() => setReminderForm(null)} className="sc-btn-secondary text-xs">Chiudi</button>
                <p className="w-full text-[11px] text-txt-muted">Il promemoria compare tra le attività del giorno scelto e nella Pratica qui sotto; la fattura NON viene sollecitata e lo stato del cliente non cambia.</p>
              </div>
            )}
          </div>
        )}
      </div>

      {/* Email automatiche: promemoria (giorno prima) e secondo avviso (7 giorni dopo) */}
      <ReminderEmailHistory customerId={customerId} />

      {/* SEZIONE FATTURE PAGATE */}
      {paidInvoices.length > 0 && (
        <div className="sc-card overflow-hidden">
          <div className="sc-card-header">
            <h2 className="text-base font-bold text-accent-green">
              Fatture Pagate ({paidInvoices.length})
            </h2>
            <span className="text-sm font-bold text-accent-green">{formatCurrency(totalPaid)}</span>
          </div>
          <div className="overflow-x-auto">
            <table className="w-full">
              <thead className="bg-dark-surface border-b border-dark-border">
                <tr>
                  <th className="px-3 py-3 text-left text-xs font-semibold text-txt-label uppercase tracking-wider">Fattura</th>
                  <th className="px-3 py-3 text-left text-xs font-semibold text-txt-label uppercase tracking-wider">Fonte</th>
                  <th className="px-3 py-3 text-right text-xs font-semibold text-txt-label uppercase tracking-wider">Importo</th>
                  <th className="px-3 py-3 text-left text-xs font-semibold text-txt-label uppercase tracking-wider">Scadenza</th>
                  <th className="px-3 py-3 text-center text-xs font-semibold text-txt-label uppercase tracking-wider">Stato</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-dark-border">
                {paidInvoices.map(inv => (
                  <tr key={inv.id} className="bg-accent-green/5 hover:bg-accent-green/10 transition-colors">
                    <td className="px-3 py-3 text-sm font-medium text-txt-primary">{inv.invoice_number}</td>
                    <td className="px-3 py-3 text-sm">
                      <span className={`sc-badge ${
                        inv.source_platform === 'fatturapro' ? 'bg-accent-purple/15 text-accent-purple' : 'bg-accent-teal/15 text-accent-teal'
                      }`}>
                        {inv.source_platform === 'fatturapro' ? 'FPro' : 'F24'}
                      </span>
                    </td>
                    <td className="px-3 py-3 text-sm text-right font-medium text-accent-green">{formatCurrency(inv.amount)}</td>
                    <td className="px-3 py-3 text-sm text-txt-secondary">{formatDate(inv.due_date)}</td>
                    <td className="px-3 py-3 text-sm text-center">
                      <span className="badge-paid sc-badge">Pagato</span>
                    </td>
                  </tr>
                ))}
              </tbody>
              <tfoot className="border-t-2 border-accent-green/30">
                <tr className="bg-accent-green/10">
                  <td colSpan="2" className="px-3 py-3 text-sm font-bold text-accent-green">Totale Incassato</td>
                  <td className="px-3 py-3 text-sm text-right font-bold text-accent-green">{formatCurrency(totalPaid)}</td>
                  <td colSpan="2"></td>
                </tr>
              </tfoot>
            </table>
          </div>
        </div>
      )}

      {/* ALLINEAMENTO CON FATTURAPRO: verifica per cliente (numeri, importi,
          saldi, stato SDI) e correzioni scelte dall'operatore. */}
      <div className="sc-card p-6">
        <div className="flex items-center justify-between gap-4 flex-wrap">
          <div>
            <h2 className="text-base font-bold text-txt-primary">Allineamento con FatturaPro</h2>
            <p className="text-xs text-txt-muted mt-1">Confronta le fatture di questo cliente con i documenti che FatturaPro gli intesta: numeri, importi, saldi e stato SDI (si registrano solo le consegnate / non consegnate).</p>
          </div>
          <button onClick={() => runFpVerify()} disabled={fpVerifyLoading} className="sc-btn-primary text-sm font-bold min-w-[13rem] disabled:opacity-50">
            {fpVerifyLoading ? 'Verifica in corso…' : 'Verifica con FatturaPro'}
          </button>
        </div>
        {fpVerify && (
          <div className="mt-4">
            {!fpVerify.complete && (
              <div className="mb-3 p-3 rounded-lg border border-accent-amber/40 bg-accent-amber/10 text-sm text-accent-amber">
                Lista FatturaPro incompleta o ricerca fallita: l'assenza di una fattura NON è una prova. Nessun annullamento per assenza viene proposto né accettato; riprova più tardi.
              </div>
            )}
            <div className="flex items-center gap-2 flex-wrap text-xs">
              <span className="text-txt-muted">{fpVerify.fatturapro_documents === 1 ? '1 documento' : `${fpVerify.fatturapro_documents} documenti`} su FatturaPro per «{(fpVerify.searched_names || []).join('», «')}»</span>
              {Object.entries(fpVerify.summary || {}).map(([k, n]) => {
                const row = (fpVerify.rows || []).find(r => r.verdict === k) || {}
                const tone = k === 'ok' ? 'bg-accent-green/15 text-accent-green' : row.fix ? 'bg-accent-amber/15 text-accent-amber' : 'bg-[rgba(148,163,184,0.15)] text-txt-muted'
                return <span key={k} className={`sc-badge text-xs ${tone}`}>{row.verdict_label || k}: {n}</span>
              })}
            </div>
            {(fpVerify.rows || []).filter(r => r.verdict !== 'ok').length === 0 ? (
              <p className="mt-3 text-sm text-accent-green">Tutto allineato: nessuna discrepanza con FatturaPro.</p>
            ) : (
              <div className="mt-3 overflow-x-auto">
                <table className="w-full">
                  <thead className="bg-dark-surface border-b border-dark-border">
                    <tr>
                      <th className="px-3 py-2 w-8"></th>
                      <th className="px-3 py-2 text-left text-xs font-semibold text-txt-label uppercase tracking-wider">Fattura</th>
                      <th className="px-3 py-2 text-left text-xs font-semibold text-txt-label uppercase tracking-wider">FatturaPro</th>
                      <th className="px-3 py-2 text-left text-xs font-semibold text-txt-label uppercase tracking-wider">Piattaforma</th>
                      <th className="px-3 py-2 text-left text-xs font-semibold text-txt-label uppercase tracking-wider">Verdetto</th>
                      <th className="px-3 py-2 text-left text-xs font-semibold text-txt-label uppercase tracking-wider">Correzione</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-dark-border">
                    {(fpVerify.rows || []).filter(r => r.verdict !== 'ok').map(r => (
                      <tr key={r.key} className="text-sm">
                        <td className="px-3 py-2">
                          {r.fix && !(r.verdict === 'inesistente' && !fpVerify.complete) && <input type="checkbox" checked={fpFixSel.has(r.key)} onChange={() => setFpFixSel(prev => { const n = new Set(prev); if (n.has(r.key)) n.delete(r.key); else n.add(r.key); return n })} className="rounded border-dark-border bg-dark-bg" />}
                        </td>
                        <td className="px-3 py-2 font-medium text-txt-primary">{r.invoice_number}{r.renumber_from && <span className="block text-[10px] text-txt-muted">in piattaforma: {r.renumber_from}</span>}</td>
                        <td className="px-3 py-2 text-txt-secondary">
                          {r.fatturapro ? `${r.fatturapro.state_label || r.fatturapro.state || '?'} · tot. ${formatCurrency(r.fatturapro.total)} · saldo ${formatCurrency(r.fatturapro.balance)}${r.fatturapro.date ? ` · ${formatDate(r.fatturapro.date)}` : ''}` : <span className="text-accent-red">non presente</span>}
                        </td>
                        <td className="px-3 py-2 text-txt-secondary">
                          {r.platform ? `${r.platform.status === 'paid' ? 'pagata' : r.platform.status === 'void' ? 'annullata' : r.platform.status === 'disputed' ? 'contestata' : 'aperta'} · imp. ${formatCurrency(r.platform.amount)} · residuo ${formatCurrency(r.platform.amount_due)}` : <span className="text-accent-amber">non presente</span>}
                        </td>
                        <td className="px-3 py-2"><span className="sc-badge text-xs bg-accent-amber/15 text-accent-amber">{r.verdict_label}</span></td>
                        <td className="px-3 py-2 text-txt-secondary">{r.fix ? FP_FIX_LABELS[r.fix] || r.fix : '—'}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
                <div className="mt-3 flex items-center gap-3 flex-wrap">
                  <button onClick={applyFpFixes} disabled={fpApplying || (fpVerify.rows || []).filter(r => r.fix && fpFixSel.has(r.key)).length === 0} className="px-4 py-2 bg-accent-amber text-dark-bg rounded-lg text-sm font-bold min-w-[12rem] hover:brightness-110 disabled:opacity-50">
                    {fpApplying ? 'Applico…' : (() => { const n = (fpVerify.rows || []).filter(r => r.fix && fpFixSel.has(r.key)).length; return n === 1 ? 'Applica 1 correzione' : `Applica ${n} correzioni` })()}
                  </button>
                  <span className="text-[11px] text-txt-muted">Le fatture annullate restano in archivio (mai cancellate) ma escono da scaduto, dovuto e recuperato.</span>
                </div>
              </div>
            )}
            {fpApplied && (
              <p className="mt-2 text-xs text-txt-secondary">
                Correzioni applicate: {fpApplied.applied.length}{fpApplied.applied.length ? ` (${fpApplied.applied.map(x => x.invoice_number).join(', ')})` : ''}
                {fpApplied.skipped.length ? ` · saltate: ${fpApplied.skipped.map(x => `${x.invoice_number} (${x.reason})`).join('; ')}` : ''}
              </p>
            )}
          </div>
        )}
        {(data.invoices?.voided || []).length > 0 && (
          <div className="mt-4">
            <p className="text-xs text-txt-muted mb-1">{data.invoices.voided.length === 1 ? '1 fattura annullata' : `${data.invoices.voided.length} fatture annullate`} — non valide su FatturaPro, fuori da tutti i conteggi (mai cancellate):</p>
            <ul className="text-xs text-txt-secondary space-y-0.5 border-l-2 border-dark-border pl-3">
              {data.invoices.voided.map(v => (
                <li key={v.id}><span className="font-medium text-txt-primary">{v.invoice_number}</span> · {formatCurrency(v.amount)}{v.issue_date ? ` · emessa ${formatDate(v.issue_date)}` : ''}{v.voided_at ? ` · annullata ${formatDate(v.voided_at)}` : ''}{v.void_reason ? ` — ${v.void_reason}` : ''}</li>
              ))}
            </ul>
          </div>
        )}
      </div>

      {/* PRATICA: todo pendenti e azioni sul CLIENTE non legate a fatture.
          Il registro (solleciti, canali, note) sta nelle righe delle fatture. */}
      <div className="sc-card p-6">
        <div className="flex items-center justify-between mb-4 gap-4 flex-wrap">
          <h2 className="text-base font-bold text-txt-primary">Pratica</h2>
          <span className="text-xs text-txt-muted">I solleciti si registrano dalla tabella sopra (seleziona le fatture → Email / WhatsApp / Telefono).</span>
        </div>

        {/* Lawyer suggestion banner */}
        {shouldSuggestLawyer && data.recovery_status !== 'lawyer' && data.recovery_status !== 'archived' && (
          <div className="mb-4 bg-accent-red/10 border-2 border-accent-red/30 rounded-lg p-4 flex items-center justify-between">
            <div>
              <p className="text-sm font-bold text-accent-red">Suggerimento: passare all'Avvocato</p>
              <p className="text-xs text-accent-red/70 mt-1">
                Sono state effettuate {contactActionCount} azioni di contatto senza esito. Si consiglia di procedere con l'avvocato.
              </p>
            </div>
            <button
              onClick={() => handleAction('lawyer')}
              disabled={actionLoading}
              className="px-5 py-2 bg-accent-red text-dark-bg rounded-lg text-sm font-bold hover:brightness-110 disabled:opacity-50 shrink-0"
            >
              Passa ad Avvocato
            </button>
          </div>
        )}


        {/* Prossime azioni pianificate (todo della pratica) */}
        {(data.pending_actions || []).length > 0 && (
          <div className="mb-4 border-l-2 border-dark-border pl-4 space-y-2">
            {(data.pending_actions || []).map(p => (
              <div key={p.id} className="flex items-center gap-2 flex-wrap text-sm">
                <span className="font-medium text-txt-primary">{p.label}</span>
                {editingDateActionId === p.id ? (
                  <>
                    <input type="date" value={editingDateValue} onChange={(e) => setEditingDateValue(e.target.value)} className="text-xs bg-dark-surface border border-dark-border rounded px-2 py-1 text-txt-primary" autoFocus />
                    <button onClick={() => handleRescheduleAction(p.id, editingDateValue)} disabled={!editingDateValue} className="text-xs bg-accent-teal/20 text-accent-teal px-2 py-0.5 rounded hover:bg-accent-teal/30 disabled:opacity-40">Salva</button>
                    <button onClick={() => { setEditingDateActionId(null); setEditingDateValue('') }} className="text-xs text-txt-muted hover:text-txt-primary">Annulla</button>
                  </>
                ) : (
                  <span className="text-xs text-accent-teal cursor-pointer hover:underline" title="Clicca per modificare la data"
                        onClick={() => { setEditingDateActionId(p.id); setEditingDateValue(p.scheduled_date?.split('T')[0] || '') }}>
                    pianificata per {formatDate(p.scheduled_date)}
                  </span>
                )}
                {p.action_type === 'reminder' ? (
                  <button onClick={() => handleCompleteAction(p.id, 'contacted')} className="text-xs bg-accent-green/10 text-accent-green px-2 py-0.5 rounded border border-accent-green/20 hover:bg-accent-green/20" title="Cliente avvisato: chiude il promemoria">Fatto</button>
                ) : completingAction === p.id ? (
                  <div className="flex items-center gap-1 flex-wrap">
                    {Object.entries(OUTCOME_LABELS).map(([key, label]) => (
                      <button key={key} onClick={() => handleCompleteAction(p.id, key)} className={`text-xs px-2 py-0.5 rounded border border-dark-border ${OUTCOME_COLORS[key] || 'bg-[rgba(148,163,184,0.15)] text-txt-muted'} hover:opacity-80`}>{label}</button>
                    ))}
                    <button onClick={() => setCompletingAction(null)} className="text-xs text-txt-muted ml-1">Annulla</button>
                  </div>
                ) : (
                  <button onClick={() => setCompletingAction(p.id)} className="text-xs bg-accent-green/10 text-accent-green px-2 py-0.5 rounded border border-accent-green/20 hover:bg-accent-green/20">Completa</button>
                )}
                {p.notes && <span className="text-xs text-txt-muted">{p.notes}</span>}
              </div>
            ))}
          </div>
        )}

        {/* Azioni sul CLIENTE già compiute (attese, archiviazioni, note, esiti
            dei todo): senza elenco sarebbero dati invisibili. */}
        {(data.client_actions || []).filter(a => !a.cancelled).length > 0 && (
          <details className="mb-4 text-sm">
            <summary className="cursor-pointer text-txt-secondary hover:text-txt-primary">
              Azioni sul cliente ({(data.client_actions || []).filter(a => !a.cancelled).length})
            </summary>
            <div className="mt-2 border-l-2 border-dark-border pl-4 space-y-1 max-h-64 overflow-y-auto">
              {[...(data.client_actions || [])].filter(a => !a.cancelled).reverse().map(a => (
                <div key={a.id} className="flex items-center gap-2 flex-wrap text-xs">
                  <span className="text-txt-muted w-20">{formatDate(a.completed_at || a.created_at)}</span>
                  <span className="font-medium text-txt-primary">{a.label}</span>
                  {a.outcome && <span className={`px-1.5 py-0.5 rounded ${OUTCOME_COLORS[a.outcome] || 'bg-[rgba(148,163,184,0.15)] text-txt-muted'}`}>{OUTCOME_LABELS[a.outcome] || a.outcome}</span>}
                  {a.notes && <span className="text-txt-secondary">{a.notes}</span>}
                </div>
              ))}
            </div>
          </details>
        )}

        {/* REGISTRA AZIONE */}
        <div className="mb-4">
          <div className="flex flex-wrap gap-3 items-center">
            <button
              onClick={() => handleAction('lawyer')}
              disabled={actionLoading}
              className="px-4 py-2 bg-accent-red text-dark-bg rounded-lg text-sm font-medium hover:brightness-110 disabled:opacity-50"
            >
              {actionLoading ? '...' : 'Avvocato'}
            </button>
            <button
              onClick={() => handleAction('wait')}
              disabled={actionLoading}
              className="px-4 py-2 bg-accent-purple text-dark-bg rounded-lg text-sm font-medium hover:brightness-110 disabled:opacity-50"
            >
              {actionLoading ? '...' : 'Attendi'}
            </button>
            <button
              onClick={() => handleAction('archive')}
              disabled={actionLoading}
              className="px-4 py-2 bg-slate-500 text-dark-bg rounded-lg text-sm font-medium hover:brightness-110 disabled:opacity-50"
            >
              {actionLoading ? '...' : 'Archivia'}
            </button>
            <button
              onClick={() => setShowNoteInput(!showNoteInput)}
              className="sc-btn-secondary"
            >
              + Nota
            </button>
          </div>
        </div>

        {/* Date picker modal for action scheduling */}
        {showDatePicker && (
          <div className="mb-4 sc-card p-4 border-2 border-accent-teal/30 bg-accent-teal/5">
            <p className="text-sm font-bold text-txt-primary mb-3">
              Quando vuoi ricontattare questo cliente?
            </p>
            <div className="flex flex-wrap items-end gap-3">
              <div>
                <label className="text-xs text-txt-label block mb-1">Data prossimo sollecito</label>
                <input
                  type="date"
                  value={scheduledDate}
                  onChange={(e) => setScheduledDate(e.target.value)}
                  className="sc-input"
                />
              </div>
              <div className="flex gap-2">
                {[7, 14, 30].map(d => (
                  <button
                    key={d}
                    onClick={() => {
                      const dt = new Date()
                      dt.setDate(dt.getDate() + d)
                      setScheduledDate(toISODateLocal(dt))
                    }}
                    className="px-3 py-2 rounded-lg text-xs font-medium bg-dark-surface text-txt-secondary hover:bg-dark-border transition-colors"
                  >
                    +{d}gg
                  </button>
                ))}
              </div>
              <div className="flex-1" />
              <button
                onClick={() => handleAction(pendingActionType)}
                disabled={!scheduledDate || actionLoading}
                className="px-5 py-2 bg-accent-teal text-dark-bg rounded-lg text-sm font-bold hover:brightness-110 disabled:opacity-50"
              >
                {actionLoading ? '...' : 'Conferma'}
              </button>
              <button
                onClick={() => { setShowDatePicker(false); setPendingActionType(null) }}
                className="px-4 py-2 text-sm text-txt-muted hover:text-txt-primary"
              >
                Annulla
              </button>
            </div>
          </div>
        )}

        {/* Note input */}
        {showNoteInput && (
          <div className="mb-4 flex gap-2">
            <input
              type="text"
              value={actionNotes}
              onChange={(e) => setActionNotes(e.target.value)}
              placeholder="Note sull'azione..."
              className="sc-input flex-1"
            />
            <button
              onClick={() => handleAction('note')}
              disabled={!actionNotes || actionLoading}
              className="sc-btn-secondary disabled:opacity-50"
            >
              Salva Nota
            </button>
          </div>
        )}

      </div>

      {/* SEZIONE 3: RIEPILOGO */}
      <div className="sc-card p-6">
        <h2 className="text-base font-bold text-txt-primary mb-4">Riepilogo</h2>

        <div className="grid grid-cols-1 md:grid-cols-3 gap-4">
          <div className="border border-dark-border rounded-lg p-4">
            <p className="text-xs text-txt-muted mb-1">Stato Recupero</p>
            <span className={`${STATUS_COLORS[data.recovery_status] || STATUS_COLORS.idle} sc-badge text-sm`}>
              {STATUS_LABELS[data.recovery_status] || 'Da Gestire'}
            </span>
          </div>
          <div className="border border-dark-border rounded-lg p-4">
            <p className="text-xs text-txt-muted mb-1">Prossima Azione</p>
            {data.next_action_date ? (
              <div>
                <p className="text-sm font-medium text-txt-primary">
                  {ACTION_LABELS[data.next_action_type] || data.next_action_type || '-'}
                </p>
                <p className="text-xs text-accent-teal">{formatDate(data.next_action_date)}</p>
              </div>
            ) : (
              <p className="text-sm text-txt-muted">Nessuna pianificata</p>
            )}
          </div>
          <div className="border border-dark-border rounded-lg p-4">
            <p className="text-xs text-txt-muted mb-1">Azioni Effettuate</p>
            <p className="text-xl font-bold text-txt-primary">{data.recovery_actions?.length || 0}</p>
          </div>
        </div>

        {/* Financial summary */}
        <div className="mt-4 grid grid-cols-1 md:grid-cols-3 gap-4">
          <div className="border border-accent-red/20 rounded-lg p-4 bg-accent-red/5">
            <p className="text-xs text-accent-red mb-1">Scaduto</p>
            <p className="text-lg font-bold text-accent-red">{formatCurrency(totalOverdue)}</p>
            <p className="text-xs text-accent-red/60">{overdueInvoices.length} fatture</p>
          </div>
          <div className="border border-accent-blue/20 rounded-lg p-4 bg-accent-blue/5">
            <p className="text-xs text-accent-blue mb-1">Totale Dovuto</p>
            <p className="text-lg font-bold text-accent-blue">{formatCurrency(data.invoices?.total_due || 0)}</p>
            <p className="text-xs text-accent-blue/60">{allUnpaid.length} fattur{allUnpaid.length === 1 ? 'a non pagata' : 'e non pagate'}</p>
            {(() => {
              const notOverdue = allUnpaid.filter(inv => (inv.days_overdue || 0) <= 0 && inv.due_date)
              if (notOverdue.length > 0) {
                const nearest = notOverdue.sort((a, b) => a.due_date.localeCompare(b.due_date))[0]
                return (
                  <p className="text-xs text-accent-teal mt-1">
                    Prossima scadenza: <span className="font-medium">{formatDate(nearest.due_date)}</span>
                    <span className="text-accent-teal/60"> (tra {Math.abs(nearest.days_overdue)}gg)</span>
                  </p>
                )
              }
              return null
            })()}
          </div>
          <div className="border border-accent-green/20 rounded-lg p-4 bg-accent-green/5">
            <p className="text-xs text-accent-green mb-1">Pagato</p>
            <p className="text-lg font-bold text-accent-green">{formatCurrency(totalPaid)}</p>
            <p className="text-xs text-accent-green/60">
              {paidInvoices.length} fattur{paidInvoices.length === 1 ? 'a pagata' : 'e pagate'}
            </p>
          </div>
        </div>

        {/* Quick actions */}
        <div className="mt-4 pt-4 border-t border-dark-border flex flex-wrap gap-2">
          {selectedInvoices.size > 0 && (
            <>
              <button
                onClick={handleDownloadInvoicesZip}
                disabled={pdfLoading}
                className="sc-btn-primary text-sm font-medium disabled:opacity-50"
              >
                {pdfLoading ? '...' : `Scarica ${selectedInvoices.size} Fattur${selectedInvoices.size === 1 ? 'a' : 'e'}`}
              </button>
              <button
                onClick={handleDownloadPromemoria}
                disabled={promemoria}
                className="px-4 py-2 bg-accent-amber text-dark-bg rounded-lg text-sm font-medium hover:brightness-110 disabled:opacity-50"
              >
                {promemoria ? '...' : 'Promemoria'}
              </button>

            </>
          )}
          <button
            onClick={() => navigate('/customers')}
            className="sc-btn-secondary text-sm font-medium"
          >
            Torna alla Lista
          </button>
        </div>
      </div>
    </div>
  )
}
