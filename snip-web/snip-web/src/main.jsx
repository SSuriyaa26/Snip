import {createRoot} from 'react-dom/client'
import {useState} from 'react'
import {BrowserRouter,Routes,Route,NavLink,Navigate,useLocation} from 'react-router-dom'
import {User,useData,cap} from './ui'
import {api,clearToken} from './api'
import * as A from './auth'
import * as P from './pages'
import './styles.css'

function Shell(){
  const loc=useLocation()
  const me=useData('/auth/me'),spaces=useData('/workspaces?page_size=100'),[picked,setWs]=useState(null)
  const notifs=useData(me.data&&me.data.status==='active'?'/notifications?page=1&page_size=20':'/none',5000)
  if(me.error)return <Navigate to="/signin"/>
  if(!me.data||(!spaces.data&&!spaces.error))return <p className="sub" style={{padding:32}}>Loading…</p>
  const u=me.data
  if(u.status==='waiting_for_first_sign_in')return <A.ForceSetPassword user={u} onDone={me.reload}/>
  const admin=u.role==='admin',coord=u.role==='coordinator'||admin
  const wsList=spaces.data?.items??spaces.data??[]
  const ws=wsList.some(x=>x.id===picked)?picked:(wsList[0]?.id??null)
  const inAdmin=admin&&loc.pathname.startsWith('/admin')
  const showWsBox=!inAdmin&&wsList.length>0&&['/links','/people','/trash'].some(p=>loc.pathname.startsWith(p))
  const unread=notifs.data?.unread_count??0
  const nav=inAdmin
    ?[['/admin','Users'],['/admin/audit','Audit log'],['/admin/emails','Email log'],['/workspaces','Workspaces']]
    :[
      ['/workspaces','Workspaces'],
      ['/links','Links'],
      ...(coord&&ws?[[`/people/${ws}`,'People']]:[]),
      u.role==='viewer'?['/shared','Shared with me']:['/trash','Trash'],
      ['/reports','Reports'],
      ['/notifications',<>Notifications {unread>0&&<span className="badge">{unread}</span>}</>],
      ...(admin?[['/admin','Admin console']]:[]),
    ]
  return <User.Provider value={u}><div className="app">
    <nav className={`sidebar${inAdmin?' dark':''}`}>
      {inAdmin
        ?<div><b className="brand-title">s/ snip</b><small>ADMIN CONSOLE</small></div>
        :<div><b className="brand-title">s/ snip</b><span className="sub">{u.tenant_name} &middot; @{u.tenant_domain}</span></div>}
      {showWsBox&&<div className="ws-box">
        <span className="sub">WORKSPACE</span>
        <select aria-label="Active workspace" value={ws??''} onChange={e=>setWs(Number(e.target.value))}>
          {wsList.map(w=><option key={w.id} value={w.id}>{w.name}</option>)}
        </select>
      </div>}
      {nav.map(([to,t])=><NavLink className={({isActive})=>`nav-item${isActive?' active':''}`} key={to} to={to} end={to==='/admin'}>{t}</NavLink>)}
      <div className="nav-foot">
        <div><b>{u.name}</b><br/><span className="sub" style={inAdmin?{color:'#94a3b8'}:undefined}>{cap(u.role)}</span></div>
        <button type="button" className="signout-btn" onClick={()=>api('/auth/signout','POST').finally(()=>{clearToken();location.assign('/signin')})}>Sign out</button>
      </div>
    </nav>
    <main><Routes>
      {admin&&<Route path="admin" element={<P.Admin/>}/>}
      {admin&&<Route path="admin/audit" element={<P.AuditLog/>}/>}
      {admin&&<Route path="admin/emails" element={<P.EmailLog/>}/>}
      <Route path="workspaces" element={<P.Workspaces pick={setWs}/>}/>
      {coord&&<Route path="workspaces/new" element={<P.NewWorkspace pick={setWs} reloadSpaces={spaces.reload}/>}/>}
      <Route path="links" element={<P.Links ws={ws} spaces={wsList}/>}/>
      <Route path="links/:id" element={<P.LinkDetail/>}/>
      {coord&&<Route path="people/:ws" element={<P.People spaces={wsList}/>}/>}
      {u.role==='viewer'?<Route path="shared" element={<P.Shared/>}/>:<Route path="trash" element={<P.Trash ws={ws}/>}/>}
      <Route path="reports" element={<P.Reports ws={ws} spaces={wsList}/>}/>
      <Route path="notifications" element={<P.Notifications poll={notifs}/>}/>
      <Route path="*" element={<Navigate to={admin?'/admin':'/workspaces'} replace/>}/>
    </Routes></main>
  </div></User.Provider>
}

createRoot(document.getElementById('root')).render(<BrowserRouter><Routes>
  <Route path="/signin" element={<A.SignIn/>}/>
  <Route path="/login" element={<A.SignIn/>}/>
  <Route path="/signup" element={<A.SignUp/>}/>
  <Route path="/forgot" element={<A.Forgot/>}/>
  <Route path="/invite/:token" element={<A.TokenLink mode="invite"/>}/>
  <Route path="/auth/invite/accept" element={<A.TokenLink mode="invite"/>}/>
  <Route path="/reset-password/link" element={<A.TokenLink mode="reset"/>}/>
  <Route path="/auth/reset-password/link" element={<A.TokenLink mode="reset"/>}/>
  <Route path="/auth/magic-link/verify" element={<A.MagicVerify/>}/>
  <Route path="/*" element={<Shell/>}/>
</Routes></BrowserRouter>)
