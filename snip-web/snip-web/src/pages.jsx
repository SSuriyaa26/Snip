import { useEffect, useState } from 'react'
import { Link, useNavigate, useParams } from 'react-router-dom'
import { api, apiBlob } from './api'
import { Modal, Pager, State, Table, cap, fmt, useData, useUser } from './ui'

const coord = u => u.role === 'coordinator' || u.role === 'admin'
const canEdit = (u, l) => coord(u) || (u.role === 'member' && l.owner_id === u.id)

export function Workspaces({ pick }) {
  const [page, setPage] = useState(1)
  const u = useUser(), q = useData(`/workspaces?page=${page}`)
  const banner = coord(u)
    ? `You see every workspace in ${u.tenant_name}. You can create workspaces and add Members and Viewers to them.`
    : u.role === 'viewer'
      ? <>You have <b>view access</b>: you can see workspaces you&rsquo;ve been added to and their links. You can&rsquo;t create or change anything.</>
      : `You're in ${q.data?.total ?? q.data?.length ?? 0} of ${u.tenant_name}'s workspaces. Only coordinators create workspaces — ask a coordinator to add you to another.`
  return <>
    <div className="head">
      <div><h1>Workspaces</h1><span className="sub">{coord(u) ? `${q.data?.total ?? q.data?.length ?? 0} workspaces in ${u.tenant_name}` : 'Workspaces you’ve been added to'}</span></div>
      {coord(u) && <Link className="btn primary" to="/workspaces/new">+ New workspace</Link>}
    </div>
    <div className="banner">{banner}</div>
    <State q={q}>{d => {
      const list = d.items ?? d
      return <>
        <div className="ws-grid">{list.map(w => <div className="card" key={w.id}>
          <h2>{w.name}</h2>
          {w.description || 'No description provided.'}
          <p><b>{w.link_count}</b> links &nbsp; <b>{w.member_count}</b> people</p>
          <div className="row">
            <Link to="/links" onClick={() => pick(w.id)}>Open links &rarr;</Link>
            {coord(u) && <Link to={`/people/${w.id}`} onClick={() => pick(w.id)}>Manage people &rarr;</Link>}
          </div>
        </div>)}</div>
        <Pager data={d} page={page} onPage={setPage} />
      </>
    }}</State>
  </>
}

export function NewWorkspace({ pick, reloadSpaces }) {
  const u = useUser(), nav = useNavigate(), users = useData('/users?page_size=100')
  const [name, setName] = useState(''), [desc, setDesc] = useState(''), [search, setSearch] = useState(''), [ids, setIds] = useState([]), [err, setErr] = useState(''), [busy, setBusy] = useState(false)
  const toggle = id => setIds(x => x.includes(id) ? x.filter(v => v !== id) : [...x, id])
  async function submit(e) {
    e.preventDefault(); setErr(''); setBusy(true)
    try {
      const created = await api('/workspaces', 'POST', { name, description: desc, member_ids: ids })
      pick(created.id); reloadSpaces(); nav('/links')
    } catch (ex) { setErr(ex.message) } finally { setBusy(false) }
  }
  return <>
    <Link to="/workspaces">&larr; Workspaces</Link>
    <div className="head"><div><h1>New workspace</h1><span className="sub">A workspace groups links and people for one team or project.</span></div></div>
    <form className="split" onSubmit={submit}>
      <div className="split-main">
        <div className="card" style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
          <b>Details</b>
          <label className="field">Name<input required value={name} onChange={e => setName(e.target.value)} placeholder="Pongal Campaign 2027" /></label>
          <label className="field">Description<input value={desc} onChange={e => setDesc(e.target.value)} placeholder="What links live in this workspace" /></label>
        </div>
        <div className="card" style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
          <b>People</b>
          <label className="field">Add people<input value={search} onChange={e => setSearch(e.target.value)} placeholder={`Search @${u.tenant_domain} people to add`} /></label>
          <State q={users}>{d => <>{(d.items ?? d).filter(p => p.id !== u.id && (p.name + p.email).toLowerCase().includes(search.toLowerCase())).map(p => {
            const ok = p.status === 'active', on = ids.includes(p.id)
            return <div className="row" key={p.id}>
              <div style={{ flex: 1 }}><b>{p.name}</b><br /><span className="sub">{p.email}</span></div>
              <span className="sub">{cap(p.role)}</span>
              {ok
                ? <button type="button" className={on ? 'primary' : ''} onClick={() => toggle(p.id)}>{on ? 'Added' : 'Add'}</button>
                : <span className="sub">{cap(p.status)}</span>}
            </div>
          })}</>}</State>
          <span className="sub">Only active @{u.tenant_domain} users can be added. Only admins make someone a Coordinator.</span>
        </div>
        {err && <p className="error">{err}</p>}
        <div className="row" style={{ justifyContent: 'flex-end' }}><Link className="btn" to="/workspaces">Cancel</Link><button className="primary" disabled={busy}>{busy ? 'Creating…' : 'Create workspace'}</button></div>
      </div>
      <div className="card split-side">
        <b>Who can do what here</b>
        <p><b>Coordinator</b> Creates workspaces, manages members, and edits or deletes any link.</p>
        <p><b>Member</b> Creates links; views all workspace links; edits and deletes only their own.</p>
        <p><b>Viewer</b> Views all links and details in their workspaces. Changes nothing.</p>
      </div>
    </form>
  </>
}

export function Links({ ws, spaces }) {
  const [page, setPage] = useState(1)
  useEffect(() => setPage(1), [ws])
  const u = useUser(), q = useData(ws ? `/links?workspace_id=${ws}&page=${page}` : `/links?page=${page}`)
  useEffect(() => {
    const onFocus = () => q.reload()
    window.addEventListener('focus', onFocus)
    return () => window.removeEventListener('focus', onFocus)
  }, [ws, page])
  const space = spaces?.find(x => x.id === ws)
  const [search, setSearch] = useState(''), [tab, setTab] = useState('all')
  const [dest, setDest] = useState(''), [name, setName] = useState(''), [title, setTitle] = useState(''), [err, setErr] = useState(''), [busy, setBusy] = useState(false)

  async function create(e) {
    e.preventDefault(); setErr(''); setBusy(true)
    try {
      await api('/links', 'POST', { destination_url: dest.trim(), name: name.trim() || null, title: title.trim() || null, workspace_id: ws })
      setDest(''); setName(''); setTitle(''); q.reload()
    } catch (ex) { setErr(ex.message) } finally { setBusy(false) }
  }
  async function remove(l) {
    if (!confirm(`Move /${l.code} to Trash? Redirects stop immediately.`)) return
    try { await api(`/links/${l.id}`, 'DELETE'); q.reload() } catch (ex) { alert(ex.message) }
  }

  return <>
    <div className="head">
      <div><h1>Links</h1><span className="sub">{space ? `${space.name} · ` : ''}{q.data ? `${q.data.total ?? q.data.length} links` : 'Loading…'}</span></div>
      <input className="compact" style={{ width: 240 }} aria-label="Search" placeholder="Search titles, URLs, short code" value={search} onChange={e => setSearch(e.target.value)} />
    </div>
    {u.role === 'viewer' && <div className="banner">You have <b>view access</b>. You can inspect link details and open redirects.</div>}
    {u.role !== 'viewer' && ws && <div className="card">
      <form onSubmit={create} style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
        <div className="row" style={{ alignItems: 'flex-end' }}>
          <label className="field" style={{ flex: 2 }}>Destination URL<input type="url" required value={dest} onChange={e => setDest(e.target.value)} placeholder="https://example.com/long-url" /></label>
          <label className="field">Short link (7-char auto if blank)<input value={name} onChange={e => setName(e.target.value)} pattern="[A-Za-z0-9_-]+" placeholder="optional" /></label>
          <label className="field">Title<input value={title} onChange={e => setTitle(e.target.value)} placeholder="optional" /></label>
          <button className="primary" disabled={busy}>{busy ? 'Creating…' : 'Create link'}</button>
        </div>
        {err && <p className="error">{err}</p>}
      </form>
    </div>}
    {u.role !== 'viewer' && !ws && <div className="banner">Create or join a workspace first to create links.</div>}
    <State q={q}>{d => {
      const list = d.items ?? d
      const matches = list.filter(l => ((l.title || '') + l.code + l.destination_url).toLowerCase().includes(search.toLowerCase()))
      const rows = tab === 'mine' ? matches.filter(l => l.owner_id === u.id) : matches
      const mineCount = list.filter(l => l.owner_id === u.id).length
      return <>
        <div className="row">
          <button type="button" className={tab === 'all' ? 'primary' : ''} onClick={() => setTab('all')}>All &middot; {d.total ?? list.length}</button>
          {u.role !== 'viewer' && <button type="button" className={tab === 'mine' ? 'primary' : ''} onClick={() => setTab('mine')}>Created by me &middot; {mineCount}</button>}
        </div>
        <Table head={['SHORT LINK', 'TITLE & DESTINATION', 'CLICKS', 'OWNER', 'CREATED / EDITED', '']}
          rowClass={i => u.role === 'member' && rows[i]?.owner_id === u.id ? 'row-mine' : ''}
          rows={rows.map(l => [
            <div className="row" style={{ gap: 6 }}><Link className="mono" to={`/links/${l.id}`}>/{l.code}</Link><a className="sub" href={`/api/${l.code}`} target="_blank" rel="noreferrer" title="Test redirect" onClick={() => setTimeout(q.reload, 600)}>&#8599;</a></div>,
            <><b>{l.title || l.code}</b><span className="sub url-sub">{l.destination_url}</span></>,
            <b>{l.click_count ?? 0}</b>,
            <>{l.owner}{l.owner_id === u.id && <b className="ok-text"> you</b>}{l.owner_status === 'disabled' && <span style={{ color: '#92400e' }}> &middot; disabled</span>}</>,
            <span className="sub">{fmt(l.created_at)}{l.updated_at && l.updated_at !== l.created_at && <><br />edited {fmt(l.updated_at)}</>}</span>,
            canEdit(u, l)
              ? <div className="row"><Link className="btn" to={`/links/${l.id}`}>Edit</Link><button className="danger" onClick={() => remove(l)}>Delete</button></div>
              : <span className="sub">View only</span>
          ])} />
        <Pager data={d} page={page} onPage={setPage} />
      </>
    }}</State>
  </>
}

export function LinkDetail() {
  const { id } = useParams(), u = useUser(), nav = useNavigate(), q = useData(`/links/${id}`)
  const [clickPage, setClickPage] = useState(1)
  useEffect(() => setClickPage(1), [id])
  const clicks = useData(`/links/${id}/clicks?page=${clickPage}`)
  const shares = useData(u.role === 'viewer' ? '/none' : `/links/${id}/shares`)
  const viewers = useData(u.role === 'viewer' ? '/none' : '/users?role=viewer&page_size=100')
  const [dest, setDest] = useState(null), [title, setTitle] = useState(null), [err, setErr] = useState(''), [msg, setMsg] = useState(''), [busy, setBusy] = useState(false), [shareOpen, setShareOpen] = useState(false), [qrUrl, setQrUrl] = useState('')

  useEffect(() => {
    const onFocus = () => { q.reload(); clicks.reload() }
    window.addEventListener('focus', onFocus)
    return () => window.removeEventListener('focus', onFocus)
  }, [id, clickPage])

  useEffect(() => {
    let dead = false, url = ''
    apiBlob(`/links/${id}/qr.png`).then(u => { if (dead) URL.revokeObjectURL(u); else { url = u; setQrUrl(u) } }).catch(() => { })
    return () => { dead = true; if (url) URL.revokeObjectURL(url) }
  }, [id])

  async function downloadQr() {
    try {
      const url = qrUrl || await apiBlob(`/links/${id}/qr.png`)
      const a = document.createElement('a')
      a.href = url; a.download = `${q.data?.code || id}.png`; a.click()
      if (!qrUrl) URL.revokeObjectURL(url)
    } catch (ex) { alert(ex.message) }
  }

  async function save(e, l) {
    e.preventDefault(); setErr(''); setMsg(''); setBusy(true)
    try {
      await api(`/links/${id}`, 'PATCH', { destination_url: (dest ?? l.destination_url).trim(), title: title ?? (l.title || '') })
      setMsg('Saved destination. Short URL stayed the same.'); q.reload()
    } catch (ex) { setErr(ex.message) } finally { setBusy(false) }
  }
  async function remove(l) {
    if (!confirm(`Move /${l.code} to Trash? Redirects stop immediately.`)) return
    try { await api(`/links/${id}`, 'DELETE'); nav('/links') } catch (ex) { alert(ex.message) }
  }
  async function unshare(uid) {
    try { await api(`/links/${id}/shares/${uid}`, 'DELETE'); shares.reload() } catch (ex) { alert(ex.message) }
  }

  return <State q={q}>{l => <>
    <Link to={u.role === 'viewer' ? '/shared' : '/links'}>&larr; {u.role === 'viewer' ? 'Back' : 'Links'}</Link>
    <div className="head">
      <div><h1>{l.title || l.code}</h1><span className="sub mono">/{l.code} &rarr; {l.destination_url}</span></div>
      <div className="row">
        {canEdit(u, l) && <button className="primary" onClick={() => setShareOpen(true)}>Share with viewer</button>}
        <a className="btn" href={`/api/${l.code}`} target="_blank" rel="noreferrer" onClick={() => setTimeout(() => { q.reload(); clicks.reload() }, 600)}>Open redirect &rarr;</a>
        {canEdit(u, l) && <button className="danger" onClick={() => remove(l)}>Delete</button>}
      </div>
    </div>
    <div className="card">
      <b>Link details</b>
      <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit,minmax(180px,1fr))', gap: 12, marginTop: 12 }}>
        <div><span className="sub">Short code</span><br /><b className="mono">/{l.code}</b></div>
        <div><span className="sub">Clicks</span><br /><b>{clicks.data?.click_count ?? l.click_count ?? 0}</b></div>
        <div><span className="sub">Workspace</span><br /><b>{l.workspace_name || '-'}</b></div>
        <div><span className="sub">Owner</span><br /><b>{l.owner}</b></div>
        <div><span className="sub">Created at</span><br /><span>{fmt(l.created_at)}</span></div>
        <div><span className="sub">Last edited</span><br /><span>{fmt(l.updated_at)}</span></div>
      </div>
    </div>
    <div className="card">
      <div className="row" style={{ justifyContent: 'space-between', marginBottom: 8 }}>
        <b>Clicks ({clicks.data?.click_count ?? l.click_count ?? 0})</b>
        <button type="button" onClick={() => { q.reload(); clicks.reload() }}>Refresh</button>
      </div>
      <State q={clicks}>{cd => <>
        <Table head={['TIMESTAMP', 'REFERRER', 'IP HASH']}
          rows={(cd.items ?? []).map(c => [
            <span className="sub">{fmt(c.timestamp)}</span>,
            c.referrer ? <span className="url-sub" title={c.referrer}>{c.referrer}</span> : <span className="sub">Direct / none</span>,
            <span className="mono sub" title={c.ip_hash}>{c.ip_hash.slice(0, 12)}&hellip;</span>
          ])} />
        <Pager data={cd} page={clickPage} onPage={setClickPage} />
      </>}</State>
    </div>
    <div className="card">
      <b>QR code</b>
      <div className="row" style={{ marginTop: 12 }}>
        {qrUrl && <img width="144" height="144" style={{ border: '1px solid #e2e8f0', borderRadius: 10, padding: 6 }} src={qrUrl} alt={`QR code for snip.to/${l.code}`} />}
        <div style={{ flex: 1, minWidth: 200, display: 'flex', flexDirection: 'column', gap: 10 }}>
          <div className="row">
            <button type="button" onClick={downloadQr}>Download PNG</button>
          </div>
          <span className="sub">Stored in MinIO for <span className="mono">{l.short_url}</span> (the short URL), not the destination &mdash; changing the destination keeps this QR working.</span>
        </div>
      </div>
    </div>
    {u.role !== 'viewer' && <div className="card">
      <div className="row" style={{ justifyContent: 'space-between', marginBottom: 8 }}>
        <b>Shared with viewers</b>
        {canEdit(u, l) && <button onClick={() => setShareOpen(true)}>+ Share</button>}
      </div>
      <State q={shares}>{list => list.length
        ? <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>{list.map(sh => <div className="row" key={sh.user_id} style={{ justifyContent: 'space-between' }}>
          <div><b>{sh.name}</b> <span className="sub">{sh.email} &middot; {sh.expires_at ? `until ${sh.expires_at.slice(0, 10)}` : 'no end date'}</span></div>
          {canEdit(u, l) && <button className="danger" onClick={() => unshare(sh.user_id)}>Remove</button>}
        </div>)}</div>
        : <span className="sub">Not shared individually with any viewer yet.</span>}</State>
    </div>}
    {canEdit(u, l) && <div className="card">
      <h2>Change destination (short URL stays /{l.code})</h2>
      <form onSubmit={e => save(e, l)} style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
        <label className="field">Destination URL<input type="url" required value={dest ?? l.destination_url} onChange={e => setDest(e.target.value)} /></label>
        <label className="field">Title<input value={title ?? (l.title || '')} onChange={e => setTitle(e.target.value)} /></label>
        {err && <p className="error">{err}</p>}
        {msg && <span className="sub ok-text">{msg}</span>}
        <div className="row"><button className="primary" disabled={busy}>{busy ? 'Saving…' : 'Save changes'}</button></div>
      </form>
    </div>}
    {shareOpen && <ShareModal link={l} viewers={viewers} shares={shares} onClose={() => setShareOpen(false)} />}
  </>}</State>
}

function ShareModal({ link, viewers, shares, onClose }) {
  const [search, setSearch] = useState(''), [pickId, setPickId] = useState(null), [days, setDays] = useState('30'), [err, setErr] = useState(''), [busy, setBusy] = useState(false)
  async function submit() {
    if (!pickId) return setErr('Pick an active viewer first.')
    setErr(''); setBusy(true)
    try {
      const body = days === 'never' ? { user_id: pickId, expires_at: null } : { user_id: pickId, expires_at: new Date(Date.now() + Number(days) * 864e5).toISOString() }
      await api(`/links/${link.id}/shares`, 'POST', body)
      shares.reload(); setPickId(null)
    } catch (ex) { setErr(ex.message) } finally { setBusy(false) }
  }
  return <Modal wide onClose={onClose}>
    <h1>Share /{link.code} with a viewer</h1>
    <div>The viewer can see this link for the chosen period — nothing else in the workspace, and they can&rsquo;t edit it.</div>
    <label className="field">Share with<input value={search} onChange={e => setSearch(e.target.value)} placeholder="Search viewers by name or email" /></label>
    <State q={viewers}>{v => <div className="pick-list">
      {(v.items ?? v).filter(x => (x.name + x.email).toLowerCase().includes(search.toLowerCase())).map(x => {
        const ok = x.status === 'active', on = pickId === x.id
        return <div key={x.id} className={`pick-row${on ? ' on' : ''}${!ok ? ' disabled' : ''}`} onClick={() => ok && setPickId(x.id)}>
          <b style={{ flex: 1 }}>{x.name} &middot; {x.email}</b>
          <span className="sub">{ok ? 'Viewer' : `Viewer · ${x.status === 'waiting_for_first_sign_in' ? 'invite not accepted yet' : cap(x.status)}`}</span>
        </div>
      })}
    </div>}</State>
    <span className="sub">Only <b>active Viewers</b> can receive shared links (invited by an admin and accepted).</span>
    <b>Access ends</b>
    <div className="row">
      {[['30', 'In 30 days'], ['7', 'In 7 days'], ['never', 'Never']].map(([k, lbl]) => <button type="button" key={k} className={days === k ? 'primary' : ''} onClick={() => setDays(k)}>{lbl}</button>)}
    </div>
    {shares.data?.length > 0 && <>
      <b>Already shared with</b>
      <div className="card" style={{ padding: 12, display: 'flex', flexDirection: 'column', gap: 8 }}>
        {shares.data.map(sh => <div key={sh.user_id} className="row" style={{ justifyContent: 'space-between' }}>
          <span><b>{sh.name}</b> &middot; <span className="sub">{sh.expires_at ? `until ${sh.expires_at.slice(0, 10)}` : 'no end date'}</span></span>
          <a href="#remove" onClick={async e => { e.preventDefault(); await api(`/links/${link.id}/shares/${sh.user_id}`, 'DELETE'); shares.reload() }}>Remove</a>
        </div>)}
      </div>
    </>}
    {err && <p className="error">{err}</p>}
    <div className="row" style={{ justifyContent: 'flex-end' }}><button type="button" onClick={onClose}>Cancel</button><button type="button" className="primary" disabled={busy} onClick={submit}>{busy ? 'Sharing…' : 'Share'}</button></div>
  </Modal>
}

export function Shared() {
  const [page, setPage] = useState(1)
  const q = useData(`/links/shared?page=${page}`, 5000)
  return <>
    <div className="head"><div><h1>Shared with me</h1><span className="sub">Single links shared with you from workspaces you&rsquo;re not in.</span></div></div>
    <div className="banner">You see these shared links only. The rest of their workspace stays private. Access ends on the date shown.</div>
    <State q={q}>{d => {
      const list = d.items ?? d
      return <>
        <Table head={['SHORT LINK', 'TITLE & DESTINATION', 'WORKSPACE', 'OWNER', 'CLICKS', 'ACCESS']} rows={list.map(l => [
          <div className="row" style={{ gap: 6 }}><Link className="mono" to={`/links/${l.id}`}>/{l.code}</Link><a className="sub" href={`/api/${l.code}`} target="_blank" rel="noreferrer" onClick={() => setTimeout(q.reload, 600)}>&#8599;</a></div>,
          <><b>{l.title || l.code}</b><span className="sub url-sub">{l.destination_url}</span></>,
          l.workspace_name || '-',
          l.owner,
          <b>{l.click_count ?? 0}</b>,
          l.expires_at ? `until ${l.expires_at.slice(0, 10)}` : 'no end date'
        ])} />
        <Pager data={d} page={page} onPage={setPage} />
      </>
    }}</State>
  </>
}

export function Notifications({ poll }) {
  const [page, setPage] = useState(1)
  const q = useData(`/notifications?page=${page}`, 5000)
  const unread = q.data?.unread_count ?? poll?.data?.unread_count ?? 0

  async function markRead(id) {
    try { await api(`/notifications/${id}/read`, 'POST'); q.reload(); poll?.reload() } catch (ex) { alert(ex.message) }
  }
  async function markAllRead() {
    try { await api('/notifications/read-all', 'POST'); q.reload(); poll?.reload() } catch (ex) { alert(ex.message) }
  }

  return <>
    <div className="head">
      <div><h1>Notifications</h1><span className="sub">{unread > 0 ? `${unread} unread` : 'All caught up'} &middot; updates automatically every 5s</span></div>
      <div className="row">
        <button type="button" onClick={() => { q.reload(); poll?.reload() }}>Refresh</button>
        {unread > 0 && <button type="button" className="primary" onClick={markAllRead}>Mark all read</button>}
      </div>
    </div>
    <State q={q}>{d => {
      const list = d.items ?? []
      return <>
        <Table head={['NOTIFICATION', 'RECEIVED', 'STATUS', '']} rows={list.map(n => [
          <><b>{n.title}</b><br /><span className="sub">{n.message}</span>{n.link_id && <> <Link to={`/links/${n.link_id}`}>Open link &rarr;</Link></>}</>,
          <span className="sub">{fmt(n.created_at)}</span>,
          n.read_at ? <span className="sub">Read</span> : <b className="ok-text">Unread</b>,
          n.read_at ? <span className="sub">&mdash;</span> : <button type="button" onClick={() => markRead(n.id)}>Mark read</button>
        ])} />
        <Pager data={d} page={page} onPage={setPage} />
      </>
    }}</State>
  </>
}

export function People({ spaces }) {
  const { ws } = useParams(), u = useUser(), [page, setPage] = useState(1)
  useEffect(() => setPage(1), [ws])
  const path = `/workspaces/${ws}/members`, q = useData(`${path}?page=${page}`)
  const space = spaces?.find(x => String(x.id) === String(ws)), [mail, setMail] = useState(''), [err, setErr] = useState('')
  async function add(e) {
    e.preventDefault(); setErr('')
    try { await api(path, 'POST', { email: mail.trim() }); setMail(''); q.reload() } catch (ex) { setErr(ex.message) }
  }
  async function remove(id) {
    try { await api(`${path}/${id}`, 'DELETE'); q.reload() } catch (ex) { alert(ex.message) }
  }
  return <>
    <div className="head">
      <div><h1>People in {space?.name || 'workspace'}</h1><span className="sub">Members and Viewers here belong to this workspace.</span></div>
      <form className="row" onSubmit={add}><input className="compact" type="email" required value={mail} onChange={e => setMail(e.target.value)} aria-label="Add people" placeholder={`Add @${u.tenant_domain} people`} /><button className="primary">Add</button></form>
    </div>
    {err && <p className="error">{err}</p>}
    <b>Workspace access</b>
    <State q={q}>{d => {
      const list = d.items ?? d
      return <>
        <Table head={['PERSON', 'ROLE HERE', '']} rows={list.map(p => [
          <><b>{p.name}{p.id === u.id ? ' (you)' : ''}</b><br /><span className="sub">{p.email}</span></>,
          <b>{cap(p.role)}</b>,
          p.role === 'admin' || p.id === u.id ? <span className="sub">Can&rsquo;t remove</span> : <button className="danger" onClick={() => remove(p.id)}>Remove</button>
        ])} />
        <Pager data={d} page={page} onPage={setPage} />
      </>
    }}</State>
    <div className="banner">Only admins choose someone&rsquo;s company role (Coordinator / Member / Viewer). Here you choose who belongs to this workspace.</div>
  </>
}

export function Trash({ ws }) {
  const [page, setPage] = useState(1)
  useEffect(() => setPage(1), [ws])
  const q = useData(ws ? `/links/trash?workspace_id=${ws}&page=${page}` : `/links/trash?page=${page}`)
  async function restore(id) {
    try { await api(`/links/${id}/restore`, 'POST'); q.reload() } catch (ex) { alert(ex.message) }
  }
  return <>
    <div className="head"><div><h1>Trash</h1><span className="sub">Deleted links stop redirecting at once and can be restored within 30 days.</span></div></div>
    <div className="banner">Coordinators and Admins see everyone&rsquo;s deleted links. Members only see and restore their own.</div>
    <State q={q}>{d => {
      const list = d.items ?? d
      return <>
        <Table head={['SHORT LINK', 'TITLE', 'OWNER', 'ERASED IN', '']} rows={list.map(l => [
          <span className="mono strike">/{l.code}</span>,
          <b>{l.title || '-'}</b>,
          l.owner,
          <b style={{ color: '#92400e' }}>{l.days_left} days left</b>,
          <button onClick={() => restore(l.id)}>Restore</button>
        ])} />
        <Pager data={d} page={page} onPage={setPage} />
      </>
    }}</State>
  </>
}

export function Admin() {
  const u = useUser(), q = useData('/users?page_size=100')
  const [modal, setModal] = useState(null), [notice, setNotice] = useState('')
  const [invEmail, setInvEmail] = useState(''), [invName, setInvName] = useState(''), [invRole, setInvRole] = useState('member')
  const [reason, setReason] = useState('Left the company'), [err, setErr] = useState(''), [busy, setBusy] = useState(false)

  const list = q.data?.items ?? q.data ?? []
  const count = st => list.filter(p => p.status === st).length
  const statusText = p => p.status === 'disabled' && p.disabled_reason ? `Disabled · “${p.disabled_reason}”` : p.status === 'waiting_for_first_sign_in' ? 'Invite sent' : cap(p.status)

  async function runAction(fn) {
    setErr(''); setBusy(true)
    try { await fn() } catch (ex) { setErr(ex.message) } finally { setBusy(false) }
  }

  return <>
    <div className="head">
      <div><h1>Users</h1><span className="sub">People join {u.tenant_name} through a one-time invite link sent to their @{u.tenant_domain} email.</span></div>
      <button className="primary" onClick={() => { setErr(''); setInvEmail(''); setInvName(''); setInvRole('member'); setModal({ type: 'invite' }) }}>+ Invite user</button>
    </div>
    {notice && <div className="banner">{notice}</div>}
    <div className="stat-grid">
      <div className="card"><span className="sub">Active</span><br /><b>{count('active')}</b></div>
      <div className="card"><span className="sub">Invite sent</span><br /><b>{count('waiting_for_first_sign_in')}</b></div>
      <div className="card"><span className="sub">Pending verify</span><br /><b>{count('pending_verification')}</b></div>
      <div className="card"><span className="sub">Invite revoked</span><br /><b>{count('invite_revoked')}</b></div>
      <div className="card"><span className="sub">Disabled</span><br /><b>{count('disabled')}</b></div>
    </div>
    <State q={q}>{() => <Table head={['USER', 'ROLE', 'STATUS', '']} rows={list.map(p => [
      <><b>{p.name}</b><br /><span className="sub">{p.email}</span></>,
      cap(p.role),
      statusText(p),
      p.id === u.id ? <div className="row" /> : <div className="row">
        {p.status === 'active' && <>
          <button onClick={async () => { try { const r = await api(`/users/${p.id}/reset-link`, 'POST'); setNotice(r.message) } catch (ex) { alert(ex.message) } }}>Send reset link</button>
          <button className="danger" onClick={() => { setErr(''); setReason('Left the company'); setModal({ type: 'disable', user: p }) }}>Disable</button>
        </>}
        {p.status === 'waiting_for_first_sign_in' && <>
          <button onClick={() => { setErr(''); setModal({ type: 'resend', user: p }) }}>Resend</button>
          <button className="danger" onClick={() => { setErr(''); setModal({ type: 'revoke', user: p }) }}>Revoke</button>
        </>}
        {p.status === 'invite_revoked' && <button onClick={async () => { try { const r = await api(`/users/${p.id}/invite-again`, 'POST'); q.reload(); setModal({ type: 'sent', email: r.user.email, temp: r.temporary_password }) } catch (ex) { alert(ex.message) } }}>Invite again</button>}
        {p.status === 'disabled' && <button onClick={async () => { try { const r = await api(`/users/${p.id}/enable`, 'POST'); q.reload(); setNotice(`Re-enabled ${r.user.name}. Temp password: ${r.temporary_password}`) } catch (ex) { alert(ex.message) } }}>Enable</button>}
      </div>
    ])} />}</State>

    {modal?.type === 'invite' && <Modal wide onClose={() => setModal(null)}>
      <h1>Invite user</h1>
      <div>Company domain addresses only.</div>
      <form onSubmit={e => {
        e.preventDefault(); runAction(async () => {
          const r = await api('/users', 'POST', { email: invEmail.trim(), name: invName.trim(), role: invRole })
          q.reload(); setModal({ type: 'sent', email: r.user.email, temp: r.temporary_password })
        })
      }} style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
        <label className="field">Work email<input type="email" required value={invEmail} onChange={e => setInvEmail(e.target.value)} placeholder={`meena@${u.tenant_domain}`} /></label>
        <label className="field">Name<input required value={invName} onChange={e => setInvName(e.target.value)} placeholder="Meena S" /></label>
        <b>Role</b>
        <div className="row">{['coordinator', 'member', 'viewer'].map(r => <button type="button" key={r} className={invRole === r ? 'primary' : ''} onClick={() => setInvRole(r)}>{cap(r)}</button>)}</div>
        <div className="banner"><b>Preview:</b> {u.name} invited you to {u.tenant_name} on Snip</div>
        {err && <p className="error">{err}</p>}
        <div className="row" style={{ justifyContent: 'flex-end' }}><button type="button" onClick={() => setModal(null)}>Cancel</button><button className="primary" disabled={busy}>{busy ? 'Sending…' : 'Send invite'}</button></div>
      </form>
    </Modal>}

    {modal?.type === 'sent' && <Modal onClose={() => setModal(null)}>
      <h1>Invite sent</h1>
      <div>{modal.email} has been invited. The invite link works once.</div>
      {modal.temp && <div className="banner">Temporary password (shown once): <code>{modal.temp}</code></div>}
      <div className="row" style={{ justifyContent: 'flex-end' }}><button className="primary" onClick={() => setModal(null)}>Done</button></div>
    </Modal>}

    {modal?.type === 'resend' && <Modal onClose={() => setModal(null)}>
      <h1>Resend invite to {modal.user.name}?</h1>
      <div>A new link is sent and the old one stops working now. Up to 5 resends a day.</div>
      {err && <p className="error">{err}</p>}
      <div className="row" style={{ justifyContent: 'flex-end' }}><button onClick={() => setModal(null)}>Cancel</button><button className="primary" disabled={busy} onClick={() => runAction(async () => {
        const r = await api(`/users/${modal.user.id}/invite-link`, 'POST'); setNotice(r.message); setModal(null)
      })}>Resend</button></div>
    </Modal>}

    {modal?.type === 'revoke' && <Modal onClose={() => setModal(null)}>
      <h1>Revoke {modal.user.name}&rsquo;s invite?</h1>
      <div>The link stops working at once.</div>
      {err && <p className="error">{err}</p>}
      <div className="row" style={{ justifyContent: 'flex-end' }}><button onClick={() => setModal(null)}>Cancel</button><button className="danger" disabled={busy} onClick={() => runAction(async () => {
        await api(`/users/${modal.user.id}/revoke-invite`, 'POST'); q.reload(); setModal(null)
      })}>Revoke invite</button></div>
    </Modal>}

    {modal?.type === 'disable' && <Modal onClose={() => setModal(null)}>
      <h1>Disable {modal.user.name}?</h1>
      <div>All sessions end now. They won&rsquo;t be able to sign in until re-enabled.</div>
      <label className="field">Reason<input required value={reason} onChange={e => setReason(e.target.value)} /></label>
      {err && <p className="error">{err}</p>}
      <div className="row" style={{ justifyContent: 'flex-end' }}><button onClick={() => setModal(null)}>Cancel</button><button className="danger" disabled={busy} onClick={() => runAction(async () => {
        await api(`/users/${modal.user.id}/disable`, 'POST', { reason: reason.trim() || 'Disabled by admin' }); q.reload(); setModal(null)
      })}>Disable user</button></div>
    </Modal>}
  </>
}
