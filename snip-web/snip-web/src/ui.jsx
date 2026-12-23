import {createContext,useContext,useEffect,useState} from 'react'
import {api} from './api'

export const User=createContext(null)
export const useUser=()=>useContext(User)

export const cap=s=>s?s[0].toUpperCase()+s.slice(1).replaceAll('_',' '):''
export const fmt=iso=>iso?new Date(iso).toLocaleString([],{dateStyle:'medium',timeStyle:'short'}):''

export function useData(path,pollMs=0){
  const [s,set]=useState({data:null,error:null,n:0})
  useEffect(()=>{
    let ok=true
    set(x=>({...x,error:null}))
    if(path==='/none'){set(x=>({...x,data:[],error:null}));return()=>{ok=false}}
    const load=()=>api(path).then(data=>ok&&set(x=>({...x,data,error:null}))).catch(e=>ok&&set(x=>({...x,error:e.message})))
    load()
    const onVisible=()=>{if(!document.hidden&&pollMs>0)load()}
    const timer=pollMs>0?setInterval(()=>{if(!document.hidden)load()},pollMs):null
    if(pollMs>0)document.addEventListener('visibilitychange',onVisible)
    return()=>{ok=false;if(timer)clearInterval(timer);if(pollMs>0)document.removeEventListener('visibilitychange',onVisible)}
  },[path,s.n,pollMs])
  return {...s,reload:()=>set(x=>({...x,n:x.n+1}))}
}

export function State({q,children}){
  if(q.error)return <p className="error">{q.error}</p>
  if(q.data===null)return <p className="sub">Loading…</p>
  return children(q.data)
}

export function Modal({wide,onClose,children}){
  return <div className="modal-bg" onClick={e=>e.target===e.currentTarget&&onClose?.()}>
    <div className={`modal-card${wide?' wide':''}`} role="dialog" aria-modal="true">
      <b className="auth-brand">s/ snip</b>
      {children}
    </div>
  </div>
}

export function Table({head,rows,rowClass}){
  return <div className="table-wrap"><table>
    <thead><tr>{head.map((h,i)=><th key={i}>{h}</th>)}</tr></thead>
    <tbody>{rows.length
      ?rows.map((r,i)=><tr key={i} className={rowClass?.(i)||''}>{r.map((c,j)=><td key={j}>{c}</td>)}</tr>)
      :<tr><td colSpan={head.length} className="sub">Nothing here yet.</td></tr>}</tbody>
  </table></div>
}

export function Pager({data,page,onPage}){
  if(!data||!data.pages||data.pages<=1)return null
  return <div className="row" style={{justifyContent:'space-between',alignItems:'center'}}>
    <span className="sub">Page {data.page} of {data.pages} &middot; {data.total} total</span>
    <div className="row">
      <button type="button" disabled={page<=1} onClick={()=>onPage(page-1)}>Previous</button>
      <button type="button" disabled={page>=data.pages} onClick={()=>onPage(page+1)}>Next</button>
    </div>
  </div>
}

export function PwHint({pw,name='',email=''}){
  const len=pw.length>=12
  const mix=/[a-z]/.test(pw)&&/[A-Z]/.test(pw)&&/\d/.test(pw)&&/[^A-Za-z0-9]/.test(pw)
  const local=email.includes('@')?email.split('@')[0].toLowerCase():''
  const hasId=(local&&pw.toLowerCase().includes(local))||name.toLowerCase().split(/\s+/).some(p=>p.length>=3&&pw.toLowerCase().includes(p))
  return <span className="sub">
    <span className={len?'ok-text':''}>{len?'✓':'·'} At least 12 characters</span> &middot;{' '}
    <span className={mix?'ok-text':''}>{mix?'✓':'·'} Upper, lower, number &amp; symbol</span> &middot;{' '}
    <span className={pw&&!hasId?'ok-text':''}>{pw&&!hasId?'✓':'·'} Not your name or email</span>
  </span>
}
