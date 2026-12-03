import React, { useState, useRef } from 'react'
import {
  Box, Typography, Button, Paper, Table, TableBody, TableCell,
  TableContainer, TableHead, TableRow, TextField, Chip, Dialog,
  DialogTitle, DialogContent, DialogActions, Alert, Stack,
} from '@mui/material'
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query'
import { listUsers, listWardenStudents, importUsers, enableUser, disableUser, unlockUser, reissueActivation, verifyAccessibility } from '../../api/admin'
import { useAuth } from '../../auth/AuthContext'
import LoadingSpinner from '../../components/common/LoadingSpinner'
import ErrorAlert from '../../components/common/ErrorAlert'
import { saveBlob } from '../../utils/download'
import { formatDatetime } from '../../utils/dates'
import { getErrorMessage } from '../../utils/errors'

const ROLE_COLORS = {
  STUDENT: 'default', WARDEN: 'primary', ADMIN: 'secondary',
  AUDITOR: 'info', SUPER_ADMIN: 'error',
}
const STATUS_COLORS = {
  ACTIVE: 'success', INVITED: 'warning', LOCKED: 'error', DISABLED: 'default',
}

export default function UsersPage() {
  const { user: currentUser } = useAuth()
  const qc = useQueryClient()
  const [search, setSearch] = useState('')
  const [importOpen, setImportOpen] = useState(false)
  const [importResult, setImportResult] = useState(null)
  const [importError, setImportError] = useState(null)
  const [mutError, setMutError] = useState(null)
  const [accessibilityTarget, setAccessibilityTarget] = useState(null)
  const [accessibilityNote, setAccessibilityNote] = useState('')
  const isWarden = currentUser?.role === 'WARDEN'
  const fileRef = useRef()

  const { data: users, isLoading, error } = useQuery({
    queryKey: ['users', currentUser?.role, search],
    queryFn: () => isWarden
      ? listWardenStudents({ search: search || undefined, limit: 100 })
      : listUsers({ search: search || undefined, limit: 100 }),
    staleTime: 15000,
  })

  const importMut = useMutation({
    mutationFn: (file) => importUsers(file),
    onSuccess: (res) => {
      setImportResult(res)
      setImportError(null)
      qc.invalidateQueries({ queryKey: ['users'] })
    },
    onError: (e) => setImportError(getErrorMessage(e)),
  })

  const statusMut = useMutation({
    mutationFn: async ({ userId, action }) => {
      if (action === 'enable') return enableUser(userId)
      if (action === 'disable') return disableUser(userId)
      if (action === 'unlock') return unlockUser(userId)
      return null
    },
    onSuccess: () => {
      setMutError(null)
      qc.invalidateQueries({ queryKey: ['users'] })
    },
    onError: (e) => setMutError(getErrorMessage(e)),
  })

  const downloadActivations = (rows) => {
    saveBlob(new Blob([JSON.stringify(rows.map((row) => ({
      ...row, url: `${window.location.origin}/activate?token=${encodeURIComponent(row.token)}`,
    })), null, 2)], { type: 'application/json' }), 'fairnest-activation-links.json')
  }

  const activationMut = useMutation({
    mutationFn: reissueActivation,
    onSuccess: (row) => { setMutError(null); downloadActivations([row]) },
    onError: (e) => setMutError(getErrorMessage(e)),
  })

  const accessibilityMut = useMutation({
    mutationFn: () => verifyAccessibility(accessibilityTarget._id, {
      verified: !accessibilityTarget.accessibility_verified,
      note: accessibilityNote.trim(),
    }),
    onSuccess: () => {
      setMutError(null)
      setAccessibilityTarget(null)
      setAccessibilityNote('')
      qc.invalidateQueries({ queryKey: ['users'] })
    },
    onError: (e) => setMutError(getErrorMessage(e)),
  })

  const handleFileUpload = (e) => {
    const file = e.target.files?.[0]
    if (file) importMut.mutate(file)
  }

  return (
    <Box sx={{ p: 3 }}>
      <Box display="flex" justifyContent="space-between" alignItems="center" mb={3}>
        <Typography variant="h4" fontWeight={700}>{isWarden ? 'Students' : 'Users'}</Typography>
        {currentUser?.role === 'SUPER_ADMIN' && (
          <Button variant="contained" onClick={() => setImportOpen(true)}>
            Import Students CSV
          </Button>
        )}
      </Box>

      <Typography color="text.secondary" mb={2}>
        {isWarden
          ? 'Students in your assigned hostels. Verify documented accessibility needs here.'
          : 'Manage accounts and review students. Accessibility verification gives eligible students Tier 0 priority in room allocation.'}
      </Typography>

      {mutError && <Alert severity="error" sx={{ mb: 2 }}>{mutError}</Alert>}
      {error && <ErrorAlert error={error} />}

      <TextField
        label="Search by name, roll number, or email"
        value={search}
        onChange={(e) => setSearch(e.target.value)}
        size="small"
        sx={{ mb: 2, maxWidth: 380 }}
        fullWidth
      />

      {isLoading ? (
        <LoadingSpinner />
      ) : (
        <TableContainer component={Paper} elevation={2}>
          <Table size="small">
            <TableHead>
              <TableRow>
                <TableCell><strong>Name</strong></TableCell>
                <TableCell><strong>Roll No</strong></TableCell>
                <TableCell><strong>Email</strong></TableCell>
                <TableCell><strong>Role</strong></TableCell>
                <TableCell><strong>Status</strong></TableCell>
                <TableCell><strong>Accessibility priority</strong></TableCell>
                <TableCell><strong>Joined</strong></TableCell>
                <TableCell><strong>Actions</strong></TableCell>
              </TableRow>
            </TableHead>
            <TableBody>
              {(users || []).map((u) => (
                <TableRow key={u._id} hover>
                  <TableCell>{u.name || '—'}</TableCell>
                  <TableCell>{u.roll_no || '—'}</TableCell>
                  <TableCell>{u.email}</TableCell>
                  <TableCell>
                    <Chip label={u.role} color={ROLE_COLORS[u.role] || 'default'} size="small" />
                  </TableCell>
                  <TableCell>
                    <Chip label={u.status} color={STATUS_COLORS[u.status] || 'default'} size="small" variant="outlined" />
                  </TableCell>
                  <TableCell>
                    {u.role === 'STUDENT' ? (
                      <Chip label={u.accessibility_verified ? 'Verified · Tier 0' : 'Standard · Tier 1'}
                        color={u.accessibility_verified ? 'success' : 'default'} size="small" />
                    ) : '—'}
                  </TableCell>
                  <TableCell>{formatDatetime(u.created_at)}</TableCell>
                  <TableCell>
                    <Stack direction="row" spacing={1}>
                      {u.role === 'STUDENT' && (
                        <Button size="small" onClick={() => setAccessibilityTarget(u)}>
                          {u.accessibility_verified ? 'Revoke priority' : 'Verify accessibility'}
                        </Button>
                      )}
                      {u.status === 'INVITED' && currentUser?.role === 'SUPER_ADMIN' && (
                        <Button size="small" disabled={activationMut.isPending} onClick={() => activationMut.mutate(u._id)}>Resend activation</Button>
                      )}
                      {!isWarden && u.status === 'DISABLED' && (
                        <Button
                          size="small"
                          onClick={() => statusMut.mutate({ userId: u._id, action: 'enable' })}
                        >
                          Enable
                        </Button>
                      )}
                      {!isWarden && u.status === 'ACTIVE' && String(u._id) !== String(currentUser?.id) && (
                        <Button
                          size="small"
                          color="error"
                          onClick={() => statusMut.mutate({ userId: u._id, action: 'disable' })}
                        >
                          Disable
                        </Button>
                      )}
                      {!isWarden && u.status === 'LOCKED' && (
                        <Button
                          size="small"
                          color="warning"
                          onClick={() => statusMut.mutate({ userId: u._id, action: 'unlock' })}
                        >
                          Unlock
                        </Button>
                      )}
                    </Stack>
                  </TableCell>
                </TableRow>
              ))}
              {users?.length === 0 && (
                <TableRow>
                  <TableCell colSpan={8} align="center" sx={{ color: 'text.secondary' }}>
                    No users found
                  </TableCell>
                </TableRow>
              )}
            </TableBody>
          </Table>
        </TableContainer>
      )}

      <Dialog open={Boolean(accessibilityTarget)} onClose={() => setAccessibilityTarget(null)} maxWidth="sm" fullWidth>
        <DialogTitle>{accessibilityTarget?.accessibility_verified ? 'Revoke accessibility priority' : 'Verify accessibility priority'}</DialogTitle>
        <DialogContent>
          <Typography color="text.secondary" mb={2}>
            {accessibilityTarget?.accessibility_verified
              ? `Remove Tier 0 priority for ${accessibilityTarget?.name}? The student will return to standard Tier 1 priority.`
              : `Confirm documented accessibility needs for ${accessibilityTarget?.name}. Verified students receive Tier 0 priority in future room allocations.`}
          </Typography>
          <TextField label="Reason for audit log" value={accessibilityNote}
            onChange={(e) => setAccessibilityNote(e.target.value)} fullWidth multiline minRows={2} />
        </DialogContent>
        <DialogActions>
          <Button onClick={() => { setAccessibilityTarget(null); setAccessibilityNote('') }}>Cancel</Button>
          <Button variant="contained" disabled={!accessibilityNote.trim() || accessibilityMut.isPending}
            onClick={() => accessibilityMut.mutate()}>
            {accessibilityTarget?.accessibility_verified ? 'Revoke priority' : 'Verify student'}
          </Button>
        </DialogActions>
      </Dialog>

      <Dialog
        open={importOpen}
        onClose={() => { setImportOpen(false); setImportResult(null); setImportError(null) }}
        maxWidth="sm"
        fullWidth
      >
        <DialogTitle>Import Students from CSV</DialogTitle>
        <DialogContent>
          <Typography variant="body2" color="text.secondary" mb={2}>
            CSV columns: <code>roll_no, name, email, gender, year, program, hostel_code</code>
          </Typography>
          {importError && <Alert severity="error" sx={{ mb: 2 }}>{importError}</Alert>}
          {importResult?.activation_tokens?.length > 0 && (
            <Button onClick={() => downloadActivations(importResult.activation_tokens)}>Download all activation links</Button>
          )}
          {importResult && (
            <Alert severity={importResult.errors > 0 ? 'warning' : 'success'} sx={{ mb: 2 }}>
              Created: {importResult.created} · Updated: {importResult.updated} · Errors: {importResult.errors}
              {importResult.details?.length > 0 && (
                <Box component="ul" sx={{ m: 0, mt: 1, pl: 2 }}>
                  {importResult.details.map((d, i) => <li key={i}>{d}</li>)}
                </Box>
              )}
            </Alert>
          )}
          <input ref={fileRef} type="file" accept=".csv" onChange={handleFileUpload} style={{ display: 'none' }} />
          <Button variant="outlined" onClick={() => fileRef.current?.click()} disabled={importMut.isPending}>
            {importMut.isPending ? 'Importing…' : 'Choose CSV File'}
          </Button>
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setImportOpen(false)}>Close</Button>
        </DialogActions>
      </Dialog>
    </Box>
  )
}
