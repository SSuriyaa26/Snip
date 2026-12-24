import {useEffect,useState} from 'react'
import {Link,useParams,useSearchParams} from 'react-router-dom'
import {api,setToken} from './api'
import {PwHint} from './ui'

const home=()=>location.assign('/')

function AuthCard({title,sub,children}){
  return <div className="auth-page"><div className="auth-card">
    <b className="auth-brand">s/ snip</b>
    <h1>{title}</h1>
    {sub&&<div>{sub}</div>}
    {children}
  </div></div>
}

function blockedCard(msg){
  const low=(msg||'').toLowerCase()
  if(low.includes('expired'))return ['This invite has expired','Ask your admin to resend it.']
  if(low.includes('revoked'))return ['This invite was cancelled','Ask your admin to invite you again.']
  if(low.includes('replaced')||low.includes('newer'))return ['This link was replaced','A newer invite was sent. Open the latest email.']
  if(low.includes('used'))return ['This link was already used','Sign in with your password or an email code.']
  if(low.includes('disabled'))return ['This account is disabled','Contact your admin.']
  return ['This link is no longer valid',msg||'Ask your admin to resend a new link.']
}

export function SignIn(){
  const [sp]=useSearchParams()
  const [email,setEmail]=useState(''),[password,setPassword]=useState(''),[code,setCode]=useState('')
  const [challengeToken,setChallengeToken]=useState(''),[msg,setMsg]=useState('')
  const [step,setStep]=useState('main'),[err,setErr]=useState(()=>sp.get('error')||''),[busy,setBusy]=useState(false)

  useEffect(()=>{
    if(location.hash.startsWith('#token=')){
      setToken(location.hash.slice(7))
      location.replace('/')
    }
  },[])

  async function sendCode(e){
    e.preventDefault();if(!email.trim())return setErr('Enter your work email first.')
    setErr('');setBusy(true)
    try{await api('/auth/login/code/request','POST',{email:email.trim()});setStep('code')}
    catch(ex){setErr(ex.message)}finally{setBusy(false)}
  }
  async function loginPass(e){
    e.preventDefault();if(!email.trim()||!password)return setErr('Enter your email and password.')
    setErr('');setMsg('');setBusy(true)
    try{
      const r=await api('/auth/login','POST',{username:email.trim(),password},{form:true})
      setChallengeToken(r.challenge_token)
      setCode('')
      setStep('mfa')
    }catch(ex){setErr(ex.message)}finally{setBusy(false)}
  }
  async function verifyCode(e){
    e.preventDefault();setErr('');setBusy(true)
    try{await api('/auth/login/code/verify','POST',{email:email.trim(),code:code.trim()});home()}
    catch(ex){setErr(ex.message)}finally{setBusy(false)}
  }
  async function verifyMfa(e){
    e.preventDefault();setErr('');setMsg('');setBusy(true)
    try{await api('/auth/login/verify','POST',{challenge_token:challengeToken,code:code.trim()});home()}
    catch(ex){setErr(ex.message)}finally{setBusy(false)}
  }
  async function resendMfa(){
    setErr('');setMsg('')
    try{const r=await api('/auth/login/resend','POST',{challenge_token:challengeToken});setMsg(r?.message||'Verification code resent.')}
    catch(ex){setErr(ex.message)}
  }

  if(step==='mfa')return <AuthCard title="Check your email" sub={`We sent a 6-digit verification code to ${email.trim()}. It expires in 10 minutes.`}>
    <form onSubmit={verifyMfa} style={{display:'flex',flexDirection:'column',gap:16}}>
      <label className="field">6-digit code<input required pattern="\d{6}" inputMode="numeric" value={code} onChange={e=>setCode(e.target.value)} autoFocus/></label>
      {err&&<p className="error">{err}</p>}
      {msg&&<span className="sub ok-text">{msg}</span>}
      <button className="primary" disabled={busy}>{busy?'Verifying…':'Verify and sign in'}</button>
    </form>
    <span className="sub">5 attempts &middot; <a href="#resend" onClick={e=>{e.preventDefault();resendMfa()}}>Resend code</a></span>
    <a href="#back" onClick={e=>{e.preventDefault();setStep('main');setChallengeToken('');setCode('');setErr('');setMsg('')}}>&larr; Back</a>
  </AuthCard>

  if(step==='code')return <AuthCard title="Enter your code" sub="If that email has an account, we’ve sent a code.">
    <form onSubmit={verifyCode} style={{display:'flex',flexDirection:'column',gap:16}}>
      <label className="field">6-digit code<input required pattern="\d{6}" inputMode="numeric" value={code} onChange={e=>setCode(e.target.value)} autoFocus/></label>
      {err&&<p className="error">{err}</p>}
      <button className="primary" disabled={busy}>{busy?'Signing in…':'Sign in'}</button>
    </form>
    <a href="#back" onClick={e=>{e.preventDefault();setStep('main');setErr('')}}>&larr; Back</a>
  </AuthCard>

  return <AuthCard title="Sign in to Snip" sub="Use your work email.">
    <form onSubmit={sendCode} style={{display:'flex',flexDirection:'column',gap:16}}>
      <label className="field">Work email<input type="email" required value={email} onChange={e=>setEmail(e.target.value)} placeholder="you@company.com"/></label>
      <button className="primary" disabled={busy}>Email me a sign-in code</button>
    </form>
    <form onSubmit={loginPass} style={{display:'flex',flexDirection:'column',gap:16}}>
      <label className="field">Or use your password<input type="password" value={password} onChange={e=>setPassword(e.target.value)} placeholder="At least 12 characters"/></label>
      {err&&<p className="error">{err}</p>}
      <button disabled={busy}>Sign in</button>
    </form>
    <a className="btn" href="/api/auth/google/login">Continue with Google</a>
    <div className="row"><Link to="/forgot">Forgot password?</Link><span className="sub">&middot;</span><Link to="/signup">Create your company</Link></div>
  </AuthCard>
}

export function SignUp(){
  const [name,setName]=useState(''),[email,setEmail]=useState(''),[company,setCompany]=useState(''),[pw,setPw]=useState('')
  const [code,setCode]=useState(''),[step,setStep]=useState(1),[msg,setMsg]=useState(''),[err,setErr]=useState(''),[busy,setBusy]=useState(false)
  const domain=email.includes('@')&&email.split('@')[1]?email.split('@')[1]:'company.com'

  async function submitSignup(e){
    e.preventDefault();setErr('');setBusy(true)
    try{
      await api('/auth/signup','POST',{name:name.trim(),email:email.trim(),company_name:company.trim(),password:pw,accept_terms:true})
      setStep(2)
    }catch(ex){setErr(ex.message)}finally{setBusy(false)}
  }
  async function verifyOtp(e){
    e.preventDefault();setErr('');setBusy(true)
    try{await api('/auth/signup/verify','POST',{email:email.trim(),code:code.trim()});home()}
    catch(ex){setErr(ex.message)}finally{setBusy(false)}
  }
  async function resend(){
    setErr('')
    try{const r=await api('/auth/signup/resend','POST',{email:email.trim()});setMsg(r?.message||'Code resent.')}
    catch(ex){setErr(ex.message)}
  }

  if(step===2)return <AuthCard title="Check your email" sub={`Step 2 of 2 · We sent a 6-digit code to ${email}. It expires in 10 minutes.`}>
    <form onSubmit={verifyOtp} style={{display:'flex',flexDirection:'column',gap:16}}>
      <label className="field">Verification code<input required pattern="\d{6}" inputMode="numeric" value={code} onChange={e=>setCode(e.target.value)}/></label>
      {err&&<p className="error">{err}</p>}
      {msg&&<span className="sub ok-text">{msg}</span>}
      <button className="primary" disabled={busy}>{busy?'Verifying…':'Verify email'}</button>
    </form>
    <span className="sub">5 attempts &middot; <a href="#resend" onClick={e=>{e.preventDefault();resend()}}>Resend code</a></span>
  </AuthCard>

  return <AuthCard title="Create your company" sub="Step 1 of 2">
    <form onSubmit={submitSignup} style={{display:'flex',flexDirection:'column',gap:16}}>
      <label className="field">Your full name<input required value={name} onChange={e=>setName(e.target.value)} placeholder="Priya Raman"/></label>
      <label className="field">Work email<input type="email" required value={email} onChange={e=>setEmail(e.target.value)} placeholder="priya@acme.in"/></label>
      <label className="field">Company name<input required value={company} onChange={e=>setCompany(e.target.value)} placeholder="Acme Retail"/></label>
      <span className="sub">Company domain: @{domain}. Public email domains can’t be used.</span>
      <label className="field">Password<input type="password" required minLength={12} value={pw} onChange={e=>setPw(e.target.value)} placeholder="At least 12 characters"/></label>
      <PwHint pw={pw} name={name} email={email}/>
      {err&&<p className="error">{err}</p>}
      <button className="primary" disabled={busy}>{busy?'Creating…':'Create account'}</button>
    </form>
    <Link to="/signin">Already have an account? Sign in</Link>
  </AuthCard>
}

export function Forgot(){
  const [email,setEmail]=useState(''),[code,setCode]=useState(''),[pw,setPw]=useState('')
  const [sent,setSent]=useState(false),[err,setErr]=useState(''),[busy,setBusy]=useState(false)

  async function requestCode(e){
    e.preventDefault();setErr('');setBusy(true)
    try{await api('/auth/forgot-password','POST',{email:email.trim()});setSent(true)}
    catch(ex){setErr(ex.message)}finally{setBusy(false)}
  }
  async function resetPw(e){
    e.preventDefault();setErr('');setBusy(true)
    try{await api('/auth/reset-password','POST',{email:email.trim(),code:code.trim(),new_password:pw,confirm_password:pw});location.assign('/signin')}
    catch(ex){setErr(ex.message)}finally{setBusy(false)}
  }

  if(sent)return <AuthCard title="Choose a new password" sub="This signs you out of all other sessions.">
    <form onSubmit={resetPw} style={{display:'flex',flexDirection:'column',gap:16}}>
      <label className="field">6-digit code<input required pattern="\d{6}" inputMode="numeric" value={code} onChange={e=>setCode(e.target.value)}/></label>
      <label className="field">New password<input type="password" required minLength={12} value={pw} onChange={e=>setPw(e.target.value)} placeholder="At least 12 characters"/></label>
      <PwHint pw={pw} email={email}/>
      {err&&<p className="error">{err}</p>}
      <button className="primary" disabled={busy}>{busy?'Updating…':'Reset password'}</button>
    </form>
  </AuthCard>

  return <AuthCard title="Forgot password" sub="We’ll email you a code that works for 10 minutes.">
    <form onSubmit={requestCode} style={{display:'flex',flexDirection:'column',gap:16}}>
      <label className="field">Work email<input type="email" required value={email} onChange={e=>setEmail(e.target.value)} placeholder="meena@acme.in"/></label>
      {err&&<p className="error">{err}</p>}
      <button className="primary" disabled={busy}>{busy?'Sending…':'Send code'}</button>
    </form>
    <Link to="/signin">&larr; Back to sign in</Link>
  </AuthCard>
}

export function TokenLink({mode}){
  const params=useParams(),[sp]=useSearchParams()
  const token=params.token||sp.get('token')||''
  const isInvite=mode==='invite'
  const checkUrl=isInvite?`/auth/invite/accept?token=${encodeURIComponent(token)}`:`/auth/reset-password/link?token=${encodeURIComponent(token)}`
  const [info,setInfo]=useState(null),[blocked,setBlocked]=useState(null),[pw,setPw]=useState(''),[err,setErr]=useState(''),[busy,setBusy]=useState(false),[done,setDone]=useState(false)

  useEffect(()=>{
    if(!token){setBlocked(blockedCard('invalid'));return}
    api(checkUrl).then(setInfo).catch(ex=>setBlocked(blockedCard(ex.message)))
  },[checkUrl,token])

  async function submit(e){
    e.preventDefault();setErr('');setBusy(true)
    try{
      if(isInvite){await api('/auth/invite/accept','POST',{token,new_password:pw,confirm_password:pw});home()}
      else{await api('/auth/reset-password/link','POST',{token,new_password:pw,confirm_password:pw});setDone(true)}
    }catch(ex){setErr(ex.message)}finally{setBusy(false)}
  }

  if(blocked)return <AuthCard title={blocked[0]} sub={blocked[1]}>
    <Link className="btn" to="/signin">Go to sign in</Link>
  </AuthCard>
  if(done)return <AuthCard title="Password updated" sub="You can sign in with your new password now.">
    <Link className="btn primary" to="/signin">Go to sign in</Link>
  </AuthCard>
  if(!info)return <AuthCard title="Checking link…"><span className="sub">Please wait…</span></AuthCard>

  return <AuthCard title={isInvite?'Set your password':'Choose a new password'}
    sub={isInvite?<><b className="ok-text">&#10003; Verified email: {info.email}</b><br/>You’re joining as {info.name}.</>:<>Setting password for <b>{info.email}</b>.</>}>
    <form onSubmit={submit} style={{display:'flex',flexDirection:'column',gap:16}}>
      <label className="field">Password<input type="password" required minLength={12} value={pw} onChange={e=>setPw(e.target.value)} placeholder="At least 12 characters"/></label>
      <PwHint pw={pw} name={info.name||''} email={info.email}/>
      {err&&<p className="error">{err}</p>}
      <button className="primary" disabled={busy}>{busy?'Saving…':(isInvite?'Set password and continue':'Reset password')}</button>
    </form>
  </AuthCard>
}

export function ForceSetPassword({user,onDone}){
  const [pw,setPw]=useState(''),[err,setErr]=useState(''),[busy,setBusy]=useState(false)
  async function submit(e){
    e.preventDefault();setErr('');setBusy(true)
    try{await api('/auth/set-password','POST',{new_password:pw,confirm_password:pw});onDone?.()}
    catch(ex){setErr(ex.message)}finally{setBusy(false)}
  }
  return <AuthCard title="Set your password" sub={<><b className="ok-text">&#10003; Signed in: {user.email}</b><br/>Choose your own password to finish setup.</>}>
    <form onSubmit={submit} style={{display:'flex',flexDirection:'column',gap:16}}>
      <label className="field">Password<input type="password" required minLength={12} value={pw} onChange={e=>setPw(e.target.value)} placeholder="At least 12 characters"/></label>
      <PwHint pw={pw} name={user.name||''} email={user.email}/>
      {err&&<p className="error">{err}</p>}
      <button className="primary" disabled={busy}>{busy?'Saving…':'Set password and continue'}</button>
    </form>
  </AuthCard>
}

export function MagicVerify(){
  const [sp]=useSearchParams(),token=sp.get('token')||''
  const [blocked,setBlocked]=useState(null)
  useEffect(()=>{
    if(!token){setBlocked(blockedCard('invalid'));return}
    api('/auth/magic-link/verify','POST',{token}).then(home).catch(ex=>setBlocked(blockedCard(ex.message)))
  },[token])
  if(blocked)return <AuthCard title={blocked[0]} sub={blocked[1]}><Link className="btn" to="/signin">Go to sign in</Link></AuthCard>
  return <AuthCard title="Signing you in…"><span className="sub">Verifying sign-in link…</span></AuthCard>
}
