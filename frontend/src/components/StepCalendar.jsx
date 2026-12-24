import React, { useCallback, useEffect, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import client from '../api/client'
import AgentBadges from './AgentBadges'
import { fmtDate, fmtEur, invoiceLabel } from '../utils/messages'
import {
  addDays, capital, countLabel, dayNumber, daysBetween, longDay, nextWorkday, shortDay, sumDue, todayIso,
} from '../utils/steps'

// Calendario delle attività: ogni voce dice chi, cosa e su quante fatture.
// Cliccando un giorno si legge cosa è stato fatto, cosa ci si aspetta e si
// riprendono proprio quelle fatture.

const WEEKDAYS = ['lun', 'mar', 'mer', 'gio', 'ven', 'sab', 'dom']
const MONTHS = ['Gennaio', 'Febbraio', 'Marzo', 'Aprile', 'Maggio', 'Giugno', 'Luglio', 'Agosto', 'Settembre', 'Ottobre', 'Novembre', 'Dicembre']
const PILL = {
  todo: 'bg-[#93c5fd] text-dark-bg border border-[#93c5fd]',
  late: 'bg-[#fca5a5] text-dark-bg border border-[#fca5a5]',
  done: 'bg-[#15302a] text-[#bbf7d0] border border-[#2f7a52]',
  due: 'text-[#fcd34d] border border-dashed border-[#b58a1d]',
}
const MOVABLE = ['first_contact', 'second_contact', 'lawyer']
const MAX_PILLS = 3

const countOf = (a) => (a.whole_customer ? (a.overdue_count ? countLabel(a.overdue_count) : '') : a.invoices.length ? countLabel(a.invoices.length) : '')
const mentionOf = (a) => {
  const soon = (a.upcoming || []).reduce((s, u) => s + u.count, 0)
  const other = a.other_overdue?.count || 0
  const text = [other ? `${countLabel(other, 'scaduta', 'scadute')} (${fmtEur(a.other_overdue.total)})` : '',
    soon ? `${soon} in scadenza` : ''].filter(Boolean).join(' e ')
  return text && `${(other || soon) === 1 ? 'Altra' : 'Altre'} ${text}`
}

function Pill({ kind, who, what, count }) {
  return (
    <span className={`hidden sm:block w-full px-1.5 py-1 rounded-md text-xs leading-snug text-left ${PILL[kind]}`}>
      <span className="block truncate font-semibold">{who}</span>
      <span className="block truncate">{what}</span>
      {count && <span className="block truncate">{count}</span>}
    </span>
  )
}

function Fact({ label, children }) {
  return (
    <div>
      <p className="text-[13px] text-txt-secondary">{label}</p>
      <p className="text-sm text-txt-primary">{children}</p>
    </div>
  )
}

function InvoiceRows({ invoices, today }) {
  if (!invoices.length) return null
  return (
    <ul className="text-sm divide-y divide-dark-border/70">
      {invoices.map((i) => {
        const n = i.due_date ? daysBetween(i.due_date, today) : null
        return (
          <li key={i.id} className="flex items-baseline justify-between gap-3 py-1.5">
            <span className="text-txt-primary font-medium">{invoiceLabel(i.invoice_number)}</span>
            <span className="flex-1 text-txt-secondary text-[13px]">
              {i.status === 'paid' ? 'pagata' : n === null ? '' : n > 0 ? `scaduta da ${countLabel(n, 'giorno', 'giorni')}` : `scade il ${fmtDate(i.due_date)}`}
            </span>
            <span className="tabular-nums text-txt-primary">{fmtEur(i.amount_due)}</span>
          </li>
        )
      })}
    </ul>
  )
}

function ActionCard({ a, day, today, busy, onMove, onOpen }) {
  const todo = a.kind === 'todo'
  const late = todo && day < today
  const step = MOVABLE.includes(a.action_type)
  const paid = todo && a.paid_count > 0
  const button = 'min-h-[40px] px-3 rounded-lg text-sm disabled:opacity-50'
  return (
    <article className={`p-4 rounded-[10px] border flex flex-col gap-3 ${todo ? (late ? 'bg-accent-red/10 border-accent-red/60' : 'bg-[#17324a] border-[#3f7cb4]') : 'bg-dark-surface border-[#2f5a45]'}`} data-testid="day-card">
      <div>
        <p className={`text-[13px] font-semibold ${todo ? (late ? 'text-[#fca5a5]' : 'text-[#a8d0fb]') : 'text-[#86efac]'}`}>{todo ? (late ? 'Da fare, in ritardo' : 'Da fare') : 'Fatto'}</p>
        <h4 className="font-semibold text-txt-primary flex items-center gap-2 flex-wrap">
          <button type="button" onClick={() => onOpen(a)} className="text-left hover:underline">{a.customer_name}: {a.title === 'WhatsApp' ? a.title : a.title.toLowerCase()}</button>
          <AgentBadges agents={a.agents} />
        </h4>
      </div>
      {a.whole_customer && a.overdue_count > 0 && <p className="text-sm text-txt-secondary">Riguarda tutte le scadute del cliente: {countLabel(a.overdue_count)}, {fmtEur(a.total_overdue)}.</p>}
      <InvoiceRows invoices={a.invoices} today={today} />
      {todo && step && (
        <Fact label="Cosa è stato fatto">
          {a.origin ? `${capital(shortDay(a.origin.date))}: ${a.origin.title}${a.origin.mentioned ? `, con un cenno ad altre ${a.origin.mentioned}` : ''}.${a.origin.note ? ` ${a.origin.note}` : ''}` : 'Nessun contatto finora su queste fatture.'}
        </Fact>
      )}
      {todo && step && a.invoices.length > 0 && !a.title.startsWith('Sentire') && (
        <Fact label="Cosa ci aspettiamo">
          Il pagamento di {fmtEur(sumDue(a.invoices))} entro questo giorno. Se arriva, il promemoria si chiude da solo.{paid ? ` ${a.paid_count === 1 ? 'Una fattura è già stata pagata' : `${a.paid_count} fatture sono già state pagate`}.` : ''}
        </Fact>
      )}
      {todo && step && !a.whole_customer && mentionOf(a) && <Fact label="A margine, dello stesso cliente">{mentionOf(a)}</Fact>}
      {!todo && a.mentioned && <Fact label="Citate nel messaggio">Altre {a.mentioned}</Fact>}
      {a.note && !a.note.startsWith('Auto-pianificata') && <Fact label="Nota">{a.note}</Fact>}
      <div className="flex flex-wrap gap-2">
        {todo && step ? (
          <>
            <button type="button" onClick={() => onOpen(a)} className={`${button} bg-accent-teal text-dark-bg font-semibold hover:brightness-110`}>{a.invoices.length === 1 ? 'Riprendi questa fattura' : a.invoices.length ? 'Riprendi queste fatture' : 'Apri la scheda'}</button>
            {[1, 7].map((n) => (
              <button key={n} type="button" disabled={busy} onClick={() => onMove(a, day, n)} className={`${button} border border-[#3b5166] text-txt-primary hover:border-accent-teal`}>Sposta di {countLabel(n, 'giorno', 'giorni')}</button>
            ))}
          </>
        ) : (
          <button type="button" onClick={() => onOpen(a)} className={`${button} border border-[#3b5166] text-txt-primary hover:border-accent-teal`}>Apri la scheda</button>
        )}
      </div>
    </article>
  )
}

export default function StepCalendar({ focusDay = null }) {
  const navigate = useNavigate()
  const today = todayIso()
  const [day, setDay] = useState(focusDay || today)
  const [month, setMonth] = useState((focusDay || today).slice(0, 7))
  const [data, setData] = useState(null)
  const [error, setError] = useState(null)
  const [busy, setBusy] = useState(false)

  const load = useCallback(async (ym) => {
    try {
      const [year, m] = ym.split('-').map(Number)
      const res = await client.get('/dashboard/calendar', { params: { year, month: m } })
      setData(res.data)
      setError(null)
    } catch (err) {
      console.error('Error fetching calendar:', err)
      setError('Il calendario non si è caricato.')
    }
  }, [])
  useEffect(() => { load(month) }, [month, load])

  const goTo = (d) => { setDay(d); setMonth(d.slice(0, 7)) }
  const shift = (n) => {
    const d = n > 0 ? addDays(`${month}-28`, 4) : addDays(`${month}-01`, -1)
    setMonth(d.slice(0, 7))
  }
  const open = (a) => {
    const ids = a.kind === 'todo' && MOVABLE.includes(a.action_type) ? a.invoices.map((i) => i.id) : []
    navigate(`/customers/${a.customer_id}${ids.length ? `?fatture=${ids.join(',')}` : ''}`)
  }
  const move = async (a, from, n) => {
    const target = nextWorkday(addDays(from < today ? today : from, n))
    setBusy(true)
    try {
      await client.patch(`/recovery/customers/${a.customer_id}/actions/${a.id}/reschedule`, null, { params: { new_date: target } })
      if (target.slice(0, 7) === month) await load(month)
      goTo(target)
    } catch (err) {
      alert(err.response?.data?.detail || 'Spostamento non riuscito')
    } finally {
      setBusy(false)
    }
  }

  const rank = (a) => (a.kind === 'todo' ? 0 : 1)
  const onDay = (d) => [...(data?.days?.[d] || [])].sort((x, y) => rank(x) - rank(y))
  const dueOn = (d) => data?.due?.[d]
  const cells = data ? Array.from({ length: daysBetween(data.start, data.end) + 1 }, (_, k) => addDays(data.start, k)) : []
  const [year, m] = month.split('-').map(Number)
  const cards = onDay(day)
  const due = dueOn(day)
  const arrow = 'w-10 h-10 rounded-lg text-txt-secondary hover:bg-dark-cardHover font-bold'

  return (
    <div className="sc-card p-4 sm:p-6" id="calendario" data-testid="calendar">
      <div className="flex items-center justify-between flex-wrap gap-3">
        <div>
          <h2 className="text-base font-bold text-txt-primary">Calendario attività</h2>
          {data?.overdue_count > 0 && <p className="text-sm text-[#fca5a5] mt-0.5">{data.overdue_count === 1 ? '1 attività passata è ancora da fare' : `${data.overdue_count} attività passate sono ancora da fare`}</p>}
        </div>
        <div className="flex items-center gap-1">
          <button type="button" onClick={() => shift(-1)} aria-label="Mese precedente" className={arrow}>&lsaquo;</button>
          <span className="text-base font-semibold text-txt-primary min-w-[150px] text-center">{MONTHS[m - 1]} {year}</span>
          <button type="button" onClick={() => shift(1)} aria-label="Mese successivo" className={arrow}>&rsaquo;</button>
          {month !== today.slice(0, 7) && <button type="button" onClick={() => goTo(today)} className="sc-btn-secondary text-sm">Oggi</button>}
        </div>
      </div>

      {error && <p className="mt-3 text-sm text-accent-red">{error} <button type="button" onClick={() => load(month)} className="underline">Riprova</button></p>}
      {!data && !error && <p className="text-txt-muted text-center py-8">Caricamento calendario…</p>}
      {data && (
        <div className="mt-4 grid grid-cols-1 xl:grid-cols-[minmax(0,1fr)_400px] gap-5 items-start">
          <div className="min-w-0">
            <div className="grid grid-cols-7 gap-1 mb-1">
              {WEEKDAYS.map((d) => <div key={d} className="text-center text-[13px] text-txt-secondary">{d}</div>)}
            </div>
            <div className="grid grid-cols-7 gap-1">
              {cells.map((d) => {
                const items = onDay(d), dd = dueOn(d), on = d === day, inMonth = d.slice(0, 7) === month
                const shown = items.length > MAX_PILLS ? items.slice(0, MAX_PILLS - 1) : items
                const total = items.length + (dd ? 1 : 0)
                return (
                  <button key={d} type="button" onClick={() => setDay(d)} aria-pressed={on} aria-label={`${longDay(d)}${total ? `, ${countLabel(items.length, 'attività', 'attività')}` : ''}`}
                    className={`min-w-0 min-h-[64px] sm:min-h-[108px] px-1.5 py-2 rounded-lg flex flex-col items-start gap-1.5 text-left border ${on ? 'border-accent-teal ring-1 ring-accent-teal' : 'border-dark-border hover:border-[#3b5166]'} ${inMonth ? 'bg-dark-card' : 'bg-[#131e28]'}`}>
                    <span className={`text-[13px] ${d === today ? 'font-bold text-[#5eead4]' : inMonth ? 'text-slate-300' : 'text-[#8093a5]'}`}>{d === today ? 'oggi ' : ''}{dayNumber(d)}</span>
                    {shown.map((a) => <Pill key={a.id} kind={a.kind === 'done' ? 'done' : d < today ? 'late' : 'todo'} who={a.customer_name} what={a.title} count={countOf(a)} />)}
                    {items.length > shown.length && <span className="hidden sm:block text-xs text-slate-300">e altre {items.length - shown.length}</span>}
                    {dd && <Pill kind="due" who={dd.customers.length === 1 ? dd.customers[0].customer_name : countLabel(dd.customers.length, 'cliente', 'clienti')} what={dd.count === 1 ? 'Scade' : 'Scadono'} count={countLabel(dd.count)} />}
                    {total > 0 && <span className="sm:hidden flex gap-1 flex-wrap">
                      {items.slice(0, 4).map((a) => <span key={a.id} className={`w-2 h-2 rounded-full ${a.kind === 'done' ? 'bg-accent-green' : d < today ? 'bg-accent-red' : 'bg-accent-blue'}`} />)}
                      {dd && <span className="w-2 h-2 rounded-full bg-accent-amber" />}
                    </span>}
                  </button>
                )
              })}
            </div>
            <div className="mt-3 flex items-center gap-x-5 gap-y-2 flex-wrap text-[13px] text-txt-secondary">
              {[['todo', 'Da fare'], ['late', 'In ritardo'], ['done', 'Fatto'], ['due', 'Fatture che scadono']].map(([k, label]) => (
                <span key={k} className="flex items-center gap-1.5"><span className={`w-5 h-3 rounded ${PILL[k]}`} />{label}</span>
              ))}
            </div>
          </div>

          <section className="min-w-0 flex flex-col gap-3 xl:max-h-[760px] xl:overflow-y-auto" aria-label="Dettaglio del giorno" data-testid="day-detail">
            <h3 className="text-lg font-semibold text-txt-primary">{capital(longDay(day))}</h3>
            {cards.length === 0 && !due && <p className="text-sm text-txt-secondary">Niente in calendario per questo giorno.</p>}
            {cards.map((a) => <ActionCard key={a.id} a={a} day={day} today={today} busy={busy} onMove={move} onOpen={open} />)}
            {due && (
              <article className="p-4 rounded-[10px] border border-[#6b5a24] bg-dark-surface flex flex-col gap-2">
                <p className="text-[13px] font-semibold text-[#fcd34d]">Scadenza</p>
                <h4 className="font-semibold text-txt-primary">{countLabel(due.count)} in scadenza, {fmtEur(due.total)}</h4>
                <ul className="text-sm divide-y divide-dark-border/70">
                  {due.customers.map((c) => (
                    <li key={c.customer_id}><button type="button" onClick={() => navigate(`/customers/${c.customer_id}`)} className="w-full flex items-baseline justify-between gap-3 py-1.5 text-left hover:text-accent-teal">
                      <span className="flex-1 min-w-0 truncate text-txt-primary">{c.customer_name}</span>
                      <span className="text-[13px] text-txt-secondary">{countLabel(c.count)}</span>
                      <span className="tabular-nums">{fmtEur(c.total)}</span>
                    </button></li>
                  ))}
                </ul>
              </article>
            )}
          </section>
        </div>
      )}
    </div>
  )
}
