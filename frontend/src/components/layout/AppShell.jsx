import React, { Suspense, useState } from 'react'
import { Outlet, useNavigate, Link as RouterLink } from 'react-router-dom'
import {
  AppBar,
  Box,
  Drawer,
  IconButton,
  Toolbar,
  Typography,
  Badge,
  Menu,
  MenuItem,
  Divider,
  ListItemIcon,
  Tooltip,
} from '@mui/material'
import MenuIcon from '@mui/icons-material/Menu'
import NotificationsIcon from '@mui/icons-material/Notifications'
import AccountCircleIcon from '@mui/icons-material/AccountCircle'
import ManageAccountsIcon from '@mui/icons-material/ManageAccounts'
import LogoutIcon from '@mui/icons-material/Logout'
import DarkModeIcon from '@mui/icons-material/DarkMode'
import LightModeIcon from '@mui/icons-material/LightMode'
import { useColorMode } from '../../styles/ColorModeContext'
import { useAuth } from '../../auth/AuthContext'
import { useQuery } from '@tanstack/react-query'
import { getUnreadNotificationCount } from '../../api/auth'
import Sidebar from './Sidebar'
import LoadingSpinner from '../common/LoadingSpinner'

const DRAWER_WIDTH = 240

export default function AppShell() {
  const { user, logout } = useAuth()
  const navigate = useNavigate()
  const [mobileOpen, setMobileOpen] = useState(false)
  const [anchorEl, setAnchorEl] = useState(null)
  const { mode, toggle: toggleColorMode } = useColorMode()

  const { data: unreadData } = useQuery({
    queryKey: ['notifications', 'unread-count'],
    queryFn: getUnreadNotificationCount,
    refetchInterval: 60_000,
    enabled: Boolean(user),
  })

  const unreadCount = unreadData?.unread_count ?? 0

  const handleMenuOpen = (e) => setAnchorEl(e.currentTarget)
  const handleMenuClose = () => setAnchorEl(null)

  const handleLogout = async () => {
    handleMenuClose()
    await logout()
    navigate('/login', { replace: true })
  }

  return (
    <Box sx={{ display: 'flex', minWidth: 0 }}>
      <Box component="a" href="#main-content" sx={{ position: 'fixed', left: 8, top: -100, zIndex: 1500, p: 1, bgcolor: 'background.paper', '&:focus': { top: 8 } }}>
        Skip to content
      </Box>
      <AppBar
        position="fixed"
        sx={{
          zIndex: (theme) => theme.zIndex.drawer + 1,
          bgcolor: (theme) => (theme.palette.mode === 'dark' ? '#331a5e' : theme.palette.primary.main),
          color: '#fff',
        }}
      >
        <Toolbar>
          <IconButton color="inherit" aria-label="Open navigation" aria-expanded={mobileOpen} onClick={() => setMobileOpen(true)} sx={{ display: { xs: 'inline-flex', md: 'none' }, mr: 1 }}>
            <MenuIcon />
          </IconButton>
          <Typography
            variant="h6"
            noWrap
            component={RouterLink}
            to="/"
            sx={{ flexGrow: 1, fontWeight: 700, color: 'inherit', textDecoration: 'none' }}
          >
            FairNest
          </Typography>

          <Tooltip title={mode === 'dark' ? 'Switch to light mode' : 'Switch to dark mode'}>
            <IconButton color="inherit" onClick={toggleColorMode} sx={{ mr: 1 }} aria-label="Toggle dark mode">
              {mode === 'dark' ? <LightModeIcon /> : <DarkModeIcon />}
            </IconButton>
          </Tooltip>

          <IconButton
            color="inherit"
            onClick={() => navigate('/notifications')}
            sx={{ mr: 1 }}
            aria-label="Notifications"
          >
            <Badge badgeContent={unreadCount > 0 ? unreadCount : null} color="error">
              <NotificationsIcon />
            </Badge>
          </IconButton>

          <IconButton color="inherit" onClick={handleMenuOpen} aria-label="Account menu">
            <AccountCircleIcon />
          </IconButton>
          <Menu
            anchorEl={anchorEl}
            open={Boolean(anchorEl)}
            onClose={handleMenuClose}
            anchorOrigin={{ vertical: 'bottom', horizontal: 'right' }}
            transformOrigin={{ vertical: 'top', horizontal: 'right' }}
          >
            <MenuItem disabled>
              <Box>
                <Typography variant="body2" fontWeight={600}>
                  {user?.name ?? 'User'}
                </Typography>
                <Typography variant="caption" color="text.secondary">
                  {user?.email ?? ''} · {user?.role ?? ''}
                </Typography>
              </Box>
            </MenuItem>
            <Divider />
            <MenuItem onClick={() => { handleMenuClose(); navigate('/account') }}>
              <ListItemIcon><ManageAccountsIcon fontSize="small" /></ListItemIcon>
              Account & security
            </MenuItem>
            <MenuItem onClick={handleLogout}>
              <ListItemIcon><LogoutIcon fontSize="small" /></ListItemIcon>
              Logout
            </MenuItem>
          </Menu>
        </Toolbar>
      </AppBar>

      <Drawer variant="temporary" open={mobileOpen} onClose={() => setMobileOpen(false)}
        sx={{ display: { xs: 'block', md: 'none' }, '& .MuiDrawer-paper': { width: DRAWER_WIDTH } }}>
        <Toolbar />
        <Box component="nav" aria-label="Main navigation" onClick={() => setMobileOpen(false)}><Sidebar /></Box>
      </Drawer>
      <Drawer variant="permanent" sx={{ display: { xs: 'none', md: 'block' }, width: DRAWER_WIDTH, flexShrink: 0, '& .MuiDrawer-paper': { width: DRAWER_WIDTH, boxSizing: 'border-box' } }}>
        <Toolbar />
        <Box component="nav" aria-label="Main navigation"><Sidebar /></Box>
      </Drawer>

      <Box component="main" id="main-content" tabIndex={-1} sx={{ minWidth: 0, flexGrow: 1, minHeight: '100vh', bgcolor: 'background.default' }}>
        <Toolbar />
        {/* Pages are lazy-loaded; keep the shell visible while a page chunk loads */}
        <Suspense fallback={<LoadingSpinner minHeight="60vh" />}>
          <Outlet />
        </Suspense>
      </Box>
    </Box>
  )
}
