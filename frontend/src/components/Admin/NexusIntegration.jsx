// components/Admin/NexusIntegration.jsx
// ✅ NEW: Admin-panel UI for generating, viewing, rotating and revoking the
// scoped API key the Application Nexus uses to call this app's Support API
// (/support/v1/*, see backend/routes/nexus_support.py). Mirrors the visual
// style of the other Admin/*.jsx tabs (GuestUsers.jsx, ContactSubmissions.jsx).
//
// Unlike every other admin tab, these calls carry the admin's own Supabase
// session token (Authorization: Bearer <access_token>) — the backend's
// require_admin_session() verifies it server-side before minting or
// touching a key, since these endpoints grant access to real user data.
import { useState, useEffect } from 'react'
import { supabase } from '../../lib/supabase'

const API_URL = import.meta.env.VITE_API_URL || 'http://localhost:5000'

// ✅ NEW (Nexus spec v2, section 2): three permission scopes instead of
// just one. support = tickets/messages/users/replies/status (the
// original, still the default). billing:read and activity:read are new,
// read-only, and each may be granted on their own — the spec recommends
// a separate read-only key for billing/activity over one key holding all
// three, so the admin can choose either way.
const SCOPE_OPTIONS = [
  { value: 'support', label: 'Support', hint: 'tickets, messages, users, replies, status changes' },
  { value: 'billing:read', label: 'Billing (read-only)', hint: 'billing summary + payment history' },
  { value: 'activity:read', label: 'Activity (read-only)', hint: 'user activity timeline' },
]

function NexusIntegration() {
  const [keys, setKeys] = useState([])
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState(null)

  const [showCreateForm, setShowCreateForm] = useState(false)
  const [label, setLabel] = useState('')
  const [environment, setEnvironment] = useState('staging')
  const [scopes, setScopes] = useState(['support']) // ✅ NEW: which scopes a newly-generated key gets
  const [creating, setCreating] = useState(false)

  // The one-time plaintext key — shown once right after generate/rotate,
  // then discarded from memory the moment the admin navigates away.
  const [revealedKey, setRevealedKey] = useState(null) // { key, details }

  const [actioningId, setActioningId] = useState(null)
  const [confirmDialog, setConfirmDialog] = useState(null) // { type: 'revoke'|'rotate', keyRow }
  const [rotateScopes, setRotateScopes] = useState([]) // ✅ NEW: editable scopes shown in the rotate dialog

  const toggleScope = (setter, current, value) => {
    setter(current.includes(value) ? current.filter((s) => s !== value) : [...current, value])
  }

  const [showAuditLog, setShowAuditLog] = useState(false)
  const [auditEntries, setAuditEntries] = useState([])
  const [auditLoading, setAuditLoading] = useState(false)

  const authedFetch = async (path, options = {}) => {
    const { data: { session } } = await supabase.auth.getSession()
    const token = session?.access_token
    if (!token) throw new Error('Your admin session has expired — please log in again.')
    return fetch(`${API_URL}${path}`, {
      ...options,
      headers: {
        'Content-Type': 'application/json',
        'Authorization': `Bearer ${token}`,
        ...(options.headers || {})
      }
    })
  }

  const loadKeys = async () => {
    setLoading(true)
    setError(null)
    try {
      const res = await authedFetch('/api/admin/nexus/keys')
      const data = await res.json()
      if (!res.ok || !data.success) throw new Error(data.error || 'Failed to load keys')
      setKeys(data.keys || [])
    } catch (err) {
      console.error('❌ Error loading Nexus keys:', err)
      setError(err.message)
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => { loadKeys() }, [])

  const handleCreate = async (e) => {
    e.preventDefault()
    if (!label.trim()) return
    if (scopes.length === 0) { setError('Select at least one scope.'); return }
    setCreating(true)
    setError(null)
    try {
      const res = await authedFetch('/api/admin/nexus/keys', {
        method: 'POST',
        body: JSON.stringify({ label: label.trim(), environment, scopes })
      })
      const data = await res.json()
      if (!res.ok || !data.success) throw new Error(data.error || 'Failed to generate key')

      setRevealedKey({ key: data.key, details: data.details })
      setShowCreateForm(false)
      setLabel('')
      setScopes(['support'])
      await loadKeys()
    } catch (err) {
      console.error('❌ Error generating key:', err)
      setError(err.message)
    } finally {
      setCreating(false)
    }
  }

  const handleRotate = async (keyRow, newScopes) => {
    setActioningId(keyRow.id)
    setConfirmDialog(null)
    setError(null)
    try {
      const res = await authedFetch(`/api/admin/nexus/keys/${keyRow.id}/rotate`, {
        method: 'POST',
        body: JSON.stringify({ scopes: newScopes })
      })
      const data = await res.json()
      if (!res.ok || !data.success) throw new Error(data.error || 'Failed to rotate key')
      setRevealedKey({ key: data.key, details: data.details })
      await loadKeys()
    } catch (err) {
      console.error('❌ Error rotating key:', err)
      setError(err.message)
    } finally {
      setActioningId(null)
    }
  }

  const handleRevoke = async (keyRow) => {
    setActioningId(keyRow.id)
    setConfirmDialog(null)
    setError(null)
    try {
      const res = await authedFetch(`/api/admin/nexus/keys/${keyRow.id}/revoke`, { method: 'POST' })
      const data = await res.json()
      if (!res.ok || !data.success) throw new Error(data.error || 'Failed to revoke key')
      await loadKeys()
    } catch (err) {
      console.error('❌ Error revoking key:', err)
      setError(err.message)
    } finally {
      setActioningId(null)
    }
  }

  const loadAuditLog = async () => {
    setShowAuditLog(true)
    setAuditLoading(true)
    try {
      const res = await authedFetch('/api/admin/nexus/audit-log?limit=100')
      const data = await res.json()
      if (!res.ok || !data.success) throw new Error(data.error || 'Failed to load audit log')
      setAuditEntries(data.entries || [])
    } catch (err) {
      console.error('❌ Error loading audit log:', err)
      setError(err.message)
    } finally {
      setAuditLoading(false)
    }
  }

  const copyToClipboard = (text) => {
    navigator.clipboard.writeText(text).then(() => {
      alert('✅ Copied to clipboard')
    }).catch(() => {
      alert('Could not copy automatically — please select and copy the key manually.')
    })
  }

  const formatDate = (iso) => {
    if (!iso) return '—'
    return new Date(iso).toLocaleString('en-US', {
      year: 'numeric', month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit'
    })
  }

  if (loading) {
    return (
      <div style={{ display: 'flex', justifyContent: 'center', alignItems: 'center', padding: '60px' }}>
        <div className="spinner"></div>
      </div>
    )
  }

  return (
    <div>
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'flex-start', marginBottom: '20px' }}>
        <div>
          <h2 style={{ margin: 0 }}>Application Nexus Integration</h2>
          <p style={{ color: '#6b7280', fontSize: '14px', marginTop: '6px', maxWidth: '640px' }}>
            Scoped API keys used by the Application Nexus support console to call this app's
            Support API (<code>/support/v1/*</code>) — read tickets/messages/users, post
            replies, change ticket status. Keys cannot delete users, change billing, or read
            passwords/payment details.
          </p>
        </div>
        <div style={{ display: 'flex', gap: '10px', flexShrink: 0 }}>
          <button className="btn-outline" onClick={loadAuditLog}>📋 Audit Log</button>
          <button className="btn-primary" onClick={() => setShowCreateForm(true)}>
            ➕ Generate New Key
          </button>
        </div>
      </div>

      {error && (
        <div className="message error" style={{ marginBottom: '16px' }}>❌ {error}</div>
      )}

      {/* ── One-time key reveal ─────────────────────────────────────── */}
      {revealedKey && (
        <div style={{
          background: '#fffbeb', border: '2px solid #fbbf24', borderLeft: '6px solid #d97706',
          borderRadius: '12px', padding: '20px 24px', marginBottom: '24px'
        }}>
          <strong style={{ display: 'block', fontSize: '15px', color: '#92400e', marginBottom: '8px' }}>
            ⚠️ Copy this key now — it will not be shown again
          </strong>
          <p style={{ fontSize: '13px', color: '#92400e', marginBottom: '12px' }}>
            Share it with the Nexus team through a password manager or secrets tool, never by
            email or chat. Only its hash is stored here, so if it's lost it must be rotated.
          </p>
          <div style={{
            display: 'flex', alignItems: 'center', gap: '10px', background: '#111827',
            borderRadius: '8px', padding: '12px 16px'
          }}>
            <code style={{
              color: '#4ade80', fontSize: '13px', flex: 1, minWidth: 0,
              whiteSpace: 'nowrap', overflowX: 'auto', display: 'block'
            }}>
              {revealedKey.key}
            </code>
            <button className="btn-primary" style={{ flexShrink: 0 }} onClick={() => copyToClipboard(revealedKey.key)}>
              📋 Copy
            </button>
          </div>
          <div style={{ marginTop: '12px', fontSize: '13px', color: '#92400e' }}>
            Label: <strong>{revealedKey.details.label}</strong> · Environment:{' '}
            <strong>{revealedKey.details.environment}</strong> · Scopes:{' '}
            <strong>{(revealedKey.details.scopes || []).join(', ')}</strong> · Expires:{' '}
            <strong>{formatDate(revealedKey.details.expires_at)}</strong>
          </div>
          <button
            className="btn-text"
            style={{ marginTop: '10px' }}
            onClick={() => setRevealedKey(null)}
          >
            I've copied it — dismiss
          </button>
        </div>
      )}

      {/* ── Create form ─────────────────────────────────────────────── */}
      {showCreateForm && (
        <form onSubmit={handleCreate} style={{
          background: '#f8fafc', border: '1px solid #e2e8f0', borderRadius: '12px',
          padding: '20px 24px', marginBottom: '24px'
        }}>
          <div style={{ display: 'flex', gap: '16px', flexWrap: 'wrap', alignItems: 'flex-end' }}>
            <div style={{ flex: '1 1 240px' }}>
              <label style={{ display: 'block', fontSize: '12px', fontWeight: 700, color: '#64748b', marginBottom: '6px' }}>
                LABEL
              </label>
              <input
                type="text"
                value={label}
                onChange={(e) => setLabel(e.target.value)}
                placeholder="e.g. Nexus - Production"
                required
                style={{ width: '100%', padding: '9px 12px', borderRadius: '6px', border: '1px solid #cbd5e1' }}
              />
            </div>
            <div style={{ flex: '0 1 180px' }}>
              <label style={{ display: 'block', fontSize: '12px', fontWeight: 700, color: '#64748b', marginBottom: '6px' }}>
                ENVIRONMENT
              </label>
              <select
                value={environment}
                onChange={(e) => setEnvironment(e.target.value)}
                style={{ width: '100%', padding: '9px 12px', borderRadius: '6px', border: '1px solid #cbd5e1' }}
              >
                <option value="staging">Staging</option>
                <option value="production">Production</option>
              </select>
            </div>
            <div style={{ display: 'flex', gap: '10px' }}>
              <button type="submit" className="btn-primary" disabled={creating}>
                {creating ? 'Generating…' : 'Generate Key'}
              </button>
              <button type="button" className="btn-outline" onClick={() => setShowCreateForm(false)}>
                Cancel
              </button>
            </div>
          </div>

          {/* ✅ NEW (Nexus spec v2, section 2): pick which scopes this key
              gets, instead of every key silently getting 'support' only.
              The spec recommends a SEPARATE read-only key for billing and
              activity over one key holding all three — this lets an admin
              do either. */}
          <div style={{ marginTop: '16px' }}>
            <label style={{ display: 'block', fontSize: '12px', fontWeight: 700, color: '#64748b', marginBottom: '8px' }}>
              SCOPES
            </label>
            <div style={{ display: 'flex', gap: '20px', flexWrap: 'wrap' }}>
              {SCOPE_OPTIONS.map((opt) => (
                <label key={opt.value} style={{ display: 'flex', alignItems: 'flex-start', gap: '8px', fontSize: '13px', cursor: 'pointer' }}>
                  <input
                    type="checkbox"
                    checked={scopes.includes(opt.value)}
                    onChange={() => toggleScope(setScopes, scopes, opt.value)}
                    style={{ marginTop: '3px' }}
                  />
                  <span>
                    <strong>{opt.label}</strong>
                    <div style={{ color: '#94a3b8', fontSize: '12px' }}>{opt.hint}</div>
                  </span>
                </label>
              ))}
            </div>
          </div>

          <p style={{ fontSize: '12px', color: '#94a3b8', marginTop: '14px', marginBottom: 0 }}>
            Keys expire in 90 days (the rotation period the Nexus spec recommends) — rotate before
            then using the button on the key's row.
          </p>
        </form>
      )}

      {/* ── Keys table ───────────────────────────────────────────────── */}
      {keys.length === 0 ? (
        <p style={{ color: '#6b7280' }}>No Nexus API keys yet — generate one above to hand to the Nexus team.</p>
      ) : (
        <table className="admin-table" style={{ width: '100%', borderCollapse: 'collapse' }}>
          <thead>
            <tr>
              <th style={{ textAlign: 'left', padding: '10px' }}>Label</th>
              <th style={{ textAlign: 'left', padding: '10px' }}>Prefix</th>
              <th style={{ textAlign: 'left', padding: '10px' }}>Environment</th>
              <th style={{ textAlign: 'left', padding: '10px' }}>Scopes</th>
              <th style={{ textAlign: 'left', padding: '10px' }}>Status</th>
              <th style={{ textAlign: 'left', padding: '10px' }}>Last Used</th>
              <th style={{ textAlign: 'left', padding: '10px' }}>Expires</th>
              <th style={{ textAlign: 'left', padding: '10px' }}>Actions</th>
            </tr>
          </thead>
          <tbody>
            {keys.map((k) => (
              <tr key={k.id} style={{ borderTop: '1px solid #e5e7eb' }}>
                <td style={{ padding: '10px' }}>{k.label}</td>
                <td style={{ padding: '10px' }}><code>{k.key_prefix}</code></td>
                <td style={{ padding: '10px', textTransform: 'capitalize' }}>{k.environment}</td>
                <td style={{ padding: '10px' }}>{(k.scopes || []).join(', ')}</td>
                <td style={{ padding: '10px' }}>
                  <span style={{
                    padding: '3px 10px', borderRadius: '999px', fontSize: '12px', fontWeight: 600,
                    background: k.status === 'active' ? '#dcfce7' : '#fee2e2',
                    color: k.status === 'active' ? '#166534' : '#991b1b'
                  }}>
                    {k.status}
                  </span>
                </td>
                <td style={{ padding: '10px', fontSize: '13px', color: '#6b7280' }}>{formatDate(k.last_used_at)}</td>
                <td style={{ padding: '10px', fontSize: '13px', color: '#6b7280' }}>{formatDate(k.expires_at)}</td>
                <td style={{ padding: '10px' }}>
                  {k.status === 'active' && (
                    <div style={{ display: 'flex', gap: '8px' }}>
                      <button
                        className="btn-outline"
                        style={{ fontSize: '12px', padding: '6px 10px' }}
                        disabled={actioningId === k.id}
                        onClick={() => { setRotateScopes(k.scopes || ['support']); setConfirmDialog({ type: 'rotate', keyRow: k }) }}
                      >
                        🔄 Rotate
                      </button>
                      <button
                        className="btn-outline"
                        style={{ fontSize: '12px', padding: '6px 10px', color: '#dc2626', borderColor: '#fecaca' }}
                        disabled={actioningId === k.id}
                        onClick={() => setConfirmDialog({ type: 'revoke', keyRow: k })}
                      >
                        🚫 Revoke
                      </button>
                    </div>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}

      {/* ── Confirm dialog ──────────────────────────────────────────── */}
      {confirmDialog && (
        <div style={{
          position: 'fixed', top: 0, left: 0, width: '100vw', height: '100vh',
          background: 'rgba(0,0,0,0.5)', zIndex: 10000,
          display: 'flex', alignItems: 'center', justifyContent: 'center'
        }}>
          <div style={{ background: 'white', borderRadius: '12px', padding: '28px', maxWidth: '440px' }}>
            <h3 style={{ marginTop: 0 }}>
              {confirmDialog.type === 'revoke' ? 'Revoke this key?' : 'Rotate this key?'}
            </h3>
            <p style={{ color: '#4b5563', fontSize: '14px' }}>
              {confirmDialog.type === 'revoke'
                ? <>"{confirmDialog.keyRow.label}" ({confirmDialog.keyRow.key_prefix}) will stop working immediately. Any caller still using it will get 401 Unauthorized.</>
                : <>A new key replaces "{confirmDialog.keyRow.label}" ({confirmDialog.keyRow.key_prefix}). The old key is revoked immediately once the new one is issued — update the Nexus team with the new value right away.</>
              }
            </p>

            {/* ✅ NEW: rotate no longer silently copies the old scopes
                forward — this is where an admin can add billing:read /
                activity:read to an older support-only key, or trim scopes
                down, right as part of rotating it. */}
            {confirmDialog.type === 'rotate' && (
              <div style={{ marginTop: '14px', marginBottom: '4px' }}>
                <label style={{ display: 'block', fontSize: '12px', fontWeight: 700, color: '#64748b', marginBottom: '8px' }}>
                  SCOPES FOR THE NEW KEY
                </label>
                <div style={{ display: 'flex', flexDirection: 'column', gap: '8px' }}>
                  {SCOPE_OPTIONS.map((opt) => (
                    <label key={opt.value} style={{ display: 'flex', alignItems: 'center', gap: '8px', fontSize: '13px', cursor: 'pointer' }}>
                      <input
                        type="checkbox"
                        checked={rotateScopes.includes(opt.value)}
                        onChange={() => toggleScope(setRotateScopes, rotateScopes, opt.value)}
                      />
                      {opt.label}
                    </label>
                  ))}
                </div>
              </div>
            )}

            <div style={{ display: 'flex', gap: '10px', justifyContent: 'flex-end', marginTop: '20px' }}>
              <button className="btn-outline" onClick={() => setConfirmDialog(null)}>Cancel</button>
              <button
                className="btn-primary"
                style={confirmDialog.type === 'revoke' ? { background: '#dc2626' } : {}}
                disabled={confirmDialog.type === 'rotate' && rotateScopes.length === 0}
                onClick={() => confirmDialog.type === 'revoke' ? handleRevoke(confirmDialog.keyRow) : handleRotate(confirmDialog.keyRow, rotateScopes)}
              >
                {confirmDialog.type === 'revoke' ? 'Yes, Revoke' : 'Yes, Rotate'}
              </button>
            </div>
          </div>
        </div>
      )}

      {/* ── Audit log ────────────────────────────────────────────────── */}
      {showAuditLog && (
        <div style={{
          position: 'fixed', top: 0, left: 0, width: '100vw', height: '100vh',
          background: 'rgba(0,0,0,0.5)', zIndex: 10000,
          display: 'flex', alignItems: 'center', justifyContent: 'center'
        }}>
          <div style={{
            background: 'white', borderRadius: '12px', padding: '28px',
            maxWidth: '720px', width: '90%', maxHeight: '80vh', overflowY: 'auto'
          }}>
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: '16px' }}>
              <h3 style={{ margin: 0 }}>Nexus Call Log</h3>
              <button className="btn-text" onClick={() => setShowAuditLog(false)}>✕ Close</button>
            </div>
            {auditLoading ? (
              <div className="spinner"></div>
            ) : auditEntries.length === 0 ? (
              <p style={{ color: '#6b7280' }}>No calls logged yet.</p>
            ) : (
              <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: '13px' }}>
                <thead>
                  <tr>
                    <th style={{ textAlign: 'left', padding: '6px' }}>Time</th>
                    <th style={{ textAlign: 'left', padding: '6px' }}>Key</th>
                    <th style={{ textAlign: 'left', padding: '6px' }}>Agent</th>
                    <th style={{ textAlign: 'left', padding: '6px' }}>Method</th>
                    <th style={{ textAlign: 'left', padding: '6px' }}>Path</th>
                    <th style={{ textAlign: 'left', padding: '6px' }}>Result</th>
                  </tr>
                </thead>
                <tbody>
                  {auditEntries.map((e) => (
                    <tr key={e.id} style={{ borderTop: '1px solid #e5e7eb' }}>
                      <td style={{ padding: '6px' }}>{formatDate(e.created_at)}</td>
                      <td style={{ padding: '6px' }}>{e.key_label}</td>
                      <td style={{ padding: '6px' }}>{e.nexus_agent || '—'}</td>
                      <td style={{ padding: '6px' }}>{e.method}</td>
                      <td style={{ padding: '6px' }}><code>{e.path}</code></td>
                      {/* ✅ NEW: e.failure_reason is only ever set for a call that
                          was REJECTED before reaching the route (bad/missing key,
                          missing X-Nexus-Agent, expired, wrong scope, IP blocked,
                          rate-limited) — previously these left no row here at all. */}
                      <td style={{ padding: '6px' }}>
                        {e.failure_reason ? (
                          <span style={{
                            display: 'inline-block', fontSize: '12px', fontWeight: '600',
                            padding: '2px 8px', borderRadius: '999px', background: '#FEE2E2', color: '#991B1B',
                          }} title={`HTTP ${e.status_code}`}>
                            {e.status_code} · {e.failure_reason.replaceAll('_', ' ')}
                          </span>
                        ) : (
                          <span style={{
                            display: 'inline-block', fontSize: '12px', fontWeight: '600',
                            padding: '2px 8px', borderRadius: '999px', background: '#DCFCE7', color: '#166534',
                          }}>
                            {e.status_code}
                          </span>
                        )}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </div>
        </div>
      )}
    </div>
  )
}

export default NexusIntegration