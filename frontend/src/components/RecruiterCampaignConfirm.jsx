import { useEffect, useState } from 'react'
import { useParams } from 'react-router-dom'

// Standalone, no-nav confirmation page used only inside recruiter campaign
// emails: https://www.resumeblast.ai/recruiter/confirm/<token>
//
// Visual spec is the "Variant A — Card" design the user reviewed and
// approved as the Design-artifact preview (red accent, filled disclaimer
// box). Swapping to Variant B or C later is just a styling pass on this one
// file — the state/logic below doesn't change.
//
// Backend: backend/routes/recruiter_campaign.py
//   GET  /api/recruiter-campaign/confirm/:token  (marks clicked_at once)
//   POST /api/recruiter-campaign/confirm/:token  (stores submission + consent proof)

const API_URL = import.meta.env.VITE_API_URL || 'http://localhost:5000'

const inputStyle = {
  width: '100%',
  boxSizing: 'border-box',
  padding: '11px 14px',
  border: '1px solid #D1D5DB',
  borderRadius: '8px',
  fontSize: '14px',
  fontFamily: 'inherit',
  color: '#111827',
}

const labelStyle = {
  display: 'block',
  fontSize: '12.5px',
  fontWeight: 600,
  color: '#374151',
  marginBottom: '6px',
}

function RecruiterCampaignConfirm() {
  const { token } = useParams()

  // ✅ This page exists only as an emailed link — it is never linked from
  // anywhere inside the app (no nav item, no menu, no button, no footer
  // link references it) and robots.txt disallows /recruiter/confirm.
  // This noindex tag is a second layer so it never ends up in search
  // results even if a link to it is ever shared or crawled some other way.
  useEffect(() => {
    const meta = document.createElement('meta')
    meta.name = 'robots'
    meta.content = 'noindex, nofollow'
    document.head.appendChild(meta)
    return () => document.head.removeChild(meta)
  }, [])

  const [status, setStatus] = useState('loading') // loading | ready | invalid | submitted | error
  const [seedEmail, setSeedEmail] = useState('')

  const [name, setName] = useState('')
  const [company, setCompany] = useState('')
  const [email, setEmail] = useState('')
  const [skills, setSkills] = useState('')
  const [agreed, setAgreed] = useState(false)
  const [submitting, setSubmitting] = useState(false)
  const [submitError, setSubmitError] = useState('')

  useEffect(() => {
    let cancelled = false

    fetch(`${API_URL}/api/recruiter-campaign/confirm/${token}`)
      .then((res) => res.json())
      .then((data) => {
        if (cancelled) return
        if (!data.success) {
          setStatus('invalid')
          return
        }
        setSeedEmail(data.email || '')
        setEmail(data.email || '')
        setStatus(data.already_submitted ? 'submitted' : 'ready')
      })
      .catch(() => {
        if (!cancelled) setStatus('invalid')
      })

    return () => { cancelled = true }
  }, [token])

  const canSubmit = !!(name.trim() && email.trim() && agreed) && !submitting

  const handleSubmit = async () => {
    if (!canSubmit) return
    setSubmitting(true)
    setSubmitError('')
    try {
      const res = await fetch(`${API_URL}/api/recruiter-campaign/confirm/${token}`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ name, company, email, skills, agreed }),
      })
      const data = await res.json()
      if (!data.success) {
        setSubmitError(data.error || 'Something went wrong. Please try again.')
        setSubmitting(false)
        return
      }
      setStatus('submitted')
    } catch (err) {
      setSubmitError('Something went wrong. Please try again.')
      setSubmitting(false)
    }
  }

  return (
    <div style={{
      width: '100%', minHeight: '100vh', boxSizing: 'border-box',
      display: 'flex', justifyContent: 'center', padding: '56px 20px',
      background: '#F3F4F6', fontFamily: "'Inter', system-ui, sans-serif",
    }}>
      <div style={{ width: '100%', maxWidth: '520px' }}>

        {/* Wordmark only — no nav, no menu, no links */}
        <div style={{ textAlign: 'center', marginBottom: '28px' }}>
          <span style={{ fontSize: '20px', fontWeight: 800, letterSpacing: '-0.02em', color: '#111111' }}>
            Resume<span style={{ color: '#DC2626' }}>Blast</span>
            <span style={{ color: '#6B7280', fontWeight: 500 }}>.ai</span>
          </span>
        </div>

        <div style={{
          background: '#FFFFFF', border: '1px solid #E5E7EB', borderRadius: '16px',
          boxShadow: '0 4px 6px -1px rgba(0,0,0,0.08)', overflow: 'hidden',
        }}>

          {status === 'loading' && (
            <div style={{ padding: '60px 36px', textAlign: 'center', color: '#9CA3AF', fontSize: '14px' }}>
              Loading…
            </div>
          )}

          {status === 'invalid' && (
            <div style={{ padding: '52px 36px', textAlign: 'center' }}>
              <h1 style={{ margin: '0 0 10px 0', fontSize: '20px', fontWeight: 800, color: '#111827' }}>
                This link isn't valid
              </h1>
              <p style={{ margin: 0, fontSize: '14px', lineHeight: 1.6, color: '#6B7280' }}>
                It may have expired or already been used. If you think this is a mistake, reply to the email you received and we'll help.
              </p>
            </div>
          )}

          {status === 'ready' && (
            <div style={{ padding: '40px 36px' }}>
              <h1 style={{ margin: '0 0 8px 0', fontSize: '22px', fontWeight: 800, color: '#111827', letterSpacing: '-0.01em' }}>
                Confirm your details
              </h1>
              <p style={{ margin: '0 0 28px 0', fontSize: '14px', lineHeight: 1.6, color: '#6B7280' }}>
                Please confirm the details below so we can verify your requirement and set up your free recruiter account.
              </p>

              {/* Disclaimer box — verbatim from RecruiterDisclaimerModal.jsx */}
              <div style={{ background: '#FEF2F2', border: '1px solid #FEE2E2', borderRadius: '8px', padding: '18px 20px', marginBottom: '20px' }}>
                <p style={{ margin: '0 0 12px 0', fontSize: '13.5px', lineHeight: 1.6, color: '#374151' }}>
                  The resumes displayed on this platform are provided by job seekers solely for recruitment purposes. Recruiters must not misuse, copy, modify, redistribute, or alter any resume content without the job seeker's explicit consent.
                </p>
                <p style={{ margin: '0 0 12px 0', fontSize: '13.5px', lineHeight: 1.6, color: '#374151' }}>
                  Any unauthorized use or modification is the <strong>sole responsibility of the recruiter</strong>. ResumeBlast.ai is not liable for any misuse, alteration, or resulting consequences.
                </p>
                <p style={{ margin: 0, fontSize: '13.5px', lineHeight: 1.6, color: '#374151' }}>
                  By proceeding, you agree to use the resume information ethically and only for legitimate hiring purposes.
                </p>
              </div>

              <div style={{ display: 'flex', flexDirection: 'column', gap: '14px', marginBottom: '18px' }}>
                <div>
                  <label style={labelStyle}>Full Name</label>
                  <input type="text" placeholder="Jane Smith" value={name} onChange={(e) => setName(e.target.value)} style={inputStyle} />
                </div>
                <div>
                  <label style={labelStyle}>Company</label>
                  <input type="text" placeholder="Acme Talent Partners" value={company} onChange={(e) => setCompany(e.target.value)} style={inputStyle} />
                </div>
                <div>
                  <label style={labelStyle}>Email Address</label>
                  <input type="email" placeholder="jane@acmetalent.com" value={email} onChange={(e) => setEmail(e.target.value)} style={inputStyle} />
                  {seedEmail && (
                    <p style={{ margin: '6px 0 0 0', fontSize: '11.5px', color: '#9CA3AF' }}>
                      This email was sent to {seedEmail} — update it above if that's not the best address for you.
                    </p>
                  )}
                </div>
                <div>
                  <label style={labelStyle}>Hiring For / Skills Needed</label>
                  <input type="text" placeholder="e.g. React, Node.js, AWS" value={skills} onChange={(e) => setSkills(e.target.value)} style={inputStyle} />
                </div>
              </div>

              <div
                style={{ display: 'flex', alignItems: 'flex-start', gap: '10px', padding: '13px', background: '#F9FAFB', borderRadius: '8px', marginBottom: '18px', cursor: 'pointer' }}
                onClick={() => setAgreed((a) => !a)}
              >
                <input type="checkbox" checked={agreed} onChange={() => setAgreed((a) => !a)}
                  style={{ width: '18px', height: '18px', marginTop: '1px', accentColor: '#DC2626', cursor: 'pointer' }} />
                <label style={{ fontSize: '13.5px', fontWeight: 500, color: '#111827', cursor: 'pointer', userSelect: 'none' }}>
                  I agree to use resume information ethically and only for legitimate recruitment purposes
                </label>
              </div>

              {submitError && (
                <p style={{ margin: '0 0 14px 0', fontSize: '13px', color: '#DC2626' }}>{submitError}</p>
              )}

              <button
                onClick={handleSubmit}
                disabled={!canSubmit}
                style={{
                  width: '100%', padding: '14px', border: 'none', borderRadius: '8px',
                  fontSize: '15px', fontWeight: 700, fontFamily: 'inherit', color: '#FFFFFF',
                  background: canSubmit ? '#DC2626' : '#D1D5DB',
                  cursor: canSubmit ? 'pointer' : 'not-allowed',
                  transition: 'background 0.15s',
                }}
              >
                {submitting ? 'Submitting…' : 'Confirm & Submit'}
              </button>
            </div>
          )}

          {status === 'submitted' && (
            <div style={{ padding: '52px 36px', textAlign: 'center' }}>
              <div style={{
                width: '52px', height: '52px', borderRadius: '50%', background: '#FEF2F2',
                display: 'flex', alignItems: 'center', justifyContent: 'center', margin: '0 auto 20px auto',
              }}>
                <span style={{ fontSize: '24px', color: '#DC2626' }}>&#10003;</span>
              </div>
              <h1 style={{ margin: '0 0 10px 0', fontSize: '20px', fontWeight: 800, color: '#111827' }}>
                Got it — thank you
              </h1>
              <p style={{ margin: 0, fontSize: '14px', lineHeight: 1.6, color: '#6B7280' }}>
                We've received your details. We'll verify your requirement and get back to you shortly.
              </p>
            </div>
          )}

        </div>

        <p style={{ textAlign: 'center', margin: '20px 0 0 0', fontSize: '11.5px', color: '#6B7280' }}>
          ResumeBlast.ai
        </p>

      </div>
    </div>
  )
}

export default RecruiterCampaignConfirm