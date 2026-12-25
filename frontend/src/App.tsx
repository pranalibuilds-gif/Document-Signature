// Top-level route definitions and authentication guards.
import { Navigate, Route, Routes, useLocation } from 'react-router-dom'
import { useAuth } from './auth/useAuth'
import { AppShell } from './components/AppShell'
import { Login } from './pages/Login'
import { Register } from './pages/Register'
import { PrepareDocument } from './pages/PrepareDocument'
import { Dashboard } from './pages/Dashboard'
import { GuestSignView } from './pages/GuestSignView'
import { Templates } from './pages/Templates'
import { BulkSend } from './pages/BulkSend'
import { Webhooks } from './pages/Webhooks'
import { VerifyDocument } from './pages/VerifyDocument'

function ProtectedRoutes() {
  const { user, loading } = useAuth()
  const location = useLocation()
  if (loading) return <div className="loading-state centered"><span className="spinner" /> Loading your workspace…</div>
  if (!user) return <Navigate to="/login" replace state={{ from: location.pathname }} />
  return <AppShell />
}

export default function App() {
  const { user, loading } = useAuth()
  if (loading) return <div className="loading-state centered"><span className="spinner" /> Loading Papertrail…</div>

  return (
    <>
      <Routes>
        <Route path="/sign" element={<GuestSignView />} />
        <Route path="/verify" element={<VerifyDocument />} />
        <Route path="/login" element={user ? <Navigate to="/dashboard" replace /> : <Login />} />
        <Route path="/register" element={user ? <Navigate to="/dashboard" replace /> : <Register />} />
        <Route element={<ProtectedRoutes />}>
          <Route path="/dashboard" element={<Dashboard />} />
          <Route path="/docs/:id/prepare" element={<PrepareDocument />} />
          <Route path="/templates" element={<Templates />} />
          <Route path="/bulk-send" element={<BulkSend />} />
          <Route path="/webhooks" element={<Webhooks />} />
        </Route>
        <Route path="*" element={<Navigate to={user ? '/dashboard' : '/login'} replace />} />
      </Routes>
    </>
  )
}
